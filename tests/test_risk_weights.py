"""위험 심사, 정수 수량, 원금 비중. 모든 자료는 DEMO 합성 데이터다."""

import random
from datetime import timedelta
from fractions import Fraction

import pytest
from demo import (
    DECIDE, ENTRY, GATE, account, entry_inputs, quote, score, selection,
)

from riskgate import (
    RESEARCH_BUY_COST,
    Arm,
    DataError,
    Decision,
    InvariantError,
    LossReason,
    MarketState,
    RiskVerdict,
    ScoreStatus,
    Side,
    check_loss,
    daily_weights,
    decide_entry,
    latest_valid_quote_at,
    principal_limit,
    recheck_entry,
)


def one(**changes) -> RiskVerdict:
    (verdict,) = decide_entry(**entry_inputs(**changes))
    return verdict


# ---- 손실 기준


@pytest.mark.parametrize(
    ("equity", "expected"),
    [
        (98_000_001, ()),
        (98_000_000, (LossReason.DAILY_LOSS,)),
        (95_000_001, (LossReason.DAILY_LOSS,)),
        (95_000_000, (LossReason.DAILY_LOSS, LossReason.DRAWDOWN)),
        (0, (LossReason.DAILY_LOSS, LossReason.DRAWDOWN)),
    ],
)
def test_loss_boundaries(equity, expected):
    assert check_loss(equity, 100_000_000, 100_000_000) == expected


def test_drawdown_alone():
    # 당일은 0%지만 최고값 1억 대비 -5%
    assert check_loss(95_000_000, 95_000_000, 100_000_000) == (LossReason.DRAWDOWN,)


@pytest.mark.parametrize("args", [(None, 1, 1), (1, None, 1), (1, 1, 0), (float("nan"), 1, 1), (-1, 1, 1)])
def test_unknown_valuation_is_a_halt_reason(args):
    assert check_loss(*args) == (LossReason.VALUATION_UNKNOWN,)


# ---- 수량: 손계산 값


def test_symbol_cap_quantity():
    # 1억 x 20% / 50,000 = 400주, 한도 1억 x 15% / 50,000 = 300주
    v = one()
    assert (v.target_qty, v.rule_qty, v.final_qty) == (400, 300, 300)
    assert v.decision is Decision.REDUCE
    assert v.reasons == ("SYMBOL_CAP", "STRESS_BUDGET")  # 15%와 0.45%/3%는 같은 값
    assert (v.symbol, v.side, v.cycle_id, v.limit_price) == ("DEMO1", Side.BUY, "2030-03-15:ENTRY", 50_000)


def test_quantity_rounds_down():
    # ask 33,350: 20,000,000/33,350 = 599.7, 15,000,000/33,350 = 449.8
    q = quote(bid=33_300, ask=33_350, lower_limit=30_000)
    v = one(quotes={"DEMO1": q})
    assert (v.target_qty, v.rule_qty) == (599, 449)


def test_cash_limit_includes_buy_cost():
    # 10,005,000 / 1.0005 = 10,000,000 -> 200주. 1원 모자라면 199주
    cost = Fraction(5, 10_000)
    v = one(account=account(orderable_cash=10_005_000), buy_cost=cost)
    assert (v.rule_qty, v.reasons) == (200, ("CASH",))
    assert one(account=account(orderable_cash=10_004_999), buy_cost=cost).rule_qty == 199


def test_gross_cap_counts_positions_and_open_buys():
    # 1억 x 75% - (6천만 + 1천만) = 5백만 -> 100주
    held = account(position_values={"X": 60_000_000}, open_buy_values={"Y": 10_000_000})
    v = one(account=held)
    assert (v.rule_qty, v.reasons) == (100, ("GROSS_CAP",))
    full = account(position_values={"X": 75_000_000})
    assert (one(account=full).final_qty, one(account=full).decision) == (0, Decision.HOLD)


def test_five_candidates_reach_exactly_75_percent():
    verdicts = decide_entry(**entry_inputs(5))
    assert [v.final_qty for v in verdicts] == [300] * 5
    assert sum(v.final_qty * v.limit_price for v in verdicts) == 75_000_000


def test_displayed_ask_size_and_orderable_quantity_limit():
    assert one(quotes={"DEMO1": quote(ask_size=7)}).final_qty == 7
    assert one(orderable_qty={"DEMO1": 9}).final_qty == 9
    v = one(orderable_qty={})
    assert (v.final_qty, v.reasons) == (0, ("ORDERABLE_QTY_UNKNOWN",))


def test_less_than_one_share_is_no_order():
    v = one(account=account(equity=100_000, orderable_cash=100_000), day_start=100_000, peak_close=100_000)
    assert (v.target_qty, v.final_qty, v.decision) == (0, 0, Decision.HOLD)


def test_stress_budget_formula():
    limit = principal_limit(
        base_equity=Fraction(1), equity=Fraction(1), symbol_exposure=Fraction(5, 100),
        gross_exposure=Fraction(0), cash=Fraction(1), buy_cost=Fraction(0),
    )
    assert (limit.amount, limit.binding) == (Fraction(10, 100), ("SYMBOL_CAP",))


# ---- 매수 금지 조건


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"account": account(equity=98_000_000)}, "DAILY_LOSS"),
        ({"day_start": 95_000_000, "account": account(equity=95_000_000)}, "DRAWDOWN"),
        ({"account": account(equity=None)}, "VALUATION_UNKNOWN"),
        ({"peak_close": None}, "VALUATION_UNKNOWN"),
        ({"active_halts": ("UNKNOWN_SELL",)}, "HALT:UNKNOWN_SELL"),
        ({"account": account(is_complete=False)}, "ACCOUNT_NOT_READY"),
        ({"account": account(queried_at=DECIDE)}, "ACCOUNT_NOT_READY"),
        ({"account": account(has_carryover=True)}, "CARRYOVER_UNRESOLVED"),
        ({"account": account(open_buy_values={"DEMO1": 1})}, "ALREADY_EXPOSED"),
        ({"regular_session": False}, "NOT_REGULAR_SESSION"),
        ({"quotes": {}}, "QUOTE_MISSING"),
        ({"quotes": {"DEMO1": quote(state=MarketState.HALTED)}}, "HALTED"),
        ({"quotes": {"DEMO1": quote(state=MarketState.UNKNOWN)}}, "MARKET_STATE_UNKNOWN"),
        ({"quotes": {"DEMO1": quote(ask_size=0)}}, "QUOTE_INVALID"),
        ({"quotes": {"DEMO1": quote(bid=50_050)}}, "QUOTE_INVALID"),
        ({"quotes": {"DEMO1": quote(ask=50_001)}}, "PRICE_RULE"),
        ({"quotes": {"DEMO1": quote(upper_limit=49_950)}}, "PRICE_RULE"),
        ({"quotes": {"DEMO1": quote(quote_event_at=None)}}, "QUOTE_TIME_INVALID"),
        ({"quotes": {"DEMO1": quote(quote_received_at=DECIDE)}}, "QUOTE_TIME_INVALID"),
        ({"quotes": {"DEMO1": quote(trade_received_at=DECIDE)}}, "TRADE_TIME_INVALID"),
    ],
)
def test_buy_is_blocked(changes, reason):
    v = one(**changes)
    assert (v.rule_qty, v.final_qty, v.decision, v.ai) == (0, 0, Decision.HOLD, None)
    assert reason in v.reasons


def test_quote_age_boundary():
    assert one(quotes={"DEMO1": quote(age=3.0)}).final_qty == 300
    v = one(quotes={"DEMO1": quote(age=3.001)})
    assert (v.final_qty, v.reasons) == (0, ("QUOTE_STALE",))


def test_quote_skew_boundary_against_latest_valid_candidate():
    def second(age):
        quotes = {"DEMO1": quote("DEMO1", age=0.5), "DEMO2": quote("DEMO2", age=age)}
        return decide_entry(**entry_inputs(2, quotes=quotes))[1]

    assert second(2.5).final_qty == 300
    assert second(2.501).reasons == ("QUOTE_SKEW",)


def test_spread_boundary():
    # (ask-bid)/중간값: 30/10,000 = 0.30%는 허용, 31/9,999.5는 초과
    base = dict(tick_size=1, lower_limit=1, upper_limit=20_000)
    assert one(quotes={"DEMO1": quote(bid=9_985, ask=10_015, **base)}).final_qty > 0
    assert one(quotes={"DEMO1": quote(bid=9_984, ask=10_015, **base)}).reasons == ("SPREAD",)


def test_one_late_quote_does_not_change_the_others():
    cash_tight = account(orderable_cash=40_000_000)
    normal = decide_entry(**entry_inputs(5, account=cash_tight))
    quotes = {f"DEMO{i}": quote(f"DEMO{i}") for i in range(1, 6)}
    quotes["DEMO2"] = quote("DEMO2", age=10)
    late = decide_entry(**entry_inputs(5, account=cash_tight, quotes=quotes))
    assert [v.final_qty for v in normal] == [300, 300, 200, 0, 0]
    assert [v.final_qty for v in late] == [300, 0, 200, 0, 0]


def test_decision_time_must_be_exactly_0905_kst():
    with pytest.raises(DataError, match="09:05"):
        one(decided_at=DECIDE + timedelta(seconds=1))
    with pytest.raises(DataError, match="시간대"):
        one(decided_at=DECIDE.replace(tzinfo=None))


def test_no_signal_makes_no_verdict():
    assert decide_entry(**entry_inputs(0)) == ()


# ---- AI는 줄이기만 한다


def test_ai_hold_keeps_rule_quantity_and_leaves_cash():
    held = decide_entry(**entry_inputs(
        2, account=account(orderable_cash=20_000_000),
        scores={"DEMO1": score("DEMO1", 0.8), "DEMO2": score("DEMO2", 0.1)},
    ))
    assert [(v.rule_qty, v.final_qty) for v in held] == [(300, 0), (100, 100)]
    assert held[0].reasons[-1] == "AI_HOLD"


@pytest.mark.parametrize("value", [None, float("nan"), 1.5])
def test_bad_score_means_no_buy(value):
    v = one(scores={"DEMO1": score(value=value)})
    assert (v.rule_qty, v.final_qty, v.decision) == (300, 0, Decision.HOLD)
    assert v.ai.status is not ScoreStatus.OK


# ---- 발송 직전 재심사


def recheck(verdict, now=DECIDE + timedelta(seconds=10), **changes):
    q = changes.pop("quote", quote(now=now))
    fields = dict(
        checked_at=now, regular_session=True, quote=q,
        latest_quote_at=latest_valid_quote_at([q], now), account=account(),
        day_start=100_000_000, peak_close=100_000_000, active_halts=(),
        orderable_qty=1_000_000, buy_cost=0,
    )
    return recheck_entry(verdict, **(fields | changes))


def test_recheck_never_increases_even_if_price_falls_or_equity_rises():
    cheap = quote(now=DECIDE + timedelta(seconds=10), bid=39_950, ask=40_000)
    rich = account(equity=200_000_000, orderable_cash=200_000_000)
    assert recheck(one(), quote=cheap, account=rich).final_qty == 300


def test_recheck_reduces_when_price_rises():
    # 15,000,000 / 60,000 = 250주
    higher = quote(now=DECIDE + timedelta(seconds=10), bid=59_950, ask=60_000)
    v = recheck(one(), quote=higher)
    assert (v.target_qty, v.final_qty, v.limit_price) == (400, 250, 60_000)


def test_recheck_blocks_after_window_and_on_new_halt():
    last = DECIDE + timedelta(seconds=59)
    assert recheck(one(), now=last).final_qty == 300
    assert "ENTRY_WINDOW_CLOSED" in recheck(one(), now=DECIDE + timedelta(seconds=60)).reasons
    assert recheck(one(), active_halts=("AUTH",)).final_qty == 0
    assert "DAILY_LOSS" in recheck(one(), account=account(equity=98_000_000)).reasons


def test_recheck_does_not_revive_a_held_order():
    held = one(scores={"DEMO1": score(value=0.9)})
    assert recheck(held) is held


# ---- 불변식


def test_verdict_rejects_increasing_quantity():
    with pytest.raises(InvariantError):
        RiskVerdict(
            "DEMO1", Side.BUY, ENTRY, "ENTRY", Decision.APPROVE, 10, 5, 6, 100, 1, None, (),
            DECIDE, "DEMO",
        )


def test_invariants_hold_for_many_random_demo_inputs():
    rng = random.Random(20301224)
    bought = 0
    for _ in range(3_000):
        n = rng.randint(1, 5)
        names = [f"DEMO{i}" for i in range(1, n + 1)]
        equity = rng.randint(1_000_000, 500_000_000)
        cost = Fraction(rng.randint(0, 50), 10_000)
        acc = account(
            equity=equity, orderable_cash=rng.randint(0, equity),
            position_values={"X": rng.randint(0, equity)} if rng.random() < 0.5 else {},
        )
        quotes = {}
        for name in names:
            ask = rng.randint(1_000, 400_000)
            quotes[name] = quote(
                name, age=rng.choice([0.5, 1, 2, 4]), bid=max(1, ask - rng.randint(0, 400)), ask=ask,
                ask_size=rng.randint(0, 5_000), tick_size=1, lower_limit=1, upper_limit=10**6,
            )
        verdicts = decide_entry(**entry_inputs(
            n, account=acc, quotes=quotes, buy_cost=cost,
            day_start=int(equity * rng.uniform(0.95, 1.04)), peak_close=equity,
            orderable_qty={s: rng.randint(0, 10_000) for s in names},
            scores={s: score(s, rng.choice([0.1, 0.79, 0.8, None])) for s in names},
        ))
        spent = 0
        for v in verdicts:
            assert 0 <= v.final_qty <= v.rule_qty <= v.target_qty
            if v.final_qty:
                assert v.ai.allows_buy
                principal = v.final_qty * v.limit_price
                assert principal * 100 <= equity * 15
                assert v.final_qty <= quotes[v.symbol].ask_size
                spent += principal
                bought += 1
        assert spent * (1 + cost) <= acc.orderable_cash
        if spent:
            assert (spent + acc.gross_exposure) * 100 <= equity * 75
    assert bought > 500  # 전부 0이라서 통과한 것이 아님을 확인


# ---- 일봉 검증용 원금 비중


def weights(arm, count=5, **changes):
    fields = dict(
        selection=selection(count), arm=arm, equity=1.0, cash=1.0, has_carryover=False,
        active_halts=(), buy_cost=RESEARCH_BUY_COST,
        scores={f"DEMO{i}": score(f"DEMO{i}", 0.5) for i in range(1, 6)}, gate=GATE,
    )
    return daily_weights(**(fields | changes))


def test_rules_weight_is_15_percent_each():
    result = weights(Arm.RULES)
    assert [w.final_weight for w in result] == [0.15] * 5
    assert all(w.target_weight == 0.2 and w.ai is None for w in result)


def test_base_arm_shrinks_equally_to_pay_costs():
    # 5 x 20% x 1.0005 = 100.05% > 100% -> 각각 0.2/1.0005
    result = weights(Arm.BASE)
    assert [w.final_weight for w in result] == pytest.approx([0.2 / 1.0005] * 5)
    assert sum(w.final_weight for w in result) * 1.0005 == pytest.approx(1)
    assert [w.final_weight for w in weights(Arm.BASE, 4)] == [0.2] * 4


def test_ai_arm_leaves_held_weight_in_cash():
    scores = {f"DEMO{i}": score(f"DEMO{i}", 0.9 if i == 2 else 0.1) for i in range(1, 6)}
    result = weights(Arm.RULES_AI, scores=scores)
    assert [w.final_weight for w in result] == [0.15, 0, 0.15, 0.15, 0.15]
    assert [w.rule_weight for w in result] == [0.15] * 5
    assert all(w.final_weight == 0 for w in weights(Arm.RULES_AI, scores={}))


def test_cash_shortage_scales_before_ai():
    # 현금 30%: 75% -> 30%, 각각 6%. 보류분은 다른 종목으로 가지 않는다
    scores = {f"DEMO{i}": score(f"DEMO{i}", 0.9 if i == 1 else 0.1) for i in range(1, 6)}
    result = weights(Arm.RULES_AI, scores=scores, cash=0.3, buy_cost=0)
    assert [w.final_weight for w in result] == pytest.approx([0, 0.06, 0.06, 0.06, 0.06])


def test_halt_affects_rule_arms_only_and_carryover_affects_all():
    assert all(w.final_weight == 0 for w in weights(Arm.RULES, active_halts=("DRAWDOWN",)))
    assert weights(Arm.BASE, 1, active_halts=("DRAWDOWN",))[0].final_weight == 0.2
    for arm in Arm:
        assert all(w.final_weight == 0 for w in weights(arm, has_carryover=True))


def test_integer_and_weight_paths_share_the_same_limits():
    # 나누어떨어지는 가격에서는 정수 수량의 금액 비중과 원금 비중이 같아야 한다
    integer = decide_entry(**entry_inputs(5))
    by_weight = weights(Arm.RULES_AI, buy_cost=0)
    assert [v.final_qty * v.limit_price / 100_000_000 for v in integer] == [
        w.final_weight for w in by_weight
    ]


@pytest.mark.parametrize("changes", [{"equity": 0}, {"equity": float("nan")}, {"cash": -1}, {"buy_cost": -0.1}])
def test_bad_money_is_rejected(changes):
    with pytest.raises(DataError):
        weights(Arm.RULES, **changes)
