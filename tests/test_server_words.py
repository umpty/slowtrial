from pymysql.err import OperationalError, ProgrammingError

from slowtrial.server import named, said


def test_values_in_messages_are_hidden_and_names_are_not() -> None:
    near = "You have an error near 'WHERE a = 'it''s secret' AND b = 5' at line 1"
    assert said(ProgrammingError(1064, near)) == "You have an error near '?' at line 1 (1064)"
    assert said(OperationalError(1292, 'Bad value: "secret"')) == 'Bad value: "?" (1292)'
    assert said(OperationalError(1054, "Unknown column 'a'")) == "Unknown column 'a' (1054)"
    assert said(OperationalError(2003, "Can't connect ('x')")) == "Can't connect ('x') (2003)"
    assert said(OperationalError()) == "the connection is gone"


def test_names_are_quoted() -> None:
    assert named("{} ({})", "a`b", ["c", "d {0}"]) == "`a``b` (`c`, `d {0}`)"
