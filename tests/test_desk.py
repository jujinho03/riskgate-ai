"""장애 시나리오의 로직 시험 (DEMO). 디스크 저장과 실제 강제 종료는 포함하지 않는다."""

from dataclasses import replace
from datetime import timedelta

import pytest
from demo import DECIDE, ENTRY, account, entry_inputs, quote
from fakes import NEXT, Crash, Rig
from riskgate import (
    Accepted,
    AccountState,
    DataError,
    Decision,
    GateResult,
    HaltReason,
    OrderState,
    ScoreStatus,
    Side,
    decide_entry,
    latest_valid_quote_at,
    open_buy_values,
    recheck_entry,
    review_exit,
)
from riskgate.exits import update_obligations

S = OrderState


def ready(positions=None, clock="09:05:00"):
    rig = Rig(positions, clock=clock)
    rig.query()
    return rig


def crash(rig, action):
    with pytest.raises(Crash):
        action()
    return rig.restart()


# ---------------------------------------------------------------- F01~F04


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_F01_stop_after_intent_saved(side):
    rig = ready({"DEMO1": 10}, "15:10:00") if side == "sell" else ready()
    rig.store.plan.extend(["crash_after"])
    crash(rig, getattr(rig, side))
    assert (rig.intent().state, rig.broker.received) == (S.UNKNOWN, [])
    rig.query(3)
    assert rig.intent().state is S.UNKNOWN
    assert "UNKNOWN_ORDER:DEMO1" in rig.buy_blocks()
    assert not rig.sell().sent and not rig.buy("DEMO2").sent
    rig.go("09:05:00", NEXT).query()
    assert rig.intent().state is S.NOT_ACCEPTED and rig.broker.received == []


def test_restart_inside_entry_window_does_not_refill_buys():
    rig = ready()
    rig.restart().query()
    assert rig.buy_blocks() == ("NEXT_ENTRY_ONLY",) and not rig.buy().sent
    rig = ready(clock="09:04:00")
    rig.restart().query()
    assert rig.go("09:05:00").buy().sent


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_F02_stop_right_after_acceptance(side):
    rig = ready({"DEMO1": 10}, "15:10:00") if side == "sell" else ready()
    rig.broker.send_plan.append("crash_accepted")
    crash(rig, getattr(rig, side))
    assert rig.intent().state is S.UNKNOWN
    rig.query()
    assert (rig.intent().state, rig.intent().broker_order_no) == (S.ACCEPTED, "0000001")
    getattr(rig, side)()
    assert len(rig.broker.received) == len(rig.broker.orders) == 1


@pytest.mark.parametrize("step", ["lost_accepted", "garbage"])
def test_F03_lost_response_accepted(step):
    rig = ready()
    rig.broker.send_plan.append(step)
    assert rig.buy().sent
    assert rig.intent().state is S.UNKNOWN and not rig.buy("DEMO2").sent
    rig.query()
    assert rig.intent().state is S.ACCEPTED
    # 중지는 풀렸지만 매수는 다음 정규 진입에서만 한다
    assert rig.buy_blocks() == ("NEXT_ENTRY_ONLY",) and not rig.buy("DEMO2").sent
    rig.broker.end_day()
    rig.go("08:40:00", NEXT).query()
    assert rig.go("09:05:00").buy("DEMO2").sent and len(rig.broker.received) == 2


def test_F03_lost_response_not_accepted():
    rig = ready()
    rig.broker.send_plan.append("lost_unaccepted")
    rig.buy()
    rig.query(5)
    assert rig.intent().state is S.UNKNOWN and not rig.buy("DEMO2").sent
    # 휴장일 조회로는 확정하지 않는다
    rig.go("10:00:00", ENTRY + timedelta(days=1)).query(2)
    assert rig.intent().state is S.UNKNOWN
    rig.go("08:40:00", NEXT).query()
    assert rig.intent().state is S.NOT_ACCEPTED and rig.intent().basis
    assert rig.go("09:05:00").buy().sent  # 새 주기의 새 의도
    assert [i.trading_date for i in rig.broker.received] == [ENTRY, NEXT]


def test_F03_late_reflection_is_linked_not_resent():
    rig = ready()
    before = rig.broker.view()
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    rig.query(2, view=before)
    assert rig.intent().state is S.UNKNOWN and rig.halts() == set()
    rig.query()
    assert rig.intent().state is S.ACCEPTED and len(rig.broker.received) == 1


def test_F04_partial_fill_survives_restart():
    rig = ready()
    rig.buy()
    order = rig.broker.open()[0]
    rig.broker.fill(order, 4)
    assert rig.desk.on_fill("0000001", 4, rig.tick())
    rig.restart().query()
    intent = rig.intent()
    assert (intent.state, intent.filled_qty, intent.open_qty) == (S.PARTIAL, 4, 6)
    assert not rig.buy().sent and len(rig.broker.received) == 1
    assert open_buy_values(rig.ledger.intents) == {"DEMO1": 300_000}


# ---------------------------------------------------------------- F11, F20, F21


def test_F11_account_mismatch_needs_two_matches():
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.sell()
    rig.broker.positions["DEMO9"] = 3
    rig.query()
    assert rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.go("15:12:00")
    assert [r.sent for r in rig.cancel()] == [False]
    assert not rig.sell("DEMO9").sent and not rig.buy().sent
    del rig.broker.positions["DEMO9"]
    rig.query()
    assert rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.broker.positions["DEMO9"] = 3
    rig.query()  # 어긋나면 처음부터 다시 센다
    del rig.broker.positions["DEMO9"]
    rig.query()
    assert rig.halts() == {"ACCOUNT_MISMATCH"} and rig.broker.cancelled == []
    rig.query()
    assert rig.halts() == set()
    assert [r.sent for r in rig.cancel()] == [True]


def test_F11_overlapping_queries_count_once():
    rig = ready()
    rig.broker.cash += 1
    rig.query()
    rig.broker.cash -= 1
    start, finish = rig.tick(), rig.tick()
    snap = rig.broker.snapshot(start, finish, ENTRY)
    for _ in range(3):
        rig.desk.reconcile(snap, calendar=None, **rig.limits)
    assert rig.halts() == {"ACCOUNT_MISMATCH"}


@pytest.mark.parametrize("part", ["orders", "open_orders", "positions", "cash"])
def test_F20_incomplete_query_is_not_empty(part):
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.query(missing=(part,))
    assert rig.halts() == {"ACCOUNT_QUERY_FAILED"}
    assert rig.ledger.baseline.positions["DEMO1"].qty == 10
    assert rig.ledger.obligations[0].closed_at is None
    assert not rig.sell().sent
    rig.query()
    assert not rig.sell().sent and rig.broker.received == []
    rig.query()
    assert rig.halts() == set() and rig.sell().sent


def test_F20_short_order_history_is_incomplete():
    rig = ready()
    rig.buy()
    rig.go("09:00:00", NEXT).query(orders_from=NEXT)
    assert rig.halts() == {"ACCOUNT_QUERY_FAILED"}


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_F21_restart_with_open_order_cancels_first(side):
    rig = ready({"DEMO1": 10}, "15:10:00") if side == "sell" else ready()
    getattr(rig, side)()
    rig.restart().go("15:12:00" if side == "sell" else "09:07:00")
    assert [r.sent for r in rig.cancel()] == [False]  # 대조 전에는 취소도 보내지 않는다
    rig.query()
    assert "CANCEL_FIRST" in rig.sell().reasons
    assert [r.sent for r in rig.cancel()] == [True]
    assert rig.intent().is_live  # 취소 접수만으로는 풀지 않는다
    rig.query()
    assert rig.intent().state is S.CANCELLED and rig.intent().open_qty == 0
    assert len(rig.broker.received) == 1


# ---------------------------------------------------------------- F23


def lost_sell(step="lost_unaccepted"):
    rig = ready({"DEMO1": 10, "DEMO2": 10}, "15:10:00")
    rig.broker.send_plan.append(step)
    rig.sell()
    return rig


def test_F23_no_match_blocks_symbol_until_proven():
    rig = lost_sell()
    rig.query(2)
    assert "UNKNOWN_ORDER" in rig.sell().reasons
    assert rig.sell("DEMO2").sent  # 다른 종목의 매도는 막지 않는다
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.query()
    rig.go("15:15:00").query()
    assert not rig.sell().sent
    rig.go("09:00:30", NEXT).query()
    assert rig.intent(0).state is S.NOT_ACCEPTED
    assert rig.sell().sent and rig.intent().slot == "EARLY"
    assert [i.symbol for i in rig.broker.received] == ["DEMO1", "DEMO2", "DEMO1"]


def test_F23_one_match_is_linked():
    rig = lost_sell("lost_accepted")
    rig.query()
    assert rig.intent().state is S.ACCEPTED and len(rig.broker.received) == 1


def test_F23_two_matches_never_resume():
    rig = lost_sell("lost_accepted")
    rig.broker.place("DEMO1", Side.SELL, 10, 49_950)
    rig.query()
    assert rig.intent().ambiguous
    assert rig.halts() == {"ACCOUNT_MISMATCH", "UNLINKED_OPEN_ORDER"}
    rig.broker.end_day()
    rig.go("09:05:00", NEXT).query(5)
    assert rig.intent().state is S.UNKNOWN
    assert "UNKNOWN_AMBIGUOUS:DEMO1" in rig.buy_blocks()
    assert not rig.sell().sent and not rig.buy("DEMO3").sent and len(rig.broker.received) == 1


def test_F23_ambiguous_survives_halt_all_release():
    rig = lost_sell("lost_accepted")
    rig.broker.place("DEMO1", Side.SELL, 10, 49_950)
    rig.query()
    rig.broker.orders.clear()  # 계좌 차이만 사라진 상황
    rig.go("09:05:00", NEXT).query(3)
    assert rig.halts() == set() and rig.intent().state is S.UNKNOWN
    assert "UNKNOWN_AMBIGUOUS:DEMO1" in rig.buy_blocks()


@pytest.mark.parametrize("broken", ["sellable", "position", "history", "open"])
def test_F23_any_missing_proof_keeps_unknown(broken):
    rig = lost_sell()
    rig.query()
    rig.go("09:00:30", NEXT)
    snapshot = {}
    if broken == "sellable":
        rig.broker.sellable_cut = 1
    elif broken == "position":
        rig.broker.positions["DEMO1"] = 9
    elif broken == "history":
        snapshot = {"missing": ("orders",)}
    else:
        rig.broker.place("DEMO1", Side.SELL, 10, 49_950)
    rig.query(3, **snapshot)
    assert rig.intent().state is S.UNKNOWN and not rig.sell().sent
    assert len(rig.broker.received) == 1


def test_F23_buy_proof_needs_cash():
    rig = ready()
    rig.broker.send_plan.append("lost_unaccepted")
    rig.buy()
    rig.query()
    rig.broker.cash -= 1
    rig.go("09:05:00", NEXT).query(3)
    assert rig.intent().state is S.UNKNOWN and "ACCOUNT_MISMATCH" in rig.halts()


@pytest.mark.parametrize("missing", ["accept_before", "accept_after"])
def test_missing_window_disables_automatic_link(missing):
    rig = ready()
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    rig.limits[missing] = None
    result = rig.query(2)
    assert result.unjudged and rig.intent().broker_order_no is None
    assert not rig.buy("DEMO2").sent


@pytest.mark.parametrize(
    "accepted, linked",
    [
        ("09:04:58.999", False),
        ("09:04:59.000", True),  # 앞쪽 DEMO 1초
        ("09:05:00.000", True),  # 발송과 같은 초
        ("09:05:05.000", True),  # 뒤쪽 DEMO 5초
        ("09:05:05.001", False),
    ],
)
def test_match_window_boundaries(accepted, linked):
    rig = ready(clock="09:05:00.400")
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    sent = rig.intent().send_started_at
    rig.broker.open()[0]["accepted_at"] = Rig(clock=accepted).now
    rig.tick(10)
    rig.query()
    assert (rig.intent().state is S.ACCEPTED) is linked
    assert linked or "UNLINKED_OPEN_ORDER" in rig.halts()
    assert sent.microsecond and rig.intent().send_started_at == sent  # 저장한 시각은 그대로다


def test_zero_front_window_still_links_same_second():
    rig = ready(clock="09:05:00.400")
    rig.limits["accept_before"] = timedelta(0)
    rig.broker.whole_seconds = True
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    rig.query()
    assert rig.intent().state is S.ACCEPTED


def test_negative_window_is_rejected():
    rig = ready()
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    rig.limits["accept_before"] = timedelta(seconds=-1)
    with pytest.raises(DataError):
        rig.query()


def test_truncated_accept_time_links_and_sells_same_day():
    rig = ready(clock="09:05:00.400")
    rig.broker.whole_seconds = True
    rig.broker.send_plan.extend(["lost_accepted", "lost_accepted"])
    rig.buy()
    order = rig.broker.open()[0]
    assert order["accepted_at"] < rig.intent().send_started_at
    rig.query()
    assert rig.intent().state is S.ACCEPTED and rig.halts() == set()
    rig.broker.fill(order, 10)
    rig.query()
    rig.go("15:10:00.700").query()
    assert rig.sell().sent  # 매도 응답도 잃는다
    rig.query()
    assert rig.intent().state is S.ACCEPTED
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.query()
    assert rig.ledger.halts == () and rig.ledger.open_obligation("DEMO1") is None
    assert len(rig.broker.received) == 2


@pytest.mark.parametrize("field, value", [("qty", 11), ("limit_price", 50_050), ("symbol", "X")])
def test_match_requires_identical_terms(field, value):
    rig = ready()
    rig.broker.send_plan.append("lost_accepted")
    rig.buy()
    rig.broker.open()[0][field] = value
    rig.query()
    assert rig.intent().state is S.UNKNOWN and "UNLINKED_OPEN_ORDER" in rig.halts()


# ---------------------------------------------------------------- F24, F26


@pytest.mark.parametrize(
    "clock, day, slot",
    [("15:12:00", ENTRY, "EXIT"), ("15:17:00", ENTRY, "EXIT_RESIDUAL"), ("09:03:00", NEXT, "EARLY")],
)
def test_F24_missed_exit_is_recovered_once(clock, day, slot):
    rig = ready()
    rig.buy()
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.go("15:09:00").query()
    assert rig.ledger.obligations == ()
    rig.restart().go(clock, day).query()
    duty = rig.ledger.open_obligation("DEMO1")
    assert duty.origin_date == ENTRY
    assert not rig.buy("DEMO2").sent
    assert rig.sell().sent and rig.intent().slot == slot
    assert rig.intent().limit_price == 49_950 and rig.intent().send_started_at == rig.now
    assert not rig.sell().sent and len(rig.broker.received) == 2
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.query()
    assert rig.ledger.open_obligation("DEMO1") is None


@pytest.mark.parametrize("end", ["open", "filled", "expired"])
@pytest.mark.parametrize("restart", [False, True])
def test_F26_unlinked_order_halts_everything(end, restart):
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.sell()
    rig.broker.place("DEMO7", Side.BUY, 3, 1_000)
    if restart:
        rig.restart()
    rig.query()
    assert "UNLINKED_OPEN_ORDER" in rig.halts()
    if end == "filled":
        rig.broker.fill(rig.broker.open()[1], 3)
    elif end == "expired":
        rig.broker.close(rig.broker.open()[1])
    rig.go("15:12:00").query(3)
    rig.cancel()
    rig.broker.end_day()
    rig.go("09:05:00", NEXT).query(3)
    rig.cancel()
    assert not rig.sell().sent and not rig.buy().sent
    assert rig.halts() and rig.broker.cancelled == [] and len(rig.broker.received) == 1


# ---------------------------------------------------------------- 저장·발송 단계별 중단

STORE_STEPS = ["crash_before", "crash_after", "fail"]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("step", STORE_STEPS)
def test_every_save_step_sends_at_most_once(side, index, step):
    rig = ready({"DEMO1": 10}, "15:10:00") if side == "sell" else ready()
    rig.store.plan.extend(["ok"] * index + [step])
    try:
        result = getattr(rig, side)()
    except Crash:
        rig.restart()
    else:
        assert step == "fail" and result.sent is (index == 2)
        assert "STORE_FAILED" in rig.halts()
        rig.restart()
    # 발송 시작이 저장되기 전에는 증권사에 아무것도 가지 않는다
    assert len(rig.broker.received) == (index == 2)
    for _ in range(3):
        rig.query(2)
        getattr(rig, side)()
        rig.restart()
    ids = [i.intent_id for i in rig.broker.received]
    assert len(ids) == len(set(ids)) <= 1
    # 아무 흔적도 저장되지 않은 매도만 같은 자리에서 새로 보낼 수 있다
    for clock, day in (("15:12:00", ENTRY), ("09:05:00", NEXT), ("09:06:01", NEXT)):
        rig.go(clock, day).query(2)
        rig.cancel()
        rig.query()
    assert all(not i.is_live for i in rig.ledger.intents)


@pytest.mark.parametrize("step", ["crash_unaccepted", "crash_accepted", "lost_accepted",
                                  "lost_unaccepted", "garbage", "reject"])
def test_every_send_step_sends_at_most_once(step):
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.broker.send_plan.append(step)
    try:
        rig.sell()
    except Crash:
        pass
    for _ in range(3):
        rig.restart().query(2)
        rig.sell()
    assert len(rig.broker.received) == 1


def test_store_failure_recovers_after_verified_write_and_two_matches():
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.store.plan.append("fail")
    assert rig.sell().reasons == ("STORE_FAILED",) and rig.ledger.intents == ()
    rig.query()
    assert rig.halts() == {"STORE_FAILED"} and not rig.sell().sent
    rig.query()
    assert rig.halts() == set() and rig.sell().sent


def test_save_order_is_intent_then_start_then_response():
    rig = ready()
    seen = len(rig.store.history)
    rig.broker.on_send = lambda intent: states.append("SEND:" + rig.store.saved.intents[-1].state)
    states: list[str] = []
    rig.buy()
    states += [l.intents[-1].state.value for l in rig.store.history[seen:]]
    assert states == ["SEND:SENT", "INTENDED", "SENT", "ACCEPTED"]


# ---------------------------------------------------------------- 취소, 알림


def test_lost_cancel_is_repeated_only_after_open_quantity_is_seen():
    rig = ready()
    rig.buy()
    rig.query()
    rig.go("09:06:00")
    rig.broker.cancel_plan.append("lost_not_done")
    assert [r.sent for r in rig.cancel()] == [True]
    assert rig.cancel() == () and rig.intent().open_qty == 10
    rig.query(missing=("open_orders",))
    assert rig.cancel() == ()
    rig.query(2)
    assert [r.sent for r in rig.cancel()] == [True]
    rig.query()
    assert rig.intent().state is S.CANCELLED and len(rig.broker.cancelled) == 2


def test_lost_cancel_that_worked_is_not_repeated():
    rig = ready()
    rig.buy()
    rig.query()
    rig.go("09:06:00")
    rig.broker.cancel_plan.append("lost_done")
    rig.cancel()
    rig.query()
    assert rig.cancel() == () and len(rig.broker.cancelled) == 1
    assert rig.intent().state is S.CANCELLED


def test_slow_cancel_keeps_quantity_locked_and_counts_fills():
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.sell()
    rig.query()
    rig.go("15:11:00")
    rig.broker.cancel_plan.append("slow")
    rig.cancel()
    rig.broker.fill(rig.broker.open()[0], 4)
    rig.go("15:15:00").query()
    assert rig.intent().open_qty == 6 and rig.cancel() == ()
    assert "LIVE_ORDER" in rig.sell().reasons
    rig.broker.close(rig.broker.open()[0])
    rig.query()
    assert rig.intent().filled_qty == 4
    assert rig.sell().sent and rig.intent().qty == 6


def test_cancels_go_by_deadline_then_symbol():
    rig = ready()
    for symbol in ("DEMO3", "DEMO1", "DEMO2"):
        rig.buy(symbol)
    rig.query()
    rig.go("09:06:00").cancel()
    assert rig.broker.cancelled == ["0000002", "0000003", "0000001"]


def test_fill_on_closed_order_halts_but_keeps_state():
    rig = ready()
    rig.buy()
    rig.go("09:06:00").query()
    rig.cancel()
    rig.query()
    assert not rig.desk.on_fill("0000001", 0, rig.tick())
    assert rig.halts() == set()
    rig.desk.on_fill("0000001", 3, rig.tick())
    assert rig.intent().state is S.CANCELLED and rig.halts() == {"ACCOUNT_MISMATCH"}


def test_duplicate_notice_changes_nothing():
    rig = ready()
    rig.buy()
    rig.broker.fill(rig.broker.open()[0], 4)
    rig.desk.on_fill("0000001", 4, rig.tick())
    before = rig.ledger
    for cumulative in (4, 4, 2):
        assert not rig.desk.on_fill("0000001", cumulative, rig.tick())
    assert rig.ledger == before
    rig.query()
    assert rig.intent().filled_qty == 4 and rig.halts() == set()


def test_unlinked_notice_stops_orders_until_query():
    rig = ready()
    rig.desk.on_fill("9999999", 1, rig.tick())
    assert "ACCOUNT_NOT_RECONCILED" in rig.buy().reasons
    rig.query()
    assert rig.buy().sent


def test_reused_order_number_is_not_trusted():
    rig = ready()
    rig.buy("DEMO1")
    rig.broker.send = lambda intent: Accepted("0000001")
    rig.buy("DEMO2")
    assert rig.intent().state is S.UNKNOWN


# ---------------------------------------------------------------- 과도한 중지 확인, 기존 매수 심사와 연결


def test_yesterday_reconciliation_is_not_enough():
    rig = ready()
    rig.go("09:05:00", NEXT)
    assert "ACCOUNT_NOT_RECONCILED" in rig.buy().reasons
    rig.query()
    assert rig.buy().sent


def test_normal_days_never_halt():
    rig = Rig()
    for day in (ENTRY, NEXT):
        rig.go("08:40:00", day).query()
        rig.go("09:05:00")
        assert rig.buy().sent and rig.buy("DEMO2").sent
        rig.broker.fill(rig.broker.open()[0], 10)
        rig.query()
        rig.go("09:06:00").cancel()
        rig.go("15:10:00").query()
        assert rig.sell().sent
        rig.broker.fill(rig.broker.open()[0], 10)
        rig.query()
        assert rig.buy_blocks() == () and rig.ledger.halts == ()
    assert len(rig.broker.received) == 6


def test_existing_entry_review_takes_blocks_as_halts():
    rig = ready({"DEMO5": 1})
    blocks = rig.buy_blocks()
    assert blocks == ("EXIT_OBLIGATION:DEMO5",)
    verdict = decide_entry(**entry_inputs(active_halts=blocks))[0]
    assert verdict.final_qty == 0
    account = AccountState(
        rig.now, True, 100_000_000, 100_000_000, open_buy_values=open_buy_values(rig.ledger.intents)
    )
    assert account.gross_exposure == 0 and quote().symbol == "DEMO1"


# ---------------------------------------------------------------- 고장 시험에서 드러난 빈틈


def test_streak_restarts_after_mismatch_from_notice():
    rig = ready()
    rig.buy()
    rig.go("09:06:00").query(3)
    rig.cancel()
    rig.query(3)
    rig.desk.on_fill("0000001", 3, rig.tick())
    rig.query()  # 알림이 잘못이었고 계좌는 맞는 상황. 한 번 맞은 것으로는 풀지 않는다
    assert rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.query()
    assert rig.halts() == set()


def test_ambiguous_order_is_not_linked_after_one_disappears():
    rig = lost_sell("lost_accepted")
    extra = rig.broker.place("DEMO1", Side.SELL, 10, 49_950)
    rig.query()
    del rig.broker.orders[ENTRY, extra]
    rig.query(3)
    assert rig.intent().broker_order_no is None and rig.intent().state is S.UNKNOWN


def test_store_failure_stays_until_write_is_verified():
    rig = ready()
    rig.store.plan.append("fail")
    rig.buy()
    rig.query()
    rig.store.plan.append("fail")  # 두 번째 일치에서 하는 쓰기 확인이 실패한다
    rig.query()
    assert rig.halts() == {"STORE_FAILED"}
    rig.query()
    assert rig.halts() == set()


def test_submit_checks_holding_by_itself():
    rig = ready({"DEMO1": 10}, "15:10:00")
    now = rig.tick()
    v = review_exit(
        rig.ledger, "DEMO1", now=now, quote=quote(now=now), continuous_end=rig.close_time()
    )
    forged = replace(v, decision=Decision.APPROVE, target_qty=11, rule_qty=11, final_qty=11)
    assert rig.desk.submit(forged, now, rig.close_time()).reasons == ("OVER_HOLDING",)
    assert rig.broker.received == []


def test_open_quantity_must_match_order_history():
    rig = ready()
    rig.buy()
    snapshot = replace(rig.broker.snapshot(rig.tick(), rig.tick(), ENTRY), open_orders=())
    rig.desk.reconcile(snapshot, calendar=None, **rig.limits)
    assert rig.halts() == {"ACCOUNT_MISMATCH"}


def test_late_fill_found_by_query_halts_once_and_recovers():
    rig = ready()
    rig.buy()
    rig.go("09:06:00").query()
    rig.cancel()
    rig.query()
    order = rig.broker.orders[ENTRY, "0000001"]
    order.update(filled_qty=3, closed_qty=7, filled_amount=150_000)
    rig.broker.positions["DEMO1"] = 3
    rig.broker.cash -= 150_000
    rig.query()
    assert (rig.intent().state, rig.intent().filled_qty) == (S.CANCELLED, 3)
    assert rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.query(2)
    assert rig.halts() == set()


def test_accepted_order_missing_from_query_halts_then_recovers():
    rig = ready()
    before = rig.broker.view()
    rig.buy()
    rig.query(view=before)  # 접수 응답은 받았지만 조회에 아직 없다
    assert rig.intent().state is S.UNKNOWN and rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.query(2)
    assert rig.intent().state is S.ACCEPTED and rig.halts() == set()


def test_fill_quantity_never_decreases():
    rig = ready()
    rig.buy()
    before = rig.broker.view()
    rig.broker.fill(rig.broker.open()[0], 4)
    rig.desk.on_fill("0000001", 4, rig.tick())
    rig.query(view=before)
    assert rig.intent().filled_qty == 4 and rig.halts() == {"ACCOUNT_MISMATCH"}
    rig.query(2)
    assert (rig.intent().state, rig.halts()) == (S.PARTIAL, set())


def test_holding_from_before_the_last_fill_is_not_sold():
    rig = ready({"DEMO1": 10}, "15:10:00")
    rig.sell()
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.desk.on_fill("0000001", 10, rig.tick())
    rig.go("15:15:00")
    assert "ACCOUNT_STALE" in rig.sell().reasons


def test_obligation_does_not_close_while_order_is_unresolved():
    rig = lost_sell()
    empty = replace(rig.ledger, baseline=replace(rig.ledger.baseline, positions={}))
    closed = {o.symbol: o.closed_at for o in update_obligations(empty, rig.now).obligations}
    assert closed["DEMO1"] is None and closed["DEMO2"] is not None


def test_only_grade_a_can_be_released():
    rig = ready()
    ledger = rig.ledger
    for reason in HaltReason:
        ledger = ledger.halt(reason, rig.now)
    left = {h.reason for h in ledger.release(HaltReason, rig.now).active_halts}
    assert left == {HaltReason.DAILY_LOSS, HaltReason.DRAWDOWN}


def test_unknown_buy_keeps_cash_reserved():
    rig = ready()
    rig.broker.send_plan.append("lost_unaccepted")
    rig.buy()
    assert open_buy_values(rig.ledger.intents) == {"DEMO1": 500_000}


# ---------------------------------------------------------------- 발송 직전 AI 판정 확인

BAD_AI = {
    "none": None,
    "hold": GateResult("DEMO1", ScoreStatus.OK, 0.9, True),
    "missing": GateResult("DEMO1", ScoreStatus.MISSING, None, None),
    "version": GateResult("DEMO1", ScoreStatus.VERSION_MISMATCH, None, None),
    "invalid": GateResult("DEMO1", ScoreStatus.INVALID_OUTPUT, None, None),
    "other_symbol": GateResult("DEMO2", ScoreStatus.OK, 0.5, False),
}


@pytest.mark.parametrize("ai", BAD_AI.values(), ids=BAD_AI)
def test_buy_without_ai_approval_is_never_sent(ai):
    rig = ready()
    assert rig.buy(ai=ai).reasons == ("AI_NOT_APPROVED",)
    assert rig.broker.received == [] and rig.ledger.intents == ()
    assert rig.buy().sent


def test_exit_works_while_ai_is_down():
    rig = ready()
    rig.buy()
    rig.broker.fill(rig.broker.open()[0], 10)
    rig.go("15:10:00").query()
    assert rig.buy(ai=BAD_AI["missing"]).reasons[0] == "AI_NOT_APPROVED"
    assert rig.sell().sent


def test_reviewed_entry_verdict_can_be_submitted():
    """실제 매수 심사와 직전 재심사를 거친 판단이 그대로 발송된다."""
    rig = ready(clock="09:04:59")
    verdict = decide_entry(**entry_inputs(active_halts=rig.buy_blocks()))[0]
    now = rig.go("09:05:00.500").now
    q = quote(now=now)
    checked = recheck_entry(
        verdict, checked_at=now, regular_session=True, quote=q,
        latest_quote_at=latest_valid_quote_at([q], now), account=account(),
        day_start=100_000_000, peak_close=100_000_000, active_halts=rig.buy_blocks(),
        orderable_qty=1_000_000, buy_cost=0,
    )
    assert verdict.checked_at == DECIDE
    assert rig.desk.submit(checked, now, rig.close_time()).sent
    assert rig.broker.received[0].qty == checked.final_qty > 0
