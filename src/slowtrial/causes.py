"""Tells in words why a query reads more than it returns."""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise

from sqlglot import exp

from slowtrial.clean import mask
from slowtrial.facts import DIALECT, Facts, Hidden, Obstacle, Use
from slowtrial.lexer import code
from slowtrial.plan import Step
from slowtrial.schema import Index
from slowtrial.server import Reading

MANY = 1000
WASTE = 10
MOST_NAMES = 4
SMALL = 0.01


@dataclass(frozen=True, slots=True)
class Cause:
    code: str
    table: str
    text: str


def step_of(use: Use, steps: list[Step]) -> Step | None:
    found = [one for one in steps if one.table.lower() == use.alias.lower()]
    return found[0] if len(found) == 1 else None


def used(use: Use, step: Step | None) -> list[Index]:
    names = step.key.split(",") if step else []
    return [one for one in use.table.indexes if one.name in names]


def is_served(use: Use, column: str, step: Step | None) -> bool:
    """Whether the server found rows by this column in an index."""
    if step is None or step.reads_whole:
        return False
    return any(one.columns[0] == column.lower() for one in used(use, step))


def is_seen_through(one: Hidden) -> bool:
    """MariaDB turns a few functions into a range by itself, since 11.1."""
    return any(
        isinstance(side, (exp.TsOrDsToDate, exp.Cast, exp.Year, exp.Upper))
        for side in one.condition.iter_expressions()
    )


def hidden_in(facts: Facts, steps: list[Step], *, is_mariadb: bool) -> list[tuple[Use, Hidden]]:
    """The conditions that really keep an index out in this plan."""
    return [
        (use, one)
        for use in facts.uses
        for one in use.hidden
        if not (
            (one.obstacle is Obstacle.COLLATION or (is_mariadb and is_seen_through(one)))
            and is_served(use, one.column.name, step_of(use, steps))
        )
    ]


def shown(index: Index) -> str:
    return f"{index.name} ({', '.join(index.columns)})"


def usable(use: Use) -> list[Index]:
    return [one for one in use.table.indexes if one.kind == "BTREE" and not one.is_hidden]


def causes(
    sql: str,
    facts: Facts,
    steps: list[Step],
    reading: Reading | None,
    hidden: list[tuple[Use, Hidden]],
) -> list[Cause]:
    found = [Cause("hidden", use.alias, hidden_text(use, one)) for use, one in hidden]
    whole = list(of_whole(sql, facts, reading))
    for use in facts.uses:
        found.extend(of_table(use, step_of(use, steps), reading))
    if any(one.code == "hint" for one in whole):
        found = [one for one in found if one.code != "not-chosen"]
    found.extend(whole)
    unique = list(dict.fromkeys(found))
    if unique or reading is None:
        return unique
    if reading.rows <= max(MANY // WASTE, WASTE * reading.returned):
        return [Cause("little-waste", "", "it reads hardly more rows than it returns")]
    return []


def hidden_text(use: Use, hidden: Hidden) -> str:
    column = f"{use.alias}.{hidden.column.name}"
    behind = [one for one in usable(use) if one.columns[0] == hidden.column.name.lower()]
    index = f"index {shown(behind[0])}" if behind else "any index on it"
    condition = mask(hidden.condition.sql(dialect=DIALECT))
    match hidden.obstacle:
        case Obstacle.NUMBER:
            other = hidden.other or "a number"
            return f"{column} is text and is compared with {other}, which keeps {index} out"
        case Obstacle.COLLATION:
            return f"{column} and {hidden.other} have other collations, which keeps {index} out"
        case Obstacle.WILDCARD:
            return f"{column} is searched by a text that starts with a wildcard: no index finds it"
        case Obstacle.WRAPPED:
            return f"{condition} hides {column} from {index}"


def is_small(step: Step, reading: Reading) -> bool:
    """Whether a table is too small a part of the reading to be a reason."""
    return step.actual is not None and step.actual < SMALL * reading.rows


def of_table(use: Use, step: Step | None, reading: Reading | None) -> Iterator[Cause]:
    if step is None or (reading and is_small(step, reading)):
        return
    now = used(use, step)
    returned = reading.returned if reading else 0
    is_wasteful = step.actual is None or step.actual > max(MANY, WASTE * returned)
    if step.reads_whole and not (use.is_compared or use.joins):
        if not use.is_limited:
            yield Cause("everything", use.alias, f"it asks for every row of {use.table.name}")
    elif step.reads_whole and use.order and now and now[0].columns[0] == use.order[0][0]:
        yield Cause(
            "order-first",
            use.alias,
            f"it follows index {shown(now[0])} for the order, and drops every row that does not "
            f"match on the way",
        )
    elif step.reads_whole and (use.own or use.joins):
        yield from without_index(use)
    elif is_wasteful and now:
        yield from half_used(use, now[0])
    if is_wasteful:
        for one in use.unserved:
            condition = mask(one.sql(dialect=DIALECT))
            yield Cause("unserved", use.alias, f"no index can find the rows of {condition}")
    if "filesort" in step.extra and use.order and is_wasteful:
        names = ", ".join(name for name, _ in use.order)
        yield Cause(
            "sort",
            use.alias,
            f"it sorts: no index gives the matching rows of {use.alias} by {names}",
        )


def without_index(use: Use) -> Iterator[Cause]:
    """A table that is read as a whole. Only without conditions of its own a join counts."""
    asked = use.own or use.joins
    leading = [one for one in usable(use) if one.columns[0] in asked]
    behind = [one for one in usable(use) if set(one.columns[1:]) & set(asked)]
    if leading and use.either:
        yield Cause(
            "either", use.alias, f"the conditions joined by OR on {use.alias} have no index each"
        )
    elif leading:
        yield Cause(
            "not-chosen",
            use.alias,
            f"index {shown(leading[0])} fits and is not used: the server expects too many rows",
        )
    elif behind:
        yield Cause(
            "not-leading",
            use.alias,
            f"index {shown(behind[0])} starts with {behind[0].columns[0]}, "
            "and no condition can use that",
        )
    else:
        names = " or ".join(asked[:MOST_NAMES])
        yield Cause("no-index", use.alias, f"no index on {use.table.name} starts with {names}")


def half_used(use: Use, index: Index) -> Iterator[Cause]:
    left = [name for name in use.own if name not in index.columns]
    ranges = [name for name in index.columns if name in use.ranges]
    after = index.columns[index.columns.index(ranges[0]) + 1 :] if ranges else ()
    late = [name for name in after if name in use.equal]
    if late:
        yield Cause(
            "after-range",
            use.alias,
            f"in index {shown(index)} the range on {ranges[0]} comes before {', '.join(late)}, "
            "which cannot narrow it any more",
        )
    elif left:
        yield Cause(
            "half",
            use.alias,
            f"index {shown(index)} finds the rows, and {', '.join(left)} is checked one by one",
        )


def of_whole(sql: str, facts: Facts, reading: Reading | None) -> Iterator[Cause]:
    if facts.offset and (reading is None or facts.offset > reading.returned):
        yield Cause("offset", "", f"it reads {facts.offset:,} rows first to skip them (OFFSET)")
    if facts.is_random:
        yield Cause("random", "", "it gives every row a random number and sorts by it")
    found = code(sql)
    for one, after in pairwise(found):
        if one.is_word("FORCE", "USE", "IGNORE") and after.is_word("INDEX", "KEY"):
            yield Cause(
                "hint", "", f"{one.text.upper()} INDEX in the query decides which index is used"
            )
