"""In-memory exchange double used by the tests and the demo.

``FakeExchange`` is an illustration of the contract in ``protocols``, not a
model of any real venue's matching engine. It does reproduce two venue
quirks the library has to cope with:

* in the SPLIT layout, an attached stop is visible through
  ``fetch_open_orders`` while managed triggers are only visible through
  ``get_protective_orders`` / ``get_active_stop_orders``;
* ``close_position_safe`` removes the position and plain orders but does
  not remove conditional (trigger) orders, so they must be cancelled by id.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

from .reconcile import ProtectionLayout


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeExchange:
    def __init__(self, layout: ProtectionLayout = ProtectionLayout.SPLIT) -> None:
        self.layout = layout
        self.positions: List[Dict[str, Any]] = []
        # symbol -> [{"orderId", "stopPrice", "kind": "trigger" | "attached"}]
        self.stops: Dict[str, List[Dict[str, Any]]] = {}
        self.orders: Dict[str, List[Dict[str, Any]]] = {}   # plain limit orders
        self.calls: List[Tuple[str, tuple]] = []
        self.create_failures = 0          # next N create_stop_loss_order calls return None
        self.create_raises = False
        self.fail_stop_fetch = False
        self.positions_mode = "ok"        # "ok" | "none" | "timeout" | "error"
        self.last_exit_price: Optional[float] = None
        self.min_amount = 0.0
        self._seq = 0

    # --- helpers for scenarios ------------------------------------------
    def _next_id(self) -> str:
        self._seq += 1
        return f"o{self._seq}"

    def add_position(self, symbol: str, side: str, size: float, entry_price: float) -> None:
        self.positions.append({"symbol": symbol, "side": side, "size": size, "entry_price": entry_price})

    def add_stop(self, symbol: str, stop_price: float, kind: str = "trigger") -> str:
        oid = self._next_id()
        self.stops.setdefault(symbol, []).append({"orderId": oid, "stopPrice": stop_price, "kind": kind})
        return oid

    def add_order(self, symbol: str, price: float) -> str:
        oid = self._next_id()
        self.orders.setdefault(symbol, []).append({"id": oid, "price": price})
        return oid

    def stop_ids(self, symbol: str, kind: Optional[str] = None) -> List[str]:
        return [s["orderId"] for s in self.stops.get(symbol, []) if kind in (None, s["kind"])]

    def call_names(self) -> List[str]:
        return [name for name, _ in self.calls]

    def _log(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))

    # --- positions -------------------------------------------------------
    async def fetch_all_positions(self):
        self._log("fetch_all_positions")
        if self.positions_mode == "none":
            return None
        if self.positions_mode == "timeout":
            await asyncio.sleep(3600)
        if self.positions_mode == "error":
            raise ConnectionError("boom")
        return [dict(p) for p in self.positions]

    async def fetch_open_positions(self, symbol):
        self._log("fetch_open_positions", symbol)
        return [dict(p) for p in self.positions if p["symbol"] == symbol]

    async def close_position_safe(self, symbol):
        self._log("close_position_safe", symbol)
        self.positions = [p for p in self.positions if p["symbol"] != symbol]
        self.orders.pop(symbol, None)       # plain orders go, trigger orders stay

    async def fetch_last_exit_price(self, symbol):
        self._log("fetch_last_exit_price", symbol)
        return self.last_exit_price

    # --- orders ----------------------------------------------------------
    async def fetch_open_orders(self, symbol):
        self._log("fetch_open_orders", symbol)
        out = [dict(o) for o in self.orders.get(symbol, [])]
        for s in self.stops.get(symbol, []):
            if s["kind"] == "attached":
                out.append({"id": s["orderId"], "info": {"type": "STOP_PROFIT_LOSS"}})
        return out

    async def cancel_order(self, order_id, symbol):
        self._log("cancel_order", order_id, symbol)
        self.stops[symbol] = [s for s in self.stops.get(symbol, []) if s["orderId"] != str(order_id)]
        self.orders[symbol] = [o for o in self.orders.get(symbol, []) if o["id"] != str(order_id)]

    async def cancel_hidden_stops(self, symbol):
        self._log("cancel_hidden_stops", symbol)
        self.stops[symbol] = [s for s in self.stops.get(symbol, []) if s["kind"] != "trigger"]

    async def create_stop_loss_order(self, symbol, side, quantity, stop_price):
        self._log("create_stop_loss_order", symbol, side, quantity, stop_price)
        if self.create_raises:
            raise RuntimeError("exchange rejected")
        if self.create_failures > 0:
            self.create_failures -= 1
            return None
        oid = self.add_stop(symbol, stop_price, "trigger")
        return {"id": oid}

    # --- stop listings ---------------------------------------------------
    async def get_active_stop_orders(self, symbol):
        self._log("get_active_stop_orders", symbol)
        if self.fail_stop_fetch:
            raise ConnectionError("stop fetch failed")
        return [{"stop_id": s["orderId"], "price": s["stopPrice"]} for s in self.stops.get(symbol, [])]

    async def cleanup_stop_orders(self, symbol):
        self._log("cleanup_stop_orders", symbol)
        self.stops[symbol] = []

    async def get_protective_orders(self, symbol):
        self._log("get_protective_orders", symbol)
        if self.fail_stop_fetch:
            raise ConnectionError("stop fetch failed")
        rows = self.stops.get(symbol, [])
        return {
            "triggers": [dict(s) for s in rows if s["kind"] == "trigger"],
            "attached": [dict(s) for s in rows if s["kind"] == "attached"],
        }

    async def cancel_stop_triggers_except(self, symbol, keep_order_id):
        self._log("cancel_stop_triggers_except", symbol, keep_order_id)
        before = self.stops.get(symbol, [])
        keep = [s for s in before if s["kind"] != "trigger" or s["orderId"] == str(keep_order_id)]
        self.stops[symbol] = keep
        return len(before) - len(keep)

    # --- exchange metadata ----------------------------------------------
    def price_to_precision(self, symbol, price):
        return round(price, 2)

    def min_order_amount(self, symbol):
        return self.min_amount


class RecordingNotifier:
    """Collects alerts so tests can assert on them."""

    def __init__(self) -> None:
        self.alerts: List[Tuple[str, str]] = []

    async def notify_error(self, category: str, message: str) -> None:
        self.alerts.append((category, message))

    def categories(self) -> List[str]:
        return [c for c, _ in self.alerts]
