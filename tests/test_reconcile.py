import asyncio

import pytest

from stoploss_reconciler import Outcome, ProtectionLayout, verify_and_sync_stop_loss
from stoploss_reconciler.testing import FakeExchange, RecordingNotifier

SPLIT = ProtectionLayout.SPLIT
UNIFIED = ProtectionLayout.UNIFIED


def run(coro):
    return asyncio.run(coro)


def reconcile(ex, trade, layout, *, side="long", qty=1.0, target=95.0, notifier=None):
    notifier = notifier or RecordingNotifier()
    outcome = run(
        verify_and_sync_stop_loss(
            ex, "BTCUSDT", side, qty, target, trade,
            layout=layout, notifier=notifier, settle_seconds=0,
        )
    )
    return outcome, notifier


# ---------------------------------------------------------------- common
@pytest.mark.parametrize("layout", [SPLIT, UNIFIED])
def test_zero_quantity_does_nothing(layout):
    ex = FakeExchange()
    outcome, n = reconcile(ex, {}, layout, qty=0)
    assert outcome is Outcome.NOTHING_TO_PROTECT
    assert ex.calls == [] and n.alerts == []


@pytest.mark.parametrize("layout", [SPLIT, UNIFIED])
def test_fetch_error_alerts_and_changes_nothing(layout):
    ex = FakeExchange()
    ex.fail_stop_fetch = True
    trade = {"stop_order_id": "x"}
    outcome, n = reconcile(ex, trade, layout)
    assert outcome is Outcome.FETCH_ERROR
    assert n.categories() == ["sl_reconciliation_BTCUSDT"]
    assert "create_stop_loss_order" not in ex.call_names()
    assert trade["stop_order_id"] == "x"


# ----------------------------------------------------------------- SPLIT
def test_split_naked_position_gets_emergency_stop():
    ex = FakeExchange()
    trade = {}
    outcome, n = reconcile(ex, trade, SPLIT)
    assert outcome is Outcome.EMERGENCY_PLACED
    assert len(ex.stop_ids("BTCUSDT", "trigger")) == 1
    assert trade["current_stop_loss"] == 95.0
    assert trade["stop_order_id"] == ex.stop_ids("BTCUSDT")[0]
    assert n.categories() == ["sl_unprotected_BTCUSDT"]


def test_split_attached_stop_is_not_an_emergency():
    """Regression for the original false alarm: only reading the managed
    list made an attached-only position look naked."""
    ex = FakeExchange()
    ex.add_stop("BTCUSDT", 90.0, kind="attached")
    trade = {}
    outcome, n = reconcile(ex, trade, SPLIT)
    assert outcome is Outcome.MANAGED_TRIGGER_PLACED
    assert n.alerts == []                                    # no alarm
    assert len(ex.stop_ids("BTCUSDT", "trigger")) == 1       # trigger added
    assert len(ex.stop_ids("BTCUSDT", "attached")) == 1      # attached untouched


def test_split_single_trigger_only_syncs_id():
    ex = FakeExchange()
    live = ex.add_stop("BTCUSDT", 94.0)
    trade = {"stop_order_id": "stale"}
    outcome, n = reconcile(ex, trade, SPLIT)
    assert outcome is Outcome.SYNCED
    assert trade["stop_order_id"] == live
    assert "create_stop_loss_order" not in ex.call_names()
    assert "cancel_stop_triggers_except" not in ex.call_names()
    assert n.alerts == []


def test_split_many_triggers_keeps_the_tracked_one():
    ex = FakeExchange()
    a = ex.add_stop("BTCUSDT", 90.0)
    b = ex.add_stop("BTCUSDT", 94.0)
    trade = {"stop_order_id": a}                # the bot tracks the LOOSER one
    outcome, _ = reconcile(ex, trade, SPLIT)
    assert outcome is Outcome.KEPT_ONE_OF_MANY
    assert ex.stop_ids("BTCUSDT") == [a]
    assert trade["stop_order_id"] == a
    assert b not in ex.stop_ids("BTCUSDT")


def test_split_many_triggers_untracked_keeps_tightest_long():
    ex = FakeExchange()
    ex.add_stop("BTCUSDT", 90.0)
    tight = ex.add_stop("BTCUSDT", 94.0)
    trade = {"stop_order_id": None}
    reconcile(ex, trade, SPLIT, side="long")
    assert ex.stop_ids("BTCUSDT") == [tight]        # highest stop for a long


def test_split_many_triggers_untracked_keeps_tightest_short():
    ex = FakeExchange()
    ex.add_stop("BTCUSDT", 110.0)
    tight = ex.add_stop("BTCUSDT", 106.0)
    trade = {}
    reconcile(ex, trade, SPLIT, side="short")
    assert ex.stop_ids("BTCUSDT") == [tight]        # lowest stop for a short


def test_split_many_triggers_never_touches_attached_stop():
    ex = FakeExchange()
    ex.add_stop("BTCUSDT", 80.0, kind="attached")
    ex.add_stop("BTCUSDT", 90.0)
    ex.add_stop("BTCUSDT", 94.0)
    reconcile(ex, {}, SPLIT)
    assert len(ex.stop_ids("BTCUSDT", "attached")) == 1
    assert len(ex.stop_ids("BTCUSDT", "trigger")) == 1


def test_split_emergency_failure_raises_the_urgent_alert():
    ex = FakeExchange()
    ex.create_failures = 1
    outcome, n = reconcile(ex, {}, SPLIT)
    assert outcome is Outcome.EMERGENCY_FAILED
    assert n.categories() == ["sl_emergency_failed_BTCUSDT"]


def test_split_exception_while_placing_is_contained():
    ex = FakeExchange()
    ex.create_raises = True
    outcome, n = reconcile(ex, {}, SPLIT)
    assert outcome is Outcome.EMERGENCY_FAILED
    assert n.categories() == ["sl_emergency_failed_BTCUSDT"]


# --------------------------------------------------------------- UNIFIED
def test_unified_zero_stops_places_emergency():
    ex = FakeExchange(UNIFIED)
    trade = {}
    outcome, n = reconcile(ex, trade, UNIFIED)
    assert outcome is Outcome.EMERGENCY_PLACED
    assert len(ex.stop_ids("BTCUSDT")) == 1
    assert n.categories() == ["sl_unprotected_BTCUSDT"]


def test_unified_one_stop_syncs_id_without_orders():
    ex = FakeExchange(UNIFIED)
    live = ex.add_stop("BTCUSDT", 94.0)
    trade = {"stop_order_id": "old"}
    outcome, n = reconcile(ex, trade, UNIFIED)
    assert outcome is Outcome.SYNCED
    assert trade["stop_order_id"] == live
    assert "create_stop_loss_order" not in ex.call_names() and n.alerts == []


def test_unified_duplicates_are_cleared_then_one_placed():
    ex = FakeExchange(UNIFIED)
    ex.add_stop("BTCUSDT", 94.0)
    ex.add_stop("BTCUSDT", 93.0)
    ex.add_stop("BTCUSDT", 92.0)
    trade = {}
    outcome, n = reconcile(ex, trade, UNIFIED)
    assert outcome is Outcome.DUPLICATES_REPLACED
    assert len(ex.stop_ids("BTCUSDT")) == 1
    assert ex.call_names().index("cleanup_stop_orders") < ex.call_names().index("create_stop_loss_order")
    assert trade["current_stop_loss"] == 95.0
    assert n.categories() == ["sl_duplicate_BTCUSDT"]


def test_unified_duplicates_replacement_failure_is_urgent():
    ex = FakeExchange(UNIFIED)
    ex.add_stop("BTCUSDT", 94.0)
    ex.add_stop("BTCUSDT", 93.0)
    ex.create_failures = 1
    outcome, n = reconcile(ex, {}, UNIFIED)
    assert outcome is Outcome.DUPLICATES_REPLACE_FAILED
    assert ex.stop_ids("BTCUSDT") == []
    assert n.categories() == ["sl_replace_failed_BTCUSDT"]


def test_unified_emergency_failure_alerts():
    ex = FakeExchange(UNIFIED)
    ex.create_failures = 1
    outcome, n = reconcile(ex, {}, UNIFIED)
    assert outcome is Outcome.EMERGENCY_FAILED
    assert n.categories() == ["sl_emergency_failed_BTCUSDT"]


def test_split_trigger_cleanup_exception_is_contained_and_alerted():
    class Broken(FakeExchange):
        async def cancel_stop_triggers_except(self, symbol, keep_order_id):
            raise RuntimeError("cancel refused")

    ex = Broken()
    ex.add_stop("BTCUSDT", 90.0)
    ex.add_stop("BTCUSDT", 94.0)
    trade = {"stop_order_id": "keepme"}
    outcome, n = reconcile(ex, trade, SPLIT)
    assert outcome is Outcome.DUPLICATES_REPLACE_FAILED
    assert n.categories() == ["sl_duplicate_cleanup_failed_BTCUSDT"]
    assert trade["stop_order_id"] == "keepme"            # memory untouched on failure


@pytest.mark.parametrize("layout", [SPLIT, UNIFIED])
def test_failing_notifier_does_not_break_the_repair(layout):
    class Exploding:
        async def notify_error(self, category, message):
            raise RuntimeError("alert channel down")

    ex = FakeExchange(layout)
    trade = {}
    outcome, _ = reconcile(ex, trade, layout, notifier=Exploding())
    assert outcome is Outcome.EMERGENCY_PLACED                # repaired and reported normally
    assert trade["stop_order_id"] == ex.stop_ids("BTCUSDT")[0]
