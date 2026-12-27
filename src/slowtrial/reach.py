"""Finds what a query reaches outside of the tables of the copy: functions and other servers.

A transaction that only reads stops writes to tables. It does not stop a function that changes a
setting or writes a file, and MariaDB already calls functions while it explains a query.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources

from slowtrial.query import calls, lists, names
from slowtrial.server import Server

REMOTE = {"FEDERATED", "CONNECT", "SPIDER", "NDBCLUSTER", "NDB"}
AT_ONCE = 500


@dataclass(slots=True)
class Reach:
    """What is known about a query, with the views in it followed to their ends."""

    functions: set[str] = field(default_factory=set)
    loaded: set[str] = field(default_factory=set)
    remote: set[str] = field(default_factory=set)
    unknown: list[str] = field(default_factory=list)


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
            if row["engine"].upper() in REMOTE:
                found.remote.add(shown)
            elif row["type"] == "VIEW":
                definition = view(server, *place)
                if definition:
                    waiting.append((row["schema"], definition))
                else:
                    found.unknown.append(
                        f"what the view {shown} calls, which needs the SHOW VIEW privilege"
                    )
    return found


def look_at_calls(server: Server, schema: str, text: str, found: Reach) -> None:
    called = calls(text)
    if not called:
        return
    stored = {
        (str(row["schema_name"]).lower(), str(row["name"]).lower())
        for some in groups(sorted({name for _, name in called}))
        for row in server.ask(
            "SELECT routine_schema AS schema_name, routine_name AS name"
            " FROM information_schema.routines"
            " WHERE routine_type = 'FUNCTION' AND routine_name IN %s",
            (some,),
        )
    }
    known = native()
    for owner, name in called:
        if owner:
            found.functions.add(f"{owner}.{name}")
        elif (schema.lower(), name) in stored:
            found.functions.add(name)
    strangers = {name for owner, name in called if not owner and name not in known}
    strangers -= found.functions | lists(text)
    loaded = server.loaded_functions() if strangers else set()
    if loaded is None:
        found.unknown.append(
            f"whether {', '.join(sorted(strangers))} is a function from a library, "
            "which needs SELECT on mysql.func"
        )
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
