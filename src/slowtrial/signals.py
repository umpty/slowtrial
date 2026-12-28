"""Lets a signal end the work, and never the removal of what the work made."""

import os
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from slowtrial.clean import clean

SIGNALLED = 128
STDERR = 2
NAMES = ("SIGINT", "SIGTERM", "SIGHUP")
HANGUP = getattr(signal, "SIGHUP", None)
SAME_KEY_SECONDS = 1.0


class Stopped(BaseException):
    """A signal asked the program to end."""

    def __init__(self, number: int) -> None:
        super().__init__("stopped")
        self.number = number


def tell(text: str) -> None:
    """Writes past the buffer of Python, which can be in the middle of something else."""
    with suppress(OSError):
        os.write(STDERR, f"slowtrial: {clean(text)}\n".encode())


class Signals:
    """The first signal is an exception in the work, and waits while something is removed.

    A later one ends the program at once and names what may be left. One that comes right after
    another is the same key: a shell and a program in between can both pass it on. And a terminal
    that is gone can say so more than once, without anybody being in a hurry.
    """

    def __init__(self) -> None:
        self.is_open = True
        self.first: int | None = None
        self.last = 0.0
        self.made: list[str] = []

    def watch(self) -> None:
        """Leaves a signal alone that was switched off before the start, as nohup does."""
        for name in NAMES:
            number = getattr(signal, name, None)
            if number is not None and signal.getsignal(number) is not signal.SIG_IGN:
                signal.signal(number, self.receive)

    def receive(self, number: int, _: object = None) -> None:
        now = time.monotonic()
        is_repeated = self.first is not None and now - self.last < SAME_KEY_SECONDS
        self.last = now
        if is_repeated or (self.first is not None and number == HANGUP):
            return
        if self.first is not None:
            self.leave(number)
        self.first = number
        if self.is_open:
            self.is_open = False
            raise Stopped(number)
        tell("stopping, first what was made is removed")

    def check(self) -> None:
        """Stops when a signal came and the exception of it got lost in the code of others."""
        if self.first is not None:
            self.is_open = False
            raise Stopped(self.first)

    def leave(self, number: int) -> None:
        left = f": {', '.join(self.made)} may still be there, and the next run removes it"
        tell(f"stopped at once{left if self.made else ''}")
        os._exit(SIGNALLED + number)

    @contextmanager
    def held(self) -> Iterator[None]:
        """Signals wait until the end of this block."""
        was_open, self.is_open = self.is_open, False
        yield
        if was_open:
            self.is_open = True
            self.check()

    @contextmanager
    def let_in(self) -> Iterator[None]:
        """Signals end this block, inside of one that holds them."""
        self.check()
        self.is_open = True
        try:
            yield
        finally:
            self.is_open = False
