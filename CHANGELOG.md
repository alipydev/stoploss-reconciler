# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-12-12

First public release.

### Added
- `verify_and_sync_stop_loss`: reconciles the stops of a position with the exchange for the `SPLIT` (attached stop plus managed triggers) and `UNIFIED` (single list) layouts.
- `replace_stop`: the cancel, wait, place, retry-once, alert protocol for moving a stop.
- `PositionWatchdog`: orphan adoption, closed-position detection with a grace period, dust sweep, and per-symbol `TradeLocks`.
- Pure safety gates in `guards`: one-way ratchet, break-even target, wrong-side clamp, minimum change, minimum gap, below-exchange-minimum.
- `quantize_size`, `get_order_id`, `cancel_leftover_stops`, `safe_notify`.
- `livecheck`: a dry run that blocks every write, and an opt-in tiny live check, for verifying your own exchange adapter.
- `FakeExchange`, `FakeClock` and `RecordingNotifier` for tests, a demo, 98 tests, and `docs/writing-an-adapter.md`.

### Verified
- 98 automated tests (Python 3.9, 3.11, 3.13) and a side-by-side comparison with my live bot's functions; details under "Tested" in the README.
- A read-only run against a live Toobit account. Placing and cancelling real stops through this library on a live account is not verified yet.

[Unreleased]: https://github.com/alipydev/stoploss-reconciler/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/alipydev/stoploss-reconciler/releases/tag/v0.1.0
