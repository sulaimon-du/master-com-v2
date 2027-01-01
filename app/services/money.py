"""The rule of a price: shared by requests, responses and price lists."""

from decimal import Decimal

from app.models.common import PRICE_UNITS

MAX_BUDGET = Decimal("9999999999.99")  # Numeric(12, 2)


def money_ok(amount: Decimal | None, unit: str | None) -> bool:
    """Neither, or an amount > 0 that fits Numeric(12, 2) with a known unit (C3).

    Shared by a request's budget and a response's price.
    """
    if amount is None and unit is None:
        return True
    if amount is None or unit is None or unit not in PRICE_UNITS:
        return False
    if not amount.is_finite() or not 0 < amount <= MAX_BUDGET:
        return False
    exponent = amount.as_tuple().exponent
    return not (isinstance(exponent, int) and exponent < -2)
