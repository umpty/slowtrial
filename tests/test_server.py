"""What the program does on real servers. Each test runs on every image."""

import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from tests.lab import MARKED, SCRIPT, Lab, run

from slowtrial.address import parse
from slowtrial.server import Server

DAY = "SELECT id, total FROM orders WHERE DATE(created_at) = '2025-09-17'"
CUSTOMER = "SELECT id FROM orders WHERE customer_id = 77 AND status = 'open' ORDER BY created_at"
SLOW = "SELECT COUNT(*) FROM orders a JOIN orders b ON a.total < b.total"


def codes(document: dict[str, Any]) -> set[str]:
    return {str(one["code"]) for one in document["causes"]}


def best(document: dict[str, Any]) -> dict[str, Any]:
    chosen: dict[str, Any] = document["variants"][document["best"]]
    return chosen


def test_finds_a_rewrite_that_needs_no_index(shop: Lab) -> None:
    found = shop.why("SELECT id FROM orders WHERE created_at + INTERVAL 0 DAY = '2025-09-17'")
    assert "hidden" in codes(found)
    found = shop.why(
        "SELECT COUNT(*) FROM orders WHERE YEAR(created_at) = 2025 AND MONTH(created_at) = 3"
    )
    assert "hidden" in codes(found)
    assert best(found)["indexes"] == []
    assert best(found)["result"] == "same result"
    assert best(found)["reading"]["rows_read"] * 5 < found["query"]["reading"]["rows_read"]
    assert found["statements"] == []


def test_says_nothing_about_a_function_that_the_server_sees_through(shop: Lab) -> None:
    found = shop.why(DAY)
    if shop.is_mariadb and shop.number >= (11, 1):
        assert codes(found) == {"little-waste"}
        assert found["variants"] == []
    else:
        assert best(found)["rewrite"]["changes"] == [
            {
                "before": "DATE(created_at) = ?",
                "after": "created_at >= ? AND created_at < ? + INTERVAL 1 DAY",
            }
        ]


def test_proves_an_index_and_prints_a_statement_that_works(shop: Lab) -> None:
    found = shop.why(CUSTOMER)
    assert best(found)["verdict"] == "faster"
    assert best(found)["indexes"][0]["columns"] == ["customer_id", "status", "created_at"]
    assert best(found)["indexes"][0]["bytes"] > 1024 * 1024
    assert found["prices"][0]["inserts"] == 10_000
    [statement] = found["statements"]
    shop.ask(statement)
    try:
        after = shop.why(CUSTOMER)
        assert after["query"]["plan"][0]["index"] == "customer_id_status_created_at"
        assert after["variants"] == []
        assert codes(after) == {"little-waste"}
    finally:
        shop.ask("DROP INDEX customer_id_status_created_at ON orders")


def test_does_not_praise_an_index_that_does_not_help(shop: Lab) -> None:
    found = shop.why("SELECT SUM(id) FROM orders WHERE total >= 0", "--index", "orders(total)")
    assert found["best"] is None
    assert found["variants"][0]["verdict"] != "faster"
    text = shop.run(
        "why", "--index", "orders(remark(20))", "-", given="SELECT id FROM digits, orders LIMIT 5"
    )
    assert "not used by the server" in text.stdout


def test_reads_what_an_update_or_delete_would_change(shop: Lab) -> None:
    for statement, was in (
        ("UPDATE orders SET status = 'sent' WHERE reference = 'R1'", "UPDATE"),
        ("DELETE FROM orders WHERE reference = 'R1'", "DELETE"),
        ("INSERT INTO digits SELECT id FROM orders WHERE reference = 'R1'", "INSERT"),
    ):
        found = shop.why(statement)
        assert found["statement"] == was
        assert best(found)["indexes"][0]["columns"] == ["reference"]
        shop.reset()


SNEAKY = (
    "CREATE FUNCTION sneaky() RETURNS INT MODIFIES SQL DATA"
    " BEGIN INSERT INTO digits VALUES (10); RETURN 1; END"
)
SETTING = (
    "CREATE FUNCTION setting() RETURNS INT NO SQL"
    " BEGIN SET GLOBAL max_connections = 77; RETURN 1; END"
)
MAKE_FUNCTIONS = (
    SNEAKY,
    SETTING,
    "CREATE VIEW behind AS SELECT id, setting() AS s FROM orders",
    "CREATE VIEW further AS SELECT * FROM behind",
)
DROP_FUNCTIONS = (
    "DROP VIEW further",
    "DROP VIEW behind",
    "DROP FUNCTION setting",
    "DROP FUNCTION sneaky",
)


def test_refuses_stored_functions_also_when_only_explaining(shop: Lab) -> None:
    before = shop.ask("SELECT @@GLOBAL.max_connections")
    shop.ask(*MAKE_FUNCTIONS)
    try:
        for query in (
            "SELECT id FROM orders WHERE id = setting()",
            "SELECT id FROM orders WHERE id = `setting` ()",
            "WITH setting (a) AS (SELECT 1) SELECT setting() FROM setting",
            "SELECT id FROM orders WHERE id = shop.setting()",
            "SELECT * FROM behind LIMIT 1",
            "SELECT * FROM shop.further LIMIT 1",
            "UPDATE orders SET status = 'a' WHERE id = setting()",
        ):
            for arguments in ([], ["--dry-run"], ["--allow-unknown"]):
                result = shop.run("why", *arguments, "-", given=query)
                assert result.returncode == 2, query
                assert "setting()" in result.stderr
        for query in (
            "SELECT id FROM orders WHERE id = s\u00e8tting()",
            "SELECT id FROM orders WHERE id = `SETT\u00cfNG`()",
            "SELECT id FROM orders WHERE id = `setting `()",
            "SELECT id FROM orders WHERE id = \u212aelvin()",
        ):
            for arguments in (["--dry-run"], ["--dry-run", "--run-functions"]):
                result = shop.run("why", *arguments, "-", given=query)
                assert result.returncode == 2, query
                assert "can be another function for the server" in result.stderr
        assert shop.ask("SELECT @@GLOBAL.max_connections") == before
        wanted = shop.run("why", "--run-functions", "-", given="SELECT sneaky()")
        assert wanted.returncode == 1
        assert "READ ONLY transaction" in wanted.stderr
        shop.ask("DROP VIEW further", "DROP VIEW behind", "DROP FUNCTION setting")
        shop.ask("CREATE FUNCTION setting() RETURNS INT NO SQL RETURN 1")
        found = shop.why("SELECT setting()", "--run-functions")
        assert "setting() ran as part of the query" in found["notes"][0]
        shop.ask(*MAKE_FUNCTIONS[2:])
    finally:
        shop.ask(*DROP_FUNCTIONS)
    shop.reset()


def test_a_view_that_cannot_be_read_is_refused(shop: Lab) -> None:
    shop.ask(
        "CREATE USER narrow IDENTIFIED BY 'narrow-password'",
        "GRANT SELECT, INDEX, ALTER, CREATE, DROP, INSERT ON shop.* TO narrow",
    )
    settings = {
        "SLOWTRIAL_COPY": shop.address.replace("root@", "narrow@"),
        "SLOWTRIAL_PASSWORD": "narrow-password",
    }
    try:
        shop.ask("GRANT PROCESS, REPLICATION CLIENT ON *.* TO narrow")
        if shop.is_mariadb:
            shop.ask("GRANT REPLICA MONITOR ON *.* TO narrow")
        query = "SELECT id FROM open_orders LIMIT 1"
        result = run("why", "--dry-run", "-", given=query, settings=settings)
        assert result.returncode == 1
        assert "what the view shop.open_orders calls" in result.stderr
        assert "GRANT SHOW VIEW ON `shop`.* TO 'narrow'@'%'" in result.stderr
        odd = run("why", "--dry-run", "-", given="SELECT odd(1)", settings=settings)
        assert "whether odd is a function from a library" in odd.stderr
        shop.ask(*re.findall(r"GRANT .+? TO 'narrow'@'%'", result.stderr + odd.stderr))
        again = run("why", "--dry-run", "-", given=query, settings=settings)
        assert again.returncode == 0, again.stderr
        odd = run("why", "--dry-run", "-", given="SELECT odd(1)", settings=settings)
        assert "shop.odd" in odd.stderr
        plain = run(
            "why", "--dry-run", "-", given="SELECT NOW(), MAX(id) FROM orders", settings=settings
        )
        assert plain.returncode == 0, plain.stderr
    finally:
        shop.ask("DROP USER narrow")


def test_a_name_that_hides_the_rest_of_the_line_is_read_as_the_server_does(shop: Lab) -> None:
    trick = (
        "SELECT 1 --\u00a0 INTO OUTFILE '/tmp/written.txt' FROM (SELECT 1 AS `\u00a0`) t",
        "SELECT 1e5INTO OUTFILE '/tmp/written.txt'",
        "SELECT 1 --\u00a0 , SLEEP(1) FROM (SELECT 1 AS `\u00a0`) t",
    )
    for query in trick:
        assert shop.run("why", "--dry-run", "-", given=query).returncode == 2
    assert shop.ask("SELECT 1 --\u00a0 FROM (SELECT 5 AS `\u00a0`) t")


def test_refuses_a_query_that_the_settings_read_otherwise(shop: Lab) -> None:
    [[mode]] = shop.ask("SELECT @@GLOBAL.sql_mode")
    shop.ask("SET GLOBAL sql_mode = 'ANSI_QUOTES'")
    try:
        result = shop.run("why", "-", given="SELECT id FROM orders WHERE \"status\" = 'open'")
        plain = shop.run("why", "--dry-run", "-", given="SELECT id FROM orders WHERE id = 1")
    finally:
        shop.ask(f"SET GLOBAL sql_mode = '{mode}'")
    assert (result.returncode, "ANSI_QUOTES" in result.stderr) == (2, True)
    assert plain.returncode == 0


def test_an_index_is_not_rejected_for_the_last_digit_of_a_sum(shop: Lab) -> None:
    shop.ask(
        "CREATE TABLE loads (id INT PRIMARY KEY, state VARCHAR(20), at DATETIME, weight DOUBLE)",
        "INSERT INTO loads SELECT id, status, created_at, CRC32(id) % 100000 / 7e0 FROM orders",
    )
    try:
        found = shop.why(
            "SELECT SUM(weight), AVG(weight) FROM loads WHERE state = 'open' AND at > '2026-01-01'"
        )
    finally:
        shop.ask("DROP TABLE loads")
    assert best(found)["verdict"] == "faster"
    assert best(found)["indexes"][0]["columns"][:2] == ["state", "at"]
    results = {one["result"] for one in found["variants"]}
    assert results <= {"same result", "same result, rounded otherwise in the last digits", None}


@contextmanager
def held(shop: Lab, statement: str) -> Iterator[None]:
    """Another session with a transaction that is open and holds on to its tables."""
    with shop.connect() as connection, connection.cursor() as cursor:
        cursor.execute("BEGIN")
        cursor.execute(statement)
        cursor.fetchall()
        yield


def test_names_what_stays_behind_another_session(shop: Lab) -> None:
    process = start(shop, CUSTOMER, "--runs", "1000")
    wait_for(lambda: indexes_of(shop))
    with held(shop, "SELECT id FROM orders LIMIT 1"):
        output, errors = process.communicate(timeout=300)
        assert process.returncode in {1, 3}, output
        assert "is still there (Lock wait timeout exceeded" in errors + output
        [statement] = [
            one.rpartition("or ")[2]
            for one in (errors + output).splitlines()
            if "slowtrial_1 on orders is still there" in one
        ]
    shop.ask(statement)
    rest = shop.why("SELECT 1")
    assert all("removed what an earlier run left" in one for one in rest["notes"])
    shop.reset()


def test_an_index_that_could_not_be_made_is_a_gap(shop: Lab) -> None:
    with held(shop, "SELECT id FROM payments LIMIT 1"):
        found = shop.why("SELECT id FROM payments WHERE amount = 5", code=3)
    assert found["variants"][0]["verdict"] == "refused"
    assert "payments (amount) was not tried: Lock wait timeout" in found["incomplete"][0]


def indexes_of(shop: Lab) -> list[Any]:
    return shop.ask(
        "SELECT index_name FROM information_schema.statistics"
        " WHERE table_schema = 'shop' AND LEFT(index_name, 10) = 'slowtrial_'"
    )


def test_another_database_in_the_log_is_named(shop: Lab) -> None:
    found = shop.why("USE other; SELECT 1", "--dry-run")
    assert "USE other is left out: it runs in shop" in found["notes"]


def test_leaves_tables_of_other_engines_alone(shop: Lab) -> None:
    """An index on a MERGE table makes it unreadable, and it cannot be dropped any more."""
    shop.ask(
        "CREATE TABLE part (id INT, a INT, KEY (id)) ENGINE = MyISAM",
        "INSERT INTO part SELECT d, d FROM digits",
        "CREATE TABLE merged (id INT, a INT, KEY (id)) ENGINE = MERGE UNION = (part)",
    )
    try:
        for arguments in ([], ["--index", "merged(a)"], ["--dry-run"]):
            result = shop.run("why", *arguments, "-", given="SELECT * FROM merged WHERE a = 5")
            assert result.returncode == 1
            assert "shop.merged has the engine mrg_myisam" in result.stderr.lower()
        own = shop.run("why", "--index", "merged(a)", "-", given="SELECT 1")
        assert "merged has the engine mrg_myisam, which gets no index" in own.stderr.lower()
        assert shop.ask("SELECT a FROM merged WHERE a = 5") == [(5,)]
        assert shop.run("why", "-", given="SELECT * FROM part WHERE a = 5").returncode == 0
    finally:
        shop.ask("DROP TABLE merged", "DROP TABLE part")


def test_nothing_goes_into_the_log_for_replicas(shop: Lab) -> None:
    before = shop.ask("SHOW BINARY LOGS")
    assert best(shop.why(CUSTOMER))["indexes"]
    assert shop.ask("SHOW BINARY LOGS") == before


def test_says_it_when_the_log_for_replicas_cannot_be_switched_off(shop: Lab) -> None:
    shop.ask(
        "CREATE USER narrow IDENTIFIED BY 'narrow-password'",
        "GRANT ALL ON shop.* TO narrow",
        f"GRANT PROCESS, {'REPLICA MONITOR' if shop.is_mariadb else 'REPLICATION CLIENT'}"
        " ON *.* TO narrow",
    )
    settings = {
        "SLOWTRIAL_COPY": shop.address.replace("root@", "narrow@"),
        "SLOWTRIAL_PASSWORD": "narrow-password",
    }
    try:
        told = run("why", "-", given="SELECT 1", settings=settings)
        [grant] = re.findall(r"every index .+ log too: (GRANT .+?);", told.stdout)
        assert (
            "binary log"
            not in run("why", "--dry-run", "-", given="SELECT 1", settings=settings).stdout
        )
        shop.ask(grant)
        assert "binary log" not in run("why", "-", given="SELECT 1", settings=settings).stdout
    finally:
        shop.ask("DROP USER narrow")
    assert "binary log" not in shop.run("why", "-", given="SELECT 1").stdout


def test_refuses_a_table_on_another_server(shop: Lab) -> None:
    if not shop.is_mariadb:
        pytest.skip("MySQL has to be started with it")
    shop.ask("INSTALL SONAME 'ha_federatedx'")
    try:
        shop.ask(
            "CREATE TABLE far ENGINE = FEDERATED"
            f" CONNECTION = 'mysql://root:{shop.password}@127.0.0.1:3306/shop/digits'",
            "CREATE VIEW near AS SELECT * FROM far",
        )
        for query in ("SELECT * FROM far", "SELECT * FROM near"):
            result = shop.run("why", "--dry-run", "-", given=query)
            assert result.returncode == 1
            assert "shop.far has the engine FEDERATED" in result.stderr
            assert shop.password not in result.stderr
    finally:
        shop.ask("DROP VIEW IF EXISTS near", "DROP TABLE IF EXISTS far")
        shop.ask("UNINSTALL SONAME 'ha_federatedx'")


def test_refuses_functions_from_a_library(shop: Lab) -> None:
    if shop.is_mariadb:
        pytest.skip("MariaDB comes without one")
    [[name]] = shop.ask(
        "SELECT MIN(udf_name) FROM performance_schema.user_defined_functions"
        " WHERE udf_name LIKE 'mysqlx%'"
    )
    accented = str(name).replace("e", "\u00e8")
    for form in ("SELECT {1}(1)", "WITH {0} (a) AS (SELECT 1) SELECT {0}(1) FROM {0}"):
        query = form.format(name, accented)
        assert shop.run("why", "--dry-run", "-", given=query).returncode == 2
    result = shop.run("why", "-", given=f"SELECT `{name}`(1)")
    assert result.returncode == 2
    assert f"{name}() comes from a library" in result.stderr


def test_joins_get_an_index_on_the_side_that_is_read(shop: Lab) -> None:
    found = shop.why(
        "SELECT c.id FROM customers c WHERE NOT EXISTS"
        " (SELECT 1 FROM orders o WHERE o.customer_id = c.id AND o.status = 'open') LIMIT 5"
    )
    assert best(found)["indexes"][0]["columns"] == ["customer_id", "status"]


def test_conditions_with_or_get_an_index_each(shop: Lab) -> None:
    found = shop.why("SELECT id FROM orders WHERE customer_id = 77 OR reference = 'R12345'")
    assert [one["columns"] for one in best(found)["indexes"]] == [["customer_id"], ["reference"]]
    assert len(found["statements"]) == 2


def test_compares_text_with_numbers_as_text(shop: Lab) -> None:
    found = shop.why("SELECT name FROM customers WHERE phone = 612345678")
    assert found["variants"][0]["rewrite"]["stricter"]
    assert found["variants"][0]["verdict"] == "faster"
    [[phone]] = shop.ask("SELECT phone FROM customers WHERE id = 5")
    query = "SELECT name FROM customers WHERE phone = {}"
    other = shop.why(query.format(int(phone)))
    assert other["variants"][0]["result"] == "another result"
    assert other["best"] is None


def test_names_two_collations(shop: Lab) -> None:
    found = shop.why(
        "SELECT /*+ JOIN_ORDER(o, c) */ c.text FROM orders o STRAIGHT_JOIN codes c"
        " ON c.code = o.status WHERE o.id < 50"
    )
    text = " ".join(one["text"] for one in found["causes"])
    if not shop.is_mariadb:
        assert "c.code and o.status have other collations" in text


def test_a_hint_is_taken_away(shop: Lab) -> None:
    found = shop.why("SELECT id FROM orders FORCE INDEX (created) WHERE id = 5")
    assert codes(found) == {"hint"}
    assert best(found)["rewrite"]["changes"][0] == {"before": "FORCE INDEX (created)", "after": ""}


def test_many_rows_are_timed_in_the_server(shop: Lab) -> None:
    found = shop.why("SELECT id, total FROM orders WHERE status = 'paid'")
    assert found["query"]["reading"]["rows_returned"] > 100_000
    assert any("without sending" in one for one in found["notes"])


def test_a_result_that_changes_by_itself_recommends_no_rewrite(shop: Lab) -> None:
    found = shop.why("SELECT id, RAND() FROM customers WHERE points + 1 = 5")
    assert found["variants"][0]["result"] == "the result changes by itself"
    assert found["best"] is None


def test_limit_without_a_full_order_is_no_other_result(shop: Lab) -> None:
    found = shop.why("SELECT id FROM customers WHERE points + 1 > 5 ORDER BY city LIMIT 7")
    assert "result" in found["variants"][0]["result"]
    assert found["variants"][0]["result"] != "another result"


def test_a_query_that_takes_too_long_is_named(shop: Lab) -> None:
    found = shop.why(SLOW, "--limit", "1", code=3)
    assert found["query"]["reading"] is None
    assert found["incomplete"][0] == "the query was stopped after 1 s"
    text = shop.run("why", "--limit", "1", "-", given=SLOW)
    assert text.returncode == 3
    assert "Not complete: the query was stopped after 1 s" in text.stdout


def test_a_plan_of_production_is_compared(shop: Lab, tmp_path: Path) -> None:
    plan = tmp_path / "plan.tsv"
    plan.write_text(
        "id\tselect_type\ttable\ttype\tpossible_keys\tkey\tkey_len\tref\trows\tExtra\n"
        "1\tSIMPLE\torders\trange\told\told\t5\tNULL\t12\tUsing where\n"
    )
    query = "SELECT id FROM orders WHERE total = 5"
    found = shop.why(query, "--dry-run", "--plan", str(plan))
    assert "the plan differs from the one given, only on the copy: ALL on orders" in found["notes"]
    rows = shop.ask(f"EXPLAIN FORMAT=TRADITIONAL {query}")
    names = "id select_type table partitions type possible_keys key key_len ref rows filtered Extra"
    if shop.is_mariadb:
        names = names.replace("partitions ", "").replace("filtered ", "")
    lines = ["\t".join(names.split())]
    lines += ["\t".join("NULL" if cell is None else str(cell) for cell in row) for row in rows]
    plan.write_text("\n".join(lines))
    assert shop.why(query, "--dry-run", "--plan", str(plan))["notes"] == []


def test_a_dry_run_runs_nothing(shop: Lab) -> None:
    result = shop.run("why", "--dry-run", "-", given=CUSTOMER)
    assert result.returncode == 0
    assert "Would try" in result.stdout
    assert "index orders (customer_id, status, created_at)" in result.stdout
    assert "Tried" not in result.stdout


def test_ideas_that_are_left_are_named(shop: Lab) -> None:
    query = (
        "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.city = 'Breda'"
        " AND c.name > 'N' AND o.status = 'open' AND o.total > 5 AND o.reference > 'R5'"
    )
    found = shop.why(query, "--dry-run")
    assert len(found["variants"]) == 4
    assert found["not_tried"]
    everything = shop.why(query, "--dry-run", "--all")
    assert everything["not_tried"] == []
    assert len(everything["variants"]) == 4 + len(found["not_tried"])
    text = shop.run("why", "--dry-run", "-", given=query)
    assert "Not tried, --all does: " in text.stdout


def test_a_lookup_by_the_primary_key_needs_no_index(shop: Lab) -> None:
    found = shop.why(
        "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.total = 5",
        "--dry-run",
    )
    assert {one["table"] for variant in found["variants"] for one in variant["indexes"]} == {
        "orders"
    }


def test_the_numbers_of_an_enum_are_no_text(shop: Lab) -> None:
    shop.ask("CREATE TABLE kinds (id INT PRIMARY KEY, kind ENUM('a', 'b') NOT NULL, KEY (kind))")
    try:
        found = shop.why("SELECT id FROM kinds WHERE kind = 2")
    finally:
        shop.ask("DROP TABLE kinds")
    assert codes(found) == {"little-waste"}
    assert found["variants"] == []


def test_what_is_not_looked_into_is_named(shop: Lab) -> None:
    found = shop.why("SELECT id FROM open_orders WHERE customer_id = 5", "--dry-run")
    assert "not looked into, a view or in another database: open_orders" in found["notes"]
    found = shop.why("SELECT id FROM digits, orders WHERE d = @unset", "--dry-run")
    assert "@unset has no value here, and counts as NULL" in found["notes"]


def test_a_query_that_cannot_be_read_is_still_measured(shop: Lab) -> None:
    strange = "SELECT id FROM orders WHERE customer_id = 77 AND id MEMBER OF ('[1]')"
    if shop.is_mariadb:
        strange = "SELECT id FROM orders WHERE customer_id = 77 LIMIT ROWS EXAMINED 1000000"
    result = shop.run("why", "--json", "--index", "orders(customer_id)", "-", given=strange)
    assert result.returncode in {0, 3}, result.stderr


@pytest.mark.parametrize("arguments", [[], ["--show-values"], ["--json"], ["--dry-run"]])
def test_values_are_hidden(shop: Lab, arguments: list[str]) -> None:
    for query in (
        "SELECT id /* Quetzalcoatl */ FROM orders WHERE reference = 'Quetzalcoatl' -- Quetzalcoatl",
        "SELECT id FROM customers WHERE LOWER(email) = 'Quetzalcoatl'",
        "SELECT id FROM orders WHERE DATE(created_at) = '2025-09-17' AND remark = \"Quetzalcoatl\"",
        "SELECT id FROM orders WHERE created_at = CAST('Quetzalcoatl' AS DATETIME) AND total = 5",
        "SELECT id FROM orders WHERE 'Quetzalcoatl' 'Quetzalcoatl' FROM",
        "SELECT ST_GeomFromText('Quetzalcoatl')",
        "SELECT id FROM orders WHERE WHERE reference = 'it''s Quetzalcoatl' AND total = 5",
        "SELECT 'Quetzalcoatl",
    ):
        result = shop.run("why", *arguments, "-", given=query)
        shown = result.stdout + result.stderr
        assert shown
        if arguments != ["--show-values"]:
            assert MARKED not in shown


def test_a_strange_name_cannot_deceive(shop: Lab) -> None:
    name = "od\u202e``d %s {0}"
    shop.ask(f"CREATE TABLE `{name}` (`a b` INT, `a``b` INT)")
    try:
        shop.ask("INSERT INTO `NAME` SELECT id, id FROM orders".replace("NAME", name))
        query = "SELECT * FROM `NAME` WHERE `a b` = 5 AND `a``b` = 5".replace("NAME", name)
        result = shop.run("why", "-", given=query)
        assert result.returncode == 0, result.stderr
        assert "\u202e" not in result.stdout
        assert "faster" in result.stdout
        shop.ask(*shop.why(query)["statements"])
    finally:
        shop.ask(f"DROP TABLE `{name}`")


def test_the_index_of_a_foreign_key_survives(shop: Lab) -> None:
    """The server drops the index that it made itself when another one can take its place."""
    found = shop.why("SELECT id FROM payments WHERE customer_id = 1 AND amount = 5")
    assert best(found)["indexes"][0]["columns"] == ["customer_id", "amount"]
    assert found["double_indexes"] == ["customer_id"]
    assert any("customer_id" in one for one in found["notes"])
    shop.reset()
    again = shop.why("SELECT id FROM payments WHERE customer_id = 1 AND amount = 5")
    assert again["best"] is not None
    shop.reset()


def test_what_a_killed_run_left_is_removed(shop: Lab) -> None:
    shop.ask(
        "CREATE INDEX slowtrial_1 ON orders (total)",
        "CREATE INDEX slowtrialx ON orders (total)",
        "CREATE TABLE slowtrial_price (a INT)",
    )
    try:
        found = shop.why("SELECT 1")
    finally:
        shop.ask("DROP INDEX slowtrialx ON orders")
    assert found["notes"] == [
        "removed what an earlier run left: table slowtrial_price",
        "removed what an earlier run left: index slowtrial_1 on orders",
    ]


def start(shop: Lab, query: str, *arguments: str) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [SCRIPT, "why", *arguments, "--copy", shop.address, "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"SLOWTRIAL_PASSWORD": shop.password, "PATH": ""},
    )
    assert process.stdin
    process.stdin.write(query)
    process.stdin.close()
    process.stdin = None
    return process


def wait_for(condition: Callable[[], object]) -> None:
    end = time.monotonic() + 120
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.02)


def running(shop: Lab, text: str) -> list[tuple[Any, ...]]:
    sessions = shop.ask("SELECT id, info FROM information_schema.processlist")
    return [one for one in sessions if text in str(one[1])]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_the_query_and_removes_the_index(shop: Lab, number: signal.Signals) -> None:
    process = start(shop, SLOW, "--limit", "100")
    wait_for(lambda: running(shop, "a.total < b.total"))
    process.send_signal(number)
    _, errors = process.communicate(timeout=120)
    assert (process.returncode, errors) == (128 + number, "slowtrial: stopped\n")
    wait_for(lambda: not running(shop, "a.total < b.total"))
    shop.reset()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
def test_a_signal_while_an_index_is_made_removes_it(shop: Lab) -> None:
    process = start(shop, CUSTOMER, "--all")
    wait_for(lambda: running(shop, "CREATE INDEX"))
    process.send_signal(signal.SIGINT)
    process.communicate(timeout=120)
    assert process.returncode == 130
    shop.reset()


def test_a_session_that_is_ended_is_gone(shop: Lab) -> None:
    """Otherwise what it was making could appear after everything was removed."""
    with Server(parse(shop.address), shop.password, 60) as server, shop.connect() as other:
        with other.cursor() as cursor:
            cursor.execute("SELECT CONNECTION_ID()")
            [[session]] = cursor.fetchall()
        for _ in range(20):
            server.stop_reading()
            server.read("SELECT COUNT(*) FROM orders")
            reader = server._reader_id
            server.stop_reading()
            sessions = {row[0] for row in shop.ask("SELECT id FROM information_schema.processlist")}
            assert session in sessions
            assert reader not in sessions


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
def test_a_signal_twice_at_once_still_removes_everything(shop: Lab) -> None:
    process = start(shop, CUSTOMER, "--runs", "1000")
    wait_for(lambda: indexes_of(shop))
    with held(shop, "SELECT id FROM orders LIMIT 1"):
        process.send_signal(signal.SIGTERM)
        process.send_signal(signal.SIGTERM)
        wait_for(lambda: running(shop, "DROP INDEX"))
    _, errors = process.communicate(timeout=300)
    assert process.returncode == 143, errors
    shop.reset()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
def test_a_later_signal_ends_it_and_names_what_is_left(shop: Lab) -> None:
    process = start(shop, CUSTOMER, "--runs", "1000")
    wait_for(lambda: indexes_of(shop))
    with held(shop, "SELECT id FROM orders LIMIT 1"):
        process.send_signal(signal.SIGTERM)
        wait_for(lambda: running(shop, "DROP INDEX"))
        time.sleep(1.2)
        process.send_signal(signal.SIGTERM)
        _, errors = process.communicate(timeout=30)
        assert process.returncode == 143
        assert "stopped at once: index slowtrial_1 on orders" in errors
        assert "the next run removes it" in errors
    wait_for(lambda: not running(shop, "DROP INDEX"))
    shop.why("SELECT 1")
    shop.reset()


def test_one_run_at_a_time(shop: Lab) -> None:
    process = start(shop, SLOW, "--limit", "5")
    wait_for(lambda: running(shop, "a.total < b.total"))
    result = shop.run("why", "-", given="SELECT 1")
    process.communicate(timeout=120)
    assert result.returncode == 1
    assert "another slowtrial is working on shop" in result.stderr


def test_refuses_without_the_mark(shop: Lab) -> None:
    kept = shop.ask("SELECT made_for, made_in FROM slowtrial_copy")
    try:
        shop.ask("UPDATE slowtrial_copy SET made_for = 'another'")
        moved = shop.run("why", "-", given=CUSTOMER)
        shop.ask("DROP TABLE slowtrial_copy")
        missing = shop.run("why", "-", given=CUSTOMER)
        dry = shop.run("why", "--dry-run", "-", given=CUSTOMER)
        looked = shop.run("prepare", "--dry-run")
        wrong = shop.run("prepare", "--confirm", "Shop")
        unasked = shop.run("prepare")
        assert not shop.ask("SHOW TABLES LIKE 'slowtrial_copy'")
    finally:
        done = shop.run("prepare", "--confirm", "shop")
    assert "was marked as a copy on another server" in moved.stderr
    assert "is not marked as a copy" in missing.stderr
    assert (moved.returncode, missing.returncode, dry.returncode) == (1, 1, 1)
    assert looked.stdout == "Nothing was marked\n"
    assert (wrong.returncode, unasked.returncode) == (1, 2)
    assert "--confirm shop is needed" in unasked.stderr
    assert done.stdout == "shop is marked as a copy, in its table slowtrial_copy\n"
    assert shop.ask("SELECT made_for, made_in FROM slowtrial_copy") == kept
    shop.reset()


def test_refuses_a_server_that_others_depend_on(shop: Lab) -> None:
    shop.ask("SET GLOBAL read_only = 1")
    try:
        result = shop.run("why", "-", given="SELECT 1")
        marking = shop.run("prepare", "--confirm", "shop")
    finally:
        shop.ask("SET GLOBAL read_only = 0")
    assert (result.returncode, marking.returncode) == (1, 1)
    assert "the server is read only, as a replica is" in result.stderr
    assert "nothing is changed here: the server is read only" in marking.stderr
    system = run(
        "prepare",
        "--confirm",
        "mysql",
        settings={
            "SLOWTRIAL_COPY": shop.address.replace("/shop", "/mysql"),
            "SLOWTRIAL_PASSWORD": shop.password,
        },
    )
    assert "belongs to the server itself" in system.stderr


def test_a_modest_user_can_do_the_work(shop: Lab) -> None:
    shop.ask(
        "CREATE USER modest IDENTIFIED BY 'modest-password'",
        "GRANT ALL ON shop.* TO modest",
    )
    try:
        settings = {
            "SLOWTRIAL_COPY": shop.address.replace("root@", "modest@"),
            "SLOWTRIAL_PASSWORD": "modest-password",
        }
        refused = run("why", "-", settings=settings, given=CUSTOMER)
        result = run("why", "--allow-unknown", "-", settings=settings, given=CUSTOMER)
    finally:
        shop.ask("DROP USER modest")
    assert refused.returncode == 1
    assert "GRANT PROCESS, REP" in refused.stderr
    assert refused.stderr.count("--allow-unknown") == 1
    assert result.returncode == 0, result.stderr
    assert "takes an unknown size" in result.stdout
    assert "Note: not known whether the server is a replica" in result.stdout


def test_messages_when_the_server_says_no(shop: Lab) -> None:
    denied = shop.run("why", "-", given="SELECT 1", password="")
    assert "A password is read from SLOWTRIAL_PASSWORD" in denied.stderr
    unknown = shop.run("why", "-", given="SELECT nothing FROM orders")
    assert "Unknown column 'nothing'" in unknown.stderr
    table = shop.run("why", "--index", "nowhere(a)", "-", given="SELECT 1")
    assert table.stderr == "slowtrial: there is no table nowhere in the copy\n"
    column = shop.run("why", "--index", "orders(a)", "-", given="SELECT 1")
    assert column.stderr == "slowtrial: orders has no column a\n"
    if not shop.is_mariadb:
        large = shop.run("why", "--index", "orders(remark(4000))", "-", given=CUSTOMER)
        assert "refused: Specified key was too long" in large.stdout


def test_the_text_tells_everything(shop: Lab) -> None:
    result = shop.run("why", "--quiet", "-", given=CUSTOMER)
    assert result.stderr == ""
    text = re.sub(r"[\d.,]+", "0", result.stdout)
    for line in (
        "Reads 0 rows to return 0 in 0",
        "Tried on the copy 0 runs each in turn",
        "Best: A",
        "  CREATE INDEX `customer_id_status_created_at` ON `orders` (`customer_id` `status` ",
        "    takes 0 MiB",
        "    0 inserts into an empty copy of orders take 0 ",
    ):
        assert line.replace("0", "") in text.replace("0", "").replace(",", ""), result.stdout
