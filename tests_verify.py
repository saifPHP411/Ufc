import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from verify import digest, evaluate


class VerificationTests(TestCase):
    def test_reports_missing_inputs(self):
        with TemporaryDirectory() as folder:
            result = evaluate(Path(folder))
        self.assertEqual(result["verdict"], "BLOCKED")
        self.assertEqual(set(result["missing"]), {"config.json", "manifest.json", "quotes.csv", "signals.csv"})

    def test_positive_small_sample_does_not_verify(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            self.make_small_dataset(data)
            result = evaluate(data)
        self.assertEqual(result["verdict"], "INSUFFICIENT_SAMPLE")
        self.assertTrue(result["checks"]["primary_net_positive"])
        self.assertTrue(result["checks"]["primary_profit_factor_at_least_1_20"])
        self.assertFalse(result["checks"]["sample_enough"])

    def test_rejects_input_changed_after_freeze(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            self.make_small_dataset(data)
            (data / "quotes.csv").write_text("modified", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                evaluate(data)

    def test_rejects_holdout_before_freeze(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            self.make_small_dataset(data, frozen_at="2026-01-02T12:00:00Z")
            with self.assertRaisesRegex(ValueError, "must follow training"):
                evaluate(data)

    def make_small_dataset(self, data, frozen_at="2026-01-01T12:00:00Z"):
        red, blue = "KXUFCMOV-EXAMPLE-REDSUB", "KXUFCMOV-EXAMPLE-BLUESUB"
        (data / "config.json").write_text(json.dumps({"fights": [
            {"fight_id": "example", "red": red, "blue": blue, "red_name": "Example Red", "blue_name": "Example Blue"},
        ]}), encoding="utf-8")
        with (data / "quotes.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["time", "fight_id", "ticker", "status", "bid", "ask", "bid_size", "ask_size", "settlement"])
            for second in (0, 10, 20, 30, 31, 32, 33, 34, 40, 50):
                for ticker in (red, blue):
                    bid, ask = ("0.50", "0.54") if ticker == red and second in (33, 34) else ("0.28", "0.30")
                    writer.writerow([f"2026-01-02T10:00:{second:02d}Z", "example", ticker, "open", bid, ask, 20, 20, ""])
            for ticker in (red, blue):
                writer.writerow(["2026-01-02T10:00:52Z", "example", ticker, "settled", "", "", "", "", "0"])
        with (data / "signals.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["event_time", "available_time", "fight_id", "red_score", "blue_score"])
            for second in range(0, 51, 5):
                stamp = f"2026-01-02T10:00:{second:02d}Z"
                writer.writerow([stamp, stamp, "example", "0.95" if second == 0 else "0.10", "0.01"])
        (data / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "kind": "historical", "quote_source": "test fixture",
            "signal_source": "test fixture", "universe": "test fixture", "clock_alignment": "test fixture",
            "training_ended_at": "2026-01-01T00:00:00Z", "frozen_at": frozen_at,
            "evaluation_start": "2026-01-02T00:00:00Z", "evaluation_end": "2026-01-03T00:00:00Z",
            "bouts": [{"fight_id": "example", "card_id": "card-1", "start": "2026-01-02T10:00:00Z",
                       "end": "2026-01-02T10:00:50Z"}],
            "sha256": {name: digest(data / name) for name in ("config.json", "quotes.csv", "signals.csv")},
        }), encoding="utf-8")
