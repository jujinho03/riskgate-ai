"""시간대와 거래일. 현재 시각을 직접 읽지 않고 항상 입력으로 받는다."""

from bisect import bisect_left
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone

from .errors import DataError

# 한국은 서머타임이 없어 고정 +09:00으로 충분하다. 시간대 자료 설치가 필요 없다.
KST = timezone(timedelta(hours=9), "KST")


def require_aware(value: datetime, name: str) -> datetime:
    """시간대가 없는 시각을 거부한다."""
    if not isinstance(value, datetime):
        raise DataError(f"{name}: datetime이 아닙니다")
    if value.utcoffset() is None:
        raise DataError(f"{name}: 시간대가 없습니다")
    return value


def require_date(value: date, name: str) -> date:
    # datetime은 date의 하위 자료형이라 따로 막아야 한다.
    if not isinstance(value, date) or isinstance(value, datetime):
        raise DataError(f"{name}: 날짜(date)가 아닙니다")
    return value


def at_kst(day: date, clock: time) -> datetime:
    return datetime.combine(require_date(day, "day"), clock, KST)


def kst_date(moment: datetime) -> date:
    return require_aware(moment, "moment").astimezone(KST).date()


class TradingCalendar:
    """거래소 거래일 목록. 달력 날짜가 아니라 거래일 기준으로 앞뒤를 센다."""

    def __init__(self, days: Iterable[date]):
        self._days = tuple(days)
        for day in self._days:
            require_date(day, "거래일")
        if any(a >= b for a, b in zip(self._days, self._days[1:])):
            raise DataError("거래일은 중복 없이 오름차순이어야 합니다")

    def __contains__(self, day: date) -> bool:
        i = bisect_left(self._days, day)
        return i < len(self._days) and self._days[i] == day

    def shift(self, day: date, count: int) -> date:
        """day에서 count 거래일만큼 떨어진 거래일. 음수면 과거."""
        if day not in self:
            raise DataError(f"{day}: 거래일이 아닙니다")
        i = bisect_left(self._days, day) + count
        if not 0 <= i < len(self._days):
            raise DataError(f"{day}에서 {count} 거래일: 달력 범위를 벗어났습니다")
        return self._days[i]

    def window(self, end: date, count: int) -> tuple[date, ...]:
        """end를 포함한 최근 count 거래일."""
        first = self.shift(end, 1 - count)
        i = bisect_left(self._days, first)
        return self._days[i : i + count]

    def first_of_month(self, year: int, month: int) -> date:
        i = bisect_left(self._days, date(year, month, 1))
        if i == 0:
            raise DataError(f"{year}-{month:02d}: 이전 거래일이 없어 월초를 확인할 수 없습니다")
        if i == len(self._days) or (self._days[i].year, self._days[i].month) != (year, month):
            raise DataError(f"{year}-{month:02d}: 달력에 거래일이 없습니다")
        return self._days[i]
