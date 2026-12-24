"""고정 난수로 사건 순서를 섞는다 (DEMO). 안전 조건은 증권사 쪽 기록으로 따로 확인한다."""

import random
from collections import Counter
from datetime import datetime, timedelta

import pytest
from demo import CAL, ENTRY
from fakes import Crash, Rig
from riskgate import HaltScope, OrderState, Side, at_kst

SEEDS = range(150)
DAYS = 3
SEND_STEPS = ["accept"] * 5 + [
    "reject", "lost_accepted", "lost_unaccepted", "crash_accepted", "crash_unaccepted", "garbage",
]
CANCEL_STEPS = ["done"] * 3 + ["slow", "lost_done", "lost_not_done", "reject", "crash"]
STORE_STEPS = ["fail", "crash_before", "crash_after"]
SYMBOLS = ["DEMO1", "DEMO2", "DEMO3"]


class Watch:
    """증권사가 요청을 받는 순간에 금지된 발송인지 확인한다."""

    def __init__(self, rig):
        self.rig, self.slots, self.ids = rig, set(), set()
        self.count = Counter()
        self.saved_closed, self.run_closed, self.desk = {}, {}, None
        rig.broker.on_send, rig.broker.on_cancel = self.send, self.cancel

    def _common(self):
        ledger = self.rig.desk.ledger
        assert not [h for h in ledger.active_halts if h.scope is HaltScope.HALT_ALL]
        assert ledger == self.rig.store.saved  # 발송 전에 저장돼 있어야 한다
        return ledger

    def send(self, intent):
        ledger, broker = self._common(), self.rig.broker
        slot = (intent.trading_date, intent.symbol, intent.slot)
        assert slot not in self.slots and intent.intent_id not in self.ids
        self.slots.add(slot)
        self.ids.add(intent.intent_id)
        unknown = [i for i in ledger.intents if i.state is OrderState.UNKNOWN]
        if intent.side is Side.BUY:
            assert not unknown and not [o for o in ledger.obligations if o.closed_at is None]
        else:
            assert not [i for i in unknown if i.symbol == intent.symbol]
            waiting = sum(
                o["qty"] - o["filled_qty"] for o in broker.open()
                if o["symbol"] == intent.symbol and o["side"] is Side.SELL
            )
            assert waiting + intent.qty <= broker.positions.get(intent.symbol, 0)
        self.count[intent.side.value] += 1

    def cancel(self, intent):
        self._common()
        assert intent.broker_order_no and intent.order_key in self.rig.broker.orders
        self.count["CANCEL"] += 1

    def check_states(self):
        """끝난 주문은 다시 살아나지 않는다.

        종료 상태를 저장하지 못한 채 종료되면 저장된 이전 상태에서 다시 시작하는 것이 맞다.
        그래서 저장된 기록은 전체 기간, 메모리의 기록은 같은 실행 안에서만 비교한다.
        """
        if self.desk is not self.rig.desk:
            self.desk, self.run_closed = self.rig.desk, {}
        for ledger, closed in (
            (self.rig.store.saved, self.saved_closed), (self.rig.ledger, self.run_closed),
        ):
            for i in ledger.intents:
                if i.is_live:
                    assert i.intent_id not in closed
                else:
                    assert closed.setdefault(i.intent_id, i.state) is i.state


def moments(rng, day):
    """하루의 사건 시각. 진입과 청산 창에 몰아 둔다."""
    spans = [("09:00", 300, 3), ("09:05", 60, 8), ("09:06", 300, 4), ("10:00", 18_000, 4),
             ("15:10", 300, 9), ("15:15", 290, 8)]
    found = []
    for clock, length, count in spans:
        start = at_kst(day, datetime.strptime(clock, "%H:%M").time())
        found += [start + timedelta(seconds=rng.uniform(0, length)) for _ in range(count)]
    return sorted(found)


def act(rig, rng):
    broker, symbol = rig.broker, rng.choice(SYMBOLS)
    broker.whole_seconds = rng.random() < 0.5
    action = rng.choices(
        ["query", "bad_query", "buy", "sell", "fill", "cancel", "restart", "store"],
        [8, 1, 5, 6, 5, 3, 1, 1],
    )[0]
    if action == "query":
        old = broker.view()
        if rng.random() < 0.3 and broker.open():
            broker.fill(rng.choice(broker.open()), rng.randint(1, 6))  # 옛 조회에는 없다
        rig.query(rng.randint(1, 3), view=old if rng.random() < 0.15 else None)
    elif action == "bad_query":
        rig.query(missing=(rng.choice(["orders", "open_orders", "positions", "cash"]),))
    elif action == "buy":
        broker.send_plan.append(rng.choice(SEND_STEPS))
        rig.buy(symbol, rng.randint(1, 20))
    elif action == "sell":
        broker.send_plan.append(rng.choice(SEND_STEPS))
        rig.sell(symbol, bid_size=rng.choice([3, 1000]))
    elif action == "fill" and broker.open():
        order = rng.choice(broker.open())
        broker.fill(order, rng.randint(1, 20))
        for cumulative in rng.choice([[], [order["filled_qty"]] * 2, [order["filled_qty"], 1]]):
            rig.desk.on_fill(order["order_no"], cumulative, rig.tick())
    elif action == "cancel":
        broker.cancel_plan.append(rng.choice(CANCEL_STEPS))
        rig.cancel()
    elif action == "restart":
        rig.restart()
    elif action == "store":
        rig.store.plan.extend(["ok"] * rng.randint(0, 3) + [rng.choice(STORE_STEPS)])


def run(seed):
    rng = random.Random(seed)
    rig = Rig(clock="08:40:00")
    watch = Watch(rig)
    rig.query()
    for n in range(DAYS):
        for moment in moments(rng, CAL.shift(ENTRY, n)):
            rig.now = rig.broker.now = max(rig.now, moment)
            for plan in (rig.broker.send_plan, rig.broker.cancel_plan):
                plan.clear()
            try:
                act(rig, rng)
            except Crash:
                rig.store.plan.clear()
                rig.restart()
            watch.check_states()
        rig.broker.end_day()
    return rig, watch


@pytest.mark.parametrize("seed", SEEDS)
def test_random_order_of_events_is_safe_and_recovers(seed):
    rig, watch = run(seed)
    for plan in (rig.broker.send_plan, rig.broker.cancel_plan, rig.store.plan):
        plan.clear()

    # 과도한 중지 확인: 장애가 끝나고 남은 보유분을 팔면 다음 진입이 열려야 한다
    first = CAL.shift(ENTRY, DAYS)
    rig.go("09:01:00", first).query(3)
    for symbol in SYMBOLS:
        rig.sell(symbol)
    for order in rig.broker.open():
        rig.broker.fill(order, order["qty"])
    rig.query()
    rig.go("09:05:00", CAL.shift(first, 1)).query(2)
    watch.check_states()
    assert rig.buy_blocks() == ()
    assert rig.buy().sent
    assert not any(i.ambiguous for i in rig.ledger.intents)


def test_random_events_cover_real_activity():
    """발송이 모두 막혀서 통과한 것이 아님을 확인한다."""
    total, seen, halted = Counter(), set(), 0
    for seed in SEEDS:
        rig, watch = run(seed)
        total += watch.count
        seen |= {i.state for i in rig.ledger.intents}
        halted += len(rig.ledger.halts)
    assert min(total["BUY"], total["SELL"], total["CANCEL"]) > 50
    assert halted > 50
    assert {OrderState.CANCELLED, OrderState.FILLED, OrderState.EXPIRED, OrderState.REJECTED,
            OrderState.NOT_ACCEPTED} <= seen
