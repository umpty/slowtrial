"""Which indexes are worth a trial."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace

from slowtrial.facts import Facts, Use
from slowtrial.schema import LARGE, PREFIX, WITHOUT_INDEX, Part, Table
from slowtrial.server import quote

WIDEST = 6
LONGEST_NAME = 64


@dataclass(frozen=True, slots=True)
class NewIndex:
    """An index that does not exist yet."""

    table: str
    parts: tuple[Part, ...]
    is_wide: bool = field(default=False, compare=False)

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(one.column.lower() for one in self.parts)

    @property
    def shown(self) -> str:
        return f"{self.table} ({', '.join(map(part_text, self.parts))})"

    def create(self, name: str, hidden: str = "") -> str:
        parts = ", ".join(part_text(one, quote) for one in self.parts)
        return f"CREATE INDEX {quote(name)} ON {quote(self.table)} ({parts}){hidden}"

    def name(self, taken: Iterable[str]) -> str:
        """A name that says what is in it and that the table does not have yet."""
        used = {one.lower() for one in taken}
        base = "_".join(self.columns)[: LONGEST_NAME - 3]
        names = (base if number == 1 else f"{base}_{number}" for number in range(1, len(used) + 2))
        return next(one for one in names if one.lower() not in used)


type Idea = tuple[NewIndex, ...]


def part_text(part: Part, write: Callable[[str], str] = str) -> str:
    prefix = f"({part.prefix})" if part.prefix else ""
    return f"{write(part.column)}{prefix}{' DESC' if part.is_descending else ''}"


def ideas(facts: Facts, weights: dict[str, int], has_descending: bool) -> list[Idea]:
    """Ideas for the tables that are read most come first."""
    uses = sorted(facts.uses, key=lambda one: -weights.get(one.alias.lower(), 0))
    found: list[Idea] = []
    rounds = [list(of_use(use, has_descending)) for use in uses]
    for place in range(max(map(len, rounds), default=0)):
        for one in rounds:
            if place < len(one) and one[place] not in found:
                found.append(one[place])
    return found


def of_use(use: Use, has_descending: bool) -> Iterator[Idea]:
    table = use.table
    if any(set(one.columns) <= set(use.equal) for one in table.indexes if one.is_unique):
        return
    equal = familiar(table, use.equal)
    joined = [name for name in use.joins if name not in equal]
    if any(set(one.columns) <= {*equal, *joined} for one in table.indexes if one.is_unique):
        joined = []
    several = [name for name in use.several if name not in equal]
    ranges = [name for name in [*use.ranges, *use.unequal] if name not in equal]
    order = [one for one in use.order if one[0] not in equal]
    shapes: list[tuple[list[str], list[tuple[str, bool]]]] = []
    if order:
        shapes.append((equal, order))
    if joined:
        shapes.append(([*equal, *joined, *several, *ranges[:1]], []))
    shapes += [([*equal, *several, name], []) for name in ranges]
    if equal or several:
        shapes.append(([*equal, *several], []))
    if use.group:
        shapes.append(([*equal, *(name for name in use.group if name not in equal)], []))
    made = [index for names, last in shapes if (index := build(table, names, last, has_descending))]
    new = [one for one in dict.fromkeys(made) if not exists(table, one)]
    yield from ((one,) for one in new)
    if use.either:
        branches = [build(table, one[:1], [], has_descending) for one in use.either]
        missing = [one for one in dict.fromkeys(branches) if one and not exists(table, one)]
        if missing and all(branches):
            yield tuple(missing)
    if made and (wide := covering(use, made[0])) and not exists(table, wide):
        yield (wide,)


def familiar(table: Table, names: list[str]) -> list[str]:
    """Follows an index that is there already, which the new one can then replace."""
    for index in table.indexes:
        start = [name for name in index.columns if name in names]
        if index.name != "PRIMARY" and start and list(index.columns) == start:
            return [*start, *(name for name in names if name not in start)]
    return names


def build(
    table: Table, names: list[str], order: list[tuple[str, bool]], has_descending: bool
) -> NewIndex | None:
    directions = {is_down for _, is_down in order}
    if len(directions) > 1 and not has_descending:
        return None
    parts: list[Part] = []
    room = table.key_bytes
    for name in dict.fromkeys([*names, *(one for one, _ in order)]):
        column = table.column(name)
        if column is None or column.type in WITHOUT_INDEX:
            return None
        prefix = None
        if not 0 < column.width <= room:
            if order or not (column.is_text or column.type in LARGE or column.length):
                return None
            each = max(1, column.bytes // max(1, column.length)) if column.length else 1
            prefix = min(PREFIX, room // max(each, 1))
            if prefix < 1:
                return None
            room -= prefix * each
        else:
            room -= column.width
        is_down = len(directions) > 1 and dict(order).get(name, False)
        parts.append(Part(column.name, prefix, is_down))
    while len(parts) > 1 and (parts[-1].column.lower(),) == table.primary:
        parts.pop()
    if not parts or tuple(one.column.lower() for one in parts) == table.primary:
        return None
    return NewIndex(table.name, tuple(parts))


def covering(use: Use, index: NewIndex) -> NewIndex | None:
    """The same index with everything the query needs in it, so that the table is not read."""
    rest = sorted(use.needed - set(index.columns) - set(use.table.primary))
    if (
        use.needs_all
        or not rest
        or len(index.parts) + len(rest) > WIDEST
        or any(one.prefix or one.is_descending for one in index.parts)
    ):
        return None
    made = build(use.table, [*index.columns, *rest], [], has_descending=False)
    if made is None or any(one.prefix for one in made.parts):
        return None
    return replace(made, is_wide=True)


def exists(table: Table, index: NewIndex) -> bool:
    backwards = tuple(replace(one, is_descending=not one.is_descending) for one in index.parts)
    return any(
        one.kind == "BTREE"
        and not one.is_hidden
        and one.parts[: len(index.parts)] in {index.parts, backwards}
        for one in table.indexes
    )


def doubles(table: Table, index: NewIndex) -> list[str]:
    """Indexes that are not needed any more when this one is there."""
    return [
        one.name
        for one in table.indexes
        if not one.is_unique
        and one.kind == "BTREE"
        and len(one.parts) < len(index.parts)
        and one.parts == index.parts[: len(one.parts)]
    ]
