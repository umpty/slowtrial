import random

import pytest
from tests.made import reading

from slowtrial.trial import (
    compare_times,
    has_limit,
    how_often,
    reads_less,
    without_limit,
)


@pytest.mark.parametrize(
    ("one", "base", "is_less"),
    [
        ((100, 100), (1000, 100), True),
        ((950, 100), (1000, 100), False),
        ((1000, 100), (1000, 1000), True),
        ((1000, 995), (1000, 1000), False),
        ((2000, 100), (1000, 1000), False),
        ((1000, 1), (1000, 8), False),
        ((1000, 100), (1000, 100), False),
    ],
)
def test_reading_less(one: tuple[int, int], base: tuple[int, int], *, is_less: bool) -> None:
    assert reads_less(reading(*one), reading(*base)) is is_less


def test_equal_variants_are_not_called_different() -> None:
    """Two series of one distribution, with the peaks of a busy machine in them."""
    chance = random.Random(5)  # noqa: S311  not for secrets

    def series(factor: float) -> list[float]:
        return [
            factor * (1 + chance.random() / 5 + (9 if chance.random() < 0.2 else 0))
            for _ in range(10)
        ]

    called = sum(compare_times(series(1), series(1)) != 0 for _ in range(2000))
    assert called < 40
    found = sum(compare_times(series(1), series(0.4)) == -1 for _ in range(2000))
    assert found > 1500
    assert compare_times([1.0] * 10, [3.0] * 10) == 1


def test_a_few_runs_have_to_agree_on_everything() -> None:
    assert compare_times([1, 1, 1], [0.1, 0.1, 0.1]) == -1
    assert compare_times([1, 1, 0.05], [0.1, 0.1, 0.1]) == 0


def test_how_often_it_is_run() -> None:
    assert [how_often(one) for one in (0.001, 0.2, 1, 20, 100)] == [30, 15, 10, 6, 3]


def test_takes_only_the_outer_limit_away() -> None:
    assert without_limit("SELECT 1 FROM t LIMIT 5, 6 -- x") == "SELECT 1 FROM t  -- x"
    inner = "SELECT 1 FROM (SELECT 1 LIMIT 5) t"
    assert without_limit(inner) is None
    assert has_limit(inner)
    assert not has_limit("SELECT `limit` FROM t")
