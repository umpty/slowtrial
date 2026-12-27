import pytest
from tests.made import facts, index, shop

from slowtrial.ideas import NewIndex, doubles, ideas
from slowtrial.schema import Part


def shown(sql: str, *, has_descending: bool = True) -> list[str]:
    return [
        " + ".join(one.shown for one in idea)
        for idea in ideas(facts(sql), {}, has_descending=has_descending)
    ]


@pytest.mark.parametrize(
    ("query", "first"),
    [
        ("SELECT * FROM orders WHERE customer_id = 5", "orders (customer_id)"),
        (
            "SELECT * FROM orders WHERE created_at > 5 AND customer_id = 5",
            "orders (customer_id, created_at)",
        ),
        (
            "SELECT * FROM orders WHERE customer_id = 5 ORDER BY created_at DESC, total DESC",
            "orders (customer_id, created_at, total)",
        ),
        (
            "SELECT * FROM orders WHERE customer_id = 5 ORDER BY created_at DESC, total",
            "orders (customer_id, created_at DESC, total)",
        ),
        ("SELECT * FROM orders WHERE customer_id = 5 ORDER BY id", "orders (customer_id)"),
        (
            "SELECT * FROM orders WHERE customer_id = 5 OR status = 'a'",
            "orders (customer_id) + orders (status)",
        ),
        ("SELECT * FROM orders WHERE remark = 'a'", "orders (remark(100))"),
        ("SELECT customer_id, COUNT(*) FROM orders GROUP BY 1", "orders (customer_id)"),
        (
            "SELECT * FROM orders WHERE status = 'a' AND total = 5 AND customer_id = 3",
            "orders (total, status, customer_id)",
        ),
        (
            "SELECT c.* FROM customers c JOIN orders o ON o.customer_id = c.id",
            "orders (customer_id)",
        ),
    ],
)
def test_the_first_idea(query: str, first: str) -> None:
    assert shown(query)[0] == first


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM orders",
        "SELECT * FROM orders WHERE id = 5 AND status = 'a'",
        "SELECT * FROM orders WHERE created_at = 5",
        "SELECT * FROM orders WHERE total = 5 AND status = 'a'",
        "SELECT * FROM orders WHERE place = 5",
        "SELECT * FROM orders ORDER BY id",
        "SELECT * FROM orders ORDER BY remark",
        "SELECT * FROM customers WHERE email = 'a'",
    ],
)
def test_no_idea_where_none_is_needed_or_possible(query: str) -> None:
    assert shown(query) == []


def test_without_descending_indexes_a_mixed_order_is_left() -> None:
    query = "SELECT * FROM orders ORDER BY customer_id DESC, total"
    assert shown(query) == ["orders (customer_id DESC, total)"]
    assert shown(query, has_descending=False) == []


def test_a_wide_index_comes_last_and_is_marked() -> None:
    found = ideas(facts("SELECT total FROM orders WHERE customer_id = 5"), {}, has_descending=True)
    assert [one.shown for [one] in found] == [
        "orders (customer_id)",
        "orders (customer_id, total)",
    ]
    assert [one.is_wide for [one] in found] == [False, True]


def test_the_table_that_is_read_most_comes_first() -> None:
    query = "SELECT * FROM orders o, customers c WHERE o.customer_id = 5 AND c.city = 'a'"
    first = ideas(facts(query), {"c": 9, "o": 1}, has_descending=True)[0]
    assert first[0].table == "customers"


def test_old_row_formats_have_less_room() -> None:
    tables = shop()
    tables["orders"].row_format = "Compact"
    assert tables["orders"].key_bytes == 767


def test_makes_a_statement_with_a_free_name() -> None:
    new = NewIndex("my `t`", (Part("a b"), Part("c", 20), Part("d", None, is_descending=True)))
    assert new.create("n") == "CREATE INDEX `n` ON `my ``t``` (`a b`, `c`(20), `d` DESC)"
    assert new.name([]) == "a b_c_d"
    assert new.name(["A B_C_D", "a b_c_d_2"]) == "a b_c_d_3"
    assert len(NewIndex("t", tuple(Part("x" * 60) for _ in range(3))).name(["y"])) <= 64


def test_knows_what_becomes_double() -> None:
    table = shop()["orders"]
    table.indexes.append(index("only", "total", is_unique=True))
    new = NewIndex("orders", (Part("total"), Part("status"), Part("id")))
    assert doubles(table, new) == ["total_status"]
