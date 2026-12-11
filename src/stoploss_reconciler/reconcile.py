"""Stop-loss reconciliation: trust the exchange, not the bot's memory.

After every attempt to move a stop (successful or not), look at the stop
orders that really exist on the exchange and repair the difference:

* no stop at all  -> the position is naked: place an emergency stop now
* exactly one     -> healthy: just re-sync the stored order id
* more than one   -> duplicate stops (risk of an accidental reverse
                     position): keep exactly one

Two exchange layouts are supported because the logic differs:

``ProtectionLayout.UNIFIED``
    One list of active stop orders.

``ProtectionLayout.SPLIT``  (the layout used on Toobit)
    The stop attached to the entry order ("attached") and independent
    managed stop orders ("triggers") live in two separate lists. A
    position protected only by an attached stop is NOT naked; it just has
    no managed trigger yet. Reading only one of the two lists produced
    false "unprotected" alarms and duplicate emergency stops in my
    live bot, which is why the layouts are handled separately.
"""
from __future__ import annotations

import asyncio
import logging
from enum import Enum
from typing import Any, Dict, Optional

from .orders import get_order_id
from .protocols import NullNotifier, Notifier, safe_notify

log = logging.getLogger("stoploss_reconciler")


class ProtectionLayout(str, Enum):
    UNIFIED = "unified"
    SPLIT = "split"


class Outcome(str, Enum):
    """What the reconciler did. Informational; my live bot's version returned None."""

    NOTHING_TO_PROTECT = "nothing_to_protect"
    FETCH_ERROR = "fetch_error"
    SYNCED = "synced"                              # exactly one stop, id synced
    KEPT_ONE_OF_MANY = "kept_one_of_many"          # split layout, extra triggers removed
    MANAGED_TRIGGER_PLACED = "managed_trigger_placed"    # attached stop existed
    MANAGED_TRIGGER_FAILED = "managed_trigger_failed"
    EMERGENCY_PLACED = "emergency_placed"
    EMERGENCY_FAILED = "emergency_failed"
    DUPLICATES_REPLACED = "duplicates_replaced"
    DUPLICATES_REPLACE_FAILED = "duplicates_replace_failed"


async def verify_and_sync_stop_loss(
    client: Any,
    symbol: str,
    side: str,
    remaining_qty: float,
    target_sl_price: float,
    trade: Dict[str, Any],
    *,
    layout: ProtectionLayout,
    notifier: Optional[Notifier] = None,
    settle_seconds: float = 1.0,
) -> Outcome:
    """Reconcile the stop orders of one position with the exchange.

    ``trade`` is the bot's own record; the keys ``stop_order_id`` and
    ``current_stop_loss`` are updated in place when a stop is (re)placed.
    ``target_sl_price`` is the stop the bot wants to have. ``settle_seconds``
    is the pause between clearing duplicates and placing the replacement
    (the exchange needs a moment to release the cancelled orders).
    """
    notifier = notifier or NullNotifier()
    if remaining_qty <= 0:
        return Outcome.NOTHING_TO_PROTECT
    if ProtectionLayout(layout) is ProtectionLayout.SPLIT:
        return await _reconcile_split(client, symbol, side, remaining_qty, target_sl_price, trade, notifier)
    return await _reconcile_unified(
        client, symbol, side, remaining_qty, target_sl_price, trade, notifier, settle_seconds
    )


async def _alert_fetch_error(notifier: Notifier, symbol: str, exc: Exception) -> None:
    log.warning("stop reconciliation skipped for %s (fetch error): %s", symbol, exc)
    await safe_notify(
        notifier,
        category=f"sl_reconciliation_{symbol}",
        message=f"Could not check the active stop-loss of `{symbol}` on the exchange (fetch error).\nError: `{exc}`",
    )


async def _place_stop(
    client: Any, symbol: str, side: str, qty: float, price: float, trade: Dict[str, Any], reason: str
) -> bool:
    """Place a stop and record it on the trade. Never raises."""
    try:
        new_order = await client.create_stop_loss_order(symbol, side, qty, price)
        if new_order and get_order_id(new_order):
            trade["stop_order_id"] = get_order_id(new_order)
            trade["current_stop_loss"] = price
            log.info("reconciliation: stop placed for %s (%s)", symbol, reason)
            return True
    except Exception as exc:
        log.error("reconciliation: stop placement error for %s (%s): %s", symbol, reason, exc)
    return False


# ----------------------------------------------------------------------------
# SPLIT layout (Toobit): attached stop and managed triggers are separate lists
# ----------------------------------------------------------------------------
async def _reconcile_split(client, symbol, side, qty, target_sl_price, trade, notifier) -> Outcome:
    try:
        prot = await client.get_protective_orders(symbol)
    except Exception as exc:
        await _alert_fetch_error(notifier, symbol, exc)
        return Outcome.FETCH_ERROR

    triggers = prot.get("triggers", [])
    attached = prot.get("attached", [])

    if len(triggers) > 1:
        # Several managed triggers: keep exactly one. Prefer the one the bot
        # is tracking; otherwise keep the tightest (highest stop for a long,
        # lowest for a short).
        tracked = str(trade.get("stop_order_id") or "")
        ids = [str(t.get("orderId")) for t in triggers]
        if tracked in ids:
            keep_id = tracked
        else:
            pick = max if side == "long" else min
            keep_id = str(pick(triggers, key=lambda t: float(t.get("stopPrice") or 0)).get("orderId"))
        try:
            removed = await client.cancel_stop_triggers_except(symbol, keep_id)
        except Exception as exc:
            # Do not let this propagate: a library should not crash the caller's
            # loop over it. Several triggers may still be live.
            log.error("reconciliation: trigger cleanup error for %s: %s", symbol, exc)
            await safe_notify(
                notifier,
                category=f"sl_duplicate_cleanup_failed_{symbol}",
                message=f"Duplicate trigger cleanup on `{symbol}` raised an error; {len(triggers)} stops may still be live.\nError: `{exc}`",
            )
            return Outcome.DUPLICATES_REPLACE_FAILED
        trade["stop_order_id"] = keep_id
        log.warning("reconciliation: %s had %d triggers; kept %s, removed %s", symbol, len(triggers), keep_id, removed)
        return Outcome.KEPT_ONE_OF_MANY

    if len(triggers) == 1:
        live_id = str(triggers[0].get("orderId"))
        if str(trade.get("stop_order_id")) != live_id:
            log.info("reconciliation: syncing stop_order_id for %s to live id %s", symbol, live_id)
            trade["stop_order_id"] = live_id
        return Outcome.SYNCED

    # No managed trigger.
    if attached:
        # Protected by the attached stop: not an emergency, the managed
        # trigger for the target price just has not been placed.
        ok = await _place_stop(client, symbol, side, qty, target_sl_price, trade,
                               "no managed trigger, attached stop still protects")
        return Outcome.MANAGED_TRIGGER_PLACED if ok else Outcome.MANAGED_TRIGGER_FAILED

    # Neither a trigger nor an attached stop: the position is naked.
    log.error("reconciliation: %s has NO stop of any kind, placing emergency stop", symbol)
    if await _place_stop(client, symbol, side, qty, target_sl_price, trade, "EMERGENCY"):
        await safe_notify(
            notifier,
            category=f"sl_unprotected_{symbol}",
            message=f"Position `{symbol}` was found with no stop at all. Emergency stop placed at `{target_sl_price}`.",
        )
        return Outcome.EMERGENCY_PLACED
    await safe_notify(
        notifier,
        category=f"sl_emergency_failed_{symbol}",
        message=f"URGENT: placing the emergency stop on `{symbol}` failed. The position has NO stop right now.",
    )
    return Outcome.EMERGENCY_FAILED


# ----------------------------------------------------------------------------
# UNIFIED layout: one list of active stop orders
# ----------------------------------------------------------------------------
async def _reconcile_unified(client, symbol, side, qty, target_sl_price, trade, notifier, settle_seconds) -> Outcome:
    try:
        active_stops = await client.get_active_stop_orders(symbol)
    except Exception as exc:
        await _alert_fetch_error(notifier, symbol, exc)
        return Outcome.FETCH_ERROR

    count = len(active_stops)

    if count == 1:
        live_id = active_stops[0].get("stop_id") or active_stops[0].get("id")
        if live_id and str(trade.get("stop_order_id")) != str(live_id):
            log.info("reconciliation: syncing stop_order_id for %s to live id %s", symbol, live_id)
            trade["stop_order_id"] = live_id
        return Outcome.SYNCED

    if count == 0:
        log.error("reconciliation: %s has NO active stop order, placing emergency stop", symbol)
        if await _place_stop(client, symbol, side, qty, target_sl_price, trade, "EMERGENCY"):
            await safe_notify(
                notifier,
                category=f"sl_unprotected_{symbol}",
                message=f"Position `{symbol}` had no active stop-loss. Emergency stop placed at `{target_sl_price}`.",
            )
            return Outcome.EMERGENCY_PLACED
        await safe_notify(
            notifier,
            category=f"sl_emergency_failed_{symbol}",
            message=f"URGENT: the emergency stop on `{symbol}` could not be placed. The position has NO stop right now.",
        )
        return Outcome.EMERGENCY_FAILED

    # count > 1: duplicates. Clear them all, then place exactly one.
    log.error("reconciliation: %s has %d DUPLICATE stop orders, cleaning up", symbol, count)
    try:
        await client.cleanup_stop_orders(symbol)
        await asyncio.sleep(settle_seconds)
    except Exception as exc:
        log.error("reconciliation: duplicate cleanup error for %s: %s", symbol, exc)
        await safe_notify(
            notifier,
            category=f"sl_duplicate_cleanup_failed_{symbol}",
            message=f"Duplicate stop cleanup on `{symbol}` raised an error; {count} stops may still be live.\nError: `{exc}`",
        )
        return Outcome.DUPLICATES_REPLACE_FAILED

    if await _place_stop(client, symbol, side, qty, target_sl_price, trade, "after duplicate cleanup"):
        await safe_notify(
            notifier,
            category=f"sl_duplicate_{symbol}",
            message=f"Bug: {count} simultaneous stop-losses were found on `{symbol}` and cleaned up. Final stop: `{target_sl_price}`.",
        )
        return Outcome.DUPLICATES_REPLACED
    await safe_notify(
        notifier,
        category=f"sl_replace_failed_{symbol}",
        message=f"URGENT: after clearing the duplicate stops on `{symbol}`, placing the new stop failed. The position has NO stop right now.",
    )
    return Outcome.DUPLICATES_REPLACE_FAILED
