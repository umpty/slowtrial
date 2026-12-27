"""Decides whether a database is a copy that may be changed."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import blake2b

import pymysql

from slowtrial.address import is_here
from slowtrial.errors import StopError
from slowtrial.rights import Unknown, refusal
from slowtrial.server import Row, Server, named, number_of, said

MARKER = "slowtrial_copy"
NO_TABLE = 1146
SYNTAX = 1064
FORBIDDEN = {1044, 1142, 1227}
DUMPS = {"binlog dump", "binlog dump gtid"}
SYSTEM = {"mysql", "sys", "information_schema", "performance_schema"}
YES = {1, "1", "ON", "YES", "DEFAULT"}
NO = {None, 0, "0", "OFF"}


@dataclass(slots=True)
class Surroundings:
    """What tells a copy from a server that others depend on."""

    refusals: list[str] = field(default_factory=list)
    unknown: list[Unknown] = field(default_factory=list)
    others: int = 0
    bytes: int = 0


def look_around(server: Server) -> Surroundings:
    found = Surroundings()
    if server.address.schema.lower() in SYSTEM:
        found.refusals.append(f"{server.address.schema} belongs to the server itself")
    if server.variable("read_only") not in NO:
        found.refusals.append("the server is read only, as a replica is")
    for check in (find_cluster, find_group, find_source, find_replicas):
        check(server, found)
    size = server.value(
        "SELECT SUM(data_length + index_length) FROM information_schema.tables"
        " WHERE table_schema = %s",
        (server.address.schema,),
    )
    found.bytes = int(size or 0)
    return found


def find_cluster(server: Server, found: Surroundings) -> None:
    """Galera, also when it is switched off for new sessions, and NDB.

    A provider alone says nothing: MariaDB from 12.3 names one that is not in use.
    """
    rows = server.ask("SHOW GLOBAL STATUS LIKE 'wsrep_cluster_status'")
    states = {str(row["value"]) for row in rows}
    if server.variable("wsrep_on") in YES or states - {"", "Disconnected"}:
        found.refusals.append("the server is part of a Galera cluster")
    engines = server.ask("SELECT engine, support FROM information_schema.engines")
    if any(str(one["engine"]).lower() == "ndbcluster" and one["support"] in YES for one in engines):
        found.refusals.append("the server is part of an NDB cluster")


def find_group(server: Server, found: Surroundings) -> None:
    """Group Replication, which has this variable as soon as its plugin is there."""
    if server.is_mariadb or server.variable("group_replication_group_name") is None:
        return
    what = "whether the server is in a replication group"
    if server.variable("performance_schema") not in YES:
        found.unknown.append(Unknown(f"{what}, because performance_schema is off"))
        return
    try:
        members = server.ask(
            "SELECT member_state FROM performance_schema.replication_group_members"
            " WHERE member_id <> ''"
        )
    except pymysql.MySQLError as error:
        if number_of(error) not in FORBIDDEN:
            raise
        found.unknown.append(Unknown(what, "SELECT", "performance_schema.*"))
        return
    if any(one["member_state"] != "OFFLINE" for one in members):
        found.refusals.append("the server is part of a replication group")


def find_source(server: Server, found: Surroundings) -> None:
    """Whether it is a replica. MariaDB shows a named connection only when all are asked for."""
    words = ["ALL SLAVES"] if server.is_mariadb else ["REPLICA", "SLAVE"]
    for one in words:
        try:
            if server.ask(f"SHOW {one} STATUS"):
                found.refusals.append("the server is a replica of another one")
        except pymysql.MySQLError as error:
            if number_of(error) == SYNTAX and one != words[-1]:
                continue
            if number_of(error) not in FORBIDDEN:
                raise
            privilege = "REPLICA MONITOR" if server.is_mariadb else "REPLICATION CLIENT"
            found.unknown.append(Unknown("whether the server is a replica", privilege))
        return


def find_replicas(server: Server, found: Surroundings) -> None:
    sessions = server.ask("SHOW PROCESSLIST")
    found.others = sum(is_other(one, server) for one in sessions)
    if any(str(one["command"]).lower() in DUMPS for one in sessions):
        found.refusals.append("other servers replicate from this one")
    if not sees_all(server):
        found.unknown.append(Unknown("whether other servers replicate from this one", "PROCESS"))


def is_other(session: Row, server: Server) -> bool:
    return session["db"] == server.address.schema and session["info"] != "SHOW PROCESSLIST"


def sees_all(server: Server) -> bool:
    for row in server.ask("SHOW GRANTS"):
        for cell in row.values():
            granted = re.match(r"GRANT (.+?) ON \*\.\* TO ", str(cell))
            if granted and {"PROCESS", "ALL PRIVILEGES"} & set(granted[1].split(", ")):
                return True
    return False


def alone(server: Server, *, allows_unknown: bool) -> Surroundings:
    """Stops unless the server stands alone. Only what is not known can be allowed."""
    found = look_around(server)
    if found.refusals:
        raise StopError(f"nothing is changed here: {'; '.join(found.refusals)}")
    if found.unknown and not allows_unknown:
        raise StopError(refusal(server, found.unknown))
    return found


def identity(server: Server) -> str:
    """What this server is called and where it was reached.

    The server_uid of MariaDB is left out. It is made of the network address, which two servers
    can share and which can be another one after a restart.
    """
    names = ("server_uuid", "hostname", "port", "datadir")
    address = server.address
    is_near = not address.is_encrypted and is_here(server.host, address)
    where = "" if is_near else address.where
    return "|".join([*(str(server.variable(name) or "") for name in names), where])


def birth(server: Server) -> int:
    """When the table of the mark was made here. A dump that is loaded makes it anew."""
    made = server.value(
        "SELECT UNIX_TIMESTAMP(create_time) FROM information_schema.tables"
        " WHERE table_schema = %s AND table_name = %s",
        (server.address.schema, MARKER),
    )
    return int(float(made)) if made is not None else 0


def prepare(server: Server) -> None:
    server.ask(named("DROP TABLE IF EXISTS {}", MARKER))
    try:
        server.ask(
            named(
                "CREATE TABLE {} (id INT NOT NULL PRIMARY KEY, made_for VARCHAR(1000) NOT NULL,"
                " made_in VARCHAR(64) NOT NULL, born BIGINT NOT NULL)",
                MARKER,
            )
        )
        server.ask(
            named("INSERT INTO {} (id, made_for, made_in, born) VALUES (1, %s, %s, %s)", MARKER),
            (identity(server), server.address.schema, birth(server)),
        )
        require(server)
    except BaseException:
        server.ask(named("DROP TABLE IF EXISTS {}", MARKER))
        raise


def require(server: Server) -> None:
    """Stops unless prepare was run for this very database on this very server."""
    schema = server.address.schema
    how = f"when {schema} on {server.address.where} is a copy, run slowtrial prepare first"
    rows: list[Row] = []
    try:
        rows = server.ask(named("SELECT * FROM {}", MARKER))
    except pymysql.MySQLError as error:
        if number_of(error) != NO_TABLE:
            raise
        raise StopError(f"{schema} is not marked as a copy: {how}") from None
    mark = {"id": 1, "made_for": identity(server), "made_in": schema, "born": birth(server)}
    if rows != [mark]:
        raise StopError(
            f"{schema} was marked as a copy on another server or before a dump was loaded: {how}"
        )


def lock(server: Server) -> None:
    """One run at a time: two would disturb the times and the indexes of each other."""
    name = blake2b(server.address.schema.encode(), digest_size=16).hexdigest()
    if server.value("SELECT GET_LOCK(%s, 0)", (f"slowtrial {name}",)):
        return
    raise StopError(f"another slowtrial is working on {server.address.schema}")


@dataclass(frozen=True, slots=True)
class Leftover:
    """Something that a run made and that is still there."""

    text: str
    removal: str


def leftovers(server: Server, table: str, prefix: str) -> list[Leftover]:
    schema = server.address.schema
    found = [
        Leftover(f"table {table}", named("DROP TABLE {}", table))
        for _ in server.ask(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
            (schema, table),
        )
    ]
    rows = server.ask(
        "SELECT DISTINCT table_name, index_name FROM information_schema.statistics"
        " WHERE table_schema = %s AND LEFT(index_name, %s) = %s AND table_name <> %s",
        (schema, len(prefix), prefix, table),
    )
    for row in rows:
        name, owner = str(row["index_name"]), str(row["table_name"])
        found.append(
            Leftover(f"index {name} on {owner}", named("DROP INDEX {} ON {}", name, owner))
        )
    return found


def clean_up(
    server: Server, table: str, prefix: str, tell: Callable[[str], None] = lambda _: None
) -> tuple[list[str], list[str]]:
    """Removes what a run made. Looks again, and gives what went and what is still there."""
    before = leftovers(server, table, prefix)
    problems: dict[str, str] = {}
    for one in before:
        tell(f"removing {one.text}")
        try:
            server.ask(one.removal)
        except pymysql.MySQLError as error:
            problems[one.text] = said(error)
    after = leftovers(server, table, prefix) if before else []
    still = [one.text for one in after]
    left = [
        f"{one.text} is still there ({problems.get(one.text, 'it came back')}): "
        f"the next run removes it, or {one.removal}"
        for one in after
    ]
    return [one.text for one in before if one.text not in still], left
