import asyncio

import pytest

from stoploss_reconciler import ProtectionLayout
from stoploss_reconciler.dryrun import DryRunClient
from stoploss_reconciler.livecheck import (
    CONFIRM_PHRASE, build_parser, main, run_dry, run_live, validate_live_args,
)
from stoploss_reconciler.testing import FakeExchange

SPLIT = ProtectionLayout.SPLIT
UNIFIED = ProtectionLayout.UNIFIED
WRITES = {"create_stop_loss_order", "cancel_order", "cancel_hidden_stops",
          "cancel_stop_triggers_except", "cleanup_stop_orders", "close_position_safe"}


def run(coro):
    return asyncio.run(coro)


def written(ex):
    return [n for n in ex.call_names() if n in WRITES]


# ------------------------------------------------------------ DryRunClient
def test_dry_run_client_blocks_every_write_and_records_it():
    ex = FakeExchange()
    dry = DryRunClient(ex)
    for name in WRITES:
        assert run(getattr(dry, name)("BTCUSDT")) is None
    assert written(ex) == []
    assert len(dry.blocked) == len(WRITES)
    assert {n for n, _ in dry.blocked} == WRITES


def test_dry_run_client_forwards_reads_and_refuses_unknown_names():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 1.0, 100.0)
    dry = DryRunClient(ex)
    assert run(dry.fetch_all_positions())[0]["symbol"] == "BTCUSDT"
    class HasExtra(FakeExchange):
        async def withdraw_everything(self):               # a write the allow-lists do not know
            raise AssertionError("must never be reachable through a dry-run client")

    with pytest.raises(AttributeError):
        DryRunClient(HasExtra()).withdraw_everything
    with pytest.raises(AttributeError):
        dry._anything_private


# ---------------------------------------------------------------- dry run
def test_dry_run_on_a_healthy_account_reports_pass_and_touches_nothing():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 1.0, 100.0)
    ex.add_stop("BTCUSDT", 95.0)
    report = run(run_dry(ex, SPLIT))
    assert not report.failed
    assert written(ex) == []
    assert any("recognises all open positions" in t for _, t in report.lines)


def test_dry_run_on_a_naked_position_says_what_it_would_do_without_doing_it():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 1.0, 100.0)
    report = run(run_dry(ex, SPLIT))
    assert written(ex) == [] and ex.stops.get("BTCUSDT", []) == []
    would = [t for s, t in report.lines if s == "WOULD"]
    assert would and "create_stop_loss_order" in would[0]


def test_dry_run_flags_an_unavailable_exchange():
    ex = FakeExchange()
    ex.positions_mode = "none"
    report = run(run_dry(ex, SPLIT))
    assert report.failed


# --------------------------------------------------------------- live flow
def long_position_ex():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 0.01, 100.0)
    return ex


def test_live_flow_passes_and_cleans_up_split():
    ex = long_position_ex()
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert not report.failed, report.render("t")
    assert ex.stops.get("BTCUSDT", []) == []                   # everything it created is gone
    prices = [a[3] for n, a in ex.calls if n == "create_stop_loss_order"]
    assert prices and all(p < 100.0 for p in prices)           # long: stops below the market
    assert "close_position_safe" not in ex.call_names()        # position left for the user


def test_live_flow_short_places_stops_above_the_market():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "short", 0.01, 100.0)
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert not report.failed
    prices = [a[3] for n, a in ex.calls if n == "create_stop_loss_order"]
    assert prices and all(p > 100.0 for p in prices)


def test_live_flow_with_an_existing_attached_stop_keeps_it():
    ex = long_position_ex()
    attached = ex.add_stop("BTCUSDT", 90.0, "attached")
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert not report.failed
    assert ex.stop_ids("BTCUSDT") == [attached]


def test_live_flow_unified_layout():
    ex = long_position_ex()
    report = run(run_live(ex, UNIFIED, "BTCUSDT", 100.0, settle=0))
    assert not report.failed, report.render("t")
    assert ex.stops.get("BTCUSDT", []) == []


def test_live_flow_can_close_the_position_when_asked():
    ex = long_position_ex()
    run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0, close_position=True))
    assert ex.positions == []


def test_live_flow_refuses_a_dirty_baseline_and_places_nothing():
    ex = long_position_ex()
    ex.add_stop("BTCUSDT", 95.0, "trigger")
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert report.failed
    assert "create_stop_loss_order" not in ex.call_names()
    assert len(ex.stop_ids("BTCUSDT")) == 1                     # their stop untouched


def test_live_flow_refuses_a_price_typo_and_places_nothing():
    ex = long_position_ex()
    report = run(run_live(ex, SPLIT, "BTCUSDT", 1000.0, settle=0))   # 10x the entry
    assert report.failed and written(ex) == []


def test_live_flow_without_a_position_places_nothing():
    ex = FakeExchange()
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert report.failed and written(ex) == []


def test_live_flow_still_cleans_up_when_a_step_fails():
    class RefusesReplace(FakeExchange):
        async def create_stop_loss_order(self, symbol, side, quantity, stop_price):
            if self.stop_ids(symbol):                    # second stop is refused
                return None
            return await super().create_stop_loss_order(symbol, side, quantity, stop_price)

    ex = RefusesReplace()
    ex.add_position("BTCUSDT", "long", 0.01, 100.0)
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert ex.stops.get("BTCUSDT", []) == []                    # cleanup ran regardless
    assert any(t.startswith("cleanup") and s == "PASS" for s, t in report.lines)


def test_live_flow_reports_failure_when_the_first_stop_cannot_be_placed():
    ex = long_position_ex()
    ex.create_failures = 99
    report = run(run_live(ex, SPLIT, "BTCUSDT", 100.0, settle=0))
    assert report.failed
    assert ex.stops.get("BTCUSDT", []) == []


# ---------------------------------------------------------------- the gate
def parse(*argv):
    return build_parser().parse_args(["--client", "m:f", *argv])


def test_live_gate_requires_the_exact_phrase_symbol_and_price():
    assert validate_live_args(parse()) is None                         # dry run needs nothing
    assert validate_live_args(parse("--live")) is not None
    assert validate_live_args(parse("--live", "--confirm", "yes")) is not None
    assert validate_live_args(parse("--live", "--confirm", CONFIRM_PHRASE)) is not None
    assert validate_live_args(parse("--live", "--confirm", CONFIRM_PHRASE, "--symbol", "X")) is not None
    assert validate_live_args(parse("--live", "--confirm", CONFIRM_PHRASE, "--symbol", "X", "--price", "-1")) is not None
    assert validate_live_args(parse("--live", "--confirm", CONFIRM_PHRASE, "--symbol", "X", "--price", "5")) is None


def test_cli_refuses_live_without_confirmation_before_loading_any_client(capsys):
    assert main(["--client", "does.not.exist:nope", "--live", "--symbol", "X", "--price", "5"]) == 2
    assert "Nothing was done" in capsys.readouterr().err


def test_cli_dry_run_end_to_end(capsys, tmp_path):
    out = tmp_path / "report.txt"
    rc = main(["--client", "fake_factory:make_client", "--report", str(out)])
    text = capsys.readouterr().out
    assert rc == 0 and "nothing was placed or cancelled" in text and "WOULD" in text
    assert out.read_text().strip().endswith("RESULT: PASS")
    assert out.read_text().isascii()
