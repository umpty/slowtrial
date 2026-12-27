"""Writes findings for people."""

from collections.abc import Iterator

from slowtrial.clean import clean
from slowtrial.plan import Step
from slowtrial.query import Query
from slowtrial.schema import Table
from slowtrial.server import Server
from slowtrial.trial import FEW_PAGES, Findings, Result, Variant, Verdict
from slowtrial.words import counted, seconds, size

LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
NOTICED = 1.05
FAR_MORE = 5


def label(number: int) -> str:
    return LETTERS[number] if number < len(LETTERS) else f"V{number + 1}"


def lines(
    server: Server, query: Query, found: Findings, notes: list[str], *, shows_values: bool
) -> Iterator[str]:
    yield f"{server.name}, {clean(server.address.schema)} on {clean(server.address.where)}"
    yield from reading_lines(found)
    if found.causes:
        yield ""
        yield "Because"
        yield from (f"  {clean(one.text)}" for one in found.causes)
    elif found.is_understood and not found.outside:
        yield ""
        yield "Because of none of the usual causes"
    yield ""
    if found.runs or any(one.verdict for one in found.variants):
        yield from tried_lines(found, shows_values=shows_values)
    elif found.variants:
        yield "Would try"
        for number, one in enumerate(found.variants):
            yield f"  {label(number)}  {clean(what(one))}"
            if not one.idea:
                yield from (f"     {line}" for line in text_lines(one, shows_values=shows_values))
    else:
        yield "Nothing to try: no index or rewrite is known that fits"
    yield from best_lines(found, shows_values=shows_values)
    more = [*query.notes, *notes]
    if found.left:
        ideas = "; ".join(" and ".join(one.shown for one in idea) for idea in found.left)
        yield ""
        yield f"Not tried, --all does: {clean(ideas)}"
    if more or found.gaps:
        yield ""
        yield from (f"Note: {clean(one)}" for one in more)
        yield from (f"Not complete: {clean(one)}" for one in found.gaps)


def reading_lines(found: Findings) -> Iterator[str]:
    first = found.base.first
    if first:
        yield (
            f"Reads {counted(first.rows, 'row')} to return {first.returned:,}, "
            f"in {seconds(found.base.seconds or 0)}"
        )
    steps = [one for one in found.base.steps if not one.table.startswith("<")]
    width = max((len(clean(one.table)) for one in steps), default=0)
    for one in steps:
        yield f"  {clean(one.table):<{width}}  {step_text(one)}"


def step_text(step: Step) -> str:
    count = step.actual if step.actual is not None else step.rows
    amount = "" if count is None else f"{'about' if step.actual is not None else 'expects'} "
    amount += "" if count is None else f"{counted(count, 'row')}, "
    if step.access == "ALL":
        return f"{amount}the whole table"
    if step.access == "index":
        return f"{amount}the whole index {clean(step.key)}"
    return f"{amount}by {clean(step.key)}" if step.key else f"{amount}{clean(step.access)}"


def what(one: Variant) -> str:
    named = [f"index {index.shown}" for index in one.idea]
    return " + ".join((["rewrite"] if one.rewrite else []) + named)


def tried_lines(found: Findings, *, shows_values: bool) -> Iterator[str]:
    how = f"{found.runs} runs each, in turn" if found.runs else "1 run each"
    yield f"Tried on the copy, {how}"
    rows = [("", "as it is", *numbers(found.base), "")]
    rows += [
        (label(number), clean(what(one)), *numbers(one), outcome(one))
        for number, one in enumerate(found.variants)
    ]
    widths = [max(len(row[place]) for row in rows) for place in range(5)]
    for row in rows:
        yield (
            f"  {row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]:>{widths[2]}}"
            f"  {row[3]:>{widths[3]}}  {row[4]:>{widths[4]}}  {row[5]}"
        ).rstrip()
    changed = {one.rewrite.text: one for one in found.variants if one.rewrite and not one.idea}
    for one in changed.values():
        yield ""
        yield f"{label(found.variants.index(one))} rewrites"
        yield from (f"  {line}" for line in text_lines(one, shows_values=shows_values))


def numbers(one: Variant) -> tuple[str, str, str]:
    if one.first is None or one.seconds is None:
        return "-", "-", "-"
    return (
        seconds(one.seconds),
        counted(one.first.rows, "row"),
        counted(one.first.pages, "page"),
    )


def outcome(one: Variant) -> str:
    said = [str(one.verdict)] if one.verdict else []
    if one.reason:
        said = [f"{one.verdict}: {clean(one.reason)}"]
    if one.result and (one.rewrite or one.result is not Result.SAME):
        said.append(str(one.result))
    return ", ".join(said)


def text_lines(one: Variant, *, shows_values: bool) -> Iterator[str]:
    if one.rewrite is None:
        return
    for change in one.rewrite.changes:
        after = " ".join(change.text.split()) if shows_values else change.after
        yield f"{clean(change.before)}  ->  {clean(after) or '(taken away)'}"
    if one.rewrite.is_stricter:
        yield "a text such as '007' equals the number 7 now, and does not after this"


def best_lines(found: Findings, *, shows_values: bool) -> Iterator[str]:
    best = found.best
    if best is None:
        if found.runs or any(one.verdict for one in found.variants):
            yield ""
            yield "Nothing that was tried makes it faster"
        return
    yield ""
    yield f"Best: {label(found.variants.index(best))}"
    if best.rewrite and shows_values:
        yield from (f"  {clean(line)}" for line in best.rewrite.text.splitlines() if line.strip())
    elif best.rewrite:
        yield f"  {clean(best.rewrite.shown)}"
    if best.rewrite and not best.idea:
        yield "  no new index needed"
    for index in best.idea:
        yield f"  {clean(index.create(found.names[index]))};"
        yield f"    takes {size(found.sizes.get(index))}"
        for name in found.doubles[index]:
            yield f"    makes index {clean(name)} double"
    for price in found.prices:
        inserts = f"    {price.rows:,} inserts into an empty copy of {clean(price.table)} take"
        if price.after > NOTICED * price.before:
            yield f"{inserts} {seconds(price.after)} instead of {seconds(price.before)}"
        else:
            yield f"{inserts} {seconds(price.before)}, and no longer that can be measured"
    first = found.base.first
    if first and best.first and best.first.pages > FAR_MORE * max(first.pages, FEW_PAGES):
        yield (
            f"  visits pages {best.first.pages:,} times, before {first.pages:,}: "
            "it can be slower when the table is not in memory"
        )


def notes_on(found: Findings, tables: dict[str, Table]) -> list[str]:
    """What to know before the numbers are believed."""
    notes: list[str] = []
    first = found.base.first
    if first and first.returned == 0:
        notes.append("the query returns no rows on this copy, so production may behave otherwise")
    if found.leaves_rows and first:
        notes.append(f"timed in the server, without sending the {first.returned:,} rows")
    if found.outside:
        notes.append(f"not looked into, a view or in another database: {', '.join(found.outside)}")
    hidden = [
        f"{index.name} on {table.name}"
        for table in tables.values()
        for index in table.indexes
        if index.is_hidden
    ]
    if hidden:
        notes.append(f"hidden from the server, and so not used: {', '.join(hidden)}")
    if found.kept:
        notes.append(
            f"made again with the same name, because the server drops it for the new one: "
            f"index {', '.join(found.kept)}"
        )
    if any(one.verdict is Verdict.LESS_TIME_ONLY for one in found.variants):
        notes.append("less time without less reading is not called a gain")
    return notes
