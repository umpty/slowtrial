"""Writes findings for programs. docs/json.md describes the fields."""

from slowtrial.plan import Step
from slowtrial.query import Query
from slowtrial.server import Reading, Server
from slowtrial.trial import Findings, Variant

type Json = str | int | float | bool | list[Json] | dict[str, Json] | None


def of_reading(one: Reading | None) -> Json:
    if one is None:
        return None
    return {"rows_returned": one.returned, "rows_read": one.rows, "pages_read": one.pages}


def of_step(one: Step) -> Json:
    return {
        "table": one.table,
        "access": one.access,
        "index": one.key or None,
        "rows_expected": one.rows,
        "rows_read": one.actual,
    }


def of_variant(one: Variant, found: Findings, *, shows_values: bool) -> Json:
    rewrite: Json = None
    if one.rewrite:
        changes: list[Json] = [
            {"before": change.before, "after": change.after} for change in one.rewrite.changes
        ]
        rewrite = {
            "changes": changes,
            "stricter": one.rewrite.is_stricter,
            "query": one.rewrite.text if shows_values else None,
        }
    indexes: list[Json] = [
        {"table": index.table, "columns": list(index.columns), "bytes": found.sizes.get(index)}
        for index in one.idea
    ]
    return {
        "rewrite": rewrite,
        "indexes": indexes,
        "verdict": str(one.verdict) if one.verdict else None,
        "reason": one.reason or None,
        "result": str(one.result) if one.result else None,
        "seconds": one.seconds,
        "runs": list(one.times),
        "reading": of_reading(one.first),
        "plan": [of_step(step) for step in one.steps],
    }


def document(
    server: Server, query: Query, found: Findings, notes: list[str], *, shows_values: bool
) -> Json:
    causes: list[Json] = [
        {"code": one.code, "table": one.table or None, "text": one.text} for one in found.causes
    ]
    not_tried: list[Json] = [
        [{"table": index.table, "columns": list(index.columns)} for index in idea]
        for idea in found.left
    ]
    prices: list[Json] = [
        {
            "table": one.table,
            "inserts": one.rows,
            "seconds_before": one.before,
            "seconds_after": one.after,
        }
        for one in found.prices
    ]
    best = found.best
    statements: list[Json] = (
        [index.create(found.names[index]) for index in best.idea] if best else []
    )
    doubles: list[Json] = [name for names in found.doubles.values() for name in names]
    return {
        "server": {"kind": server.kind, "version": server.version},
        "statement": query.was,
        "query": of_variant(found.base, found, shows_values=shows_values),
        "causes": causes,
        "variants": [of_variant(one, found, shows_values=shows_values) for one in found.variants],
        "best": found.variants.index(best) if best else None,
        "statements": statements,
        "double_indexes": doubles,
        "prices": prices,
        "not_tried": not_tried,
        "notes": [*query.notes, *notes],
        "incomplete": list(found.gaps),
    }
