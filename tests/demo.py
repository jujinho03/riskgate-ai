"""DEMO 합성 데이터. 실제 종목, 시세, 거래일이 아니며 성과를 뜻하지 않는다."""

from datetime import date, datetime, timedelta

from riskgate import (
    AccountState,
    Candidate,
    DailyBar,
    Eligibility,
    MarketState,
    ModelGate,
    ModelScore,
    Quote,
    Selection,
    SelectionStatus,
    TradingCalendar,
    at_kst,
    earliest_available_at,
)
from riskgate.policy import FA100


def demo_calendar() -> TradingCalendar:
    """2030-01-01~2030-06-30의 평일을 모두 거래일로 둔 가상 달력."""
    first = date(2030, 1, 1)
    days = (first + timedelta(days=i) for i in range(181))
    return TradingCalendar(d for d in days if d.weekday() < 5)


CAL = demo_calendar()
ENTRY = date(2030, 3, 15)  # DEMO 진입일(금요일)
BASIS = CAL.shift(ENTRY, -1)
PREP = at_kst(ENTRY, FA100.prep_deadline)
DECIDE = at_kst(ENTRY, FA100.entry_at)
GATE = ModelGate("DEMO-model-1", 0.8)


def bar(symbol: str, day: date, price: int, value: int = 1_000_000, **changes) -> DailyBar:
    fields = dict(
        symbol=symbol, trading_date=day, open=price, high=price, low=price, close=price,
        value_krw=value, available_at=earliest_available_at(day, CAL),
    )
    return DailyBar(**(fields | changes))


def bars(symbol: str, end: date, closes: list[int], values: list[int] | None = None):
    days = CAL.window(end, len(closes))
    values = values or [1_000_000] * len(closes)
    return [bar(symbol, d, c, v) for d, c, v in zip(days, closes, values, strict=True)]


def eligible(symbol: str, basis: date = BASIS, known_at: datetime | None = None, **changes):
    fields = dict(
        symbol=symbol, basis_date=basis, known_at=known_at or at_kst(basis, FA100.entry_at),
        kospi_common=True, restricted=False, price_break=False,
    )
    return Eligibility(**(fields | changes))


def selection(count: int = 1) -> Selection:
    return Selection(
        ENTRY,
        SelectionStatus.READY if count else SelectionStatus.NO_SIGNAL,
        tuple(Candidate(f"DEMO{i}", i, 0.1, 1e9) for i in range(1, count + 1)),
        {},
    )


def quote(symbol: str = "DEMO1", now: datetime = DECIDE, age: float = 1.0, **changes) -> Quote:
    event = now - timedelta(seconds=age)
    received = event + timedelta(seconds=min(age, 0.2) / 2)
    fields = dict(
        symbol=symbol, bid=49_950, ask=50_000, bid_size=100_000, ask_size=100_000,
        quote_event_at=event, quote_received_at=received, last_price=50_000,
        trade_event_at=event, trade_received_at=received,
        tick_size=50, lower_limit=35_000, upper_limit=65_000, state=MarketState.OPEN,
    )
    return Quote(**(fields | changes))


def account(**changes) -> AccountState:
    fields = dict(
        queried_at=DECIDE - timedelta(seconds=5), is_complete=True,
        equity=100_000_000, orderable_cash=100_000_000,
    )
    return AccountState(**(fields | changes))


def score(symbol: str = "DEMO1", value: float | None = 0.5, version: str = "DEMO-model-1"):
    return ModelScore(symbol, version, value)


def entry_inputs(count: int = 1, **changes) -> dict:
    """decide_entry에 넣는 정상 입력 한 벌."""
    names = [f"DEMO{i}" for i in range(1, count + 1)]
    fields = dict(
        selection=selection(count), decided_at=DECIDE, regular_session=True,
        quotes={n: quote(n) for n in names}, account=account(),
        day_start=100_000_000, peak_close=100_000_000, active_halts=(),
        orderable_qty={n: 1_000_000 for n in names},
        scores={n: score(n) for n in names}, gate=GATE, buy_cost=0,
    )
    return fields | changes
