"""Stop-loss reconciliation and position watchdog for crypto futures bots."""
from .guards import (
    below_exchange_minimum,
    breakeven_target,
    clamp_to_correct_side,
    has_safe_gap,
    is_meaningful_change,
    is_safe_breakeven_update,
    post_tp_stop,
    propose_breakeven,
    ratchet,
)
from .orders import cancel_leftover_stops, get_order_id
from .protocols import ExchangeClient, Notifier, NullNotifier, safe_notify
from .reconcile import Outcome, ProtectionLayout, verify_and_sync_stop_loss
from .sizing import quantize_size
from .stop_update import ReplaceResult, replace_stop
from .watchdog import (
    CloseResult,
    PositionWatchdog,
    TradeLocks,
    WatchdogConfig,
    compute_close_result,
)

__version__ = "0.1.0"

__all__ = [
    "CloseResult", "ExchangeClient", "Notifier", "NullNotifier", "Outcome",
    "PositionWatchdog", "ProtectionLayout", "ReplaceResult", "TradeLocks",
    "WatchdogConfig", "below_exchange_minimum", "breakeven_target",
    "cancel_leftover_stops", "clamp_to_correct_side", "compute_close_result",
    "get_order_id", "has_safe_gap", "is_meaningful_change",
    "is_safe_breakeven_update", "post_tp_stop", "propose_breakeven", "quantize_size", "ratchet",
    "replace_stop", "safe_notify", "verify_and_sync_stop_loss",
]
