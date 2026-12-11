"""Interfaces the library needs from a host bot.

The library never imports an exchange SDK. Everything it needs from an
exchange goes through :class:`ExchangeClient`, and everything it wants to
tell a human goes through :class:`Notifier`.

Contract notes that matter in practice (they come from running a live bot
against Toobit and are not obvious from the method names):

* ``cancel_order`` must NOT raise when the order is already gone. The
  library cancels stale order ids defensively and relies on this.
* ``create_stop_loss_order`` returns the created order (a dict carrying one
  of ``id`` / ``orderId`` / ``clientOrderId``, or a bare id) or ``None``
  when the exchange refused it. It is expected to swallow ordinary
  rejections and return ``None`` instead of raising. It also rounds
  ``stop_price`` to the market's price precision itself.
* ``fetch_all_positions`` returns ``None`` (not an empty list) when the
  exchange is temporarily unavailable, for example during funding
  settlement. An empty list means "really no open positions".
* ``fetch_all_positions`` lists only open positions (size > 0).
* ``close_position_safe`` may not see conditional (STOP type) orders on
  some venues. That is why known stop ids should be cancelled explicitly
  after a close (see :func:`stoploss_reconciler.orders.cancel_leftover_stops`).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Protocol

# Position dicts exchanged with the client look like:
#   {"symbol": "BTC/USDT:USDT", "side": "long" | "short", "size": 0.01, "entry_price": 65000.0}
# The symbol format is whatever your adapter uses; it must be the same everywhere.
PositionDict = Dict[str, Any]


class ExchangeClient(Protocol):
    """Everything the library calls on an exchange adapter."""

    # --- positions and plain orders -------------------------------------
    async def fetch_all_positions(self) -> Optional[List[PositionDict]]: ...

    async def fetch_open_positions(self, symbol: str) -> List[PositionDict]: ...

    async def fetch_open_orders(self, symbol: str) -> List[Dict[str, Any]]: ...

    async def cancel_order(self, order_id: Any, symbol: str) -> Any: ...

    async def close_position_safe(self, symbol: str) -> Any: ...

    async def fetch_last_exit_price(self, symbol: str) -> Optional[float]: ...

    # --- stop-loss orders -----------------------------------------------
    async def create_stop_loss_order(
        self, symbol: str, side: str, quantity: float, stop_price: float
    ) -> Any: ...

    # UNIFIED layout: one list of active stop orders.
    #   items carry "stop_id" or "id".
    async def get_active_stop_orders(self, symbol: str) -> List[Dict[str, Any]]: ...

    async def cleanup_stop_orders(self, symbol: str) -> Any: ...

    # SPLIT layout (the layout used on Toobit): two separate lists.
    #   returns {"triggers": [...], "attached": [...]}
    #   "triggers"  = independent managed stop orders (items carry
    #                 "orderId" and "stopPrice")
    #   "attached"  = the stop-loss attached to the entry order
    async def get_protective_orders(self, symbol: str) -> Dict[str, List[Dict[str, Any]]]: ...

    async def cancel_stop_triggers_except(self, symbol: str, keep_order_id: str) -> Any: ...

    # --- optional --------------------------------------------------------
    # async def cancel_hidden_stops(self, symbol: str) -> Any
    #     Cancels stop orders that fetch_open_orders() does not list.
    #     Called (if present) while adopting an orphan position.
    #
    # def price_to_precision(self, symbol: str, price: float) -> float
    # def min_order_amount(self, symbol: str) -> float
    #     Exchange price rounding and minimum order size. Used by callers
    #     of the guards; the live bot read both from ccxt market data. The
    #     watchdog also uses price_to_precision for its orphan stop.


class Notifier(Protocol):
    """Where alerts go. Implement this with Telegram, Slack, email, logs..."""

    async def notify_error(self, category: str, message: str) -> None: ...


class NullNotifier:
    """Default notifier: drops everything (the log still records it)."""

    async def notify_error(self, category: str, message: str) -> None:
        return None


async def safe_notify(notifier: Notifier, category: str, message: str) -> None:
    """Send an alert without ever raising.

    A broken alert channel (network down, bad token) must not break the
    protection logic that is trying to report a problem, nor skip the
    steps that come after the alert.
    """
    try:
        await notifier.notify_error(category, message)
    except Exception as exc:
        logging.getLogger("stoploss_reconciler").error(
            "notifier failed for %s: %s", category, exc
        )
