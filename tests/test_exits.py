"""매도 심사, 청산 의무, 상태 전이, 취소 시각 (DEMO 합성 데이터)."""

import inspect
from dataclasses import replace
from datetime import timedelta

import pytest
from demo import ENTRY, entry_inputs, quote
from fakes import NEXT, Rig
from riskgate import (
    Decision,
    LossReason,
    MarketState,
    ObligationReason,
    OrderState,
    Slot,
    TransitionError,
    at_kst,
    cancel_after,
    decide_entry,
    recheck_exit,
    review_exit,
)
from riskgate.orders import TERMINAL, TRANSITIONS, apply_fill, move

S = OrderState


def ready(clock="15:10:00", held=100, **kw):
    """보유 100주로 대조까지 끝난 시험대."""
    rig = Rig({"DEMO1": held}, clock=clock, **kw)
    rig.query()
    return rig


def review(rig, symbol="DEMO1", q=None, end=None, **changes):
    now = rig.now
    return review_exit(
        rig.ledger, symbol, now=now, quote=q or quote(symbol, now, **changes),
        continuous_end=end or rig.close_time(),
    )


# ---------------------------------------------------------------- 매도 심사


def test_exit_sells_everything_at_best_bid():
    v = review(ready())
    assert (v.target_qty, v.final_qty, v.limit_price) == (100, 100, 49_950)
    assert (v.decision, v.ai, v.session) == (Decision.APPROVE, None, "EXIT")


@pytest.mark.parametrize("cut, bid_size, expected", [(0, 99, 99), (30, 100, 70), (30, 50, 50)])
def test_exit_quantity_is_the_smallest_limit(cut, bid_size, expected):
    rig = Rig({"DEMO1": 100}, clock="15:10:00")
    rig.broker.sellable_cut = cut
    rig.query()
    v = review(rig, bid_size=bid_size)
    assert (v.target_qty, v.final_qty, v.decision) == (100, expected, Decision.REDUCE)


def test_exit_ignores_spread_and_takes_no_ai_input():
    v = review(ready(), bid=45_000)  # 스프레드 약 10%
    assert v.final_qty == 100
    for function in (review_exit, recheck_exit):
        names = " ".join(inspect.signature(function).parameters)
        assert not any(word in names for word in ("score", "gate", "ai", "model"))


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"age": 3.0}, None),
        ({"age": 3.001}, "QUOTE_STALE"),
        ({"age": -1.0}, "QUOTE_TIME_INVALID"),
        ({"bid_size": 0}, "QUOTE_INVALID"),
        ({"bid": 49_960}, "PRICE_RULE"),
        ({"state": MarketState.HALTED}, "HALTED"),
        ({"state": MarketState.UNKNOWN}, "MARKET_STATE_UNKNOWN"),
    ],
)
def test_exit_quote_quality(changes, reason):
    v = review(ready(), **changes)
    assert (v.final_qty, v.reasons[:1]) == ((100, ()) if reason is None else (0, (reason,)))


def test_exit_without_quote_is_held():
    rig = ready()
    v = review_exit(
        rig.ledger, "DEMO1", now=rig.now, quote=None, continuous_end=rig.close_time()
    )
    assert v.reasons == ("QUOTE_MISSING",)


def test_exit_is_allowed_at_upper_limit_without_ask():
    top = dict(bid=65_000, ask=0, ask_size=0)
    v = review(ready(), **top)
    assert (v.final_qty, v.limit_price, v.reasons) == (100, 65_000, ())
    rig = ready()
    assert rig.sell(**top).sent and rig.intent().limit_price == 65_000


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"ask": 0}, "QUOTE_INVALID"),
        ({"ask_size": 0}, "QUOTE_INVALID"),
        ({"ask": 49_900}, "QUOTE_INVALID"),
        ({"ask": 50_010}, "PRICE_RULE"),
        ({"ask": 65_050}, "PRICE_RULE"),
        ({"ask": 0, "ask_size": 0, "bid": 0, "bid_size": 0}, "QUOTE_INVALID"),
        ({"ask": 0, "ask_size": 0, "bid_size": 0}, "QUOTE_INVALID"),
        ({"ask": 0, "ask_size": 0, "bid": 65_050}, "PRICE_RULE"),
        ({"ask": 0, "ask_size": 0, "bid": 49_960}, "PRICE_RULE"),
        ({"ask": 0, "ask_size": 0, "age": 3.001}, "QUOTE_STALE"),
        ({"ask": 0, "ask_size": 0, "state": MarketState.HALTED}, "HALTED"),
    ],
)
def test_exit_keeps_other_quote_rules_without_ask(changes, reason):
    v = review(ready(), **changes)
    assert v.final_qty == 0 and v.reasons[0] == reason


def test_entry_still_needs_ask():
    v = decide_entry(
        **entry_inputs(quotes={"DEMO1": quote(bid=65_000, ask=0, ask_size=0)})
    )[0]
    assert v.final_qty == 0 and "QUOTE_INVALID" in v.reasons


def test_halt_buy_allows_exit_but_halt_all_does_not():
    rig = ready("10:00:00")
    rig.desk.on_loss((LossReason.DAILY_LOSS,), rig.tick())
    rig.query()
    assert rig.halts() == {"DAILY_LOSS"}
    assert rig.sell().sent
    rig = ready()
    rig.query(missing=("cash",))
    assert "ACCOUNT_QUERY_FAILED" in review(rig).reasons
    assert not rig.sell().sent and rig.broker.received == []


@pytest.mark.parametrize("seconds, allowed", [(60, True), (59.999, False)])
def test_exit_needs_one_minute_before_close(seconds, allowed):
    rig = ready("15:16:00")
    v = review(rig, end=rig.now + timedelta(seconds=seconds))
    assert v.final_qty == (100 if allowed else 0)
    assert allowed or v.reasons == ("TOO_LATE",)


def test_recheck_only_reduces():
    rig = ready()
    small = review(rig, bid_size=40)
    args = dict(now=rig.now, continuous_end=rig.close_time())
    assert recheck_exit(small, rig.ledger, quote=quote(now=rig.now), **args).final_qty == 40
    less = recheck_exit(small, rig.ledger, quote=quote(now=rig.now, bid_size=7), **args)
    assert (less.final_qty, less.reasons) == (7, ("BID_SIZE",))
    held = review(rig, bid_size=0)
    assert recheck_exit(held, rig.ledger, quote=quote(now=rig.now), **args).final_qty == 0
    later = rig.go("15:15:00").now
    moved = recheck_exit(
        small, rig.ledger, now=later, quote=quote(now=later), continuous_end=rig.close_time()
    )
    assert (moved.final_qty, moved.reasons) == (0, ("SLOT_CHANGED",))


def test_submit_requires_same_moment_recheck():
    rig = ready()
    v = review(rig)
    result = rig.desk.submit(v, rig.tick(), rig.close_time())
    assert result.reasons == ("RECHECK_REQUIRED",) and rig.broker.received == []


# ---------------------------------------------------------------- 청산 의무


def test_early_sale_needs_loss_or_carryover():
    rig = Rig()
    rig.query()
    rig.buy()
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.query()
    assert rig.go("10:00:00").sell().reasons[0] == "NO_EARLY_OBLIGATION"
    rig.desk.on_loss((LossReason.DRAWDOWN, LossReason.DAILY_LOSS), rig.tick())
    rig.query()
    assert rig.halts() == {"DRAWDOWN", "DAILY_LOSS"}
    assert rig.ledger.open_obligation("DEMO1").reason is ObligationReason.DRAWDOWN
    assert rig.sell().sent


def test_loss_cancels_waiting_buy_first():
    rig = Rig()
    rig.query()
    rig.buy("DEMO1")
    rig.buy("DEMO2")
    rig.broker.fill(rig.broker.open()[1], 10)
    rig.query()
    rig.desk.on_loss((LossReason.DAILY_LOSS,), rig.tick())
    rig.query()
    assert rig.now < cancel_after(rig.intent(0))
    assert "CANCEL_FIRST" in rig.sell("DEMO2").reasons
    assert [r.sent for r in rig.cancel()] == [True]
    rig.query()
    assert rig.sell("DEMO2").sent


def test_obligation_uses_each_slot_once_then_carries_over():
    rig = ready("10:00:00", held=100)
    duty = rig.ledger.open_obligation("DEMO1")
    assert (duty.reason, duty.origin_date < ENTRY) == (ObligationReason.CARRYOVER, True)
    for clock, slot in (("10:00:01", "EARLY"), ("15:10:00", "EXIT"), ("15:15:00", "EXIT_RESIDUAL")):
        rig.go(clock).query()
        assert rig.sell().sent and rig.intent().slot == slot
        rig.broker.fill(rig.broker.open()[0], 10)
        rig.tick(61)
        rig.query()
        rig.cancel()
        rig.query()
        again = rig.sell()
        assert not again.sent and "SLOT_USED" in again.reasons
    assert rig.broker.positions["DEMO1"] == 70 and len(rig.broker.received) == 3
    rig.go("09:01:00", NEXT).query()
    assert "EXIT_OBLIGATION:DEMO1" in rig.buy_blocks()
    assert rig.sell().sent  # 다음 날의 EARLY 자리
    rig.broker.fill(rig.broker.open()[0], 70)
    rig.query()
    assert rig.ledger.obligations[0].closed_at and rig.buy_blocks() == ()


def test_obligation_stays_open_until_related_orders_finish():
    rig = ready()
    assert rig.sell().sent
    rig.broker.fill(rig.broker.open()[0], 100)
    assert rig.ledger.obligations[0].closed_at is None
    rig.query()
    assert rig.ledger.obligations[0].closed_at is not None


def test_unknown_values_block_everything_without_defaults():
    parameters = inspect.signature(type(ready().desk).reconcile).parameters
    for name in ("accept_before", "accept_after", "cash_tolerance"):
        assert parameters[name].default is inspect.Parameter.empty
    rig = Rig({"DEMO1": 100}, clock="15:10:00")
    rig.limits["cash_tolerance"] = None
    result = rig.query(3)
    assert result.unjudged == ("CASH_TOLERANCE_UNSET",) and not result.problems
    assert "ACCOUNT_NOT_RECONCILED" in rig.sell().reasons


# ---------------------------------------------------------------- 상태 전이와 취소 시각


def test_transition_table_is_exact():
    rig = Rig()
    rig.query()
    rig.buy()
    base = replace(rig.intent(), broker_order_no=None)
    allowed = {
        ("INTENDED", "SENT"), ("INTENDED", "NOT_ACCEPTED"), ("INTENDED", "UNKNOWN"),
        ("SENT", "ACCEPTED"), ("SENT", "REJECTED"), ("SENT", "UNKNOWN"),
        *((a, b) for a in ("ACCEPTED", "PARTIAL")
          for b in ("PARTIAL", "FILLED", "CANCELLED", "EXPIRED", "UNKNOWN")),
        *(("UNKNOWN", b) for b in (
            "ACCEPTED", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "EXPIRED", "NOT_ACCEPTED")),
    }
    for a in S:
        for b in S:
            source = replace(base, state=a, filled_qty=0)
            qty = {S.FILLED: 10, S.PARTIAL: 4}.get(b, 0)
            if (a.value, b.value) in allowed:
                assert move(source, b, filled_qty=qty).state is b
            else:
                with pytest.raises(TransitionError):
                    move(source, b, filled_qty=qty)
    assert TERMINAL == {S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED, S.NOT_ACCEPTED}
    assert not TERMINAL & TRANSITIONS.keys()


def test_fills_are_cumulative_and_applied_once():
    rig = Rig()
    rig.query()
    rig.buy()
    one = apply_fill(rig.intent(), 4, rig.tick())
    assert apply_fill(one, 4, rig.tick()) is one and apply_fill(one, 3, rig.tick()) is one
    with pytest.raises(TransitionError):
        apply_fill(one, 11, rig.tick())
    with pytest.raises(TransitionError):
        move(one, S.CANCELLED, filled_qty=3)
    assert apply_fill(one, 10, rig.tick()).state is S.FILLED


@pytest.mark.parametrize(
    "slot, sent, due",
    [
        (Slot.ENTRY, "09:05:59", "09:06:00"),
        (Slot.EARLY, "10:00:05", "10:01:05"),
        (Slot.EXIT, "15:10:00", "15:11:00"),
        (Slot.EXIT, "15:10:40", "15:11:00"),  # 정규 취소 시각을 늦추지 않는다
        (Slot.EXIT, "15:12:00", "15:13:00"),
        (Slot.EXIT_RESIDUAL, "15:15:30", "15:16:00"),
        (Slot.EXIT_RESIDUAL, "15:17:00", "15:18:00"),
    ],
)
def test_cancel_times(slot, sent, due):
    rig = Rig()
    rig.query()
    rig.buy()
    at = Rig(clock=sent).now
    intent = replace(rig.intent(), slot=slot, send_started_at=at)
    assert cancel_after(intent) == Rig(clock=due).now
    assert at_kst(ENTRY, at.timetz().replace(tzinfo=None)) == at
