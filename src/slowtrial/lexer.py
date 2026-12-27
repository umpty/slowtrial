"""Splits SQL the way MySQL and MariaDB do, also when it is cut off."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from itertools import pairwise


class Kind(Enum):
    # The hash that Enum has of its own takes half of the time of reading a log.
    __hash__ = object.__hash__

    SPACE = auto()
    COMMENT = auto()
    EXECUTED = auto()
    HINT = auto()
    STRING = auto()
    NUMBER = auto()
    NAME = auto()
    WORD = auto()
    VARIABLE = auto()
    PLACEHOLDER = auto()
    SIGN = auto()
    BROKEN = auto()


def folded(name: str) -> str:
    """A name in lower case, when it is plain.

    Python has signs outside of ASCII whose other case is a plain letter, such as that of kelvin.
    The server does not, so such a name stays as it is and never becomes a known one.
    """
    return name.lower() if name.isascii() else name


def capital(word: str) -> str:
    """A word in capitals, when it is plain."""
    return word.upper() if word.isascii() else word


@dataclass(frozen=True, slots=True)
class Token:
    kind: Kind
    text: str
    start: int

    @property
    def end(self) -> int:
        return self.start + len(self.text)

    def is_word(self, *words: str) -> bool:
        return self.kind is Kind.WORD and capital(self.text) in words


# A name goes on through every character outside of ASCII, also a space that only looks like one.
# A number ends where the digits end: 1e5into is 1e5 and INTO.
NAMED = r"[\w$\x80-\U0010FFFF]"
GRAMMAR = re.compile(
    rf"""
    (?P<SPACE>\s+)
  | (?P<EXECUTED>/\*M?!(?:[^*]|\*(?!/))*\*/)
  | (?P<HINT>/\*\+(?:[^*]|\*(?!/))*\*/)
  | (?P<COMMENT>/\*(?:[^*]|\*(?!/))*\*/ | \#[^\n]* | --(?=[\s\x00-\x1f\x7f]|\Z)[^\n]*)
  | (?P<VARIABLE>@@?(?:[\w$.]+|`(?:[^`]|``)*`|'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*")?)
  | (?P<STRING>(?:[nxbNXB]|_[a-zA-Z]\w*\s*)?(?:'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*"))
  | (?P<NUMBER>(?<!{NAMED}\.)(?<!`\.)(?:
        \d+[eE][+-]?\d+
      | \d+\.\d*(?:[eE][+-]?\d+)?
      | (?<!{NAMED})(?<!`)\.\d+(?:[eE][+-]?\d+)?
      | (?:0[xX][0-9a-fA-F]+|0b[01]+|\d+)(?!{NAMED})))
  | (?P<NAME>`(?:[^`]|``)*`)
  | (?P<WORD>{NAMED}+)
  | (?P<PLACEHOLDER>\?|:[a-zA-Z_]\w*|(?<!{NAMED})(?<![`)])%(?:\([^()]{{1,64}}\))?s\b)
  | (?P<BROKEN>['"`][\s\S]* | /\*[\s\S]*)
  | (?P<SIGN><=>|->>|->|:=|<=|>=|<>|!=|\|\||&&|<<|>>|[\s\S])
    """,
    re.VERBOSE | re.DOTALL | re.ASCII,
)
QUOTED = {Kind.STRING, Kind.NAME}
TOUCHING = {Kind.STRING, Kind.NAME, Kind.WORD, Kind.NUMBER}


def tokens(sql: str) -> Iterator[Token]:
    for match in GRAMMAR.finditer(sql):
        yield Token(Kind[match.lastgroup or "SIGN"], match.group(), match.start())


def inside(token: Token) -> tuple[str, str, str]:
    """The opening, the content and the end of a comment that the server reads."""
    opening = re.match(r"/\*(?:M?!\d*|\+)", token.text)
    start = opening.end() if opening else 0
    return token.text[:start], token.text[start:-2], token.text[-2:]


def code(sql: str) -> list[Token]:
    """The tokens that mean something to the server."""
    return [one for one in tokens(sql) if one.kind not in {Kind.SPACE, Kind.COMMENT, Kind.HINT}]


def is_doubtful(found: list[Token]) -> bool:
    """Whether quotes may have been read the wrong way around, so that values look like names."""
    for before, after in pairwise(found):
        if before.end != after.start:
            continue
        if before.kind in QUOTED and after.kind in TOUCHING:
            return True
        if before.kind in {Kind.WORD, Kind.NUMBER} and after.kind is Kind.STRING:
            return True
    return any(one.kind is Kind.BROKEN or one.text == "\\" for one in found)
