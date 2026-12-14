"""Money is always an integer number of minor units (cents). No floats anywhere.

Discount rule: discount = floor(subtotal * percent / 100), computed with integer
arithmetic, so it is deterministic, never exceeds the subtotal for percent <= 100,
and any fractional cent stays with the store. The total is clamped at zero.
"""


def percent_discount(subtotal_cents: int, percent: int) -> int:
    if subtotal_cents < 0 or not (0 <= percent <= 100):
        raise ValueError("invalid discount inputs")
    return (subtotal_cents * percent) // 100


def apply_discount(subtotal_cents: int, discount_cents: int) -> int:
    return max(0, subtotal_cents - discount_cents)
