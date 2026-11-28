"""Public Kalshi data, live paper trading, and timestamped CSV replay."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import csv
import fcntl
import json
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from engine import (
    BOOK_FIELDS, SIGNAL_FIELDS, Book, Signal, CLOSED, OPEN, SETTLED, ZERO, ONE,
    iso, load_config, number, rows, run, timestamp,
)

API = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXUFCMOV"


def now():
    return datetime.now(timezone.utc)


def get(path, **params):
    query = "?" + urlencode(params) if params else ""
    request = Request(API + path + query, headers={"Accept": "application/json",
                                                     "User-Agent": "ufc-kalshi-paper/1.0"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def market_path(ticker):
    return "/markets/" + quote(ticker, safe="")


def is_submission(market):
    return str((market.get("custom_strike") or {}).get("Method", "")).casefold() == "submission"


def discover(args):
    params = {"series_ticker": SERIES, "limit": 100}
    if args.open:
        params["status"] = "open"
    if args.event:
        params["event_ticker"] = args.event
    markets = []
    for _ in range(args.pages):
        page = get("/markets", **params)
        for market in page["markets"]:
            if is_submission(market):
                markets.append({key: market.get(key) for key in
                                ("event_ticker", "ticker", "yes_sub_title", "status", "close_time")})
        if not page.get("cursor"):
            break
        params["cursor"] = page["cursor"]
    print(json.dumps(markets, indent=2))
    if not markets:
        print("No submission markets returned for these filters.", file=sys.stderr)


def validate_live_markets(fights, settings):
    series = get("/series/" + SERIES)["series"]
    multiplier = number(series["fee_multiplier"])
    if series["fee_type"] != "quadratic" or multiplier != settings.fee_multiplier:
        raise ValueError(f"Verify the live series fee schedule. Reported type={series['fee_type']}, "
                         f"multiplier={multiplier}.")
    for fight in fights:
        event_ids = set()
        competitors = set()
        for ticker, name in ((fight.red, fight.red_name), (fight.blue, fight.blue_name)):
            if not re.fullmatch(r"KXUFCMOV-[A-Z0-9-]+", ticker):
                raise ValueError(f"Expected a {SERIES} ticker, got {ticker}.")
            market = get(market_path(ticker))["market"]
            subtitle = (market.get("yes_sub_title") or "").strip().casefold()
            if not is_submission(market) or subtitle != f"{name.strip()} by Submission".casefold():
                raise ValueError(f"{ticker} did not match {name} by Submission ({subtitle!r}).")
            event_ids.add(market["event_ticker"])
            competitors.add(market["custom_strike"].get("ufc_competitor"))
        if len(event_ids) != 1 or len(competitors) != 2 or None in competitors:
            raise ValueError(f"Both tickers in {fight.fight_id} must be different fighters in one event.")


def best_bid(levels):
    prices = [(number(price, maximum=ONE), number(size)) for price, size in (levels or [])]
    return max(((price, size) for price, size in prices if ZERO < price < ONE and size > ZERO),
               default=(None, ZERO))


def snapshot(fight_id, ticker, max_request_ms):
    market = get(market_path(ticker))["market"]
    status = market["status"]
    if status == "finalized":
        return Book(now(), fight_id, ticker, SETTLED,
                    settlement=number(market["settlement_value_dollars"], maximum=ONE))
    close = timestamp(market["close_time"])
    if status not in {"active", "open"} or now() >= close:
        return Book(now(), fight_id, ticker, CLOSED)

    started = time.monotonic()
    orderbook = get(market_path(ticker) + "/orderbook", depth=1)["orderbook_fp"]
    received = now()
    elapsed_ms = (time.monotonic() - started) * 1000
    if received >= close or elapsed_ms > max_request_ms:
        return Book(received, fight_id, ticker, CLOSED)
    bid, bid_size = best_bid(orderbook["yes_dollars"])
    no_bid, ask_size = best_bid(orderbook["no_dollars"])
    ask = ONE - no_bid if no_bid is not None else None
    if bid is not None and ask is not None and bid >= ask:
        return Book(received, fight_id, ticker, CLOSED)
    return Book(received, fight_id, ticker, OPEN, bid, ask, bid_size, ask_size)


def append_records(path, fields, records):
    if not records:
        return
    with Path(path).open("a+", newline="", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        reader = csv.reader(stream)
        header = next(reader, None)
        if header is not None and tuple(header) != fields:
            raise ValueError(f"{path} has a different CSV schema.")
        stream.seek(0, 2)
        writer = csv.DictWriter(stream, fieldnames=fields)
        if header is None:
            writer.writeheader()
        writer.writerows(record.row() for record in records)
        stream.flush()


def read_live_signals(path):
    try:
        with path.open(encoding="utf-8", newline="") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            return rows(path, SIGNAL_FIELDS, Signal.from_row)
    except FileNotFoundError:
        return []


def write_json(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
    temp.replace(path)


def signal(args):
    available = now()
    event = timestamp(args.event_time) if args.event_time else available - timedelta(seconds=args.feed_delay)
    new_signal = Signal.from_row({
        "event_time": iso(event), "available_time": iso(available), "fight_id": args.fight_id,
        "red_score": args.red, "blue_score": args.blue,
    })
    append_records(args.signals, SIGNAL_FIELDS, [new_signal])
    print(json.dumps(new_signal.row(), default=str))


def replay(args):
    fights, settings = load_config(args.config)
    books = rows(args.quotes, BOOK_FIELDS, Book.from_row)
    signals = rows(args.signals, SIGNAL_FIELDS, Signal.from_row)
    missing = {ticker for fight in fights for ticker in (fight.red, fight.blue)} - {b.ticker for b in books}
    if missing:
        raise ValueError("Missing a book history for: " + ", ".join(sorted(missing)))
    if not signals:
        raise ValueError("The replay needs at least one timestamped signal.")
    report = [run(fights, settings, books, signals, delay) for delay in args.delays]
    if args.out:
        write_json(args.out, report)
    print(json.dumps([{
        "delay_s": row["delay_seconds"], "closed": row["closed_trades"], "wins": row["wins"],
        "net": row["realized_net"], "max_drawdown": row["realized_max_drawdown"],
        "profit_factor": row["profit_factor"], "unresolved_cost": row["unresolved_cost"],
        "net_if_all_open_settle_zero": row["net_if_all_open_settle_zero"],
    } for row in report], indent=2))


def watch_session(args):
    directory = args.session
    start_path = directory / "session.json"
    config_path = directory / "config.json"
    settings_text = args.config.read_text(encoding="utf-8")
    if start_path.exists():
        if config_path.read_text(encoding="utf-8") != settings_text:
            raise ValueError("This session already uses a different config. Choose a new session directory.")
        saved_session = json.loads(start_path.read_text(encoding="utf-8"))
        if saved_session["signals_path"] != str(args.signals.resolve()):
            raise ValueError("This session already uses a different signal source.")
        started = timestamp(saved_session["started_utc"])
    else:
        started = now()
        config_path.write_text(settings_text, encoding="utf-8")
        write_json(start_path, {"started_utc": iso(started),
                                "signals_path": str(args.signals.resolve())})
    fights, settings = load_config(config_path)
    validate_live_markets(fights, settings)
    quote_path = directory / "quotes.csv"
    signal_path = directory / "signals_seen.csv"
    books = rows(quote_path, BOOK_FIELDS, Book.from_row) if quote_path.exists() else []
    signals = rows(signal_path, SIGNAL_FIELDS, Signal.from_row) if signal_path.exists() else []
    seen = {(signal.fight_id, signal.event_time) for signal in signals}
    known = {fight.fight_id for fight in fights}
    finalized = {book.ticker for book in books if book.status == SETTLED}
    contracts = {ticker: fight.fight_id for fight in fights for ticker in (fight.red, fight.blue)}
    deadline = time.monotonic() + args.seconds if args.seconds else float("inf")
    last_summary = None
    next_request = {}
    print(f"Paper trading public Kalshi quotes for {len(fights)} fight(s).", flush=True)

    with ThreadPoolExecutor(max_workers=min(8, len(contracts))) as executor:
        while True:
            cycle = time.monotonic()
            source = read_live_signals(args.signals)
            received = now()
            new_signals = []
            for observation in sorted(source, key=lambda row: (row.available_time, row.event_time)):
                key = (observation.fight_id, observation.event_time)
                if observation.fight_id not in known or key in seen:
                    continue
                if not started <= observation.available_time <= received:
                    continue
                seen.add(key)
                expires = observation.available_time + timedelta(seconds=settings.signal_ttl_seconds)
                if received <= expires:
                    new_signals.append(replace(observation, available_time=received))
            append_records(signal_path, SIGNAL_FIELDS, new_signals)
            signals.extend(new_signals)

            jobs = {
                executor.submit(snapshot, fight_id, ticker, settings.max_book_request_ms): ticker
                for ticker, fight_id in contracts.items()
                if ticker not in finalized and cycle >= next_request.get(ticker, 0)
            }
            new_books = []
            for job in as_completed(jobs):
                ticker = jobs[job]
                try:
                    book = job.result()
                except (OSError, ValueError, KeyError) as error:
                    backoff = args.interval
                    if isinstance(error, HTTPError) and error.code == 429:
                        retry = error.headers.get("Retry-After", "5")
                        backoff = max(5, int(retry) if retry.isdigit() else 5)
                    next_request[ticker] = time.monotonic() + backoff
                    print(f"{ticker}: no usable snapshot ({error}).", file=sys.stderr, flush=True)
                    continue
                if book.status == SETTLED:
                    finalized.add(ticker)
                new_books.append(book)

            if new_books or new_signals or last_summary is None:
                append_records(quote_path, BOOK_FIELDS, new_books)
                books.extend(new_books)
                report = run(fights, settings, books, signals, 0)
                write_json(directory / "report.json", report)
                summary = (report["closed_trades"], report["realized_net"], report["unresolved_cost"])
                if summary != last_summary:
                    print(f"Closed {summary[0]} | net ${summary[1]} | open cost ${summary[2]}", flush=True)
                    last_summary = summary
            if len(finalized) == len(contracts) or time.monotonic() >= deadline:
                return
            next_cycle = min(deadline, cycle + args.interval)
            time.sleep(max(0, next_cycle - time.monotonic()))


def watch(args):
    args.session.mkdir(parents=True, exist_ok=True)
    with (args.session / "session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another process is using this paper session.") from error
        watch_session(args)


def nonnegative(value):
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("use a nonnegative integer")
    return result


def positive(value):
    result = nonnegative(value)
    if result == 0:
        raise argparse.ArgumentTypeError("use a positive integer")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)

    search = commands.add_parser("discover", help="List Kalshi UFC submission contracts.")
    search.add_argument("--open", action="store_true", help="Show currently open markets only.")
    search.add_argument("--event", help="Filter to a specific Kalshi event ticker.")
    search.add_argument("--pages", type=positive, default=1)
    search.set_defaults(handler=discover)

    backtest = commands.add_parser("replay", help="Replay synced market books and fight signals.")
    backtest.add_argument("--config", type=Path, required=True)
    backtest.add_argument("--quotes", type=Path, required=True)
    backtest.add_argument("--signals", type=Path, required=True)
    backtest.add_argument("--delays", type=nonnegative, nargs="+", default=[0, 10, 30, 45, 60])
    backtest.add_argument("--out", type=Path)
    backtest.set_defaults(handler=replay)

    live = commands.add_parser("watch", help="Run a persistent paper session on public quotes.")
    live.add_argument("--config", type=Path, required=True)
    live.add_argument("--signals", type=Path, required=True)
    live.add_argument("--session", type=Path, required=True)
    live.add_argument("--interval", type=positive, default=1)
    live.add_argument("--seconds", type=nonnegative, default=0, help="Zero runs until settlement or Ctrl+C.")
    live.set_defaults(handler=watch)

    mark = commands.add_parser("signal", help="Log one timestamped observation during paper testing.")
    mark.add_argument("--signals", type=Path, required=True)
    mark.add_argument("--fight-id", required=True)
    mark.add_argument("--red", required=True)
    mark.add_argument("--blue", required=True)
    source_time = mark.add_mutually_exclusive_group()
    source_time.add_argument("--event-time", help="ISO timestamp with UTC offset.")
    source_time.add_argument("--feed-delay", type=nonnegative, default=0)
    mark.set_defaults(handler=signal)
    args = parser.parse_args()
    try:
        args.handler(args)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    main()
