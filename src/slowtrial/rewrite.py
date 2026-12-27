"""Writes a condition in a way that an index can serve, with the same rows as the result."""

import re
from dataclasses import dataclass
from datetime import date

from sqlglot import exp

from slowtrial.clean import mask
from slowtrial.facts import DIALECT, Facts, Hidden, Obstacle, Use, parse
from slowtrial.lexer import Kind, Token, code
from slowtrial.schema import MOMENTS, WHOLE_NUMBERS, Column

FLIPPED = {"=": "=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}
SIGNS: dict[type[exp.Expr], str] = {
    exp.EQ: "=",
    exp.LT: "<",
    exp.GT: ">",
    exp.LTE: "<=",
    exp.GTE: ">=",
}
FORMATS = {
    "%Y-%m-%d": (re.compile(r"\d{4}-\d{2}-\d{2}"), "", "DAY"),
    "%Y-%m": (re.compile(r"\d{4}-\d{2}"), "-01", "MONTH"),
    "%Y": (re.compile(r"\d{4}"), "-01-01", "YEAR"),
}
FURTHEST = 60
# After these the calendar of the server ends, and one more is NULL.
LAST = {"DAY": "9999-12-31", "MONTH": "9999-12", "YEAR": "9999"}
HINTS = {"USE", "FORCE"}
OUTSIDE = "SELECT 1 FROM t WHERE"
OWN_CAPITALS = ("_tr_", "turkish")


@dataclass(frozen=True, slots=True)
class Change:
    """A condition before and after, with question marks for the values."""

    before: str
    after: str
    start: int
    end: int
    text: str


@dataclass(frozen=True, slots=True)
class Rewrite:
    text: str
    shown: str
    changes: tuple[Change, ...]
    is_stricter: bool = False


def rewrites(sql: str, facts: Facts, hidden: list[tuple[Use, Hidden]]) -> list[Rewrite]:
    """At most two: one that always has the same result, and one that compares as text."""
    exact: list[Change] = unhinted(sql)
    stricter: list[Change] = []
    months = pairs(sql, facts) if hidden else []
    exact.extend(months)
    for _, one in hidden:
        span = locate(sql, one.condition)
        if span is None or any(done.start <= span[0] < done.end for done in months):
            continue
        if one.obstacle is Obstacle.NUMBER and not one.other:
            text = as_text(sql[span[0] : span[1]])
            shown = mask(text).replace("?", "'?'")
            stricter.append(Change(mask(sql[slice(*span)]), shown, *span, text))
        elif one.obstacle is Obstacle.WRAPPED and (made := unwrap(sql, one)):
            text, shown = made
            exact.append(Change(mask(sql[slice(*span)]), shown, *span, text))
    found: list[Rewrite] = []
    if exact:
        found.append(Rewrite(apply(sql, exact), show(sql, exact), tuple(exact)))
    if stricter:
        both = [*exact, *stricter]
        found.append(Rewrite(apply(sql, both), show(sql, both), tuple(both), is_stricter=True))
    return [one for one in found if parse(one.text) is not None]


def apply(sql: str, changes: list[Change]) -> str:
    for change in sorted(changes, key=lambda one: one.start, reverse=True):
        sql = sql[: change.start] + change.text + sql[change.end :]
    return sql


def show(sql: str, changes: list[Change]) -> str:
    """The rewritten query with question marks for its values, and not for what is new in it."""
    text = ""
    place = 0
    for change in sorted(changes, key=lambda one: one.start):
        text += spaced(sql[place : change.start]) + change.after
        place = change.end
    return " ".join((text + spaced(sql[place:])).split())


def spaced(sql: str) -> str:
    """Keeps the space at both ends, which mask takes away."""
    before, after = sql[:1].isspace(), sql[-1:].isspace()
    return f"{' ' * before}{mask(sql)}{' ' * after}"


def locate(sql: str, node: exp.Expr) -> tuple[int, int] | None:
    """Where a condition stands: the shortest text around its columns that reads as the same."""
    marks = [
        (one.meta["start"], one.meta["end"])
        for one in node.find_all(exp.Identifier)
        if "start" in one.meta
    ]
    if not marks:
        return None
    found = code(sql)
    low = min(start for start, _ in marks)
    high = max(end for _, end in marks)
    first = max(place for place, one in enumerate(found) if one.start <= low)
    last = min(place for place, one in enumerate(found) if one.end > high)
    for start in range(first, max(-1, first - FURTHEST), -1):
        depth = depth_of(found[start:last])
        for end in range(last, min(len(found), last + FURTHEST)):
            depth += depth_of(found[end : end + 1])
            if depth == 0 and reads_as(sql[found[start].start : found[end].end], node):
                return found[start].start, found[end].end
    return None


def depth_of(found: list[Token]) -> int:
    return sum((one.text == "(") - (one.text == ")") for one in found)


def reads_as(text: str, node: exp.Expr) -> bool:
    return parse_condition(text) == node


def parse_condition(text: str) -> exp.Expr | None:
    tree = parse(f"{OUTSIDE} {text}")
    where = tree.args.get("where") if tree is not None else None
    if where is None or tree is None or set(filled(tree)) != {"expressions", "from_", "where"}:
        return None
    condition: exp.Expr = where.this
    return condition


def filled(tree: exp.Expr) -> list[str]:
    return [name for name, value in tree.args.items() if value]


def unhinted(sql: str) -> list[Change]:
    """Takes USE INDEX and FORCE INDEX away, which keep every other index out."""
    found = code(sql)
    changes: list[Change] = []
    for place, one in enumerate(found[:-2]):
        if one.is_word(*HINTS) and found[place + 1].is_word("INDEX", "KEY"):
            end = place
            while end < len(found) and found[end].text != ")":
                end += 1
            if end < len(found):
                span = (one.start, found[end].end)
                changes.append(Change(mask(sql[slice(*span)]), "", *span, ""))
    return changes


def as_text(condition: str) -> str:
    pieces: list[str] = []
    place = 0
    for one in code(condition):
        if one.kind is Kind.NUMBER:
            pieces += [condition[place : one.start], f"'{one.text}'"]
            place = one.end
    return "".join(pieces) + condition[place:]


type Condition = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Side:
    """A comparison of something made of one column with a value."""

    sql: str
    name: str
    column: Column
    inner: exp.Expr
    node: exp.Expr
    sign: str
    other: exp.Expr


def unwrap(sql: str, hidden: Hidden) -> Condition | None:
    """The condition on the bare column, as SQL and with question marks for the values."""
    node = hidden.condition
    if isinstance(node, exp.Between):
        low = unwrap_one(sql, hidden, node.this, ">=", node.args["low"])
        high = unwrap_one(sql, hidden, node.this, "<=", node.args["high"])
        return (f"{low[0]} AND {high[0]}", f"{low[1]} AND {high[1]}") if low and high else None
    sign = SIGNS.get(type(node))
    if sign is None:
        return None
    if names(node.this, hidden.column):
        return unwrap_one(sql, hidden, node.this, sign, node.expression)
    return unwrap_one(sql, hidden, node.expression, FLIPPED[sign], node.this)


def names(node: exp.Expr, column: Column) -> bool:
    return any(one.name.lower() == column.name.lower() for one in node.find_all(exp.Column))


def unwrap_one(
    sql: str, hidden: Hidden, node: exp.Expr, sign: str, other: exp.Expr
) -> Condition | None:
    inner = next(iter(node.find_all(exp.Column)))
    name = written(sql, inner)
    if name is None:
        return None
    side = Side(sql, name, hidden.column, inner, node, sign, other)
    ways = (uncased, moved, dated, yeared, formatted)
    return next((made for one in ways if (made := one(side))), None)


def bare(node: exp.Expr) -> exp.Expr:
    while isinstance(node, (exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.Paren)):
        node = node.this
    return node


def written(sql: str, column: exp.Expr) -> str | None:
    marks = [one.meta for one in column.find_all(exp.Identifier) if "start" in one.meta]
    if not marks:
        return None
    return sql[min(one["start"] for one in marks) : max(one["end"] for one in marks) + 1]


def is_text(node: exp.Expr) -> bool:
    return isinstance(node, exp.Literal) and bool(node.is_string)


def is_year(node: exp.Expr) -> bool:
    return isinstance(node, exp.Literal) and re.fullmatch(r"[1-9]\d{3}", node.this) is not None


def is_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) is not None


def uncased(side: Side) -> Condition | None:
    """LOWER(x) = 'a' where the collation does not tell capitals apart anyway."""
    collation = side.column.collation
    if (
        isinstance(side.node, (exp.Lower, exp.Upper))
        and side.node.this is side.inner
        and side.sign == "="
        and "_ci" in collation
        and not any(one in collation for one in OWN_CAPITALS)
        and is_text(side.other)
    ):
        return f"{side.name} = {side.other.sql(dialect=DIALECT)}", f"{side.name} = ?"
    return None


def dated(side: Side) -> Condition | None:
    """DATE(x) = '2026-09-17'."""
    node, other = side.node, side.other
    is_wrapped = isinstance(node, exp.TsOrDsToDate) or (
        isinstance(node, exp.Cast) and bool(node.to.is_type(exp.DType.DATE))
    )
    if not is_wrapped or node.this is not side.inner:
        return None
    if is_text(other) and is_date(other.this):
        value, shown = f"'{other.this}'", "?"
    elif isinstance(other, exp.CurrentDate) and other.this is None:
        value = shown = "CURRENT_DATE"
    else:
        return None
    if side.column.type == "date":
        return f"{side.name} {side.sign} {value}", f"{side.name} {side.sign} {shown}"
    return ranged(side, value, shown, "DAY") if side.column.type in MOMENTS else None


def yeared(side: Side) -> Condition | None:
    """YEAR(x) = 2026."""
    if (
        isinstance(side.node, exp.Year)
        and bare(side.node.this) is side.inner
        and side.column.type in {*MOMENTS, "date"}
        and is_year(side.other)
    ):
        return ranged(side, f"'{side.other.this}-01-01'", "'?-01-01'", "YEAR")
    return None


def formatted(side: Side) -> Condition | None:
    """DATE_FORMAT(x, '%Y-%m') = '2026-09'."""
    if (
        not isinstance(side.node, exp.TimeToStr)
        or bare(side.node.this) is not side.inner
        or side.sign != "="
        or side.column.type not in {*MOMENTS, "date"}
        or not is_text(side.other)
    ):
        return None
    span = locate(side.sql, side.node)
    texts = [one for one in code(side.sql[slice(*span)]) if one.kind is Kind.STRING] if span else []
    form = FORMATS.get(texts[0].text[1:-1]) if len(texts) == 1 else None
    if form is None:
        return None
    pattern, rest, unit = form
    first = side.other.this + rest
    if not pattern.fullmatch(side.other.this) or not is_date(first):
        return None
    return ranged(side, f"'{first}'", f"'?{rest}'", unit)


def ranged(side: Side, value: str, shown: str, unit: str) -> Condition | None:
    """A range from the first moment of a day, month or year to the first of the next one."""
    is_last = value.startswith(f"'{LAST[unit]}")
    if is_last and side.sign in {">", "<="}:
        return None

    def write(first: str) -> str:
        after = f"{first} + INTERVAL 1 {unit}"
        return {
            "=": f"{side.name} >= {first}" + ("" if is_last else f" AND {side.name} < {after}"),
            ">=": f"{side.name} >= {first}",
            "<": f"{side.name} < {first}",
            ">": f"{side.name} >= {after}",
            "<=": f"{side.name} < {after}",
        }[side.sign]

    return write(value), write(shown)


def moved(side: Side) -> Condition | None:
    """Takes a whole number from the side of the column to the other side."""
    node, value = side.node, whole(side.other)
    if not isinstance(node, (exp.Add, exp.Sub)) or side.column.type not in WHOLE_NUMBERS:
        return None
    left, right = whole(node.this), whole(node.expression)
    if value is None:
        return None
    if right is not None and node.this is side.inner:
        value += right if isinstance(node, exp.Sub) else -right
    elif left is not None and node.expression is side.inner and isinstance(node, exp.Add):
        value -= left
    else:
        return None
    return f"{side.name} {side.sign} {value}", f"{side.name} {side.sign} ?"


def whole(node: exp.Expr) -> int | None:
    if isinstance(node, exp.Neg):
        inner = whole(node.this)
        return None if inner is None else -inner
    if isinstance(node, exp.Literal) and not node.is_string and node.is_int:
        return int(node.this)
    return None


def pairs(sql: str, facts: Facts) -> list[Change]:
    """YEAR(x) = 2026 AND MONTH(x) = 9 as one range, when the two stand next to each other."""
    if facts.tree is None:
        return []
    known = {id(one.condition): one for use in facts.uses for one in use.hidden}
    changes: list[Change] = []
    for both in facts.tree.find_all(exp.And):
        ends = [last(both.this), both.expression]
        if not all(id(one) in known for one in ends):
            continue
        year, month = part(ends, exp.Year), part(ends, exp.Month)
        span = around(sql, *ends)
        if year is None or month is None or span is None:
            continue
        name, number = written(sql, year[0]), whole(month[1])
        column = known[id(ends[0])].column
        if (
            name is None
            or year[0] != month[0]
            or column.type not in {*MOMENTS, "date"}
            or not is_year(year[1])
            or number not in range(1, 13)
        ):
            continue
        side = Side(sql, name, column, year[0], year[0], "=", year[1])
        if made := ranged(side, f"'{year[1].this}-{number:02}-01'", "'?-?-01'", "MONTH"):
            changes.append(Change(mask(sql[slice(*span)]), made[1], *span, made[0]))
    return changes


def part(ends: list[exp.Expr], kind: type[exp.Expr]) -> tuple[exp.Expr, exp.Expr] | None:
    """The column in YEAR(x) = 2026 and the value, whichever side they are on."""
    for one in ends:
        if isinstance(one, exp.EQ):
            for side, other in ((one.this, one.expression), (one.expression, one.this)):
                if isinstance(side, kind) and isinstance(bare(side.this), exp.Column):
                    return bare(side.this), other
    return None


def last(node: exp.Expr) -> exp.Expr:
    return node.expression if isinstance(node, exp.And) else node


def around(sql: str, first: exp.Expr, second: exp.Expr) -> tuple[int, int] | None:
    one, other = locate(sql, first), locate(sql, second)
    if one is None or other is None:
        return None
    between = [token.text.upper() for token in code(sql[one[1] : other[0]])]
    return (one[0], other[1]) if between in (["AND"], ["&&"]) else None
