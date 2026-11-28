"""Convert licensed Kalshi L2 archives to executable replay quotes."""

import argparse
from collections import defaultdict
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import groupby
import os
import json
from pathlib import Path
import shutil
import re
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bot import market_path, is_submission
from collect_data import request, write_csv
from engine import BOOK_FIELDS, Book, CLOSED, OPEN, SETTLED, ONE, ZERO, load_config, number, timestamp

L2_FIELDS = (
    "market_ticker", "timestamp", "local_timestamp", "event_type", "yes_prices", "yes_sizes",
    "no_prices", "no_sizes", "delta_price", "delta_size", "delta_side",
)
LIFECYCLE_FIELDS = ("market_ticker", "timestamp", "local_timestamp", "event_type", "market_lifecycle_json")
SUBMISSION_TICKER = re.compile(r"KXUFCMOV-[A-Z0-9-]+SUB")


def parquet_rows(path, columns):
    try:
        from pyarrow.parquet import ParquetFile
    except ImportError as error:
        raise ValueError("Install requirements-data.txt to read Parquet files.") from error
    for batch in ParquetFile(path).iter_batches(batch_size=8192, columns=columns):
        yield from batch.to_pylist()


def utc(value):
    # The archive represents UTC as timezone-naive microsecond Parquet timestamps.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def knowledge_time(row):
    received = utc(row["local_timestamp"])
    venue = row["timestamp"]
    return max(received, utc(venue)) if venue is not None else received


def snapshot_side(prices, sizes):
    prices, sizes = prices or (), sizes or ()
    if len(prices) != len(sizes):
        raise ValueError("Snapshot price and size arrays have different lengths.")
    levels = {}
    for price, size in zip(prices, sizes):
        price, size = number(price, maximum=ONE), number(size)
        if not ZERO < price < ONE:
            raise ValueError("The L2 bid price must be strictly between zero and one.")
        if price in levels:
            raise ValueError("Duplicate price level in an L2 snapshot.")
        if size:
            levels[price] = size
    return levels


def book_updates(records, ticker):
    levels = None
    last_time = None
    for row in records:
        if row["market_ticker"] != ticker:
            raise ValueError(f"Unexpected market in L2 file for {ticker}.")
        at = knowledge_time(row)
        if last_time is not None:
            # Preserve replay order, then group ties to avoid trading between same-time messages.
            at = max(at, last_time)
        last_time = at
        event = row["event_type"]
        if event == "orderbook_snapshot":
            levels = {side: snapshot_side(row[f"{side}_prices"], row[f"{side}_sizes"])
                      for side in ("yes", "no")}
        elif event == "orderbook_delta" and levels is not None:
            price = number(row["delta_price"], maximum=ONE)
            if not ZERO < price < ONE:
                raise ValueError("The L2 delta price must be strictly between zero and one.")
            delta = Decimal(str(row["delta_size"]))
            if not delta.is_finite():
                raise ValueError("L2 delta size must be finite.")
            side = levels[row["delta_side"]]
            updated = side.get(price, ZERO) + delta
            if updated > ZERO:
                side[price] = updated
            else:
                side.pop(price, None)
        elif event == "orderbook_delta":
            continue
        else:
            raise ValueError(f"Unrecognized L2 message {event!r}.")

        bid = max(levels["yes"], default=None)
        no_bid = max(levels["no"], default=None)
        ask = ONE - no_bid if no_bid is not None else None
        if bid is not None and ask is not None and bid >= ask:
            state = None
        else:
            state = (bid, ask, levels["yes"].get(bid, ZERO), levels["no"].get(no_bid, ZERO))
        yield at, state, event == "orderbook_snapshot"


def day_range(start, end):
    day = start.date()
    while day <= end.date():
        yield day
        day += timedelta(days=1)


def api_market(ticker):
    try:
        return request(market_path(ticker))["market"]
    except HTTPError as error:
        if error.code != 404:
            raise
    return request("/historical" + market_path(ticker))["market"]


def lifecycle_by_market(directory, days, tickers):
    updates = defaultdict(list)
    for day in sorted(days):
        path = directory / "lifecycle" / f"{day}.parquet"
        for row in parquet_rows(path, LIFECYCLE_FIELDS):
            ticker = row["market_ticker"]
            if ticker not in tickers or row["event_type"] != "market_lifecycle_v2":
                continue
            message = json.loads(row["market_lifecycle_json"])
            kind = message["event_type"]
            if kind in ("activated", "deactivated", "closed", "determined", "settled"):
                updates[ticker].append((knowledge_time(row), kind == "activated"))
    return updates


def timed_book_rows(records, lifecycle, ticker, fight_id, start, finish, opened, closed):
    lifecycle = sorted(enumerate(lifecycle), key=lambda item: (item[1][0], item[0]))
    lifecycle = iter(item[1] for item in lifecycle)
    next_status = next(lifecycle, None)
    active = True
    needs_snapshot = False
    for at, same_time in groupby(book_updates(records, ticker), lambda update: update[0]):
        while next_status is not None and next_status[0] <= at:
            status_time, new_active = next_status
            if not new_active and start <= status_time <= finish and status_time < closed:
                yield Book(status_time, fight_id, ticker, CLOSED)
            if new_active != active:
                needs_snapshot = True
            active = new_active
            next_status = next(lifecycle, None)
        latest = None
        for _, state, snapshot in same_time:
            latest = state
            if snapshot and active:
                needs_snapshot = False
        if at > finish or at >= closed:
            break
        if start <= at and opened <= at and active and not needs_snapshot and latest is not None:
            yield Book(at, fight_id, ticker, OPEN, *latest)
    while next_status is not None:
        status_time, new_active = next_status
        if not new_active and start <= status_time <= finish and status_time < closed:
            yield Book(status_time, fight_id, ticker, CLOSED)
        next_status = next(lifecycle, None)
    if start <= closed <= finish:
        yield Book(closed, fight_id, ticker, CLOSED)


def contracts_and_bounds(fights, bounds):
    if set(bounds) != {fight.fight_id for fight in fights}:
        raise ValueError("Config and bout windows must describe the same fight IDs.")
    contracts = {}
    for fight in fights:
        expected = []
        for ticker, name in ((fight.red, fight.red_name), (fight.blue, fight.blue_name)):
            if not SUBMISSION_TICKER.fullmatch(ticker):
                raise ValueError(f"{ticker} is not a UFC fighter-submission ticker.")
            market = api_market(ticker)
            if market.get("status") != "finalized" or not market.get("settlement_ts"):
                raise ValueError(f"{ticker} requires an official final Kalshi settlement.")
            if not is_submission(market) or market["yes_sub_title"].strip().casefold() != f"{name.strip()} by Submission".casefold():
                raise ValueError(f"{ticker} does not match the configured fighter and method.")
            expected.append(market["event_ticker"])
            contracts[ticker] = fight.fight_id, market
        if expected[0] != expected[1]:
            raise ValueError(f"The contract tickers for {fight.fight_id} refer to different bouts.")
    return contracts


def bounds_and_contracts(args):
    fights, _ = load_config(args.config)
    manifest = json.loads(args.bouts.read_text(encoding="utf-8"))
    bounds = {}
    for item in manifest["bouts"]:
        fight_id = item["fight_id"]
        start, finish = timestamp(item["start"]), timestamp(item["end"])
        if fight_id in bounds or finish <= start:
            raise ValueError("Each fight needs one unique, increasing UTC interval.")
        bounds[fight_id] = (start, finish)
    contracts = contracts_and_bounds(fights, bounds)
    lifecycle_days = {day for fight_id, market in contracts.values()
                      for day in day_range(timestamp(market["open_time"]), bounds[fight_id][1])}
    return bounds, contracts, lifecycle_days


def fetch_file(url, destination, key):
    if destination.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(".part")
    try:
        request = Request(url)
        request.add_unredirected_header("api_key", key)
        with urlopen(request, timeout=90) as reply, partial.open("wb") as output:
            shutil.copyfileobj(reply, output)
        with partial.open("rb") as stream:
            if stream.read(4) != b"PAR1":
                raise ValueError("The archive endpoint returned a file without a Parquet header.")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return True


def fetch(args):
    key = os.getenv("KACDATA_API_KEY")
    if not key:
        raise ValueError("The archive download requires KACDATA_API_KEY in the process environment.")
    bounds, contracts, lifecycle_days = bounds_and_contracts(args)
    root = "https://api.kacdata.com/v1/kalshi"
    downloaded = 0
    for day in sorted(lifecycle_days):
        date_url = day.strftime("%Y/%m/%d")
        downloaded += fetch_file(f"{root}/lifecycle/{date_url}/markets_lifecycle.parquet",
                                 args.archive / "lifecycle" / f"{day}.parquet", key)
    for ticker, (fight_id, _) in contracts.items():
        for day in day_range(*bounds[fight_id]):
            date_url = day.strftime("%Y/%m/%d")
            downloaded += fetch_file(f"{root}/l2/{date_url}/{ticker}.parquet",
                                     args.archive / "l2" / str(day) / f"{ticker}.parquet", key)
    print(f"Downloaded {downloaded} new files for {len(contracts)} contracts.")


def convert(args):
    bounds, contracts, lifecycle_days = bounds_and_contracts(args)
    events = lifecycle_by_market(args.archive, lifecycle_days, set(contracts))
    output = []
    for ticker, (fight_id, market) in contracts.items():
        start, finish = bounds[fight_id]
        opened, closed = timestamp(market["open_time"]), timestamp(market["close_time"])
        settled = timestamp(market["settlement_ts"])
        if not opened <= start < settled or not finish <= settled:
            raise ValueError(f"The bout window is inconsistent with the market times for {ticker}.")
        ticker_rows = []
        for day in day_range(start, finish):
            path = args.archive / "l2" / str(day) / f"{ticker}.parquet"
            # Process each provider file from its first snapshot and discard future midnight boundary rows.
            records = (row for row in parquet_rows(path, L2_FIELDS) if knowledge_time(row).date() == day)
            ticker_rows.extend(timed_book_rows(records, events[ticker], ticker, fight_id, start, finish, opened, closed))
        ticker_rows.append(Book(settled, fight_id, ticker, SETTLED,
                                settlement=number(market["settlement_value_dollars"], maximum=ONE)))
        unique = {}
        for book in ticker_rows:
            existing = unique.get(book.time)
            if existing is None or book.status != OPEN:
                unique[book.time] = book
        output.extend(unique.values())
    output.sort(key=lambda book: (book.time, book.ticker))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_csv(args.out, BOOK_FIELDS, (book.row() for book in output))
    print(f"Converted {len(output)} rows for {len(contracts)} contracts. Run the holdout coverage checks next.")


def audit(args):
    interested = ("event_ticker", "market_ticker", "record_start", "record_end")
    from pyarrow import compute as pc
    from pyarrow.parquet import ParquetFile
    pairs = defaultdict(set)
    first_date, last_date = None, None
    catalog = ParquetFile(args.catalog)
    for batch in catalog.iter_batches(batch_size=65536, columns=interested):
        wanted = pc.match_substring_regex(batch["market_ticker"], SUBMISSION_TICKER.pattern + "$")
        for row in batch.filter(wanted).to_pylist():
            pairs[row["event_ticker"]].add(row["market_ticker"])
            start, end = utc(row["record_start"]).date(), utc(row["record_end"]).date()
            first_date = min(first_date, start) if first_date else start
            last_date = max(last_date, end) if last_date else end
    if not pairs:
        raise ValueError("The source catalog has no UFC submission tickers.")
    report = {
        "source": "https://api.kacdata.com/",
        "ufc_submission_contracts_in_catalog": sum(map(len, pairs.values())),
        "bouts_with_two_contracts": sum(len(pair) == 2 for pair in pairs.values()),
        "first_catalog_date": str(first_date), "last_catalog_date": str(last_date),
    }
    if args.sample:
        sample_file = ParquetFile(args.sample)
        ticker = next(parquet_rows(args.sample, ("market_ticker",)))["market_ticker"]
        observed = two_sided = 0
        for _, state, _ in book_updates(parquet_rows(args.sample, L2_FIELDS), ticker):
            observed += 1
            two_sided += int(state is not None and state[0] is not None and state[1] is not None)
        if not two_sided:
            raise ValueError("The provider example did not reconstruct any two-sided books.")
        report.update(sample_ticker=ticker, sample_file_rows=sample_file.metadata.num_rows,
                      reconstructed_book_updates=observed, two_sided_book_updates=two_sided,
                      sample_is_ufc=bool(SUBMISSION_TICKER.fullmatch(ticker)))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    depth = commands.add_parser("convert", help="Convert your archive and verified lifecycle data.")
    for name in ("config", "bouts", "archive", "out"):
        depth.add_argument("--" + name, type=Path, required=True)
    depth.set_defaults(handler=convert)
    download = commands.add_parser("fetch", help="Fetch archive files for specific verified fight windows.")
    for name in ("config", "bouts", "archive"):
        download.add_argument("--" + name, type=Path, required=True)
    download.set_defaults(handler=fetch)
    check = commands.add_parser("audit", help="Check the public catalog and actual provider sample.")
    check.add_argument("--catalog", type=Path, required=True)
    check.add_argument("--sample", type=Path)
    check.add_argument("--out", type=Path, required=True)
    check.set_defaults(handler=audit)
    args = parser.parse_args()
    try:
        args.handler(args)
    except (OSError, ValueError, InvalidOperation, TypeError, KeyError, ImportError) as error:
        parser.exit(2, f"Archive error: {error}\n")


if __name__ == "__main__":
    main()
