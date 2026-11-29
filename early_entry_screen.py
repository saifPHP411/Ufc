"""Screen approximate UFC entry windows with one-minute Kalshi quote bars."""

import argparse
from datetime import timedelta
from decimal import Decimal
import json
from math import ceil, floor
from pathlib import Path
from urllib.error import HTTPError

from bot import SERIES, market_path, write_json
from collect_data import request
from engine import ONE, Settings, iso, number, timestamp
from verify import INPUT_BUFFER_MS, PRIMARY_DELAY, STRESS_DELAY

MINUTE_SECONDS = 60


def minute_ends(start, finish):
    """Include both adjacent bars at exact minute boundaries."""
    first = ceil(start.timestamp() / MINUTE_SECONDS) * MINUTE_SECONDS
    last = (floor(finish.timestamp() / MINUTE_SECONDS) + 1) * MINUTE_SECONDS
    return range(first, last + 1, MINUTE_SECONDS)


def quote_extreme(bar, side, extreme):
    value = bar.get(side, {}).get(extreme + "_dollars")
    if value is None or value == "":
        return None
    return number(value, maximum=ONE)


def gate_result(entry_bars, settings):
    lows = [quote_extreme(bar, "yes_ask", "low") for bar in entry_bars]
    highs = [quote_extreme(bar, "yes_ask", "high") for bar in entry_bars]
    if any(value is None for value in lows + highs):
        return None, None, "missing_quotes"
    if min(lows) > settings.max_entry_ask:
        return min(lows), max(highs), "ask_always_above_cap"
    if all(
        (bid_high := quote_extreme(bar, "yes_bid", "high")) is not None
        and ask_low - bid_high > settings.max_spread
        for bar, ask_low in zip(entry_bars, lows)
    ):
        return min(lows), max(highs), "spread_always_above_cap"
    return min(lows), max(highs), "price_gates_not_ruled_out"


def fetch_candles(ticker, start, finish):
    if not ticker.startswith(SERIES + "-"):
        raise ValueError(f"Expected a {SERIES} ticker, got {ticker}.")
    path = market_path(ticker) + "/candlesticks"
    params = {"start_ts": start, "end_ts": finish, "period_interval": 1}
    try:
        return request(f"/series/{SERIES}" + path, **params)
    except HTTPError as error:
        if error.code != 404:
            raise
        return request("/historical" + path, **params)


def screen_case(case, settings, candles_dir):
    nominal = timestamp(case["nominal_signal_utc"])
    offsets = range(case["min_clock_offset_s"], case["max_clock_offset_s"] + 1)
    if not offsets or len(offsets) > 600:
        raise ValueError("Provide an increasing clock offset range spanning at most 600 seconds.")
    delays = (10, PRIMARY_DELAY, STRESS_DELAY)
    processing = timedelta(milliseconds=INPUT_BUFFER_MS)
    execution = timedelta(milliseconds=max(1, settings.execution_ms))
    ttl = timedelta(seconds=settings.signal_ttl_seconds)
    hold = timedelta(seconds=settings.hold_seconds)
    if execution > ttl:
        raise ValueError("Order execution latency exceeds the signal lifetime.")
    start = nominal + timedelta(seconds=min(offsets) + min(delays)) + processing + execution
    last = nominal + timedelta(seconds=max(offsets) + max(delays)) + processing + ttl + hold
    needed = minute_ends(start, last)
    ticker = case["ticker"]
    if not ticker.startswith(SERIES + "-") or any(not (c.isalnum() or c == "-") for c in ticker):
        raise ValueError(f"Invalid {SERIES} ticker: {ticker}.")
    data = (
        json.loads((candles_dir / (ticker + ".json")).read_text(encoding="utf-8"))
        if candles_dir else fetch_candles(ticker, needed.start, needed[-1])
    )
    bars = {row["end_period_ts"]: row for row in data["candlesticks"]}
    if data["ticker"] != ticker or len(bars) != len(data["candlesticks"]):
        raise ValueError(f"Invalid response identity or duplicate candles for {ticker}.")
    missing = set(needed).difference(bars)
    if missing:
        raise ValueError(f"{ticker} is missing {len(missing)} bars in the screening interval.")

    results = []
    for delay in delays:
        for offset in offsets:
            arrived = nominal + timedelta(seconds=offset + delay) + processing
            entry_start = arrived + execution
            entry_end = arrived + ttl
            target_end = entry_end + hold
            entry_bars = [bars[end] for end in minute_ends(entry_start, entry_end)]
            target_bids = [quote_extreme(bars[end], "yes_bid", "high")
                           for end in minute_ends(entry_start, target_end)]
            ask_low, ask_high, gate = gate_result(entry_bars, settings)
            upper = (
                max(target_bids) - ask_low - 2 * settings.slippage_dollars
                if ask_low is not None and None not in target_bids else None
            )
            results.append({
                "ticker": ticker, "clock_offset_seconds": offset, "video_delay_seconds": delay,
                "entry_ready_utc": iso(entry_start), "entry_expires_utc": iso(entry_end),
                "target_window_ends_by_utc": iso(target_end), "entry_ask_low": ask_low,
                "entry_ask_high": ask_high, "entry_price_gate": gate,
                "upper_markout_per_contract_before_fees": upper,
                "target_ruled_out": upper < settings.target_per_contract if upper is not None else None,
            })
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True,
                        help="JSON list with ticker, nominal_signal_utc and min/max_clock_offset_s.")
    parser.add_argument("--candles-dir", type=Path, help="Read saved Kalshi candle responses by ticker.")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if not cases:
        parser.error("Provide at least one case.")
    settings = Settings()
    results = [row for case in cases for row in screen_case(case, settings, args.candles_dir)]
    write_json(args.out, {
        "kind": "one-minute quote bounds",
        "processing_ms": INPUT_BUFFER_MS,
        "execution_ms": settings.execution_ms,
        "max_hold_s": settings.hold_seconds,
        "entry_ask_cap": str(settings.max_entry_ask),
        "target_per_contract_after_fees": str(settings.target_per_contract),
        "limitation": "Bounds allow favorable ordering of prices and ignore fees, depth and actual fills.",
        "results": [{key: str(value) if isinstance(value, Decimal) else value
                     for key, value in row.items()} for row in results],
    })


if __name__ == "__main__":
    main()
