from itertools import starmap

import pytest

from slowtrial.errors import StopError
from slowtrial.plan import Step, differences, from_json, from_tree, pasted, summed

BATCH = (
    "id\tselect_type\ttable\tpartitions\ttype\tpossible_keys\tkey\tkey_len\tref\trows"
    "\tfiltered\tExtra\n"
    "1\tSIMPLE\to\tNULL\tALL\tNULL\tNULL\tNULL\tNULL\t996203\t10.00\tUsing where\n"
    "1\tSIMPLE\tc\tNULL\teq_ref\tPRIMARY\tPRIMARY\t4\tshop.o.customer_id\t1\t100.00\tNULL\n"
)
BOX = """
+------+-------------+-------+--------+----------+---------+---------+------+--------+-------------+
| id   | select_type | table | type   | possible | key     | key_len | ref  | rows   | Extra       |
+------+-------------+-------+--------+----------+---------+---------+------+--------+-------------+
|    1 | SIMPLE      | o     | ALL    | NULL     | NULL    | NULL    | NULL | 996203 | Using where |
|    1 | SIMPLE      | c     | eq_ref | PRIMARY  | PRIMARY | 4       | x    | 1      |             |
+------+-------------+-------+--------+----------+---------+---------+------+--------+-------------+
2 rows in set (0.001 sec)
"""
STANDING = """
*************************** 1. row ***************************
           id: 1
        table: o
         type: ALL
          key: NULL
         rows: 996203
        Extra: Using where
*************************** 2. row ***************************
           id: 1
        table: c
         type: eq_ref
          key: PRIMARY
         rows: 1
        Extra: NULL
"""
TREE = """-> Limit: 3 row(s)  (cost=1 rows=3) (actual time=142..142 rows=3 loops=1)
    -> Nested loop inner join  (cost=1 rows=9) (actual time=142..142 rows=3 loops=1)
        -> Filter: (a = 'x on y') (actual time=0.4..137 rows=20157 loops=1)
            -> Table scan on o  (cost=1 rows=9) (actual time=0.08..103 rows=1e+6 loops=1)
        -> Single-row index lookup on c using PRIMARY (id=o.id) (actual time=0..1 rows=1 loops=23)
    -> Index range scan on d using a over (1 <= x)  (cost=1 rows=1) (never executed)
"""


@pytest.mark.parametrize("text", [BATCH, BOX, STANDING])
def test_reads_what_clients_print(text: str) -> None:
    first, second = pasted(text)
    assert first == Step("o", "ALL", "", first.key_length, 996203, "Using where", first.select)
    assert second.shape == ("c", "eq_ref", "primary")


@pytest.mark.parametrize(
    "text", ["", "hello", "id\ttable\n1\tNULL\n", '{"query_block": {}}', "*****\n"]
)
def test_refuses_what_is_no_plan(text: str) -> None:
    with pytest.raises(StopError):
        pasted(text)


def test_reads_the_rows_of_both_servers() -> None:
    assert summed(from_tree(TREE)) == {"o": 1_000_000, "c": 23, "d": 0}
    block = {
        "nested_loop": [
            {"table": {"table_name": "o", "r_loops": 1, "r_rows": 1000}},
            {"block-nl-join": {"table": {"table_name": "c", "r_loops": 4, "r_rows": 2.5}}},
            {"table": {"table_name": "d", "r_loops": 0, "r_rows": None}},
            {"table": {"table_name": "e", "rows": 5}},
        ]
    }
    assert summed(from_json(block)) == {"o": 1000, "c": 10, "d": 0}


def test_tells_plans_apart() -> None:
    here, there = pasted(BATCH), pasted(STANDING)
    assert differences(here, there) == []
    assert differences(here, there[::-1]) == ["the tables are read in another order"]
    assert differences(here, list(starmap(Step, [("c", "ALL", "", "", 1, "", "")]))) == [
        "only on the copy: ALL on o",
        "only on the copy: eq_ref on c with index PRIMARY",
        "only in the plan given: ALL on c",
    ]
