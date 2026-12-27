import argparse
import errno
import io
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Iterator
from importlib.metadata import version
from pathlib import Path
from typing import NoReturn, override

lazy from pymysql import MySQLError

from slowtrial.clean import clean
from slowtrial.errors import StopError, UsageError
lazy from slowtrial import marker, plan, query, slowlog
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
SIGNALLED = 128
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


class Stopped(BaseException):
    """A signal asked the program to end."""

    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number


class Parser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(WRONG_USAGE, f"{self.prog}: {clean(message)}\n")


class Progress:
    """One line on the terminal that says what is going on."""

    def __init__(self, *, is_shown: bool) -> None:
        self.is_shown = is_shown and sys.stderr is not None and sys.stderr.isatty()

    def __call__(self, text: str) -> None:
        if self.is_shown:
            sys.stderr.write(f"\r\x1b[K{clean(text)}")
            sys.stderr.flush()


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

    prepare = command("prepare", "Mark a database as a copy that may be changed.")
    takes_copy(prepare)
    prepare.add_argument(
        "--confirm", metavar="name", help="the name of the database, instead of typing it"
    )
    prepare.add_argument("--dry-run", action="store_true", help="only look, and mark nothing")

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
        "--dry-run", action="store_true", help="only explain: run nothing and make no index"
    )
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


def run_prepare(options: argparse.Namespace) -> tuple[str, int]:

    with connect(options, 60) as server:
        schema = server.address.schema
        found = marker.look_around(server)
        about = [
            (
                f"{clean(schema)} on {clean(server.address.where)}: {server.name}, "
                f"{size(found.bytes)}, {counted(found.others, 'other session')} in it"
            ),
            *(f"Not known: {clean(one)}" for one in found.unknown),
        ]
        if found.refusals:
            sys.stderr.write("\n".join(about) + "\n")
            raise StopError(f"this is not marked as a copy: {'; '.join(found.refusals)}")
        if options.dry_run:
            return "\n".join([*about, "Nothing was marked"]) + "\n", DONE
        typed = options.confirm
        if typed is None:
            if not sys.stdin or not sys.stdin.isatty():
                raise UsageError(f"--confirm {schema} is needed where nobody can type it")
            sys.stderr.write("\n".join(about) + "\n")
            sys.stderr.write(
                "Indexes will be made and removed in it, and queries run at full load.\n"
            )
            sys.stderr.write(f"Type {clean(schema)} to confirm that it is a copy: ")
            sys.stderr.flush()
            typed = sys.stdin.readline().strip()
        if typed != schema:
            raise StopError("the name is another one, and nothing was marked")
        marker.prepare(server)
    done = f"{clean(schema)} is marked as a copy, in its table {marker.MARKER}\n"
    return done, DONE


def run_why(options: argparse.Namespace) -> tuple[str, int]:

    asked = query.read(read_text(options.query))
    production = plan.pasted(read_text(str(options.plan))) if options.plan else None
    progress = Progress(is_shown=not options.quiet)
    try:
        progress("connecting")
        with connect(options, options.limit) as server:
            marker.require(server)
            marker.lock(server)
            notes = [
                f"removed what an earlier run left: {one}"
                for one in marker.clean_up(server, SCRATCH, PREFIX)
            ]
            notes += check_functions(server, asked)
            server.set_now(asked.now if asked.now is not None else server.now)
            trial = Trial(
                server,
                asked.text,
                Options(options.runs, options.all, tuple(options.index), options.dry_run),
                progress,
            )
            found = trial.run()
            notes += notes_on(found, trial.tables)
            if server.modes:
                notes.append(f"the query runs without sql_mode {', '.join(server.modes)}")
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


def check_functions(server: Server, asked: query.Query) -> list[str]:

    called = query.functions(asked.text)
    loaded = server.loaded_functions()
    notes: list[str] = []
    if loaded is None:
        notes.append("not checked whether the query calls a function that is loaded from a file")
    elif called & loaded:
        raise UsageError(
            f"{min(called & loaded)}() is loaded into the server from a file, "
            "and nothing holds it back from writing"
        )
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


def run_log(options: argparse.Namespace) -> tuple[str, int]:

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
        return shapes[options.example - 1].example + "\n", DONE
    if options.json:
        return json.dumps(slowlog.document(log, shapes[: options.top])) + "\n", code
    return "\n".join(slowlog.lines(log, shapes, options.top)) + "\n", code


RUNS = {"prepare": run_prepare, "why": run_why, "log": run_log}


def run(options: argparse.Namespace) -> tuple[str, int]:

    try:
        return RUNS[options.command](options)
    except MySQLError as error:
        raise StopError(f"the server says: {said(error)}") from None


def watch_signals() -> None:
    """The first signal ends the work and cleans up. The second one ends the program."""

    def stop(number: int, _: object) -> None:
        for one in watched:
            signal.signal(one, signal.SIG_DFL)
        raise Stopped(number)

    names = ("SIGINT", "SIGTERM", "SIGHUP")
    watched = [getattr(signal, name) for name in names if hasattr(signal, name)]
    for one in watched:
        signal.signal(one, stop)


def main() -> int:
    if sys.stdout is None:
        sys.exit(f"{PROGRAM}: there is no standard output")
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace", newline="\n")
    try:
        try:
            options = arguments().parse_args()
            watch_signals()
            text, code = run(options)
            sys.stdout.write(text)
            return code
        finally:
            sys.stdout.flush()
    except UsageError as error:
        sys.stderr.write(f"{PROGRAM}: {clean(str(error))}\n")
        return WRONG_USAGE
    except StopError as error:
        sys.stderr.write(f"{PROGRAM}: {clean(str(error))}\n")
        return FAILED
    except Stopped as stopped:
        sys.stderr.write(f"{PROGRAM}: stopped\n")
        return SIGNALLED + stopped.number
    except OSError as error:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        if error.errno != CLOSED_PIPE:
            sys.stderr.write(f"{PROGRAM}: {error.strerror}\n")
            return FAILED
    return DONE
