import io
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from tests.lab import SCRIPT, run

from slowtrial.cli import Progress, new_index
from slowtrial.schema import Part


def test_prints_version() -> None:
    assert run("--version").stdout == f"{version('slowtrial')}\n"


@pytest.mark.parametrize("command", [[], ["prepare"], ["why"], ["log"]])
def test_prints_help_with_the_exit_codes(command: list[str]) -> None:
    result = run(*command, "--help")
    assert result.returncode == 0
    assert "exit codes: 0 done" in result.stdout


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ([], "required: command"),
        (["what"], "invalid choice"),
        (["why"], "required: file"),
        (["why", "--runs", "2", "-"], "'2' is not a number from 3 to 1000"),
        (["why", "--limit", "nan", "-"], "'nan' is not a number from 1"),
        (["why", "--index", "orders", "-"], "'orders' is not an index"),
        (["why", "--index", "orders(a b c)", "-"], "is not an index"),
        (["why", "--show", "-"], "unrecognized arguments: --show"),
        (["log", "--json", "--example", "1", "-"], "not allowed with"),
        (["why", "-"], "--copy is needed: write the copy as mysql://"),
        (["prepare"], "--copy is needed"),
        (["why", "--copy", "shop", "-"], "write the copy as mysql://"),
    ],
)
def test_wrong_usage(arguments: list[str], reason: str) -> None:
    result = run(*arguments, given="select 1")
    assert (result.returncode, result.stdout) == (2, "")
    assert reason in " ".join(result.stderr.split())


def test_a_password_is_not_repeated() -> None:
    result = run("why", "--copy", "mysql://root:hunter2@127.0.0.1/shop", "-", given="select 1")
    assert result.returncode == 2
    assert "hunter2" not in result.stderr


def test_reads_an_index() -> None:
    assert new_index("orders(a, b DESC, c(20))").parts == (
        Part("a"),
        Part("b", None, is_descending=True),
        Part("c", 20),
    )
    odd = new_index("`my ``table` ( `a, b` , c asc )")
    assert odd.table == "my `table"
    assert odd.parts == (Part("a, b"), Part("c"))


def test_files_that_cannot_be_read(tmp_path: Path) -> None:
    copy = ["--copy", "mysql://root@127.0.0.1:1/shop"]
    missing = run("why", *copy, str(tmp_path / "nowhere.sql"))
    assert (missing.returncode, missing.stdout) == (1, "")
    assert "nowhere.sql: " in missing.stderr
    (tmp_path / "large.sql").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    assert "larger than 4 MiB" in run("why", *copy, str(tmp_path / "large.sql")).stderr
    (tmp_path / "odd.sql").write_bytes(b"\xff\xfe")
    assert "is not UTF-8 text" in run("why", *copy, str(tmp_path / "odd.sql")).stderr
    (tmp_path / "query.sql").write_text("select 1")
    refused = run("why", *copy, str(tmp_path / "query.sql"))
    assert refused.returncode == 1
    assert refused.stderr.startswith("slowtrial: cannot connect to 127.0.0.1:1: ")


def test_the_query_is_read_before_the_server_is_asked() -> None:
    result = run("why", "--copy", "mysql://root@127.0.0.1:1/shop", "-", given="drop table t")
    assert result.returncode == 2
    assert "DROP cannot be tried" in result.stderr


def test_stops_quietly_when_output_is_closed() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run(
            [SCRIPT, "--version"], check=False, stdout=writer, stderr=subprocess.PIPE
        )
    finally:
        os.close(writer)
    assert (result.returncode, result.stderr) == (0, b"")


def test_reports_output_that_cannot_be_written() -> None:
    with Path(os.devnull).open("rb") as read_only:
        result = subprocess.run(
            [SCRIPT, "--version"], check=False, stdout=read_only, stderr=subprocess.PIPE, text=True
        )
    assert result.returncode == 1
    assert result.stderr.startswith("slowtrial: ")


@pytest.mark.skipif(sys.platform == "win32", reason="there is no shell that closes it")
def test_fails_without_output() -> None:
    result = subprocess.run(["/bin/sh", "-c", '"$0" >&-', SCRIPT], check=False, capture_output=True)
    assert result.returncode == 1
    assert result.stderr.endswith(b": there is no standard output\n")


def test_progress_that_cannot_be_written_switches_itself_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Gone(io.StringIO):
        written = 0

        def isatty(self) -> bool:
            return True

        def write(self, _: str) -> int:
            self.written += 1
            raise OSError(5, "Input/output error")

        def fileno(self) -> int:
            return file.fileno()

    with (tmp_path / "gone").open("wb") as file:
        gone = Gone()
        monkeypatch.setattr(sys, "stderr", gone)
        progress = Progress(is_shown=True)
        progress("one")
        progress("two")
        monkeypatch.undo()
    assert gone.written == 1
