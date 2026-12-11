import asyncio

import pytest

from stoploss_reconciler import (
    PositionWatchdog,
    TradeLocks,
    WatchdogConfig,
    compute_close_result,
)
from stoploss_reconciler.testing import FakeClock, FakeExchange, RecordingNotifier


def run(coro):
    return asyncio.run(coro)


def make(ex, cache=None, **kw):
    clock = FakeClock()
    closed, saves = [], []
    cfg = kw.pop("config", WatchdogConfig(settle_seconds=0, leverage=10))
    wd = PositionWatchdog(
        ex,
        {} if cache is None else cache,
        config=cfg,
        persist=lambda: saves.append(1),
        on_closed=lambda trade, res: closed.append((trade, res)),
        clock=clock,
        **kw,
    )
    return wd, clock, closed, saves


def tracked_trade(side="long", entry=100.0, qty=1.0, stop=95.0):
    return {"symbol": "BTCUSDT", "side": side, "entry_price": entry,
            "remaining_quantity": qty, "quantity": qty, "current_stop_loss": stop,
            "stop_order_id": None, "attached_sl_order_id": None}


# ----------------------------------------------------------- skip passes
@pytest.mark.parametrize("mode", ["none", "error"])
def test_unreadable_exchange_never_means_closed(mode):
    ex = FakeExchange()
    ex.positions_mode = mode
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade()})
    for _ in range(5):
        run(wd.run_once())
        clock.advance(100)
    assert "BTCUSDT" in wd.trade_cache and closed == [] and wd.pending_removal == {}


def test_timeout_skips_the_pass():
    ex = FakeExchange()
    ex.positions_mode = "timeout"
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade()},
                                config=WatchdogConfig(settle_seconds=0, fetch_timeout=0.01))
    run(wd.run_once())
    assert "BTCUSDT" in wd.trade_cache and wd.pending_removal == {}


# --------------------------------------------------------------- orphans
def test_orphan_is_adopted_with_one_percent_stop_after_cleaning_orders():
    ex = FakeExchange()
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    ex.add_order("ETHUSDT", 90.0)                      # stray limit order
    ex.add_stop("ETHUSDT", 50.0, "trigger")            # unknown hidden stop
    wd, _, _, saves = make(ex)
    run(wd.run_once())

    t = wd.trade_cache["ETHUSDT"]
    assert t["mode"] == "ORPHAN_RECOVERY" and t["remaining_quantity"] == 2.0
    assert t["current_stop_loss"] == pytest.approx(99.0)
    names = ex.call_names()
    assert names.index("cancel_order") < names.index("cancel_hidden_stops") < names.index("create_stop_loss_order")
    assert [s["stopPrice"] for s in ex.stops["ETHUSDT"]] == [pytest.approx(99.0)]   # the only stop
    assert ex.orders.get("ETHUSDT", []) == []
    assert saves                                                             # persisted


def test_orphan_short_stop_is_above_entry():
    ex = FakeExchange()
    ex.add_position("ETHUSDT", "short", 2.0, 100.0)
    wd, *_ = make(ex)
    run(wd.run_once())
    assert wd.trade_cache["ETHUSDT"]["current_stop_loss"] == pytest.approx(101.0)

    # The emergency stop is rounded with the client's price_to_precision
    # (FakeExchange: 2 decimals) before it is cached and sent.
    ex2 = FakeExchange()
    ex2.add_position("ETHUSDT", "long", 2.0, 100.123)
    wd2, *_ = make(ex2)
    run(wd2.run_once())
    assert wd2.trade_cache["ETHUSDT"]["current_stop_loss"] == 99.12
    assert [s["stopPrice"] for s in ex2.stops["ETHUSDT"]] == [99.12]


def test_orphan_adoption_holds_the_symbol_lock_for_the_whole_block():
    locks = TradeLocks()
    seen = []

    class Spy(FakeExchange):
        async def create_stop_loss_order(self, *a):
            seen.append(locks.get("ETHUSDT").locked())
            return await super().create_stop_loss_order(*a)

    ex = Spy()
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    wd, *_ = make(ex, locks=locks)
    run(wd.run_once())
    assert seen == [True]


def test_failed_orphan_stop_raises_an_alert():
    ex = FakeExchange()
    ex.create_failures = 1
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    n = RecordingNotifier()
    wd, *_ = make(ex, notifier=n)
    run(wd.run_once())
    assert n.categories() == ["sl_emergency_failed_ETHUSDT"]


def test_orphan_is_not_judged_in_the_pass_that_adopted_it():
    ex = FakeExchange()
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    wd, *_ = make(ex)
    run(wd.run_once())
    assert wd.pending_removal == {}


# ------------------------------------------------------ closed detection
def test_closed_position_needs_the_full_grace_period():
    ex = FakeExchange()                                 # no position on the exchange
    ex.last_exit_price = 94.0
    wd, clock, closed, saves = make(ex, {"BTCUSDT": tracked_trade()})

    run(wd.run_once())                                  # first sighting
    assert "BTCUSDT" in wd.trade_cache and "BTCUSDT" in wd.pending_removal

    clock.advance(179)
    run(wd.run_once())                                  # still inside grace
    assert "BTCUSDT" in wd.trade_cache and closed == []

    clock.advance(1)
    run(wd.run_once())                                  # grace over
    assert "BTCUSDT" not in wd.trade_cache and len(closed) == 1
    assert wd.pending_removal == {}


def test_position_reappearing_cancels_the_countdown():
    ex = FakeExchange()
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade()})
    run(wd.run_once())
    assert "BTCUSDT" in wd.pending_removal

    ex.add_position("BTCUSDT", "long", 1.0, 100.0)      # exchange hiccup is over
    clock.advance(60)
    run(wd.run_once())
    assert wd.pending_removal == {}

    ex.positions.clear()                                # now it really closes
    clock.advance(10)
    run(wd.run_once())
    clock.advance(179)
    run(wd.run_once())
    assert closed == []                                 # countdown restarted from zero
    clock.advance(1)
    run(wd.run_once())
    assert len(closed) == 1


def test_opposite_side_position_does_not_count_as_open():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "short", 1.0, 100.0)
    wd, *_ = make(ex, {"BTCUSDT": tracked_trade(side="long")})
    run(wd.run_once())
    assert "BTCUSDT" in wd.pending_removal


def test_dust_is_swept_and_treated_as_closed():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 0.04, 100.0)     # 4 % of expected 1.0
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade(qty=1.0)})
    run(wd.run_once())
    assert "close_position_safe" in ex.call_names()
    assert "BTCUSDT" in wd.pending_removal


def test_five_percent_or_more_is_still_open():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 0.05, 100.0)     # exactly 5 %: not dust
    wd, *_ = make(ex, {"BTCUSDT": tracked_trade(qty=1.0)})
    run(wd.run_once())
    assert wd.pending_removal == {} and "close_position_safe" not in ex.call_names()


# ------------------------------------------------------------ finalising
def finalize(ex, trade):
    wd, clock, closed, saves = make(ex, {"BTCUSDT": trade})
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    return wd, closed, saves


def test_finalise_uses_the_real_last_fill_price():
    ex = FakeExchange()
    ex.last_exit_price = 110.0                          # closed in profit, not at the stop
    wd, closed, saves = finalize(ex, tracked_trade())
    (trade, res), = closed
    assert res.exit_price == 110.0 and res.exit_price_source == "exchange"
    assert res.roi_pct == pytest.approx(100.0)          # 10 % move * 10x
    assert res.pnl_usdt == pytest.approx(10.0)
    assert res.is_win


def test_finalise_falls_back_to_the_stop_price_when_fill_is_unknown():
    ex = FakeExchange()
    ex.last_exit_price = None
    wd, closed, _ = finalize(ex, tracked_trade(stop=95.0))
    (_, res), = closed
    assert res.exit_price == 95.0 and res.exit_price_source == "fallback_stop"
    assert res.roi_pct == pytest.approx(-50.0) and not res.is_win


def test_finalise_cleans_the_exchange_before_reporting():
    ex = FakeExchange()
    ex.add_order("BTCUSDT", 99.0)
    ex.add_stop("BTCUSDT", 90.0, "attached")            # visible as an open order
    order_at_report = []
    wd, clock, _, _ = make(ex, {"BTCUSDT": tracked_trade()})
    wd.on_closed = lambda t, r: order_at_report.append(
        (ex.orders.get("BTCUSDT", []), ex.stop_ids("BTCUSDT", "attached"), "BTCUSDT" in wd.trade_cache)
    )
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    assert order_at_report == [([], [], False)]         # cleaned and forgotten before the hook ran




def test_a_failing_report_hook_cannot_resurrect_or_repeat_the_trade():
    ex = FakeExchange()
    calls = []

    def bad_hook(trade, res):
        calls.append(1)
        raise RuntimeError("telegram down")

    wd, clock, _, _ = make(ex, {"BTCUSDT": tracked_trade()})
    wd.on_closed = bad_hook
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    run(wd.run_once())
    assert "BTCUSDT" not in wd.trade_cache and calls == [1]


def test_async_hooks_are_supported():
    ex = FakeExchange()
    seen = []

    async def hook(trade, res):
        seen.append(res.symbol)

    wd, clock, _, _ = make(ex, {"BTCUSDT": tracked_trade()})
    wd.on_closed = hook
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    assert seen == ["BTCUSDT"]




# -------------------------------------------------------------- pure maths
def test_compute_close_result_short():
    res = compute_close_result(
        {"symbol": "X", "side": "short", "entry_price": 100.0, "remaining_quantity": 2.0},
        90.0, 10,
    )
    assert res.roi_pct == pytest.approx(100.0)
    assert res.pnl_usdt == pytest.approx(20.0)


def test_tiny_loss_inside_fee_tolerance_counts_as_breakeven():
    res = compute_close_result(
        {"symbol": "X", "side": "long", "entry_price": 100.0, "remaining_quantity": 1.0},
        99.9, 10,                                     # -1.0 % leveraged
    )
    assert res.is_win
    res = compute_close_result(
        {"symbol": "X", "side": "long", "entry_price": 100.0, "remaining_quantity": 1.0},
        99.8, 10,                                     # -2.0 % leveraged
    )
    assert not res.is_win


# ------------------------------------------------ review follow-ups
def test_on_closed_runs_after_the_symbol_lock_is_released():
    ex = FakeExchange()
    locks = TradeLocks()
    seen = []

    async def hook(trade, res):
        seen.append(locks.get("BTCUSDT").locked())
        async with locks.get("BTCUSDT"):          # would deadlock if still held
            seen.append("acquired")

    wd, clock, _, _ = make(ex, {"BTCUSDT": tracked_trade()}, locks=locks)
    wd.on_closed = hook
    run(wd.run_once())
    clock.advance(181)
    run(asyncio.wait_for(wd.run_once(), timeout=5))
    assert seen == [False, "acquired"]


def test_stale_countdown_is_dropped_when_the_trade_left_the_cache():
    ex = FakeExchange()
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade()})
    run(wd.run_once())
    assert "BTCUSDT" in wd.pending_removal

    wd.trade_cache.pop("BTCUSDT")                      # host closed it meanwhile
    clock.advance(500)
    run(wd.run_once())
    assert wd.pending_removal == {}

    wd.trade_cache["BTCUSDT"] = tracked_trade()        # a NEW trade on the same symbol
    run(wd.run_once())
    assert closed == [] and "BTCUSDT" in wd.trade_cache    # fresh grace period, not instant wipe


def test_known_stop_ids_are_cancelled_on_close_only_when_opted_in():
    def scenario(opt_in):
        ex = FakeExchange()
        trigger = ex.add_stop("BTCUSDT", 95.0, "trigger")    # not listed by fetch_open_orders
        trade = tracked_trade()
        trade["stop_order_id"] = trigger
        cfg = WatchdogConfig(settle_seconds=0, cancel_known_stops_on_close=opt_in)
        wd, clock, closed, _ = make(ex, {"BTCUSDT": trade}, config=cfg)
        run(wd.run_once())
        clock.advance(181)
        run(wd.run_once())
        assert len(closed) == 1
        return ex.stop_ids("BTCUSDT")

    assert len(scenario(False)) == 1        # production behaviour: stray trigger survives
    assert scenario(True) == []             # opt-in: cancelled by id


def test_finalise_sweeps_a_leftover_the_positions_snapshot_did_not_show():
    """The snapshot says closed, but a second look still finds same-side size."""
    class Inconsistent(FakeExchange):
        async def fetch_all_positions(self):
            return []                                        # snapshot: nothing open

        async def fetch_open_positions(self, symbol):
            self._log("fetch_open_positions", symbol)
            return [{"symbol": symbol, "side": "long", "size": 0.01, "entry_price": 100.0},
                    {"symbol": symbol, "side": "short", "size": 5.0, "entry_price": 100.0}]

    ex = Inconsistent()
    wd, clock, closed, _ = make(ex, {"BTCUSDT": tracked_trade()})
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    assert len(closed) == 1
    assert ex.call_names().count("close_position_safe") == 1      # only the same-side leftover


def test_one_broken_trade_does_not_block_the_others():
    broken = {"entry_price": 100.0}                              # no "side": raises KeyError
    ex = FakeExchange()
    wd, clock, closed, _ = make(ex, {"AAAUSDT": broken, "BTCUSDT": tracked_trade()})
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())                                           # must not raise
    assert [res.symbol for _, res in closed] == ["BTCUSDT"]
    assert "AAAUSDT" in wd.trade_cache


def test_exit_price_lookup_failure_falls_back_to_the_stop():
    class Broken(FakeExchange):
        async def fetch_last_exit_price(self, symbol):
            raise RuntimeError("x")

    wd, clock, closed, _ = make(Broken(), {"BTCUSDT": tracked_trade(stop=95.0)})
    run(wd.run_once())
    clock.advance(181)
    run(wd.run_once())
    (_, res), = closed
    assert res.exit_price == 95.0 and res.exit_price_source == "fallback_stop"


def test_zero_size_position_entries_are_not_adopted():
    ex = FakeExchange()
    ex.add_position("ETHUSDT", "long", 0.0, 100.0)
    wd, *_ = make(ex)
    run(wd.run_once())
    assert wd.trade_cache == {} and "create_stop_loss_order" not in ex.call_names()


class ExplodingNotifier:
    async def notify_error(self, category, message):
        raise RuntimeError("alert channel down")


def test_failing_notifier_cannot_skip_persisting_an_adopted_orphan():
    ex = FakeExchange()
    ex.create_failures = 1                                       # forces an alert
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    wd, _, _, saves = make(ex, notifier=ExplodingNotifier())
    run(wd.run_once())
    assert "ETHUSDT" in wd.trade_cache and saves                 # persisted despite the alert failing


def test_documented_orphan_stop_id_gap_is_healed_by_the_reconciler():
    """README claim: the adopted orphan's stop id is not recorded; replacing the
    stop before a reconciliation can leave two triggers, which the reconciler clears."""
    from stoploss_reconciler import ProtectionLayout, replace_stop, verify_and_sync_stop_loss

    ex = FakeExchange()
    ex.add_position("ETHUSDT", "long", 2.0, 100.0)
    wd, *_ = make(ex)
    run(wd.run_once())
    trade = wd.trade_cache["ETHUSDT"]
    assert trade["stop_order_id"] is None and len(ex.stop_ids("ETHUSDT")) == 1   # the gap

    res = run(replace_stop(ex, trade, "ETHUSDT", "long", 2.0, 100.2, settle_seconds=0))
    assert res.placed and len(ex.stop_ids("ETHUSDT")) == 2                       # two live triggers

    run(verify_and_sync_stop_loss(ex, "ETHUSDT", "long", 2.0, 100.2, trade,
                                  layout=ProtectionLayout.SPLIT, settle_seconds=0))
    assert ex.stop_ids("ETHUSDT") == [res.order_id]                              # healed, new one kept
