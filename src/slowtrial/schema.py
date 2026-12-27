"""The tables of a copy, as far as they matter for an index."""

from collections.abc import Iterable
from dataclasses import dataclass, field

from slowtrial.server import Row, Server, Value

TEXTS = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext"}
LARGE = {
    "tinytext",
    "text",
    "mediumtext",
    "longtext",
    "tinyblob",
    "blob",
    "mediumblob",
    "longblob",
}
WHOLE_NUMBERS = {"tinyint", "smallint", "mediumint", "int", "bigint"}
NUMBERS = WHOLE_NUMBERS | {"year", "decimal", "float", "double", "bit"}
MOMENTS = {"datetime", "timestamp"}
WITHOUT_INDEX = {
    "json",
    "geometry",
    "point",
    "linestring",
    "polygon",
    "multipoint",
    "multilinestring",
    "multipolygon",
    "geomcollection",
    "geometrycollection",
    "vector",
}
ENGINES = {"innodb", "myisam", "aria", "memory"}
KEY_BYTES = 3072
OLD_KEY_BYTES = 767
OLD_FORMATS = {"compact", "redundant"}
PREFIX = 100


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    type: str
    length: int
    bytes: int
    collation: str
    is_generated: bool

    @property
    def is_text(self) -> bool:
        return self.type in TEXTS

    @property
    def width(self) -> int:
        """The bytes that a value takes in an index at most, or 0 when it only fits in part."""
        if self.type in LARGE:
            return 0
        return self.bytes or 8

    @property
    def character_set(self) -> str:
        return self.collation.partition("_")[0]


@dataclass(frozen=True, slots=True)
class Part:
    column: str
    prefix: int | None = None
    is_descending: bool = False


@dataclass(frozen=True, slots=True)
class Index:
    name: str
    parts: tuple[Part, ...]
    is_unique: bool = False
    is_hidden: bool = False
    kind: str = "BTREE"

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(part.column.lower() for part in self.parts)


@dataclass(slots=True)
class Table:
    name: str
    engine: str
    row_format: str
    rows: int
    columns: dict[str, Column] = field(default_factory=dict)
    indexes: list[Index] = field(default_factory=list)

    @property
    def is_view(self) -> bool:
        return not self.engine

    @property
    def key_bytes(self) -> int:
        return OLD_KEY_BYTES if self.row_format.lower() in OLD_FORMATS else KEY_BYTES

    @property
    def primary(self) -> tuple[str, ...]:
        return next((one.columns for one in self.indexes if one.name == "PRIMARY"), ())

    def column(self, name: str) -> Column | None:
        return self.columns.get(name.lower())


def number(cell: Value) -> int:
    return int(cell) if cell is not None else 0


def load(server: Server, names: Iterable[str]) -> dict[str, Table]:
    """Reads the tables with these names from the database of the copy, by lower case name."""
    wanted = sorted(set(names))
    if not wanted:
        return {}
    place = (server.address.schema, wanted)
    tables = {
        str(row["table_name"]): Table(
            str(row["table_name"]),
            str(row["engine"] or ""),
            str(row["row_format"] or ""),
            number(row["table_rows"]),
        )
        for row in server.ask(
            "SELECT table_name, engine, row_format, table_rows FROM information_schema.tables"
            " WHERE table_schema = %s AND table_name IN %s",
            place,
        )
    }
    for row in server.ask(
        "SELECT table_name, column_name, data_type, character_maximum_length,"
        " character_octet_length, collation_name, generation_expression"
        " FROM information_schema.columns WHERE table_schema = %s AND table_name IN %s"
        " ORDER BY ordinal_position",
        place,
    ):
        column = Column(
            str(row["column_name"]),
            str(row["data_type"]).lower(),
            number(row["character_maximum_length"]),
            number(row["character_octet_length"]),
            str(row["collation_name"] or ""),
            bool(row["generation_expression"]),
        )
        tables[str(row["table_name"])].columns[column.name.lower()] = column
    for name, row_group in indexes(server, place).items():
        tables[name].indexes = row_group
    return {name.lower(): table for name, table in tables.items()}


def indexes(server: Server, place: tuple[str, list[str]]) -> dict[str, list[Index]]:
    grouped: dict[tuple[str, str], list[Row]] = {}
    for row in server.ask(
        "SELECT * FROM information_schema.statistics WHERE table_schema = %s AND table_name IN %s"
        " ORDER BY table_name, index_name, seq_in_index",
        place,
    ):
        grouped.setdefault((str(row["table_name"]), str(row["index_name"])), []).append(row)
    found: dict[str, list[Index]] = {}
    for (table, name), rows in grouped.items():
        first = rows[0]
        found.setdefault(table, []).append(
            Index(
                name,
                tuple(
                    Part(
                        str(row["column_name"] or "(an expression)"),
                        number(row["sub_part"]) or None,
                        row["collation"] == "D",
                    )
                    for row in rows
                ),
                is_unique=not number(first["non_unique"]),
                is_hidden=first.get("is_visible") == "NO" or first.get("ignored") == "YES",
                kind=str(first["index_type"]),
            )
        )
    return found


def foreign_keys(server: Server, table: Table) -> list[list[str]]:
    """The columns of each foreign key of a table."""
    found: dict[str, list[str]] = {}
    for row in server.ask(
        "SELECT constraint_name, column_name FROM information_schema.key_column_usage"
        " WHERE table_schema = %s AND table_name = %s AND referenced_table_name IS NOT NULL"
        " ORDER BY constraint_name, ordinal_position",
        (server.address.schema, table.name),
    ):
        found.setdefault(str(row["constraint_name"]), []).append(str(row["column_name"]))
    return list(found.values())
