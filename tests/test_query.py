import time

import pytest

from slowtrial.errors import UsageError
from slowtrial.query import functions, read, variables


@pytest.mark.parametrize(
    ("given", "text"),
    [
        ("select 1;", "select 1"),
        ("select 1\\G", "select 1"),
        ("USE shop;\nSET timestamp=1790000000;\nselect 1;", "select 1"),
        ("select * from t for update", "select * from t"),
        ("select * from t for update of t nowait", "select * from t"),
        (
            "select a from (select b from t for share skip locked) x",
            "select a from (select b from t ) x",
        ),
        ("select * from t lock in share mode", "select * from t"),
        ("(select 1) union (select 2)", "(select 1) union (select 2)"),
        (
            "update low_priority a join b on a.x = b.x set a.y = (select 1) where a.id = 5 limit 3",
            "SELECT * FROM a join b on a.x = b.x where a.id = 5 limit 3",
        ),
        ("update t set a = 1", "SELECT * FROM t"),
        ("delete quick from t where a = 1 returning id", "SELECT * from t where a = 1"),
        ("delete a from t a join u on a.x = u.x", "SELECT * from t a join u on a.x = u.x"),
        ("delete from a using t a join b where a.y = 1", "SELECT * FROM  t a join b where a.y = 1"),
        (
            "delete from t where a in (select b from u join v using (i))",
            "SELECT * from t where a in (select b from u join v using (i))",
        ),
        (
            "with q as (select 1) update t join q set a = 1 where b = 2",
            "with q as (select 1) SELECT * FROM t join q where b = 2",
        ),
        ("insert into t (a) select b from u on duplicate key update a = 1", "select b from u"),
        ("replace into t (select 1 from u)", "select 1 from u"),
    ],
)
def test_turns_a_statement_into_a_query(given: str, text: str) -> None:
    assert read(given).text.strip() == text


def test_keeps_the_clock_of_the_log_and_tells_what_it_left_out() -> None:
    found = read("SET timestamp=1790000000.5; update t set a = (select max(b) from u);")
    assert found.now == 1790000000
    assert found.was == "UPDATE"
    assert found.notes == [
        "the rows of the UPDATE are read and nothing is written",
        "what the queries in SET read is not counted",
    ]


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        ("", "there is no query"),
        (";;", "there is no query"),
        ("-- nothing", "there is no query"),
        ("select 1; drop table t", "there are 2 statements"),
        ("select 1; select 2", "there are 2 statements"),
        ("set timestamp=1; drop table t", "DROP cannot be tried"),
        ("drop table t", "DROP cannot be tried"),
        ("explain select 1", "EXPLAIN cannot be tried"),
        ("call p()", "CALL cannot be tried"),
        ("with q as (select 1) drop table q", "SELECT"),
        ("insert into t values (1)", "an INSERT reads nothing"),
        ("insert into t values ((select 1))", "an INSERT reads nothing"),
        ("insert into t set a = (select 1)", "an INSERT reads nothing"),
        ("update t", "this UPDATE has no SET"),
        ("delete t", "this DELETE has no FROM"),
        ("select 1 into outfile '/tmp/x'", "INTO writes"),
        ("select a into @b from t", "INTO writes"),
        ("select 1 /*!50000 into outfile '/tmp/x' */", "a comment that the server runs"),
        ("select 1 /*M! into outfile '/tmp/x' */", "a comment that the server runs"),
        ("select sleep(5)", "SLEEP() cannot be tried"),
        ("select get_lock ('a', 1)", "GET_LOCK() cannot be tried"),
        ("select `sleep`(5)", "SLEEP() cannot be tried"),
        ("select *\nfrom t\nwhere a = ?", "line 3 has the placeholder ?"),
        ("select * from t where a = :id", "line 1 has the placeholder :id"),
        ("select * from t where a = %s", "line 1 has the placeholder %s"),
        ("select 'a", "ends inside a string"),
        ("select 1 /* a", "ends inside a string"),
        ("select '" + "a" * 1024 * 1024 + "'", "longer than 1 MiB"),
    ],
)
def test_refuses_what_is_no_reading(given: str, reason: str) -> None:
    with pytest.raises(UsageError) as error:
        read(given)
    if reason != "SELECT":
        assert reason in str(error.value)


def test_a_word_in_a_string_or_a_name_is_no_reason_to_refuse() -> None:
    assert read("select 'into', `into`, sleep from t").text


def test_finds_functions_and_variables() -> None:
    assert functions("select Now(), `odd`(1), count (*) from t") == {"now", "odd", "count"}
    assert variables("select @a, @b := 1, @@version, @c") == {"@a", "@c"}


def test_a_long_query_is_read_in_no_time() -> None:
    started = time.process_time()
    read(" or ".join(["select * from t where a = 1", *(f"a = {one}" for one in range(50_000))]))
    assert time.process_time() - started < 20
