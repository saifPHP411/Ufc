from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collect_data import candles, live_book, stream
from engine import CLOSED, OPEN, SETTLED, timestamp

OBSERVED = timestamp("2026-11-21T15:18:05Z")
TICKER = "KXUFCMOV-26NOV21YOUMIT-YOUSUB"
FIGHT = "KXUFCMOV-26NOV21YOUMIT"
OPEN_MARKET = {
    "ticker": TICKER, "event_ticker": FIGHT, "status": "active",
    "close_time": "2026-11-21T15:21:20Z", "custom_strike": {"Method": "Submission"},
    "yes_bid_dollars": "0.1525", "yes_ask_dollars": "0.1560",
    "yes_bid_size_fp": "10.50", "yes_ask_size_fp": "4.00",
}


class CollectorTests(TestCase):
    def test_live_snapshot_reuses_true_public_sizes_and_receipt_clock(self):
        book = live_book(OPEN_MARKET, OBSERVED)
        self.assertEqual((book.status, book.time), (OPEN, OBSERVED))
        self.assertEqual((book.bid, book.ask_size), (Decimal("0.1525"), Decimal("4.00")))

    def test_not_executable_after_close_and_records_fractional_settlement(self):
        later = timestamp("2026-11-21T15:28:00Z")
        self.assertEqual(live_book(OPEN_MARKET, later).status, CLOSED)
        closed = {**OPEN_MARKET, "status": "finalized", "settlement_value_dollars": "0.4400"}
        book = live_book(closed, later)
        self.assertEqual((book.status, book.settlement, book.bid), (SETTLED, Decimal("0.44"), None))

    def test_real_bar_filter_uses_preclose_bars_only(self):
        close = int(timestamp(OPEN_MARKET["close_time"]).timestamp())
        fields = {"yes_bid": {"close_dollars": "0.21"}, "yes_ask": {"close_dollars": "0.33"},
                  "price": {"close_dollars": "0.22"}, "volume_fp": "10.00"}
        reply = {"markets": [{"market_ticker": TICKER, "candlesticks": [
            {"end_period_ts": close - 60, **fields}, {"end_period_ts": close + 5, **fields}
        ]}]}
        with patch("collect_data.request", return_value=reply):
            result = list(candles([OPEN_MARKET], 10))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["ask_close"], "0.33")
        self.assertNotIn("ask_size", result[0])

    def test_empty_market_list_writes_no_tradable_rows(self):
        with TemporaryDirectory() as directory, patch("collect_data.markets", return_value=iter(())):
            output = Path(directory)
            status = stream(SimpleNamespace(seconds=1, interval=1, probe=True, out=output))
            self.assertEqual(status, 0)
            self.assertIn("NO_TWO_SIDED_DEPTH", (output / "summary.json").read_text())
            self.assertEqual(len((output / "quotes.csv").read_text().splitlines()), 1)
