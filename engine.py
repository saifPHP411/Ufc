"""Causal replay and paper execution for long-YES submission contracts."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import csv
import json
from pathlib import Path

ZERO = Decimal(0)
ONE = Decimal(1)
CENT = Decimal("0.01")
OPEN = "open"
SETTLED = "settled"
CLOSED = "closed"
BOOK_FIELDS = (
    "time", "fight_id", "ticker", "status", "bid", "ask", "bid_size", "ask_size", "settlement"
)
SIGNAL_FIELDS = ("event_time", "available_time", "fight_id", "red_score", "blue_score")


def number(value, minimum=ZERO, maximum=None):
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Invalid number: {value!r}") from error
    if not result.is_finite() or result < minimum or (maximum is not None and result > maximum):
        raise ValueError(f"Number outside supported range: {value!r}")
    return result


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError(f"Timestamp needs a UTC offset: {value}")
    return result.astimezone(timezone.utc)


def iso(value):
    return value.isoformat().replace("+00:00", "Z")


def money(value):
    return str(value.quantize(Decimal("0.0001")))


@dataclass(frozen=True)
class Fight:
    fight_id: str
    red: str
    blue: str
    red_name: str
    blue_name: str

    def __post_init__(self):
        values = (self.fight_id, self.red, self.blue, self.red_name, self.blue_name)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("Fight ID, tickers and fighter names must be nonempty text.")
        if self.red == self.blue or self.red_name.casefold() == self.blue_name.casefold():
            raise ValueError(f"{self.fight_id} must name two different fighters and tickers.")


@dataclass(frozen=True)
class Settings:
    fight_risk_dollars: Decimal = Decimal("10")
    order_budget_dollars: Decimal = Decimal("4")
    max_contracts: int = 20
    entry_score: Decimal = Decimal("0.80")
    exit_score: Decimal = Decimal("0.45")
    max_entry_ask: Decimal = Decimal("0.55")
    max_spread: Decimal = Decimal("0.12")
    target_per_contract: Decimal = Decimal("0.08")
    stop_per_contract: Decimal = Decimal("0.07")
    slippage_dollars: Decimal = Decimal("0.01")
    fee_multiplier: Decimal = ONE
    execution_ms: int = 500
    signal_ttl_seconds: int = 5
    hold_seconds: int = 20
    cooldown_seconds: int = 5
    max_book_request_ms: int = 1500

    @classmethod
    def from_dict(cls, overrides):
        if not isinstance(overrides, dict):
            raise ValueError("Settings must be a JSON object.")
        defaults = cls()
        values = {}
        for name, value in overrides.items():
            if name not in cls.__dataclass_fields__:
                raise ValueError(f"Unknown setting: {name}")
            default = getattr(defaults, name)
            if isinstance(default, int):
                if type(value) is not int or value < 0:
                    raise ValueError(f"{name} must be a nonnegative integer.")
                values[name] = value
            else:
                upper = None if name.endswith("_dollars") or name == "fee_multiplier" else ONE
                values[name] = number(value, maximum=upper)

        settings = cls(**values)
        if not ZERO < settings.fight_risk_dollars <= Decimal("10"):
            raise ValueError("Fight risk must be greater than zero and at most $10.")
        if not ZERO < settings.order_budget_dollars <= settings.fight_risk_dollars:
            raise ValueError("Order budget must be positive and within fight risk.")
        if not ZERO < settings.exit_score < settings.entry_score <= ONE:
            raise ValueError("Entry score must be above exit score and at most one.")
        if not ZERO <= settings.slippage_dollars < ONE:
            raise ValueError("Slippage must be less than $1 per contract.")
        if min(settings.max_contracts, settings.signal_ttl_seconds, settings.hold_seconds,
               settings.max_book_request_ms) <= 0:
            raise ValueError("Contract limit, timing limits and hold time must be positive.")
        if min(settings.target_per_contract, settings.stop_per_contract, settings.max_entry_ask,
               settings.max_spread) <= ZERO:
            raise ValueError("Target, stop, ask ceiling and spread limit must be positive.")
        return settings


def load_config(path):
    with Path(path).open(encoding="utf-8") as stream:
        raw = json.load(stream, parse_float=Decimal)
    fights = [Fight(**item) for item in raw["fights"]]
    tickers = [ticker for fight in fights for ticker in (fight.red, fight.blue)]
    if not fights or len({fight.fight_id for fight in fights}) != len(fights):
        raise ValueError("Use at least one fight and give each fight a unique ID.")
    if len(set(tickers)) != len(tickers):
        raise ValueError("Each ticker may appear only once in the configuration.")
    return fights, Settings.from_dict(raw.get("settings", {}))


@dataclass(frozen=True)
class Book:
    time: datetime
    fight_id: str
    ticker: str
    status: str
    bid: Decimal | None = None
    ask: Decimal | None = None
    bid_size: Decimal = ZERO
    ask_size: Decimal = ZERO
    settlement: Decimal | None = None

    def __post_init__(self):
        if self.status not in {OPEN, CLOSED, SETTLED}:
            raise ValueError(f"Unsupported book status: {self.status}")
        if (self.status == SETTLED) != (self.settlement is not None):
            raise ValueError("A settlement value is required exactly when status is settled.")
        if (self.bid is None) != (self.bid_size == ZERO) or (self.ask is None) != (self.ask_size == ZERO):
            raise ValueError("A side needs both a price and positive displayed size, or neither.")
        if self.bid is not None and self.ask is not None and self.bid >= self.ask:
            raise ValueError(f"Locked or crossed quote for {self.ticker} at {iso(self.time)}")
        if self.status != OPEN and (self.bid is not None or self.ask is not None):
            raise ValueError("Closed and settled inputs must have empty books.")

    @classmethod
    def from_row(cls, row):
        values = {}
        for name in ("bid", "ask", "settlement"):
            value = row[name]
            values[name] = number(value, maximum=ONE) if value else None
        return cls(
            timestamp(row["time"]), row["fight_id"], row["ticker"], row["status"],
            bid_size=number(row["bid_size"] or "0"), ask_size=number(row["ask_size"] or "0"),
            **values,
        )

    def row(self):
        return {
            "time": iso(self.time), "fight_id": self.fight_id, "ticker": self.ticker,
            "status": self.status, "bid": self.bid, "ask": self.ask, "bid_size": self.bid_size,
            "ask_size": self.ask_size, "settlement": self.settlement,
        }


@dataclass(frozen=True)
class Signal:
    event_time: datetime
    available_time: datetime
    fight_id: str
    red_score: Decimal
    blue_score: Decimal

    @classmethod
    def from_row(cls, row):
        event = timestamp(row["event_time"])
        available = timestamp(row["available_time"])
        if available < event:
            raise ValueError("Signal available_time cannot precede event_time.")
        return cls(event, available, row["fight_id"],
                   number(row["red_score"], maximum=ONE), number(row["blue_score"], maximum=ONE))

    def row(self):
        return {
            "event_time": iso(self.event_time), "available_time": iso(self.available_time),
            "fight_id": self.fight_id, "red_score": self.red_score, "blue_score": self.blue_score,
        }


def rows(path, fields, convert):
    records = []
    with Path(path).open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        missing = set(fields).difference(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path} missing columns: {', '.join(sorted(missing))}")
        for row in reader:
            if None in row or any(row[name] is None for name in fields):
                raise ValueError(f"{path}:{reader.line_num}: incomplete or oversized row.")
            try:
                records.append(convert(row))
            except (ValueError, TypeError) as error:
                raise ValueError(f"{path}:{reader.line_num}: {error}") from error
    return records


def fee(quantity, price, multiplier):
    raw = multiplier * Decimal("0.07") * quantity * price * (ONE - price)
    return raw.quantize(CENT, rounding=ROUND_CEILING)


def size_entry(price, available, budget, settings):
    upper = min(settings.max_contracts, int(available), int(budget / price))
    for quantity in range(upper, 0, -1):
        cost = quantity * price + fee(quantity, price, settings.fee_multiplier)
        if cost <= budget:
            return quantity, cost
    return 0, ZERO


@dataclass
class Position:
    ticker: str
    quantity: int
    cost: Decimal
    price: Decimal
    opened_at: datetime
    exit_at: datetime | None = None
    reason: str | None = None


@dataclass
class FightState:
    scores: dict = field(default_factory=dict)
    last_signal: datetime | None = None
    pending: tuple | None = None
    position: Position | None = None
    loss_used: Decimal = ZERO
    next_entry: datetime | None = None
    finalized: set = field(default_factory=set)


def process_signal(state, fight, signal, now, settings):
    if state.last_signal is not None and signal.event_time <= state.last_signal:
        return
    state.last_signal = signal.event_time
    scores = {fight.red: signal.red_score, fight.blue: signal.blue_score}
    ticker = max(scores, key=scores.get)
    crossed = state.scores.get(ticker, ZERO) < settings.entry_score <= scores[ticker]
    state.scores = scores
    if state.pending is not None and scores[state.pending[0]] < settings.entry_score:
        state.pending = None
    latency = timedelta(milliseconds=max(1, settings.execution_ms))
    position = state.position
    if position is not None:
        if position.exit_at is None and scores[position.ticker] < settings.exit_score:
            position.exit_at = now + latency
            position.reason = "threat_faded"
        return
    if crossed and signal.red_score != signal.blue_score and ticker not in state.finalized:
        if state.next_entry is None or now >= state.next_entry:
            state.pending = (ticker, now + latency, now + timedelta(seconds=settings.signal_ttl_seconds))


def close_position(state, book, price, reason, settings):
    position = state.position
    exit_fee = ZERO if reason == "settlement" else fee(position.quantity, price, settings.fee_multiplier)
    net = position.quantity * price - exit_fee - position.cost
    state.loss_used += max(ZERO, -net)
    state.next_entry = book.time + timedelta(seconds=settings.cooldown_seconds)
    state.position = None
    return {
        "fight_id": book.fight_id, "ticker": book.ticker, "quantity": position.quantity,
        "entry_time": iso(position.opened_at), "exit_time": iso(book.time),
        "entry_price": money(position.price), "exit_price": money(price),
        "entry_fee": money(position.cost - position.quantity * position.price),
        "exit_fee": money(exit_fee), "reason": reason, "net": money(net),
    }


def process_book(state, book, settings):
    position = state.position
    if book.status == SETTLED:
        state.finalized.add(book.ticker)
        if position is not None and position.ticker == book.ticker:
            return close_position(state, book, book.settlement, "settlement", settings)
        return None
    if book.status != OPEN or book.ticker in state.finalized:
        return None

    if position is not None:
        if position.ticker != book.ticker:
            return None
        sell = book.bid - settings.slippage_dollars if book.bid is not None else ZERO
        has_depth = sell > ZERO and book.bid_size >= position.quantity
        if position.exit_at is None:
            if book.time >= position.opened_at + timedelta(seconds=settings.hold_seconds):
                position.reason = "max_hold"
            elif sell > ZERO:
                net = position.quantity * sell - fee(position.quantity, sell, settings.fee_multiplier) - position.cost
                if net >= position.quantity * settings.target_per_contract:
                    position.reason = "target"
                elif net <= -position.quantity * settings.stop_per_contract:
                    position.reason = "stop"
            if position.reason:
                position.exit_at = book.time + timedelta(milliseconds=max(1, settings.execution_ms))
        if position.exit_at is not None and book.time >= position.exit_at and has_depth:
            return close_position(state, book, sell, position.reason, settings)
        return None

    if state.pending is None:
        return None
    ticker, ready, expires = state.pending
    if book.time > expires:
        state.pending = None
        return None
    if book.ticker != ticker or book.time < ready or book.ask is None or book.bid is None:
        return None
    if book.ask > settings.max_entry_ask or book.ask - book.bid > settings.max_spread:
        return None
    buy = book.ask + settings.slippage_dollars
    if not ZERO < buy < ONE:
        return None
    budget = min(settings.order_budget_dollars, settings.fight_risk_dollars - state.loss_used)
    quantity, cost = size_entry(buy, book.ask_size, budget, settings)
    if quantity:
        state.position = Position(book.ticker, quantity, cost, buy, book.time)
        state.pending = None
    return None


def run(fights, settings, books, signals, delay_seconds, *, processing_ms=0):
    if delay_seconds < 0 or processing_ms < 0:
        raise ValueError("Feed and processing delays must be nonnegative.")
    by_id = {fight.fight_id: fight for fight in fights}
    states = {fight_id: FightState() for fight_id in by_id}
    seen_books = set()
    seen_signals = set()
    timeline = []
    delay = timedelta(seconds=delay_seconds, milliseconds=processing_ms)
    for book in books:
        fight = by_id.get(book.fight_id)
        if fight is None or book.ticker not in (fight.red, fight.blue):
            raise ValueError(f"Unexpected book market {book.fight_id}/{book.ticker}.")
        key = (book.fight_id, book.ticker, book.time)
        if key in seen_books:
            raise ValueError(f"Duplicate book for {book.ticker} at {iso(book.time)}.")
        seen_books.add(key)
        timeline.append((book.time, 0, book.fight_id, book.ticker, book))
    for signal in signals:
        if signal.fight_id not in by_id:
            raise ValueError(f"Unexpected signal fight {signal.fight_id}.")
        key = (signal.fight_id, signal.event_time)
        if key in seen_signals:
            raise ValueError(f"Duplicate signal for {signal.fight_id} at {iso(signal.event_time)}.")
        seen_signals.add(key)
        effective = max(signal.available_time, signal.event_time + delay)
        timeline.append((effective, 1, signal.fight_id, signal.event_time, signal))

    trades = []
    peak = realized = drawdown = ZERO
    for now, kind, fight_id, _, item in sorted(timeline):
        state = states[fight_id]
        if kind == 1:
            process_signal(state, by_id[fight_id], item, now, settings)
            continue
        trade = process_book(state, item, settings)
        if trade:
            trades.append(trade)
            realized += Decimal(trade["net"])
            peak = max(peak, realized)
            drawdown = max(drawdown, peak - realized)

    fight_results = {}
    total_open = ZERO
    for fight_id, state in states.items():
        position = state.position
        open_cost = position.cost if position else ZERO
        total_open += open_cost
        fight_results[fight_id] = {
            "loss_used": money(state.loss_used), "open_cost": money(open_cost),
            "closed_trades": sum(trade["fight_id"] == fight_id for trade in trades),
            "open_position": {
                "ticker": position.ticker, "quantity": position.quantity,
                "entry_time": iso(position.opened_at), "exit_pending": position.reason,
            } if position else None,
        }
    pnl = [Decimal(trade["net"]) for trade in trades]
    gross_profit = sum((profit for profit in pnl if profit > ZERO), ZERO)
    gross_loss = -sum((profit for profit in pnl if profit < ZERO), ZERO)
    return {
        "mode": "paper", "delay_seconds": delay_seconds, "book_rows": len(books),
        "signal_rows": len(signals), "closed_trades": len(trades),
        "wins": sum(profit > ZERO for profit in pnl),
        "realized_net": money(realized), "realized_max_drawdown": money(drawdown),
        "profit_factor": round(float(gross_profit / gross_loss), 4) if gross_loss else None,
        "unresolved_cost": money(total_open),
        "net_if_all_open_settle_zero": money(realized - total_open),
        "fights": fight_results, "trades": trades,
    }
