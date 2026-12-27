import os
import signal
import time
from collections.abc import Callable
from contextlib import suppress

import pytest

from slowtrial.cli import code_of
from slowtrial.errors import StopError, UsageError
from slowtrial.signals import Signals, Stopped


@pytest.fixture
def left(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """What the program would have ended with."""
    codes: list[int] = []

    def leave(code: int) -> None:
        codes.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", leave)
    return codes


def ended(work: Callable[[], None]) -> int:
    with pytest.raises(Stopped) as stopped:
        work()
    return stopped.value.number


def test_a_signal_waits_for_the_end_of_what_holds_it() -> None:
    signals = Signals()
    steps: list[str] = []

    def work() -> None:
        with signals.held():
            signals.receive(15)
            steps.append("removed")

    assert (ended(work), steps) == (15, ["removed"])


def test_a_signal_ends_the_work_inside() -> None:
    signals = Signals()
    steps: list[str] = []

    def work() -> None:
        with signals.held():
            try:
                with signals.let_in():
                    signals.receive(2)
                    steps.append("worked on")
            finally:
                steps.append("removed")

    assert (ended(work), steps) == (2, ["removed"])


def test_no_work_starts_after_a_signal() -> None:
    signals = Signals()

    def work() -> None:
        with signals.held():
            signals.receive(2)
            with signals.let_in():
                pytest.fail("the work started")

    assert ended(work) == 2


def test_a_signal_that_got_lost_still_counts() -> None:
    """PyMySQL has places that swallow every exception."""
    signals = Signals()
    assert code_of(StopError("the connection is gone"), signals) == 1
    assert code_of(UsageError("no query"), signals) == 2
    signals.check()
    with suppress(Stopped):
        signals.receive(15)
    assert ended(signals.check) == 15
    assert code_of(StopError("the connection is gone"), signals) == 143


def test_the_same_key_twice_is_one_signal(left: list[int]) -> None:
    signals = Signals()

    def work() -> None:
        with signals.held():
            for number in (2, 2, 15):
                signals.receive(number)

    assert (ended(work), left) == (2, [])


def test_a_later_signal_ends_it_and_names_what_is_left(
    left: list[int], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    signals = Signals()
    signals.made.append("index slowtrial_1 on orders")
    clock = iter([10.0, 15.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))

    def work() -> None:
        with signals.held():
            signals.receive(2)
            signals.receive(15)

    with pytest.raises(SystemExit):
        work()
    assert left == [143]
    assert "index slowtrial_1 on orders may still be there" in capfd.readouterr().err


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="Windows has no such signal")
def test_a_terminal_that_is_gone_is_in_no_hurry(
    left: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = Signals()
    clock = iter([10.0, 15.0, 20.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))

    def work() -> None:
        with signals.held():
            for _ in range(3):
                signals.receive(signal.SIGHUP)

    assert (ended(work), left) == (signal.SIGHUP, [])


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="Windows has no such signal")
def test_nohup_is_respected() -> None:
    before = {one: signal.getsignal(one) for one in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signals = Signals()
        signals.watch()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) == signals.receive
    finally:
        for one, handler in before.items():
            signal.signal(one, handler)
