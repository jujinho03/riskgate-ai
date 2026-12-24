"""월별 종목군과 일별 매수 후보 (FA-100 §2, §6)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum

from .clock import TradingCalendar, at_kst, require_aware
from .data import DailyBar, Eligibility, EligibilityStatus, GapReason, check_eligibility
from .errors import DataError, NotReadyError
from .features import FeatureVector, ObservationStatus, compute_adv20
from .policy import FA100, Policy


@dataclass(frozen=True, slots=True)
class UniverseMember:
    symbol: str
    adv20: float  # 월 기준일의 값으로 한 달 동안 고정


@dataclass(frozen=True, slots=True)
class Universe:
    year: int
    month: int
    basis_date: date
    built_at: datetime
    members: tuple[UniverseMember, ...]
    excluded: Mapping[str, str]


def universe_basis_date(calendar: TradingCalendar, year: int, month: int) -> date:
    """월 첫 거래일의 직전 두 번째 거래일."""
    return calendar.shift(calendar.first_of_month(year, month), -2)


def select_universe(
    year: int,
    month: int,
    calendar: TradingCalendar,
    bars: Mapping[str, Iterable[DailyBar]],
    eligibility: Iterable[Eligibility],
    as_of: datetime,
    gaps: Mapping[str, Mapping[date, GapReason]] | None = None,
    policy: Policy = FA100,
) -> Universe:
    """자격을 통과한 종목 중 ADV20 상위 20개. 동률은 종목코드 오름차순.

    자격이나 일봉 누락의 이유를 모르는 종목이 있으면 NotReadyError를 낸다. 모르는 종목을
    그냥 빼면 자료 오류가 결격으로 둔갑해 순위가 달라지기 때문이다.
    """
    require_aware(as_of, "as_of")
    if as_of >= at_kst(date(year, month, 1), time(0)):
        raise NotReadyError(f"{year}-{month:02d}: 전월 말까지 명단이 확정되지 않았습니다")
    basis = universe_basis_date(calendar, year, month)
    items = check_eligibility(eligibility, basis, as_of)
    if set(bars) - set(items):
        raise NotReadyError(f"자격 정보가 없는 종목: {sorted(set(bars) - set(items))}")

    ranked: list[UniverseMember] = []
    excluded: dict[str, str] = {}
    unknown: list[str] = []
    for symbol, item in sorted(items.items()):
        status = item.status(check_price_break=False)
        if status is EligibilityStatus.INELIGIBLE:
            excluded[symbol] = "INELIGIBLE"
            continue
        if status is EligibilityStatus.UNKNOWN:
            unknown.append(symbol)
            continue
        result = compute_adv20(
            symbol, bars.get(symbol, ()), calendar, basis, as_of, (gaps or {}).get(symbol), policy
        )
        if result.status is ObservationStatus.MISSING:
            unknown.append(symbol)
        elif result.adv20 is None:
            excluded[symbol] = result.status.value
        else:
            ranked.append(UniverseMember(symbol, result.adv20))
    if unknown:
        raise NotReadyError(f"자격 또는 일봉을 확인하지 못한 종목: {unknown}")

    ranked.sort(key=lambda m: (-m.adv20, m.symbol))
    for member in ranked[policy.universe_size :]:
        excluded[member.symbol] = "BELOW_TOP"
    return Universe(
        year, month, basis, as_of, tuple(ranked[: policy.universe_size]), excluded
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    symbol: str
    rank: int
    mom20: float
    adv20: float


class SelectionStatus(StrEnum):
    READY = "READY"
    NO_SIGNAL = "NO_SIGNAL"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class Selection:
    entry_date: date
    status: SelectionStatus
    candidates: tuple[Candidate, ...]
    excluded: Mapping[str, str]


def select_candidates(
    universe: Universe,
    calendar: TradingCalendar,
    entry_date: date,
    as_of: datetime,
    features: Mapping[str, FeatureVector],
    eligibility: Iterable[Eligibility],
    policy: Policy = FA100,
) -> Selection:
    """MOM20 > 0인 상위 5개. 순위는 여기서 고정되며 이후 빈자리를 채우지 않는다.

    이유를 모르는 누락이 한 종목이라도 있으면 그날 신규 매수 전체를 막는다(§3).
    """
    if (entry_date.year, entry_date.month) != (universe.year, universe.month):
        raise DataError("진입일의 월과 종목군의 월이 다릅니다")
    basis = calendar.shift(entry_date, -1)
    items = check_eligibility(eligibility, basis, as_of)

    passed: list[tuple[UniverseMember, FeatureVector]] = []
    excluded: dict[str, str] = {}
    blocked = False
    for member in universe.members:
        feature = features.get(member.symbol)
        item = items.get(member.symbol)
        if feature is not None:
            if feature.symbol != member.symbol or feature.basis_date != basis:
                raise DataError(f"{member.symbol}: 변수의 종목 또는 기준일이 다릅니다")
            if feature.as_of > as_of:
                raise DataError(f"{member.symbol}: 변수 계산 시각이 판단 시각보다 늦습니다")
        status = EligibilityStatus.UNKNOWN if item is None else item.status(check_price_break=True)
        if feature is None or feature.status is ObservationStatus.MISSING:
            excluded[member.symbol] = "DATA_MISSING"
            blocked = True
        elif status is EligibilityStatus.UNKNOWN:
            excluded[member.symbol] = "ELIGIBILITY_UNKNOWN"
            blocked = True
        elif status is EligibilityStatus.INELIGIBLE:
            excluded[member.symbol] = "INELIGIBLE"
        elif not feature.is_complete:
            excluded[member.symbol] = feature.status.value
        elif not feature.mom20 > 0:
            excluded[member.symbol] = "MOM_NOT_POSITIVE"
        else:
            passed.append((member, feature))
    if blocked:
        return Selection(entry_date, SelectionStatus.BLOCKED, (), excluded)

    passed.sort(key=lambda p: (-p[1].mom20, -p[0].adv20, p[0].symbol))
    for member, _ in passed[policy.max_candidates :]:
        excluded[member.symbol] = "BELOW_TOP"
    chosen = tuple(
        Candidate(member.symbol, rank, feature.mom20, member.adv20)
        for rank, (member, feature) in enumerate(passed[: policy.max_candidates], start=1)
    )
    status = SelectionStatus.READY if chosen else SelectionStatus.NO_SIGNAL
    return Selection(entry_date, status, chosen, excluded)
