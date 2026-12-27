"""Tables and queries for the tests that need no server."""

from slowtrial.facts import Facts, Use, gather, parse
from slowtrial.plan import Step
from slowtrial.schema import Column, Index, Part, Table
from slowtrial.server import Reading

WIDTHS = {"varchar": 160, "text": 65535}


def column(name: str, kind: str, collation: str = "") -> Column:
    is_text = kind in WIDTHS
    return Column(
        name,
        kind,
        WIDTHS.get(kind, 0) // 4,
        WIDTHS.get(kind, 0),
        collation or ("utf8mb4_general_ci" if is_text else ""),
        is_generated=False,
    )


def index(name: str, *columns: str, is_unique: bool = False) -> Index:
    return Index(name, tuple(Part(one) for one in columns), is_unique)


def table(name: str, columns: list[Column], indexes: list[Index]) -> Table:
    return Table(name, "InnoDB", "Dynamic", 1000, {one.name: one for one in columns}, indexes)


def shop() -> dict[str, Table]:
    return {
        "orders": table(
            "orders",
            [
                column("id", "int"),
                column("customer_id", "int"),
                column("status", "varchar"),
                column("total", "decimal"),
                column("created_at", "datetime"),
                column("shipped_on", "date"),
                column("remark", "text"),
                column("place", "point"),
            ],
            [
                index("PRIMARY", "id", is_unique=True),
                index("created", "created_at"),
                index("total_status", "total", "status"),
            ],
        ),
        "customers": table(
            "customers",
            [
                column("id", "int"),
                column("email", "varchar"),
                column("city", "varchar"),
                column("code", "varchar", "utf8mb3_general_ci"),
                column("exact", "varchar", "utf8mb4_bin"),
            ],
            [
                index("PRIMARY", "id", is_unique=True),
                index("email", "email", is_unique=True),
                index("code", "code"),
            ],
        ),
    }


def facts(sql: str) -> Facts:
    return gather(parse(sql), shop(), "shop")


def use(sql: str) -> Use:
    return facts(sql).uses[-1]


def step(name: str, access: str, key: str = "", actual: int = 1_000_000, extra: str = "") -> Step:
    return Step(name, access, key, "", actual, extra, "SIMPLE", actual)


def reading(
    rows: int, pages: int, *, seconds: float = 1, returned: int = 1, content: int = 0
) -> Reading:
    return Reading(seconds, returned, rows, pages, content, b"")
