"""The order of work and the decisions, with a server that answers from a table.

What a real server does is in test_server.py. Here the numbers are chosen, so that a decision
does not depend on a clock.
"""

import json
from collections.abc import Callable
from typing import cast

import pytest
from tests.made import reading, shop

from slowtrial.address import parse
from slowtrial.document import document
from slowtrial.errors import LimitError, StopError
from slowtrial.ideas import NewIndex
from slowtrial.query import Query
from slowtrial.report import lines
from slowtrial.schema import Part
from slowtrial.server import Reading, Row, Server
from slowtrial.trial import Options, Trial, Verdict

QUERY = "SELECT id FROM orders WHERE customer_id = 5"
WHOLE = reading(100_000, 1000, seconds=1)
FEW = reading(10, 10, seconds=0.01)

type Answer = Callable[[str, frozenset[str]], Reading | None]


class Scripted:
    """Answers like a server, from a function of the query and the indexes that are visible."""

    is_mariadb = False
    kind = "MySQL"
    version = "8.4.0"
    name = "MySQL 8.4.0"
    number = (8, 4, 0)
    limit = 60.0
    discard = "EXPLAIN ANALYZE FORMAT=TREE"

    def __init__(self, answer: Answer) -> None:
        self.address = parse("mysql://root@127.0.0.1/shop")
        self.answer = answer
        self.indexes: dict[str, str] = {}
        self.visible: set[str] = set()
        self.said: list[str] = []

    def ask(self, sql: str, _: object = ()) -> list[Row]:
        self.said.append(sql)
        words = sql.split("`")
        if sql.startswith("CREATE INDEX"):
            self.indexes[words[1]] = sql.split("(", 1)[1].split(")", maxsplit=1)[0].replace("`", "")
        elif "ALTER INDEX" in sql:
            change = self.visible.discard if "INVISIBLE" in sql else self.visible.add
            change(words[3])
        elif "index_name, %s" in sql or "LEFT(index_name" in sql:
            left = [{"table_name": "orders", "index_name": name} for name in self.indexes]
            self.indexes = {}
            return cast(list[Row], left)
        return []

    def value(self, sql: str, _: object = ()) -> int | None:
        return 100 if "stat_value" in sql else None

    def variable(self, _: str) -> int:
        return 16384

    def seen(self) -> frozenset[str]:
        return frozenset(self.indexes[one] for one in self.visible)

    def read(self, sql: str) -> Reading:
        answer = self.answer(sql, self.seen())
        if answer is None:
            raise LimitError
        return answer

    read_inside = read

    def explain(self, how: str, _: str) -> list[dict[str, str]]:
        if how == self.discard:
            return [{"explain": "-> Table scan on orders (actual time=1..1 rows=5 loops=1)"}]
        used = next(iter(sorted(self.visible)), "")
        kind = "ref" if used else "ALL"
        return [{"table": "orders", "type": kind, "key": used, "rows": "100000", "extra": ""}]

    def stop_reading(self) -> None:
        self.said.append("stop")


def tried(
    answer: Answer, options: Options | None = None, sql: str = QUERY
) -> tuple[Trial, Scripted]:
    scripted = Scripted(answer)
    trial = Trial(cast(Server, scripted), sql, options or Options(runs=5), lambda _: None)
    trial.tables = shop()
    trial.run()
    return trial, scripted


def test_an_index_that_helps_is_recommended_and_removed() -> None:
    trial, scripted = tried(lambda _, seen: FEW if seen else WHOLE)
    found = trial.found
    assert found.best is not None
    assert found.best.idea[0].columns == ("customer_id",)
    assert found.names == {found.best.idea[0]: "customer_id"}
    assert found.sizes[found.best.idea[0]] == 1_638_400
    assert "DROP INDEX `slowtrial_1` ON `orders`" in scripted.said
    text = "\n".join(
        lines(cast(Server, scripted), Query(QUERY), found, ["mind this"], shows_values=False)
    )
    assert "Best: A" in text
    assert "Note: mind this" in text
    written = json.loads(
        json.dumps(document(cast(Server, scripted), Query(QUERY), found, [], shows_values=False))
    )
    assert written["best"] == 0
    assert written["statements"] == ["CREATE INDEX `customer_id` ON `orders` (`customer_id`)"]


def test_less_time_alone_is_no_gain() -> None:
    quick = reading(100_000, 1000, seconds=0.1)
    trial, _ = tried(lambda _, seen: quick if seen else WHOLE)
    assert [one.verdict for one in trial.found.variants] == [Verdict.LESS_TIME_ONLY]
    assert trial.found.best is None


def test_less_reading_alone_is_no_gain() -> None:
    slow = reading(10, 10, seconds=1)
    trial, _ = tried(lambda _, seen: slow if seen else WHOLE)
    assert [one.verdict for one in trial.found.variants] == [Verdict.LESS_READING_ONLY]
    slower = reading(10, 10, seconds=3)
    trial, _ = tried(lambda _, seen: slower if seen else WHOLE)
    assert [one.verdict for one in trial.found.variants] == [Verdict.SLOWER]


def test_the_same_is_not_even_timed() -> None:
    trial, scripted = tried(lambda *_: WHOLE)
    assert [one.verdict for one in trial.found.variants] == [Verdict.READS_AS_MUCH]
    assert trial.found.variants[0].times == []
    text = "\n".join(
        lines(cast(Server, scripted), Query(QUERY), trial.found, [], shows_values=False)
    )
    assert "Nothing that was tried makes it faster" in text


def test_a_rewrite_goes_before_an_index_that_is_hardly_quicker() -> None:
    sql = "SELECT total FROM orders WHERE customer_id + 1 = 5 AND DATE(created_at) = '2026-01-02'"

    def answer(text: str, seen: frozenset[str]) -> Reading:
        if "DATE(" in text:
            return WHOLE
        return reading(10, 10, seconds=0.008) if seen else FEW

    trial, _ = tried(answer, sql=sql)
    assert trial.found.best is trial.found.variants[0]
    assert trial.found.best.idea == ()


def test_a_rewrite_with_another_result_is_never_recommended() -> None:
    sql = "SELECT id FROM orders WHERE DATE(created_at) = '2026-01-02'"
    other = reading(10, 10, seconds=0.01, content=7)
    trial, _ = tried(lambda text, _: WHOLE if "DATE(" in text else other, sql=sql)
    assert str(trial.found.variants[0].result) == "another result"
    assert trial.found.variants[0].verdict is Verdict.FASTER
    assert trial.found.best is None


def test_a_rewrite_is_compared_without_the_limit() -> None:
    sql = "SELECT id FROM orders WHERE DATE(created_at) = '2026-01-02' LIMIT 5"

    def answer(text: str, _: frozenset[str]) -> Reading:
        is_old, is_whole = "DATE(" in text, "LIMIT" not in text
        return reading(100_000 if is_old else 10, 10, content=int(not is_old and is_whole))

    trial, _ = tried(answer, sql=sql)
    assert str(trial.found.variants[0].result) == "another result"

    def limited(text: str, _: frozenset[str]) -> Reading:
        is_old, is_whole = "DATE(" in text, "LIMIT" not in text
        seconds = 1 if is_old else 0.01
        content = int(not is_old and not is_whole)
        return reading(100_000 if is_old else 10, 10, seconds=seconds, content=content)

    trial, _ = tried(limited, sql=sql)
    assert "LIMIT picks other rows" in str(trial.found.variants[0].result)
    assert trial.found.best is trial.found.variants[0]


def test_a_query_that_never_ends_and_an_index_that_ends_it() -> None:
    trial, scripted = tried(lambda _, seen: FEW if seen else None)
    found = trial.found
    assert found.gaps == ["the query was stopped after 60 s"]
    assert found.best is not None
    assert str(found.best.result) == "result not compared"
    text = "\n".join(lines(cast(Server, scripted), Query(QUERY), found, [], shows_values=False))
    assert "Not complete: the query was stopped after 60 s" in text


def test_a_rewrite_that_could_not_be_compared_is_not_recommended() -> None:
    sql = "SELECT id FROM orders WHERE DATE(created_at) = '2026-01-02'"
    trial, _ = tried(lambda text, _: None if "DATE(" in text else FEW, sql=sql)
    assert trial.found.best is None
    assert "the result of a rewrite was not compared" in trial.found.gaps


def test_an_index_of_ones_own_is_timed_in_any_case() -> None:
    own = NewIndex("orders", (Part("status"),))
    trial, _ = tried(lambda *_: WHOLE, Options(runs=5, own=(own,)))
    assert trial.found.variants[0].idea == (own,)
    assert len(trial.found.variants[0].times) == 5
    assert trial.found.variants[0].verdict is Verdict.NO_DIFFERENCE


def test_an_index_of_ones_own_wins_only_when_it_is_quicker() -> None:
    own = NewIndex("orders", (Part("status"),))
    for seconds, columns in ((0.01, ("customer_id",)), (0.001, ("status",))):
        by_status = {frozenset(): WHOLE, frozenset({"status"}): reading(10, 10, seconds=seconds)}

        def answer(
            _: str, seen: frozenset[str], known: dict[frozenset[str], Reading] = by_status
        ) -> Reading:
            return known.get(seen, FEW)

        trial, _ = tried(answer, Options(runs=5, own=(own,)))
        assert trial.found.best is not None
        assert trial.found.best.idea[0].columns == columns


def test_what_is_made_is_removed_when_something_goes_wrong() -> None:
    def answer(_: str, seen: frozenset[str]) -> Reading:
        if seen:
            raise StopError("the server is gone")
        return WHOLE

    scripted = Scripted(answer)
    trial = Trial(cast(Server, scripted), QUERY, Options(), lambda _: None)
    trial.tables = shop()
    with pytest.raises(StopError):
        trial.run()
    assert scripted.said[-1] == "DROP INDEX `slowtrial_1` ON `orders`"


def test_many_rows_are_left_in_the_server() -> None:
    many = reading(100_000, 1000, returned=50_000)
    trial, _ = tried(lambda *_: many)
    assert trial.found.leaves_rows
