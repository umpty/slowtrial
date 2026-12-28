import argparse
import errno
import io
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path
from typing import NoReturn, override

lazy from pymysql import MySQLError

from slowtrial.clean import clean
from slowtrial.errors import StopError, UsageError
from slowtrial.signals import SIGNALLED, Signals, Stopped
lazy from slowtrial import marker, plan, query, reach, rights, slowlog
lazy from slowtrial.address import FORM, parse
lazy from slowtrial.document import document
lazy from slowtrial.ideas import NewIndex
lazy from slowtrial.price import SCRATCH
lazy from slowtrial.report import lines, notes_on
lazy from slowtrial.schema import Part
lazy from slowtrial.server import Server, said
lazy from slowtrial.trial import PREFIX, Options, Trial
lazy from slowtrial.words import counted, size

PROGRAM = "slowtrial"
CLOSED_PIPE = errno.EINVAL if sys.platform == "win32" else errno.EPIPE
DONE, FAILED, WRONG_USAGE, INCOMPLETE = range(4)
CODES = (
    "exit codes: 0 done, 1 failed, 2 wrong usage, "
    "3 done, and something was not measured or not read, which the output names"
)
LARGEST = 4 * 1024 * 1024
MOST_RUNS = 1000
INDEX = re.compile(r"\s*(?P<table>`(?:[^`]|``)+`|[^\s`(]+)\s*\((?P<parts>.+)\)\s*", re.DOTALL)
PART = re.compile(
    r"\s*(?P<column>`(?:[^`]|``)+`|[^\s`(,]+)\s*(?:\(\s*(?P<prefix>\d{1,4})\s*\))?"
    r"\s*(?P<down>ASC|DESC)?\s*(?:,|$)",
    re.IGNORECASE,
)


class Parser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(WRONG_USAGE, f"{self.prog}: {clean(message)}\n")


def say(text: str) -> bool:
    """Writes to standard error, and tells whether that is still possible.

    A terminal can be gone. No message is worth an exception then, not even at the very end.
    """
    if sys.stderr is None:
        return False
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except OSError, ValueError:
        with suppress(OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())
        return False
    return True


class Progress:
    """One line on the terminal that says what is going on."""

    def __init__(self, *, is_shown: bool) -> None:
        self.is_shown = is_shown and sys.stderr is not None and sys.stderr.isatty()

    def __call__(self, text: str) -> None:
        if self.is_shown:
            self.is_shown = say(f"\r\x1b[K{clean(text)}")


def between(low: float, high: float, read: Callable[[str], float]) -> Callable[[str], float]:
    def convert(text: str) -> float:
        try:
            value = read(text)
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{text!r} is not a number from {low} to {high}")
        return value

    return convert


def new_index(text: str) -> NewIndex:

    def bare(name: str) -> str:
        return name[1:-1].replace("``", "`") if name.startswith("`") else name

    whole = INDEX.fullmatch(text)
    parts: list[Part] = []
    place = 0
    inside = whole["parts"] if whole else ""
    while place < len(inside):
        one = PART.match(inside, place)
        if one is None:
            parts = []
            break
        prefix = int(one["prefix"]) if one["prefix"] else None
        parts.append(Part(bare(one["column"]), prefix, (one["down"] or "").upper() == "DESC"))
        place = one.end()
    if whole is None or not parts:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an index. Write it as 'orders(customer_id, created_at)'"
        )
    return NewIndex(bare(whole["table"]), tuple(parts))


def arguments() -> argparse.ArgumentParser:
    parser = Parser(
        prog=PROGRAM,
        allow_abbrev=False,
        description="Explains why a query is slow and proves on a copy whether an index helps.",
        epilog=f"{CODES}. example: %(prog)s why --copy mysql://root@127.0.0.1:3307/shop query.sql",
    )
    parser.add_argument("--version", action="version", version=version(PROGRAM))
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name: str, purpose: str) -> argparse.ArgumentParser:
        return commands.add_parser(
            name, help=purpose, description=purpose, epilog=CODES, allow_abbrev=False
        )

    def takes_copy(one: argparse.ArgumentParser) -> None:
        one.add_argument(
            "--copy",
            metavar="address",
            default=os.environ.get("SLOWTRIAL_COPY"),
            help="mysql://user@host:port/database, or mysqls:// for an encrypted connection. "
            "Also read from SLOWTRIAL_COPY. The password is read from SLOWTRIAL_PASSWORD",
        )

    def takes_unknown(one: argparse.ArgumentParser) -> None:
        one.add_argument(
            "--allow-unknown",
            action="store_true",
            help="go on when a privilege is missing to see whether the server stands alone, "
            "or what a query calls",
        )

    prepare = command("prepare", "Mark a database as a copy that may be changed.")
    takes_copy(prepare)
    prepare.add_argument(
        "--confirm", metavar="name", help="the name of the database, instead of typing it"
    )
    prepare.add_argument("--dry-run", action="store_true", help="only look, and mark nothing")
    takes_unknown(prepare)

    why = command("why", "Tell why a query is slow, and try on the copy what helps.")
    takes_copy(why)
    why.add_argument("query", metavar="file", help="a file with one query, or - for the input")
    why.add_argument(
        "--index",
        action="append",
        default=[],
        type=new_index,
        metavar="index",
        help="also try this index, such as 'orders(customer_id, created_at)'",
    )
    why.add_argument("--all", action="store_true", help="try every idea and not only the first few")
    why.add_argument(
        "--runs",
        type=between(3, MOST_RUNS, int),
        metavar="number",
        help="how often each variant is timed (10, or 3 to 30 when that is very slow or quick)",
    )
    why.add_argument(
        "--limit",
        type=between(1, 86400, float),
        default=60.0,
        metavar="seconds",
        help="stop a query that takes longer (60)",
    )
    why.add_argument(
        "--plan",
        type=Path,
        metavar="file",
        help="what EXPLAIN prints for this query in production, to compare the copy with",
    )
    why.add_argument(
        "--show-values", action="store_true", help="print a rewritten query with its values"
    )
    why.add_argument(
        "--dry-run",
        action="store_true",
        help="only explain: make no index and time nothing. The server can work out parts of "
        "a query while it explains",
    )
    why.add_argument(
        "--run-functions",
        action="store_true",
        help="allow a query that calls stored functions, which can do more than read",
    )
    takes_unknown(why)
    why.add_argument("--json", action="store_true", help="one JSON document")
    why.add_argument("--quiet", action="store_true", help="no progress")

    log = command("log", "List the queries in a slow query log that cost most, by shape.")
    log.add_argument(
        "files", nargs="+", metavar="file", help="a slow query log, or - for the input"
    )
    log.add_argument(
        "--sort",
        choices=("time", "rows", "count"),
        default="time",
        help="by total time, by rows read or by how often (time)",
    )
    log.add_argument(
        "--top",
        type=between(1, 10**9, int),
        default=10,
        metavar="number",
        help="how many shapes to list (10)",
    )
    form = log.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true", help="one JSON document")
    form.add_argument(
        "--example",
        type=between(1, 10**9, int),
        metavar="number",
        help="print the slowest query of the shape with this number, with its values",
    )
    return parser


def read_text(name: str) -> str:
    try:
        if name == "-":
            content = sys.stdin.buffer.read(LARGEST + 1)
        else:
            with Path(name).open("rb") as file:
                content = file.read(LARGEST + 1)
    except (OSError, ValueError) as error:
        raise StopError(f"{name}: {getattr(error, 'strerror', None) or error}") from None
    if len(content) > LARGEST:
        raise StopError(f"{name} is larger than 4 MiB")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise StopError(f"{name} is not UTF-8 text") from None


def connect(options: argparse.Namespace, limit: float) -> Server:

    if not options.copy:
        raise UsageError(f"--copy is needed: {FORM}")
    return Server(parse(options.copy), os.environ.get("SLOWTRIAL_PASSWORD", ""), limit)


def run_prepare(options: argparse.Namespace, signals: Signals) -> tuple[str, int]:
    with connect(options, 60) as server:
        schema = server.address.schema
        found = marker.look_around(server)
        say(
            f"{clean(schema)} on {clean(server.address.where)}: {server.name}, "
            f"{size(found.bytes)}, {counted(found.others, 'other session')} in it\n"
        )
        marker.alone(server, allows_unknown=options.allow_unknown)
        if found.unknown:
            say(f"Note: {clean(rights.listed(found.unknown))}\n")
        if options.dry_run:
            return "Nothing was marked\n", DONE
        typed = options.confirm
        if typed is None:
            if not sys.stdin or not sys.stdin.isatty():
                raise UsageError(f"--confirm {schema} is needed where nobody can type it")
            say(
                "Indexes will be made and removed in it, and queries run at full load.\n"
                f"Type {clean(schema)} to confirm that it is a copy: "
            )
            typed = sys.stdin.readline().strip()
        if typed != schema:
            raise StopError("the name is another one, and nothing was marked")
        with signals.held():
            marker.prepare(server)
    done = f"{clean(schema)} is marked as a copy, in its table {marker.MARKER}\n"
    return done, DONE


def run_why(options: argparse.Namespace, signals: Signals) -> tuple[str, int]:
    asked = query.read(read_text(options.query))
    production = plan.pasted(read_text(str(options.plan))) if options.plan else None
    progress = Progress(is_shown=not options.quiet)
    try:
        progress("connecting")
        with connect(options, options.limit) as server:
            marker.require(server)
            around = marker.alone(server, allows_unknown=options.allow_unknown)
            marker.lock(server)
            notes = [rights.listed(around.unknown)] if around.unknown else []
            notes += unlogged(server, is_dry=options.dry_run)
            with signals.held():
                notes += remains(server, is_dry=options.dry_run)
            notes += check(server, asked, options)
            server.set_now(asked.now if asked.now is not None else server.now)
            trial = Trial(
                server,
                asked.text,
                Options(options.runs, options.all, tuple(options.index), options.dry_run),
                progress,
                signals,
            )
            found = trial.run()
            notes += notes_on(found, trial.tables)
            if production:
                notes += [
                    f"the plan differs from the one given, {one}"
                    for one in plan.differences(found.base.steps, production)
                ]
            shown = {"shows_values": options.show_values}
            if options.json:
                text = json.dumps(document(server, asked, found, notes, **shown))
            else:
                text = "\n".join(lines(server, asked, found, notes, **shown))
            return text + "\n", INCOMPLETE if found.gaps else DONE
    finally:
        progress("")


def unlogged(server: Server, *, is_dry: bool) -> list[str]:
    """Says it when what is made and removed goes into the log for replicas."""
    if is_dry or not server.is_logged or server.variable("log_bin") not in marker.YES:
        return []
    privilege = "BINLOG ADMIN" if server.is_mariadb else "SESSION_VARIABLES_ADMIN"
    [grant] = rights.grants(server, [rights.Unknown("", privilege)])
    return [f"every index made here goes into the binary log too: {grant}; keeps them out"]


def remains(server: Server, *, is_dry: bool) -> list[str]:
    """Removes what an earlier run left, or only names it."""
    if is_dry:
        return [
            f"left by an earlier run, and removed by the next one without --dry-run: {one.text}"
            for one in marker.leftovers(server, SCRATCH, PREFIX)
        ]
    gone, left = marker.clean_up(server, SCRATCH, PREFIX)
    if left:
        raise StopError(f"an earlier run left something: {'; '.join(left)}")
    return [f"removed what an earlier run left: {one}" for one in gone]


def check(server: Server, asked: query.Query, options: argparse.Namespace) -> list[str]:
    """Stops at a query that reaches further than the tables of the copy."""
    if problem := query.clash(asked.text, set(str(server.variable("sql_mode")).split(","))):
        raise UsageError(f"the server has sql_mode {problem}")
    found = reach.follow(server, asked.text)
    if found.banned:
        raise UsageError(f"{min(found.banned)}() cannot be tried")
    if found.loaded:
        raise UsageError(
            f"{min(found.loaded)}() comes from a library, and nothing holds back what it does"
        )
    if found.strange:
        raise UsageError(
            f"{min(found.strange)}() can be another function for the server, which looks past "
            "accents and spaces: write a stored function as database.name()"
        )
    for name, engine in found.engines.items():
        raise StopError(
            f"{name} has the engine {engine}, and only InnoDB, MyISAM, Aria and MEMORY are tried"
        )
    called = ", ".join(f"{one}()" for one in sorted(found.functions))
    if called and not options.run_functions:
        raise UsageError(
            f"the query calls {called}, and a stored function can change settings and write "
            "files, also while it is only explained: --run-functions allows that"
        )
    if found.unknown and not options.allow_unknown:
        raise StopError(rights.refusal(server, found.unknown))
    notes = [rights.listed(found.unknown)] if found.unknown else []
    if called:
        notes.append(f"{called} ran as part of the query, and what it does beside is not undone")
    if asked.database and asked.database != server.address.schema:
        notes.append(f"USE {asked.database} is left out: it runs in {server.address.schema}")
    if unset := sorted(query.variables(asked.text)):
        notes.append(f"{', '.join(unset)} has no value here, and counts as NULL")
    return notes


def log_lines(name: str) -> Iterator[str]:
    try:
        if name == "-":
            yield from io.TextIOWrapper(
                sys.stdin.buffer, encoding="utf-8", errors="replace", newline="\n"
            )
            return
        with Path(name).open(encoding="utf-8", errors="replace", newline="\n") as file:
            yield from file
    except (OSError, ValueError) as error:
        raise StopError(f"{name}: {getattr(error, 'strerror', None) or error}") from None


def run_log(options: argparse.Namespace, _: Signals) -> tuple[str, int]:

    log = slowlog.Log()
    for name in options.files:
        log.add(log_lines(name))
    if not log.entries:
        raise StopError("no entry of a slow query log was found")
    code = INCOMPLETE if log.damaged or log.skipped else DONE
    shapes = slowlog.ranked(log, options.sort)
    if options.example is not None:
        if options.example > len(shapes):
            raise StopError(f"there are {len(shapes)} shapes")
        chosen = shapes[options.example - 1]
        if chosen.text == slowlog.DAMAGED:
            raise StopError("the queries of this shape are cut off or damaged, there is no example")
        return chosen.example + "\n", DONE
    if options.json:
        return json.dumps(slowlog.document(log, shapes[: options.top])) + "\n", code
    return "\n".join(slowlog.lines(log, shapes, options.top)) + "\n", code


RUNS = {"prepare": run_prepare, "why": run_why, "log": run_log}


def run(options: argparse.Namespace, signals: Signals) -> tuple[str, int]:

    try:
        return RUNS[options.command](options, signals)
    except MySQLError as error:
        stop = StopError(f"the server says: {said(error)}")
        for one in getattr(error, "__notes__", ()):
            stop.add_note(one)
        raise stop from None


def code_of(error: StopError | Stopped, signals: Signals) -> int:
    """After a signal it is that signal that ended it, whatever went wrong because of it."""
    if signals.first is not None:
        return SIGNALLED + signals.first
    return WRONG_USAGE if isinstance(error, UsageError) else FAILED


def complain(error: BaseException, text: str) -> None:
    """Writes what went wrong, and what is left behind because of it."""
    for one in (text, *getattr(error, "__notes__", ())):
        say(f"{PROGRAM}: {clean(one)}\n")


def main() -> int:
    if sys.stdout is None:
        sys.exit(f"{PROGRAM}: there is no standard output")
    signals = Signals()
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace", newline="\n")
    try:
        try:
            options = arguments().parse_args()
            signals.watch()
            text, code = run(options, signals)
            sys.stdout.write(text)
            return code
        finally:
            sys.stdout.flush()
    except (StopError, Stopped) as error:
        complain(error, str(error))
        return code_of(error, signals)
    except OSError as error:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        if signals.first is not None:
            return SIGNALLED + signals.first
        if error.errno != CLOSED_PIPE:
            say(f"{PROGRAM}: {error.strerror}\n")
            return FAILED
    return DONE
