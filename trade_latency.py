"""Measure real printed-trade availability after UFC submission market repricing."""

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import json
from math import ceil, floor
from pathlib import Path
from statistics import median
import sys
from threading import Lock
import time
from urllib.error import HTTPError

from bot import API, SERIES, get, is_submission, now, positive, write_json
from collect_data import markets, request
from engine import ONE, ZERO, iso, number, timestamp

DELAYS = (10, 30, 45, 60)
LOOKBACK = timedelta(seconds=10)
STALE_REFERENCE = timedelta(seconds=5)
COOLDOWN = timedelta(seconds=60)
MOVE = Decimal("0.05")
FOLLOWUP = timedelta(seconds=5)


class TradeRequests:
    def __init__(self):
        self.lock = Lock()
        self.next_time = 0.0

    def __call__(self, path, **params):
        for attempt in range(6):
            with self.lock:
                time.sleep(max(0, self.next_time - time.monotonic()))
                self.next_time = time.monotonic() + 1
            try:
                return get(path, **params)
            except OSError as error:
                if attempt == 5 or (isinstance(error, HTTPError) and error.code not in {429, 500, 502, 503, 504}):
                    raise
                retry = error.headers.get("Retry-After", "") if isinstance(error, HTTPError) else ""
                backoff = min(90, int(retry)) if retry.isdigit() else min(60, 10 * (attempt + 1))
                with self.lock:
                    self.next_time = max(self.next_time, time.monotonic() + backoff)


trade_request = TradeRequests()


def paginate(path, field, **params):
    seen = set()
    while True:
        fetch = trade_request if field == "trades" else request
        response = fetch(path, **params)
        yield from response[field]
        cursor = response.get("cursor")
        if not cursor:
            return
        if cursor in seen:
            raise ValueError(f"Pagination returned a repeated cursor for {path}.")
        seen.add(cursor)
        params["cursor"] = cursor


def settled_markets(start, end, cutoff):
    candidates = {}
    if start < cutoff:
        for item in paginate("/historical/markets", "markets", series_ticker=SERIES, limit=1000):
            if is_submission(item) and item.get("settlement_ts"):
                at = timestamp(item["settlement_ts"])
                if start <= at <= end:
                    candidates[item["ticker"]] = item
    if end >= cutoff:
        for _, item in markets(series_ticker=SERIES, status="settled",
                               min_settled_ts=floor(max(start, cutoff).timestamp()),
                               max_settled_ts=ceil(end.timestamp())):
            if is_submission(item) and item.get("settlement_ts") and start <= timestamp(item["settlement_ts"]) <= end:
                candidates[item["ticker"]] = item
    return sorted(candidates.values(), key=lambda item: item["ticker"])


def print_series(ticker, start, end, cutoff):
    endpoints = []
    if start < cutoff:
        endpoints.append(("/historical/trades", start, min(end, cutoff)))
    if end >= cutoff:
        endpoints.append(("/markets/trades", max(start, cutoff), end))
    trades = {}
    for endpoint, minimum, maximum in endpoints:
        for row in paginate(endpoint, "trades", ticker=ticker, limit=1000,
                            min_ts=floor(minimum.timestamp()) - 1,
                            max_ts=ceil(maximum.timestamp()), is_block_trade="false"):
            when = timestamp(row["created_time"])
            if start <= when < end and not row.get("is_block_trade") and row["ticker"] == ticker:
                price = number(row["yes_price_dollars"], maximum=ONE)
                qty = number(row["count_fp"])
                if ZERO < price < ONE and qty:
                    trades[row["trade_id"]] = when, price, qty
    values = defaultdict(lambda: [ZERO, ZERO])
    for when, price, qty in trades.values():
        values[when][0] += price * qty
        values[when][1] += qty
    times = sorted(values)
    return len(trades), times, [values[t][0] / values[t][1] for t in times]


def measure(times, prices, close):
    detection = []
    for index, (when, price) in enumerate(zip(times, prices)):
        if detection and when - detection[-1][0] < COOLDOWN:
            continue
        reference = bisect_right(times, when - LOOKBACK, hi=index) - 1
        if reference < 0 or when - LOOKBACK - times[reference] > STALE_REFERENCE:
            continue
        change = price - prices[reference]
        if change >= MOVE:
            detection.append((when, price, change))

    result = {seconds: {"before_close": 0, "observed": []} for seconds in DELAYS}
    for when, price, change in detection:
        for delay, metric in result.items():
            ready = when + timedelta(seconds=delay)
            if ready >= close:
                continue
            metric["before_close"] += 1
            hit = bisect_left(times, ready)
            if hit < len(times) and times[hit] < close and times[hit] - ready <= FOLLOWUP:
                drift = prices[hit] - price
                metric["observed"].append((drift, drift <= -change / 2))
    return detection, result


def collect_market(market, minutes, cutoff):
    start, close = timestamp(market["open_time"]), timestamp(market["close_time"])
    start = max(start, close - timedelta(minutes=minutes))
    prints, times, prices = print_series(market["ticker"], start, close, cutoff)
    detection, result = measure(times, prices, close)
    return prints, len(detection), result


def pct(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def analyze(start, end, minutes):
    cutoffs = request("/historical/cutoff")
    catalog = settled_markets(start, end, timestamp(cutoffs["market_settled_ts"]))
    if not catalog:
        raise ValueError("No settled UFC submission markets in that window.")
    trade_cutoff = timestamp(cutoffs["trades_created_ts"])
    counts = {seconds: {"before_close": 0, "observed": []} for seconds in DELAYS}
    prints = moves = active = markets_with_moves = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(collect_market, m, minutes, trade_cutoff) for m in catalog]
        for i, future in enumerate(futures, 1):
            count, detected, sample = future.result()
            prints += count
            moves += detected
            active += bool(count)
            markets_with_moves += bool(detected)
            for seconds, info in sample.items():
                counts[seconds]["before_close"] += info["before_close"]
                counts[seconds]["observed"].extend(info["observed"])
            if i % 25 == 0:
                print(f"Read {i} of {len(catalog)} contracts.", file=sys.stderr, flush=True)

    delays = []
    for seconds, info in counts.items():
        observed = info["observed"]
        delays.append({
            "delay_seconds": seconds, "past_final_close": moves - info["before_close"],
            "observed_followup_within_5s": len(observed), "followup_pct_of_all_moves": pct(len(observed), moves),
            "median_followup_change_cents_vs_trigger": (
                round(float(100 * median(drift for drift, _ in observed)), 2) if observed else None),
            "half_retraced_pct_of_followups": pct(sum(retraced for _, retraced in observed), len(observed)),
        })
    return {
        "scope": "trade_tape_diagnostic", "source": API, "window_start": iso(start), "window_end": iso(end),
        "minutes_before_market_close": minutes, "submission_contracts": len(catalog),
        "bouts": len({market["event_ticker"] for market in catalog}), "contracts_with_prints": active,
        "contracts_with_detected_moves": markets_with_moves, "observed_non_block_trades": prints,
        "upward_move_triggers": moves, "delays": delays,
        "limitations": [
            "Triggers use exchange trade prices and can be correlated within a bout.",
            "Pre-close market windows are based on contract metadata, not the live fight clock.",
            "Trade prints do not establish executable depth, fills, vision signal performance, or P&L.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", help="Inclusive UTC settlement window end, default now.")
    parser.add_argument("--days", type=positive, default=28)
    parser.add_argument("--minutes", type=positive, default=20)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        end = timestamp(args.end) if args.end else now()
        report = analyze(end - timedelta(days=args.days), end, args.minutes)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.out, report)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Trade data error: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
