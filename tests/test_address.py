import socket
import ssl

import pytest

from slowtrial.address import Address, encryption, parse, reach
from slowtrial.errors import StopError, UsageError


def test_reads_an_address() -> None:
    assert parse("mysql://a%40b@h/my%20shop") == Address("a@b", "h", 3306, "my shop")
    assert parse("mysql://root@[::1]:3307/shop").where == "[::1]:3307"
    assert parse("mysql://root@localhost/shop?socket=/tmp/m.sock").where == "/tmp/m.sock"  # noqa: S108  not opened
    assert parse("mysqls://root@db.example.com/shop?ca=/ca.pem").authority == "/ca.pem"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "shop",
        "mysql://127.0.0.1/shop",
        "mysql://root@127.0.0.1",
        "mysql://root@127.0.0.1/",
        "mysql://root@127.0.0.1/a/b",
        "mysql://root@127.0.0.1:x/shop",
        "mysql://root@127.0.0.1:99999/shop",
        "mysql://root@[::1/shop",
        "postgres://root@127.0.0.1/shop",
        "mysql://root@127.0.0.1/shop?ca=/x",
        "mysqls://root@127.0.0.1/shop?socket=/x",
        "mysql://root@127.0.0.1/shop?x",
        "mysql://root@127.0.0.1/shop#x",
    ],
)
def test_refuses_other_forms(text: str) -> None:
    with pytest.raises(UsageError):
        parse(text)


def test_a_password_in_the_address_is_refused_and_not_repeated() -> None:
    with pytest.raises(UsageError) as error:
        parse("mysql://root:hunter2@127.0.0.1/shop")
    assert "SLOWTRIAL_PASSWORD" in str(error.value)
    assert "hunter2" not in str(error.value)


def test_an_unchecked_connection_stays_in_the_own_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, port: int, **_: object) -> list[tuple[object, ...]]:
        if host == "nowhere":
            raise OSError
        return [(0, 0, 0, "", ({"db": "10.0.0.5", "far": "8.8.8.8"}[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert reach(parse("mysql://root@db/shop")) == "10.0.0.5"
    assert reach(parse("mysqls://root@far/shop")) == "far"
    with pytest.raises(StopError, match="use mysqls://"):
        reach(parse("mysql://root@far/shop"))
    with pytest.raises(StopError, match="not a host that can be found"):
        reach(parse("mysql://root@nowhere/shop"))


def test_encryption_checks_the_server() -> None:
    assert encryption(parse("mysql://root@db/shop")) is None
    context = encryption(parse("mysqls://root@db/shop"))
    assert context is not None
    assert context.check_hostname
    assert context.verify_mode is ssl.CERT_REQUIRED
    with pytest.raises(StopError, match="holds no certificates"):
        encryption(parse("mysqls://root@db/shop?ca=/nowhere.pem"))
