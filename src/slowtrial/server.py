"""Talks to the server that holds the copy."""

import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self, cast

import pymysql
from pymysql.cursors import Cursor, DictCursor, SSCursor

from slowtrial.address import Address, encryption, is_here, reach
from slowtrial.errors import LimitError, StopError
from slowtrial.rows import take

type Value = str | int | float | None
type Row = dict[str, Value]

CONNECT_SECONDS = 10
SLACK_SECONDS = 15
PAUSE_SECONDS = 0.02
LOCK_SECONDS = 20
OLDEST = {"MySQL": (8, 0, 18), "MariaDB": (10, 6, 0)}
READING_MODES = {
    "ANSI",
    "ANSI_QUOTES",
    "DB2",
    "HIGH_NOT_PRECEDENCE",
    "IGNORE_SPACE",
    "MSSQL",
    "NO_BACKSLASH_ESCAPES",
    "ORACLE",
    "PIPES_AS_CONCAT",
    "POSTGRESQL",
}
CLIENT = range(2000, 3000)
TOO_LONG = {1317, 1969, 3024}
LOST = {2006, 2013, 2055}
DENIED = 1045
UNKNOWN_VARIABLE = 1193
NAMING = {1044, 1045, 1049, 1052, 1054, 1055, 1061, 1072, 1142, 1143, 1146, 1227, 1305, 1356, 1370}
RETRIES = b"Handler_read_retry"


@dataclass(frozen=True, slots=True)
class Reading:
    """What one run of a query took."""

    seconds: float
    returned: int
    rows: int
    pages: int
    content: int
    order: bytes

    def has_result_of(self, other: Reading) -> bool:
        return (self.returned, self.content) == (other.returned, other.content)


def said(error: pymysql.MySQLError) -> str:
    """The message of the server, without the values that it repeats."""
    if len(error.args) <= 1:
        return str(error.args[0]) if error.args else "the connection is gone"
    code, message = error.args[0], str(error.args[1])
    if code not in NAMING and code not in CLIENT:
        message = re.sub(r"'.*'", "'?'", message, flags=re.DOTALL)
        message = re.sub(r'".*"', '"?"', message, flags=re.DOTALL)
    return f"{message} ({code})"


def number_of(error: pymysql.MySQLError) -> int:
    return error.args[0] if error.args and isinstance(error.args[0], int) else 0


def quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def named(sql: str, *names: str | list[str]) -> str:
    """Puts names and lists of names in a statement. Values are never written this way."""
    return sql.format(
        *(quote(one) if isinstance(one, str) else ", ".join(map(quote, one)) for one in names)
    )


class Server:
    """Two sessions: one that only reads, and one that makes and removes indexes."""

    def __init__(self, address: Address, password: str, limit: float) -> None:
        self.address = address
        self.limit = limit
        self._password = password
        self.host = reach(address)
        self._worker: pymysql.Connection[DictCursor] | None = None
        self._reader: pymysql.Connection[SSCursor] | None = None
        self._reader_id = 0
        self._worker_id = 0
        self.is_logged = False
        self.version = str(self.value("SELECT VERSION()"))
        self.is_mariadb = "mariadb" in self.version.lower()
        self.kind = "MariaDB" if self.is_mariadb else "MySQL"
        self.number = tuple(
            int(part) for part in re.findall(r"\d+", self.version.removeprefix("5.5.5-"))[:3]
        )
        if self.number < OLDEST[self.kind]:
            oldest = ".".join(map(str, OLDEST[self.kind]))
            raise StopError(
                f"{self.kind} {self.version} is too old: {self.kind} from {oldest} can hide "
                "an index and tell what it read"
            )
        self.now = int(time.time())

    @property
    def name(self) -> str:
        return f"{self.kind} {'.'.join(map(str, self.number))}"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.stop_reading()
        if self._worker is not None:
            with suppress(pymysql.MySQLError):
                self._worker.close()

    def _connect[Kind: Cursor](
        self, cursor: type[Kind], timeout: float | None = None
    ) -> pymysql.Connection[Kind]:
        address = self.address
        try:
            return pymysql.connect(
                host=self.host,
                port=address.port,
                unix_socket=address.socket or None,
                user=address.user,
                password=self._password,
                database=address.schema,
                ssl=encryption(address),
                ssl_disabled=not address.is_encrypted and is_here(self.host, address),
                charset="utf8mb4",
                autocommit=True,
                connect_timeout=CONNECT_SECONDS,
                read_timeout=timeout,
                cursorclass=cursor,
                conv={} if cursor is SSCursor else None,
                use_unicode=cursor is not SSCursor,
            )
        except pymysql.MySQLError as error:
            hint = ""
            if number_of(error) == DENIED and not self._password:
                hint = ". A password is read from SLOWTRIAL_PASSWORD"
            raise StopError(f"cannot connect to {address.where}: {said(error)}{hint}") from None

    def ask(self, sql: str, values: Sequence[Value | list[str]] = ()) -> list[Row]:
        """Runs a statement of our own and returns its rows with names in lower case."""
        worker = self._working()
        try:
            with worker.cursor() as cursor:
                cursor.execute(sql, values or None)
                return [{name.lower(): plain(cell) for name, cell in row.items()} for row in cursor]
        except pymysql.MySQLError as error:
            if number_of(error) in LOST:
                self._worker = None
            raise
        except BaseException:
            self._worker = None
            self._kill(self._worker_id)
            raise

    def _working(self) -> pymysql.Connection[DictCursor]:
        if self._worker is None:
            worker = self._worker = self._connect(DictCursor)
            with worker.cursor() as cursor:
                cursor.execute(f"SET SESSION lock_wait_timeout = {LOCK_SECONDS}")
                try:
                    # A replica that is away now would carry all of it out when it comes back.
                    cursor.execute("SET SESSION sql_log_bin = 0")
                except pymysql.MySQLError:
                    self.is_logged = True
                cursor.execute("SELECT CONNECTION_ID() AS id")
                self._worker_id = int((cursor.fetchone() or {})["id"])
        return self._worker

    def _kill(self, session: int) -> None:
        """Ends a session and waits until it is gone, so that nothing it was at comes after."""
        with (
            suppress(pymysql.MySQLError, StopError),
            self._connect(Cursor, SLACK_SECONDS) as killer,
            killer.cursor() as cursor,
        ):
            with suppress(pymysql.MySQLError):
                cursor.execute(f"KILL {session}")
            end = time.monotonic() + SLACK_SECONDS
            while time.monotonic() < end and cursor.execute(
                "SELECT id FROM information_schema.processlist WHERE id = %s", (session,)
            ):
                time.sleep(PAUSE_SECONDS)

    def value(self, sql: str, values: Sequence[Value | list[str]] = ()) -> Value:
        rows = self.ask(sql, values)
        return next(iter(rows[0].values())) if rows else None

    def variable(self, name: str) -> Value:
        """A variable of the server, or None when it does not have it."""
        try:
            return self.value(f"SELECT @@GLOBAL.{name}")
        except pymysql.MySQLError as error:
            if number_of(error) == UNKNOWN_VARIABLE:
                return None
            raise

    def loaded_functions(self) -> set[str] | None:
        """Functions from a library, which no transaction holds back, or None when not known."""
        names: set[str] = set()
        queries = ["SELECT name FROM mysql.func"]
        if not self.is_mariadb:
            queries.append("SELECT udf_name FROM performance_schema.user_defined_functions")
        try:
            for one in queries:
                names |= {str(cell).lower() for row in self.ask(one) for cell in row.values()}
        except pymysql.MySQLError as error:
            if number_of(error) in LOST:
                raise
            return None
        return names

    def _reading(self) -> pymysql.Connection[SSCursor]:
        if self._reader is None:
            reader = self._reader = self._connect(SSCursor, self.limit + SLACK_SECONDS)
            self._prepare(reader)
        return self._reader

    def _prepare(self, reader: pymysql.Connection[SSCursor]) -> None:
        with reader.cursor() as cursor:
            cursor.execute("SELECT @@SESSION.sql_mode, CONNECTION_ID()")
            [row] = cursor.fetchall()
            self._reader_id = int(row[1])
            modes = bytes(row[0]).decode().split(",")
            kept = ",".join(mode for mode in modes if mode not in READING_MODES)
            cursor.execute(f"SET SESSION sql_mode = '{kept}'")
            limit = f"max_statement_time = {self.limit}"
            if not self.is_mariadb:
                limit = f"max_execution_time = {int(self.limit * 1000)}"
            cursor.execute(f"SET SESSION {limit}, timestamp = {self.now}")
            if self.is_mariadb:
                with suppress(pymysql.MySQLError):
                    cursor.execute("SET SESSION query_cache_type = OFF")

    def set_now(self, now: int) -> None:
        """Fixes the clock of the queries, so that every run asks the same."""
        self.now = now
        self.stop_reading()

    @contextmanager
    def _read_only(self) -> Iterator[SSCursor]:
        reader = self._reading()
        cursor = reader.cursor()
        try:
            cursor.execute("START TRANSACTION READ ONLY")
            yield cursor
            cursor.execute("ROLLBACK")
            cursor.close()
        except pymysql.MySQLError as error:
            if number_of(error) in LOST:
                self._forget(cursor)
                raise LimitError from None
            cursor.execute("ROLLBACK")
            cursor.close()
            if number_of(error) in TOO_LONG:
                raise LimitError from None
            raise StopError(f"the server refuses the query: {said(error)}") from None
        except BaseException:
            self._forget(cursor)
            raise

    def _forget(self, cursor: SSCursor) -> None:
        """Leaves a cursor with a query in it, without waiting for the rows that are left."""
        cast(Any, cursor).connection = None
        self.stop_reading()

    def stop_reading(self) -> None:
        """Ends the session that reads, also when a query is still running in it."""
        reader, self._reader = self._reader, None
        if reader is None:
            return
        self._kill(self._reader_id)
        with suppress(pymysql.MySQLError):
            reader.close()

    def read(self, sql: str) -> Reading:
        """Runs a query in a transaction that cannot write, and counts what it took."""
        rows, pages = self._counted()
        with self._read_only() as cursor:
            started = time.perf_counter()
            cursor.execute(sql)
            found = take(cursor)
            seconds = time.perf_counter() - started
        rows_after, pages_after = self._counted()
        return Reading(
            seconds,
            found.count,
            rows_after - rows,
            pages_after - pages,
            found.content,
            found.order,
        )

    def read_inside(self, sql: str) -> Reading:
        """Runs a query and lets the server throw its rows away. Nothing is said about them."""
        return self.read(f"{self.discard} {sql}")

    def fetch(self, sql: str) -> tuple[list[int], list[tuple[bytes | None, ...]]]:
        """The type of each column and the rows as the server writes them."""
        with self._read_only() as cursor:
            cursor.execute(sql)
            kinds = [int(column[1]) for column in cursor.description or ()]
            return kinds, list(cursor.fetchall())

    @property
    def discard(self) -> str:
        """Runs a query and returns how it went in place of its rows."""
        return "ANALYZE FORMAT=JSON" if self.is_mariadb else "EXPLAIN ANALYZE FORMAT=TREE"

    def _counted(self) -> tuple[int, int]:
        """The rows and pages read so far. MariaDB adds the pages up when a transaction ends."""
        with self._reading().cursor() as cursor:
            cursor.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
            rows = sum(int(row[1]) for row in cursor.fetchall() if row[0] != RETRIES)
            cursor.execute("SHOW GLOBAL STATUS LIKE 'Innodb_buffer_pool_read_requests'")
            return rows, sum(int(row[1]) for row in cursor.fetchall())

    def explain(self, how: str, sql: str) -> list[dict[str, str]]:
        """Runs an EXPLAIN and returns its rows as text."""
        with self._read_only() as cursor:
            cursor.execute(f"{how} {sql}")
            names = [str(column[0]).lower() for column in cursor.description or ()]
            return [
                {
                    name: "" if cell is None else bytes(cell).decode(errors="replace")
                    for name, cell in zip(names, row, strict=True)
                }
                for row in iter(cursor.fetchone, None)
            ]


def plain(cell: object) -> Value:
    if cell is None or isinstance(cell, (str, int, float)):
        return cell
    return cell.decode(errors="replace") if isinstance(cell, bytes) else str(cell)
