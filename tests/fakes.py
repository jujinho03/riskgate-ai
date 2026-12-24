"""DEMO 가짜 증권사와 메모리 저장소. 네트워크와 디스크를 쓰지 않는다."""

import copy
from collections import deque
from datetime import date, datetime, time, timedelta

from demo import CAL, ENTRY, quote
from riskgate import (
    FA100,
    KST,
    Accepted,
    AccountSnapshot,
    Baseline,
    BrokerOrder,
    BrokerStatus,
    Decision,
    GateResult,
    Ledger,
    OpenOrder,
    OrderDesk,
    Position,
    Rejected,
    RiskVerdict,
    ScoreStatus,
    Side,
    at_kst,
    recheck_exit,
    review_exit,
)

# 아직 정해지지 않은 값이다. 시험에서만 쓰는 DEMO 값이며 제안값이 아니다.
DEMO_BEFORE = timedelta(seconds=1)
DEMO_AFTER = timedelta(seconds=5)
DEMO_TOLERANCE = 0
DEMO_CASH = 100_000_000
NEXT = CAL.shift(ENTRY, 1)
MS = timedelta(milliseconds=1)


class Crash(BaseException):
    """강제 종료. Exception이 아니므로 프로그램의 오류 처리로 잡을 수 없다."""


class MemoryStore:
    """저장된 내용만으로 재시작한다. plan의 순서대로 저장을 실패시키거나 멈춘다."""

    def __init__(self, ledger):
        self.saved, self.plan, self.history = ledger, deque(), [ledger]

    def save(self, ledger):
        step = self.plan.popleft() if self.plan else "ok"
        if step == "fail":
            raise OSError("DEMO 저장 실패")
        if step == "crash_before":
            raise Crash
        self.saved = ledger
        self.history.append(ledger)
        if step == "crash_after":
            raise Crash

    def load(self):
        return self.saved


class FakeBroker:
    """받은 주문을 모두 세는 증권사. 프로그램의 장부를 참고하지 않는다."""

    def __init__(self, positions=None, cash=DEMO_CASH):
        self.orders: dict[tuple[date, str], dict] = {}
        self.positions = dict(positions or {})
        self.cash = cash
        self.received, self.cancelled = [], []  # 프로그램이 보낸 요청 전부
        self.send_plan, self.cancel_plan = deque(), deque()
        self.on_send = self.on_cancel = lambda intent: None
        self.now: datetime | None = None
        self.sellable_cut = 0
        self.whole_seconds = False  # 참이면 접수 시각의 1초 미만을 버린다

    # ---- 프로그램이 부르는 기능

    def send(self, intent):
        self.on_send(intent)
        self.received.append(intent)
        step = self.send_plan.popleft() if self.send_plan else "accept"
        if step == "reject":
            return Rejected("DEMO 거부")
        if step == "lost_unaccepted":
            raise TimeoutError
        if step == "crash_unaccepted":
            raise Crash
        no = self.place(intent.symbol, intent.side, intent.qty, intent.limit_price)
        if step == "lost_accepted":
            raise TimeoutError
        if step == "crash_accepted":
            raise Crash
        return None if step == "garbage" else Accepted(no)

    def cancel(self, intent):
        self.on_cancel(intent)
        self.cancelled.append(intent.broker_order_no)
        step = self.cancel_plan.popleft() if self.cancel_plan else "done"
        order = self.orders[intent.order_key]
        if step in ("done", "lost_done"):
            self.close(order)
        if step.startswith("lost"):
            raise TimeoutError
        if step == "crash":
            raise Crash
        return Rejected("DEMO 취소 거부") if step == "reject" else Accepted()  # "slow"는 확정 전

    # ---- 시험이 부르는 기능

    def place(self, symbol, side, qty, price):
        no = f"{len(self.orders) + 1:07d}"
        accepted = self.now + MS
        if self.whole_seconds:
            accepted = accepted.replace(microsecond=0)
        self.orders[self.now.date(), no] = dict(
            trading_date=self.now.date(), order_no=no, accepted_at=accepted, symbol=symbol,
            side=side, qty=qty, limit_price=price, status=BrokerStatus.OPEN,
            filled_qty=0, closed_qty=0, filled_amount=0, cost=0,
        )
        return no

    def open(self):
        return [o for o in self.orders.values() if o["status"] is BrokerStatus.OPEN]

    def fill(self, order, qty):
        qty = min(qty, order["qty"] - order["filled_qty"])
        amount = qty * order["limit_price"]
        cost = amount // 1000  # DEMO 비용
        sign = 1 if order["side"] is Side.BUY else -1
        self.positions[order["symbol"]] = self.positions.get(order["symbol"], 0) + sign * qty
        self.cash -= sign * amount + cost
        order["filled_qty"] += qty
        order["filled_amount"] += amount
        order["cost"] += cost
        if order["filled_qty"] == order["qty"]:
            order["status"] = BrokerStatus.FILLED

    def close(self, order, status=BrokerStatus.CANCELLED):
        if order["status"] is BrokerStatus.OPEN:
            order["closed_qty"] = order["qty"] - order["filled_qty"]
            order["status"] = status

    def end_day(self):
        for order in self.open():
            self.close(order, BrokerStatus.EXPIRED)

    def view(self):
        """지금 상태의 사본. 나중에 조회에 넣으면 반영 지연을 흉내 낸다."""
        return copy.deepcopy((self.orders, self.positions, self.cash))

    def snapshot(self, start, finish, orders_from, missing=(), view=None):
        orders, positions, cash = view or self.view()
        waiting = [o for o in orders.values() if o["status"] is BrokerStatus.OPEN]
        locked: dict[str, int] = {}
        for o in waiting:
            if o["side"] is Side.SELL:
                left = o["qty"] - o["filled_qty"]
                locked[o["symbol"]] = locked.get(o["symbol"], 0) + left
        fields = dict(
            orders=tuple(
                BrokerOrder(**o) for o in orders.values() if o["trading_date"] >= orders_from
            ),
            open_orders=tuple(
                OpenOrder(o["trading_date"], o["order_no"], o["qty"] - o["filled_qty"])
                for o in waiting
            ),
            positions={
                s: Position(q, max(0, q - locked.get(s, 0) - self.sellable_cut))
                for s, q in positions.items()
                if q
            },
            cash=cash,
        )
        fields |= {name: None for name in missing}
        return AccountSnapshot(start, finish, orders_from, **fields)


class Rig:
    """시계, 증권사, 저장소, 주문 집행을 묶은 시험대."""

    def __init__(self, positions=None, day=ENTRY, clock="09:05:00"):
        self.broker = FakeBroker(positions)
        held = {s: Position(q, q) for s, q in (positions or {}).items()}
        start = Ledger(Baseline(at_kst(day, time(8, 30)), held, self.broker.cash))
        self.store = MemoryStore(start)
        self.desk = OrderDesk(start, self.store, self.broker)
        self.limits = dict(
            accept_before=DEMO_BEFORE, accept_after=DEMO_AFTER, cash_tolerance=DEMO_TOLERANCE
        )
        self.go(clock, day)

    def go(self, clock, day=None):
        day = day or self.now.date()
        self.now = datetime.combine(day, time.fromisoformat(clock), KST)
        self.broker.now = self.now
        return self

    def tick(self, seconds=0.01):
        self.now += timedelta(seconds=seconds)
        self.broker.now = self.now
        return self.now

    @property
    def ledger(self):
        return self.desk.ledger

    def intent(self, index=-1):
        return self.ledger.intents[index]

    def close_time(self):
        return at_kst(self.now.date(), time(15, 20))  # DEMO 연속매매 종료

    def query(self, times=1, orders_from=None, **snapshot):
        for _ in range(times):
            start = self.tick()
            since = orders_from or self.ledger.orders_needed_from()
            result = self.desk.reconcile(
                self.broker.snapshot(start, self.tick(), since, **snapshot),
                calendar=CAL, **self.limits,
            )
        return result

    def buy(self, symbol="DEMO1", qty=10, price=50_000, **changes):
        now = self.tick()
        changes = {"ai": GateResult(symbol, ScoreStatus.OK, 0.5, False)} | changes
        verdict = RiskVerdict(
            symbol, Side.BUY, now.date(), "ENTRY", Decision.APPROVE, qty, qty, qty, price,
            DEMO_CASH, changes["ai"], (), now, FA100.version,
        )
        return self.desk.submit(verdict, now, self.close_time())

    def sell(self, symbol="DEMO1", **changes):
        """심사 → 직전 재심사 → 발송."""
        now, end = self.tick(), self.close_time()
        verdict = review_exit(
            self.ledger, symbol, now=now, quote=quote(symbol, now, **changes), continuous_end=end
        )
        now = self.tick()
        verdict = recheck_exit(
            verdict, self.ledger, now=now, quote=quote(symbol, now, **changes), continuous_end=end
        )
        result = self.desk.submit(verdict, now, end)
        return result if result.sent else type(result)(False, verdict.reasons + result.reasons)

    def cancel(self):
        return self.desk.cancel_due(self.tick())

    def restart(self):
        self.desk = OrderDesk.restart(self.store, self.broker, self.tick())
        return self

    def halts(self):
        return {h.reason.value for h in self.ledger.active_halts}

    def buy_blocks(self):
        return self.ledger.buy_blocks(self.now.date())
