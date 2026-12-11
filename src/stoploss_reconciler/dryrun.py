"""A client wrapper that can look but cannot touch.

``DryRunClient`` forwards the read-only calls to the real client and
swallows every call that would change something on the exchange, recording
it in ``blocked`` instead. Any other attribute is refused, so a method that
was forgotten in the lists below can never reach the exchange by accident.
"""
from __future__ import annotations

from typing import Any, Callable, List, Tuple

READ_METHODS = frozenset({
    "fetch_all_positions",
    "fetch_open_positions",
    "fetch_open_orders",
    "get_protective_orders",
    "get_active_stop_orders",
    "fetch_last_exit_price",
    "price_to_precision",
    "min_order_amount",
})

WRITE_METHODS = frozenset({
    "create_stop_loss_order",
    "cancel_order",
    "cancel_hidden_stops",
    "cancel_stop_triggers_except",
    "cleanup_stop_orders",
    "close_position_safe",
})


class DryRunClient:
    def __init__(self, client: Any) -> None:
        self._client = client
        self.blocked: List[Tuple[str, tuple]] = []

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in READ_METHODS:
            return getattr(self._client, name)
        if name in WRITE_METHODS:
            async def blocked(*args: Any, **kwargs: Any) -> None:
                self.blocked.append((name, args))
                return None

            return blocked
        raise AttributeError(f"{name!r} is not available on a dry-run client")
