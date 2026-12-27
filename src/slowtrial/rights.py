"""Says in one sentence what cannot be seen, and with which statement it can."""

from collections.abc import Sequence
from dataclasses import dataclass

from slowtrial.server import Server

GLOBAL = "*.*"


@dataclass(frozen=True, slots=True)
class Unknown:
    """Something that the account may not see. Without a privilege no grant helps."""

    what: str
    privilege: str = ""
    place: str = GLOBAL


def listed(unknown: Sequence[Unknown]) -> str:
    return "not known " + ", and ".join(dict.fromkeys(one.what for one in unknown))


def grants(server: Server, unknown: Sequence[Unknown]) -> list[str]:
    """The statements that make everything visible to the account that is connected."""
    needed: dict[str, list[str]] = {}
    for one in unknown:
        known = needed.setdefault(one.place, [])
        if one.privilege and one.privilege not in known:
            known.append(one.privilege)
    name, _, host = str(server.value("SELECT CURRENT_USER()")).rpartition("@")
    account = "@".join("'" + part.replace("'", "''") + "'" for part in (name, host))
    return [
        f"GRANT {', '.join(sorted(privileges))} ON {place} TO {account}"
        for place, privileges in needed.items()
        if privileges
    ]


def refusal(server: Server, unknown: Sequence[Unknown]) -> str:
    help_of = "; ".join(grants(server, unknown))
    way = f"{help_of}; shows it, and" if help_of else "nothing here shows it, and"
    return f"{listed(unknown)}. {way} --allow-unknown goes on without"
