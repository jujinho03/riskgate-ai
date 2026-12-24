"""종목군, 매수 후보, AI 보류. 모든 자료는 DEMO 합성 데이터다."""

from datetime import date, timedelta

import pytest
from demo import BASIS, CAL, ENTRY, GATE, PREP, bar, bars, eligible, score

from riskgate import (
    DataError,
    FeatureVector,
    FutureDataError,
    GapReason,
    ModelGate,
    NotReadyError,
    ObservationStatus,
    ScoreStatus,
    SelectionStatus,
    Universe,
    UniverseMember,
    at_kst,
    earliest_available_at,
    judge_score,
    select_candidates,
    select_universe,
    universe_basis_date,
)

M = universe_basis_date(CAL, 2030, 3)
BUILT = earliest_available_at(M, CAL)


def build(values: dict[str, int], *, eligibility=None, as_of=BUILT, rows=None, gaps=None):
    rows = rows or {s: bars(s, M, [100] * 20, [v] * 20) for s, v in values.items()}
    items = eligibility or [eligible(s, M) for s in values]
    return select_universe(2030, 3, CAL, rows, items, as_of, gaps)


# ---- 종목군


def test_basis_is_second_trading_day_before_month_start():
    # DEMO 달력: 3월 첫 거래일 3/1(금), 그 직전은 2/28(목), 두 번째는 2/27(수)
    assert M == date(2030, 2, 27)
    assert BUILT.date() == date(2030, 2, 28)


def test_top_20_by_adv20():
    u = build({f"D{i:02d}": i * 1_000_000 for i in range(1, 23)})
    assert [m.symbol for m in u.members] == [f"D{i:02d}" for i in range(22, 2, -1)]
    assert u.excluded == {"D01": "BELOW_TOP", "D02": "BELOW_TOP"}


def test_tie_at_the_20th_place_uses_symbol_order():
    values = {f"D{i:02d}": 5_000_000 for i in range(1, 20)} | {"Z9": 1_000_000, "Z1": 1_000_000}
    u = build(values)
    assert len(u.members) == 20
    assert u.members[-1].symbol == "Z1"
    assert u.excluded == {"Z9": "BELOW_TOP"}


@pytest.mark.parametrize("bad", [{"kospi_common": False}, {"restricted": True}])
def test_ineligible_symbol_is_excluded_even_with_top_value(bad):
    u = build({"A": 9, "B": 1}, eligibility=[eligible("A", M, **bad), eligible("B", M)])
    assert [m.symbol for m in u.members] == ["B"]
    assert u.excluded == {"A": "INELIGIBLE"}


def test_unknown_status_or_missing_bar_stops_the_month():
    with pytest.raises(NotReadyError, match="A"):
        build({"A": 9, "B": 1}, eligibility=[eligible("A", M, restricted=None), eligible("B", M)])
    rows = {"A": bars("A", M, [100] * 19), "B": bars("B", M, [100] * 20)}
    with pytest.raises(NotReadyError, match="A"):
        build({"A": 1, "B": 1}, rows=rows)
    with pytest.raises(NotReadyError, match="자격 정보가 없는"):
        build({"A": 9, "B": 1}, eligibility=[eligible("B", M)])


def test_explained_gap_excludes_only_that_symbol():
    first = CAL.window(M, 20)[0]
    rows = {"A": bars("A", M, [100] * 19), "B": bars("B", M, [100] * 20)}
    u = build({"A": 1, "B": 1}, rows=rows, gaps={"A": {first: GapReason.NOT_LISTED}})
    assert [m.symbol for m in u.members] == ["B"]
    assert u.excluded == {"A": "INSUFFICIENT"}


def test_universe_must_be_fixed_before_the_month_starts():
    with pytest.raises(NotReadyError, match="전월 말"):
        build({"A": 1}, as_of=at_kst(date(2030, 3, 1), BUILT.time()))


def test_universe_rejects_future_information():
    rows = {"A": bars("A", M, [100] * 20) + [bar("A", CAL.shift(M, 1), 100)]}
    with pytest.raises(FutureDataError):
        build({"A": 1}, rows=rows)
    late = eligible("A", M, known_at=BUILT + timedelta(seconds=1))
    with pytest.raises(FutureDataError):
        build({"A": 1}, eligibility=[late])


# ---- 매수 후보


def feature(symbol, mom, status=ObservationStatus.OK):
    ok = status is ObservationStatus.OK
    return FeatureVector(
        symbol, BASIS, PREP, status, 21 if ok else 20, mom if ok else None,
        0.01 if ok else None, 0.0 if ok else None,
    )


def pick(moms: dict[str, float], *, adv=None, items=None, changed=None):
    adv = adv or {}
    universe = Universe(
        2030, 3, M, BUILT, tuple(UniverseMember(s, adv.get(s, 1.0)) for s in moms), {}
    )
    rows = {s: feature(s, m) for s, m in moms.items()} | (changed or {})
    rows = {s: f for s, f in rows.items() if f is not None}
    items = items if items is not None else [eligible(s) for s in moms]
    return select_candidates(universe, CAL, ENTRY, PREP, rows, items)


def test_top_5_in_order_without_refill():
    result = pick({"A": 0.01, "B": 0.06, "C": 0.03, "D": 0.05, "E": 0.02, "F": 0.04})
    assert [c.symbol for c in result.candidates] == ["B", "D", "F", "C", "E"]
    assert [c.rank for c in result.candidates] == [1, 2, 3, 4, 5]
    assert result.excluded == {"A": "BELOW_TOP"}


def test_zero_momentum_is_not_a_signal():
    result = pick({"A": 0.0, "B": 1e-12, "C": -0.1})
    assert [c.symbol for c in result.candidates] == ["B"]
    assert pick({"A": 0.0}).status is SelectionStatus.NO_SIGNAL


def test_momentum_tie_uses_adv_then_symbol():
    result = pick({"C": 0.1, "B": 0.1, "A": 0.1}, adv={"C": 9.0, "B": 1.0, "A": 1.0})
    assert [c.symbol for c in result.candidates] == ["C", "A", "B"]


def test_equal_returns_from_different_prices_are_a_real_tie():
    from riskgate import compute_features

    closes = {"A": [100] * 20 + [110], "B": [700] * 20 + [770]}
    moms = {s: compute_features(s, bars(s, BASIS, c), CAL, ENTRY, PREP).mom20 for s, c in closes.items()}
    assert moms["A"] == moms["B"]


def test_known_ineligible_or_short_history_excludes_only_that_symbol():
    result = pick(
        {"A": 0.3, "B": 0.2, "C": 0.1},
        items=[eligible("A", price_break=True), eligible("B"), eligible("C")],
        changed={"B": feature("B", None, ObservationStatus.INSUFFICIENT)},
    )
    assert [c.symbol for c in result.candidates] == ["C"]
    assert result.excluded == {"A": "INELIGIBLE", "B": "INSUFFICIENT"}


@pytest.mark.parametrize(
    "case",
    [
        {"changed": {"A": feature("A", None, ObservationStatus.MISSING)}},
        {"changed": {"A": None}},
        {"items": [eligible("A", price_break=None), eligible("B")]},
        {"items": [eligible("B")]},
    ],
)
def test_unexplained_missing_blocks_all_buys_today(case):
    result = pick({"A": 0.3, "B": 0.2}, **case)
    assert (result.status, result.candidates) == (SelectionStatus.BLOCKED, ())


def test_wrong_month_or_wrong_basis_is_rejected():
    stale = FeatureVector("A", CAL.shift(BASIS, -1), PREP, ObservationStatus.OK, 21, 0.1, 0.1, 0.0)
    with pytest.raises(DataError, match="기준일"):
        pick({"A": 0.1}, changed={"A": stale})
    with pytest.raises(DataError, match="월"):
        select_candidates(
            Universe(2030, 2, M, BUILT, (), {}), CAL, ENTRY, PREP, {}, []
        )


# ---- AI 보류


@pytest.mark.parametrize(
    ("value", "hold"), [(0.0, False), (0.7999999, False), (0.8, True), (1.0, True)]
)
def test_threshold_itself_is_held(value, hold):
    result = judge_score("DEMO1", score(value=value), GATE)
    assert (result.status, result.hold, result.allows_buy) == (ScoreStatus.OK, hold, not hold)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.01, 1.01, True, "0.5"])
def test_abnormal_score_never_allows_buy(value):
    result = judge_score("DEMO1", score(value=value), GATE)
    assert (result.status, result.hold, result.allows_buy) == (ScoreStatus.INVALID_OUTPUT, None, False)


def test_missing_score_model_or_version_never_allows_buy():
    for s, g in [(None, GATE), (score(value=None), GATE), (score(), None)]:
        assert judge_score("DEMO1", s, g).status is ScoreStatus.MISSING
        assert not judge_score("DEMO1", s, g).allows_buy
    old = judge_score("DEMO1", score(version="DEMO-model-0"), GATE)
    assert (old.status, old.allows_buy) == (ScoreStatus.VERSION_MISMATCH, False)


def test_gate_and_symbol_validation():
    with pytest.raises(DataError):
        ModelGate("DEMO", float("nan"))
    with pytest.raises(DataError):
        judge_score("DEMO2", score("DEMO1"), GATE)
