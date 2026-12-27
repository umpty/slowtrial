"""A server in a container with an invented shop: uneven data, and always the same."""

import json
import os
import secrets
import subprocess
import sys
import time
from functools import cache
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import pymysql

SCRIPT = Path(sys.executable).with_name("slowtrial")
SCHEMA = Path(__file__).with_name("shop.sql")
LIFETIME = "5400"
ENTRY = "docker-entrypoint.sh"
WAIT = 300
MARKED = "Quetzalcoatl"

type Cell = Any


def docker(*arguments: str) -> str:
    done = subprocess.run(
        ["docker", *arguments], check=True, capture_output=True, text=True, timeout=600
    )
    return f"{done.stdout}{done.stderr if arguments[0] == 'logs' else ''}".strip()


@cache
def has_docker() -> bool:
    try:
        return docker("version", "--format", "{{.Server.Os}}") == "linux"
    except OSError, subprocess.SubprocessError:
        return False


def run(
    *arguments: str, given: str | None = None, settings: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("SLOWTRIAL_")
    }
    return subprocess.run(
        [SCRIPT, *arguments],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        input=given,
        env=environment | (settings or {}),
        timeout=900,
        stdin=subprocess.DEVNULL if given is None else None,
    )


class Lab:
    def __init__(self, image: str, *settings: str, container: tuple[str, ...] = ()) -> None:
        self.image = image
        self.settings = settings
        self.options = container
        self.password = secrets.token_hex(12)
        self.is_mariadb = "mariadb" in image
        self.container = ""
        self.port = 0

    def __enter__(self) -> Self:
        self.container = docker(
            *["run", "--detach", "--label", "slowtrial-test", "--cpus", "3"],
            *["--memory", "2g", "--pids-limit", "500", "--publish", "127.0.0.1::3306"],
            *["--env", f"MYSQL_ROOT_PASSWORD={self.password}", "--env", "MYSQL_DATABASE=shop"],
            *self.options,
            *["--entrypoint", "sh", self.image, "-c"],
            f'exec timeout {LIFETIME} "$(command -v docker-entrypoint.sh || echo /{ENTRY})" "$@"',
            *[
                "sh",
                "mariadbd" if self.is_mariadb else "mysqld",
                "--log-bin",
                "--log-bin-trust-function-creators",
            ],
            *self.settings,
        )
        self.find()
        return self

    def find(self) -> None:
        """Waits until the server answers. Its port is another one after each start."""
        self.port = int(docker("port", self.container, "3306/tcp").splitlines()[0].rsplit(":")[-1])
        started = time.monotonic()
        while True:
            try:
                self.ask("SELECT 1")
            except pymysql.MySQLError:
                if time.monotonic() - started > WAIT:
                    raise
                time.sleep(0.5)
            else:
                return

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if error is not None:
            print(docker("logs", "--tail", "40", self.container))
        docker("rm", "--force", "--volumes", self.container)

    @property
    def address(self) -> str:
        return f"mysql://root@127.0.0.1:{self.port}/shop"

    @property
    def number(self) -> tuple[int, ...]:
        [[version]] = self.ask("SELECT VERSION()")
        return tuple(int(part) for part in str(version).split("-")[0].split(".")[:2])

    def connect(self) -> pymysql.Connection[Any]:
        return pymysql.connect(
            host="127.0.0.1",
            port=self.port,
            user="root",
            password=self.password,
            database="shop",
            charset="utf8mb4",
            autocommit=True,
        )

    def ask(self, *statements: str) -> list[tuple[Cell, ...]]:
        rows: list[tuple[Cell, ...]] = []
        with self.connect() as connection, connection.cursor() as cursor:
            for one in statements:
                cursor.execute(one)
                rows = list(cursor.fetchall())
        return rows

    def load(self) -> None:
        self.ask(*(one for one in SCHEMA.read_text().split(";\n") if one.strip()))
        assert self.run("prepare", "--confirm", "shop").returncode == 0
        self.before = self.state()

    def reset(self) -> None:
        """Every test starts from the same tables. What a test makes itself, it removes."""
        assert self.state() == self.before

    def state(self) -> dict[str, tuple[Cell, ...]]:
        """The definition and a checksum of the content of every table of the shop."""
        tables = [
            str(row[0]) for row in self.ask("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
        ]
        return {
            name: (
                self.ask(f"SHOW CREATE TABLE `{name}`")[0][1],
                *self.ask(f"CHECKSUM TABLE `{name}` EXTENDED")[0][1:],
            )
            for name in tables
            if name != "slowtrial_copy"
        }

    def run(
        self, command: str, *arguments: str, given: str | None = None, password: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run(
            command,
            *arguments,
            given=given,
            settings={
                "SLOWTRIAL_COPY": self.address,
                "SLOWTRIAL_PASSWORD": self.password if password is None else password,
            },
        )

    def why(self, query: str, *arguments: str, code: int = 0) -> dict[str, Any]:
        result = self.run("why", "--json", *arguments, "-", given=query)
        assert (result.returncode, result.stderr) == (code, "")
        document: dict[str, Any] = json.loads(result.stdout)
        return document
