"""The stop replacement protocol: cancel the old stop, then place the new one.

Order matters on the venue this was built for. When the position size has
just been reduced (a partial take-profit), the exchange still counts the
old, larger stop against the position, and a new stop registered first is
rejected as over-size. So the protocol is cancel first, wait for the
exchange to release the order, then place.

The price of that ordering is a short window with no stop. It is covered
by (a) one retry for the placement and (b) running
:func:`stoploss_reconciler.reconcile.verify_and_sync_stop_loss` right after,
which places an emergency stop if the position was left naked.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

from .orders import get_order_id
from .protocols import NullNotifier, Notifier, safe_notify

log = logging.getLogger("stoploss_reconciler")

# Pauses from my live bot, per call site.
SETTLE_AFTER_PARTIAL_TP = 1.0   # size reduced: give the exchange core time
SETTLE_AFTER_TRAIL = 0.5        # break-even / trailing moves
RETRY_DELAY = 1.5               # wait before the single placement retry


@dataclass
class ReplaceResult:
    placed: bool
    order_id: Optional[str] = None
    attempts: int = 0
    cancelled_old: bool = False


async def replace_stop(
    client: Any,
    trade: Dict[str, Any],
    symbol: str,
    side: str,
    quantity: float,
    new_stop_price: float,
    *,
    settle_seconds: float = SETTLE_AFTER_PARTIAL_TP,
    retry_delay: Optional[float] = RETRY_DELAY,
    notifier: Optional[Notifier] = None,
) -> ReplaceResult:
    """Replace the managed stop of ``trade`` with one at ``new_stop_price``.

    Sequence:

    1. cancel ``trade["stop_order_id"]`` if there is one; only after a
       successful cancel wait ``settle_seconds`` (a failed cancel is logged
       and the placement is still attempted)
    2. place the new stop
    3. if the client returned no order (``None`` / no id) and
       ``retry_delay`` is not ``None``: wait and try once more
    4. if both attempts fail, alert: the position may have no stop

    On success ``trade["current_stop_loss"]`` and ``trade["stop_order_id"]``
    are updated. An exception raised by the client is logged and treated as
    a failed placement WITHOUT a retry (as in my live bot; the follow-up
    is left to the reconciler).

    For break-even / trailing moves use ``settle_seconds=SETTLE_AFTER_TRAIL``
    and ``retry_delay=None``.
    """
    notifier = notifier or NullNotifier()
    result = ReplaceResult(placed=False)

    old_id = trade.get("stop_order_id")
    if old_id:
        try:
            await client.cancel_order(old_id, symbol)
            result.cancelled_old = True
            log.info("old stop %s removed before placing the new one", old_id)
            await asyncio.sleep(settle_seconds)
        except Exception as exc:
            log.warning("failed to cancel old stop %s: %s", old_id, exc)

    try:
        result.attempts = 1
        new_order = await client.create_stop_loss_order(symbol, side, quantity, new_stop_price)
        if new_order and get_order_id(new_order):
            _record(trade, new_order, new_stop_price, result)
            return result

        if retry_delay is not None:
            log.warning("new stop for %s was not created, retrying once", symbol)
            await asyncio.sleep(retry_delay)
            result.attempts = 2
            retry_order = await client.create_stop_loss_order(symbol, side, quantity, new_stop_price)
            if retry_order and get_order_id(retry_order):
                _record(trade, retry_order, new_stop_price, result)
                return result
    except Exception as exc:
        log.error("critical stop replacement error for %s: %s", symbol, exc)

    log.error("%s may be WITHOUT a stop-loss after the replacement attempt", symbol)
    await safe_notify(
        notifier,
        category=f"sl_missing_after_replace_{symbol}",
        message=f"URGENT: replacing the stop on `{symbol}` failed ({result.attempts} attempt(s)). The position may have NO stop right now.",
    )
    return result


def _record(trade: Dict[str, Any], order: Any, price: float, result: ReplaceResult) -> None:
    trade["current_stop_loss"] = price
    trade["stop_order_id"] = get_order_id(order)
    result.placed = True
    result.order_id = trade["stop_order_id"]
