"""Evaluate frozen submission-threat signals on an out-of-sample book replay."""

import argparse
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from hashlib import file_digest
import json
import os
from pathlib import Path
import random
import re
import sys

from bot import write_json
from engine import BOOK_FIELDS, SIGNAL_FIELDS, Book, Signal, load_config, run, rows, timestamp

PRIMARY_DELAY = 30
STRESS_DELAY = 45
INPUT_BUFFER_MS = 1000
MIN_CARDS = 8
MIN_FIGHTS = 20
MIN_TRADES = 30
MIN_PROFIT_FACTOR = 1.2
BASELINES = 99
BOOTSTRAPS = 2000
SEED = 1729
REQUIRED_FILES = ("manifest.json", "config.json", "quotes.csv", "signals.csv")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def require(condition, explanation):
    if not condition:
        raise ValueError(explanation)


def coverage(times, start, end, gap, label):
    if not times:
        raise ValueError(f"Missing observations for {label}.")
    times = [start, *sorted(times), end]
    biggest = max((right - left).total_seconds() for left, right in zip(times, times[1:]))
    require(biggest <= gap, f"{label} has a {biggest:g}s gap, above the {gap}s limit.")


def load_holdout(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    require(manifest.get("schema_version") == 1 and manifest.get("kind") == "historical",
            "Expected a version 1 historical manifest.")
    for field in ("quote_source", "signal_source", "universe", "clock_alignment"):
        require(isinstance(manifest.get(field), str) and manifest[field].strip(),
                f"Describe {field} in the manifest.")
    fitted, frozen, start, end = (timestamp(manifest[key]) for key in
                                 ("training_ended_at", "frozen_at", "evaluation_start", "evaluation_end"))
    require(fitted <= frozen <= start < end, "The holdout window must follow training and policy freeze.")
    hashes = {name: digest(directory / name) for name in REQUIRED_FILES}
    for name in REQUIRED_FILES[1:]:
        require(manifest["sha256"][name] == hashes[name], f"SHA-256 mismatch for {name}.")

    fights, settings = load_config(directory / "config.json")
    bouts = {}
    for item in manifest["bouts"]:
        fight_id, card = item["fight_id"], item["card_id"]
        begin, finish = timestamp(item["start"]), timestamp(item["end"])
        require(isinstance(card, str) and card.strip() and fight_id not in bouts,
                "Every bout needs a nonempty card ID and a unique fight ID.")
        require(start <= begin < finish <= end, f"{fight_id} is outside the declared holdout window.")
        bouts[fight_id] = (card, begin, finish)
    require(set(bouts) == {fight.fight_id for fight in fights},
            "The bout manifest and strategy config must cover exactly the same fights.")

    tickers = {ticker: f.fight_id for f in fights for ticker in (f.red, f.blue)}
    require(all(re.fullmatch(r"KXUFCMOV-[A-Z0-9-]+SUB", t) for t in tickers),
            "Historical verification requires Kalshi UFC fighter-submission tickers.")
    books = rows(directory / "quotes.csv", BOOK_FIELDS, Book.from_row)
    signals = rows(directory / "signals.csv", SIGNAL_FIELDS, Signal.from_row)
    book_times = defaultdict(list)
    signal_times = defaultdict(list)
    by_fight = defaultdict(list)
    settlements = {}
    for book in books:
        require(tickers.get(book.ticker) == book.fight_id, "A quote refers to an unexpected ticker or fight.")
        _, begin, finish = bouts[book.fight_id]
        require(book.time >= begin, f"{book.ticker} has a quote before the declared fight.")
        if book.status == "settled":
            require(book.time >= finish and book.ticker not in settlements,
                    f"{book.ticker} needs one final settlement at or after the end of its bout.")
            settlements[book.ticker] = book.time
        else:
            require(book.time <= finish or book.status == "closed",
                    f"{book.ticker} is marked open after the declared bout ended.")
            if book.time <= finish:
                book_times[book.ticker].append(book.time)
    for book in books:
        if book.status != "settled" and book.ticker in settlements:
            require(book.time < settlements[book.ticker],
                    f"{book.ticker} has a book snapshot at or after final settlement.")
    for signal in signals:
        require(signal.fight_id in bouts, "A signal refers to an unexpected fight.")
        _, begin, finish = bouts[signal.fight_id]
        require(begin <= signal.event_time <= finish, "A signal falls outside its declared bout.")
        signal_times[signal.fight_id].append(signal.event_time)
        by_fight[signal.fight_id].append(signal)
    require(set(tickers) == set(settlements), "Every submission contract needs its final payout.")
    for ticker, fight_id in tickers.items():
        _, begin, finish = bouts[fight_id]
        coverage(book_times[ticker], begin, finish, 15, f"{ticker} quote/status coverage")
    for fight_id, (_, begin, finish) in bouts.items():
        coverage(signal_times[fight_id], begin, finish, 5, f"{fight_id} signal coverage")
        by_fight[fight_id].sort(key=lambda signal: signal.event_time)

    return manifest, hashes, fights, settings, bouts, books, signals, by_fight


def market_metrics(report):
    fields = ("delay_seconds", "closed_trades", "wins", "realized_net", "profit_factor",
              "realized_max_drawdown", "unresolved_cost", "net_if_all_open_settle_zero")
    return {key: report[key] for key in fields}


def bootstrap_lower_bound(card_pnl):
    rng = random.Random(SEED)
    returns = list(card_pnl.values())
    means = sorted(sum(rng.choices(returns, k=len(returns))) / len(returns) for _ in range(BOOTSTRAPS))
    return means[int(0.025 * BOOTSTRAPS)]


def shuffled_signals(by_fight, rng):
    # A circular shift preserves the sequence and its clustering within each fight.
    for observations in by_fight.values():
        shift = rng.randrange(1, len(observations)) if len(observations) > 1 else 0
        shifted = observations[shift:] + observations[:shift]
        for original, control in zip(observations, shifted):
            yield replace(original, red_score=control.red_score, blue_score=control.blue_score)


def evaluate(directory):
    absent = [name for name in REQUIRED_FILES if not (directory / name).is_file()]
    if absent:
        return {"verdict": "BLOCKED", "reason": "Missing holdout inputs", "missing": absent}
    manifest, hashes, fights, settings, bouts, books, signals, by_fight = load_holdout(directory)

    primary = run(fights, settings, books, signals, PRIMARY_DELAY, processing_ms=INPUT_BUFFER_MS)
    stress_settings = replace(
        settings, execution_ms=settings.execution_ms + 500,
        slippage_dollars=max(Decimal("0.02"), settings.slippage_dollars + Decimal("0.01")),
        fee_multiplier=settings.fee_multiplier * Decimal("1.25"),
    )
    stress = run(fights, stress_settings, books, signals, STRESS_DELAY, processing_ms=INPUT_BUFFER_MS)
    diagnostic = run(fights, settings, books, signals, 10, processing_ms=INPUT_BUFFER_MS)
    per_card = dict.fromkeys(sorted({card for card, _, _ in bouts.values()}), Decimal(0))
    for trade in primary["trades"]:
        card = bouts[trade["fight_id"]][0]
        per_card[card] += Decimal(trade["net"])
    observed = Decimal(primary["net_if_all_open_settle_zero"])
    lower = bootstrap_lower_bound(per_card)
    enough_sample = (
        len(fights) >= MIN_FIGHTS and len(per_card) >= MIN_CARDS and primary["closed_trades"] >= MIN_TRADES
    )
    p_value = None
    if enough_sample:
        rng = random.Random(SEED)
        exceedances = 0
        for _ in range(BASELINES):
            baseline = run(fights, settings, books, list(shuffled_signals(by_fight, rng)), PRIMARY_DELAY,
                           processing_ms=INPUT_BUFFER_MS)
            exceedances += Decimal(baseline["net_if_all_open_settle_zero"]) >= observed
        p_value = (exceedances + 1) / (BASELINES + 1)

    pnl = [Decimal(trade["net"]) for trade in primary["trades"]]
    gross_profit = sum(profit for profit in pnl if profit > 0)
    gross_loss = -sum(profit for profit in pnl if profit < 0)
    checks = {
        "sample_enough": enough_sample,
        "all_positions_resolved": Decimal(primary["unresolved_cost"]) == Decimal(stress["unresolved_cost"]) == 0,
        "primary_net_positive": observed > 0,
        "primary_profit_factor_at_least_1_20": gross_profit > 0 and gross_profit >= Decimal(str(MIN_PROFIT_FACTOR)) * gross_loss,
        "stress_net_positive": Decimal(stress["net_if_all_open_settle_zero"]) > 0,
        "card_ci_lower_bound_positive": lower > 0,
        "beats_shifted_signal_controls": p_value is not None and p_value <= 0.05,
    }
    verdict = "PASS" if all(checks.values()) else "FAIL" if enough_sample else "INSUFFICIENT_SAMPLE"
    return {
        "verdict": verdict, "thresholds": {
            "minimum_fights": MIN_FIGHTS, "minimum_cards": MIN_CARDS, "minimum_closed_trades": MIN_TRADES,
            "profit_factor": MIN_PROFIT_FACTOR, "maximum_shift_control_p_value": 0.05,
        },
        "checks": checks, "sha256": hashes,
        "primary_profit_factor_unbounded": bool(gross_profit and not gross_loss),
        "evaluation_start": manifest["evaluation_start"], "evaluation_end": manifest["evaluation_end"],
        "fights": len(fights), "cards": len(per_card), "primary_30s": market_metrics(primary),
        "stress_45s": market_metrics(stress), "diagnostic_10s": market_metrics(diagnostic),
        "card_bootstrap_95pct_lower_net_per_card": str(lower),
        "shift_control_p_value": p_value,
        "feed_processing_allowance_ms": INPUT_BUFFER_MS,
    }


def summary(report):
    lines = ["## Historical profitability", "", f"**{report['verdict']}**"]
    if "primary_30s" not in report:
        lines.extend(["", report["reason"]] + [f"- `{name}`" for name in report.get("missing", [])])
        return "\n".join(lines) + "\n"
    lines.extend([
        "", f"Holdout covered {report['fights']} fights on {report['cards']} cards.", "",
        "| Scenario | Closed trades | Net USD | Profit factor |",
        "|---|---:|---:|---:|",
    ])
    for name, key in (("30s primary", "primary_30s"), ("45s stressed", "stress_45s"), ("10s diagnostic", "diagnostic_10s")):
        row = report[key]
        pf = row["profit_factor"] if row["profit_factor"] is not None else "—"
        if row["closed_trades"] and row["wins"] == row["closed_trades"]:
            pf = "∞"
        lines.append(f"| {name} | {row['closed_trades']} | {row['realized_net']} | {pf} |")
    lines.extend([""] + [f"- {'Pass' if passed else 'Fail'} · {key.replace('_', ' ')}"
                         for key, passed in report["checks"].items()])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("data/holdout"))
    parser.add_argument("--out", type=Path, default=Path("verification.json"))
    args = parser.parse_args()
    try:
        report = evaluate(args.dataset)
    except (OSError, ValueError, TypeError, KeyError) as error:
        report = {"verdict": "INVALID_DATA", "reason": str(error)}
    if commit := os.getenv("GITHUB_SHA"):
        report["commit_sha"] = commit
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.out, report)
    message = summary(report)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(message)
    print(message)
    return {"PASS": 0, "BLOCKED": 2, "INSUFFICIENT_SAMPLE": 3, "INVALID_DATA": 4, "FAIL": 1}[report["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
