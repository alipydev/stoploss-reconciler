"""Small order helpers shared by the other modules."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

log = logging.getLogger("stoploss_reconciler")


def get_order_id(order: Any) -> Optional[str]:
    """Extract an order id from whatever an adapter returned.

    Accepts a dict (``id`` / ``orderId`` / ``clientOrderId``, first truthy
    wins) or a bare ``str`` / ``int`` id. Returns ``None`` for anything
    else, which callers treat as "the order was not created".
    """
    if not isinstance(order, dict):
        if isinstance(order, (str, int)):
            return str(order)
        return None
    val = order.get("id") or order.get("orderId") or order.get("clientOrderId")
    return str(val) if val is not None else None


async def cancel_leftover_stops(client: Any, symbol: str, trade: Dict[str, Any]) -> List[str]:
    """Cancel the stop orders a closed trade may have left behind.

    Call this after the bot itself closes a position. Closing a position
    does not necessarily cancel conditional orders (see the contract notes
    in ``protocols``), so the managed stop (``stop_order_id``) and the
    entry-attached stop (``attached_sl_order_id``) are cancelled by id.
    Cancelling an order that is already gone is harmless because
    ``ExchangeClient.cancel_order`` must not raise for that case.

    Returns the ids that were cancelled without error.
    """
    cancelled: List[str] = []
    for stray_id in (trade.get("stop_order_id"), trade.get("attached_sl_order_id")):
        if not stray_id:
            continue
        try:
            await client.cancel_order(stray_id, symbol)
            cancelled.append(str(stray_id))
            log.info("leftover order cancelled for %s: %s", symbol, stray_id)
        except Exception as exc:  # keep going: the second id must still be tried
            log.warning("leftover order cleanup error (%s): %s", symbol, exc)
    return cancelled
