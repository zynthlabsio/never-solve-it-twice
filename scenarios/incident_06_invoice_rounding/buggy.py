"""Invoice totals (sample repo module)."""

from decimal import ROUND_HALF_UP, Decimal  # noqa: F401  (available for the fix)


def invoice_total_cents(lines):
    """lines: list of (unit_price_dollars, quantity). Returns total cents."""
    return int(sum(price * qty for price, qty in lines) * 100)
