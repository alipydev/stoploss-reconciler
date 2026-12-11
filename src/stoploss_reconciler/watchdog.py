"""Position watchdog: reconcile the bot's memory with the exchange.

Run :meth:`PositionWatchdog.run_once` on a timer (my live bot ran it every
few seconds next to a faster management loop). Each pass:

A. ADOPT ORPHANS
   A position that exists on the exchange but not in the bot's memory is
   adopted: every open order on that symbol is cancelled ("scorched earth":
   an unknown stop is worse than none), then a single emergency stop 1 %
   from the entry is placed.

B. DETECT CLOSED POSITIONS (without trusting a single reading)
   * the exchange answering "no such position" is NOT believed at once:
     the symbol goes on a watch list and only after a grace period
     (default 180 s) of continuous "closed" readings is the trade
     finalised. One good reading in between cancels the countdown.
   * a position that is only a sliver of what the bot expects (dust, below
     5 %) is treated as closed and swept with ``close_position_safe``.
   * a position in the opposite direction is ignored.
   * when the exchange cannot be read (timeout, ``None``) the whole pass
     is skipped; "I could not look" never means "it is closed".

Finalising order is deliberate: first clean the exchange and forget the
trade in memory, only then report. A slow or failing notification can then
never cause the same trade to be processed twice.

Per-symbol locks (:class:`TradeLocks`) are shared with the host's fast
management loop so the two never edit the same trade at the same time.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from .orders import cancel_leftover_stops, get_order_id
from .protocols import NullNotifier, Notifier, safe_notify

log = logging.getLogger("stoploss_reconciler")

_OPEN, _DUST, _ABSENT = "open", "dust", "absent"


@dataclass
class WatchdogConfig:
    # ROI = price move % * leverage. My live bot used its configured
    # leverage cap here, not each trade's real leverage, so ROI is approximate.
    leverage: float = 10.0
    fetch_timeout: float = 15.0       # seconds to wait for the positions call
    grace_seconds: float = 180.0      # continuous "closed" readings before believing it
    dust_ratio: float = 0.05          # actual/expected below this == dust == closed
    orphan_stop_pct: float = 0.01     # emergency stop distance for adopted orphans
    win_roi_floor_pct: float = -1.5   # ROI >= this counts as break-even/win (fees)
    settle_seconds: float = 1.0       # pause after cancels/sweeps so the exchange catches up
    # Opt-in (default off, as in my live bot): after a confirmed close, also
    # cancel trade["stop_order_id"] and trade["attached_sl_order_id"] by id.
    cancel_known_stops_on_close: bool = False


@dataclass
class CloseResult:
    symbol: str
    side: str
    entry_price: float
    exit_price: float
    exit_price_source: str            # "exchange" (real last fill) or "fallback_stop"
    roi_pct: float                    # leveraged, approximate
    pnl_usdt: float
    is_win: bool                      # roi_pct >= win_roi_floor_pct


def compute_close_result(
    trade: Dict[str, Any],
    exit_price: float,
    leverage: float,
    *,
    source: str = "exchange",
    win_roi_floor_pct: float = -1.5,
) -> CloseResult:
    """Pure maths for a closed trade (same formulas as my live bot)."""
    entry = trade["entry_price"]
    side = trade["side"]
    raw_move_pct = ((exit_price - entry) / entry) * 100
    if side == "short":
        raw_move_pct = -raw_move_pct
    roi_pct = raw_move_pct * leverage

    qty = trade.get("remaining_quantity", trade.get("quantity", 0.0))
    pnl = (exit_price - entry) * qty if side == "long" else (entry - exit_price) * qty
    return CloseResult(
        symbol=trade.get("symbol", ""),
        side=side,
        entry_price=entry,
        exit_price=exit_price,
        exit_price_source=source,
        roi_pct=roi_pct,
        pnl_usdt=pnl,
        is_win=roi_pct >= win_roi_floor_pct,
    )


class TradeLocks:
    """One asyncio lock per symbol, created on first use."""

    def __init__(self) -> None:
        self._locks: Dict[str, asyncio.Lock] = {}

    def get(self, symbol: str) -> asyncio.Lock:
        if symbol not in self._locks:
            self._locks[symbol] = asyncio.Lock()
        return self._locks[symbol]


Hook = Callable[..., Union[None, Awaitable[None]]]


async def _call(hook: Optional[Hook], *args: Any) -> None:
    if hook is None:
        return
    result = hook(*args)
    if inspect.isawaitable(result):
        await result


class PositionWatchdog:
    """See the module docstring.

    ``trade_cache`` maps symbol -> trade dict and is mutated in place
    (adopted orphans are added, confirmed-closed trades are removed). A
    trade dict needs at least ``side``, ``entry_price`` and
    ``remaining_quantity``; ``current_stop_loss`` is used as the exit-price
    fallback.

    Hooks (sync or async, all optional):

    ``persist()``
        called after the cache changed, so the host can save it. It runs
        while the symbol lock is held: do not take that same lock in it.
    ``on_closed(trade, result)``
        called once per confirmed-closed trade AFTER it was removed from
        the cache, persisted, and the symbol lock released. Do statistics,
        archiving and messaging here (slow I/O and taking the lock are
        both fine). Exceptions raised by the hook are logged and swallowed.
    """

    def __init__(
        self,
        client: Any,
        trade_cache: Dict[str, Dict[str, Any]],
        *,
        config: Optional[WatchdogConfig] = None,
        locks: Optional[TradeLocks] = None,
        persist: Optional[Hook] = None,
        on_closed: Optional[Hook] = None,
        notifier: Optional[Notifier] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client = client
        self.trade_cache = trade_cache
        self.config = config or WatchdogConfig()
        self.locks = locks or TradeLocks()
        self.persist = persist
        self.on_closed = on_closed
        self.notifier = notifier or NullNotifier()
        self.clock = clock
        # symbol -> time the exchange first reported it closed
        self.pending_removal: Dict[str, float] = {}

    # ------------------------------------------------------------------
    async def run_once(self) -> None:
        try:
            real_positions = await asyncio.wait_for(
                self.client.fetch_all_positions(), timeout=self.config.fetch_timeout
            )
        except asyncio.TimeoutError:
            log.warning("watchdog: timeout fetching positions, skipping this pass")
            return
        except Exception as exc:
            log.error("watchdog: fetching positions failed (%s), skipping this pass", exc)
            return

        if real_positions is None:
            # Exchange down or settling funding: not the same as "no positions".
            log.warning("watchdog: positions API returned None, skipping this pass")
            return

        # Snapshot BEFORE adopting, so a just-adopted orphan is not judged
        # in the same pass.
        cached_symbols = list(self.trade_cache.keys())

        # A countdown only makes sense for a trade that is still tracked. If the
        # host closed it meanwhile, a stale timestamp would make a LATER trade
        # on the same symbol skip its grace period.
        for stale in [s for s in self.pending_removal if s not in self.trade_cache]:
            del self.pending_removal[stale]

        for pos in real_positions:
            if pos["symbol"] not in self.trade_cache and float(pos["size"]) > 0:
                await self._guarded(pos["symbol"], self._adopt_orphan, pos)

        for sym in cached_symbols:
            closed = await self._guarded(sym, self._check_symbol, sym, real_positions)
            if closed is not None:
                # Reported only AFTER the symbol lock was released, so a hook
                # may safely take that lock or do slow network I/O.
                try:
                    await _call(self.on_closed, *closed)
                except Exception as exc:
                    log.warning("watchdog: on_closed hook failed for %s: %s", sym, exc)

    async def _guarded(self, symbol: str, fn: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """One symbol failing must not stop the others."""
        try:
            return await fn(*args)
        except Exception:
            log.exception("watchdog: unexpected error while handling %s", symbol)
            return None

    # ------------------------------------------------------------------
    # A. orphans
    # ------------------------------------------------------------------
    def _round_stop_price(self, symbol: str, price: float) -> float:
        """Round ``price`` to the exchange's price precision, when possible.

        Uses the optional ``price_to_precision`` helper of the client. Without
        it (or if it fails) the raw price is returned and the adapter's
        ``create_stop_loss_order`` must do the rounding itself.
        """
        round_fn = getattr(self.client, "price_to_precision", None)
        if round_fn is None:
            return price
        try:
            rounded = float(round_fn(symbol, price))
        except Exception as exc:
            log.warning("watchdog: price rounding failed for %s (%s), using the raw price", symbol, exc)
            return price
        return rounded if rounded > 0 else price

    async def _adopt_orphan(self, pos: Dict[str, Any]) -> None:
        symbol = pos["symbol"]
        async with self.locks.get(symbol):
            if symbol in self.trade_cache:
                return
            log.warning("watchdog: found orphan position for %s", symbol)
            entry_price = float(pos["entry_price"])
            size = float(pos["size"])
            side = pos["side"]
            pct = self.config.orphan_stop_pct
            orphan_sl = entry_price * (1 - pct) if side == "long" else entry_price * (1 + pct)
            orphan_sl = self._round_stop_price(symbol, orphan_sl)

            self.trade_cache[symbol] = {
                "symbol": symbol, "side": side, "entry_price": entry_price,
                "stop_loss": orphan_sl, "current_stop_loss": orphan_sl,
                "targets": [], "quantity": size, "remaining_quantity": size,
                "stop_order_id": None, "tp_level": 0, "mode": "ORPHAN_RECOVERY",
                "strategy": "MANUAL/RECOVERED", "confidence_score": 50,
                "management_state": {"breakeven_triggered": False},
            }

            # Scorched earth: remove every order on this symbol first, so the
            # only stop afterwards is the one placed below.
            try:
                for order in await self.client.fetch_open_orders(symbol) or []:
                    await self.client.cancel_order(get_order_id(order), symbol)
                cancel_hidden = getattr(self.client, "cancel_hidden_stops", None)
                if cancel_hidden is not None:
                    await cancel_hidden(symbol)
                await asyncio.sleep(self.config.settle_seconds)
            except Exception as exc:
                log.warning("watchdog: ghost-order cleanup error for %s: %s", symbol, exc)

            placed = False
            try:
                order = await self.client.create_stop_loss_order(symbol, side, size, orphan_sl)
                placed = bool(order and get_order_id(order))
            except Exception as exc:
                log.error("watchdog: emergency stop for orphan %s raised: %s", symbol, exc)
            if not placed:
                await safe_notify(
                    self.notifier,
                    category=f"sl_emergency_failed_{symbol}",
                    message=f"URGENT: the emergency stop for adopted orphan `{symbol}` could not be placed.",
                )

            await _call(self.persist)

    # ------------------------------------------------------------------
    # B. closed positions
    # ------------------------------------------------------------------
    def _classify(self, symbol: str, trade: Dict[str, Any], positions: List[Dict[str, Any]]) -> str:
        for p in positions:
            if p["symbol"] == symbol and float(p["size"]) > 0 and p["side"] == trade["side"]:
                actual = float(p["size"])
                expected = trade.get("remaining_quantity", 0.0)
                if expected > 0 and (actual / expected) < self.config.dust_ratio:
                    log.info("watchdog: dust for %s: %s left of %s, treating as closed", symbol, actual, expected)
                    return _DUST
                return _OPEN
        return _ABSENT

    async def _check_symbol(
        self, symbol: str, positions: List[Dict[str, Any]]
    ) -> Optional[Tuple[Dict[str, Any], CloseResult]]:
        """Returns ``(trade, result)`` when the trade was just finalised."""
        async with self.locks.get(symbol):
            # The fast loop may have closed and removed it meanwhile.
            if symbol not in self.trade_cache:
                return None
            trade = self.trade_cache[symbol]
            state = self._classify(symbol, trade, positions)

            if state == _DUST:
                try:
                    await self.client.close_position_safe(symbol)
                    await asyncio.sleep(self.config.settle_seconds)
                except Exception as exc:
                    log.warning("watchdog: dust sweeper error for %s: %s", symbol, exc)

            if state == _OPEN:
                if symbol in self.pending_removal:
                    log.info("watchdog: false alarm, %s is still open", symbol)
                    del self.pending_removal[symbol]
                return

            now = self.clock()
            if symbol not in self.pending_removal:
                log.warning("watchdog: exchange says %s is closed, starting %ss grace period",
                            symbol, int(self.config.grace_seconds))
                self.pending_removal[symbol] = now
                return

            waited = now - self.pending_removal[symbol]
            if waited < self.config.grace_seconds:
                log.info("watchdog: grace period active for %s (%ss left)",
                         symbol, int(self.config.grace_seconds - waited))
                return

            log.warning("watchdog: grace period over, %s confirmed closed", symbol)
            del self.pending_removal[symbol]
            return await self._finalize(symbol, trade)

    async def _finalize(
        self, symbol: str, trade: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], CloseResult]:
        cfg = self.config
        entry = trade["entry_price"]

        # Prefer the real last fill; only fall back to the stop price when the
        # exchange cannot tell. Assuming "it closed at my stop" is how wrong
        # PnL gets booked for take-profits and manual closes.
        try:
            real_exit = await self.client.fetch_last_exit_price(symbol)
        except Exception as exc:
            log.warning("watchdog: could not fetch last exit price for %s: %s", symbol, exc)
            real_exit = None
        if real_exit is not None:
            exit_price, source = real_exit, "exchange"
        else:
            exit_price, source = trade.get("current_stop_loss", entry), "fallback_stop"

        result = compute_close_result(
            trade, exit_price, cfg.leverage, source=source, win_roi_floor_pct=cfg.win_roi_floor_pct
        )

        # 1. clean the exchange: cancel open orders, then sweep leftovers
        try:
            for order in await self.client.fetch_open_orders(symbol) or []:
                await self.client.cancel_order(get_order_id(order), symbol)
            await asyncio.sleep(cfg.settle_seconds)
            for leftover in await self.client.fetch_open_positions(symbol) or []:
                if leftover["side"] == trade["side"] and float(leftover["size"]) > 0:
                    log.info("watchdog: sweeping leftover %s on %s", leftover["size"], symbol)
                    await self.client.close_position_safe(symbol)
        except Exception as exc:
            log.warning("watchdog: exchange cleanup error for %s: %s", symbol, exc)

        # Opt-in extra: cancel the stop ids the bot knows about. On venues where
        # fetch_open_orders() does not list conditional orders, a stop that did
        # not fire can survive the close. Off by default: the watchdog in
        # my live bot did not do this (its fast loop did, after its own closes).
        if cfg.cancel_known_stops_on_close:
            await cancel_leftover_stops(self.client, symbol, trade)

        # 2. forget the trade and persist, BEFORE any reporting
        self.trade_cache.pop(symbol, None)
        try:
            await _call(self.persist)
        except Exception as exc:
            log.warning("watchdog: persist hook failed: %s", exc)
        log.info("watchdog: %s removed from memory", symbol)

        # 3. the caller reports it (``run_once``), after the symbol lock is released
        return trade, result
