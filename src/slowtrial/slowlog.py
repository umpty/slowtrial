"""Reads slow query logs and counts what the queries in them cost, by shape."""

import re
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from slowtrial.clean import clean, masked
from slowtrial.lexer import Kind, Token, capital, is_doubtful, tokens
from slowtrial.words import counted, seconds

STARTED = re.compile(r".*, Version: .*started with:\s*$")
HEADER = re.compile(r"# (?:Time: |User@Host: )")
FIGURES = re.compile(r"# Query_time: ")
FIGURE = re.compile(r"\b(Query_time|Rows_sent|Rows_examined): (\d+(?:\.\d+)?)")
COMMAND = re.compile(r"# administrator command: (.*?);?\s*$")
PREAMBLE = re.compile(r"\s*(?:USE\s[^;]*;|SET timestamp=\d+(?:\.\d+)?;)", re.IGNORECASE)
QUOTES = re.compile(r"/\*|['\"`]|#|--(?=\s|$)")
CLOSINGS = {
    "'": re.compile(r"(?:[^'\\]|\\.|'')*'", re.DOTALL),
    '"': re.compile(r'(?:[^"\\]|\\.|"")*"', re.DOTALL),
    "`": re.compile(r"[^`]*`"),
    "/*": re.compile(r".*?\*/", re.DOTALL),
}
FURTHEST = 64 * 1024
LONGEST = 64 * 1024
WIDEST = 400
DAMAGED = "(cut off or damaged, not shown)"
KEYWORDS = frozenset(
    [
        "ALL",
        "AND",
        "AS",
        "ASC",
        "BETWEEN",
        "BY",
        "CASE",
        "COLLATE",
        "CROSS",
        "CURRENT_DATE",
        "CURRENT_TIMESTAMP",
        "DELETE",
        "DESC",
        "DISTINCT",
        "DIV",
        "DUPLICATE",
        "ELSE",
        "END",
        "ESCAPE",
        "EXCEPT",
        "EXISTS",
        "FALSE",
        "FOR",
        "FORCE",
        "FROM",
        "GROUP",
        "HAVING",
        "IGNORE",
        "IN",
        "INDEX",
        "INNER",
        "INSERT",
        "INTERSECT",
        "INTERVAL",
        "INTO",
        "IS",
        "JOIN",
        "KEY",
        "LEFT",
        "LIKE",
        "LIMIT",
        "LOCK",
        "MOD",
        "MODE",
        "NATURAL",
        "NOT",
        "NULL",
        "OFFSET",
        "ON",
        "OR",
        "ORDER",
        "OUTER",
        "OVER",
        "PARTITION",
        "REGEXP",
        "REPLACE",
        "RIGHT",
        "RLIKE",
        "ROLLUP",
        "SELECT",
        "SET",
        "SHARE",
        "STRAIGHT_JOIN",
        "THEN",
        "TRUE",
        "UNION",
        "UPDATE",
        "USE",
        "USING",
        "VALUES",
        "WHEN",
        "WHERE",
        "WITH",
        "XOR",
    ]
)
TIGHT_BEFORE = {",", ")", ".", ";"}
TIGHT_AFTER = {"(", ".", "-?"}


@dataclass(frozen=True, slots=True)
class Entry:
    seconds: float
    examined: int
    sent: int
    text: str
    is_damaged: bool


@dataclass(slots=True)
class Shape:
    text: str
    count: int = 0
    seconds: float = 0
    slowest: float = 0
    examined: int = 0
    sent: int = 0
    example: str = ""


@dataclass(slots=True)
class Log:
    shapes: dict[str, Shape] = field(default_factory=dict)
    entries: int = 0
    damaged: int = 0
    skipped: int = 0

    def add(self, lines: Iterable[str]) -> None:
        for entry in entries(lines):
            if entry is None:
                self.skipped += 1
                continue
            self.entries += 1
            self.damaged += entry.is_damaged
            text = DAMAGED if entry.is_damaged else shape(entry.text)
            one = self.shapes.setdefault(text, Shape(text))
            one.count += 1
            one.seconds += entry.seconds
            one.examined += entry.examined
            one.sent += entry.sent
            if entry.seconds >= one.slowest:
                one.slowest, one.example = entry.seconds, entry.text


class Reader:
    """Collects the lines of one entry and knows whether a string is still open."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.length = 0
        self.body = 0
        self.open = ""
        self.suspect = 0
        self.after_suspect = 0

    @property
    def is_finished(self) -> bool:
        if self.body == 0:
            return False
        last = self.lines[-1]
        return not self.open and (last.rstrip().endswith(";") or COMMAND.match(last) is not None)

    def add(self, line: str) -> None:
        if self.suspect:
            self.after_suspect += len(line)
        self.lines.append(line)
        if self.body == 0:
            if line.startswith("#") and not COMMAND.match(line):
                return
            self.body = len(self.lines)
        self._follow(line)

    def _follow(self, line: str) -> None:
        place = 0
        while place < len(line):
            if self.open:
                closing = CLOSINGS[self.open].match(line, place)
                if closing is None:
                    return
                place, self.open = closing.end(), ""
                continue
            found = QUOTES.search(line, place)
            if found is None or found.group() in {"#", "--"}:
                return
            place, self.open = found.end(), found.group()

    def text(self) -> str:
        return "".join(self.lines[self.body - 1 :]) if self.body else ""


def entries(lines: Iterable[str]) -> Iterator[Entry | None]:
    """The entries of a log. None stands for a piece that is none.

    A line inside a query can look like the start of an entry. It is only believed when no
    string is open there, or when that string turns out to have no end.
    """
    source = iter(lines)
    back: deque[str] = deque()
    reader = Reader()
    while True:
        line = back.popleft() if back else next(source, None)
        starts = line is None or HEADER.match(line) or STARTED.match(line)
        if starts and reader.body and not reader.is_finished and not reader.suspect and line:
            reader.suspect = len(reader.lines)
        is_lost = reader.suspect and (line is None or reader.after_suspect > FURTHEST)
        if is_lost and not reader.is_finished:
            back.extendleft(reversed([*reader.lines[reader.suspect :], *([line] if line else [])]))
            yield finish(reader.lines[: reader.suspect], is_damaged=True)
            reader = Reader()
            continue
        if starts and (reader.is_finished or line is None):
            if reader.lines and not STARTED.match(reader.lines[0]):
                yield finish(reader.lines, is_damaged=not reader.is_finished)
            reader = Reader()
        elif starts and reader.lines and STARTED.match(reader.lines[0]):
            reader = Reader()
        if line is None:
            return
        reader.add(line)


def finish(lines: list[str], *, is_damaged: bool) -> Entry | None:
    figures = next((one for one in lines if FIGURES.match(one)), None)
    start = next(
        (place for place, one in enumerate(lines) if one[:1] != "#" or COMMAND.match(one)), None
    )
    if figures is None or start is None:
        return None
    found = {name: float(value) for name, value in reversed(FIGURE.findall(figures))}
    return Entry(
        found["Query_time"],
        int(found.get("Rows_examined", 0)),
        int(found.get("Rows_sent", 0)),
        "".join(lines[start:]).strip(),
        is_damaged,
    )


def shape(sql: str) -> str:
    """The query with a question mark for each value or list of values."""
    while opening := PREAMBLE.match(sql):
        sql = sql[opening.end() :].lstrip()
    if command := COMMAND.fullmatch(sql):
        return f"administrator command: {command[1]}"
    found = [one for one in tokens(sql[:LONGEST]) if one.kind not in {Kind.SPACE, Kind.COMMENT}]
    is_cut = len(sql) > LONGEST
    if is_doubtful(found[:-1] if is_cut else found):
        return DAMAGED
    while found and found[-1].text == ";":
        found.pop()
    text = spaced(list(words(found)))
    text = re.sub(r"\?(?:, \?)+", "?, ...", text)
    text = text.replace("IN (?)", "IN (?, ...)")
    text = re.sub(r"(\((?:\?|\?, \.\.\.)\))(?:, \((?:\?|\?, \.\.\.)\))+", r"\1, ...", text)
    return text + " ..." if is_cut else text


def words(found: list[Token]) -> Iterator[str]:
    before: Token | None = None
    for place, one in enumerate(found):
        after = found[place + 1] if place + 1 < len(found) else None
        is_sign = one.text == "-" and after is not None and after.kind is Kind.NUMBER
        if is_sign and (before is None or (before.kind is Kind.SIGN and before.text != ")")):
            continue
        if one.kind is Kind.WORD and (
            capital(one.text) in KEYWORDS or (after is not None and after.text == "(")
        ):
            yield one.text.upper()
        else:
            yield masked(one)
        before = one


def spaced(pieces: list[str]) -> str:
    text = ""
    before = ""
    for piece in pieces:
        is_call = piece == "(" and before not in KEYWORDS and before[-1:].isalnum()
        if text and piece not in TIGHT_BEFORE and before not in TIGHT_AFTER and not is_call:
            text += " "
        text += piece
        before = piece
    return text


def ranked(log: Log, sort: str) -> list[Shape]:
    def weight(one: Shape) -> float:
        return {"time": one.seconds, "rows": one.examined, "count": one.count}[sort]

    return sorted(log.shapes.values(), key=lambda one: (-weight(one), one.text))


def lines(log: Log, shapes: list[Shape], top: int) -> Iterator[str]:
    total = sum(one.seconds for one in shapes)
    queries = counted(log.entries, "query", "queries")
    yield f"{queries} of {counted(len(shapes), 'shape')}, {seconds(total)} in all"
    for number, one in enumerate(shapes[:top], 1):
        share = f" ({one.seconds / total:.0%})" if total else ""
        read = counted(round(one.examined / one.count), "row")
        yield ""
        yield (
            f"{number}  {seconds(one.seconds)}{share}, {counted(one.count, 'time')}, "
            f"slowest {seconds(one.slowest)}, reads {read} to return "
            f"{round(one.sent / one.count):,}"
        )
        yield f"   {shortened(clean(one.text))}"
    if len(shapes) > top:
        yield ""
        yield f"{counted(len(shapes) - top, 'more shape')}, --top {len(shapes)} lists all"
    if log.damaged:
        yield f"Not complete: {counted(log.damaged, 'query', 'queries')} cut off or damaged"
    if log.skipped:
        yield f"Not complete: {counted(log.skipped, 'piece')} of the log is no entry"


def shortened(text: str) -> str:
    return text if len(text) <= WIDEST else f"{text[:WIDEST]}... ({len(text):,} characters)"


def document(log: Log, shapes: list[Shape]) -> dict[str, object]:
    return {
        "queries": log.entries,
        "damaged": log.damaged,
        "skipped": log.skipped,
        "shapes_in_all": len(log.shapes),
        "shapes": [
            {
                "query": one.text,
                "count": one.count,
                "seconds": round(one.seconds, 6),
                "slowest": one.slowest,
                "rows_read": one.examined,
                "rows_returned": one.sent,
            }
            for one in shapes
        ],
    }
