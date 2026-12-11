# Writing an exchange adapter

stoploss-reconciler never imports an exchange SDK. Everything it needs from an exchange goes through the `ExchangeClient` interface in [`protocols.py`](../src/stoploss_reconciler/protocols.py). An adapter is a thin class that gives the library those methods, usually on top of ccxt or the exchange's own REST client.

This guide lists what to implement, the rules each method must follow, the mistakes that cost money in live bots, and how to check the result before real funds are involved.

## 1. What to implement

You only need the methods for the features you use.

| Method | Used by |
|---|---|
| `fetch_all_positions()` | watchdog |
| `fetch_open_positions(symbol)` | watchdog (final sweep of a closed trade) |
| `fetch_open_orders(symbol)` | watchdog (cleanup, orphan adoption) |
| `cancel_order(order_id, symbol)` | `replace_stop`, watchdog, `cancel_leftover_stops` |
| `close_position_safe(symbol)` | watchdog (dust sweep, leftovers) |
| `fetch_last_exit_price(symbol)` | watchdog (exit price for PnL) |
| `create_stop_loss_order(symbol, side, quantity, stop_price)` | reconciler, `replace_stop`, watchdog |
| `get_protective_orders(symbol)` | reconciler, `SPLIT` layout |
| `cancel_stop_triggers_except(symbol, keep_order_id)` | reconciler, `SPLIT` layout |
| `get_active_stop_orders(symbol)` | reconciler, `UNIFIED` layout |
| `cleanup_stop_orders(symbol)` | reconciler, `UNIFIED` layout |
| `cancel_hidden_stops(symbol)` (optional) | watchdog, while adopting an orphan |
| `price_to_precision(symbol, price)` (optional) | watchdog (rounds the orphan emergency stop), your own code that calls the guards |
| `min_order_amount(symbol)` (optional) | your own code that calls the guards |

Which layout? If your exchange returns every stop in one list, use `UNIFIED`. If the stop attached to the entry order and independent trigger orders live in two places, use `SPLIT`. Mixing them up makes every position look unprotected, so check this first.

## 2. Rules for each method

**Positions** are dicts with the same shape everywhere:

```python
{"symbol": "BTC/USDT:USDT", "side": "long", "size": 0.01, "entry_price": 65000.0}
```

- `side` is exactly `"long"` or `"short"` (lowercase). Translate from `BUY`/`SELL`, `net` or whatever your exchange says.
- `symbol` is one string format, used in every call and every position. `BTCUSDT` and `BTC/USDT:USDT` are different symbols to the library.
- `size` is greater than zero and in the same unit you pass as `quantity` to `create_stop_loss_order`.

**`fetch_all_positions`**
- Return only open positions (`size > 0`).
- Return `None` when the exchange cannot answer (timeout, maintenance, funding settlement). Raising has the same effect: the watchdog skips that pass.
- Return `[]` only when there really are no positions. An empty list on an error would make the watchdog believe trades are closed.

**`fetch_open_positions(symbol)`**: the same list, for one symbol (it may be empty).

**`fetch_open_orders(symbol)`**: a list of dicts that each carry an id under `id`, `orderId` or `clientOrderId`. Some venues do not list conditional (trigger) orders here. That is fine, but it is why the library also cancels known stop ids explicitly.

**`cancel_order(order_id, symbol)`**: must **not** raise when the order is already gone. The library cancels stale ids on purpose and relies on this.

**`close_position_safe(symbol)`**: close the position at market. Make it reduce-only so that it can never open a reverse position.

**`fetch_last_exit_price(symbol)`**: the price of the last closing fill as a float, or `None` if the exchange cannot tell. With `None` the watchdog falls back to the stop price.

**`create_stop_loss_order(symbol, side, quantity, stop_price)`**
- `side` is the **position** side (`"long"` or `"short"`), not the order side. Your adapter turns it into the closing direction (a stop for a long is a sell).
- The order must be reduce-only or closing, so that a triggered stop can never open a position.
- Round `stop_price` to the market's price precision inside this method before you send it. Callers are not required to pass a rounded price: the watchdog rounds its emergency orphan stop only when your client has `price_to_precision`. `quantity` is the remaining position size; round it down to the market step (see `quantize_size`).
- Return the created order (a dict with `id`, `orderId` or `clientOrderId`, or a bare id) or `None` when the exchange refused it. Swallow ordinary rejections and return `None`; the library retries or alerts.

**`get_protective_orders(symbol)`** (`SPLIT`):

```python
{
    "triggers": [{"orderId": "123", "stopPrice": 64000.0}],  # independent stops placed by the bot
    "attached": [{"orderId": "99"}],                          # stop attached to the entry order
}
```

Both keys must be lists (empty is fine). Items in `triggers` need `orderId` and `stopPrice` (a float or a numeric string).

**`cancel_stop_triggers_except(symbol, keep_order_id)`** (`SPLIT`): cancel every managed trigger on the symbol except `keep_order_id`. Never cancel the attached stop.

**`get_active_stop_orders(symbol)`** (`UNIFIED`): a list of the active stop orders; each item carries `stop_id` or `id`.

**`cleanup_stop_orders(symbol)`** (`UNIFIED`): cancel every active stop order on the symbol.

**`cancel_hidden_stops(symbol)`** (optional): cancel stop orders that `fetch_open_orders` does not list. The watchdog calls it, if present, when it adopts an orphan position.

**Notifier**: any object with `async notify_error(category, message)`. A failing notifier never stops the protection logic (`safe_notify` swallows its errors).

## 3. Skeleton

Copy it, fill in the bodies, and keep the contracts above in mind. It is a template, not a working adapter for any venue.

```python
from typing import Any, Dict, List, Optional


class MyExchangeClient:
    """Adapter skeleton for the SPLIT layout. Replace every `...` with real calls."""

    async def fetch_all_positions(self) -> Optional[List[Dict[str, Any]]]:
        # None on timeout or maintenance. [] only when truly flat. size > 0 only.
        ...

    async def fetch_open_positions(self, symbol: str) -> List[Dict[str, Any]]:
        ...

    async def fetch_open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        ...

    async def cancel_order(self, order_id: Any, symbol: str) -> Any:
        # Must not raise if the order is already gone.
        ...

    async def close_position_safe(self, symbol: str) -> Any:
        # Reduce-only market close.
        ...

    async def fetch_last_exit_price(self, symbol: str) -> Optional[float]:
        ...

    async def create_stop_loss_order(
        self, symbol: str, side: str, quantity: float, stop_price: float
    ) -> Any:
        # `side` is the POSITION side. Place a reduce-only stop in the closing
        # direction. Return the order (or its id), or None if refused.
        ...

    async def get_protective_orders(self, symbol: str) -> Dict[str, List[Dict[str, Any]]]:
        # {"triggers": [{"orderId": ..., "stopPrice": ...}], "attached": [...]}
        ...

    async def cancel_stop_triggers_except(self, symbol: str, keep_order_id: str) -> Any:
        ...

    # Optional helpers
    async def cancel_hidden_stops(self, symbol: str) -> Any:
        ...

    def price_to_precision(self, symbol: str, price: float) -> float:
        ...
```

For the `UNIFIED` layout, replace the last two required methods with `get_active_stop_orders` and `cleanup_stop_orders`. `stoploss_reconciler.testing.FakeExchange` is a small, tested, in-memory example of the whole contract; reading it is the quickest way to see the expected behaviour.

## 4. What goes wrong in practice

- **`None` versus `[]`.** Returning `[]` when the positions call failed is the most dangerous mistake. Return `None`.
- **Symbol or side naming.** If your adapter says `BTCUSDT` and your own records say `BTC/USDT:USDT`, every position looks like an orphan and every trade looks closed. The dry run below catches this when the account has open positions.
- **Position side versus order side.** A stop for a long is a sell. Pass the position side in, convert inside the adapter.
- **Stops that are invisible.** Conditional orders may be missing from `fetch_open_orders`, and closing a position may not cancel them. Expect leftovers and cancel by id.
- **Rounding.** Round prices with the exchange's price precision and sizes down to the market step. A stop that is rejected for precision leaves a position naked.
- **Hedge and one-way modes.** Make sure the position side and your closing orders agree with the account mode.
- **Blocking calls.** A synchronous SDK (ccxt, for example) must not block the event loop. Wrap its calls with `asyncio.to_thread`.
- **Rate limits.** The watchdog polls every few seconds. Fetch all positions in one call and cache market data.
- **Settling time.** The exchange needs a moment after a cancel before a new stop is accepted. The `settle_seconds` options exist for that.

## 5. Verify before real funds

1. **Dry run** (reads only; every write is blocked and recorded):

   ```bash
   python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client
   ```

   `make_client` is a function that returns your adapter (it may be async). When the account has open positions, the dry run fails loudly if symbol or side formats disagree with what the watchdog expects. On an empty account it can only check that the positions call works.

2. **Tiny live check** (optional). Open the smallest position the exchange allows yourself, then:

   ```bash
   python -m stoploss_reconciler.livecheck --client mypackage.exchange:make_client \
       --live --symbol "BTC/USDT:USDT" --price 65000 --confirm "PLACE REAL ORDERS" --close --report report.txt
   ```

   It places stops 5-7 % away from the market on the safe side, replaces one, creates a duplicate on purpose to see it healed, and cancels everything it created. It refuses to run when there is no open position, when `--price` is more than 50 % away from the entry, or when managed stops already exist on the symbol. Use `--layout unified` for a single stop list. The report holds no keys or account ids.

3. **Read the report** before you trust the adapter, and run it again after any change to the adapter.

## Checklist

- [ ] Positions: `size > 0` only, `None` on error, `[]` only when flat.
- [ ] One symbol format and lowercase `long` / `short` everywhere.
- [ ] `cancel_order` does not raise for an order that is already gone.
- [ ] `create_stop_loss_order` takes the position side, is reduce-only, returns an order or `None`.
- [ ] Layout chosen to match how your exchange lists stops.
- [ ] Prices and sizes rounded to the market.
- [ ] Dry run passes on your real account.
