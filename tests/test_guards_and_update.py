import asyncio

import pytest

from stoploss_reconciler import (
    below_exchange_minimum,
    breakeven_target,
    cancel_leftover_stops,
    clamp_to_correct_side,
    get_order_id,
    has_safe_gap,
    is_meaningful_change,
    is_safe_breakeven_update,
    post_tp_stop,
    quantize_size,
    ratchet,
    replace_stop,
)
from stoploss_reconciler.stop_update import SETTLE_AFTER_TRAIL
from stoploss_reconciler.testing import FakeExchange, RecordingNotifier


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- guards
def test_ratchet_only_tightens():
    assert ratchet("long", 100, 101) == 101
    assert ratchet("long", 100, 99) == 100
    assert ratchet("long", 100, 100) == 100
    assert ratchet("short", 100, 99) == 99
    assert ratchet("short", 100, 101) == 100


def test_invalid_side_is_rejected():
    with pytest.raises(ValueError):
        ratchet("buy", 1, 2)


def test_breakeven_target_has_fee_buffer():
    assert breakeven_target("long", 100) == pytest.approx(100.15)
    assert breakeven_target("short", 100) == pytest.approx(99.85)


def test_breakeven_update_must_tighten_and_stay_below_price_for_long():
    assert is_safe_breakeven_update("long", 100.15, 95, 101)
    assert not is_safe_breakeven_update("long", 100.15, 100.15, 101)   # no change
    assert not is_safe_breakeven_update("long", 100.15, 95, 100.10)    # above price
    assert not is_safe_breakeven_update("long", 94, 95, 101)           # looser


def test_breakeven_update_short_mirror():
    assert is_safe_breakeven_update("short", 99.85, 105, 99)
    assert not is_safe_breakeven_update("short", 99.85, 105, 99.90)    # below price
    assert not is_safe_breakeven_update("short", 106, 105, 99)         # looser


def test_meaningful_change_thresholds():
    assert not is_meaningful_change(100, 100.19)                 # just under 0.2 %
    assert is_meaningful_change(100, 100.21)                     # just over 0.2 %
    assert is_meaningful_change(100, 100.11, momentum=True)
    assert not is_meaningful_change(100, 100.09, momentum=True)
    assert not is_meaningful_change(0, 5)                        # no division by zero


def test_safe_gap():
    assert has_safe_gap("long", 99.8, 100)
    assert not has_safe_gap("long", 99.95, 100)
    assert has_safe_gap("short", 100.2, 100)
    assert not has_safe_gap("short", 100.05, 100)


def test_clamp_pulls_wrong_side_stop_back_inside():
    assert clamp_to_correct_side("long", 101, 100) == pytest.approx(99.8)
    assert clamp_to_correct_side("long", 100, 100) == pytest.approx(99.8)   # touching counts
    assert clamp_to_correct_side("long", 99, 100) == 99
    assert clamp_to_correct_side("short", 99, 100) == pytest.approx(100.2)
    assert clamp_to_correct_side("short", 101, 100) == 101


def test_post_tp_stop_after_first_target_is_breakeven_plus_buffer():
    sl = post_tp_stop("long", 100, [105, 110], 0, current_sl=95, current_price=106)
    assert sl == pytest.approx(100.2)


def test_post_tp_stop_after_second_target_trails_previous_target():
    sl = post_tp_stop("long", 100, [105, 110], 1, current_sl=100.2, current_price=111)
    assert sl == 105


def test_post_tp_stop_never_loosens():
    sl = post_tp_stop("long", 100, [105, 110], 1, current_sl=107, current_price=111)
    assert sl == 107


def test_post_tp_stop_hold_current_exception():
    sl = post_tp_stop("long", 100, [105, 106], 1, current_sl=100.2, current_price=106.5, hold_current=True)
    assert sl == 100.2


def test_post_tp_stop_clamps_when_price_already_through_the_level():
    sl = post_tp_stop("long", 100, [105, 110], 1, current_sl=100.2, current_price=104)
    assert sl == pytest.approx(104 * 0.998)           # 105 is above price -> clamped


def test_post_tp_stop_short():
    sl = post_tp_stop("short", 100, [95, 90], 0, current_sl=105, current_price=94)
    assert sl == pytest.approx(99.8)


def test_below_exchange_minimum():
    assert below_exchange_minimum(0.5, 1.0)
    assert not below_exchange_minimum(1.0, 1.0)
    assert not below_exchange_minimum(0.5, 0)
    assert not below_exchange_minimum(0.5, None)


# ---------------------------------------------------------------- sizing
def test_quantize_rounds_down_to_step():
    m = {"precision": {"amount": 0.001}, "limits": {"amount": {"min": 0.001}}}
    assert quantize_size(0.12349, m) == 0.123


def test_quantize_below_minimum_is_zero():
    m = {"precision": {"amount": 0.001}, "limits": {"amount": {"min": 0.01}}}
    assert quantize_size(0.005, m) == 0.0


def test_quantize_keeps_exact_multiples_of_the_step():
    # Plain float division used to give 0.2 here (0.3 / 0.1 = 2.999...).
    m = {"precision": {"amount": 0.1}, "limits": {"amount": {"min": 0.1}}}
    assert quantize_size(0.3, m) == 0.3
    assert quantize_size(0.35, m) == 0.3         # still rounds DOWN
    assert quantize_size(0.6, m) == 0.6
    assert quantize_size(1.5, {"precision": {"amount": 0.5}}) == 1.5
    for raw in (0.3, 0.35, 0.7, 1.1, 2.3):
        assert quantize_size(raw, m) <= raw      # never an over-size


# ------------------------------------------------------------ order ids
def test_get_order_id_shapes():
    assert get_order_id({"id": 5}) == "5"
    assert get_order_id({"orderId": "a"}) == "a"
    assert get_order_id({"clientOrderId": "c"}) == "c"
    assert get_order_id("z") == "z"
    assert get_order_id(7) == "7"
    assert get_order_id(None) is None
    assert get_order_id({}) is None


# ----------------------------------------------------------- replace_stop
def test_replace_cancels_old_before_placing_new():
    ex = FakeExchange()
    old = ex.add_stop("BTCUSDT", 95.0)
    trade = {"stop_order_id": old, "current_stop_loss": 95.0}
    res = run(replace_stop(ex, trade, "BTCUSDT", "long", 0.5, 100.2, settle_seconds=0))
    assert res.placed and res.attempts == 1 and res.cancelled_old
    names = ex.call_names()
    assert names.index("cancel_order") < names.index("create_stop_loss_order")
    assert trade["current_stop_loss"] == 100.2
    assert trade["stop_order_id"] == res.order_id
    assert ex.stop_ids("BTCUSDT") == [res.order_id]


def test_replace_without_old_stop_just_places():
    ex = FakeExchange()
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2, settle_seconds=0))
    assert res.placed and not res.cancelled_old
    assert "cancel_order" not in ex.call_names()


def test_replace_retries_once_when_placement_returns_nothing():
    ex = FakeExchange()
    ex.create_failures = 1
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2, settle_seconds=0, retry_delay=0))
    assert res.placed and res.attempts == 2


def test_replace_alerts_when_both_attempts_fail():
    ex = FakeExchange()
    ex.create_failures = 2
    n = RecordingNotifier()
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2,
                           settle_seconds=0, retry_delay=0, notifier=n))
    assert not res.placed and res.attempts == 2
    assert n.categories() == ["sl_missing_after_replace_BTCUSDT"]


def test_replace_trailing_profile_has_no_retry():
    ex = FakeExchange()
    ex.create_failures = 1
    n = RecordingNotifier()
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2,
                           settle_seconds=0, retry_delay=None, notifier=n))
    assert not res.placed and res.attempts == 1
    assert n.categories() == ["sl_missing_after_replace_BTCUSDT"]
    assert SETTLE_AFTER_TRAIL == 0.5


def test_replace_exception_is_not_retried_and_alerts():
    ex = FakeExchange()
    ex.create_raises = True
    n = RecordingNotifier()
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2,
                           settle_seconds=0, retry_delay=0, notifier=n))
    assert not res.placed and res.attempts == 1
    assert ex.call_names().count("create_stop_loss_order") == 1
    assert n.categories() == ["sl_missing_after_replace_BTCUSDT"]


def test_replace_still_places_when_old_cancel_fails():
    class FlakyCancel(FakeExchange):
        async def cancel_order(self, order_id, symbol):
            raise RuntimeError("cancel failed")

    ex = FlakyCancel()
    trade = {"stop_order_id": "gone"}
    res = run(replace_stop(ex, trade, "BTCUSDT", "long", 0.5, 100.2, settle_seconds=0))
    assert res.placed and not res.cancelled_old


# -------------------------------------------------- leftover stop cleanup
def test_cancel_leftover_stops_cancels_both_known_ids():
    ex = FakeExchange()
    managed = ex.add_stop("BTCUSDT", 95.0, "trigger")
    attached = ex.add_stop("BTCUSDT", 90.0, "attached")
    trade = {"stop_order_id": managed, "attached_sl_order_id": attached}
    cancelled = run(cancel_leftover_stops(ex, "BTCUSDT", trade))
    assert sorted(cancelled) == sorted([managed, attached])
    assert ex.stop_ids("BTCUSDT") == []


def test_cancel_leftover_stops_survives_a_failing_cancel():
    class FailsFirst(FakeExchange):
        async def cancel_order(self, order_id, symbol):
            if order_id == "bad":
                raise RuntimeError("nope")
            return await super().cancel_order(order_id, symbol)

    ex = FailsFirst()
    good = ex.add_stop("BTCUSDT", 90.0, "attached")
    cancelled = run(cancel_leftover_stops(ex, "BTCUSDT", {"stop_order_id": "bad", "attached_sl_order_id": good}))
    assert cancelled == [good]


def test_propose_breakeven_only_when_it_tightens():
    from stoploss_reconciler import propose_breakeven
    assert propose_breakeven("long", 100, 95) == pytest.approx(100.15)
    assert propose_breakeven("long", 100, 100.5) == 100.5          # already better: unchanged
    assert propose_breakeven("short", 100, 105) == pytest.approx(99.85)
    assert propose_breakeven("short", 100, 99.5) == 99.5


def test_replace_stop_survives_a_failing_notifier():
    class Exploding:
        async def notify_error(self, category, message):
            raise RuntimeError("alert channel down")

    ex = FakeExchange()
    ex.create_failures = 2
    res = run(replace_stop(ex, {}, "BTCUSDT", "long", 0.5, 100.2,
                           settle_seconds=0, retry_delay=0, notifier=Exploding()))
    assert not res.placed and res.attempts == 2                # returned normally, no exception
