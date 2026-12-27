import os
import time
from collections.abc import Callable

import pytest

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
