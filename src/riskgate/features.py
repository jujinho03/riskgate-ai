"""변수 계산: ADV20, MOM20, VOL20, DD20 (FA-100 §4)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from statistics import stdev

from .clock import TradingCalendar, at_kst, kst_date, require_aware
from .data import DailyBar, GapReason, index_bars, require_symbol
from .errors import DataError
from .policy import FA100, Policy

FEATURE_VERSION = "mom20-vol20-dd20/1"


class ObservationStatus(StrEnum):
    OK = "OK"
    INSUFFICIENT = "INSUFFICIENT"  # 상장 전이라 관측이 부족함
    NOT_TRADED = "NOT_TRADED"  # 거래정지 또는 무거래가 확인됨
    MISSING = "MISSING"  # 이유를 모르는 누락. 종목 제외가 아니라 전체 중지 사유


def _observe(
    bars: Mapping[date, DailyBar], window: tuple[date, ...], gaps: Mapping[date, GapReason]
) -> tuple[ObservationStatus, int]:
    """관측창의 상태와 유효 관측 개수. 빈 날을 채우지 않는다."""
    valid = 0
    reasons: set[GapReason] = set()
    for day in window:
        bar = bars.get(day)
        if bar is not None:
            if day in gaps:
                raise DataError(f"{bar.symbol} {day}: 일봉과 누락 사유가 함께 있습니다")
            if bar.value_krw > 0:
                valid += 1
            else:
                reasons.add(GapReason.NO_TRADE)
        elif day in gaps:
            reasons.add(GapReason(gaps[day]))
        else:
            return ObservationStatus.MISSING, sum(
                1 for d in window if d in bars and bars[d].value_krw > 0
            )
    if not reasons:
        return ObservationStatus.OK, valid
    if reasons == {GapReason.NOT_LISTED}:
        return ObservationStatus.INSUFFICIENT, valid
    return ObservationStatus.NOT_TRADED, valid


@dataclass(frozen=True, slots=True)
class LiquidityResult:
    symbol: str
    status: ObservationStatus
    obs_count: int
    adv20: float | None  # 원/일


def compute_adv20(
    symbol: str,
    bars: Iterable[DailyBar],
    calendar: TradingCalendar,
    end_date: date,
    as_of: datetime,
    gaps: Mapping[date, GapReason] | None = None,
    policy: Policy = FA100,
) -> LiquidityResult:
    """end_date를 포함한 연속 20거래일 거래대금의 평균."""
    require_symbol(symbol)
    indexed = index_bars(symbol, bars, calendar, end_date, as_of, policy)
    window = calendar.window(end_date, policy.adv_days)
    status, count = _observe(indexed, window, gaps or {})
    if status is not ObservationStatus.OK:
        return LiquidityResult(symbol, status, count, None)
    total = sum(indexed[day].value_krw for day in window)
    return LiquidityResult(symbol, status, count, total / policy.adv_days)


@dataclass(frozen=True, slots=True)
class FeatureVector:
    symbol: str
    basis_date: date  # 직전 거래일 d
    as_of: datetime
    status: ObservationStatus
    obs_count: int
    mom20: float | None
    vol20: float | None
    dd20: float | None
    version: str = FEATURE_VERSION

    @property
    def is_complete(self) -> bool:
        return self.status is ObservationStatus.OK


def compute_features(
    symbol: str,
    bars: Iterable[DailyBar],
    calendar: TradingCalendar,
    entry_date: date,
    as_of: datetime,
    gaps: Mapping[date, GapReason] | None = None,
    policy: Policy = FA100,
) -> FeatureVector:
    """진입일 t의 변수. 직전 거래일 d까지의 연속 종가 21개만 쓴다."""
    require_symbol(symbol)
    require_aware(as_of, "as_of")
    if kst_date(as_of) != entry_date or as_of > at_kst(entry_date, policy.prep_deadline):
        raise DataError("as_of는 진입일 당일이며 준비 마감(08:55) 이전이어야 합니다")
    basis = calendar.shift(entry_date, -1)
    indexed = index_bars(symbol, bars, calendar, basis, as_of, policy)
    window = calendar.window(basis, policy.return_days + 1)
    status, count = _observe(indexed, window, gaps or {})
    if status is not ObservationStatus.OK:
        return FeatureVector(symbol, basis, as_of, status, count, None, None, None)

    closes = [indexed[day].close for day in window]
    returns = [now / before - 1 for before, now in zip(closes, closes[1:])]
    return FeatureVector(
        symbol=symbol,
        basis_date=basis,
        as_of=as_of,
        status=status,
        obs_count=count,
        mom20=closes[-1] / closes[0] - 1,
        vol20=stdev(returns),  # 표본표준편차, 분모 19, 연율화하지 않음
        dd20=closes[-1] / max(closes[1:]) - 1,  # 최근 20개 종가의 최고값 기준
    )
