import json
from pathlib import Path

import pytest
from tests.lab import run

from slowtrial.slowlog import DAMAGED, Log, shape

HEAD = "# User@Host: root[root] @ localhost []  Id:     8\n"
START = """/usr/sbin/mysqld, Version: 8.4.13 (MySQL Community Server - GPL). started with:
Tcp port: 3306  Unix socket: /var/run/mysqld/mysqld.sock
Time                 Id Command    Argument
"""


CLOCK = "SET timestamp=1790000000;\n"


def entry(sql: str, seconds: float = 1, rows: int = 100, sent: int = 1) -> str:
    return (
        f"# Time: 2026-12-27T10:00:00.000001Z\n{HEAD}"
        f"# Query_time: {seconds}  Lock_time: 0.1 Rows_sent: {sent}  Rows_examined: {rows}\n"
        + CLOCK
        + sql
        + ";\n"
    )


def summarized(text: str) -> Log:
    log = Log()
    log.add(text.splitlines(keepends=True))
    return log


@pytest.mark.parametrize(
    ("sql", "text"),
    [
        (
            "select * from t where a=5 and b in (1,-2,'x')",
            "SELECT * FROM t WHERE a = ? AND b IN (?, ...)",
        ),
        (
            "SELECT  *\nFROM t  WHERE a = 'y' AND b IN (7)",
            "SELECT * FROM t WHERE a = ? AND b IN (?, ...)",
        ),
        ("insert into t values (1,'a'),(2,'b')", "INSERT INTO t VALUES (?, ...), ..."),
        (
            "select count(*), a.b from `x y` a limit 5, 10",
            "SELECT COUNT(*), a.b FROM `x y` a LIMIT ?, ...",
        ),
        ("select a - 5, -5, (a)-5 from t", "SELECT a - ?, ..., (a) - ? FROM t"),
        ("select 1 /* secret */ -- secret", "SELECT ?"),
        ("select 'C:\\' , 'secret'", DAMAGED),
    ],
)
def test_gives_queries_one_shape(sql: str, text: str) -> None:
    assert shape(sql) == text


def test_adds_up_by_shape() -> None:
    log = summarized(
        START
        + entry("select * from t where a = 1", 1.5, 1000)
        + entry("SELECT * FROM t WHERE a = 2", 2.5, 3000)
        + START
        + entry("# administrator command: Quit").replace("SET timestamp=1790000000;\n", "")
    )
    assert (log.entries, log.damaged, log.skipped) == (3, 0, 0)
    first, second = log.shapes.values()
    assert (first.count, first.seconds, first.slowest, first.examined) == (2, 4, 2.5, 4000)
    assert first.example == "SET timestamp=1790000000;\nSELECT * FROM t WHERE a = 2;"
    assert second.text == "administrator command: Quit"


def test_text_in_a_query_is_no_entry() -> None:
    fake = entry("select 7", 9999)
    log = summarized(
        entry("insert into notes values ('x\nFAKEy')".replace("FAKE", fake)) + entry("select 2")
    )
    assert [one.text for one in log.shapes.values()] == [
        "INSERT INTO notes VALUES (?)",
        "SELECT ?",
    ]
    assert sum(one.seconds for one in log.shapes.values()) == 2


def test_an_entry_that_is_cut_off_hides_no_other_one() -> None:
    cut = entry("select 'secret").replace("secret;", "secret")
    log = summarized(entry("select 1") + cut + entry("select a from t") + entry("select b from t"))
    assert (log.entries, log.damaged) == (4, 1)
    assert "SELECT a FROM t" in log.shapes
    assert "SELECT b FROM t" in log.shapes
    assert DAMAGED in log.shapes


def test_reads_the_log_of_mariadb() -> None:
    text = """# User@Host: root[root] @ localhost []
# Thread_id: 5  Schema: shop  QC_hit: No
# Query_time: 0.250000  Lock_time: 0.000100  Rows_sent: 3  Rows_examined: 700
# Rows_affected: 0  Bytes_sent: 100
# Full_scan: Yes  Full_join: No  Tmp_table: No  Tmp_table_on_disk: No
#
# explain: id	select_type	table	type
#
use shop;
SET timestamp=1790000000;
select * from t;
"""
    [one] = summarized(text).shapes.values()
    assert (one.text, one.seconds, one.examined, one.sent) == ("SELECT * FROM t", 0.25, 700, 3)


def test_lists_the_worst_and_says_what_is_left(tmp_path: Path) -> None:
    file = tmp_path / "slow.log"
    file.write_text(
        entry("select a from t", 3, 10) + entry("select b from t", 1, 5000) * 2 + entry("select 1")
    )
    result = run("log", "--top", "1", str(file))
    assert result.stdout == (
        "4 queries of 3 shapes, 6.00 s in all\n\n"
        "1  3.00 s (50%), 1 time, slowest 3.00 s, reads 10 rows to return 1\n"
        "   SELECT a FROM t\n\n"
        "2 more shapes, --top 3 lists all\n"
    )
    assert "1  2.00 s (33%), 2 times" in run("log", "--sort", "rows", str(file)).stdout
    assert "b FROM t" in run("log", "--sort", "count", "--top", "1", str(file)).stdout
    example = run("log", "--example", "1", str(file))
    assert example.stdout == "SET timestamp=1790000000;\nselect a from t;\n"
    assert run("log", "--example", "9", str(file)).returncode == 1


def test_names_what_it_could_not_read(tmp_path: Path) -> None:
    file = tmp_path / "slow.log"
    file.write_text("a rest of something;\n" + entry("select 'secret")[:-2])
    result = run("log", str(file))
    assert result.returncode == 3
    assert "Not complete: 1 query cut off or damaged" in result.stdout
    assert "Not complete: 1 piece of the log is no entry" in result.stdout
    assert "secret" not in result.stdout
    document = json.loads(run("log", "--json", str(file)).stdout)
    assert (document["queries"], document["damaged"], document["skipped"]) == (1, 1, 1)
    assert document["shapes"][0]["query"] == DAMAGED


def test_gives_no_example_that_is_cut_off() -> None:
    cut = entry("select 'secret", 9).replace("secret;", "secret") + entry("select 1")
    result = run("log", "--example", "1", "-", given=cut)
    assert (result.returncode, result.stdout) == (1, "")
    assert "cut off or damaged" in result.stderr


def test_reads_standard_input_and_refuses_other_files(tmp_path: Path) -> None:
    assert run("log", "-", given=entry("select '\u20ac' from t")).returncode == 0
    empty = run("log", "-", given="nothing here\n")
    assert (empty.returncode, empty.stdout) == (1, "")
    assert "no entry of a slow query log was found" in empty.stderr
    assert run("log", str(tmp_path / "nowhere")).returncode == 1
    assert run("log", str(tmp_path)).returncode == 1


def test_long_texts_are_cut_and_say_so() -> None:
    names = ", ".join(f"column_{number}" for number in range(100))
    result = run("log", "-", given=entry("select NAMES from t".replace("NAMES", names)))
    assert "characters)" in result.stdout
    assert shape("insert into t values " + "(1, 'secret'), " * 20_000).endswith(" ...")
    assert "secret" not in shape("insert into t values " + "(1, 'secret'), " * 20_000)
