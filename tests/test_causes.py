import pytest
from tests.made import facts, reading, step

from slowtrial.causes import Cause, causes, hidden_in
from slowtrial.plan import Step

ORDERS = "SELECT id FROM orders"
WHOLE = step("orders", "ALL")


def told(sql: str, steps: list[Step], *, is_mariadb: bool = False) -> list[Cause]:
    found = facts(sql)
    hidden = hidden_in(found, steps, is_mariadb=is_mariadb)
    return causes(sql, found, steps, reading(1_000_000, 5000, returned=10), hidden)


@pytest.mark.parametrize(
    ("query", "plan", "code", "words"),
    [
        ("WHERE customer_id = 5", WHOLE, "no-index", "starts with customer_id"),
        ("WHERE status = 'a'", WHOLE, "not-leading", "total_status (total, status)"),
        ("WHERE created_at > 5", WHOLE, "not-chosen", "created (created_at) fits"),
        ("WHERE customer_id = 5 OR created_at = 5", WHOLE, "either", "joined by OR"),
        ("", WHOLE, "everything", "every row of orders"),
        ("WHERE CONCAT(status, 'x', remark) = 'a'", WHOLE, "unserved", "CONCAT(status, ?, remark)"),
        ("WHERE DATE(created_at) = '2026-01-01'", WHOLE, "hidden", "hides orders.created_at"),
        ("WHERE status = 5", WHOLE, "hidden", "compared with a number"),
        ("WHERE status LIKE '%a'", WHOLE, "hidden", "wildcard"),
        ("ORDER BY id LIMIT 5, 5000", WHOLE, "", ""),
        ("ORDER BY id LIMIT 5000, 5", WHOLE, "offset", "5,000 rows first"),
        ("ORDER BY RAND()", WHOLE, "random", "random number"),
        (
            "WHERE customer_id = 5 ORDER BY created_at",
            step("orders", "index", "created"),
            "order-first",
            "follows index created",
        ),
        (
            "WHERE customer_id = 5 ORDER BY total",
            step("orders", "ALL", extra="Using where; Using filesort"),
            "sort",
            "by total",
        ),
        (
            "WHERE total > 5 AND status = 'a'",
            step("orders", "range", "total_status", 1_000_000),
            "after-range",
            "the range on total comes before status",
        ),
        (
            "WHERE created_at > 5 AND customer_id = 5",
            step("orders", "range", "created", 1_000_000),
            "half",
            "customer_id is checked one by one",
        ),
    ],
)
def test_names_the_cause(query: str, plan: Step, code: str, words: str) -> None:
    found = told(f"{ORDERS} {query}", [plan])
    if code:
        assert [one.text for one in found if one.code == code and words in one.text]
    else:
        assert "offset" not in {one.code for one in found}


def test_a_small_table_is_no_reason() -> None:
    sql = "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.city = 'a'"
    found = told(sql, [step("c", "ALL", actual=9), step("o", "ALL", actual=1_000_000)])
    assert {one.table for one in found} == {"o"}


def test_a_hint_explains_why_an_index_is_not_used() -> None:
    found = told("SELECT id FROM orders FORCE INDEX (total_status) WHERE created_at = 5", [WHOLE])
    assert [one.code for one in found] == ["hint"]


def test_believes_the_plan_and_not_the_rule() -> None:
    query = "SELECT id FROM orders WHERE DATE(created_at) = '2026-01-01'"
    seen = [step("orders", "range", "created", 5)]
    assert "hidden" not in {one.code for one in told(query, seen, is_mariadb=True)}
    assert "hidden" in {one.code for one in told(query, seen)}


def test_says_when_there_is_little_to_win() -> None:
    found = causes("SELECT 1", facts("SELECT 1"), [], reading(5, 5), [])
    assert [one.code for one in found] == ["little-waste"]
    assert causes("SELECT 1", facts("SELECT 1"), [], reading(5000, 5), []) == []
    assert causes("SELECT 1", facts("SELECT 1"), [], None, []) == []


def test_shows_no_values() -> None:
    [one] = told("SELECT id FROM orders WHERE LEFT(status, 7) = 'secret'", [WHOLE])
    assert one.text.startswith("LEFT(status, ?) = ? hides orders.status")
