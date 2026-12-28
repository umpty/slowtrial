"""A terminal that closes during a run, on every image."""

import errno
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable

import pytest
from tests.lab import SCRIPT, Lab

pty = pytest.importorskip("pty", reason="Windows has other terminals")
assert sys.platform != "win32"

QUERY = "SELECT id FROM orders WHERE customer_id = 77 AND status = 'open' ORDER BY created_at"
MOMENTS = (0.0, 0.1, 0.4, 1.0)
LONGEST = 120


def made(shop: Lab) -> list[str]:
    """What a run has made at this moment."""
    rows = shop.ask(
        "SELECT index_name FROM information_schema.statistics"
        " WHERE table_schema = 'shop' AND LEFT(index_name, 10) = 'slowtrial_'"
        " UNION SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = 'shop' AND table_name = 'slowtrial_price'"
    )
    return [str(row[0]) for row in rows]


def is_making(shop: Lab) -> bool:
    return bool(made(shop))


def is_pricing(shop: Lab) -> bool:
    return "slowtrial_price" in made(shop)


def read_until(terminal: int, condition: Callable[[], bool]) -> None:
    """Reads what is written, or the program would wait for a terminal that is full."""
    end = time.monotonic() + LONGEST
    while not condition():
        assert time.monotonic() < end
        if select.select([terminal], [], [], 0.01)[0]:
            os.read(terminal, 4096)


def read_for(terminal: int, seconds: float) -> None:
    """Reads for a while, or until the program is done. Linux makes that an error."""
    end = time.monotonic() + seconds
    try:
        read_until(terminal, lambda: time.monotonic() > end)
    except OSError as error:
        if error.errno != errno.EIO:
            raise


def wait_for_end(process: int) -> int:
    end = time.monotonic() + LONGEST
    while time.monotonic() < end:
        done, status = os.waitpid(process, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.02)
    os.kill(process, signal.SIGKILL)
    os.waitpid(process, 0)
    pytest.fail("the program did not end")


@pytest.mark.parametrize("moment", [is_making, is_pricing])
def test_a_terminal_that_closes_leaves_nothing(
    shop: Lab, moment: Callable[[Lab], bool], tmp_path_factory: pytest.TempPathFactory
) -> None:
    file = tmp_path_factory.mktemp("query") / "query.sql"
    file.write_text(QUERY)
    arguments = [str(SCRIPT), "why", "--runs", "5", "--copy", shop.address, str(file)]
    environment = {"SLOWTRIAL_PASSWORD": shop.password, "TERM": "xterm"}
    for pause in MOMENTS:
        process, terminal = pty.fork()
        if process == 0:
            os.execve(arguments[0], arguments, environment)  # noqa: S606  no shell is wanted
        read_until(terminal, lambda: moment(shop))
        read_for(terminal, pause)
        os.close(terminal)
        assert wait_for_end(process) in {128 + signal.SIGHUP, 1, 0}
        assert made(shop) == [], f"after {pause} s"
    shop.reset()


def test_output_that_gets_lost_does_not_stop_the_run(shop: Lab) -> None:
    """Only the messages go to the terminal, so no signal comes when it closes."""
    for pause in MOMENTS:
        terminal, end = pty.openpty()
        with subprocess.Popen(
            [SCRIPT, "why", "--runs", "5", "--copy", shop.address, "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=end,
            env={"SLOWTRIAL_PASSWORD": shop.password, "TERM": "xterm"},
        ) as process:
            os.close(end)
            assert process.stdin
            process.stdin.write(QUERY.encode())
            process.stdin.close()
            process.stdin = None
            read_until(terminal, lambda: is_making(shop))
            read_for(terminal, pause)
            os.close(terminal)
            output, _ = process.communicate(timeout=LONGEST)
        assert process.returncode == 0
        assert b"Best: " in output
        assert made(shop) == []
    shop.reset()
