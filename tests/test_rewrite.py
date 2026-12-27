import pytest
from tests.made import facts

from slowtrial.rewrite import Rewrite, rewrites

ORDERS = "SELECT id FROM orders WHERE"


def rewritten(condition: str, rest: str = "") -> list[Rewrite]:
    sql = f"{ORDERS} {condition}{rest}"
    found = facts(sql)
    return rewrites(sql, found, [(use, one) for use in found.uses for one in use.hidden])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "DATE(created_at) = '2026-01-02'",
            "created_at >= '2026-01-02' AND created_at < '2026-01-02' + INTERVAL 1 DAY",
        ),
        ("DATE(created_at) > '2026-01-02'", "created_at >= '2026-01-02' + INTERVAL 1 DAY"),
        ("DATE(created_at) >= '2026-01-02'", "created_at >= '2026-01-02'"),
        ("'2026-01-02' > DATE(created_at)", "created_at < '2026-01-02'"),
        ("DATE(shipped_on) <= '2026-01-02'", "shipped_on <= '2026-01-02'"),
        ("CAST(created_at AS DATE) >= CURRENT_DATE", "created_at >= CURRENT_DATE"),
        (
            "DATE(created_at) BETWEEN '2026-01-02' AND '2026-01-03'",
            "created_at >= '2026-01-02' AND created_at < '2026-01-03' + INTERVAL 1 DAY",
        ),
        ("YEAR(orders.`created_at`) < 2026", "orders.`created_at` < '2026-01-01'"),
        ("YEAR(shipped_on) > '2026'", "shipped_on >= '2026-01-01' + INTERVAL 1 YEAR"),
        (
            "YEAR(created_at) = 2026 AND 2 = MONTH(created_at)",
            "created_at >= '2026-02-01' AND created_at < '2026-02-01' + INTERVAL 1 MONTH",
        ),
        (
            "DATE_FORMAT(created_at, '%Y-%m') = '2026-02'",
            "created_at >= '2026-02-01' AND created_at < '2026-02-01' + INTERVAL 1 MONTH",
        ),
        ("YEAR(shipped_on) = 9999", "shipped_on >= '9999-01-01'"),
        ("DATE(created_at) = '9999-12-31'", "created_at >= '9999-12-31'"),
        ("YEAR(created_at) = 9999 AND MONTH(created_at) = 12", "created_at >= '9999-12-01'"),
        ("customer_id + 5 > 7", "customer_id > 2"),
        ("customer_id - 5 > 7", "customer_id > 12"),
        ("-5 + customer_id = 7", "customer_id = 12"),
        ("LOWER(status) = 'it''s'", "status = 'it''s'"),
    ],
)
def test_frees_the_column(before: str, after: str) -> None:
    [one] = rewritten(before, " AND total > 1 -- as it was")
    assert one.text == f"{ORDERS} {after} AND total > 1 -- as it was"
    assert not one.is_stricter


@pytest.mark.parametrize(
    "condition",
    [
        "DATE(created_at) = '2026-02-30'",
        "DATE(created_at) = '2026-1-2'",
        "DATE(created_at) = 'today'",
        "DATE(created_at) = NOW()",
        "DATE(status) = '2026-01-02'",
        "YEAR(created_at) = 26",
        "YEAR(created_at) <= 9999",
        "DATE(created_at) > '9999-12-31'",
        "MONTH(created_at) = 2",
        "DATE_FORMAT(created_at, '%m') = '02'",
        "DATE_FORMAT(created_at, '%Y-%m') = '2026-13'",
        "DATE_FORMAT(created_at, '%Y-%m') > '2026-02'",
        "customer_id + 5.5 > 7",
        "customer_id * 5 > 7",
        "5 - customer_id > 7",
        "total + 5 > 7",
        "LOWER(status) > 'a'",
        "NOT DATE(created_at) = '2026-01-02'",
        "(DATE(created_at) = '2026-01-02' OR total = 1)",
    ],
)
def test_leaves_what_it_cannot_prove(condition: str) -> None:
    assert rewritten(condition) == []


def test_capitals_only_where_the_collation_ignores_them() -> None:
    sql = "SELECT id FROM customers WHERE LOWER(exact) = 'a'"
    found = facts(sql)
    assert rewrites(sql, found, [(use, one) for use in found.uses for one in use.hidden]) == []


def test_numbers_become_text_and_that_is_marked() -> None:
    [one] = rewritten("status IN (5, 6)")
    assert one.text.endswith("WHERE status IN ('5', '6')")
    assert one.shown.endswith("WHERE status IN ('?', '?')")
    assert one.is_stricter


def test_a_sure_rewrite_is_offered_without_the_other() -> None:
    sure, both = rewritten("status = 5 AND customer_id + 1 = 2")
    assert sure.text.endswith("status = 5 AND customer_id = 1")
    assert both.text.endswith("status = '5' AND customer_id = 1")


def test_shows_no_values_and_what_is_new() -> None:
    [one] = rewritten("(DATE(created_at)='2026-01-02') AND status = 'secret'")
    assert one.shown == (
        "SELECT id FROM orders WHERE (created_at >= ? AND created_at < ? + INTERVAL 1 DAY)"
        " AND status = ?"
    )


def test_takes_hints_away() -> None:
    sql = "SELECT id FROM orders FORCE INDEX FOR JOIN (created) WHERE id = 5"
    [one] = rewrites(sql, facts(sql), [])
    assert " ".join(one.text.split()) == "SELECT id FROM orders WHERE id = 5"
