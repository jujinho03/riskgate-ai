"""일봉 검증과 변수 계산. 모든 자료는 DEMO 합성 데이터다."""

from datetime import date, datetime, timedelta, timezone

import pytest
from demo import BASIS, CAL, ENTRY, PREP, bar, bars, eligible

from riskgate import (
    DataError,
    FutureDataError,
    GapReason,
    ObservationStatus,
    TradingCalendar,
    at_kst,
    bars_as_of,
    compute_adv20,
    compute_features,
    earliest_available_at,
)

S = "DEMO1"


def features(rows, **kwargs):
    return compute_features(S, rows, CAL, ENTRY, kwargs.pop("as_of", PREP), **kwargs)


# ---- 일봉 정합성과 시각


@pytest.mark.parametrize(
    "changes",
    [
        {"low": 101}, {"high": 99}, {"open": 0}, {"close": -1}, {"close": 100.0},
        {"open": True}, {"value_krw": -1}, {"value_krw": 1.5},
    ],
)
def test_bad_bar_is_rejected(changes):
    with pytest.raises(DataError):
        bar(S, BASIS, 100, **changes)


def test_bar_accepts_prices_on_the_edge():
    b = bar(S, BASIS, 100, open=90, low=90, high=100)
    assert (b.low, b.high) == (90, 100)


def test_naive_time_is_rejected():
    with pytest.raises(DataError, match="시간대"):
        bar(S, BASIS, 100, available_at=datetime(2030, 3, 15, 8, 30))
    with pytest.raises(DataError, match="시간대"):
        features(bars(S, BASIS, [100] * 21), as_of=datetime(2030, 3, 15, 8, 55))
    with pytest.raises(DataError, match="시간대"):
        eligible(S, known_at=datetime(2030, 3, 14, 9, 0))


def test_friday_bar_opens_on_monday_0830():
    friday = date(2030, 3, 15)
    assert earliest_available_at(friday, CAL) == datetime.fromisoformat("2030-03-18T08:30:00+09:00")


def test_other_timezone_is_compared_as_the_same_moment():
    utc = PREP.astimezone(timezone.utc)
    assert features(bars(S, BASIS, [100] * 21), as_of=utc).is_complete


def test_bar_claiming_to_be_available_too_early_is_rejected():
    rows = bars(S, BASIS, [100] * 21)
    early = earliest_available_at(BASIS, CAL) - timedelta(seconds=1)
    rows[-1] = bar(S, BASIS, 100, available_at=early)
    with pytest.raises(DataError, match="08:30보다"):
        features(rows)


def test_bar_is_usable_exactly_at_0830_but_not_before():
    rows = bars(S, BASIS, [100] * 21)
    ready = at_kst(ENTRY, PREP.time().replace(hour=8, minute=30))
    assert features(rows, as_of=ready).is_complete
    with pytest.raises(FutureDataError):
        features(rows, as_of=ready - timedelta(seconds=1))


def test_future_bar_is_an_error_not_silently_dropped():
    rows = bars(S, BASIS, [100] * 21) + [bar(S, ENTRY, 999)]
    with pytest.raises(FutureDataError):
        features(rows)
    assert features(bars_as_of(rows, PREP)).mom20 == 0


def test_as_of_after_preparation_deadline_is_rejected():
    with pytest.raises(DataError, match="08:55"):
        features(bars(S, BASIS, [100] * 21), as_of=PREP + timedelta(seconds=1))


def test_correction_is_used_only_after_it_was_published():
    original = bar(S, BASIS, 100)
    fixed = bar(S, BASIS, 120, available_at=PREP + timedelta(days=3))
    assert bars_as_of([fixed, original], PREP) == (original,)
    assert bars_as_of([original, fixed], PREP + timedelta(days=3)) == (fixed,)


def test_duplicate_wrong_symbol_and_holiday_bars_are_rejected():
    rows = bars(S, BASIS, [100] * 21)
    with pytest.raises(DataError, match="중복"):
        features(rows + [rows[-1]])
    with pytest.raises(DataError, match="다른 종목"):
        features(rows[:-1] + [bar("DEMO2", BASIS, 100)])
    sunday = bar(S, BASIS, 100, trading_date=date(2030, 3, 10))
    with pytest.raises(DataError, match="거래일이 아닙니다"):
        features(rows + [sunday])


def test_calendar_rejects_unsorted_days_and_out_of_range():
    with pytest.raises(DataError):
        TradingCalendar([date(2030, 1, 3), date(2030, 1, 2)])
    with pytest.raises(DataError):
        CAL.shift(date(2030, 1, 1), -1)


# ---- 변수: 손계산 값


def test_features_rise_on_last_day():
    # 종가 10,000이 20번, 마지막 11,000. 수익률은 0이 19개, 0.1이 1개.
    # 평균 0.005, 분산 (0.1^2 - 20*0.005^2)/19 = 0.0095/19 = 0.0005
    f = features(bars(S, BASIS, [10_000] * 20 + [11_000]))
    assert f.obs_count == 21
    assert f.mom20 == pytest.approx(0.1)
    assert f.vol20 == pytest.approx(0.0005**0.5)
    assert f.dd20 == 0


def test_features_fall_on_last_day():
    f = features(bars(S, BASIS, [10_000] * 20 + [9_000]))
    assert f.mom20 == pytest.approx(-0.1)
    assert f.vol20 == pytest.approx(0.0005**0.5)
    assert f.dd20 == pytest.approx(-0.1)


def test_mom_uses_21_closes_but_dd_uses_only_the_last_20():
    # 첫 종가 20,000은 MOM20의 분모지만 DD20의 최고값에는 들어가지 않는다.
    f = features(bars(S, BASIS, [20_000] + [10_000] * 19 + [8_000]))
    assert f.mom20 == pytest.approx(8_000 / 20_000 - 1)  # -0.6
    assert f.dd20 == pytest.approx(8_000 / 10_000 - 1)  # -0.2


def test_adv20_hand_value_and_window():
    # 1~20백만원의 평균은 10.5백만원. 그 전날의 큰 거래대금은 들어가지 않는다.
    values = [999_000_000] + [i * 1_000_000 for i in range(1, 21)]
    r = compute_adv20(S, bars(S, BASIS, [100] * 21, values), CAL, BASIS, PREP)
    assert (r.status, r.obs_count, r.adv20) == (ObservationStatus.OK, 20, 10_500_000)


# ---- 관측 개수와 결측


def test_21_closes_are_enough_and_20_are_not():
    assert features(bars(S, BASIS, [100] * 21)).status is ObservationStatus.OK
    first = CAL.window(BASIS, 21)[0]
    f = features(bars(S, BASIS, [100] * 20), gaps={first: GapReason.NOT_LISTED})
    assert (f.status, f.obs_count) == (ObservationStatus.INSUFFICIENT, 20)
    assert f.mom20 is f.vol20 is f.dd20 is None


def test_unexplained_gap_is_missing_not_insufficient():
    f = features(bars(S, BASIS, [100] * 20))
    assert (f.status, f.obs_count) == (ObservationStatus.MISSING, 20)


def test_adv20_needs_20_days():
    assert compute_adv20(S, bars(S, BASIS, [100] * 20), CAL, BASIS, PREP).adv20 is not None
    short = compute_adv20(S, bars(S, BASIS, [100] * 19), CAL, BASIS, PREP)
    assert (short.status, short.adv20) == (ObservationStatus.MISSING, None)


@pytest.mark.parametrize("reason", [GapReason.HALTED, GapReason.NO_TRADE])
def test_halt_inside_window_excludes_without_filling(reason):
    rows = bars(S, BASIS, [100] * 21)
    removed = rows.pop(10)
    f = features(rows, gaps={removed.trading_date: reason})
    assert (f.status, f.mom20) == (ObservationStatus.NOT_TRADED, None)


def test_zero_value_day_is_not_a_valid_observation():
    f = features(bars(S, BASIS, [100] * 21, [1] * 20 + [0]))
    assert (f.status, f.obs_count) == (ObservationStatus.NOT_TRADED, 20)


def test_bar_and_gap_reason_on_the_same_day_conflict():
    with pytest.raises(DataError, match="함께"):
        features(bars(S, BASIS, [100] * 21), gaps={BASIS: GapReason.HALTED})
