import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from slowtrial.clean import clean, mask
from slowtrial.lexer import Kind, is_doubtful, tokens

SQL = st.text(alphabet="ab1 '\"`\\/*#-;(),.=@%:!+\n\t\u202e\x1b", max_size=60)


@pytest.mark.parametrize(
    ("sql", "shown"),
    [
        ("select 1.5, .5, 1e5, 0x1F, 0b1", "select ?, ?, ?, ?, ?"),
        ("select 'it''s \\' fine', \"a\"\"b\"", "select ?, ?"),
        ("select a -- secret\nfrom t # secret\n/* secret */", "select a from t"),
        ("select a--1", "select a--?"),
        ("where a.`b``c` = @v and x = :name", "where a.`b``c` = @v and x = :name"),
        ("n'x' _utf8mb4'x' x'41'", "? ? ?"),
        ("'root'@'secret'", "?@?"),
        ("/*!50000 where a = 'secret' */", "/*!50000 where a = ? */"),
        ("/*+ MAX_EXECUTION_TIME(77) */", "/*+ MAX_EXECUTION_TIME(?) */"),
        ("select 1e5from t", "select ?from t"),
        ("select 'secret", "select ?"),
        ("select /* secret", "select ?"),
        ("select 1abc, t.2b, a%s, a % 5", "select 1abc, t.2b, a%s, a % ?"),
    ],
)
def test_masks_values_only(sql: str, shown: str) -> None:
    assert mask(sql) == shown


@given(SQL)
def test_loses_nothing(sql: str) -> None:
    assert "".join(one.text for one in tokens(sql)) == sql


@given(SQL, st.sampled_from("'\""))
def test_never_shows_what_is_in_quotes(sql: str, mark: str) -> None:
    inside = sql.replace("\\", "").replace(mark, "").replace("a", "").replace("b", "")
    assert "77" not in mask(f"select x{inside[:0]} = {mark}{inside}77{mark}")


def test_notices_quotes_that_do_not_fit() -> None:
    assert is_doubtful(list(tokens("a = 'C:\\' and b = 'secret'")))
    assert is_doubtful(list(tokens("a = 'C:\\' and b='secret' and c='D:\\' and d='x'")))
    assert not is_doubtful(list(tokens("a = 'C:' and b in ('secret', 'x')")))


def test_shows_what_hides_itself() -> None:
    assert clean("a\x1b[31m\u202eb\nc\u200b d") == "a\\u{1b}[31m\\u{202e}b\\u{a}c\\u{200b} d"


@pytest.mark.parametrize("piece", ["'", "/*", "'a\\", "@'", "%(", "`", "/*!'", "1.", "--"])
def test_time_grows_with_the_length_and_not_faster(piece: str) -> None:
    started = time.process_time()
    kinds = [one.kind for one in tokens(piece * 50_000)]
    assert kinds
    assert Kind.SPACE not in kinds
    assert time.process_time() - started < 20
