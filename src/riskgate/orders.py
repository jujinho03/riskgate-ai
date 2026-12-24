"""주문 의도와 상태 전이 (설계서 4.1절). 매수와 매도가 같은 로직을 쓴다."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum

from .clock import at_kst, kst_date, require_aware
from .data import require_int, require_symbol
from .errors import DataError, TransitionError
from .policy import FA100, Policy
from .risk import RiskVerdict, Side


class Slot(StrEnum):
    ENTRY = "ENTRY"
    EARLY = "EARLY"
    EXIT = "EXIT"
    EXIT_RESIDUAL = "EXIT_RESIDUAL"


class OrderType(StrEnum):
    LIMIT = "LIMIT"  # 보통 지정가만 쓴다


class OrderState(StrEnum):
    INTENDED = "INTENDED"
    SENT = "SENT"
    ACCEPTED = "ACCEPTED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    NOT_ACCEPTED = "NOT_ACCEPTED"


_S = OrderState
_WORKING = frozenset({_S.PARTIAL, _S.FILLED, _S.CANCELLED, _S.EXPIRED, _S.UNKNOWN})

# 여기에 없는 전이는 모두 오류다. 종료 상태는 나가는 길이 없다.
TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    _S.INTENDED: frozenset({_S.SENT, _S.NOT_ACCEPTED, _S.UNKNOWN}),
    _S.SENT: frozenset({_S.ACCEPTED, _S.REJECTED, _S.UNKNOWN}),
    _S.ACCEPTED: _WORKING,
    _S.PARTIAL: _WORKING,
    _S.UNKNOWN: frozenset(
        {
            _S.ACCEPTED, _S.PARTIAL, _S.FILLED, _S.CANCELLED, _S.REJECTED, _S.EXPIRED,
            _S.NOT_ACCEPTED,
        }
    ),
}
TERMINAL = frozenset(OrderState) - TRANSITIONS.keys()


@dataclass(frozen=True, slots=True)
class OrderIntent:
    intent_id: str
    trading_date: date
    slot: Slot
    symbol: str
    side: Side
    qty: int
    limit_price: int
    created_at: datetime
    touched_at: datetime  # 발송, 취소, 체결 알림으로 마지막에 바뀐 시각. 조회 반영은 제외
    order_type: OrderType = OrderType.LIMIT
    state: OrderState = OrderState.INTENDED
    send_started_at: datetime | None = None
    broker_order_no: str | None = None
    filled_qty: int = 0
    ambiguous: bool = False  # 일치 주문이 2건 이상이었다. 자동으로 풀지 않는다
    cancel_requested_at: datetime | None = None
    cancel_acked: bool = False
    basis: str = ""  # 거부 사유나 미접수 확정 근거

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_int(self.qty, "qty", minimum=1)
        require_int(self.limit_price, "limit_price", minimum=1)
        require_int(self.filled_qty, "filled_qty")
        if self.filled_qty > self.qty:
            raise TransitionError(f"{self.intent_id}: 체결량이 주문량을 넘습니다")

    @property
    def cycle_id(self) -> str:
        return f"{self.trading_date.isoformat()}:{self.slot}"

    @property
    def is_live(self) -> bool:
        return self.state not in TERMINAL

    @property
    def open_qty(self) -> int:
        """묶어 둘 수량. 취소가 확정되기 전과 UNKNOWN에서는 잔량 전부를 묶는다."""
        return self.qty - self.filled_qty if self.is_live else 0

    @property
    def order_key(self) -> tuple[date, str] | None:
        """주문번호는 날마다 다시 쓰일 수 있어 거래일과 함께 쓴다."""
        return None if self.broker_order_no is None else (self.trading_date, self.broker_order_no)

    @property
    def used_slot(self) -> bool:
        """발송 전에 포기한 매도만 자리를 쓰지 않은 것으로 본다. 매수는 보충하지 않는다."""
        return (
            self.side is Side.BUY
            or self.state is not OrderState.NOT_ACCEPTED
            or self.send_started_at is not None
        )


def new_intent(verdict: RiskVerdict, now: datetime, sequence: int) -> OrderIntent:
    require_aware(now, "now")
    if verdict.final_qty == 0 or verdict.limit_price is None:
        raise DataError("승인된 수량이 없는 판단으로 주문 의도를 만들 수 없습니다")
    if kst_date(now) != verdict.trading_date:
        raise DataError("판단과 주문의 거래일이 다릅니다")
    slot = Slot(verdict.session)
    if (slot is Slot.ENTRY) != (verdict.side is Side.BUY):
        raise DataError("매수는 ENTRY, 매도는 청산 자리만 쓸 수 있습니다")
    return OrderIntent(
        intent_id=f"{verdict.cycle_id}:{verdict.symbol}:{sequence}",
        trading_date=verdict.trading_date,
        slot=slot,
        symbol=verdict.symbol,
        side=verdict.side,
        qty=verdict.final_qty,
        limit_price=verdict.limit_price,
        created_at=now,
        touched_at=now,
    )


def move(intent: OrderIntent, state: OrderState, **changes) -> OrderIntent:
    """전이표에 있는 상태로만 바꾼다. 누적 체결량은 줄어들 수 없다."""
    if state not in TRANSITIONS.get(intent.state, frozenset()):
        raise TransitionError(f"{intent.intent_id}: {intent.state} → {state} 전이는 없습니다")
    if changes.get("filled_qty", intent.filled_qty) < intent.filled_qty:
        raise TransitionError(f"{intent.intent_id}: 누적 체결량이 줄었습니다")
    moved = replace(intent, state=state, **changes)
    if state is OrderState.FILLED and moved.filled_qty != moved.qty:
        raise TransitionError(f"{intent.intent_id}: 전량 체결이 아닙니다")
    if state is OrderState.PARTIAL and not 0 < moved.filled_qty < moved.qty:
        raise TransitionError(f"{intent.intent_id}: 일부 체결이 아닙니다")
    return moved


def apply_fill(intent: OrderIntent, cumulative: int, now: datetime) -> OrderIntent:
    """체결 알림. 누적 체결량으로 받으므로 같은 알림이 반복돼도 한 번만 반영된다."""
    require_int(cumulative, "cumulative")
    if cumulative > intent.qty:
        raise TransitionError(f"{intent.intent_id}: 체결량이 주문량을 넘습니다")
    if cumulative <= intent.filled_qty:
        return intent  # 중복이거나 늦게 도착한 이전 알림
    state = OrderState.FILLED if cumulative == intent.qty else OrderState.PARTIAL
    return move(intent, state, filled_qty=cumulative, touched_at=now)


def cancel_after(intent: OrderIntent, policy: Policy = FA100) -> datetime:
    """잔량 취소를 시작할 시각. 정규 회차의 시각은 늦추지 않는다."""
    regular = {
        Slot.ENTRY: policy.entry_until,
        Slot.EXIT: policy.exit_cancel_at,
        Slot.EXIT_RESIDUAL: policy.residual_cancel_at,
    }.get(intent.slot)
    sent = intent.send_started_at or intent.created_at
    if regular is not None:
        due = at_kst(intent.trading_date, regular)
        if intent.slot is Slot.ENTRY or sent < due:
            return due
    return sent + policy.recovery_cancel_after


def open_sell_qty(intents: Iterable[OrderIntent], symbol: str) -> int:
    return sum(i.open_qty for i in intents if i.symbol == symbol and i.side is Side.SELL)


def open_buy_values(intents: Iterable[OrderIntent]) -> dict[str, int]:
    """종목별 매수 예약 원금. 매수 심사의 AccountState.open_buy_values에 넣는다."""
    values: dict[str, int] = {}
    for i in intents:
        if i.side is Side.BUY and i.open_qty:
            values[i.symbol] = values.get(i.symbol, 0) + i.open_qty * i.limit_price
    return values
