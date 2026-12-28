"""Finds what a query reaches outside of plain tables: functions, and engines that do more.

A transaction that only reads stops writes to tables. It does not stop a function that changes a
setting or writes a file, and MariaDB already calls functions while it explains a query.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources

from slowtrial.lexer import capital
from slowtrial.query import NEVER, calls, names
from slowtrial.rights import Unknown
from slowtrial.schema import ENGINES
from slowtrial.server import Server, quote

PLAIN = re.compile(r"[a-z0-9_$]+")
AT_ONCE = 500


@dataclass(slots=True)
class Reach:
    """What is known about a query, with the views in it followed to their ends."""

    functions: set[str] = field(default_factory=set)
    loaded: set[str] = field(default_factory=set)
    banned: set[str] = field(default_factory=set)
    strange: set[str] = field(default_factory=set)
    engines: dict[str, str] = field(default_factory=dict)
    unknown: list[Unknown] = field(default_factory=list)


def native() -> set[str]:
    """The functions and words that come with a server. No library can take their place."""
    text = resources.files("slowtrial").joinpath("native.txt").read_text("ascii")
    return set(text.lower().split())


def follow(server: Server, sql: str) -> Reach:
    found = Reach()
    seen: set[tuple[str, str]] = set()
    waiting = [(server.address.schema, sql)]
    while waiting:
        schema, text = waiting.pop()
        look_at_calls(server, schema, text, found)
        for row in tables(server, schema, text):
            place = (row["schema"], row["name"])
            shown = ".".join(place)
            if place in seen:
                continue
            seen.add(place)
            if row["type"] != "VIEW":
                if row["engine"].lower() not in ENGINES:
                    found.engines[shown] = row["engine"] or "unknown"
                continue
            definition = view(server, *place)
            if definition:
                waiting.append((row["schema"], definition))
            else:
                where = f"{quote(row['schema'])}.*"
                found.unknown.append(Unknown(f"what the view {shown} calls", "SHOW VIEW", where))
    return found


def look_at_calls(server: Server, schema: str, text: str, found: Reach) -> None:
    called = calls(text)
    found.functions |= {f"{owner}.{name}" for owner, name in called if owner}
    alone = {name for owner, name in called if not owner}
    found.banned |= {name for name in alone if capital(name) in NEVER}
    # The server takes e with an accent for e when it looks a function up. Nothing here can.
    found.strange |= {name for name in alone if not PLAIN.fullmatch(name)}
    for some in groups(sorted(alone)):
        rows = server.ask(
            "SELECT routine_name AS name FROM information_schema.routines"
            " WHERE routine_type = 'FUNCTION' AND routine_schema = %s AND routine_name IN %s",
            (schema, some),
        )
        found.functions |= {str(row["name"]).lower() for row in rows}
    strangers = alone - native() - found.functions
    if not strangers:
        return
    loaded = server.loaded_functions()
    if loaded is None:
        what = f"whether {', '.join(sorted(strangers))} is a function from a library"
        found.unknown.append(Unknown(what, "SELECT", "mysql.func"))
        if not server.is_mariadb:
            place = "performance_schema.user_defined_functions"
            found.unknown.append(Unknown(what, "SELECT", place))
    else:
        found.loaded |= strangers & loaded


def tables(server: Server, schema: str, text: str) -> list[dict[str, str]]:
    """Every table and view that a word of the query can stand for."""
    words = sorted(names(text))
    schemas = sorted({schema, *words})
    return [
        {name: str(cell or "") for name, cell in row.items()}
        for some in groups(words)
        for places in groups(schemas)
        for row in server.ask(
            "SELECT table_schema AS `schema`, table_name AS `name`, table_type AS `type`,"
            " engine AS `engine` FROM information_schema.tables"
            " WHERE table_schema IN %s AND table_name IN %s"
            " AND table_schema NOT IN ('information_schema', 'performance_schema')",
            (places, some),
        )
    ]


def groups(words: Sequence[str]) -> list[list[str]]:
    return [list(words[place : place + AT_ONCE]) for place in range(0, len(words), AT_ONCE)]


def view(server: Server, schema: str, name: str) -> str:
    return str(
        server.value(
            "SELECT view_definition FROM information_schema.views"
            " WHERE table_schema = %s AND table_name = %s",
            (schema, name),
        )
        or ""
    )
