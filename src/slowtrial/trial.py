"""Tries rewrites and indexes on the copy, in turn, and decides which ones help."""

import math
import re
import statistics
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import combinations, product

import pymysql

from slowtrial import price
from slowtrial.causes import Cause, causes, hidden_in
from slowtrial.errors import LimitError, StopError
from slowtrial.facts import Facts, gather, parse, table_names
from slowtrial.ideas import Idea, NewIndex, doubles, ideas
from slowtrial.lexer import code
from slowtrial.marker import clean_up
from slowtrial.plan import Step, explain, observe
from slowtrial.rewrite import Rewrite, rewrites
from slowtrial.schema import ENGINES, Table, foreign_keys, load
from slowtrial.server import Reading, Server, named, quote, said
from slowtrial.signals import Signals

PREFIX = "slowtrial_"
QUICK_SECONDS = 3
LONGEST_SECONDS = 120
FEWEST = 3
USUAL = 10
MOST = 30
IDEAS = 4
LESS = 0.9
MORE = 1.1
QUICKER = 0.8
SURE = 1.96
EXTENSIONS = 2
NEARLY = 1.25
ACCEPTABLE = 3
WORTH = 0.8
TINY = 0.0005
FEW_PAGES = 10
MANY_ROWS = 10_000
MOST_COMPARED = 100_000
FLOAT, DOUBLE = 4, 5
DIGITS = {FLOAT: 1e-5, DOUBLE: 1e-9}
NOTHING = 1e-12


class Verdict(StrEnum):
    FASTER = "faster"
    SLOWER = "slower"
    NO_DIFFERENCE = "no certain difference"
    LESS_TIME_ONLY = "less time, but it reads as much"
    LESS_READING_ONLY = "reads less, no certain gain in time"
    READS_AS_MUCH = "reads as much, so not timed"
    NOT_USED = "not used by the server"
    UNFINISHED = "stopped by the limit"
    REFUSED = "refused"


class Result(StrEnum):
    SAME = "same result"
    SAME_IN_OTHER_ORDER = "same rows, in another order among equals"
    LIMIT_DIFFERS = "same result, but LIMIT picks other rows among equals"
    ROUNDED = "same result, rounded otherwise in the last digits"
    OPEN = "another answer, which the query leaves open"
    DIFFERS = "another result"
    CHANGES = "the result changes by itself"
    UNKNOWN = "result not compared"


@dataclass(slots=True)
class Variant:
    """One way to run the query."""

    text: str
    idea: Idea = ()
    rewrite: Rewrite | None = None
    first: Reading | None = None
    times: list[float] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    verdict: Verdict | None = None
    result: Result | None = None
    reason: str = ""

    @property
    def seconds(self) -> float | None:
        if self.times:
            return statistics.median(self.times)
        return self.first.seconds if self.first else None

    @property
    def is_measured(self) -> bool:
        return self.first is not None


@dataclass(frozen=True, slots=True)
class Options:
    runs: int | None = None
    tries_all: bool = False
    own: tuple[NewIndex, ...] = ()
    is_dry: bool = False


@dataclass(slots=True)
class Findings:
    """Everything that a run found out."""

    base: Variant
    causes: list[Cause]
    variants: list[Variant] = field(default_factory=list)
    left: list[Idea] = field(default_factory=list)
    runs: int = 0
    best: Variant | None = None
    sizes: dict[NewIndex, int | None] = field(default_factory=dict)
    prices: list[price.Price] = field(default_factory=list)
    doubles: dict[NewIndex, list[str]] = field(default_factory=dict)
    names: dict[NewIndex, str] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    stays: list[str] = field(default_factory=list)
    is_understood: bool = True
    leaves_rows: bool = False


class Shelf:
    """The indexes that are made for this run. Each is hidden until it is its turn."""

    def __init__(self, server: Server, made: list[str]) -> None:
        self.server = server
        self.made = made
        self.names: dict[NewIndex, str] = {}
        self.visible: set[NewIndex] = set()
        self.kept: list[str] = []
        self.words = ("NOT IGNORED", "IGNORED") if server.is_mariadb else ("VISIBLE", "INVISIBLE")

    def make(self, index: NewIndex, table: Table) -> None:
        self._keep(index, table)
        name = f"{PREFIX}{len(self.names) + 1}"
        self.made.append(f"index {name} on {index.table}")
        self.server.ask(index.create(name, f" {self.words[1]}"))
        self.names[index] = name

    def _keep(self, index: NewIndex, table: Table) -> None:
        """Holds on to the index that the server made by itself for a foreign key.

        The server drops it without a word when another index can take its place. One that was
        asked for stays, so it is asked for once more: the same name and columns in one statement.
        """
        for columns in foreign_keys(self.server, table):
            if index.columns[: len(columns)] != tuple(one.lower() for one in columns):
                continue
            [row] = self.server.ask(named("SHOW CREATE TABLE {}", table.name))
            lines = [one.strip().rstrip(",") for one in str(row["create table"]).splitlines()]
            for old in table.indexes:
                if named("KEY {} ({})", old.name, columns) in lines and old.name not in self.kept:
                    self.server.ask(
                        named(
                            "ALTER TABLE {} DROP INDEX {}, ADD INDEX {} ({})",
                            table.name,
                            old.name,
                            old.name,
                            columns,
                        )
                    )
                    self.kept.append(old.name)

    def show(self, wanted: Iterable[NewIndex]) -> None:
        chosen = set(wanted)
        for index in self.visible ^ chosen:
            word = self.words[0] if index in chosen else self.words[1]
            self.server.ask(
                f"ALTER TABLE {quote(index.table)} ALTER INDEX {quote(self.names[index])} {word}"
            )
        self.visible = chosen

    def sizes(self) -> dict[NewIndex, int | None]:
        return {
            index: price.size(self.server, index.table, name) for index, name in self.names.items()
        }


class Trial:
    def __init__(
        self,
        server: Server,
        sql: str,
        options: Options,
        progress: Callable[[str], None],
        signals: Signals,
    ) -> None:
        self.signals = signals
        self.server = server
        self.options = options
        self.progress = progress
        self.shelf = Shelf(server, signals.made)
        self.tables: dict[str, Table] = {}
        self.base = Variant(sql)
        self.found = Findings(self.base, [])
        self.compared: dict[str, Result] = {}

    def run(self) -> Findings:
        if self.options.is_dry:
            self._explain()
            return self.found
        with self._cleaning():
            self._explain()
            self._try()
        if self.found.best and not self.found.stays:
            with self._cleaning():
                self._price(self.found.best)
        self.found.gaps += self.found.stays
        return self.found

    @contextmanager
    def _cleaning(self) -> Iterator[None]:
        """Removes what was made. What stays is a gap, or a note on the error that is under way."""
        with self.signals.held():
            try:
                with self.signals.let_in():
                    yield
            except BaseException as error:
                for one in self._clean():
                    error.add_note(one)
                raise
            self.found.stays += self._clean()

    def _clean(self) -> list[str]:
        with suppress(OSError, ValueError):
            self.progress("cleaning up")
        self.server.stop_reading()
        try:
            _, left = clean_up(self.server, price.SCRATCH, PREFIX)
        except (StopError, pymysql.MySQLError) as error:
            why = said(error) if isinstance(error, pymysql.MySQLError) else str(error)
            made = f"the table {price.SCRATCH} and every index {PREFIX}..."
            return [f"what was made may still be there ({why}): the next run removes {made}"]
        self.signals.made.clear()
        return left

    def _facts(self, sql: str) -> Facts:
        tree = parse(sql)
        schema = self.server.address.schema
        if tree is not None:
            wanted = table_names(tree, schema) | {one.table for one in self.options.own}
            self.tables |= load(self.server, wanted - set(self.tables))
        return gather(tree, self.tables, schema)

    def _explain(self) -> None:
        base, found = self.base, self.found
        facts = self._facts(base.text)
        found.is_understood = facts.tree is not None
        found.outside = sorted(set(facts.outside))
        for one in self.options.own:
            self._own(one)
        if not self.options.is_dry:
            names = [one.name for one in self.tables.values() if not one.is_view]
            if names:
                listed = ", ".join(map(quote, names))
                self.server.ask(f"ANALYZE NO_WRITE_TO_BINLOG TABLE {listed}")
        base.steps = explain(self.server, base.text)
        if not self.options.is_dry:
            self.progress("running the query as it is")
            base.first = self._read(base.text)
            if base.first:
                base.steps = observe(self.server, base.text, base.steps)
                found.leaves_rows = base.first.returned > MANY_ROWS
                self._first_time(base)
        hidden = hidden_in(facts, base.steps, is_mariadb=self.server.is_mariadb)
        found.causes = causes(base.text, facts, base.steps, base.first, hidden)
        self._plan(facts, rewrites(base.text, facts, hidden))

    def _own(self, index: NewIndex) -> None:
        table = self.tables.get(index.table.lower())
        if table is None:
            self.tables |= load(self.server, [index.table])
            table = self.tables.get(index.table.lower())
        if table is None or table.is_view:
            raise StopError(f"there is no table {index.table} in the copy")
        if table.engine.lower() not in ENGINES:
            raise StopError(f"{table.name} has the engine {table.engine}, which gets no index here")
        for part in index.parts:
            if table.column(part.column) is None:
                raise StopError(f"{table.name} has no column {part.column}")

    def _plan(self, facts: Facts, rewritten: list[Rewrite]) -> None:
        """Lists what to try: rewrites, then indexes for the query as it is and as rewritten."""
        base, found = self.base, self.found
        weights = {one.table.lower(): one.actual or one.rows or 0 for one in base.steps}
        has_descending = not self.server.is_mariadb or self.server.number >= (10, 8)
        found.variants = [Variant(one.text, rewrite=one) for one in rewritten]
        pairs: list[tuple[Idea, Rewrite | None]] = [((one,), None) for one in self.options.own]
        pairs += [(idea, None) for idea in ideas(facts, weights, has_descending)]
        if rewritten:
            first = rewritten[0]
            pairs += [
                (idea, first) for idea in ideas(self._facts(first.text), weights, has_descending)
            ]
        chosen: list[Idea] = []
        most = len(pairs) if self.options.tries_all else IDEAS + len(self.options.own)
        for idea, rewrite in pairs:
            if idea not in chosen:
                if len(chosen) >= most:
                    if idea not in found.left:
                        found.left.append(idea)
                    continue
                chosen.append(idea)
            text = rewrite.text if rewrite else base.text
            found.variants.append(Variant(text, idea, rewrite))

    def _read(self, sql: str) -> Reading | None:
        try:
            return self.server.read(sql)
        except LimitError:
            return None

    def _try(self) -> None:
        found = self.found
        for one in list(found.variants):
            self._first(one)
        self._together()
        promising = [one for one in found.variants if self._is_promising(one)]
        self._rounds(promising)
        for one in found.variants:
            self._judge(one)
        found.sizes = self.shelf.sizes()
        found.kept = self.shelf.kept
        found.best = self._best()
        self._gaps()

    def _first(self, one: Variant) -> None:
        """Runs a variant once, to see whether it is used and reads less."""
        self.signals.check()
        for index in one.idea:
            if index not in self.shelf.names:
                self.progress(f"making index {index.shown}")
                try:
                    self.shelf.make(index, self.tables[index.table.lower()])
                except pymysql.MySQLError as error:
                    one.verdict, one.reason = Verdict.REFUSED, said(error)
                    return
        self.shelf.show(one.idea)
        one.steps = explain(self.server, one.text)
        names = {self.shelf.names[index] for index in one.idea}
        if names and not names & keys(one.steps):
            one.verdict = Verdict.NOT_USED
            return
        self.progress("running a variant")
        one.first = self._read(one.text)
        one.result = self._compare(one)
        self._first_time(one)

    def _together(self) -> None:
        """Adds indexes on two tables at once, when each helps by itself."""
        found = self.found
        helping = [one for one in found.variants if len(one.idea) == 1 and self._is_promising(one)]
        best: dict[tuple[str, str], Variant] = {}
        for one in helping:
            key = (one.text, one.idea[0].table)
            if key not in best or work(one) < work(best[key]):
                best[key] = one
        for one, other in combinations(best.values(), 2):
            if one.text != other.text:
                continue
            both = Variant(one.text, (*one.idea, *other.idea), one.rewrite)
            self._first(both)
            if both.first and work(both) < LESS * min(work(one), work(other)):
                found.variants.append(both)

    def _compare(self, one: Variant) -> Result:
        """An index cannot change the answer, so only a rewrite can have a wrong one."""
        first, base = one.first, self.base.first
        if first is None or base is None:
            return Result.UNKNOWN
        found = Result.SAME
        if one.rewrite:
            found = self._compare_rewrite(one)
            if found not in SAFE:
                return found
        if first.has_result_of(base):
            return found if first.order == base.order else self._order(found)
        if found is not Result.SAME:
            return found
        is_open = Result.LIMIT_DIFFERS if has_limit(self.base.text) else Result.OPEN
        return self._difference(self.base.text, one.text, base, is_open)

    def _compare_rewrite(self, one: Variant) -> Result:
        """Compares the text of a rewrite once, whatever index it is tried with."""
        if one.text not in self.compared:
            old = without_limit(self.base.text) or self.base.text
            new = without_limit(one.text) or one.text
            before, after = self._read(old), self._read(new)
            if before is None or after is None:
                self.compared[one.text] = Result.UNKNOWN
            elif after.has_result_of(before):
                self.compared[one.text] = Result.SAME
            else:
                self.compared[one.text] = self._difference(old, new, before, Result.DIFFERS)
        return self.compared[one.text]

    def _order(self, found: Result) -> Result:
        """Only an order that the query asks for is part of its result."""
        is_ordered = any(one.is_word("ORDER") for one in code(self.base.text))
        return Result.SAME_IN_OTHER_ORDER if is_ordered and found is Result.SAME else found

    def _difference(self, old: str, new: str, before: Reading, result: Result) -> Result:
        """Looks whether a difference is only rounding, or comes and goes by itself."""
        visible = self.shelf.visible
        self.shelf.show(())
        again = self._read(old)
        kept = self._fetch(old, before)
        self.shelf.show(visible)
        if again is None:
            return Result.UNKNOWN
        if not again.has_result_of(before):
            return Result.CHANGES
        changed = self._fetch(new, before)
        if kept and changed and is_rounding(kept, changed):
            return Result.ROUNDED
        return result

    def _fetch(self, sql: str, size: Reading) -> Fetched | None:
        if size.returned > MOST_COMPARED:
            return None
        try:
            return self.server.fetch(sql)
        except LimitError:
            return None

    def _is_promising(self, one: Variant) -> bool:
        if one.first is None:
            return False
        base = self.base.first
        if base is None or any(index in self.options.own for index in one.idea):
            return True
        return reads_less(one.first, base) or one.first.seconds < QUICKER * base.seconds

    def _rounds(self, variants: Sequence[Variant]) -> None:
        """Runs everything in turn, so that whatever disturbs the machine disturbs them all."""
        runners = [self.base, *variants] if self.base.first else list(variants)
        if not variants:
            return
        self.found.runs = self.options.runs or how_often(
            sum(one.first.seconds for one in runners if one.first)
        )
        planned = self.found.runs
        extensions = 0 if self.options.runs or planned < USUAL else EXTENSIONS
        number = 0
        while number < self.found.runs:
            self.signals.check()
            self.progress(f"round {number + 1} of {self.found.runs}")
            turn = number % len(runners)
            for one in [*runners[turn:], *runners[:turn]]:
                self.shelf.show(one.idea)
                explain(self.server, one.text)
                self._time(one)
            number += 1
            if number == self.found.runs and extensions and any(map(self._is_unclear, variants)):
                self.found.runs += planned
                extensions -= 1

    def _is_unclear(self, one: Variant) -> bool:
        """Whether more runs can show that something that reads less is quicker too."""
        base = self.base.first
        if base is None or one.first is None or not reads_less(one.first, base):
            return False
        quicker = statistics.median(one.times) < QUICKER * statistics.median(self.base.times)
        return quicker and not compare_times(self.base.times, one.times)

    def _time(self, one: Variant) -> None:
        """Runs a variant once more. The least pages are its own: others may have read too."""
        try:
            read = self.server.read_inside if self.found.leaves_rows else self.server.read
            reading = read(one.text)
        except LimitError:
            one.times.append(self.server.limit)
            return
        one.times.append(reading.seconds)
        if one.first:
            one.first = replace(one.first, pages=min(reading.pages, one.first.pages))

    def _first_time(self, one: Variant) -> None:
        """Takes the time of sending many rows out of a first run."""
        if self.found.leaves_rows and one.first:
            self._time(one)
            one.first = replace(one.first, seconds=one.times.pop())

    def _judge(self, one: Variant) -> None:
        if one.verdict:
            return
        base = self.base.first
        if one.first is None:
            one.verdict = Verdict.UNFINISHED
        elif base is None:
            quick = one.seconds is not None and one.seconds < QUICKER * self.server.limit
            one.verdict = Verdict.FASTER if quick else Verdict.NO_DIFFERENCE
        else:
            less = reads_less(one.first, base)
            change = compare_times(self.base.times, one.times) if one.times else 0
            if not one.times:
                one.verdict = Verdict.READS_AS_MUCH
            elif change < 0:
                one.verdict = Verdict.FASTER if less else Verdict.LESS_TIME_ONLY
            elif change > 0:
                one.verdict = Verdict.SLOWER
            else:
                one.verdict = Verdict.LESS_READING_ONLY if less else Verdict.NO_DIFFERENCE

    def _best(self) -> Variant | None:
        """The cheapest of the ones that are nearly as fast as the fastest.

        That is no index before one, and an index that only finds the rows before a wider one
        that holds everything. Of the rest the first one, which serves the most conditions,
        and one that was given only when it is clearly quicker.
        """
        good = [
            one
            for one in self.found.variants
            if one.verdict is Verdict.FASTER
            and (one.rewrite is None or one.result in SAFE)
            and one.result is not Result.DIFFERS
        ]
        if not good:
            return None
        quickest = min(one.seconds or 0 for one in good)
        start = self.base.seconds or self.server.limit
        slowest = max(
            NEARLY * quickest + TINY,
            min(ACCEPTABLE * quickest, start - WORTH * (start - quickest)),
        )
        near = [one for one in good if (one.seconds or 0) <= slowest]
        return min(near, key=self._cost)

    def _cost(self, one: Variant) -> tuple[int, bool, bool, bool]:
        is_own = any(index in self.options.own for index in one.idea)
        is_wide = any(index.is_wide for index in one.idea)
        return len(one.idea), is_wide, is_own, one.rewrite is not None

    def _gaps(self) -> None:
        gaps = self.found.gaps
        for one in self.found.variants:
            if one.verdict is Verdict.REFUSED:
                listed = " and ".join(index.shown for index in one.idea)
                gaps.append(f"{listed} was not tried: {one.reason}")
        if not self.found.is_understood:
            gaps.append("the query cannot be read here, so it was only measured")
        if self.base.first is None:
            gaps.append(f"the query was stopped after {self.server.limit:g} s")
        if any(one.verdict is Verdict.UNFINISHED for one in self.found.variants):
            gaps.append(f"a variant was stopped after {self.server.limit:g} s")
        if any(one.rewrite and one.result is Result.UNKNOWN for one in self.found.variants):
            gaps.append("the result of a rewrite was not compared")

    def _price(self, best: Variant) -> None:
        found = self.found
        by_table: dict[str, list[NewIndex]] = {}
        for index in best.idea:
            table = self.tables[index.table.lower()]
            by_table.setdefault(index.table.lower(), []).append(index)
            found.doubles[index] = doubles(table, index)
            found.names[index] = index.name(one.name for one in table.indexes)
        for name, new in by_table.items():
            self.progress(f"measuring what the index costs on {name}")
            self.signals.made.append(f"table {price.SCRATCH}")
            measured = price.measure(self.server, self.tables[name], new)
            if isinstance(measured, str):
                found.gaps.append(f"the price of writing was not measured: {measured}")
            else:
                found.prices.append(measured)


SAFE = {Result.SAME, Result.SAME_IN_OTHER_ORDER, Result.LIMIT_DIFFERS, Result.ROUNDED}
type Cells = tuple[bytes | None, ...]
type Fetched = tuple[list[int], list[Cells]]


def is_rounding(one: Fetched, other: Fetched) -> bool:
    """Whether two results differ only in the last digits of floating point numbers.

    Adding up in another order gives another last digit. Everything else has to be equal.
    """
    kinds, rows = one
    floats = [place for place, kind in enumerate(kinds) if kind in DIGITS]
    if not floats or kinds != other[0] or len(rows) != len(other[1]):
        return False

    def parts(row: Cells) -> tuple[list[tuple[bool, bytes]], list[tuple[bool, float]]]:
        exact = [(cell is None, cell or b"") for n, cell in enumerate(row) if n not in floats]
        return exact, [(row[n] is None, float(row[n] or 0)) for n in floats]

    pairs = list(zip(sorted(map(parts, rows)), sorted(map(parts, other[1])), strict=True))
    if any(old[0] != new[0] for old, new in pairs):
        return False
    for number, place in enumerate(floats):
        cells = [(old[1][number], new[1][number]) for old, new in pairs]
        largest = max((abs(cell[1]) for pair in cells for cell in pair), default=0)
        if any(
            old[0] != new[0]
            or not math.isclose(
                old[1], new[1], rel_tol=DIGITS[kinds[place]], abs_tol=NOTHING * largest
            )
            for old, new in cells
        ):
            return False
    return True


def keys(steps: list[Step]) -> set[str]:
    return {name for one in steps for name in re.split(r"[,|]", one.key)}


def work(one: Variant) -> int:
    return one.first.rows + one.first.pages if one.first else 0


def reads_less(one: Reading, base: Reading) -> bool:
    if one.rows < LESS * base.rows:
        return True
    return one.rows <= MORE * base.rows and one.pages + FEW_PAGES < LESS * base.pages


def how_often(once: float) -> int:
    """Ten times, more when that is quick and fewer when it would take minutes."""
    quick, patient = int(QUICK_SECONDS / once), int(LONGEST_SECONDS / once)
    return max(FEWEST, min(max(USUAL, min(MOST, quick)), patient))


def compare_times(base: list[float], times: list[float]) -> int:
    """-1 for quicker, 1 for slower and 0 when the difference can be chance.

    The rank test of Mann and Whitney: a few runs that something else disturbed do not count much.
    """
    pairs = list(product(base, times))
    middle = len(pairs) / 2
    spread = math.sqrt(len(pairs) * (len(base) + len(times) + 1) / 12)
    needed = min(middle + SURE * spread, len(pairs))
    before, after = statistics.median(base), statistics.median(times)
    if after < QUICKER * before and sum(new < old for old, new in pairs) >= needed:
        return -1
    if before < QUICKER * after and sum(new > old for old, new in pairs) >= needed:
        return 1
    return 0


def limit_at(sql: str) -> tuple[int, int] | None:
    depth = 0
    found = code(sql)
    for one in found:
        depth += (one.text == "(") - (one.text == ")")
        if depth == 0 and one.is_word("LIMIT"):
            return one.start, found[-1].end
    return None


def without_limit(sql: str) -> str | None:
    span = limit_at(sql)
    return sql[: span[0]] + sql[span[1] :] if span else None


def has_limit(sql: str) -> bool:
    return any(one.is_word("LIMIT") for one in code(sql))
