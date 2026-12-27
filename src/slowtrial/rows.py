"""Takes the rows of a query from the connection without turning them into values.

A row costs PyMySQL more time than it costs the server, which would drown what is measured.
The packets are described in the protocol of MySQL: a length of three bytes, a number and a body.
"""

from dataclasses import dataclass
from hashlib import blake2b
from typing import Any, cast

from pymysql.cursors import SSCursor
from pymysql.protocol import MysqlPacket

HEADER = 4
FULL = 0xFFFFFF
END = 0xFE
ERROR = 0xFF
END_LENGTH = 9
DIGEST = 16
SUMS = 2 ** (8 * DIGEST)


@dataclass(frozen=True, slots=True)
class Rows:
    """How many rows there were, a sum of them in any order, and a digest of their order."""

    count: int
    content: int
    order: bytes


def take(cursor: SSCursor) -> Rows:
    """Reads what an executed query returns, up to the end or an error of the server."""
    result = cast(Any, cursor)._result
    if result is None or not result.unbuffered_active:
        return Rows(0, 0, blake2b(digest_size=DIGEST).digest())
    connection = result.connection
    receive = connection._read_bytes
    order = blake2b(digest_size=DIGEST)
    count = content = 0
    while True:
        header = receive(HEADER)
        length = int.from_bytes(header[:3], "little")
        body = receive(length)
        while length == FULL:
            header = receive(HEADER)
            length = int.from_bytes(header[:3], "little")
            body += receive(length)
        connection._next_seq_id = (header[3] + 1) % 256
        if body[0] == END and len(body) < END_LENGTH:
            break
        if body[0] == ERROR:
            result.unbuffered_active = False
            result.connection = None
            raise_error(connection, body)
        one = blake2b(body, digest_size=DIGEST).digest()
        content = (content + int.from_bytes(one)) % SUMS
        order.update(one)
        count += 1
    result.unbuffered_active = False
    result.connection = None
    return Rows(count, content, order.digest())


def raise_error(connection: Any, body: bytes) -> None:  # noqa: ANN401  the class is private
    MysqlPacket(body, connection.encoding).raise_for_error()
