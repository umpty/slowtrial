"""How the server carries a query out, for MySQL and MariaDB in one form."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace

from slowtrial.errors import LimitError, StopError
from slowtrial.server import Server

EXPLAIN = "EXPLAIN FORMAT=TRADITIONAL"
WHOLE = {"ALL", "index"}
TREE_LINE = re.compile(
    r"^\s*-> (?P<how>[^()]*?) on (?P<table>.+?)(?: using (?P<key>.+?))?(?=\s+\(|\s+over |\s*$)"
)
TREE_COUNT = re.compile(
    r"\(actual time=\S+ rows=(?P<rows>[\d.e+]+) loops=(?P<loops>[\d.e+]+)\)|\(never executed\)"
)


@dataclass(frozen=True, slots=True)
class Step:
    """One table in the plan."""

    table: str
    access: str
    key: str
    key_length: str
    rows: int | None
    extra: str
    select: str
    actual: int | None = None

    @property
    def reads_whole(self) -> bool:
        return self.access in WHOLE

    @property
    def shape(self) -> tuple[str, str, str]:
        return self.table.lower(), self.access.lower(), self.key.lower()


def step(row: dict[str, str]) -> Step:
    rows = re.match(r"\d+", row.get("rows", ""))
    return Step(
        table=row.get("table", ""),
        access=row.get("type", ""),
        key=row.get("key", ""),
        key_length=row.get("key_len", ""),
        rows=int(rows[0]) if rows else None,
        extra=row.get("extra", ""),
        select=row.get("select_type", ""),
    )


def explain(server: Server, sql: str) -> list[Step]:
    return [one for row in server.explain(EXPLAIN, sql) if (one := step(row)).table]


def observe(server: Server, sql: str, steps: list[Step]) -> list[Step]:
    """Adds how many rows each table gave. The query runs once more for it."""
    try:
        rows = server.explain(server.discard, sql)
        text = "\n".join(cell for row in rows for cell in row.values())
        seen = summed(from_json(json.loads(text)) if server.is_mariadb else from_tree(text))
    except LimitError, StopError, ValueError:
        return steps
    names = [one.table for one in steps]
    return [
        replace(one, actual=round(seen[one.table]))
        if one.table in seen and names.count(one.table) == 1
        else one
        for one in steps
    ]


def summed(found: Iterator[tuple[str, float]]) -> dict[str, float]:
    seen: dict[str, float] = {}
    for name, rows in found:
        seen[name] = seen.get(name, 0) + rows
    return seen


def from_tree(text: str) -> Iterator[tuple[str, float]]:
    for line in text.splitlines():
        place, count = TREE_LINE.match(line), TREE_COUNT.search(line)
        if place and count:
            yield place["table"], float(count["rows"] or 0) * float(count["loops"] or 0)


def from_json(node: object) -> Iterator[tuple[str, float]]:
    if isinstance(node, list):
        for one in node:
            yield from from_json(one)
    elif isinstance(node, dict):
        name = node.get("table_name")
        if isinstance(name, str) and "r_rows" in node:
            yield name, float(node["r_rows"] or 0) * float(node.get("r_loops") or 0)
        for one in node.values():
            yield from from_json(one)


def pasted(text: str) -> list[Step]:
    """Reads what a client printed for EXPLAIN: with tabs, in a box, or with \\G."""
    lines = [line for line in text.splitlines() if line.strip()]
    if any(re.match(r"\*{5,}", line.strip()) for line in lines):
        rows = list(standing(lines))
    else:
        cells = [
            [cell.strip() for cell in line.strip().strip("|").split("|")]
            if line.lstrip().startswith("|")
            else line.split("\t")
            for line in lines
            if not re.fullmatch(r"\s*\+[-+]+\+?\s*", line)
        ]
        start = next(
            (place for place, row in enumerate(cells) if row[0].strip().lower() == "id"), None
        )
        if start is None:
            raise StopError(
                "the plan is not one that EXPLAIN prints as a table: "
                'make it with mysql --batch --execute "EXPLAIN ..."'
            )
        names = [name.strip().lower() for name in cells[start]]
        rows = [
            dict(zip(names, map(absent, row), strict=True))
            for row in cells[start + 1 :]
            if len(row) == len(names)
        ]
    found = [step(row) for row in rows if row.get("table")]
    if not found or not all(one.access for one in found if not one.table.startswith("<")):
        raise StopError("the plan holds no table with the way it is read")
    return found


def absent(cell: str) -> str:
    return "" if cell.strip() in {"NULL", "\\N"} else cell.strip()


def standing(lines: list[str]) -> Iterator[dict[str, str]]:
    row: dict[str, str] = {}
    for line in lines:
        if re.match(r"\*{5,}", line.strip()):
            if row:
                yield row
            row = {}
        elif ":" in line:
            name, _, cell = line.partition(":")
            row[name.strip().lower()] = absent(cell)
    if row:
        yield row


def differences(here: list[Step], there: list[Step]) -> list[str]:
    """Where the plan of the copy and that of production part."""

    def told(one: Step) -> str:
        return f"{one.access} on {one.table}" + (f" with index {one.key}" if one.key else "")

    if [one.shape for one in here] == [one.shape for one in there]:
        return []
    ours, theirs = {one.shape for one in here}, {one.shape for one in there}
    only_here = [told(one) for one in here if one.shape not in theirs]
    only_there = [told(one) for one in there if one.shape not in ours]
    if not only_here and not only_there:
        return ["the tables are read in another order"]
    return [f"only on the copy: {one}" for one in only_here] + [
        f"only in the plan given: {one}" for one in only_there
    ]
