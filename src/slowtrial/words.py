"""Writes amounts for people."""

KIB = 1024
SLOW = 0.1
QUICK = 0.01
FINE = 10


def seconds(value: float) -> str:
    if value >= SLOW:
        return f"{value:.2f} s"
    return f"{value * 1000:.0f} ms" if value >= QUICK else f"{value * 1000:.1f} ms"


def size(value: int | None) -> str:
    if value is None:
        return "an unknown size"
    amount = float(value)
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    while amount >= KIB and len(units) > 1:
        amount /= KIB
        units.pop(0)
    digits = 1 if amount < FINE and units[0] != "B" else 0
    return f"{amount:.{digits}f} {units[0]}"


def counted(number: int, what: str, several: str = "") -> str:
    return f"{number:,} {what if number == 1 else several or what + 's'}"
