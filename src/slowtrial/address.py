"""Reads the address of a copy."""

import ipaddress
import socket
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from slowtrial.errors import StopError, UsageError

FORM = "write the copy as mysql://user@host:port/database"
PORT = 3306


@dataclass(frozen=True, slots=True)
class Address:
    user: str
    host: str
    port: int
    schema: str
    socket: str = ""
    is_encrypted: bool = False
    authority: str = ""

    @property
    def where(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return self.socket or f"{host}:{self.port}"


def parse(text: str) -> Address:
    """Reads mysql:// and mysqls:// addresses. The text itself never gets into a message."""
    try:
        parts = urlsplit(text)
        port = parts.port or PORT
        options = dict(parse_qsl(parts.query, strict_parsing=True)) if parts.query else {}
    except ValueError:
        raise UsageError(FORM) from None
    if parts.password is not None:
        raise UsageError(
            "a password in an address can be read by others on this machine: "
            "put it in SLOWTRIAL_PASSWORD"
        )
    schema = unquote(parts.path.removeprefix("/"))
    if (
        parts.scheme not in {"mysql", "mysqls"}
        or not (parts.username and parts.hostname and schema)
        or "/" in schema
        or parts.fragment
    ):
        raise UsageError(FORM)
    is_encrypted = parts.scheme == "mysqls"
    allowed = {"ca"} if is_encrypted else {"socket"}
    if unknown := sorted(set(options) - allowed):
        raise UsageError(f"{parts.scheme}:// takes no {', '.join(unknown)}")
    return Address(
        user=unquote(parts.username),
        host=parts.hostname,
        port=port,
        schema=schema,
        socket=options.get("socket", ""),
        is_encrypted=is_encrypted,
        authority=options.get("ca", ""),
    )


def reach(address: Address) -> str:
    """The host to connect to. Without encryption that is one in the own network."""
    if address.is_encrypted or address.socket:
        return address.host
    try:
        found = socket.getaddrinfo(address.host, address.port, type=socket.SOCK_STREAM)
    except OSError:
        raise StopError(f"{address.host} is not a host that can be found") from None
    hosts = [str(one[4][0]) for one in found]
    for host in hosts:
        if not ipaddress.ip_address(host.partition("%")[0]).is_private:
            raise StopError(
                f"{address.host} is outside the own network, "
                "and mysql:// does not check who answers: use mysqls://"
            )
    return hosts[0]


def is_here(host: str, address: Address) -> bool:
    """Whether nothing leaves this machine, so that encryption would only take time."""
    return bool(address.socket) or ipaddress.ip_address(host.partition("%")[0]).is_loopback


def encryption(address: Address) -> ssl.SSLContext | None:
    if not address.is_encrypted:
        return None
    try:
        context = ssl.create_default_context(cafile=address.authority or None)
    except OSError:
        raise StopError(f"{Path(address.authority)} holds no certificates") from None
    if address.authority:
        # Certificates that people make themselves often miss a field that is only strict form.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context
