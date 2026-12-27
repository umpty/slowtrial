"""Makes text from servers and files safe to show."""

import unicodedata

from slowtrial.lexer import Kind, Token, inside, tokens

HIDDEN = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
VALUE = "?"


def clean(text: str) -> str:
    """One line, with nothing in it that steers a terminal or hides itself."""
    return "".join(
        f"\\u{{{ord(sign):x}}}"
        if unicodedata.category(sign) in HIDDEN or (sign.isspace() and sign != " ")
        else sign
        for sign in text
    )


def mask(sql: str) -> str:
    """SQL on one line, without its comments and with a question mark for each value."""
    return " ".join("".join(map(masked, tokens(sql))).split())


def masked(token: Token) -> str:
    if token.kind in {Kind.SPACE, Kind.COMMENT}:
        return " "
    if token.kind in {Kind.STRING, Kind.NUMBER, Kind.BROKEN}:
        return VALUE
    if token.kind is Kind.VARIABLE and set(token.text) & set("'\""):
        return f"@{VALUE}"
    if token.kind in {Kind.EXECUTED, Kind.HINT}:
        opening, content, end = inside(token)
        return f"{opening} {mask(content)} {end}"
    return token.text
