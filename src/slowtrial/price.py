"""What an index costs: room on the disk, and time for each row that is written."""

import time
from collections.abc import Sequence
from dataclasses import dataclass

import pymysql

from slowtrial.ideas import NewIndex
from slowtrial.schema import Table
from slowtrial.server import Server, named, said

SCRATCH = "slowtrial_price"
COPY = "INSERT INTO {} ({}) SELECT {} FROM {} LIMIT 10000"
ROUNDS = 8


@dataclass(frozen=True, slots=True)
class Price:
    """The least time to insert rows into an empty copy of a table, without and with the index."""

    table: str
    rows: int
    before: float
    after: float


def size(server: Server, table: str, name: str) -> int | None:
    """The bytes of an index, from the statistics that the server keeps."""
    try:
        pages = server.value(
            "SELECT SUM(stat_value) FROM mysql.innodb_index_stats WHERE database_name = %s"
            " AND (table_name = %s OR table_name LIKE CONCAT(%s, '#%%'))"
            " AND index_name = %s AND stat_name = 'size'",
            (server.address.schema, table, table, name),
        )
        page = server.variable("innodb_page_size")
    except pymysql.MySQLError:
        return None
    return int(pages) * int(page) if pages and page else None


def measure(server: Server, table: Table, new: Sequence[NewIndex]) -> Price | str:
    """Measures, or tells why that did not work."""
    names = [one.name for one in table.columns.values() if not one.is_generated]
    copy = named(COPY, SCRATCH, names, names, table.name)
    times: dict[bool, list[float]] = {False: [], True: []}
    try:
        server.ask("SET SESSION sql_mode = 'NO_AUTO_VALUE_ON_ZERO'")
        for turn in range(2 * ROUNDS):
            has_new = turn % 4 in {1, 2}
            server.ask(named("DROP TABLE IF EXISTS {}", SCRATCH))
            server.ask(named("CREATE TABLE {} LIKE {}", SCRATCH, table.name))
            for number, one in enumerate(new if has_new else ()):
                server.ask(NewIndex(SCRATCH, one.parts).create(f"{SCRATCH}_{number}"))
            started = time.perf_counter()
            server.ask(copy)
            times[has_new].append(time.perf_counter() - started)
        rows = int(server.value(named("SELECT COUNT(*) FROM {}", SCRATCH)) or 0)
    except pymysql.MySQLError as error:
        return said(error)
    finally:
        server.ask(named("DROP TABLE IF EXISTS {}", SCRATCH))
    return Price(table.name, rows, min(times[False]), min(times[True]))
