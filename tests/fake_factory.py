"""Factory used by the CLI test: a client with one naked long position."""
from stoploss_reconciler.testing import FakeExchange


def make_client():
    ex = FakeExchange()
    ex.add_position("BTCUSDT", "long", 0.01, 65000.0)
    return ex
