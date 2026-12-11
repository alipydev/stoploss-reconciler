# stoploss-reconciler

[![tests](https://github.com/alipydev/stoploss-reconciler/actions/workflows/tests.yml/badge.svg)](https://github.com/alipydev/stoploss-reconciler/actions/workflows/tests.yml)
![license: MIT](https://img.shields.io/badge/license-MIT-blue)
![python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)

Stop-loss reconciliation and a position watchdog for crypto futures bots, extracted from my live Python bot, which I tuned for months against the Toobit exchange.

The idea in one sentence: **after you touch a stop, ask the exchange what is really there and repair the difference** - instead of trusting the bot's memory.

It handles the failure modes that cost real money in live bots:

| Situation | What the library does |
|---|---|
| Position has no stop at all | Places an emergency stop and alerts |
| Duplicate stops (risk of an accidental reverse position) | Keeps exactly one (alerts in the unified layout) |
| Protected only by the stop attached to the entry order | Recognises it as protected (no false alarm), adds the managed stop |
| Position exists on the exchange but not in the bot's memory (orphan) | Cancels every order on it, places a 1 % emergency stop |
| Exchange says "position closed" | Does not believe a single reading: 180 s grace period, one "still open" reading cancels the countdown |
| Position shrank to a sliver (< 5 % of expected) | Treats it as closed and sweeps it |
| Positions API times out or returns nothing | Skips the pass. "Could not look" is never "closed" |
| Moving a stop after a partial take-profit | Cancel old, wait, place new, retry once, alert if both fail |

No strategy code, no signals, no Telegram, no database, no secrets. Zero runtime dependencies. Python 3.9 or newer.

Designed for **one-way mode** (one position per symbol). Hedge mode, with a long and a short open on the same symbol at the same time, is not supported.

## How it works

**1. Reconciliation: look at the exchange, then repair.** Run it after every stop change and on a timer.

```mermaid
flowchart TD
    A["After a stop change, or on a timer"] --> B["Ask the exchange which stops really exist"]
    B -->|"fetch fails"| X["Alert and skip. No guessing"]
    B --> C{"How many managed stops?"}
    C -->|"0"| D{"Split layout: attached stop exists?"}
    D -->|"yes"| E["Place the managed stop. No alarm, the position is protected"]
    D -->|"no"| F["Place an emergency stop and alert"]
    C -->|"1"| G["Re-sync the stored order id"]
    C -->|"more than 1"| H["Keep one, cancel the rest"]
```

With several stops, the split layout keeps the stop the bot is tracking (otherwise the tightest one) and never touches the attached stop. The unified layout clears them all, places exactly one and alerts.

**2. Moving a stop: cancel first, then place.** On the venue this was built for, a new stop is refused as over-size while the old, larger one is still live, so the order is fixed.

```mermaid
sequenceDiagram
    participant Bot
    participant Lib as stoploss-reconciler
    participant Ex as Exchange
    Bot->>Lib: replace_stop(new price)
    Lib->>Ex: cancel the old stop
    Note over Lib: wait 1.0 s after a partial TP, 0.5 s after a trail
    Lib->>Ex: place the new stop
    alt no order id came back (partial TP)
        Note over Lib: wait 1.5 s, retry once
        Lib->>Ex: place the new stop
    end
    Note over Lib,Ex: still nothing: alert. The position may have no stop
    Bot->>Lib: verify_and_sync_stop_loss
    Lib->>Ex: which stops exist now? Repair the difference
```

**3. Watchdog: never believe a single reading.** Run `run_once()` every few seconds next to your own loop.

```mermaid
flowchart TD
    P["Watchdog pass"] --> Q{"Positions call answered?"}
    Q -->|"timeout or None"| R["Skip the whole pass. Could not look is not closed"]
    Q -->|"yes"| S["Orphans: a position the bot does not know. Cancel all its orders, place a 1 percent emergency stop"]
    S --> U{"Each tracked trade vs the exchange"}
    U -->|"still open"| V["Clear any countdown"]
    U -->|"dust, under 5 percent of expected"| W["Sweep it, then count it as closed"]
    U -->|"absent"| Y["Count 180 s of continuous closed readings"]
    W --> Y
    Y -->|"grace period over"| Z["Finalize: clean the exchange, forget the trade, persist, then report"]
```

## What is and is not in this repository

Included: the reconciliation logic, the stop-update safety gates (exact thresholds), the cancel-then-place protocol, the watchdog, order-size rounding, an in-memory exchange double, tests and a demo.

**Not included: the Toobit adapter.** The code that talks to the Toobit API lived in a separate module of my live bot. This library defines the interface it needs (`ExchangeClient` in `protocols.py`) and keeps the behaviour the bot depended on: the split protection layout, order-id handling, call order and delays. To use it with your exchange, write a small adapter: see [docs/writing-an-adapter.md](docs/writing-an-adapter.md). What has and has not been verified is listed under [Tested](#tested).

## Install and quick start

The package is not on PyPI. Install it from GitHub, or from a tagged release on the Releases page (a wheel and a source archive are attached to each one; changes are listed in [CHANGELOG.md](CHANGELOG.md)).

```bash
pip install "git+https://github.com/alipydev/stoploss-reconciler.git"
```

To run the tests and the demo from a clone:

```bash
pip install -e ".[dev]"
python -m pytest          # 98 tests, no network
python examples/demo.py   # four scenarios, readable output
```

```python
from stoploss_reconciler import (
    ProtectionLayout, verify_and_sync_stop_loss, replace_stop,
    PositionWatchdog, WatchdogConfig, TradeLocks,
)

# 1. After moving a stop (here: after a partial take-profit)
await replace_stop(client, trade, symbol, "long", remaining_qty, new_stop_price,
                   notifier=my_notifier)
await verify_and_sync_stop_loss(client, symbol, "long", remaining_qty, new_stop_price, trade,
                                layout=ProtectionLayout.SPLIT, notifier=my_notifier)

# 2. On a timer (seconds apart), next to your own management loop
watchdog = PositionWatchdog(client, trade_cache,
                            config=WatchdogConfig(leverage=10),
                            locks=shared_locks,          # same TradeLocks your fast loop uses
                            persist=save_state,
                            on_closed=book_the_trade)    # stats, archive, messages
await watchdog.run_once()
```

`client` is any object implementing `ExchangeClient`; `my_notifier` is any object with `async notify_error(category, message)`.

## Verify it against your own exchange adapter

`livecheck` runs the library against a real adapter in two steps. The adapter is yours; point `--client` at a function that returns it.

```bash
# 1. Dry run (default). Reads real positions and stops; every write is blocked.
python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client

# 2. Live, tiny, opt-in. Needs a small position you opened yourself.
python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client \
    --live --symbol "BTC/USDT:USDT" --price 65000 --confirm "PLACE REAL ORDERS" --report report.txt
```

`--symbol` must be written exactly as your adapter names it (`BTC/USDT:USDT` in this example; some adapters use `BTCUSDT`).

The dry run shows what the reconciler and the watchdog would do on your account and, when there are open positions, checks that symbol and side formats agree between your adapter and your own records. On an empty account it can only confirm that the positions call works. The live step places stops far from the market (5-7 % on the safe side), replaces one, creates a duplicate on purpose to see it healed, and cancels everything it created. It never opens a position and leaves the one you opened in place unless you pass `--close`. If the live gate is not satisfied it exits before doing anything. Use `--layout unified` for venues with a single stop list. The report holds no keys or account ids.

## Modules

| Module | Purpose |
|---|---|
| `reconcile.py` | `verify_and_sync_stop_loss` for both layouts (`UNIFIED`, `SPLIT`) |
| `stop_update.py` | `replace_stop`: cancel, wait, place, retry once, alert |
| `guards.py` | Pure gates: one-way ratchet, break-even target, wrong-side clamp, minimum change, minimum gap, below-exchange-minimum |
| `watchdog.py` | `PositionWatchdog`, `TradeLocks`, `compute_close_result` |
| `orders.py` | `get_order_id`, `cancel_leftover_stops` |
| `sizing.py` | `quantize_size` (round down to the market step, exact decimal arithmetic) |
| `protocols.py` | The interfaces and the contract notes a client must honour |
| `dryrun.py` | `DryRunClient`: forwards reads, blocks and records every write |
| `livecheck.py` | The verification tool described above |
| `testing.py` | `FakeExchange`, `FakeClock`, `RecordingNotifier` |

### Two protection layouts

`ProtectionLayout.UNIFIED` reads one list of active stops. `ProtectionLayout.SPLIT` (the Toobit layout) reads two: the stop **attached** to the entry order and independent managed **triggers**. Treating a split venue like a single-list one made every position look naked (false alarms and duplicate emergency stops), so the two layouts are never mixed. When the reconciler finds several managed triggers in the split layout, it removes only the extra triggers and never the attached stop.

### Contract a client must honour

- `cancel_order` must not raise when the order is already gone.
- `create_stop_loss_order` returns the order (or an id) or `None` on refusal, and rounds `stop_price` to the market's price precision itself.
- `fetch_all_positions` returns `None` when the exchange is unavailable, and `[]` only when there really are no positions.
- Cancelling the position's orders may not cancel conditional orders on some venues, so call `cancel_leftover_stops` after a close you initiate yourself.

The full contract, with return shapes and a checklist, is in [docs/writing-an-adapter.md](docs/writing-an-adapter.md).

## Differences from my live bot

Call order, thresholds and delays are the same as in the bot I ran live. I checked this by running both on about 6,000 randomized stop-reconciliation scenarios and 4,000 randomized watchdog traces (about 24,000 passes): call sequences, stop state, trade fields, close countdowns and ROI / PnL matched. That comparison was run before items 11 and 12 were added; apart from those, the only observable differences are the extra alerts in item 4. What I changed on purpose:

1. **Lock scope.** My live loop held the per-symbol lock for only a few lines of orphan adoption and of the closed-position scan, by mistake. The library holds it for the whole per-symbol block. This changes concurrency with your own loop only, not what is sent to the exchange.
2. **Error isolation.** One failing symbol no longer aborts the pass for the others.
3. **Exit price.** If fetching the last fill raises, the stop price is used as the fallback (my live bot aborted the pass and restarted the grace period).
4. **More alerts.** Failure paths that only printed in my live bot (orphan stop not placed, exceptions in the unified layout, failed replacement after a break-even or trailing move) now notify.
5. **Reporting.** Statistics, archiving and messages collapse into one `on_closed` hook, called after the exchange is cleaned, the trade is forgotten and persisted, and the symbol lock is released. A slow or failing hook can never cause the same trade to be processed twice.
6. **Stop acceptance.** Every placement path requires an order id in the response.
7. **Stale countdowns.** A grace-period timestamp is dropped when its trade left the cache, so a later trade on the same symbol cannot inherit it.
8. **Contained cleanup errors.** An exception from the exchange while removing extra split-layout triggers is alerted instead of propagating into your loop.
9. **A broken alert channel cannot break protection.** Every alert goes through `safe_notify`, which logs and swallows notifier errors, so a Telegram outage cannot skip the repair, the persist call or the steps after it.
10. **Zero-size entries are ignored** when looking for orphans, so an adapter that returns empty rows cannot cause a phantom adoption.
11. **Orphan stop rounding.** The emergency stop of an adopted orphan is rounded with the client's `price_to_precision` when the client has it, so the price sent to the exchange does not carry extra decimals.
12. **Exact size rounding.** `quantize_size` uses `Decimal`, so exact multiples of the step are kept (`0.3` with step `0.1` gives `0.3`, not `0.2`). It never returns more than the amount you pass in.

## Tested

What was checked, and how. Nothing here is claimed beyond this table.

| Check | Result |
|---|---|
| Automated tests (`pytest`, 98 tests, no network) | Pass on Python 3.9, 3.11 and 3.13. CI runs them on every push. |
| Test suite checked by breaking the logic on purpose | I removed each of these in turn and the tests failed every time: the dust rule, the grace period, the "could not look is not closed" skip, believing one "closed" reading, recognising the attached stop, the single placement retry, and the one-way ratchet. |
| Side-by-side run with my live bot's functions | About 6,000 stop-reconciliation scenarios and 4,000 watchdog traces (about 24,000 passes): identical exchange calls, stop state, trade fields, countdowns and ROI / PnL. Run before differences 11 and 12 were added; only the extra alerts (item 4) differed. The harness needs my live bot's source, which is private, so it is not in this repository. |
| Read-only run against a live Toobit account (December 2026, no open positions) | Passed. The original Toobit client connected and authenticated, reported exchange id `toobit`, and its position, open-order, protective-order and price-precision reads returned the expected structures. |

Not verified yet:

- Placing and cancelling real stop orders through this library on a live account. My live bot did this for months with the code this library was compared against.
- With no open orders on the test account, the fields of individual order records (`orderId`, `stopPrice`) were not inspected live.
- Any exchange other than Toobit. This repository contains no exchange adapters, so nothing here has been run on Binance, Bybit, Hyperliquid or any other venue.

To verify your own adapter, use `livecheck` (see above). Its report holds no keys or account ids.

## Known failure modes

Documented rather than hidden. Most are trade-offs my live bot lived with.

| Failure mode | Why it exists | What to do |
|---|---|---|
| Cancel-then-place leaves a short window with no stop | Required when the exchange still counts the old, larger stop against the reduced position | One retry is built in. Run `verify_and_sync_stop_loss` right after, as shown in the quick start. |
| Orphan adoption is one-shot | If the emergency stop cannot be placed you get an alert, not a retry | Call `verify_and_sync_stop_loss` periodically for adopted positions. |
| The adopted orphan's stop id is not recorded | The next reconciliation syncs it. A replacement before that can briefly leave two stops, which the reconciler then clears. | Nothing, but know it happens. |
| "Scorched earth" adoption cancels every order on the symbol, including stops you placed by hand | An unknown stop is treated as worse than none | Run the bot on a dedicated account or sub-account. |
| Grace period vs. quick re-entry | A position closed and re-opened in the same direction on the same symbol inside the 180 s grace period is read as "still open" | Lower `grace_seconds` if your strategy re-enters quickly, at the cost of weaker protection against false "closed" readings. |
| Reconciliation checks that stops exist and how many, not their price | If the cancel of the old stop and the placement of the new one both fail, a single surviving old trigger is accepted as healthy even though the bot meant to move it | `replace_stop` alerts on that failure. Compare the live stop price yourself if it matters to you. |
| The watchdog's cleanup uses `fetch_open_orders` | It may not list conditional orders on some venues, so a stop that never fired can survive a close the exchange performed | `WatchdogConfig(cancel_known_stops_on_close=True)` cancels the known stop ids after watchdog closes (off by default; my live bot did this only after its own closes). |
| ROI is approximate | Price move times one configured leverage value (my live bot used its leverage cap), no fees or funding | Use your own accounting for real PnL. |
| Persistence is yours | A plain `json.dump` can leave a truncated file after a crash | Write state to a temporary file and rename it. |
| `FakeExchange` is an illustration of the contract | It is not a model of any venue's matching engine | Verify with `livecheck` on your real adapter. |

## Services

If you run a live futures bot and want it made safer, I take small fixed-scope projects.

| Offer | What you get | Price |
|---|---|---|
| Bot safety audit | A written review of your stop-loss, break-even, order-sizing, exchange-error handling and state-recovery logic against the failure modes above, with prioritised fixes | from USD 150 |
| Audit + critical fixes | The audit, plus the most dangerous problems it finds (for example price or size rounding and emergency stops) fixed and tested in your code | from USD 250 |
| Safety package | The fixes implemented and tested, plus a reconciliation and watchdog layer wired into your bot | from USD 500 |
| Exchange adapter | An adapter for your exchange, written from its public API documentation | quoted per project |

Adapters for other exchanges are written from public API documentation and verified by you running the included `livecheck` on your own account, so your API keys never leave your machine. I work from the code you share and never need your keys. Scope, price and turnaround are agreed in writing before work starts.

Contact: Telegram [@alipydev](https://t.me/alipydev) or X [@alipydev](https://x.com/alipydev). Bugs in this library: please open an issue.

## Disclaimer

Educational software, provided as is, with no warranty. Trading leveraged futures can lose more than you expect. Nothing here is financial advice. Test every change on testnet or with minimal size before it touches real funds.

## License

MIT. Copyright (c) 2026 alipydev.
