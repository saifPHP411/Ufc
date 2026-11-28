from datetime import timedelta
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from engine import iso, timestamp
from trade_latency import measure, print_series

EPOCH = timestamp("2026-11-21T18:00:00Z")
TICKER = "KXUFCMOV-EXAMPLE-REDSUB"


def at(seconds):
    return EPOCH + timedelta(seconds=seconds)


def trade(trade_id, seconds, price, qty, block=False):
    return {"trade_id": trade_id, "ticker": TICKER, "created_time": iso(at(seconds)),
            "yes_price_dollars": price, "count_fp": qty, "is_block_trade": block}


class TradeLatencyTests(TestCase):
    def test_uses_causal_reference_and_bounded_post_delay_print(self):
        time = list(map(at, [0, 7, 10, 19, 39, 40, 55]))
        prices = list(map(D, [".20", ".20", ".28", ".28", ".10", ".25", ".20"]))
        triggers, report = measure(time, prices, at(56))
        self.assertEqual(triggers, [(at(10), D(".28"), D(".08"))])
        self.assertEqual(report[10]["observed"], [])
        self.assertEqual(report[30]["observed"], [(D("-.03"), False)])
        self.assertEqual(report[45]["observed"], [(D("-.08"), True)])
        self.assertEqual(report[60]["before_close"], 0)

    def test_rejects_a_stale_reference_and_excludes_exact_close(self):
        prices = list(map(D, [".20", ".26", ".25"]))
        self.assertEqual(measure(list(map(at, [0, 16, 46])), prices, at(50))[0], [])
        _, report = measure(list(map(at, [0, 10, 40])), prices, at(40))
        self.assertEqual(report[30]["before_close"], 0)
        self.assertEqual(report[30]["observed"], [])

    @patch("trade_latency.paginate")
    def test_combines_cutoff_sources_and_groups_simultaneous_prints(self, pages):
        duplicate = trade("match-1", 10, ".20", "3")
        pages.side_effect = [
            [duplicate, trade("block", 9, ".90", "10", block=True)],
            [duplicate, trade("match-2", 10, ".60", "1"), trade("closed", 20, ".99", "10")],
        ]
        count, times, prices = print_series(TICKER, at(0), at(20), at(10))
        self.assertEqual([call.args[0] for call in pages.call_args_list],
                         ["/historical/trades", "/markets/trades"])
        self.assertEqual((count, times, prices), (2, [at(10)], [D(".30")]))
