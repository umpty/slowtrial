"""Decides whether a database is a copy that may be changed."""

from dataclasses import dataclass, field
from hashlib import blake2b

import pymysql

from slowtrial.errors import StopError
from slowtrial.server import Row, Server, named, said

MARKER = "slowtrial_copy"
NO_TABLE = 1146
DUMPS = {"binlog dump", "binlog dump gtid"}
SYSTEM = {"mysql", "sys", "information_schema", "performance_schema"}


@dataclass(slots=True)
class Surroundings:
    """What tells a copy from a server that others depend on."""

    refusals: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    others: int = 0
    bytes: int = 0


def identity(server: Server) -> str:
    """What stays the same for one server and is lost when its data is loaded into another."""
    for name in ("server_uuid", "server_uid"):
        if known := server.variable(name):
            return str(known)
    rest = [server.variable(name) for name in ("hostname", "port", "datadir")]
    return "|".join(map(str, rest))


def look_around(server: Server) -> Surroundings:
    found = Surroundings()
    if server.address.schema.lower() in SYSTEM:
        found.refusals.append(f"{server.address.schema} belongs to the server itself")
    if server.variable("read_only") in {1, "ON"}:
        found.refusals.append("the server is read only, as a replica is")
    if server.variable("wsrep_on") in {1, "ON"}:
        found.refusals.append("the server is part of a cluster")
    if replicates(server, found):
        found.refusals.append("the server is a replica of another one")
    sessions = server.ask("SHOW PROCESSLIST")
    if any(str(one["command"]).lower() in DUMPS for one in sessions):
        found.refusals.append("other servers replicate from this one")
    if not sees_all(server):
        found.unknown.append("whether others are connected, which needs the PROCESS privilege")
    found.others = sum(is_other(one, server) for one in sessions)
    size = server.value(
        "SELECT SUM(data_length + index_length) FROM information_schema.tables"
        " WHERE table_schema = %s",
        (server.address.schema,),
    )
    found.bytes = int(size or 0)
    return found


def is_other(session: Row, server: Server) -> bool:
    return session["db"] == server.address.schema and session["info"] != "SHOW PROCESSLIST"


def sees_all(server: Server) -> bool:
    grants = " ".join(str(cell) for row in server.ask("SHOW GRANTS") for cell in row.values())
    return "PROCESS" in grants or "ALL PRIVILEGES ON *.*" in grants


def replicates(server: Server, found: Surroundings) -> bool:
    problem = ""
    for words in ("REPLICA", "SLAVE"):
        try:
            return bool(server.ask(f"SHOW {words} STATUS"))
        except pymysql.MySQLError as error:
            problem = said(error)
    found.unknown.append(f"whether the server is a replica: {problem}")
    return False


def prepare(server: Server) -> None:
    server.ask(named("DROP TABLE IF EXISTS {}", MARKER))
    server.ask(
        named(
            "CREATE TABLE {} (made_for VARCHAR(500) NOT NULL, made_in VARCHAR(64) NOT NULL,"
            " made_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            MARKER,
        )
    )
    server.ask(
        named("INSERT INTO {} (made_for, made_in) VALUES (%s, %s)", MARKER),
        (identity(server), server.address.schema),
    )
    require(server)


def require(server: Server) -> None:
    """Stops unless prepare was run for this very database on this very server."""
    schema = server.address.schema
    how = f"when {schema} on {server.address.where} is a copy, run slowtrial prepare first"
    rows: list[Row] = []
    try:
        rows = server.ask(named("SELECT made_for, made_in FROM {}", MARKER))
    except pymysql.MySQLError as error:
        if error.args[0] != NO_TABLE:
            raise
        raise StopError(f"{schema} is not marked as a copy: {how}") from None
    if {"made_for": identity(server), "made_in": schema} not in rows:
        raise StopError(f"{schema} was marked as a copy on another server: {how}")
    refusals = look_around(server).refusals
    if refusals:
        raise StopError(f"nothing is tried here: {refusals[0]}")


def lock(server: Server) -> None:
    """One run at a time: two would disturb the times and the indexes of each other."""
    name = blake2b(server.address.schema.encode(), digest_size=16).hexdigest()
    if server.value("SELECT GET_LOCK(%s, 0)", (f"slowtrial {name}",)):
        return
    raise StopError(f"another slowtrial is working on {server.address.schema}")


def clean_up(server: Server, table: str, prefix: str) -> list[str]:
    """Removes what a run left behind that was killed, and tells what."""
    schema = server.address.schema
    removed: list[str] = []
    if server.ask(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
        (schema, table),
    ):
        server.ask(named("DROP TABLE {}", table))
        removed.append(f"table {table}")
    left = server.ask(
        "SELECT DISTINCT table_name, index_name FROM information_schema.statistics"
        " WHERE table_schema = %s AND LEFT(index_name, %s) = %s",
        (schema, len(prefix), prefix),
    )
    for one in left:
        name = str(one["index_name"])
        server.ask(named("DROP INDEX {} ON {}", name, str(one["table_name"])))
        removed.append(f"index {name} on {one['table_name']}")
    return removed
