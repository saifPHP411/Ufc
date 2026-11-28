"""Collect Kalshi UFC market data for diagnostics and future backtests."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
from urllib.error import HTTPError

from bot import API, SERIES, get, is_submission, now, positive, write_json
from engine import BOOK_FIELDS, OPEN, CLOSED, SETTLED, ONE, ZERO, Book, iso, number, timestamp

CATALOG_FIELDS = (
    "ticker", "event_ticker", "yes_sub_title", "status", "open_time", "close_time",
    "settlement_ts", "settlement_value_dollars", "volume_fp",
)
MINUTE_FIELDS = ("time", "fight_id", "ticker", "bid_close", "ask_close", "trade_close", "volume")


def request(path, **params):
    for attempt in range(3):
        try:
            return get(path, **params)
        except OSError as error:
            if isinstance(error, HTTPError) and error.code not in {429, 500, 502, 503, 504}:
                raise
            if attempt == 2:
                raise
            retry = error.headers.get("Retry-After", "") if isinstance(error, HTTPError) else ""
            time.sleep(min(30, int(retry)) if retry.isdigit() else 1 + 2 * attempt)


def markets(**filters):
    params = {"limit": 1000, **filters}
    cursors = set()
    while True:
        response = request("/markets", **params)
        observed = now()
        yield from ((observed, market) for market in response["markets"])
        cursor = response.get("cursor")
        if not cursor:
            return
        if cursor in cursors:
            raise ValueError("The API returned the same market cursor twice.")
        cursors.add(cursor)
        params["cursor"] = cursor


def catalog_rows(items):
    return ({field: item.get(field) for field in CATALOG_FIELDS} for item in items)


def write_csv(path, fields, records):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def market_day(market):
    return timestamp(market["close_time"]).date()


def candles(items, minutes):
    by_day = defaultdict(list)
    for item in items:
        by_day[market_day(item)].append(item)
    for group in by_day.values():
        ends = {m["ticker"]: int(timestamp(m["close_time"]).timestamp()) for m in group}
        start = (min(ends.values()) // 60 - minutes) * 60
        end = max(ends.values()) // 60 * 60
        if end <= start:
            continue
        request_size = min(100, 9500 // max(1, (end - start) // 60))
        for offset in range(0, len(group), request_size):
            chunk = group[offset:offset + request_size]
            by_ticker = {item["ticker"]: item for item in chunk}
            response = request(
                "/markets/candlesticks", market_tickers=",".join(by_ticker),
                start_ts=start, end_ts=end, period_interval=1,
            )
            for result in response["markets"]:
                ticker = result["market_ticker"]
                market = by_ticker[ticker]
                for candle in result["candlesticks"]:
                    at = candle["end_period_ts"]
                    if ends[ticker] - minutes * 60 <= at <= ends[ticker]:
                        yield {
                            "time": iso(datetime.fromtimestamp(at, timezone.utc)),
                            "fight_id": market["event_ticker"], "ticker": ticker,
                            "bid_close": candle["yes_bid"].get("close_dollars"),
                            "ask_close": candle["yes_ask"].get("close_dollars"),
                            "trade_close": candle["price"].get("close_dollars"),
                            "volume": candle.get("volume_fp"),
                        }


def archive(args):
    end = timestamp(args.end) if args.end else now()
    if end > now():
        raise ValueError("The historical end must be in the past.")
    start = end - timedelta(days=args.days)
    cutoffs = request("/historical/cutoff")
    cutoff = timestamp(cutoffs["market_settled_ts"])
    if start < cutoff:
        raise ValueError(f"The window crosses into the separate historical API before {iso(cutoff)}. "
                         "Use a shorter recent window.")
    catalog = [m for _, m in markets(
        series_ticker=SERIES, status="settled", min_settled_ts=int(start.timestamp()),
        max_settled_ts=int(end.timestamp()),
    ) if is_submission(m)]
    catalog.sort(key=lambda m: (m["close_time"], m["event_ticker"], m["ticker"]))
    minute_rows = sorted(candles(catalog, args.minutes), key=lambda row: (row["time"], row["ticker"]))
    write_csv(args.out / "markets.csv", CATALOG_FIELDS, catalog_rows(catalog))
    write_csv(args.out / "minute_quotes.csv", MINUTE_FIELDS, minute_rows)
    actual_settlements = [Book(timestamp(m["settlement_ts"]), m["event_ticker"], m["ticker"], SETTLED,
                               settlement=number(m["settlement_value_dollars"], maximum=ONE))
                          for m in catalog if m["settlement_ts"] and m["settlement_value_dollars"]]
    write_csv(args.out / "settlements.csv", BOOK_FIELDS, (book.row() for book in actual_settlements))
    report = {
        "source": API, "series": SERIES, "window_start": iso(start), "window_end": iso(end),
        "kind": "historical_market_context", "interval_seconds": 60, "has_executable_depth": False,
        "submission_contracts": len(catalog), "bouts": len({m["event_ticker"] for m in catalog}),
        "utc_close_dates": len({market_day(m) for m in catalog}), "minute_rows": len(minute_rows),
        "settlement_rows": len(actual_settlements),
        "requires_for_strategy_test": ["timestamped book sizes", "aligned fight signals"],
    }
    write_json(args.out / "summary.json", report)
    print(json_summary(report))


def level(market, side):
    price = number(market[f"yes_{side}_dollars"], maximum=ONE)
    size = number(market[f"yes_{side}_size_fp"])
    return (price, size) if ZERO < price < ONE and size > ZERO else (None, ZERO)


def live_book(market, observed):
    ticker, fight = market["ticker"], market["event_ticker"]
    if market["status"] == "finalized":
        return Book(observed, fight, ticker, SETTLED,
                    settlement=number(market["settlement_value_dollars"], maximum=ONE))
    if market["status"] not in {"active", "open"} or observed >= timestamp(market["close_time"]):
        return Book(observed, fight, ticker, CLOSED)
    bid, bid_size = level(market, "bid")
    ask, ask_size = level(market, "ask")
    if bid is not None and ask is not None and bid >= ask:
        raise ValueError(f"Discarding crossed or locked quote for {ticker}.")
    return Book(observed, fight, ticker, OPEN, bid, ask, bid_size, ask_size)


def stream(args):
    started = now()
    deadline = time.monotonic() + args.seconds
    by_ticker = {}
    finalized = set()
    failures = 0
    polls = depth_rows = book_rows = 0
    with (args.out / "quotes.csv").open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=BOOK_FIELDS)
        writer.writeheader()
        while True:
            cycle = time.monotonic()
            observed_markets = {}
            try:
                observed_markets = {m["ticker"]: (ts, m) for ts, m in
                                    markets(series_ticker=SERIES, status="open") if is_submission(m)}
                no_longer_open = sorted(by_ticker.keys() - observed_markets.keys() - finalized)
                for index in range(0, len(no_longer_open), 100):
                    for ts, m in markets(tickers=",".join(no_longer_open[index:index + 100])):
                        observed_markets[m["ticker"]] = ts, m
                polls += 1
            except (OSError, ValueError, KeyError) as error:
                failures += 1
                print(f"Market poll incomplete: {error}", file=sys.stderr, flush=True)

            for ticker, (observed, market) in observed_markets.items():
                if ticker in finalized:
                    continue
                by_ticker[ticker] = market
                try:
                    book = live_book(market, observed)
                except (ValueError, KeyError) as error:
                    failures += 1
                    print(error, file=sys.stderr, flush=True)
                    continue
                writer.writerow(book.row())
                book_rows += 1
                depth_rows += int(book.bid is not None and book.ask is not None)
                if book.status == SETTLED:
                    finalized.add(ticker)
            output.flush()
            remaining = deadline - time.monotonic()
            if remaining <= 0 or args.probe:
                break
            interval = args.interval if observed_markets else max(15, args.interval)
            time.sleep(max(0, min(remaining, cycle + interval - time.monotonic())))

    write_csv(args.out / "markets.csv", CATALOG_FIELDS, catalog_rows(by_ticker.values()))
    report = {
        "source": API, "series": SERIES, "kind": "public_top_of_book", "started": iso(started),
        "finished": iso(now()), "status": "RECORDED" if depth_rows else "NO_TWO_SIDED_DEPTH",
        "submission_contracts_seen": len(by_ticker), "book_rows": book_rows,
        "two_sided_book_rows": depth_rows, "settlement_rows": len(finalized),
        "successful_polls": polls, "discarded_or_failed": failures,
    }
    write_json(args.out / "summary.json", report)
    print(json_summary(report))
    return 0 if polls else 2


def json_summary(metrics):
    return "\n".join(f"{key} = {value}" for key, value in metrics.items())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    historic = commands.add_parser("archive", help="Download real minute bars and final payouts.")
    historic.add_argument("--out", type=Path, required=True)
    historic.add_argument("--days", type=positive, default=28)
    historic.add_argument("--minutes", type=positive, default=90)
    historic.add_argument("--end", help="Fixed ISO cutoff for reproducible backfill.")
    historic.set_defaults(handler=archive)
    live = commands.add_parser("live", help="Save timestamped public quotes and sizes.")
    live.add_argument("--out", type=Path, required=True)
    live.add_argument("--seconds", type=positive, default=3600)
    live.add_argument("--interval", type=positive, default=1)
    live.add_argument("--probe", action="store_true")
    live.set_defaults(handler=stream)
    args = parser.parse_args()
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        return args.handler(args)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Collection error: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
