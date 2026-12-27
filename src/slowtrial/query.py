"""Reads a statement and turns it into a query that changes nothing."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import pairwise

from slowtrial.errors import UsageError
from slowtrial.lexer import Kind, Token, code, tokens

LONGEST = 1024 * 1024
WRITES = {"UPDATE", "DELETE", "INSERT", "REPLACE"}
NEVER = {
    "BENCHMARK",
    "GET_LOCK",
    "LOAD_FILE",
    "MASTER_GTID_WAIT",
    "MASTER_POS_WAIT",
    "RELEASE_ALL_LOCKS",
    "RELEASE_LOCK",
    "SETVAL",
    "SLEEP",
    "SOURCE_POS_WAIT",
    "WAIT_FOR_EXECUTED_GTID_SET",
}
TAIL = {"RETURNING"}
BLANKS = " \t\n\v\f\r"
EVERYTHING = "SELECT * FROM"


@dataclass(frozen=True, slots=True)
class Query:
    """A query that only reads."""

    text: str
    was: str = "SELECT"
    now: int | None = None
    notes: list[str] = field(default_factory=list)
    database: str = ""


@dataclass(frozen=True, slots=True)
class Part:
    """A token with the number of brackets around it."""

    token: Token
    depth: int

    def is_word(self, *words: str) -> bool:
        return self.depth == 0 and self.token.is_word(*words)


def parts(sql: str) -> list[Part]:
    found: list[Part] = []
    depth = 0
    for token in code(sql):
        if token.text == ")":
            depth -= 1
        found.append(Part(token, depth))
        if token.text == "(":
            depth += 1
    return found


def read(text: str) -> Query:
    """Takes one statement, also the way a slow log writes it, or tells why it cannot be run."""
    if len(text) > LONGEST:
        raise UsageError("the query is longer than 1 MiB")
    statements = split(text)
    now = None
    database = ""
    while len(statements) > 1:
        opening = code(statements[0])
        if opening[0].is_word("USE") and opening[1:] and not opening[2:]:
            database = bare(opening[1].text)
        elif stamp := re.fullmatch(
            r"SET timestamp=(\d+)(?:\.\d+)?", statements[0], re.IGNORECASE | re.ASCII
        ):
            now = int(stamp[1])
        else:
            raise UsageError(
                f"there are {len(statements)} statements, and one can be tried at a time"
            )
        statements.pop(0)
    if not statements:
        raise UsageError("there is no query")
    query = as_select(statements[0])
    refuse(query.text)
    unlocked, was_locking = without_locks(query.text)
    refuse(unlocked)
    notes = [*query.notes]
    if was_locking:
        notes.append("runs without the locks that it asks for")
    return Query(unlocked, query.was, now, notes, database)


def bare(name: str) -> str:
    """A name without its quotes."""
    return name[1:-1].replace("``", "`") if name.startswith("`") else name


def split(text: str) -> list[str]:
    found: list[str] = []
    start = 0
    end = len(text)
    if closing := re.search(r"\\[gG]\s*\Z", text, re.ASCII):
        end = closing.start()
    for token in tokens(text[:end]):
        if token.kind is Kind.SIGN and token.text == ";":
            found.append(text[start : token.start])
            start = token.end
    found.append(text[start:end])
    return [one.strip(BLANKS) for one in found if code(one)]


def as_select(sql: str) -> Query:
    found = parts(sql)
    verb = next((one for one in found if one.is_word("SELECT", *WRITES)), None)
    first = found[0].token
    is_query = verb is not None and verb.is_word("SELECT") and first.is_word("SELECT", "WITH")
    if first.text == "(" or is_query:
        return Query(sql)
    if verb is None or not first.is_word("WITH", *WRITES):
        word = first.text.upper() if first.kind is Kind.WORD else "this"
        raise UsageError(
            f"{word} cannot be tried: only SELECT, UPDATE, DELETE and INSERT ... SELECT can"
        )
    word = verb.token.text.upper()
    notes = [f"the rows of the {word} are read and nothing is written"]
    prefix = sql[: verb.token.start]
    body = found[found.index(verb) + 1 :]
    if word in {"INSERT", "REPLACE"}:
        text = inserted(sql, body)
    else:
        text = (updated if word == "UPDATE" else deleted)(sql, body)
    if word == "UPDATE" and sets_from_query(body):
        notes.append("what the queries in SET read is not counted")
    return Query(prefix + text, word, notes=notes)


def sets_from_query(body: list[Part]) -> bool:
    start = at(body, "SET")
    rest = at(body, "WHERE", "ORDER", "LIMIT")
    if start is None:
        return False
    assigned = body[body.index(start) : body.index(rest) if rest else None]
    return any(one.token.is_word("SELECT") for one in assigned)


def at(found: Iterable[Part], *words: str) -> Part | None:
    return next((one for one in found if one.is_word(*words)), None)


def until_tail(sql: str, body: list[Part], start: int) -> str:
    tail = at(body, *TAIL)
    return sql[start : tail.token.start if tail else len(sql)]


def inserted(sql: str, body: list[Part]) -> str:
    start = next((one for one in body if one.token.is_word("SELECT", "WITH")), None)
    if start is None or at(body[: body.index(start)], "VALUES", "VALUE", "SET"):
        raise UsageError("an INSERT reads nothing unless it has a SELECT")
    end = len(sql)
    for before, after in pairwise(body):
        if before.is_word("ON") and after.is_word("DUPLICATE"):
            end = before.token.start
    text = until_tail(sql[:end], body, start.token.start).strip()
    return text[:-1] if start.depth and text.endswith(")") else text


def updated(sql: str, body: list[Part]) -> str:
    assignments = at(body, "SET")
    if assignments is None:
        raise UsageError("this UPDATE has no SET")
    skipped = [one for one in body[:2] if one.is_word("LOW_PRIORITY", "IGNORE")]
    tables = sql[body[len(skipped)].token.start : assignments.token.start].strip()
    rest = at(body, "WHERE", "ORDER", "LIMIT")
    condition = until_tail(sql, body, rest.token.start) if rest else ""
    return f"{EVERYTHING} {tables} {condition}".strip()


def deleted(sql: str, body: list[Part]) -> str:
    source = at(body, "FROM")
    using = at(body, "USING")
    if source is None:
        raise UsageError("this DELETE has no FROM")
    start = using if using and not at(body[: body.index(using)], "JOIN", "WHERE") else source
    return f"SELECT * {'FROM ' if start is using else ''}" + until_tail(
        sql, body, start.token.end if start is using else start.token.start
    )


def refuse(sql: str) -> None:
    """Stops at what a transaction that only reads would still let through."""
    found = code(sql)
    for token, after in zip(found, [*found[1:], None], strict=True):
        if token.kind is Kind.BROKEN:
            raise UsageError("the query ends inside a string, a name or a comment")
        if token.kind is Kind.EXECUTED:
            raise UsageError(
                "the query holds a comment that the server runs, /*! ... */: "
                "take the text out of the comment, or take it away"
            )
        if token.kind is Kind.PLACEHOLDER:
            raise UsageError(
                f"line {line_of(sql, token)} has the placeholder {token.text}: "
                "put a real value in its place"
            )
        if token.text == "\\":
            raise UsageError(
                f"line {line_of(sql, token)} has a backslash outside of a text: "
                "write NULL in place of \\N"
            )
        if token.is_word("INTO"):
            raise UsageError("a query with INTO writes, and only reading can be tried")
        if (
            token.kind in {Kind.WORD, Kind.NAME}
            and bare(token.text).upper() in NEVER
            and after is not None
            and after.text == "("
        ):
            raise UsageError(f"{bare(token.text).upper()}() cannot be tried")


def line_of(sql: str, token: Token) -> int:
    return sql.count("\n", 0, token.start) + 1


def calls(sql: str) -> set[tuple[str, str]]:
    """The names with a bracket behind them, in lower case, each with the name before its dot."""
    found = code(sql)
    called: set[tuple[str, str]] = set()
    for place, (one, after) in enumerate(pairwise(found)):
        if after.text != "(" or one.kind not in {Kind.WORD, Kind.NAME}:
            continue
        owner = ""
        if place > 1 and found[place - 1].text == ".":
            owner = bare(found[place - 2].text).lower()
        called.add((owner, bare(one.text).lower()))
    return called


def lists(sql: str) -> set[str]:
    """The names with columns in brackets behind them, such as q in WITH q (a) AS (...)."""
    found = code(sql)
    named: set[str] = set()
    for place, (one, after) in enumerate(pairwise(found)):
        if after.text != "(" or one.kind not in {Kind.WORD, Kind.NAME}:
            continue
        before = found[place - 1] if place else None
        end = closing(found, place + 1)
        if one.is_word("AS"):
            continue
        is_alias = before is not None and (before.text == ")" or before.is_word("AS"))
        is_part = [each.text.upper() for each in found[end + 1 : end + 3]] == ["AS", "("]
        if is_alias or is_part:
            named.add(bare(one.text).lower())
    return named


def closing(found: list[Token], start: int) -> int:
    """Where the bracket that opens at a place is closed."""
    depth = 0
    for place in range(start, len(found)):
        depth += (found[place].text == "(") - (found[place].text == ")")
        if depth == 0:
            return place
    return len(found)


def names(sql: str) -> set[str]:
    """Everything in a query that can be the name of a table, a view or a database."""
    return {bare(one.text) for one in code(sql) if one.kind in {Kind.WORD, Kind.NAME}}


def clash(sql: str, modes: set[str]) -> str:
    """What means something else under the settings of the server than it does here, or nothing."""
    found = code(sql)
    if "ORACLE" in modes:
        return "ORACLE"
    if "ANSI_QUOTES" in modes and any(one.text.startswith('"') for one in found):
        return 'ANSI_QUOTES, under which "a" is a name: write names in backticks'
    if "PIPES_AS_CONCAT" in modes and any(one.text == "||" for one in found):
        return "PIPES_AS_CONCAT, under which || joins texts: write CONCAT or OR"
    if "NO_BACKSLASH_ESCAPES" in modes and any("\\" in one.text for one in found):
        return "NO_BACKSLASH_ESCAPES, under which a backslash is a plain character"
    if "HIGH_NOT_PRECEDENCE" in modes and any(one.is_word("NOT") for one in found):
        return "HIGH_NOT_PRECEDENCE, under which NOT binds in another way: use brackets"
    return ""


def variables(sql: str) -> set[str]:
    """User variables that the query reads and does not set."""
    found = code(sql)
    names = {
        one.text.lower()
        for one in found
        if one.kind is Kind.VARIABLE and not one.text.startswith("@@")
    }
    assigned = {before.text.lower() for before, after in pairwise(found) if after.text == ":="}
    return names - assigned


def without_locks(sql: str) -> tuple[str, bool]:
    """Takes FOR UPDATE and the like away: the rows that are read stay the same."""
    found = code(sql)
    spans: list[tuple[int, int]] = []
    for place, token in enumerate(found):
        words = [
            one.text.upper() if one.kind is Kind.WORD else "" for one in found[place : place + 4]
        ]
        length = 0
        if words[:2] in (["FOR", "UPDATE"], ["FOR", "SHARE"]):
            length = 2
        elif words[:4] == ["LOCK", "IN", "SHARE", "MODE"]:
            length = 4
        if not length:
            continue
        end = place + length
        if end < len(found) and found[end].is_word("OF"):
            end += 2
            while end < len(found) and found[end].text in {",", "."}:
                end += 2
        rest = [one.text.upper() for one in found[end : end + 2]]
        if rest[:1] == ["NOWAIT"]:
            end += 1
        elif rest == ["SKIP", "LOCKED"] or rest[:1] == ["WAIT"]:
            end += 2
        spans.append((token.start, found[end - 1].end))
    for start, stop in reversed(spans):
        sql = sql[:start].rstrip(BLANKS) + " " * (stop < len(sql)) + sql[stop:].lstrip(BLANKS)
    return sql, bool(spans)
