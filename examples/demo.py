"""Runnable walk-through using the in-memory exchange (no network, no keys).

    python examples/demo.py

Four situations a live futures bot eventually meets, and what the library
does about each one.
"""
import asyncio
import logging
import sys
from pathlib import Path

# Allow running from a fresh checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stoploss_reconciler import (  # noqa: E402
    Outcome,
    PositionWatchdog,
    ProtectionLayout,
    WatchdogConfig,
    replace_stop,
    verify_and_sync_stop_loss,
)
from stoploss_reconciler.testing import FakeClock, FakeExchange, RecordingNotifier  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="    log: %(message)s")


def title(text: str) -> None:
    print("\n" + "=" * 72 + f"\n{text}\n" + "=" * 72)


async def scenario_naked_position():
    title("1. A position with no stop at all (split layout)")
    ex, notifier, trade = FakeExchange(), RecordingNotifier(), {}
    ex.add_position("BTCUSDT", "long", 0.5, 100.0)
    outcome = await verify_and_sync_stop_loss(
        ex, "BTCUSDT", "long", 0.5, 95.0, trade,
        layout=ProtectionLayout.SPLIT, notifier=notifier, settle_seconds=0,
    )
    print(f"outcome            : {outcome.value}")
    print(f"stops on exchange  : {[(s['kind'], s['stopPrice']) for s in ex.stops['BTCUSDT']]}")
    print(f"alerts             : {notifier.categories()}")
    assert outcome is Outcome.EMERGENCY_PLACED


async def scenario_attached_only():
    title("2. Protected only by the entry-attached stop: NOT an emergency")
    ex, notifier, trade = FakeExchange(), RecordingNotifier(), {}
    ex.add_position("BTCUSDT", "long", 0.5, 100.0)
    ex.add_stop("BTCUSDT", 90.0, kind="attached")
    outcome = await verify_and_sync_stop_loss(
        ex, "BTCUSDT", "long", 0.5, 95.0, trade,
        layout=ProtectionLayout.SPLIT, notifier=notifier, settle_seconds=0,
    )
    print(f"outcome            : {outcome.value}")
    print(f"stops on exchange  : {[(s['kind'], s['stopPrice']) for s in ex.stops['BTCUSDT']]}")
    print(f"alerts             : {notifier.categories() or 'none (correctly quiet)'}")


async def scenario_move_stop_after_partial_tp():
    title("3. Partial take-profit: replace the stop, then verify the exchange")
    ex, notifier = FakeExchange(), RecordingNotifier()
    ex.add_position("BTCUSDT", "long", 0.5, 100.0)
    old = ex.add_stop("BTCUSDT", 95.0)
    trade = {"stop_order_id": old, "current_stop_loss": 95.0}
    ex.create_failures = 1          # the first placement is refused

    result = await replace_stop(
        ex, trade, "BTCUSDT", "long", 0.5, 100.2,
        settle_seconds=0, retry_delay=0, notifier=notifier,
    )
    print(f"replace_stop       : placed={result.placed} attempts={result.attempts}")
    outcome = await verify_and_sync_stop_loss(
        ex, "BTCUSDT", "long", 0.5, 100.2, trade,
        layout=ProtectionLayout.SPLIT, notifier=notifier, settle_seconds=0,
    )
    print(f"verify             : {outcome.value}")
    print(f"call order         : {[n for n in ex.call_names() if n in ('cancel_order', 'create_stop_loss_order')]}")
    print(f"stops on exchange  : {[(s['kind'], s['stopPrice']) for s in ex.stops['BTCUSDT']]}")


async def scenario_watchdog():
    title("4. Watchdog: an orphan is adopted, a vanished position is debounced")
    ex, clock, closed = FakeExchange(), FakeClock(), []
    cache = {"ETHUSDT": {"symbol": "ETHUSDT", "side": "long", "entry_price": 100.0,
                         "remaining_quantity": 1.0, "current_stop_loss": 95.0}}
    ex.add_position("SOLUSDT", "short", 10.0, 50.0)          # exists on the exchange only
    ex.last_exit_price = 104.0                               # ETH closed in profit

    wd = PositionWatchdog(
        ex, cache,
        config=WatchdogConfig(settle_seconds=0, leverage=10),
        on_closed=lambda trade, res: closed.append(res),
        clock=clock,
    )
    await wd.run_once()
    sol = cache["SOLUSDT"]
    print(f"pass 1: adopted SOLUSDT orphan, emergency stop at {sol['current_stop_loss']:.2f}; "
          f"ETHUSDT flagged closed, waiting (tracked: {sorted(cache)})")
    for seconds in (90, 89):
        clock.advance(seconds)
        await wd.run_once()
        print(f"+{seconds:>3}s  : ETHUSDT still tracked = {'ETHUSDT' in cache}")
    clock.advance(2)
    await wd.run_once()
    res = closed[0]
    print(f"+181s  : ETHUSDT confirmed closed, exit {res.exit_price} ({res.exit_price_source}), "
          f"ROI {res.roi_pct:+.1f}%, PnL {res.pnl_usdt:+.2f} USDT, win={res.is_win}")
    print(f"tracked now        : {sorted(cache)}")


async def main():
    await scenario_naked_position()
    await scenario_attached_only()
    await scenario_move_stop_after_partial_tp()
    await scenario_watchdog()
    print()


if __name__ == "__main__":
    asyncio.run(main())
