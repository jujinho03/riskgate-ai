"""매도 심사와 청산 의무 (FA-100 §3.1, §6.1, 설계서 2.4, 3.3절).

AI 점수는 입력으로 받지 않는다. 모델이 실패해도 매도를 막지 않는다.
"""

from dataclasses import replace
from datetime import date, datetime, timedelta

from .clock import at_kst, kst_date, require_aware
from .data import Quote
from .errors import DataError
from .ledger import ExitObligation, HaltReason, Ledger, ObligationReason
from .orders import OrderState, Slot, open_sell_qty
from .policy import FA100, Policy
from .risk import RiskVerdict, Side, _decision, _quote_problems

_LOSS_REASONS = (ObligationReason.DAILY_LOSS, ObligationReason.DRAWDOWN)


def exit_slot(now: datetime, policy: Policy = FA100) -> Slot:
    today = kst_date(now)
    if now < at_kst(today, policy.exit_at):
        return Slot.EARLY
    return Slot.EXIT if now < at_kst(today, policy.residual_at) else Slot.EXIT_RESIDUAL


def exit_blocks(
    ledger: Ledger, symbol: str, now: datetime, continuous_end: datetime, policy: Policy = FA100
) -> tuple[str, ...]:
    """호가와 수량을 뺀 매도 금지 사유. 심사와 발송 직전에 똑같이 확인한다."""
    today, slot = kst_date(now), exit_slot(now, policy)
    if kst_date(continuous_end) != today:
        raise DataError("연속매매 종료 시각은 당일이어야 합니다")
    blocks = list(ledger.order_blocks(today))
    live = ledger.live_orders(symbol)
    if any(i.state is OrderState.UNKNOWN for i in live):
        blocks.append("UNKNOWN_ORDER")
    elif live:
        blocks.append("LIVE_ORDER")
    if not ledger.is_fresh(symbol):
        blocks.append("ACCOUNT_STALE")
    if ledger.slot_used(symbol, today, slot):
        blocks.append("SLOT_USED")
    if continuous_end - now < policy.min_time_to_close:
        blocks.append("TOO_LATE")
    if slot is Slot.EARLY:
        duty = ledger.open_obligation(symbol)
        if duty is None or not (duty.reason in _LOSS_REASONS or duty.origin_date < today):
            blocks.append("NO_EARLY_OBLIGATION")
    return tuple(blocks)


def sellable_now(ledger: Ledger, symbol: str) -> tuple[int, int]:
    """(보유량, 새로 팔 수 있는 수량). 매도 가능 수량에서 미체결분을 다시 빼지 않는다."""
    held = ledger.baseline.positions.get(symbol)
    if held is None:
        return 0, 0
    return held.qty, max(0, min(held.qty - open_sell_qty(ledger.intents, symbol), held.sellable_qty))


def review_exit(
    ledger: Ledger,
    symbol: str,
    *,
    now: datetime,
    quote: Quote | None,
    continuous_end: datetime,
    policy: Policy = FA100,
) -> RiskVerdict:
    """보유 전량 매도 심사. 수량은 마지막으로 대조에 성공한 계좌만 쓴다."""
    require_aware(now, "now")
    if quote is not None and quote.symbol != symbol:
        raise DataError(f"{symbol}: 다른 종목({quote.symbol})의 호가입니다")
    problems = exit_blocks(ledger, symbol, now, continuous_end, policy)
    problems += _quote_problems(quote, now, policy, selling=True)
    target, available = sellable_now(ledger, symbol)
    quantity, reasons = 0, problems
    if not problems:
        quantity = min(available, quote.bid_size)
        if quantity == 0:
            reasons = ("ZERO_QTY",)
        elif quantity < target:
            reasons = ("BID_SIZE",) if quantity < available else ("SELLABLE_QTY",)
    return RiskVerdict(
        symbol=symbol,
        side=Side.SELL,
        trading_date=kst_date(now),
        session=exit_slot(now, policy).value,
        decision=_decision(target, quantity),
        target_qty=target,
        rule_qty=quantity,
        final_qty=quantity,
        limit_price=quote.bid if quantity else None,
        base_equity=None,
        ai=None,  # 적용 대상이 아니다. 0점으로 꾸미지 않는다
        reasons=reasons,
        checked_at=now,
        policy_version=policy.version,
    )


def recheck_exit(
    verdict: RiskVerdict,
    ledger: Ledger,
    *,
    now: datetime,
    quote: Quote | None,
    continuous_end: datetime,
    policy: Policy = FA100,
) -> RiskVerdict:
    """발송 직전 재심사. 앞서 정한 수량을 줄일 수만 있다."""
    if verdict.side is not Side.SELL:
        raise DataError("매도 판단만 재심사할 수 있습니다")
    if verdict.policy_version != policy.version:
        raise DataError("판단과 재심사의 정책 버전이 다릅니다")
    if now < verdict.checked_at:
        raise DataError("재심사 시각이 판단 시각보다 이릅니다")
    if verdict.final_qty == 0:
        return verdict
    latest = review_exit(
        ledger, verdict.symbol, now=now, quote=quote, continuous_end=continuous_end, policy=policy
    )
    quantity = min(verdict.final_qty, latest.final_qty)
    reasons = latest.reasons or ("HELD_QTY",)
    if (latest.trading_date, latest.session) != (verdict.trading_date, verdict.session):
        quantity, reasons = 0, ("SLOT_CHANGED",)
    return replace(
        verdict,
        decision=_decision(verdict.target_qty, quantity),
        rule_qty=quantity,
        final_qty=quantity,
        limit_price=latest.limit_price if quantity else None,
        reasons=reasons if quantity < verdict.final_qty else verdict.reasons,
        checked_at=now,
    )


# ---------------------------------------------------------------- 청산 의무


def update_obligations(
    ledger: Ledger, now: datetime, policy: Policy = FA100
) -> Ledger:
    """대조에 성공한 직후의 장부로 의무를 만들고 끝낸다."""
    today = kst_date(now)
    held = {s: p.qty for s, p in ledger.baseline.positions.items() if p.qty}
    duties = [
        replace(o, closed_at=now)
        if o.closed_at is None and o.symbol not in held and not ledger.live_orders(o.symbol)
        else o
        for o in ledger.obligations
    ]
    for symbol, qty in sorted(held.items()):
        if ledger.open_obligation(symbol):
            continue
        found = _new_duty(ledger, symbol, qty, now, policy)
        if found:
            reason, origin = found
            number = sum(o.symbol == symbol for o in duties) + 1
            duties.append(
                ExitObligation(f"{today.isoformat()}:{symbol}:{number}", symbol, reason, now, origin)
            )
    return replace(ledger, obligations=tuple(duties))


def _new_duty(
    ledger: Ledger, symbol: str, qty: int, now: datetime, policy: Policy
) -> tuple[ObligationReason, date] | None:
    today = kst_date(now)
    traded = [i for i in ledger.intents if i.symbol == symbol and i.filled_qty]
    bought_today = sum(
        i.filled_qty if i.side is Side.BUY else -i.filled_qty
        for i in traded
        if i.trading_date == today
    )
    if qty > bought_today:  # 오늘 거래로 설명되지 않는 보유분은 이전 거래일에서 넘어왔다
        earlier = [i.trading_date for i in traded if i.side is Side.BUY and i.trading_date < today]
        # 매수 기록이 없으면 날짜를 알 수 없으므로 어제 이전이라는 사실만 남긴다.
        return ObligationReason.CARRYOVER, max(earlier, default=today - timedelta(days=1))
    if ledger.is_halted((HaltReason.DRAWDOWN,)):
        return ObligationReason.DRAWDOWN, today
    if ledger.is_halted((HaltReason.DAILY_LOSS,)):
        return ObligationReason.DAILY_LOSS, today
    if now >= at_kst(today, policy.exit_at):
        return ObligationReason.MISSED_EXIT, today
    return None
