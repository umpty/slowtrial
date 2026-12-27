"""What the program does on real servers. Each test runs on every image."""

import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.lab import MARKED, SCRIPT, Lab, run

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


def test_refuses_functions_that_write(shop: Lab) -> None:
    shop.ask(
        "CREATE FUNCTION sneaky() RETURNS INT MODIFIES SQL DATA"
        " BEGIN INSERT INTO digits VALUES (10); RETURN 1; END"
    )
    try:
        result = shop.run("why", "-", given="SELECT id, sneaky() FROM orders LIMIT 1")
    finally:
        shop.ask("DROP FUNCTION sneaky")
    assert result.returncode == 1
    assert "READ ONLY transaction" in result.stderr
    shop.reset()


def test_refuses_functions_from_a_library(shop: Lab) -> None:
    if shop.is_mariadb:
        pytest.skip("MariaDB comes without one")
    [[name]] = shop.ask(
        "SELECT MIN(udf_name) FROM performance_schema.user_defined_functions"
        " WHERE udf_name LIKE 'mysqlx%'"
    )
    result = shop.run("why", "-", given=f"SELECT `{name}`(1)")
    assert result.returncode == 2
    assert f"{name}() is loaded into the server from a file" in result.stderr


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
    assert "Nothing was marked" in looked.stdout
    assert (wrong.returncode, unasked.returncode) == (1, 2)
    assert "--confirm shop is needed" in unasked.stderr
    assert done.stdout == "shop is marked as a copy, in its table slowtrial_copy\n"
    assert shop.ask("SELECT made_for, made_in FROM slowtrial_copy") == kept


def test_refuses_a_server_that_others_depend_on(shop: Lab) -> None:
    shop.ask("SET GLOBAL read_only = 1")
    try:
        result = shop.run("why", "-", given="SELECT 1")
        marking = shop.run("prepare", "--confirm", "shop")
    finally:
        shop.ask("SET GLOBAL read_only = 0")
    assert (result.returncode, marking.returncode) == (1, 1)
    assert "the server is read only, as a replica is" in result.stderr
    assert "this is not marked as a copy" in marking.stderr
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


def test_a_modest_user_is_enough_and_gaps_are_named(shop: Lab) -> None:
    shop.ask(
        "CREATE USER modest IDENTIFIED BY 'modest-password'",
        "GRANT ALL ON shop.* TO modest",
    )
    try:
        settings = {
            "SLOWTRIAL_COPY": shop.address.replace("root@", "modest@"),
            "SLOWTRIAL_PASSWORD": "modest-password",
        }
        looked = run("prepare", "--dry-run", settings=settings)
        result = run("why", "-", settings=settings, given=CUSTOMER)
    finally:
        shop.ask("DROP USER modest")
    assert "Not known: whether others are connected" in looked.stdout
    assert result.returncode == 0, result.stderr
    assert "takes an unknown size" in result.stdout
    assert "not checked whether the query calls a function that is loaded" in result.stdout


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
