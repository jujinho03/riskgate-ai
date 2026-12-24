"""주문 집행과 계좌 대조의 순서 (설계서 4, 5, 7절).

의도 저장 → 발송 시작 저장 → 1회 발송 → 응답 저장의 순서를 여기 한 곳에서 지킨다.
실제 저장과 발송은 Store와 Gateway를 구현한 쪽이 한다.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Protocol

from .account import (
    AccountSnapshot,
    BrokerOrder,
    Explanation,
    OrderKey,
    advance_baseline,
    explain,
    find_matches,
    sync_intent,
)
from .clock import TradingCalendar, at_kst, kst_date, require_aware
from .errors import TransitionError
from .exits import exit_blocks, exit_slot, sellable_now, update_obligations
from .ledger import HaltReason, Ledger
from .orders import OrderIntent, OrderState, Slot, apply_fill, move, new_intent, open_sell_qty
from .policy import FA100, Policy
from .risk import LossReason, RiskVerdict, Side

_ACCOUNT_HALTS = (
    HaltReason.ACCOUNT_MISMATCH,
    HaltReason.UNLINKED_OPEN_ORDER,
    HaltReason.ACCOUNT_QUERY_FAILED,
)
MATCHES_TO_RESUME = 2  # 5.1절 6번


@dataclass(frozen=True, slots=True)
class Accepted:
    order_no: str = ""  # 취소 응답에서는 비워 둔다


@dataclass(frozen=True, slots=True)
class Rejected:
    reason: str


class Store(Protocol):
    def save(self, ledger: Ledger) -> None:
        """장부 전체를 한 번에 저장한다. 디스크 반영을 확인하지 못하면 예외를 낸다."""

    def load(self) -> Ledger: ...


class Gateway(Protocol):
    """응답이 없거나 해석할 수 없으면 예외를 낸다. 스스로 다시 보내지 않는다."""

    def send(self, intent: OrderIntent) -> Accepted | Rejected: ...

    def cancel(self, intent: OrderIntent) -> Accepted | Rejected: ...


@dataclass(frozen=True, slots=True)
class ActionResult:
    sent: bool
    reasons: tuple[str, ...] = ()
    intent_id: str | None = None


class OrderDesk:
    """장부 하나를 들고 순서대로 일한다. 한 스레드에서만 쓴다."""

    def __init__(self, ledger: Ledger, store: Store, gateway: Gateway, policy: Policy = FA100):
        self.ledger = ledger
        self._store = store
        self._gateway = gateway
        self._policy = policy

    @classmethod
    def restart(
        cls, store: Store, gateway: Gateway, now: datetime, policy: Policy = FA100
    ) -> "OrderDesk":
        """저장된 장부에서 다시 시작한다. 새 조회로 대조하기 전에는 아무것도 보내지 않는다."""
        ledger = store.load()
        for i in ledger.intents:
            if i.state in (OrderState.INTENDED, OrderState.SENT):
                ledger = ledger.put(move(i, OrderState.UNKNOWN, touched_at=now))
        ledger = replace(ledger, reconciled=False, streak=0, last_match_finished_at=None)
        if now >= at_kst(kst_date(now), policy.entry_at):  # 놓친 진입은 보충하지 않는다
            ledger = replace(ledger, entry_closed_on=kst_date(now))
        desk = cls(ledger, store, gateway, policy)
        desk._commit(ledger, now)
        return desk

    # ---------------------------------------------------------------- 저장

    def _commit(self, ledger: Ledger, now: datetime) -> bool:
        """저장에 성공해야 True. 실패해도 이미 일어난 사실은 메모리에 남기고 전체를 중지한다."""
        ledger = self._close_entry_if_stopped(ledger, now)
        try:
            self._store.save(ledger)
        except Exception as error:
            failed = self._close_entry(ledger, now).halt(HaltReason.STORE_FAILED, now, type(error).__name__)
            self.ledger = replace(failed, streak=0)
            return False
        self.ledger = ledger
        return True

    def _close_entry_if_stopped(self, ledger: Ledger, now: datetime) -> Ledger:
        """진입 시각 이후 중지가 있었으면, 풀리더라도 매수는 다음 정규 진입에서만 한다."""
        stopped = self.ledger.buying_stopped or ledger.buying_stopped
        return self._close_entry(ledger, now) if stopped else ledger

    def _close_entry(self, ledger: Ledger, now: datetime) -> Ledger:
        today = kst_date(now)
        if now < at_kst(today, self._policy.entry_at):
            return ledger
        return replace(ledger, entry_closed_on=today)

    def _store_works(self) -> bool:
        try:
            self._store.save(self.ledger)
            return self._store.load() == self.ledger
        except Exception:
            return False

    # ---------------------------------------------------------------- 주문

    def submit(
        self, verdict: RiskVerdict, now: datetime, continuous_end: datetime
    ) -> ActionResult:
        """승인된 판단을 한 번만 보낸다. 심사와 같은 시각이어야 하므로 직전 재심사가 필요하다."""
        require_aware(now, "now")
        blocks = self._submit_blocks(verdict, now, continuous_end)
        if blocks:
            return ActionResult(False, blocks)

        before = self.ledger
        intent = new_intent(verdict, now, len(before.intents) + 1)
        if not self._commit(before.put(intent), now):
            # 의도가 저장되지 않았다. 메모리에도 남기지 않는다.
            self.ledger = replace(self.ledger, intents=before.intents)
            return ActionResult(False, ("STORE_FAILED",))
        started = move(intent, OrderState.SENT, send_started_at=now, touched_at=now)
        if not self._commit(self.ledger.put(started), now):
            abandoned = move(intent, OrderState.NOT_ACCEPTED, basis="발송 전 저장 실패")
            self.ledger = self.ledger.put(abandoned)
            return ActionResult(False, ("STORE_FAILED",), intent.intent_id)

        # Exception만 잡는다. 프로세스 종료는 여기서 처리할 수 없고 재시작 때 UNKNOWN이 된다.
        try:
            answer = self._gateway.send(started)
        except Exception as error:
            answer = error
        self._commit(self.ledger.put(self._after_send(started, answer)), now)
        return ActionResult(True, (), intent.intent_id)

    def _after_send(self, intent: OrderIntent, answer: object) -> OrderIntent:
        if isinstance(answer, Rejected):
            return move(intent, OrderState.REJECTED, basis=str(answer.reason))
        if isinstance(answer, Accepted) and isinstance(answer.order_no, str) and answer.order_no:
            if (intent.trading_date, answer.order_no) not in self._linked():
                return move(intent, OrderState.ACCEPTED, broker_order_no=answer.order_no)
        return move(intent, OrderState.UNKNOWN)

    def _submit_blocks(
        self, verdict: RiskVerdict, now: datetime, continuous_end: datetime
    ) -> tuple[str, ...]:
        ledger, symbol, today = self.ledger, verdict.symbol, kst_date(now)
        blocks = []
        if verdict.final_qty == 0:
            blocks.append("NOT_APPROVED")
        if verdict.checked_at != now or verdict.trading_date != today:
            blocks.append("RECHECK_REQUIRED")
        if verdict.policy_version != self._policy.version:
            blocks.append("POLICY_VERSION")
        if ledger.due_cancels(now, self._policy):
            blocks.append("CANCEL_FIRST")
        if verdict.side is Side.BUY:
            # 심사 함수를 거치지 않은 판단이 들어와도 AI 보류를 건너뛸 수 없게 한다
            ai = verdict.ai
            if ai is None or ai.symbol != symbol or not ai.allows_buy:
                blocks.append("AI_NOT_APPROVED")
            blocks += ledger.buy_blocks(today)
            if ledger.live_orders(symbol):
                blocks.append("LIVE_ORDER")
            if verdict.session != Slot.ENTRY or ledger.slot_used(symbol, today, Slot.ENTRY):
                blocks.append("SLOT_USED")
            start, end = self._policy.entry_at, self._policy.entry_until
            if not at_kst(today, start) <= now < at_kst(today, end):
                blocks.append("ENTRY_WINDOW_CLOSED")
        else:
            blocks += exit_blocks(ledger, symbol, now, continuous_end, self._policy)
            if verdict.session != exit_slot(now, self._policy):
                blocks.append("SLOT_CHANGED")
            if verdict.final_qty > sellable_now(ledger, symbol)[1]:
                blocks.append("OVER_HOLDING")
        return tuple(blocks)

    # ---------------------------------------------------------------- 취소

    def cancel_due(self, now: datetime) -> tuple[ActionResult, ...]:
        """취소 시각이 된 잔량의 취소를 순서대로 한 번씩 요청한다."""
        results = []
        for intent in self.ledger.due_cancels(now, self._policy):
            blocks = self.ledger.order_blocks(kst_date(now))
            if blocks:  # 앞선 취소에서 저장이 실패했을 수도 있으므로 매번 확인한다
                results.append(ActionResult(False, blocks, intent.intent_id))
                continue
            asked = replace(intent, cancel_requested_at=now, touched_at=now)
            if not self._commit(self.ledger.put(asked), now):
                self.ledger = self.ledger.put(intent)
                results.append(ActionResult(False, ("STORE_FAILED",), intent.intent_id))
                continue
            try:
                answer = self._gateway.cancel(asked)
            except Exception:
                answer = None  # 응답 유실. 주문 상태를 바꾸지 않고 다음 조회를 기다린다
            if isinstance(answer, Accepted):
                # 취소 접수는 취소 확정이 아니다. 수량과 자금은 조회로 확인될 때까지 묶어 둔다.
                self._commit(self.ledger.put(replace(asked, cancel_acked=True)), now)
            results.append(ActionResult(True, (), intent.intent_id))
        return tuple(results)

    # ---------------------------------------------------------------- 알림

    def on_fill(self, order_no: str, cumulative: int, now: datetime) -> bool:
        """체결 알림. 새로 반영했으면 True. 연결된 주문이 없으면 다음 조회까지 발송을 멈춘다."""
        key = (kst_date(now), order_no)
        intent = next((i for i in self.ledger.intents if i.order_key == key), None)
        if intent is None or intent.state is OrderState.UNKNOWN:
            self._commit(replace(self.ledger, reconciled=False), now)
            return False
        try:
            if not intent.is_live:
                if cumulative <= intent.filled_qty:
                    return False
                raise TransitionError(f"{intent.intent_id}: 끝난 주문에 새 체결")
            updated = apply_fill(intent, cumulative, now)
        except TransitionError as error:
            self._commit(self._mismatch(self.ledger, now, str(error)), now)
            return False
        if updated is intent:
            return False
        self._commit(self.ledger.put(updated), now)
        return True

    def on_loss(self, reasons: tuple[LossReason, ...], now: datetime) -> None:
        """손실 기준 발동을 저장한다. 의무는 다음 대조에서 실제 보유분으로 만든다."""
        ledger = self.ledger
        for reason in reasons:
            if reason is not LossReason.VALUATION_UNKNOWN:
                ledger = ledger.halt(HaltReason(reason.value), now)
        self._commit(ledger, now)

    # ---------------------------------------------------------------- 대조

    def reconcile(
        self,
        snapshot: AccountSnapshot,
        *,
        calendar: TradingCalendar,
        accept_before: timedelta | None,
        accept_after: timedelta | None,
        cash_tolerance: int | None,
    ) -> Explanation | None:
        """계좌 조회 한 번을 반영한다. 조회를 쓸 수 없으면 None.

        접수 시각의 앞뒤 허용 범위와 cash_tolerance는 아직 정해지지 않아 기본값이 없다.
        하나라도 None이면 자동 연결이나 자동 해제를 하지 않는다.
        """
        ledger, now = self.ledger, snapshot.finished_at
        if not snapshot.is_complete or snapshot.orders_from > ledger.orders_needed_from():
            # 받은 부분도 쓰지 않는다. "보유 없음"이나 "주문 없음"으로 읽힐 수 있다.
            ledger = ledger.halt(HaltReason.ACCOUNT_QUERY_FAILED, now)
            self._commit(replace(ledger, streak=0, reconciled=False), now)
            return None
        touched = max((i.touched_at for i in ledger.intents), default=None)
        if touched is not None and snapshot.started_at <= touched:
            return None  # 조회 중에 주문이 바뀌었다. 어긋난 것이 아니라 다시 조회해야 한다

        window = None
        if accept_before is not None and accept_after is not None:
            window = (accept_before, accept_after)
        ledger, notes = self._link(ledger, snapshot.orders, window)
        problems = []
        for i in ledger.intents:
            synced, problem = sync_intent(i, snapshot)
            ledger = ledger.put(synced)
            if problem:
                problems.append(f"{problem}:{i.intent_id}")
        linked = {i.order_key for i in ledger.intents if i.order_key}
        base = explain(snapshot, ledger.baseline, linked, cash_tolerance)
        result = replace(
            base, problems=(*problems, *base.problems), unjudged=(*notes, *base.unjudged)
        )

        ledger = self._judge(ledger, snapshot, result)
        if ledger.reconciled:
            if window is not None:
                ledger = self._prove_not_accepted(ledger, snapshot, calendar)
            ledger = update_obligations(ledger, now, self._policy)
        self._commit(ledger, now)
        return result

    def _linked(self) -> set[OrderKey]:
        return {i.order_key for i in self.ledger.intents if i.order_key}

    @staticmethod
    def _link(
        ledger: Ledger,
        orders: tuple[BrokerOrder, ...],
        window: tuple[timedelta, timedelta] | None,
    ) -> tuple[Ledger, tuple[str, ...]]:
        """주문번호를 모르는 UNKNOWN을 증권사 주문과 연결한다."""
        notes = []
        for i in ledger.intents:
            if i.state is not OrderState.UNKNOWN or i.broker_order_no or i.ambiguous:
                continue
            if window is None:
                notes.append(f"ACCEPT_WINDOW_UNSET:{i.intent_id}")
                continue
            linked = {x.order_key for x in ledger.intents if x.order_key}
            found = find_matches(i, orders, linked, *window)
            if len(found) == 1:
                ledger = ledger.put(replace(i, broker_order_no=found[0].order_no))
            elif found:
                ledger = ledger.put(replace(i, ambiguous=True))
        return ledger, tuple(notes)

    @staticmethod
    def _mismatch(ledger: Ledger, now: datetime, detail: str) -> Ledger:
        halted = ledger.halt(HaltReason.ACCOUNT_MISMATCH, now, detail)
        return replace(halted, streak=0, reconciled=False)

    def _judge(self, ledger: Ledger, snapshot: AccountSnapshot, result: Explanation) -> Ledger:
        """어긋나면 중지하고, 연속으로 맞으면 해제한다. 기준점은 정상일 때만 옮긴다."""
        now = snapshot.finished_at
        if result.unlinked_open:
            ledger = ledger.halt(
                HaltReason.UNLINKED_OPEN_ORDER, now, ",".join(result.unlinked_open)
            )
        if result.problems:
            ledger = self._mismatch(ledger, now, ",".join(result.problems))
        if not result.ok:
            return replace(ledger, streak=0, reconciled=False)

        last = ledger.last_match_finished_at
        if ledger.streak and last is not None and snapshot.started_at <= last:
            return ledger  # 앞 조회가 끝나기 전에 시작한 조회는 두 번째로 세지 않는다
        ledger = replace(ledger, streak=ledger.streak + 1, last_match_finished_at=now)
        if ledger.streak >= MATCHES_TO_RESUME:
            ledger = ledger.release(_ACCOUNT_HALTS, now)
            if ledger.is_halted((HaltReason.STORE_FAILED,)) and self._store_works():
                ledger = ledger.release((HaltReason.STORE_FAILED,), now)
        if ledger.is_halted((*_ACCOUNT_HALTS, HaltReason.STORE_FAILED)):
            return replace(ledger, reconciled=False)
        return replace(
            ledger, reconciled=True, baseline=advance_baseline(ledger.baseline, snapshot)
        )

    @staticmethod
    def _prove_not_accepted(
        ledger: Ledger, snapshot: AccountSnapshot, calendar: TradingCalendar
    ) -> Ledger:
        """4.2절. 1~3번과 매수 4번은 방금 끝난 전체 대조가 보장한다.

        주문 내역에 연결되지 않은 주문이 하나라도 있으면 대조가 실패하므로 여기 오지 못한다.
        매도 4번(매도 가능 수량)만 따로 확인한다.
        """
        today = kst_date(snapshot.started_at)
        for i in ledger.intents:
            if i.state is not OrderState.UNKNOWN or i.broker_order_no or i.ambiguous:
                continue
            if today not in calendar or today <= i.trading_date:
                continue
            if i.side is Side.SELL:
                held = snapshot.positions.get(i.symbol)
                qty, sellable = (held.qty, held.sellable_qty) if held else (0, 0)
                others = open_sell_qty(
                    (x for x in ledger.intents if x.intent_id != i.intent_id), i.symbol
                )
                if sellable != qty - others:
                    continue
            basis = f"주문 내역 {snapshot.orders_from}부터 조회, {snapshot.started_at.isoformat()}"
            ledger = ledger.put(move(i, OrderState.NOT_ACCEPTED, basis=basis))
        return ledger
