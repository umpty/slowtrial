"""Measures the budgets in docs/brief.md: python -m tests.bench"""

import statistics
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.lab import SCRIPT, Lab
from tests.test_slowlog import entry

STARTS = 30
ENTRIES = 200_000
READER = (
    "import resource, sys\n"
    "from slowtrial.cli import main\n"
    "code = main()\n"
    "sys.stderr.write(str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))\n"
)


def start() -> float:
    began = time.perf_counter()
    subprocess.run([SCRIPT, "--version"], check=True, capture_output=True)
    return time.perf_counter() - began


def main() -> None:
    times = [start() for _ in range(STARTS)]
    print(
        f"start: median {statistics.median(times) * 1000:.0f} ms, worst {max(times) * 1000:.0f} ms"
    )
    with TemporaryDirectory() as directory:
        log = Path(directory) / "slow.log"
        with log.open("w", encoding="utf-8") as file:
            for number in range(ENTRIES):
                table = f"t{number % 500}"
                query = "select a, b, c from TABLE where id = NUMBER and x = 'abc'"
                file.write(entry(query.replace("TABLE", table).replace("NUMBER", str(number))))
        began = time.perf_counter()
        result = subprocess.run(
            [sys.executable, "-c", READER, "log", log], check=True, capture_output=True, text=True
        )
        seconds = time.perf_counter() - began
        size = log.stat().st_size / 1024 / 1024
        peak = int(result.stderr) / (1024 * 1024 if sys.platform == "darwin" else 1024)
    print(
        f"log: {size:.0f} MiB with {ENTRIES:,} queries in {seconds:.1f} s, {peak:.0f} MiB of memory"
    )
    with Lab("mysql:8.4.13") as lab:
        lab.load()
        began = time.perf_counter()
        lab.why("SELECT id FROM orders WHERE customer_id = 77 ORDER BY created_at DESC LIMIT 5")
        print(f"why: {time.perf_counter() - began:.1f} s for three ideas on 200,000 rows")


if __name__ == "__main__":
    main()
