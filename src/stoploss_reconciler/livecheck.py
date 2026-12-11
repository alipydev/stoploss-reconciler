"""Verify the library against YOUR real exchange adapter.

Two levels, from safe to real:

1. DRY RUN (default). Reads positions and stop orders from the real
   account through a wrapper that blocks every write, then shows what the
   reconciler and the watchdog WOULD do. No order is placed or cancelled.

2. LIVE (opt-in). Runs the reconciler against ONE tiny position you opened
   yourself: places a stop far from the market, replaces it, creates a
   duplicate on purpose and checks that it is healed, then cancels
   everything it created. Needs ``--live``, the symbol, the current price
   and the exact confirmation phrase.

Usage::

    python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client
    python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client \\
        --live --symbol "BTC/USDT:USDT" --price 65000 --confirm "PLACE REAL ORDERS"

``--client`` is ``module:callable``; the callable returns an object that
implements :class:`stoploss_reconciler.protocols.ExchangeClient` (it may be
async). The report is printed and, with ``--report FILE``, saved. It holds no
keys or account ids; read it before you publish it anywhere.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import importlib
import inspect
import logging
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .dryrun import DryRunClient
from .reconcile import Outcome, ProtectionLayout, verify_and_sync_stop_loss
from .stop_update import replace_stop
from .watchdog import PositionWatchdog, WatchdogConfig

CONFIRM_PHRASE = "PLACE REAL ORDERS"


class _Recorder:
    def __init__(self) -> None:
        self.alerts: List[Tuple[str, str]] = []

    async def notify_error(self, category: str, message: str) -> None:
        self.alerts.append((category, message))


class Report:
    def __init__(self) -> None:
        self.lines: List[Tuple[str, str]] = []

    def add(self, status: str, text: str) -> None:
        self.lines.append((status, text))

    @property
    def failed(self) -> bool:
        return any(s == "FAIL" for s, _ in self.lines)

    def render(self, title: str) -> str:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        head = [f"{title}", f"stoploss-reconciler {__version__} | {stamp}", ""]
        body = [f"[{s:<5}] {t}" for s, t in self.lines]
        tail = ["", "RESULT: " + ("FAIL" if self.failed else "PASS")]
        return "\n".join(head + body + tail)


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
async def _read_stops(client: Any, layout: ProtectionLayout, symbol: str):
    """Return (managed_stops, attached_stops)."""
    if layout is ProtectionLayout.SPLIT:
        prot = await client.get_protective_orders(symbol)
        return list(prot.get("triggers", [])), list(prot.get("attached", []))
    return list(await client.get_active_stop_orders(symbol)), []


def _stop_id(item: Dict[str, Any]) -> str:
    return str(item.get("orderId") or item.get("stop_id") or item.get("id"))


def _stop_price(item: Dict[str, Any]) -> Optional[float]:
    value = item.get("stopPrice")
    return float(value) if value not in (None, "") else None


def _round_price(client: Any, symbol: str, price: float) -> float:
    fn = getattr(client, "price_to_precision", None)
    if fn is not None:
        try:
            return float(fn(symbol, price))
        except Exception:
            pass
    return float(f"{price:.6g}")


def _close_enough(actual: Optional[float], wanted: float) -> bool:
    return actual is not None and abs(actual - wanted) / wanted < 1e-3


# ----------------------------------------------------------------------------
# level 1: dry run
# ----------------------------------------------------------------------------
async def run_dry(client: Any, layout: ProtectionLayout) -> Report:
    report = Report()
    dry = DryRunClient(client)
    notifier = _Recorder()

    positions = await dry.fetch_all_positions()
    if positions is None:
        report.add("FAIL", "fetch_all_positions returned None (exchange unavailable?). Nothing else can be checked.")
        return report
    report.add("PASS", f"fetch_all_positions returned {len(positions)} open position(s)")

    cache: Dict[str, Dict[str, Any]] = {}
    for pos in positions:
        sym, side = pos["symbol"], pos["side"]
        size, entry = float(pos["size"]), float(pos["entry_price"])
        triggers, attached = await _read_stops(dry, layout, sym)
        report.add("INFO", f"{sym} {side} size={size} entry={entry}: {len(triggers)} managed stop(s), {len(attached)} attached")

        target = entry * 0.99 if side == "long" else entry * 1.01
        before = len(dry.blocked)
        trade: Dict[str, Any] = {"stop_order_id": None, "current_stop_loss": None}
        outcome = await verify_and_sync_stop_loss(
            dry, sym, side, size, target, trade, layout=layout, notifier=notifier, settle_seconds=0
        )
        would = dry.blocked[before:]
        if would:
            report.add("WOULD", f"{sym}: the reconciler WOULD change orders: "
                                + ", ".join(f"{n}{a}" for n, a in would)
                                + f" [dry run: the call was blocked, so the outcome label '{outcome.value}' is not a real failure]")
        else:
            report.add("PASS", f"{sym}: reconciler outcome {outcome.value} (no change needed)")

        cache[sym] = {"symbol": sym, "side": side, "entry_price": entry,
                      "remaining_quantity": size, "current_stop_loss": target}

    # Feed the watchdog a cache that mirrors the account: every position must be
    # recognised as open. A mismatch here usually means symbol or side naming
    # differs between your adapter and your bot's own records.
    if cache:
        before = len(dry.blocked)
        watchdog = PositionWatchdog(dry, cache, config=WatchdogConfig(settle_seconds=0))
        await watchdog.run_once()
        if watchdog.pending_removal or len(dry.blocked) != before or len(cache) != len({p["symbol"] for p in positions}):
            report.add("FAIL", f"watchdog did not see the account as stable: pending={sorted(watchdog.pending_removal)}, "
                               f"blocked calls={dry.blocked[before:]}")
        else:
            report.add("PASS", "watchdog recognises all open positions as open (symbol and side formats agree)")
    return report


# ----------------------------------------------------------------------------
# level 2: live, tiny, opt-in
# ----------------------------------------------------------------------------
async def run_live(
    client: Any,
    layout: ProtectionLayout,
    symbol: str,
    price: float,
    settle: float = 2.0,
    close_position: bool = False,
) -> Report:
    report = Report()
    notifier = _Recorder()
    created_ids: List[str] = []

    async def pause() -> None:
        await asyncio.sleep(settle)

    positions = await client.fetch_open_positions(symbol)
    open_pos = [p for p in positions if float(p["size"]) > 0]
    if not open_pos:
        report.add("FAIL", f"no open position on {symbol}. Open a TINY position by hand first; this tool never opens one.")
        return report
    pos = open_pos[0]
    side, size, entry = pos["side"], float(pos["size"]), float(pos["entry_price"])
    report.add("INFO", f"using {symbol} {side} size={size} entry={entry}, layout={layout.value}")

    if abs(price / entry - 1) > 0.5:
        report.add("FAIL", f"--price {price} is more than 50% away from the entry {entry}: probably a typo. Nothing was placed.")
        return report

    managed, attached = await _read_stops(client, layout, symbol)
    if managed:
        report.add("FAIL", f"{len(managed)} managed stop(s) already exist on {symbol}. Cancel them first so the test is clean. Nothing was placed.")
        return report
    report.add("PASS", f"baseline clean: 0 managed stops, {len(attached)} attached")

    far = (0.95, 0.94, 0.93) if side == "long" else (1.05, 1.06, 1.07)
    stop1, stop2, stop3 = (_round_price(client, symbol, price * f) for f in far)
    report.add("INFO", f"test stops (far from the market on the safe side): {stop1}, {stop2}, {stop3}")
    trade: Dict[str, Any] = {"stop_order_id": None, "current_stop_loss": None}
    split = layout is ProtectionLayout.SPLIT

    async def check(label: str, want_price: Optional[float], want_count: int = 1) -> bool:
        managed_now, _ = await _read_stops(client, layout, symbol)
        for item in managed_now:
            sid = _stop_id(item)
            if sid not in created_ids:
                created_ids.append(sid)
        ok = len(managed_now) == want_count
        if ok and split and want_price is not None and want_count == 1:
            ok = _close_enough(_stop_price(managed_now[0]), want_price)
        shown = [(_stop_id(i), _stop_price(i)) for i in managed_now]
        report.add("PASS" if ok else "FAIL", f"{label}: {len(managed_now)} managed stop(s) {shown}")
        return ok

    try:
        # 1. a naked (or attached-only) position gets a managed stop
        outcome = await verify_and_sync_stop_loss(
            client, symbol, side, size, stop1, trade, layout=layout, notifier=notifier, settle_seconds=settle)
        wanted = {Outcome.EMERGENCY_PLACED, Outcome.MANAGED_TRIGGER_PLACED}
        report.add("PASS" if outcome in wanted else "FAIL", f"reconcile on a position without a managed stop -> {outcome.value}")
        await pause()
        if not await check("after reconcile", stop1):
            return report

        # 2. idempotence: a second look changes nothing
        outcome = await verify_and_sync_stop_loss(
            client, symbol, side, size, stop1, trade, layout=layout, notifier=notifier, settle_seconds=settle)
        report.add("PASS" if outcome is Outcome.SYNCED else "FAIL", f"second reconcile -> {outcome.value} (expected synced)")
        await pause()
        await check("after second reconcile", stop1)

        # 3. move the stop the way the bot does after a partial take-profit
        res = await replace_stop(client, trade, symbol, side, size, stop2,
                                 settle_seconds=settle, retry_delay=1.5, notifier=notifier)
        report.add("PASS" if res.placed else "FAIL", f"replace_stop placed={res.placed} attempts={res.attempts}")
        outcome = await verify_and_sync_stop_loss(
            client, symbol, side, size, stop2, trade, layout=layout, notifier=notifier, settle_seconds=settle)
        report.add("PASS" if outcome is Outcome.SYNCED else "FAIL", f"reconcile after replace -> {outcome.value} (expected synced)")
        await pause()
        await check("after replace", stop2)

        # 4. create a duplicate on purpose and make sure it is healed
        await client.create_stop_loss_order(symbol, side, size, stop3)
        await pause()
        managed_now, _ = await _read_stops(client, layout, symbol)
        for item in managed_now:
            if _stop_id(item) not in created_ids:
                created_ids.append(_stop_id(item))
        if len(managed_now) < 2:
            report.add("INFO", f"the exchange kept {len(managed_now)} managed stop(s) after a second create; duplicate healing was not exercised")
        else:
            report.add("INFO", f"duplicate created on purpose: {len(managed_now)} managed stops")
            outcome = await verify_and_sync_stop_loss(
                client, symbol, side, size, stop2, trade, layout=layout, notifier=notifier, settle_seconds=settle)
            healed = {Outcome.KEPT_ONE_OF_MANY, Outcome.DUPLICATES_REPLACED}
            report.add("PASS" if outcome in healed else "FAIL", f"reconcile on duplicates -> {outcome.value}")
            await pause()
            await check("after duplicate healing", None)
    finally:
        # 5. always clean up what this run created
        try:
            managed_now, _ = await _read_stops(client, layout, symbol)
            for item in managed_now:
                await client.cancel_order(_stop_id(item), symbol)
            await pause()
            managed_now, attached_now = await _read_stops(client, layout, symbol)
            ok = len(managed_now) == 0 and len(attached_now) == len(attached)
            report.add("PASS" if ok else "FAIL",
                       f"cleanup: {len(managed_now)} managed stop(s) left, attached unchanged={len(attached_now) == len(attached)}")
            if close_position:
                await client.close_position_safe(symbol)
                report.add("INFO", "close_position_safe called as requested")
            else:
                report.add("INFO", f"the test position on {symbol} is still open: close it yourself")
        except Exception as exc:
            report.add("FAIL", f"cleanup raised {type(exc).__name__}: {exc}. CHECK THE ACCOUNT BY HAND.")
        if notifier.alerts:
            report.add("INFO", "alerts raised during the run: " + ", ".join(sorted({c for c, _ in notifier.alerts})))
    return report


# ----------------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------------
def validate_live_args(args: argparse.Namespace) -> Optional[str]:
    """Return an error message when the live gate is not satisfied."""
    if not args.live:
        return None
    if args.confirm != CONFIRM_PHRASE:
        return f'--live needs --confirm "{CONFIRM_PHRASE}" (exactly). Nothing was done.'
    if not args.symbol or not args.price:
        return "--live needs --symbol and --price (the current market price). Nothing was done."
    if args.price <= 0:
        return "--price must be positive. Nothing was done."
    return None


def _load_client(spec: str) -> Any:
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise SystemExit("--client must look like package.module:callable")
    # A console-script entry point does not put the current directory on
    # sys.path (``python -m`` does), so a module in the working directory
    # would not be found.
    if "" not in sys.path:
        sys.path.insert(0, "")
    factory = getattr(importlib.import_module(module_name), attr)
    client = factory()
    return client


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stoploss_reconciler.livecheck", description=__doc__.split("\n\n")[0])
    p.add_argument("--client", required=True, help="module:callable returning your ExchangeClient")
    p.add_argument("--layout", choices=["split", "unified"], default="split")
    p.add_argument("--live", action="store_true", help="place real (tiny, far-from-market) orders")
    p.add_argument("--symbol")
    p.add_argument("--price", type=float, help="current market price of --symbol")
    p.add_argument("--confirm", default="")
    p.add_argument("--settle", type=float, default=2.0, help="seconds to wait after each exchange write")
    p.add_argument("--close", action="store_true", help="also close the test position at the end")
    p.add_argument("--report", help="write the report to this file")
    return p


async def _amain(args: argparse.Namespace) -> int:
    client = _load_client(args.client)
    if inspect.isawaitable(client):
        client = await client
    layout = ProtectionLayout(args.layout)
    if args.live:
        report = await run_live(client, layout, args.symbol, args.price, args.settle, args.close)
        title = f"LIVE CHECK on {args.symbol} ({layout.value} layout)"
    else:
        report = await run_dry(client, layout)
        title = f"DRY RUN ({layout.value} layout): nothing was placed or cancelled"
    text = report.render(title)
    print(text)
    if args.report:
        with open(args.report, "w", encoding="ascii", errors="replace") as fh:
            fh.write(text + "\n")
    return 1 if report.failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="  (library log) %(message)s")
    problem = validate_live_args(args)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
