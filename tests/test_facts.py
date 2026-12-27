import pytest
from tests.made import facts, use

from slowtrial.facts import Obstacle, parse, table_names

ORDERS = "SELECT id FROM orders WHERE"


@pytest.mark.parametrize(
    ("condition", "place", "columns"),
    [
        ("customer_id = 5", "equal", ["customer_id"]),
        ("5 = customer_id", "equal", ["customer_id"]),
        ("customer_id <=> 5", "equal", ["customer_id"]),
        ("status IS NULL", "equal", ["status"]),
        ("customer_id IN (5)", "equal", ["customer_id"]),
        ("customer_id IN (5, 6)", "several", ["customer_id"]),
        ("(status = 'a' OR status = 'b')", "several", ["status"]),
        ("total > 5 AND (customer_id < 6)", "ranges", ["total", "customer_id"]),
        ("total BETWEEN 5 AND 6", "ranges", ["total"]),
        ("status LIKE 'a%'", "ranges", ["status"]),
        ("status <> 'a'", "unequal", ["status"]),
        ("status NOT IN ('a', 'b')", "unequal", ["status"]),
        ("status IS NOT NULL", "unequal", ["status"]),
        ("created_at > NOW() - INTERVAL 1 DAY", "ranges", ["created_at"]),
        ("customer_id IN (SELECT id FROM customers)", "joins", ["customer_id"]),
        ("customer_id = (SELECT MAX(id) FROM customers)", "equal", ["customer_id"]),
    ],
)
def test_places_conditions(condition: str, place: str, columns: list[str]) -> None:
    assert getattr(use(f"{ORDERS} {condition}"), place) == columns


@pytest.mark.parametrize(
    "condition",
    [
        "status <> 5",
        "CONCAT(status, remark) = 'a'",
        "NOT (customer_id = 5)",
        "NOT status LIKE 'a%'",
        "total = customer_id",
        "customer_id = RAND()",
        "customer_id = 5 OR total + 1 = 3",
        "(customer_id, total) = (1, 2)",
    ],
)
def test_leaves_conditions_that_no_index_serves(condition: str) -> None:
    found = use(f"{ORDERS} {condition}")
    assert found.own + found.joins == []
    assert found.is_compared
    assert found.unserved


@pytest.mark.parametrize(
    ("condition", "obstacle"),
    [
        ("DATE(created_at) = '2026-01-01'", Obstacle.WRAPPED),
        ("customer_id + 1 = 5", Obstacle.WRAPPED),
        ("DATE(created_at) IN ('2026-01-01')", Obstacle.WRAPPED),
        ("status = 5", Obstacle.NUMBER),
        ("status = -5", Obstacle.NUMBER),
        ("status IN (5, 6)", Obstacle.NUMBER),
        ("status = customer_id", Obstacle.NUMBER),
        ("status LIKE '%a'", Obstacle.WILDCARD),
    ],
)
def test_sees_what_hides_a_column(condition: str, obstacle: Obstacle) -> None:
    found = use(f"{ORDERS} {condition}")
    assert [one.obstacle for one in found.hidden] == [obstacle]
    assert not found.equal


def test_a_number_column_with_a_text_value_is_fine() -> None:
    assert use("SELECT id FROM orders WHERE customer_id = '5'").hidden == []


def test_only_the_side_that_is_converted_loses_its_index() -> None:
    orders, customers = facts(
        "SELECT o.id FROM orders o JOIN customers c ON c.code = o.status AND c.exact = o.status"
    ).uses
    assert [(one.column.name, one.other) for one in orders.hidden] == [("status", "c.exact")]
    assert [(one.column.name, one.other) for one in customers.hidden] == [("code", "o.status")]
    assert customers.joins == ["exact"]


def test_an_outer_join_filters_only_its_own_side() -> None:
    orders, customers = facts(
        "SELECT o.id FROM orders o LEFT JOIN customers c"
        " ON c.id = o.customer_id AND o.status = 'a' AND c.city = 'b'"
    ).uses
    assert (orders.equal, orders.joins) == ([], [])
    assert (customers.equal, customers.joins) == (["city"], ["id"])


def test_a_value_from_a_query_about_the_same_row_is_none() -> None:
    found = facts(
        "SELECT id FROM orders o WHERE customer_id ="
        " (SELECT MAX(id) FROM customers c WHERE c.city = o.status)"
    )
    assert found.uses[1].equal == []


def test_columns_of_the_query_outside_are_values() -> None:
    inner = facts(
        "SELECT id FROM customers c WHERE EXISTS"
        " (SELECT 1 FROM orders o WHERE o.customer_id = c.id AND status = 'a')"
    ).uses[0]
    assert inner.equal == ["customer_id", "status"]


def test_reads_order_and_group() -> None:
    assert use("SELECT total t FROM orders ORDER BY t DESC, 1, created_at").order == [
        ("total", True),
        ("created_at", False),
    ]
    assert use("SELECT status, COUNT(*) FROM orders GROUP BY 1 ORDER BY 2").group == ["status"]
    assert use("SELECT status FROM orders GROUP BY status WITH ROLLUP").group == []
    assert use("SELECT id FROM orders ORDER BY total + 1").order == []
    two = facts("SELECT 1 FROM orders o, customers c ORDER BY o.total, c.city").uses
    assert [one.order for one in two] == [[], []]


def test_knows_which_columns_are_needed() -> None:
    assert use("SELECT * FROM orders").needs_all
    assert use("SELECT o.* FROM orders o").needs_all
    assert use("SELECT total FROM orders WHERE status = 'a'").needed == {"total", "status"}


def test_reads_what_is_about_the_whole_query() -> None:
    found = facts("SELECT id FROM orders ORDER BY RAND() LIMIT 10 OFFSET 5000")
    assert (found.offset, found.is_random, found.is_limited) == (5000, True, True)
    assert facts("SELECT id FROM elsewhere.orders, nowhere").outside == ["orders", "nowhere"]


def test_knows_its_own_tables() -> None:
    tree = parse("WITH q AS (SELECT 1 FROM a) SELECT 1 FROM q, shop.b, other.c JOIN d")
    assert tree is not None
    assert table_names(tree, "shop") == {"a", "b", "d"}


def test_a_query_that_cannot_be_read_gives_nothing() -> None:
    assert parse("SELECT FROM WHERE") is None
    assert parse("DROP TABLE t") is None
    assert parse("SELECT " + "(" * 5000 + "1" + ")" * 5000) is None
    assert facts("SELECT FROM WHERE").uses == []
