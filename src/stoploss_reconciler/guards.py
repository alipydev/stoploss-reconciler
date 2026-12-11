"""Pure safety gates for moving a stop-loss.

These are the checks my live bot applied before it touched a stop,
extracted as side-effect-free functions with the exact numbers it used. They contain no strategy: *where* a stop should go (ATR trailing,
targets, ...) is the caller's decision; these functions only decide
whether a proposed move is allowed and how to keep it on the right side
of the market.

``side`` is always the string ``"long"`` or ``"short"``.
Stops are expressed as absolute prices; ratios are plain fractions
(0.002 == 0.2 %).
"""
from __future__ import annotations

from typing import Optional

# Break-even target: entry plus a small buffer that covers round-trip fees.
BREAKEVEN_BUFFER = 0.0015          # long: entry * 1.0015, short: entry * 0.9985
# First take-profit hit: stop moves to entry plus a slightly larger buffer.
POST_TP1_BREAKEVEN_BUFFER = 0.002  # long: entry * 1.002, short: entry * 0.998
# A stop that ended up on the wrong side of the market is pulled back to
# this fraction away from the live price (never placed on the wrong side).
WRONG_SIDE_CLAMP = 0.002           # long: price * 0.998, short: price * 1.002
# Trailing: ignore moves smaller than this relative change (order spam).
MIN_TRAIL_CHANGE = 0.002
MIN_TRAIL_CHANGE_MOMENTUM = 0.001  # tighter threshold for fast "momentum" trades
# Trailing: the new stop must be at least this far from the live price.
MIN_TRAIL_GAP = 0.001              # long: stop < price * 0.999, short: stop > price * 1.001


def _check_side(side: str) -> None:
    if side not in ("long", "short"):
        raise ValueError(f"side must be 'long' or 'short', got {side!r}")


def breakeven_target(side: str, entry_price: float, buffer: float = BREAKEVEN_BUFFER) -> float:
    """Entry price shifted into profit by ``buffer`` (fees cushion)."""
    _check_side(side)
    return entry_price * (1 + buffer) if side == "long" else entry_price * (1 - buffer)


def propose_breakeven(
    side: str, entry_price: float, current_sl: float, buffer: float = BREAKEVEN_BUFFER
) -> float:
    """The break-even stop to try, or ``current_sl`` when it would not tighten.

    This follows the order my live bot used: compare the UNROUNDED
    target with the current stop first, then round the result to the
    exchange's price precision, then confirm with
    :func:`is_safe_breakeven_update`. (Rounding first can turn a non-improving
    target into an apparent improvement by half a tick.)
    """
    target = breakeven_target(side, entry_price, buffer)
    better = target > current_sl if side == "long" else target < current_sl
    return target if better else current_sl


def ratchet(side: str, current_sl: float, candidate_sl: float) -> float:
    """One-way stop: return the better of the two, never a looser stop.

    Long: the higher price wins. Short: the lower price wins. Equal values
    return ``current_sl``.
    """
    _check_side(side)
    if side == "long":
        return candidate_sl if candidate_sl > current_sl else current_sl
    return candidate_sl if candidate_sl < current_sl else current_sl


def is_safe_breakeven_update(side: str, new_sl: float, current_sl: float, current_price: float) -> bool:
    """A break-even move must tighten the stop AND stay on the correct side
    of the live price (a long stop below price, a short stop above it).

    Evaluate this on the price-rounded stop, not on the raw one: rounding
    can make an apparent improvement equal to the current stop.
    """
    _check_side(side)
    if side == "long":
        return current_sl < new_sl < current_price
    return current_price < new_sl < current_sl


def is_meaningful_change(current_sl: float, new_sl: float, momentum: bool = False) -> bool:
    """True when the relative move is large enough to be worth an order."""
    threshold = MIN_TRAIL_CHANGE_MOMENTUM if momentum else MIN_TRAIL_CHANGE
    change = abs(new_sl - current_sl) / current_sl if current_sl != 0 else 0
    return change > threshold


def has_safe_gap(side: str, new_sl: float, current_price: float) -> bool:
    """The new stop must not sit on top of the live price."""
    _check_side(side)
    if side == "long":
        return new_sl < current_price * (1 - MIN_TRAIL_GAP)
    return new_sl > current_price * (1 + MIN_TRAIL_GAP)


def clamp_to_correct_side(side: str, sl_price: float, current_price: float) -> float:
    """Pull a stop that is on the wrong side of the market back to just
    inside it.

    Used when the old stop is about to be cancelled and replaced, so the
    order cannot simply be rejected: a stop on the wrong side would be
    registered with the wrong trigger direction (or rejected), and the
    position would end up with no stop. Long: ``sl >= price`` becomes
    ``price * 0.998``. Short: ``sl <= price`` becomes ``price * 1.002``.
    """
    _check_side(side)
    if side == "long" and sl_price >= current_price:
        return current_price * (1 - WRONG_SIDE_CLAMP)
    if side == "short" and sl_price <= current_price:
        return current_price * (1 + WRONG_SIDE_CLAMP)
    return sl_price


def post_tp_stop(
    side: str,
    entry_price: float,
    targets: list,
    tp_index: int,
    current_sl: float,
    current_price: float,
    *,
    hold_current: bool = False,
) -> float:
    """Where the stop goes after take-profit number ``tp_index`` (0-based) filled.

    * first target (index 0): break-even with the post-TP1 buffer
    * later targets: the previous target price
    * ``hold_current=True`` (caller-decided exception, e.g. targets too
      close together): keep the current stop

    The result is ratcheted against ``current_sl`` (never loosens) and then
    clamped to the correct side of ``current_price``. Round it with the
    exchange's price precision before using it.
    """
    _check_side(side)
    if tp_index == 0:
        base = breakeven_target(side, entry_price, POST_TP1_BREAKEVEN_BUFFER)
    elif hold_current:
        base = current_sl
    else:
        base = targets[tp_index - 1]
    final = ratchet(side, current_sl, base)
    # ``ratchet`` keeps ``current_sl`` on ties, which equals max()/min().
    return clamp_to_correct_side(side, final, current_price)


def below_exchange_minimum(quantity: float, min_quantity: Optional[float]) -> bool:
    """True when the remaining size is smaller than the exchange minimum.

    In that case no resized stop can be registered. My live bot
    force-closed the whole position instead of entering the dangerous
    state "old stop cancelled, new stop impossible". A missing or zero
    minimum disables the check.
    """
    return bool(min_quantity) and min_quantity > 0 and quantity < min_quantity
