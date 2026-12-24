"""일봉, 종목 자격, 실시간 호가의 자료형과 검증."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from .clock import TradingCalendar, at_kst, require_aware, require_date
from .errors import DataError, FutureDataError
from .policy import FA100, Policy


def require_int(value: int, name: str, minimum: int = 0) -> int:
    """원과 주는 정수만 받는다. 참/거짓은 파이썬에서 정수로 취급되므로 따로 막는다."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise DataError(f"{name}: 정수가 아닙니다")
    if value < minimum:
        raise DataError(f"{name}: {minimum} 이상이어야 합니다")
    return value


def require_symbol(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise DataError("종목코드는 앞자리 0을 보존한 문자열이어야 합니다")
    return value


@dataclass(frozen=True, slots=True)
class DailyBar:
    """확정된 원주가 일봉. 가격은 원/주, 거래대금은 원이다."""

    symbol: str
    trading_date: date
    open: int
    high: int
    low: int
    close: int
    value_krw: int
    available_at: datetime

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_date(self.trading_date, "trading_date")
        for name in ("open", "high", "low", "close"):
            require_int(getattr(self, name), name, minimum=1)
        require_int(self.value_krw, "value_krw")
        require_aware(self.available_at, "available_at")
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise DataError(f"{self.symbol} {self.trading_date}: 고가·저가가 시가·종가와 맞지 않습니다")


def earliest_available_at(
    trading_date: date, calendar: TradingCalendar, policy: Policy = FA100
) -> datetime:
    """일봉을 쓸 수 있는 가장 이른 시각: 다음 거래일 08:30 KST (FA-100 §9)."""
    return at_kst(calendar.shift(trading_date, 1), policy.daily_ready)


def bars_as_of(bars: Iterable[DailyBar], as_of: datetime) -> tuple[DailyBar, ...]:
    """as_of에 알 수 있던 일봉만 고른다. 정정본은 공개된 뒤부터 반영한다."""
    require_aware(as_of, "as_of")
    chosen: dict[tuple[str, date], DailyBar] = {}
    for bar in bars:
        if bar.available_at > as_of:
            continue
        key = (bar.symbol, bar.trading_date)
        old = chosen.get(key)
        if old is not None and old.available_at == bar.available_at and old != bar:
            raise DataError(f"{key}: 같은 시각에 서로 다른 일봉이 있습니다")
        if old is None or bar.available_at > old.available_at:
            chosen[key] = bar
    return tuple(chosen[key] for key in sorted(chosen))


def index_bars(
    symbol: str,
    bars: Iterable[DailyBar],
    calendar: TradingCalendar,
    last_date: date,
    as_of: datetime,
    policy: Policy = FA100,
) -> dict[date, DailyBar]:
    """한 종목의 일봉을 검증해 날짜로 찾을 수 있게 한다.

    미래 자료를 조용히 버리지 않고 오류를 낸다. 섞여 들어온 원인을 고쳐야 하기 때문이다.
    """
    require_aware(as_of, "as_of")
    result: dict[date, DailyBar] = {}
    for bar in bars:
        if bar.symbol != symbol:
            raise DataError(f"{symbol}: 다른 종목({bar.symbol})의 일봉이 섞였습니다")
        if bar.trading_date not in calendar:
            raise DataError(f"{symbol} {bar.trading_date}: 거래일이 아닙니다")
        if bar.trading_date > last_date or bar.available_at > as_of:
            raise FutureDataError(f"{symbol} {bar.trading_date}: 판단 시각에 알 수 없던 일봉입니다")
        if bar.available_at < earliest_available_at(bar.trading_date, calendar, policy):
            raise DataError(f"{symbol} {bar.trading_date}: 이용 가능 시각이 다음 거래일 08:30보다 이릅니다")
        if bar.trading_date in result:
            raise DataError(f"{symbol} {bar.trading_date}: 일봉이 중복되었습니다")
        result[bar.trading_date] = bar
    return result


class GapReason(StrEnum):
    """일봉이 없는 이유가 확인된 경우. 이유를 모르면 이 값을 넣지 않는다."""

    NOT_LISTED = "NOT_LISTED"
    HALTED = "HALTED"
    NO_TRADE = "NO_TRADE"


class EligibilityStatus(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    INELIGIBLE = "INELIGIBLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class Eligibility:
    """기준일 당시에 알 수 있던 종목 자격. 확인하지 못한 항목은 None이다."""

    symbol: str
    basis_date: date
    known_at: datetime
    kospi_common: bool | None  # 유가증권시장 보통주. 우선주·ETF·ETN·스팩·리츠는 False
    restricted: bool | None  # 관리·거래정지·정리매매
    price_break: bool | None  # 관측창 안의 분할·병합·권리락·배당락 등 기준가 단절

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_date(self.basis_date, "basis_date")
        require_aware(self.known_at, "known_at")
        for name in ("kospi_common", "restricted", "price_break"):
            if getattr(self, name) not in (True, False, None):
                raise DataError(f"{name}: 참, 거짓, None만 허용합니다")

    def status(self, *, check_price_break: bool) -> EligibilityStatus:
        """결격이 하나라도 확인되면 결격, 아니면서 모르는 항목이 있으면 UNKNOWN."""
        passes = [self.kospi_common, None if self.restricted is None else not self.restricted]
        if check_price_break:
            passes.append(None if self.price_break is None else not self.price_break)
        if False in passes:
            return EligibilityStatus.INELIGIBLE
        return EligibilityStatus.UNKNOWN if None in passes else EligibilityStatus.ELIGIBLE


def check_eligibility(
    items: Iterable[Eligibility], basis_date: date, as_of: datetime
) -> dict[str, Eligibility]:
    result: dict[str, Eligibility] = {}
    for item in items:
        if item.basis_date > basis_date or item.known_at > as_of:
            raise FutureDataError(f"{item.symbol}: 판단 시각에 알 수 없던 자격 정보입니다")
        if item.basis_date != basis_date:
            raise DataError(f"{item.symbol}: 자격 기준일이 {basis_date}가 아닙니다")
        if item.symbol in result:
            raise DataError(f"{item.symbol}: 자격 정보가 중복되었습니다")
        result[item.symbol] = item
    return result


class MarketState(StrEnum):
    OPEN = "OPEN"
    HALTED = "HALTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class Quote:
    """실시간 호가와 최근 체결. 호가와 체결의 시각을 따로 가진다.

    호가단위와 가격 제한폭은 거래소 값을 입력으로 받는다. 품질이 나쁜 호가도 기록해야
    하므로 여기서는 자료형만 검사하고, 사용 가능 여부는 위험 심사에서 판단한다.
    """

    symbol: str
    bid: int
    ask: int
    bid_size: int
    ask_size: int
    quote_event_at: datetime | None
    quote_received_at: datetime | None
    last_price: int | None
    trade_event_at: datetime | None
    trade_received_at: datetime | None
    tick_size: int
    lower_limit: int
    upper_limit: int
    state: MarketState

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        for name in ("bid", "ask", "bid_size", "ask_size"):
            require_int(getattr(self, name), name)
        for name in ("tick_size", "lower_limit", "upper_limit"):
            require_int(getattr(self, name), name, minimum=1)
        if self.last_price is not None:
            require_int(self.last_price, "last_price", minimum=1)
        for name in ("quote_event_at", "quote_received_at", "trade_event_at", "trade_received_at"):
            if getattr(self, name) is not None:
                require_aware(getattr(self, name), name)
        if not isinstance(self.state, MarketState):
            raise DataError("state: MarketState가 아닙니다")
