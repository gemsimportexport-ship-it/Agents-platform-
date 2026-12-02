"""daily-sales :: formatting -- money display rules.

Display rule (from the spec): shown amount = actual amount / 100, always 2
decimals, rupee sign, Indian digit grouping (e.g. 5,55,555.00).
Uses Decimal only, so there is no float rounding drift.
"""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

RUPEE = "\u20b9"


def to_decimal(value):
    try:
        return Decimal(str(value if value is not None else 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def indian_group(int_part):
    """'1652' -> '1,652' ; '555555' -> '5,55,555'."""
    if len(int_part) <= 3:
        return int_part
    head, tail = int_part[:-3], int_part[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups + [tail])


def format_amount(actual, divisor=100):
    """Actual rupees -> display string, e.g. 66347 -> '₹663.47'."""
    d = (to_decimal(actual) / Decimal(divisor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if d < 0 else ""
    s = f"{abs(d):.2f}"
    whole, frac = s.split(".")
    return f"{sign}{RUPEE}{indian_group(whole)}.{frac}"
