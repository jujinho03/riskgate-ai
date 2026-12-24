"""저장할 주문 장부와 중지 사유 (설계서 5절). 값만 담고 저장과 발송은 하지 않는다."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum

from .account import Baseline
from .orders import OrderIntent, OrderState, Slot, cancel_after
from .policy import FA100, Policy
from .risk import Side


class HaltScope(StrEnum):
    HALT_BUY = "HALT_BUY"
    HALT_ALL = "HALT_ALL"


class ResumeGrade(StrEnum):
    A = "A"  # 조건을 충족하면 당일 재개
    B = "B"  # 다음 거래일 이후
    C = "C"  # 자동 재개 금지


class HaltReason(StrEnum):
    ACCOUNT_MISMATCH = "ACCOUNT_MISMATCH"
    UNLINKED_OPEN_ORDER = "UNLINKED_OPEN_ORDER"
    ACCOUNT_QUERY_FAILED = "ACCOUNT_QUERY_FAILED"
    STORE_FAILED = "STORE_FAILED"
    DAILY_LOSS = "DAILY_LOSS"
    DRAWDOWN = "DRAWDOWN"


_ALL_A = (HaltScope.HALT_ALL, ResumeGrade.A)
HALT_RULES: dict[HaltReason, tuple[HaltScope, ResumeGrade]] = {
    HaltReason.ACCOUNT_MISMATCH: _ALL_A,
    HaltReason.UNLINKED_OPEN_ORDER: _ALL_A,
    HaltReason.ACCOUNT_QUERY_FAILED: _ALL_A,
    HaltReason.STORE_FAILED: _ALL_A,
    HaltReason.DAILY_LOSS: (HaltScope.HALT_BUY, ResumeGrade.B),
    HaltReason.DRAWDOWN: (HaltScope.HALT_BUY, ResumeGrade.C),
}
LOSS_HALTS = frozenset({HaltReason.DAILY_LOSS, HaltReason.DRAWDOWN})


@dataclass(frozen=True, slots=True)
class Halt:
    reason: HaltReason
    raised_at: datetime
    detail: str = ""
    released_at: datetime | None = None

    @property
    def scope(self) -> HaltScope:
        return HALT_RULES[self.reason][0]

    @property
    def grade(self) -> ResumeGrade:
        return HALT_RULES[self.reason][1]


class ObligationReason(StrEnum):
    MISSED_EXIT = "MISSED_EXIT"
    CARRYOVER = "CARRYOVER"
    DAILY_LOSS = "DAILY_LOSS"
    DRAWDOWN = "DRAWDOWN"


@dataclass(frozen=True, slots=True)
class ExitObligation:
    obligation_id: str
    symbol: str
    reason: ObligationReason
    created_at: datetime
    origin_date: date
    closed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Ledger:
    """재시작 때 이 값만으로 이어서 동작해야 한다. 저장소는 전체를 한 번에 저장한다."""

    baseline: Baseline
    intents: tuple[OrderIntent, ...] = ()
    obligations: tuple[ExitObligation, ...] = ()
    halts: tuple[Halt, ...] = ()
    streak: int = 0  # 5.1절의 연속 일치 횟수
    last_match_finished_at: datetime | None = None
    reconciled: bool = False  # 이번 실행에서 계좌 대조가 일치했는지
    entry_closed_on: date | None = None  # 이 거래일의 진입은 끝났다. 중지가 풀려도 다시 열지 않는다

    def intent(self, intent_id: str) -> OrderIntent:
        return next(i for i in self.intents if i.intent_id == intent_id)

    def put(self, intent: OrderIntent) -> "Ledger":
        if all(i.intent_id != intent.intent_id for i in self.intents):
            return replace(self, intents=(*self.intents, intent))
        return replace(
            self,
            intents=tuple(intent if i.intent_id == intent.intent_id else i for i in self.intents),
        )

    # ---------------------------------------------------------------- 중지

    @property
    def active_halts(self) -> tuple[Halt, ...]:
        return tuple(h for h in self.halts if h.released_at is None)

    def is_halted(self, reasons: Iterable[HaltReason]) -> bool:
        wanted = set(reasons)
        return any(h.reason in wanted for h in self.active_halts)

    @property
    def buying_stopped(self) -> bool:
        return bool(self.active_halts) or any(i.state is OrderState.UNKNOWN for i in self.intents)

    def halt(self, reason: HaltReason, now: datetime, detail: str = "") -> "Ledger":
        """사유는 각각 저장한다. 이미 걸려 있는 사유는 처음 기록을 유지한다."""
        if self.is_halted((reason,)):
            return self
        return replace(self, halts=(*self.halts, Halt(reason, now, detail)))

    def release(self, reasons: Iterable[HaltReason], now: datetime) -> "Ledger":
        """A등급만 푼다. B등급의 해제 조건은 아직 구현하지 않았고 C등급은 풀지 않는다."""
        wanted = {r for r in reasons if HALT_RULES[r][1] is ResumeGrade.A}
        return replace(
            self,
            halts=tuple(
                replace(h, released_at=now)
                if h.released_at is None and h.reason in wanted
                else h
                for h in self.halts
            ),
        )

    # ---------------------------------------------------------------- 발송 제한

    def order_blocks(self, today: date) -> tuple[str, ...]:
        """매수, 매도, 취소를 모두 막는 이유."""
        blocks = [h.reason.value for h in self.active_halts if h.scope is HaltScope.HALT_ALL]
        if not self.reconciled or self.baseline.trading_date != today:
            blocks.append("ACCOUNT_NOT_RECONCILED")
        return tuple(blocks)

    def buy_blocks(self, today: date) -> tuple[str, ...]:
        """신규 매수를 막는 이유. decide_entry와 recheck_entry의 active_halts에 넣는다."""
        blocks = list(self.order_blocks(today))
        blocks += [h.reason.value for h in self.active_halts if h.scope is HaltScope.HALT_BUY]
        # UNKNOWN은 의도에서 바로 계산한다. 따로 저장하면 해제를 빠뜨릴 수 있다.
        for i in self.intents:
            if i.state is OrderState.UNKNOWN:
                name = "UNKNOWN_AMBIGUOUS" if i.ambiguous else "UNKNOWN_ORDER"
                blocks.append(f"{name}:{i.symbol}")
        if self.entry_closed_on == today:
            blocks.append("NEXT_ENTRY_ONLY")
        blocks += [f"EXIT_OBLIGATION:{o.symbol}" for o in self.obligations if o.closed_at is None]
        return tuple(blocks)

    def open_obligation(self, symbol: str) -> ExitObligation | None:
        return next(
            (o for o in self.obligations if o.symbol == symbol and o.closed_at is None), None
        )

    def live_orders(self, symbol: str) -> tuple[OrderIntent, ...]:
        return tuple(i for i in self.intents if i.symbol == symbol and i.is_live)

    def slot_used(self, symbol: str, day: date, slot: Slot) -> bool:
        return any(
            i.used_slot
            for i in self.intents
            if (i.symbol, i.trading_date, i.slot) == (symbol, day, slot)
        )

    def is_fresh(self, symbol: str) -> bool:
        """마지막 대조가 이 종목의 마지막 발송·취소·체결 알림보다 뒤에 시작됐는지."""
        return all(self.baseline.at > i.touched_at for i in self.intents if i.symbol == symbol)

    def orders_needed_from(self) -> date:
        """다음 계좌 조회에서 주문 내역을 요청할 첫 거래일."""
        return min([self.baseline.trading_date, *(i.trading_date for i in self.intents if i.is_live)])

    # ---------------------------------------------------------------- 취소

    def due_cancels(self, now: datetime, policy: Policy = FA100) -> tuple[OrderIntent, ...]:
        """지금 취소를 요청해야 할 주문. 취소 시각, 종목코드 순."""
        loss = self.is_halted(LOSS_HALTS)
        due: list[tuple[datetime, str, OrderIntent]] = []
        for i in self.intents:
            if i.state not in (OrderState.ACCEPTED, OrderState.PARTIAL):
                continue  # 증권사 주문과 연결된 것만 취소한다
            at = cancel_after(i, policy)
            if loss and i.side is Side.BUY:
                at = min(at, now)  # 손실 중지가 걸리면 대기 매수를 바로 취소한다
            if at <= now and self._may_request_cancel(i):
                due.append((at, i.symbol, i))
        return tuple(i for _, _, i in sorted(due, key=lambda d: d[:2]))

    def _may_request_cancel(self, intent: OrderIntent) -> bool:
        """이미 요청했다면, 그 뒤에 시작한 완전한 조회에서 잔량이 확인된 경우에만 다시 요청한다."""
        if intent.cancel_requested_at is None:
            return True
        return (
            not intent.cancel_acked
            and self.reconciled
            and self.baseline.at > intent.cancel_requested_at
        )
