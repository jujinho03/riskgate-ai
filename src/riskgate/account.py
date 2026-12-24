"""증권사 계좌 조회 결과와 대조 판정 (설계서 4.2, 4.3, 5.1절). 계산만 한다."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from .clock import kst_date, require_aware
from .data import require_int, require_symbol
from .errors import DataError
from .orders import OrderIntent, OrderState, OrderType, move
from .risk import Side

type OrderKey = tuple[date, str]


class BrokerStatus(StrEnum):
    OPEN = "OPEN"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    """주문 내역 한 건. 취소 요청은 별도 주문이 아니라 원주문의 closed_qty로 합쳐서 넣는다."""

    trading_date: date
    order_no: str
    accepted_at: datetime
    symbol: str
    side: Side
    qty: int
    limit_price: int
    status: BrokerStatus
    filled_qty: int = 0
    closed_qty: int = 0  # 취소, 거부, 장 마감으로 사라진 수량
    filled_amount: int = 0
    cost: int | None = 0  # 수수료와 세금. 모르면 None
    order_type: OrderType | None = OrderType.LIMIT  # 보통 지정가가 아니면 None

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_aware(self.accepted_at, "accepted_at")
        require_int(self.qty, "qty", minimum=1)
        for name in ("limit_price", "filled_qty", "closed_qty", "filled_amount"):
            require_int(getattr(self, name), name)
        if self.cost is not None:
            require_int(self.cost, "cost")
        consistent = {
            BrokerStatus.OPEN: self.open_qty > 0 and self.closed_qty == 0,
            BrokerStatus.FILLED: self.filled_qty == self.qty and self.closed_qty == 0,
            BrokerStatus.REJECTED: self.closed_qty == self.qty and self.filled_qty == 0,
        }.get(self.status, self.open_qty == 0 and self.closed_qty > 0)
        if not self.order_no or not consistent:
            raise DataError(f"주문 {self.order_no}: 상태와 수량이 맞지 않습니다")

    @property
    def key(self) -> OrderKey:
        return self.trading_date, self.order_no

    @property
    def open_qty(self) -> int:
        return self.qty - self.filled_qty - self.closed_qty


@dataclass(frozen=True, slots=True)
class OpenOrder:
    trading_date: date
    order_no: str
    open_qty: int

    def __post_init__(self) -> None:
        require_int(self.open_qty, "open_qty", minimum=1)

    @property
    def key(self) -> OrderKey:
        return self.trading_date, self.order_no


@dataclass(frozen=True, slots=True)
class Position:
    qty: int
    sellable_qty: int

    def __post_init__(self) -> None:
        require_int(self.qty, "qty")
        require_int(self.sellable_qty, "sellable_qty")


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    """한 번의 계좌 조회. 끝까지 받지 못한 항목은 받은 부분을 넣지 말고 None으로 둔다.

    None과 빈 값은 다르다. 빈 값은 "없음이 확인됨", None은 "모름"이다.
    """

    started_at: datetime
    finished_at: datetime
    orders_from: date  # 주문 내역을 이 거래일부터 조회했다
    orders: tuple[BrokerOrder, ...] | None
    open_orders: tuple[OpenOrder, ...] | None
    positions: Mapping[str, Position] | None
    cash: int | None

    def __post_init__(self) -> None:
        require_aware(self.started_at, "started_at")
        require_aware(self.finished_at, "finished_at")
        if self.finished_at < self.started_at:
            raise DataError("조회 종료가 시작보다 이릅니다")
        if self.cash is not None:
            require_int(self.cash, "cash")

    @property
    def is_complete(self) -> bool:
        return None not in (self.orders, self.open_orders, self.positions, self.cash)


@dataclass(frozen=True, slots=True)
class Baseline:
    """마지막으로 대조에 성공한 계좌. 다음 대조는 여기서 달라진 만큼만 설명한다."""

    at: datetime  # 그 조회를 시작한 시각
    positions: Mapping[str, Position]
    cash: int
    orders: Mapping[OrderKey, BrokerOrder] = field(default_factory=dict)

    @property
    def trading_date(self) -> date:
        return kst_date(self.at)


@dataclass(frozen=True, slots=True)
class Explanation:
    problems: tuple[str, ...]  # 어긋난 것
    unjudged: tuple[str, ...]  # 기준값이나 자료가 없어 판정하지 못한 것
    unlinked_open: tuple[str, ...]  # 출처 불명 미체결 주문번호

    @property
    def ok(self) -> bool:
        return not (self.problems or self.unjudged or self.unlinked_open)


def find_matches(
    intent: OrderIntent, orders: Iterable[BrokerOrder], linked: set[OrderKey],
    accept_before: timedelta, accept_after: timedelta,
) -> list[BrokerOrder]:
    """4.3절의 일치 주문. 발송 시작 기록이 없는 의도는 시각을 비교할 수 없어 연결하지 않는다.

    접수 시각은 초 단위로 온다. 같은 초에 접수된 주문이 발송보다 이르게 보이지 않도록
    비교할 때만 발송 시작 시각의 1초 미만을 버린다. accept_before는 서버 시계가 증권사보다
    빠를 때를 위한 앞쪽 허용 범위다.
    """
    if min(accept_before, accept_after) < timedelta(0):
        raise DataError("접수 시각의 허용 범위는 0 이상이어야 합니다")
    if intent.send_started_at is None:
        return []
    start = intent.send_started_at.replace(microsecond=0)
    return [
        o
        for o in orders
        if o.key not in linked
        and _same_terms(intent, o)
        and start - accept_before <= o.accepted_at <= start + accept_after
    ]


def _same_terms(intent: OrderIntent, order: BrokerOrder) -> bool:
    return (
        intent.trading_date, intent.symbol, intent.side, intent.qty, intent.order_type,
        intent.limit_price,
    ) == (
        order.trading_date, order.symbol, order.side, order.qty, order.order_type,
        order.limit_price,
    )


def sync_intent(intent: OrderIntent, snapshot: AccountSnapshot) -> tuple[OrderIntent, str | None]:
    """연결된 의도에 증권사 상태를 반영한다. (의도, 어긋난 이유)를 돌려준다."""
    if intent.order_key is None or intent.trading_date < snapshot.orders_from:
        return intent, None
    order = next((o for o in snapshot.orders if o.key == intent.order_key), None)
    problem = None
    if order is None:
        problem = "ORDER_MISSING"
    elif not _same_terms(intent, order):
        problem = "ORDER_TERMS_DIFFER"
    elif order.filled_qty < intent.filled_qty:
        problem = "FILL_DECREASED"
    if problem:
        if intent.state in (OrderState.ACCEPTED, OrderState.PARTIAL):
            intent = move(intent, OrderState.UNKNOWN)
        return intent, problem

    if not intent.is_live:
        if order.filled_qty > intent.filled_qty:  # 상태는 그대로 두고 사실만 기록한다
            return replace(intent, filled_qty=order.filled_qty), "LATE_FILL"
        return intent, "CLOSED_ORDER_OPEN" if order.status is BrokerStatus.OPEN else None

    if order.status is not BrokerStatus.OPEN:
        state = OrderState(order.status.value)
    else:
        state = OrderState.PARTIAL if order.filled_qty else OrderState.ACCEPTED
    if (state, order.filled_qty) == (intent.state, intent.filled_qty):
        return intent, None
    if state is OrderState.REJECTED and intent.state is not OrderState.UNKNOWN:
        # 접수 뒤의 거부는 전이표에 없다. 설명할 수 없는 상태로 보고 다음 조회에서 확정한다.
        return move(intent, OrderState.UNKNOWN), None
    return move(intent, state, filled_qty=order.filled_qty), None


def explain(
    snapshot: AccountSnapshot, baseline: Baseline, linked: set[OrderKey],
    cash_tolerance: int | None,
) -> Explanation:
    """5.1절의 2~5번. 완전한 조회에만 쓴다. 허용 오차가 없으면 현금은 판정하지 않는다."""
    problems, unjudged = [], []
    seen = {o.key: o for o in snapshot.orders}
    open_now = {o.key: o.open_qty for o in snapshot.open_orders}
    if len(seen) != len(snapshot.orders) or len(open_now) != len(snapshot.open_orders):
        problems.append("DUPLICATE_ORDER_NO")

    unlinked_open = tuple(sorted(no for day, no in open_now if (day, no) not in linked))
    problems += [f"UNLINKED_ORDER:{no}" for day, no in seen if (day, no) not in linked]
    problems += [
        f"BASELINE_ORDER_MISSING:{no}"
        for day, no in baseline.orders
        if day >= snapshot.orders_from and (day, no) not in seen
    ]
    for key in seen.keys() | open_now.keys():
        expected = seen[key].open_qty if key in seen else 0
        if key in linked and expected != open_now.get(key, 0):
            problems.append(f"OPEN_QTY:{key[1]}")

    expected_qty = {s: p.qty for s, p in baseline.positions.items()}
    expected_cash = baseline.cash
    for key, order in seen.items():
        before = baseline.orders.get(key)
        if before == order:
            continue
        sign = 1 if order.side is Side.BUY else -1
        qty = order.filled_qty - (before.filled_qty if before else 0)
        expected_qty[order.symbol] = expected_qty.get(order.symbol, 0) + sign * qty
        expected_cash -= sign * (order.filled_amount - (before.filled_amount if before else 0))
        if order.cost is None or (before and before.cost is None):
            unjudged.append(f"COST_UNKNOWN:{order.order_no}")
        else:
            expected_cash -= order.cost - (before.cost if before else 0)
    for symbol in sorted(expected_qty.keys() | snapshot.positions.keys()):
        held = snapshot.positions.get(symbol)
        if expected_qty.get(symbol, 0) != (held.qty if held else 0):
            problems.append(f"POSITION:{symbol}")

    if cash_tolerance is None:
        unjudged.append("CASH_TOLERANCE_UNSET")
    elif not unjudged and abs(expected_cash - snapshot.cash) > cash_tolerance:
        problems.append("CASH")
    return Explanation(tuple(problems), tuple(unjudged), unlinked_open)


def advance_baseline(baseline: Baseline, snapshot: AccountSnapshot) -> Baseline:
    return Baseline(
        at=snapshot.started_at,
        positions=dict(snapshot.positions),
        cash=snapshot.cash,
        orders=dict(baseline.orders) | {o.key: o for o in snapshot.orders},
    )
