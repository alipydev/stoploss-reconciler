"""Order-size rounding: floor to the market's size step, exact decimal arithmetic."""
from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
from typing import Dict


def quantize_size(raw_amount: float, market: Dict) -> float:
    """Round ``raw_amount`` DOWN to the market's size step.

    ``market`` is a ccxt-style market dict. ``market["precision"]["amount"]``
    is interpreted as a STEP SIZE (for example 0.001), not as a number of
    decimals; ``market["limits"]["amount"]["min"]`` is the minimum order
    size. Returns ``0.0`` when the rounded size is below the minimum or not
    positive. On any unexpected error it returns the raw amount (never a
    negative number).

    The floor is computed with :class:`decimal.Decimal`, so exact multiples
    of the step are kept: ``quantize_size(0.3, {"precision": {"amount": 0.1}})``
    returns ``0.3``. The result is never larger than ``raw_amount``.
    """
    try:
        precision_step = None
        limits: Dict = {}
        if isinstance(market, dict):
            precision_step = market.get("precision", {}).get("amount")
            limits = market.get("limits", {})
        if precision_step is None:
            precision_step = 1e-8
        step = Decimal(str(precision_step))
        steps = (Decimal(str(raw_amount)) / step).to_integral_value(rounding=ROUND_FLOOR)
        q = float(steps * step)
        min_amt = float(limits.get("amount", {}).get("min") or limits.get("min") or 0.0)
        if q < min_amt or q <= 0:
            return 0.0
        return float(q)
    except Exception:
        return float(max(0.0, raw_amount))
