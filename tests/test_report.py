from tests.made import index, reading, shop, step

from slowtrial.causes import Cause
from slowtrial.ideas import NewIndex
from slowtrial.price import Price
from slowtrial.report import best_lines, notes_on, reading_lines, step_text, tried_lines
from slowtrial.rewrite import Change, Rewrite
from slowtrial.schema import Part
from slowtrial.trial import Findings, Result, Variant, Verdict
from slowtrial.words import seconds, size

INSERTS = "inserts into an empty copy of orders"
NEW = NewIndex("orders", (Part("status"),))


def findings() -> Findings:
    base = Variant(
        "SELECT 'secret'", first=reading(1000, 100), steps=[step("orders", "ALL", actual=1000)]
    )
    change = Change("DATE(a) = ?", "a >= ?", 0, 0, "a >= 'secret'")
    rewrite = Rewrite("SELECT a >= 'secret'", "SELECT a >= ?", (change,))
    changed = Variant(
        rewrite.text,
        rewrite=rewrite,
        first=reading(10, 1),
        times=[0.5, 0.004],
        verdict=Verdict.FASTER,
        result=Result.SAME,
    )
    tried = Variant("", (NEW,), first=reading(10, 900), times=[0.5], verdict=Verdict.FASTER)
    refused = Variant("", (NEW,), verdict=Verdict.REFUSED, reason="too long\x1b")
    found = Findings(base, [Cause("everything", "orders", "it asks")], [changed, tried, refused])
    found.runs = 2
    return found


def test_lists_what_was_tried() -> None:
    text = "\n".join(tried_lines(findings(), shows_values=False))
    assert text == (
        "Tried on the copy, 2 runs each, in turn\n"
        "     as it is               1.00 s  1,000 rows  100 pages\n"
        "  A  rewrite                0.25 s     10 rows     1 page  faster, same result\n"
        "  B  index orders (status)  0.50 s     10 rows  900 pages  faster\n"
        "  C  index orders (status)       -           -          -  refused: too long\\u{1b}\n"
        "\n"
        "A rewrites\n"
        "  DATE(a) = ?  ->  a >= ?"
    )
    assert "a >= 'secret'" in "\n".join(tried_lines(findings(), shows_values=True))


def test_the_best_one_with_its_price() -> None:
    found = findings()
    assert list(best_lines(found, shows_values=False)) == [
        "",
        "Nothing that was tried makes it faster",
    ]
    found.best = found.variants[0]
    assert list(best_lines(found, shows_values=False))[2:] == [
        "  SELECT a >= ?",
        "  no new index needed",
    ]
    assert "  SELECT a >= 'secret'" in list(best_lines(found, shows_values=True))
    found.best = found.variants[1]
    found.names, found.sizes, found.doubles = {NEW: "status"}, {NEW: 2048}, {NEW: ["old"]}
    found.prices = [Price("orders", 10_000, 0.5, 0.75), Price("orders", 500, 0.5, 0.5)]
    assert list(best_lines(found, shows_values=False))[2:] == [
        "  CREATE INDEX `status` ON `orders` (`status`);",
        "    takes 2.0 KiB",
        "    makes index old double",
        f"    10,000 {INSERTS} take 0.75 s instead of 0.50 s",
        f"    500 {INSERTS} take 0.50 s, and no longer that can be measured",
        "  visits pages 900 times, before 100: it can be slower when the table is not in memory",
    ]


def test_tells_how_a_table_is_read() -> None:
    assert step_text(step("t", "ALL", actual=1)) == "about 1 row, the whole table"
    assert step_text(step("t", "index", "a", 5000)) == "about 5,000 rows, the whole index a"
    assert step_text(step("t", "ref", "a", 5)) == "about 5 rows, by a"
    assert list(reading_lines(findings())) == [
        "Reads 1,000 rows to return 1, in 1.00 s",
        "  orders  about 1,000 rows, the whole table",
    ]


def test_notes_what_makes_the_numbers_weaker() -> None:
    found = findings()
    tables = shop()
    assert notes_on(found, tables) == []
    found.base.first = reading(1000, 100, returned=0)
    found.outside = ["a_view"]
    found.variants[0].verdict = Verdict.LESS_TIME_ONLY
    tables["orders"].indexes.append(index("old", "status"))
    assert [one.split(",")[0] for one in notes_on(found, tables)] == [
        "the query returns no rows on this copy",
        "not looked into",
        "less time without less reading is not called a gain",
    ]
    found.leaves_rows = True
    assert "timed in the server, without sending the 0 rows" in notes_on(found, tables)


def test_writes_amounts() -> None:
    assert [seconds(one) for one in (12, 0.1, 0.0123, 0.00123)] == [
        "12.00 s",
        "0.10 s",
        "12 ms",
        "1.2 ms",
    ]
    assert [size(one) for one in (None, 5, 2048, 50 * 1024**2, 3 * 1024**5)] == [
        "an unknown size",
        "5 B",
        "2.0 KiB",
        "50 MiB",
        "3072 TiB",
    ]
