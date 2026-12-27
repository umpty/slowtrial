"""Follows what the program says with the real server, on queries made by chance.

python -m tests.prove --image mysql:8.4.13 --seed 1
"""

import argparse
import random
import sys
from collections import Counter
from typing import Any

from pymysql import MySQLError
from tests.lab import Lab

from slowtrial.address import parse as parse_address
from slowtrial.errors import UsageError
from slowtrial.facts import gather, parse, table_names
from slowtrial.query import read
from slowtrial.rewrite import rewrites
from slowtrial.schema import load
from slowtrial.server import Server

MOMENTS = [
    "2024-02-28 23:59:59",
    "2024-02-29 00:00:00",
    "2024-02-29 12:00:00",
    "2024-03-01 00:00:00",
    "2024-12-31 23:59:59",
    "2025-01-01 00:00:00",
    "2025-01-01 00:00:01",
    "2025-06-15 08:30:00",
    "2025-12-31 23:59:59",
    "2026-01-01 00:00:00",
]
FAR = ["1000-01-01 00:00:00", "9999-11-30 23:59:59", "9999-12-01 00:00:00", "9999-12-31 23:59:59"]
DAYS = sorted(
    {one[:10] for one in MOMENTS + FAR} | {"2024-02-01", "2025-02-28", "2027-01-01", "9998-12-31"}
)
TEXTS = ["Abc", "abc", "ABC", "abc ", "abe", "", "7", "007", "7x", "\u00c9t\u00e9", "\u00e9t\u00e9"]
NUMBERS = [-5, -1, 0, 1, 2, 5, 7, 100]
ALL = "SELECT id, word FROM edges WHERE"
SIGNS = ["=", "<", ">", "<=", ">="]
STATEMENTS = [
    "SELECT id, total FROM orders WHERE customer_id = {number} AND status = '{status}'",
    "SELECT id FROM orders WHERE customer_id = {number} ORDER BY created_at DESC LIMIT 20",
    "SELECT COUNT(*) FROM orders WHERE YEAR(created_at) = 2025 AND MONTH(created_at) = {month}",
    (
        "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id"
        " WHERE c.points = {number} AND o.total < 100"
    ),
    "SELECT customer_id, SUM(total) FROM orders WHERE reference = 'R{number}' GROUP BY customer_id",
    "SELECT id FROM orders WHERE DATE(changed_at) = '2025-0{digit}-11' AND total > 5",
    "DELETE FROM orders WHERE status = '{status}' AND shipped_on < '2025-02-0{digit}'",
    "SELECT id FROM orders WHERE reference = 'R{number}' OR customer_id = {number}",
]


def condition(chance: random.Random) -> str:
    column = chance.choice(["moment", "stamp", "day"])
    sign = chance.choice(SIGNS)
    day = chance.choice(DAYS)
    number = chance.choice(NUMBERS)
    return chance.choice(
        [
            f"DATE({column}) {sign} '{day}'",
            f"'{day}' {sign} DATE({column})",
            f"CAST(edges.{column} AS DATE) {sign} '{day}'",
            f"DATE({column}) BETWEEN '{day}' AND '{chance.choice(DAYS)}'",
            f"YEAR({column}) {sign} {day[:4]}",
            f"YEAR({column}) = {day[:4]} AND MONTH({column}) = {int(day[5:7])}",
            f"MONTH({column}) = {int(day[5:7])} AND {day[:4]} = YEAR({column})",
            f"DATE_FORMAT({column}, '%Y-%m') = '{day[:7]}'",
            f"DATE_FORMAT({column}, '%Y-%m-%d') = '{day}'",
            f"DATE_FORMAT({column}, '%Y') = '{day[:4]}'",
            f"DATE({column}) {sign} CURRENT_DATE",
            f"small + {number} {sign} {chance.choice(NUMBERS)}",
            f"small - {abs(number)} {sign} {chance.choice(NUMBERS)}",
            f"{number} + small {sign} {chance.choice(NUMBERS)}",
            f"LOWER(word) = '{chance.choice(TEXTS)}'",
            f"UPPER(word) = '{chance.choice(TEXTS)}'",
            f"LOWER(strict) = '{chance.choice(TEXTS)}'",
        ]
    )


def query(chance: random.Random) -> str:
    pieces = [condition(chance)]
    for _ in range(chance.randrange(3)):
        pieces += [chance.choice(["AND", "AND", "OR", "AND NOT"]), condition(chance)]
    where = " ".join(pieces)
    if chance.random() < 0.2:
        where = f"({where})"
    return f"{ALL} {where}"


def make_edges(lab: Lab, chance: random.Random) -> None:
    lab.ask(
        "DROP TABLE IF EXISTS edges",
        "CREATE TABLE edges (id INT PRIMARY KEY AUTO_INCREMENT, moment DATETIME NULL,"
        " stamp TIMESTAMP NULL, day DATE NULL, small INT NULL, word VARCHAR(20) NULL,"
        " strict VARCHAR(20) COLLATE utf8mb4_bin NULL, KEY (moment), KEY (stamp), KEY (day),"
        " KEY (small), KEY (word), KEY (strict)) DEFAULT CHARSET = utf8mb4",
    )
    with lab.connect() as connection, connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO edges (moment, stamp, day, small, word, strict)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [
                (
                    chance.choice([None, *MOMENTS, *FAR]),
                    chance.choice([None, *MOMENTS]),
                    chance.choice([None, *DAYS]),
                    chance.choice([None, *NUMBERS]),
                    chance.choice([None, *TEXTS]),
                    chance.choice([None, *TEXTS]),
                )
                for _ in range(3000)
            ],
        )


def prove_rewrites(lab: Lab, chance: random.Random, number: int) -> None:
    make_edges(lab, chance)
    seen: Counter[str] = Counter()
    with (
        Server(parse_address(lab.address), lab.password, 60) as server,
        lab.connect() as connection,
        connection.cursor() as cursor,
    ):
        tables = load(server, ["edges"])
        for _ in range(number):
            sql = query(chance)
            tree = parse(sql)
            assert tree is not None, sql
            assert table_names(tree, "shop") == {"edges"}
            facts = gather(tree, tables, "shop")
            hidden = [(use, one) for use in facts.uses for one in use.hidden]
            made = rewrites(sql, facts, hidden)
            if not made:
                seen["left alone"] += 1
                continue
            [one] = made
            answers = []
            for text in (sql, one.text):
                cursor.execute(text)
                answers.append(sorted(cursor.fetchall(), key=repr))
            if answers[0] != answers[1]:
                sys.exit(f"another result\n  {sql}\n  {one.text}")
            seen["rewritten"] += 1
            seen["with rows"] += bool(answers[0])
    lab.ask("DROP TABLE edges")
    print(f"rewrites: {dict(seen)}")
    assert seen["rewritten"] > number / 4
    assert seen["with rows"] > number / 10


PIECES = [
    *["1", "1.5", ".5", "1e5", "1.", "0x41", "0b1", "a", "`a`", "'a'", '"a"', "''", "@a", "@`a`"],
    *[
        "n'a'",
        "_utf8mb4'a'",
        "\\N",
        "\\",
        "--",
        "-- ",
        "--\x01",
        "--\x7f",
        "--\u00a0",
        "#",
        "/*",
        "*/",
    ],
    *[
        "/**/",
        "/*/",
        "/*!",
        "/*+",
        "/*M!",
        "\n",
        " ",
        "\t",
        "\x0b",
        "\x0c",
        "\x00",
        "\u00a0",
        "\u2003",
    ],
    *[
        "\u3000",
        "'",
        '"',
        "`",
        ",",
        ".",
        "(",
        ")",
        "=",
        "-",
        "e",
        "x",
        ";",
        "''",
        "\\'",
        "$",
        "\u00e9",
    ],
]


def prove_reading(lab: Lab, chance: random.Random, number: int) -> None:
    """Whatever the server takes as a query with INTO has to be refused."""
    seen: Counter[str] = Counter()
    with lab.connect() as connection, connection.cursor() as cursor:
        for _ in range(number):
            before = "".join(chance.choices(PIECES, k=chance.randrange(1, 5)))
            after = "".join(chance.choices(PIECES, k=chance.randrange(4)))
            start = chance.choice(["SELECT 1", "SELECT ", "SELECT 1 a, "])
            sql = f"{start}{before}INTO @found{after}"
            cursor.execute("SET @found = NULL, @a = 7")
            try:
                cursor.execute(sql)
                cursor.fetchall()
            except MySQLError:
                seen["refused by the server"] += 1
                continue
            cursor.execute("SELECT @found IS NOT NULL")
            [[has_written]] = cursor.fetchall()
            try:
                read(sql)
            except UsageError:
                seen["refused here"] += 1
                seen["written"] += has_written
                continue
            if has_written:
                sys.exit(f"INTO was not seen in {sql!r}")
            seen["let through"] += 1
    print(f"reading: {dict(seen)}")
    assert seen["written"] > number / 100
    assert seen["let through"] > number / 1000


def reads(lab: Lab, sql: str) -> tuple[int, list[Any]]:
    with lab.connect() as connection, connection.cursor() as cursor:
        cursor.execute("FLUSH STATUS")
        cursor.execute(sql)
        rows = sorted(cursor.fetchall(), key=repr)
        cursor.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
        return sum(int(one[1]) for one in cursor.fetchall()), rows


def prove_statements(lab: Lab, chance: random.Random) -> None:
    """Carries out what is recommended and counts with the server's own numbers."""
    before = lab.state()
    seen: Counter[str] = Counter()
    for template in STATEMENTS:
        sql = template.format(
            number=chance.randrange(2, 90),
            month=chance.randrange(1, 13),
            digit=chance.randrange(1, 10),
            status=chance.choice(["open", "sent"]),
        )
        found = lab.why(sql, "--show-values")
        assert lab.state() == before, sql
        seen["asked"] += 1
        if found["best"] is None:
            continue
        chosen = found["variants"][found["best"]]
        old = sql.replace("DELETE FROM", "SELECT * FROM")
        new = chosen["rewrite"]["query"] if chosen["rewrite"] else old
        first, rows = reads(lab, old)
        lab.ask("DO 0", *found["statements"])
        second, same = reads(lab, new)
        for statement in found["statements"]:
            name, table = statement.split("`")[1:4:2]
            lab.ask(f"DROP INDEX `{name}` ON `{table}`")
        assert second < first, (sql, first, second)
        assert "LIMIT" in sql or rows == same, sql
        assert abs(first - found["query"]["reading"]["rows_read"]) <= max(5, first // 100), sql
        seen["helped"] += 1
    print(f"statements: {dict(seen)}")
    assert seen["helped"] >= len(STATEMENTS) - 2


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--image", default="mysql:8.4.13")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--queries", type=int, default=3000)
    options = parser.parse_args()
    chance = random.Random(options.seed)  # noqa: S311  not for secrets
    with Lab(options.image) as lab:
        lab.load()
        print(f"{options.image}: {lab.ask('SELECT VERSION()')[0][0]}, seed {options.seed}")
        prove_reading(lab, chance, 10 * options.queries)
        prove_rewrites(lab, chance, options.queries)
        prove_statements(lab, chance)


if __name__ == "__main__":
    main()
