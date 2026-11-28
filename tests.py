from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

from bot import snapshot
from engine import (
    BOOK_FIELDS, SIGNAL_FIELDS, Book, Signal, Fight, Settings, CLOSED, OPEN, SETTLED,
    load_config, rows, run, timestamp,
)

EPOCH = timestamp("2026-01-01T10:00:00Z")
FIGHT = Fight("test", "RED", "BLUE", "Red Name", "Blue Name")
SETTINGS = Settings()
EXAMPLES = Path(__file__).parent / "examples"


def time(seconds):
    return EPOCH + timedelta(seconds=seconds)


def signal(seconds, score, available=None, blue="0"):
    return Signal(time(seconds), time(seconds if available is None else available),
                  FIGHT.fight_id, D(score), D(blue))


def book(seconds, bid="0.28", ask="0.30", size="20", ticker="RED"):
    return Book(time(seconds), FIGHT.fight_id, ticker, OPEN, D(bid), D(ask), D(size), D(size))


class ReplayTests(TestCase):
    def test_default_delay_sweep(self):
        fights, settings = load_config(EXAMPLES / "config.synthetic.json")
        books = rows(EXAMPLES / "quotes.synthetic.csv", BOOK_FIELDS, Book.from_row)
        signals = rows(EXAMPLES / "signals.synthetic.csv", SIGNAL_FIELDS, Signal.from_row)
        result = [run(fights, settings, books, signals, delay) for delay in (0, 10, 30, 45, 60)]
        self.assertEqual([row["closed_trades"] for row in result], [1, 1, 1, 0, 0])
        self.assertGreater(D(result[0]["realized_net"]), 0)
        self.assertGreater(D(result[1]["realized_net"]), 0)
        self.assertLess(D(result[2]["realized_net"]), 0)
        self.assertTrue(result[0]["trades"][0]["entry_time"].endswith("10:00:02Z"))
        self.assertEqual(result[2]["trades"][0]["reason"], "stop")

    def test_no_same_timestamp_or_prearrival_fill(self):
        books = [book(2), book(5), book(5.1), book(6)]
        report = run([FIGHT], SETTINGS, books, [signal(0, "0.90", available=5)], 0)
        self.assertTrue(report["fights"]["test"]["open_position"]["entry_time"].endswith("10:00:06Z"))

    def test_processing_time_is_on_top_of_modeled_feed_delay(self):
        quotes = [book(30), book(31), book(32)]
        report = run([FIGHT], SETTINGS, quotes, [signal(0, "0.95")], 30, processing_ms=1000)
        self.assertTrue(report["fights"]["test"]["open_position"]["entry_time"].endswith("10:00:32Z"))

    def test_exit_requires_real_depth_and_follows_settlement(self):
        books = [book(1), book(2, "0.05", "0.10", "1"),
                 Book(time(3), "test", "RED", CLOSED), book(4, "0.05", "0.10", "1"),
                 Book(time(10), "test", "RED", SETTLED, settlement=D("0.37"))]
        report = run([FIGHT], SETTINGS, books, [signal(0, "0.97")], 0)
        self.assertEqual(report["trades"][0]["reason"], "settlement")
        self.assertEqual(D(report["trades"][0]["exit_price"]), D("0.37"))
        self.assertEqual(D(report["trades"][0]["exit_fee"]), 0)

    def test_execution_lag_applies_to_exit(self):
        books = [book(1), book(2, "0.50", "0.55"), book(2.2, "0.55", "0.60"),
                 book(2.6, "0.35", "0.40")]
        report = run([FIGHT], SETTINGS, books, [signal(0, "0.97")], 0)
        self.assertEqual(report["trades"][0]["reason"], "target")
        self.assertEqual(D(report["trades"][0]["exit_price"]), D("0.34"))

    def test_risk_reserves_open_cost_and_does_not_reset_with_new_signal(self):
        settings = replace(SETTINGS, cooldown_seconds=0)
        books = [book(1), book(2, "0.02", "0.04"), book(3, "0.02", "0.04"),
                 book(5), book(6, "0.02", "0.04"), book(7, "0.02", "0.04"), book(9)]
        signals = [signal(t, score) for t, score in
                   [(0, "0.95"), (3.1, "0.10"), (4, "0.96"), (7.1, "0.10"), (8, "0.95")]]
        report = run([FIGHT], settings, books, signals, 0)
        state = report["fights"]["test"]
        self.assertEqual(report["closed_trades"], 2)
        self.assertGreater(D(state["open_cost"]), 0)
        self.assertLessEqual(D(state["loss_used"]) + D(state["open_cost"]), 10)
        self.assertGreaterEqual(D(report["net_if_all_open_settle_zero"]), -10)

    def test_nonfinite_scores_and_duplicate_quotes_rejected(self):
        with self.assertRaises(ValueError):
            Signal.from_row({"event_time": "2026-01-01T10:00:00Z",
                             "available_time": "2026-01-01T10:00:00Z",
                             "fight_id": "test", "red_score": "NaN", "blue_score": "0.1"})
        with self.assertRaises(ValueError):
            run([FIGHT], SETTINGS, [book(0), book(0)], [], 0)

    @patch("bot.get")
    @patch("bot.now", return_value=EPOCH)
    def test_kalshi_ask_uses_opposite_bid_and_size(self, _now, get):
        get.side_effect = [
            {"market": {"status": "active", "close_time": "2026-01-01T12:00:00Z"}},
            {"orderbook_fp": {"yes_dollars": [["0.2250", "7.00"]],
                              "no_dollars": [["0.7425", "3.50"]]}},
        ]
        quote = snapshot("test", "RED", 1000)
        self.assertEqual((quote.bid, quote.ask, quote.bid_size, quote.ask_size),
                         (D("0.225"), D("0.2575"), D(7), D("3.5")))

    @patch("bot.get")
    @patch("bot.now", return_value=EPOCH)
    def test_close_and_partial_settlement(self, _now, get):
        get.side_effect = [
            {"market": {"status": "active", "close_time": "2026-01-01T10:00:00Z"}},
            {"market": {"status": "finalized", "settlement_value_dollars": "0.5138"}},
        ]
        self.assertEqual(snapshot("test", "RED", 1000).status, CLOSED)
        self.assertEqual(snapshot("test", "BLUE", 1000).settlement, D("0.5138"))
        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    main()
