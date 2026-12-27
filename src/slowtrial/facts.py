"""What a query asks of each table: the conditions, joins and order that an index can serve."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum, auto

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from slowtrial.lexer import code
from slowtrial.schema import NUMBERS, Column, Table

DIALECT = "mysql"
DEEPEST = 60
RANGES = (exp.GT, exp.GTE, exp.LT, exp.LTE)
COMPARISONS = (exp.EQ, exp.NullSafeEQ, *RANGES)
WRAPPERS = (exp.Paren, exp.TsOrDsToDate)


class Obstacle(Enum):
    """Why an index on a column cannot find the rows of a condition."""

    WRAPPED = auto()
    NUMBER = auto()
    COLLATION = auto()
    WILDCARD = auto()


@dataclass(frozen=True, slots=True)
class Hidden:
    """A condition that keeps an index on a column from being used."""

    column: Column
    condition: exp.Expr
    obstacle: Obstacle
    other: str = ""


@dataclass(slots=True)
class Use:
    """What one part of a query asks of one table."""

    alias: str
    table: Table
    equal: list[str] = field(default_factory=list)
    several: list[str] = field(default_factory=list)
    ranges: list[str] = field(default_factory=list)
    unequal: list[str] = field(default_factory=list)
    joins: list[str] = field(default_factory=list)
    order: list[tuple[str, bool]] = field(default_factory=list)
    group: list[str] = field(default_factory=list)
    either: list[list[str]] = field(default_factory=list)
    hidden: list[Hidden] = field(default_factory=list)
    unserved: list[exp.Expr] = field(default_factory=list)
    needed: set[str] = field(default_factory=set)
    needs_all: bool = False
    is_limited: bool = False
    is_compared: bool = False

    @property
    def own(self) -> list[str]:
        """The columns of conditions with a value, which an index can start with."""
        either = [one[0] for one in self.either]
        return list(
            dict.fromkeys(
                [*self.equal, *self.several, *self.ranges, *self.unequal, *either],
            )
        )


@dataclass(slots=True)
class Facts:
    """The parsed query. Without a tree there is nothing to reason with, only to measure."""

    tree: exp.Expr | None = None
    uses: list[Use] = field(default_factory=list)
    outside: list[str] = field(default_factory=list)
    offset: int = 0
    is_limited: bool = False
    is_ordered: bool = False
    is_random: bool = False


def parse(sql: str) -> exp.Expr | None:
    depth = deepest = 0
    for one in code(sql):
        depth += (one.text == "(") - (one.text == ")")
        deepest = max(deepest, depth)
    if deepest > DEEPEST:
        return None
    try:
        tree = sqlglot.parse_one(sql, dialect=DIALECT)
    except SqlglotError, RecursionError:
        return None
    return tree if isinstance(tree, (exp.Query, exp.Paren)) else None


def table_names(tree: exp.Expr, schema: str) -> set[str]:
    """The tables in the own database that the query names, without its own WITH parts."""
    own = {one.alias_or_name.lower() for one in tree.find_all(exp.CTE)}
    return {
        one.name
        for one in tree.find_all(exp.Table)
        if one.name and (one.db == schema or (not one.db and one.name.lower() not in own))
    }


def gather(tree: exp.Expr | None, tables: dict[str, Table], schema: str) -> Facts:
    if tree is None:
        return Facts()
    facts = Facts(tree)
    body = tree.unnest()
    facts.is_limited = any(True for _ in tree.find_all(exp.Limit))
    facts.is_ordered = body.args.get("order") is not None
    facts.is_random = any(one.find(exp.Rand) for one in tree.find_all(exp.Order))
    offset = body.args.get("offset")
    if offset is not None and isinstance(offset.expression, exp.Literal):
        facts.offset = int(offset.expression.this) if offset.expression.is_int else 0
    try:
        scopes = traverse_scope(tree)
    except SqlglotError, RecursionError:
        return Facts()
    for scope in scopes:
        if isinstance(scope.expression, exp.Select):
            reader = Reader(scope, tables, schema)
            facts.uses.extend(reader.uses.values())
            facts.outside.extend(reader.outside)
    return facts


class Reader:
    """Reads one SELECT."""

    def __init__(self, scope: Scope, tables: dict[str, Table], schema: str) -> None:
        self.select = scope.expression
        self.uses: dict[str, Use] = {}
        self.outside: list[str] = []
        self.sources = {name.lower() for name in scope.sources}
        for name, source in scope.sources.items():
            if not isinstance(source, exp.Table):
                continue
            known = tables.get(source.name.lower())
            if (source.db and source.db != schema) or known is None or known.is_view:
                self.outside.append(source.name)
                continue
            self.uses[name.lower()] = Use(name, known)
        self.is_sure = len(self.uses) == len(self.sources)
        self._columns()
        self._conditions()
        self._order()

    def find(self, node: exp.Expr | None) -> tuple[Use, Column] | None:
        """The table and column of a plain column, when it is one of this SELECT."""
        while isinstance(node, WRAPPERS):
            node = node.this
        if not isinstance(node, exp.Column) or node.args.get("db"):
            return None
        if node.table:
            use = self.uses.get(node.table.lower())
            column = use.table.column(node.name) if use else None
            return (use, column) if use and column else None
        found = [
            (use, column) for use in self.uses.values() if (column := use.table.column(node.name))
        ]
        return found[0] if len(found) == 1 else None

    def is_fixed(self, node: exp.Expr) -> bool:
        """Whether a value is the same for every row of this SELECT."""
        if node.find(exp.Rand, exp.Uuid):
            return False
        for column in node.find_all(exp.Column):
            if column.table and column.table.lower() in self.sources:
                return False
            if column.table or column.find_ancestor(exp.Query) is not self.select:
                continue
            if self.find(column) or not self.is_sure:
                return False
        return True

    def _columns(self) -> None:
        for select in self.select.expressions:
            if isinstance(select, exp.Star):
                for use in self.uses.values():
                    use.needs_all = True
            elif isinstance(select, exp.Column) and isinstance(select.this, exp.Star):
                for use in self.uses.values():
                    use.needs_all = use.needs_all or use.alias.lower() == select.table.lower()
        for column in self.select.find_all(exp.Column):
            if found := self.find(column):
                found[0].needed.add(found[1].name.lower())
            elif not self.is_sure and not column.table:
                for use in self.uses.values():
                    use.needs_all = True

    def _conditions(self) -> None:
        where = self.select.args.get("where")
        if where is not None:
            self._each(where.this, set(self.uses))
        for join in self.select.args.get("joins") or []:
            on = join.args.get("on")
            joined = join.alias_or_name.lower()
            served = set(self.uses)
            if join.side == "LEFT":
                served = {joined}
            elif join.side == "RIGHT":
                served -= {joined}
            if on is not None:
                self._each(on, served)
            for name in join.args.get("using") or []:
                for use in self.uses.values():
                    if use.table.column(name.name):
                        add(use.joins, name.name.lower())

    def _each(self, condition: exp.Expr, served: set[str]) -> None:
        for one in conjuncts(condition):
            is_known = (self._either if isinstance(one, exp.Or) else self._one)(one, served)
            owners = {id(found[0]): found[0] for found in self._owners(one)}
            for use in owners.values():
                use.is_compared = True
            if len(owners) == 1 and not is_known:
                [use] = owners.values()
                if use.alias.lower() in served:
                    use.unserved.append(one)

    def _owners(self, node: exp.Expr) -> Iterator[tuple[Use, Column]]:
        for column in node.find_all(exp.Column):
            if column.find_ancestor(exp.Query) is self.select and (found := self.find(column)):
                yield found

    def _one(self, condition: exp.Expr, served: set[str]) -> bool:
        """Places a condition, and tells whether it could."""
        is_known = False
        for column, place in self._served(condition):
            use, found = column
            is_known = True
            if use.alias.lower() in served:
                add(getattr(use, place), found.name.lower())
        for use, hidden in self._hidden(condition):
            is_known = True
            if use.alias.lower() in served and hidden not in use.hidden:
                use.hidden.append(hidden)
        return is_known

    def _served(self, node: exp.Expr) -> Iterator[tuple[tuple[Use, Column], str]]:
        """The columns that an index can find the rows of a condition by."""
        if isinstance(node, COMPARISONS):
            yield from self._compared(node)
            return
        if isinstance(node, (exp.Not, exp.NEQ)):
            yield from self._denied(node)
            return
        found = self.find(node.this) if isinstance(node.this, exp.Column) else None
        if found is None:
            return
        if isinstance(node, exp.In) and node.args.get("query"):
            yield found, "joins"
        elif isinstance(node, exp.In):
            if not any(self._mismatch(found[1], one) for one in node.expressions):
                yield found, "equal" if len(node.expressions) == 1 else "several"
        elif isinstance(node, exp.Between):
            if not self._mismatch(found[1], node.args["low"]):
                yield found, "ranges"
        elif isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
            yield found, "equal"
        elif isinstance(node, exp.Like) and not has_wildcard_first(node):
            yield from [(found, "ranges")] * self.is_fixed(node.expression)

    def _denied(self, node: exp.Expr) -> Iterator[tuple[tuple[Use, Column], str]]:
        """IS NOT NULL, <> and NOT IN, which are ranges with a hole in them."""
        inner = node.this if isinstance(node, exp.Not) else node
        found = self.find(inner.this) if isinstance(inner.this, exp.Column) else None
        if found is None or not isinstance(inner, (exp.NEQ, exp.In, exp.Is)):
            return
        if inner.args.get("query") or isinstance(inner, exp.NEQ) is isinstance(node, exp.Not):
            return
        values = inner.expressions or [inner.expression]
        if not any(self._mismatch(found[1], one) or not self.is_fixed(one) for one in values):
            yield found, "unequal"

    def _compared(self, node: exp.Expr) -> Iterator[tuple[tuple[Use, Column], str]]:
        is_equal = isinstance(node, (exp.EQ, exp.NullSafeEQ))
        sides = (node.this, node.expression)
        for side, other in (sides, sides[::-1]):
            found = self.find(side) if isinstance(side, exp.Column) else None
            if found is None or self._mismatch(found[1], other):
                continue
            if self.is_fixed(other):
                yield found, "equal" if is_equal else "ranges"
            elif is_equal and self._in_another(found[0], other):
                yield found, "joins"

    def _in_another(self, use: Use, other: exp.Expr) -> bool:
        """Whether a value comes from other tables only."""
        owners = [self.find(one) for one in other.find_all(exp.Column)]
        return bool(owners) and not any(one and one[0] is use for one in owners)

    def _mismatch(self, column: Column, other: exp.Expr) -> Hidden | None:
        """Whether the server has to turn every value of a text column into something else."""
        if not column.is_text:
            return None
        if is_number(other):
            return Hidden(column, other, Obstacle.NUMBER)
        found = self.find(other) if isinstance(other, exp.Column) else None
        if found is None:
            return None
        partner = found[1]
        if partner.type in NUMBERS:
            return Hidden(column, other, Obstacle.NUMBER, f"{found[0].alias}.{partner.name}")
        if loses(column, partner):
            return Hidden(column, other, Obstacle.COLLATION, f"{found[0].alias}.{partner.name}")
        return None

    def _hidden(self, node: exp.Expr) -> Iterator[tuple[Use, Hidden]]:
        if isinstance(node, exp.Like) and has_wildcard_first(node):
            if found := self.find(node.this):
                yield found[0], Hidden(found[1], node, Obstacle.WILDCARD)
            return
        if not isinstance(node, (*COMPARISONS, exp.In, exp.Between)):
            return
        sides = [node.this]
        if isinstance(node, COMPARISONS):
            sides.append(node.expression)
        others = [node.expression, node.this] if len(sides) > 1 else [node.args.get("low")]
        if isinstance(node, exp.In):
            others = list(node.expressions[:1]) or [None]
        for side, other in zip(sides, others, strict=True):
            if isinstance(side, exp.Column):
                found = self.find(side)
                mismatch = self._mismatch(found[1], other) if found and other else None
                if found and mismatch:
                    yield (
                        found[0],
                        Hidden(found[1], node, mismatch.obstacle, mismatch.other),
                    )
            elif not side.find(exp.Query, exp.AggFunc):
                inside = {
                    (found[0].alias, found[1].name): found
                    for one in side.find_all(exp.Column)
                    if (found := self.find(one))
                }
                if len(inside) == 1 and not isinstance(side, exp.Tuple):
                    [found] = inside.values()
                    yield found[0], Hidden(found[1], node, Obstacle.WRAPPED)

    def _either(self, condition: exp.Expr, served: set[str]) -> bool:
        branches = [
            [
                (use, column.name.lower(), place)
                for one in conjuncts(branch)
                for (use, column), place in self._served(one)
                if use.alias.lower() in served and place in {"equal", "several", "ranges"}
            ]
            for branch in disjuncts(condition)
        ]
        if not all(branches):
            return False
        is_known = False
        for use in self.uses.values():
            columns = [[name for owner, name, _ in one if owner is use] for one in branches]
            if not all(columns):
                continue
            is_known = True
            if len({one[0] for one in columns}) == 1:
                add(use.several, columns[0][0])
            else:
                use.either.extend(one for one in columns if one not in use.either)
        return is_known

    def _order(self) -> None:
        group = self.select.args.get("group")
        order = self.select.args.get("order")
        is_limited = self.select.args.get("limit") is not None
        for use in self.uses.values():
            use.is_limited = is_limited
        if group is not None and not any(
            group.args.get(name) for name in ("rollup", "cube", "grouping_sets")
        ):
            self._place([(self._named(one), False) for one in group.expressions], "group")
        elif order is not None and not self.select.find(exp.AggFunc):
            self._place(
                [(self._named(one.this), bool(one.args.get("desc"))) for one in order.expressions],
                "order",
            )

    def _named(self, node: exp.Expr) -> exp.Expr:
        """What a number or an alias in ORDER BY and GROUP BY stands for."""
        selects = self.select.expressions
        if isinstance(node, exp.Literal) and node.is_int:
            place = int(node.this)
            chosen: exp.Expr = selects[place - 1] if 0 < place <= len(selects) else node
            return chosen.unalias()
        if isinstance(node, exp.Column) and not node.table:
            for one in selects:
                if isinstance(one, exp.Alias) and one.alias.lower() == node.name.lower():
                    return one.unalias()
        return node

    def _place(self, columns: list[tuple[exp.Expr, bool]], place: str) -> None:
        found = [
            (self.find(node) if isinstance(node, exp.Column) else None, is_down)
            for node, is_down in columns
        ]
        owners = {id(one[0]) for one, _ in found if one}
        if not found or None in [one for one, _ in found] or len(owners) != 1:
            return
        for one, is_down in found:
            if one is None:
                continue
            name = one[1].name.lower()
            if place == "group":
                add(one[0].group, name)
            elif name not in [seen for seen, _ in one[0].order]:
                one[0].order.append((name, is_down))


def add(names: list[str], name: str) -> None:
    if name not in names:
        names.append(name)


def conjuncts(node: exp.Expr) -> list[exp.Expr]:
    return pieces(node, exp.And)


def disjuncts(node: exp.Expr) -> list[exp.Expr]:
    return pieces(node, exp.Or)


def pieces(node: exp.Expr, kind: type[exp.Connector]) -> list[exp.Expr]:
    """The parts of a chain, from left to right. A chain can have thousands of them."""
    found: list[exp.Expr] = []
    waiting = [node]
    while waiting:
        one = waiting.pop().unnest()
        if isinstance(one, kind):
            waiting += [one.expression, one.this]
        else:
            found.append(one)
    return found


def is_number(node: exp.Expr) -> bool:
    if isinstance(node, (exp.Paren, exp.Neg)):
        return is_number(node.this)
    return isinstance(node, exp.Literal) and not node.is_string


def has_wildcard_first(node: exp.Like) -> bool:
    pattern = node.expression
    return isinstance(pattern, exp.Literal) and pattern.this[:1] in {"%", "_"}


def loses(column: Column, partner: Column) -> bool:
    """Whether the server compares by the rules of the partner, and not by those of the column."""
    if not (column.collation and partner.collation) or column.collation == partner.collation:
        return False
    if column.character_set != partner.character_set:
        wide = partner.character_set.startswith(("utf", "ucs"))
        return wide and column.character_set != "utf8mb4"
    return partner.collation.endswith("_bin") and not column.collation.endswith("_bin")
