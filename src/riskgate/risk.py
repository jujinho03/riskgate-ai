"""독립 위험 심사와 운용용 정수 수량 (FA-100 §6, §7).

고정 규칙을 먼저 적용하고 AI는 그 결과를 0으로 만들 수만 있다. 매도 심사는 AI를 쓰지
않으므로 exits.py에 따로 둔다.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from fractions import Fraction
from math import floor

from .clock import at_kst, require_aware
from .data import MarketState, Quote, require_int, require_symbol
from .errors import DataError, InvariantError
from .gate import GateResult, ModelGate, ModelScore, ScoreStatus, judge_score
from .policy import FA100, Policy
from .strategy import Candidate, Selection, SelectionStatus

type Number = int | float | Fraction


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Decision(StrEnum):
    APPROVE = "APPROVE"
    REDUCE = "REDUCE"
    HOLD = "HOLD"


# ---------------------------------------------------------------- 손실 중지


class LossReason(StrEnum):
    DAILY_LOSS = "DAILY_LOSS"
    DRAWDOWN = "DRAWDOWN"
    VALUATION_UNKNOWN = "VALUATION_UNKNOWN"


def _positive(value: Number | None) -> Fraction | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        exact = Fraction(value)
    except (TypeError, ValueError, OverflowError):  # NaN과 무한대 포함
        return None
    return exact if exact > 0 else None


def check_loss(
    equity: Number | None,
    day_start: Number | None,
    peak_close: Number | None,
    policy: Policy = FA100,
) -> tuple[LossReason, ...]:
    """일 손실 -2%, 누적 낙폭 -5% 도달 여부. 경계값과 같으면 발동한다.

    peak_close는 직전일까지의 종가 기준 최고 순자산이다. 마감 때는 이 검사를 먼저 하고
    최고값을 갱신한다. 두 기준에 동시에 걸리면 사유를 모두 돌려준다.
    """
    e, s, h = _positive(equity), _positive(day_start), _positive(peak_close)
    if equity == 0 and s is not None and h is not None:
        e = Fraction(0)
    if e is None or s is None or h is None:
        return (LossReason.VALUATION_UNKNOWN,)
    reasons = []
    if e <= (1 - policy.daily_loss) * s:
        reasons.append(LossReason.DAILY_LOSS)
    if e <= (1 - policy.drawdown) * h:
        reasons.append(LossReason.DRAWDOWN)
    return tuple(reasons)


# ---------------------------------------------------------------- 공통 한도


@dataclass(frozen=True, slots=True)
class PrincipalLimit:
    amount: Fraction  # 새로 살 수 있는 원금. 음수가 되지 않는다
    binding: tuple[str, ...]  # 금액을 결정한 한도


def principal_limit(
    *,
    base_equity: Fraction,
    equity: Fraction,
    symbol_exposure: Fraction,
    gross_exposure: Fraction,
    cash: Fraction | None,
    buy_cost: Fraction,
    policy: Policy = FA100,
) -> PrincipalLimit:
    """FA-100 §7의 매수 한도액. 정수 수량과 일봉 비중이 모두 이 함수를 쓴다.

    cash가 None이면 현금 한도를 여기서 적용하지 않는다(일봉 검증은 §9.1의 비례 축소를 쓴다).
    """
    limits = {
        "BASE_WEIGHT": policy.base_weight * base_equity,
        "SYMBOL_CAP": policy.symbol_cap * equity - symbol_exposure,
        "GROSS_CAP": policy.gross_cap * equity - gross_exposure,
        "STRESS_BUDGET": policy.stress_budget * equity / policy.stress_shock,
    }
    if cash is not None:
        limits["CASH"] = cash / (1 + buy_cost)
    lowest = min(limits.values())
    return PrincipalLimit(
        max(Fraction(0), lowest), tuple(k for k, v in limits.items() if v == lowest)
    )


# ---------------------------------------------------------------- 입력과 출력


@dataclass(frozen=True, slots=True)
class AccountState:
    """대조가 끝난 계좌. 금액은 모두 원이다."""

    queried_at: datetime
    is_complete: bool
    equity: int | None  # 평가가격을 모르면 None
    orderable_cash: int  # 예약액을 이미 뺀 주문 가능 현금
    position_values: Mapping[str, int] = field(default_factory=dict)
    open_buy_values: Mapping[str, int] = field(default_factory=dict)
    has_carryover: bool = False  # 이전 거래일에서 넘어온 잔여 보유분

    def __post_init__(self) -> None:
        require_aware(self.queried_at, "queried_at")
        if self.equity is not None:
            require_int(self.equity, "equity")
        require_int(self.orderable_cash, "orderable_cash")
        for name in ("position_values", "open_buy_values"):
            for symbol, value in getattr(self, name).items():
                require_symbol(symbol)
                require_int(value, f"{name}[{symbol}]")

    def exposure(self, symbol: str) -> int:
        return self.position_values.get(symbol, 0) + self.open_buy_values.get(symbol, 0)

    @property
    def gross_exposure(self) -> int:
        return sum(self.position_values.values()) + sum(self.open_buy_values.values())


@dataclass(frozen=True, slots=True)
class RiskVerdict:
    symbol: str
    side: Side
    trading_date: date
    session: str  # 진입 회차는 "ENTRY"
    decision: Decision
    target_qty: int
    rule_qty: int
    final_qty: int
    limit_price: int | None
    base_equity: int | None  # 판단 시각에 고정한 순자산
    ai: GateResult | None  # 고정 규칙에서 이미 막혔으면 None
    reasons: tuple[str, ...]
    checked_at: datetime
    policy_version: str

    def __post_init__(self) -> None:
        for name in ("target_qty", "rule_qty", "final_qty"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise InvariantError(f"{name}: 정수가 아닙니다")
        if not 0 <= self.final_qty <= self.rule_qty <= self.target_qty:
            raise InvariantError(
                f"{self.symbol}: 0 <= {self.final_qty} <= {self.rule_qty} <= {self.target_qty} 위반"
            )

    @property
    def cycle_id(self) -> str:
        return f"{self.trading_date.isoformat()}:{self.session}"


def _decision(target: int, final: int) -> Decision:
    if final == 0:
        return Decision.HOLD
    return Decision.APPROVE if final == target else Decision.REDUCE


# ---------------------------------------------------------------- 호가 품질


def _quote_problems(
    quote: Quote | None, now: datetime, policy: Policy, *, selling: bool = False
) -> tuple[str, ...]:
    """호가 자체의 유효성과 최신성. 종목 간 시차와 스프레드는 따로 본다.

    매도에 필요한 반대 호가는 매수호가다(§6.1). 상한가처럼 매도호가와 매도잔량이 모두
    0이면 매도할 때만 매도호가 없이 검사한다. 한쪽만 0이면 잘못된 호가로 본다.
    """
    if quote is None:
        return ("QUOTE_MISSING",)
    if quote.state is MarketState.HALTED:
        return ("HALTED",)
    if quote.state is not MarketState.OPEN:
        return ("MARKET_STATE_UNKNOWN",)
    problems = []
    no_ask = selling and quote.ask == quote.ask_size == 0
    ask, ask_size = (quote.bid, 1) if no_ask else (quote.ask, quote.ask_size)
    if min(quote.bid, ask, quote.bid_size, ask_size) <= 0 or ask < quote.bid:
        problems.append("QUOTE_INVALID")
    elif any(
        price % quote.tick_size or not quote.lower_limit <= price <= quote.upper_limit
        for price in (quote.bid, ask)
    ):
        problems.append("PRICE_RULE")
    event, received = quote.quote_event_at, quote.quote_received_at
    if event is None or received is None or not event <= received < now:
        problems.append("QUOTE_TIME_INVALID")
    elif now - event > policy.max_age:  # 수신이 판단보다 앞서므로 발생→수신도 함께 만족한다
        problems.append("QUOTE_STALE")
    t_event, t_received = quote.trade_event_at, quote.trade_received_at
    if (t_event is None) != (t_received is None) or (
        t_event is not None and not t_event <= t_received < now
    ):
        problems.append("TRADE_TIME_INVALID")
    return tuple(problems)


def latest_valid_quote_at(
    quotes: Iterable[Quote | None], now: datetime, policy: Policy = FA100
) -> datetime | None:
    """유효한 후보 호가 중 가장 최근의 발생 시각."""
    times = [q.quote_event_at for q in quotes if not _quote_problems(q, now, policy)]
    return max(times, default=None)


def _entry_quote_problems(
    quote: Quote | None, latest: datetime | None, now: datetime, policy: Policy
) -> tuple[str, ...]:
    problems = _quote_problems(quote, now, policy)
    if problems:
        return problems
    found = []
    if latest is not None and latest - quote.quote_event_at > policy.max_skew:
        found.append("QUOTE_SKEW")
    # 상대 스프레드 = (ask-bid) / ((ask+bid)/2)
    if Fraction(2 * (quote.ask - quote.bid), quote.ask + quote.bid) > policy.max_spread:
        found.append("SPREAD")
    return tuple(found)


# ---------------------------------------------------------------- 매수 심사


def _account_blocks(
    account: AccountState,
    day_start: int | None,
    peak_close: int | None,
    active_halts: Iterable[str],
    now: datetime,
    policy: Policy,
) -> tuple[str, ...]:
    blocks = [f"HALT:{reason}" for reason in active_halts]
    if not account.is_complete or account.queried_at >= now:
        blocks.append("ACCOUNT_NOT_READY")
    if account.has_carryover:
        blocks.append("CARRYOVER_UNRESOLVED")
    blocks.extend(reason.value for reason in check_loss(account.equity, day_start, peak_close, policy))
    return tuple(blocks)


def _integer_quantities(
    limit: PrincipalLimit, base_equity: int, quote: Quote, orderable_qty: int, policy: Policy
) -> tuple[int, int, tuple[str, ...]]:
    """(목표 수량, 규칙 적용 수량, 줄어든 이유)."""
    target = floor(policy.base_weight * base_equity / quote.ask)
    by_limit = floor(limit.amount / quote.ask)
    rule = min(target, by_limit, orderable_qty, quote.ask_size)
    if rule == target:
        return target, rule, ()
    reasons = list(limit.binding) if rule == by_limit else []
    if rule == orderable_qty:
        reasons.append("ORDERABLE_QTY")
    if rule == quote.ask_size:
        reasons.append("ASK_SIZE")
    return target, rule, tuple(reasons)


def _cost(buy_cost: Number) -> Fraction:
    if isinstance(buy_cost, bool):
        raise DataError("buy_cost: 비율이 아닙니다")
    try:
        cost = Fraction(buy_cost)
    except (TypeError, ValueError, OverflowError) as error:
        raise DataError("buy_cost: 유한한 비율이 아닙니다") from error
    if not 0 <= cost < 1:
        raise DataError("buy_cost: 0 이상 1 미만이어야 합니다")
    return cost


def decide_entry(
    *,
    selection: Selection,
    decided_at: datetime,
    regular_session: bool,
    quotes: Mapping[str, Quote],
    account: AccountState,
    day_start: int | None,
    peak_close: int | None,
    active_halts: Iterable[str],
    orderable_qty: Mapping[str, int],
    scores: Mapping[str, ModelScore],
    gate: ModelGate | None,
    buy_cost: Number,
    policy: Policy = FA100,
) -> tuple[RiskVerdict, ...]:
    """09:05:00의 매수 판단. 후보 순위대로 심사하고 모든 후보의 결과를 남긴다.

    후보가 막히거나 줄어도 그 몫의 한도는 예약해 둔다. 따라서 한 종목의 시세 지연이나
    AI 보류 때문에 다음 후보의 수량이 커지지 않는다(§7.1 "다른 후보 수량을 유지").
    """
    require_aware(decided_at, "decided_at")
    if decided_at != at_kst(selection.entry_date, policy.entry_at):
        raise DataError("진입 판단 시각은 진입일 09:05:00 KST여야 합니다")
    cost = _cost(buy_cost)
    if selection.status is not SelectionStatus.READY:
        return ()

    blocks = _account_blocks(account, day_start, peak_close, active_halts, decided_at, policy)
    if not regular_session:
        blocks += ("NOT_REGULAR_SESSION",)
    latest = latest_valid_quote_at(
        (quotes.get(c.symbol) for c in selection.candidates), decided_at, policy
    )
    equity = Fraction(account.equity or 0)
    gross = Fraction(account.gross_exposure)
    cash = Fraction(account.orderable_cash)

    verdicts = []
    for candidate in selection.candidates:
        limit = principal_limit(
            base_equity=equity,
            equity=equity,
            symbol_exposure=Fraction(account.exposure(candidate.symbol)),
            gross_exposure=gross,
            cash=cash,
            buy_cost=cost,
            policy=policy,
        )
        gross += limit.amount
        cash -= limit.amount * (1 + cost)
        verdicts.append(
            _review_candidate(
                candidate, selection.entry_date, limit, blocks, latest, decided_at,
                quotes, account, orderable_qty, scores, gate, policy,
            )
        )
    return tuple(verdicts)


def _review_candidate(
    candidate: Candidate,
    entry_date: date,
    limit: PrincipalLimit,
    blocks: tuple[str, ...],
    latest: datetime | None,
    now: datetime,
    quotes: Mapping[str, Quote],
    account: AccountState,
    orderable_qty: Mapping[str, int],
    scores: Mapping[str, ModelScore],
    gate: ModelGate | None,
    policy: Policy,
) -> RiskVerdict:
    symbol = candidate.symbol
    quote = quotes.get(symbol)
    if quote is not None and quote.symbol != symbol:
        raise DataError(f"{symbol}: 다른 종목({quote.symbol})의 호가입니다")
    quote_problems = _entry_quote_problems(quote, latest, now, policy)
    problems = list(blocks) + list(quote_problems)
    if account.exposure(symbol) > 0:
        problems.append("ALREADY_EXPOSED")  # 추가 매수 금지
    orderable = orderable_qty.get(symbol)
    if orderable is None:
        problems.append("ORDERABLE_QTY_UNKNOWN")
    else:
        require_int(orderable, f"orderable_qty[{symbol}]")

    target = rule = 0
    reasons: tuple[str, ...] = ()
    if not quote_problems and account.equity:  # 쓸 수 있는 가격이 있어야 목표 수량도 있다
        target, rule, reasons = _integer_quantities(
            limit, account.equity, quote, orderable or 0, policy
        )
    if problems:
        rule, reasons = 0, tuple(problems)

    final, ai = rule, None
    if rule > 0:  # 고정 규칙을 통과한 후보만 AI가 심사한다
        ai = judge_score(symbol, scores.get(symbol), gate)
        if not ai.allows_buy:
            final = 0
            reasons += ("AI_HOLD" if ai.status is ScoreStatus.OK else f"AI_{ai.status.value}",)
    elif not reasons:
        reasons = ("ZERO_QTY",)
    return RiskVerdict(
        symbol=symbol,
        side=Side.BUY,
        trading_date=entry_date,
        session="ENTRY",
        decision=_decision(target, final),
        target_qty=target,
        rule_qty=rule,
        final_qty=final,
        limit_price=quote.ask if target > 0 else None,
        base_equity=account.equity,
        ai=ai,
        reasons=reasons,
        checked_at=now,
        policy_version=policy.version,
    )


def recheck_entry(
    verdict: RiskVerdict,
    *,
    checked_at: datetime,
    regular_session: bool,
    quote: Quote | None,
    latest_quote_at: datetime | None,
    account: AccountState,
    day_start: int | None,
    peak_close: int | None,
    active_halts: Iterable[str],
    orderable_qty: int | None,
    buy_cost: Number,
    policy: Policy = FA100,
) -> RiskVerdict:
    """발송 직전 재심사. 09:05에 정한 수량을 줄일 수만 있고 늘리지 않는다.

    account에는 이미 발송한 주문의 예약액이 들어 있고, 지금 심사하는 주문은 없어야 한다.
    AI 판단은 09:05에 고정된 결과를 그대로 쓴다. latest_quote_at은 같은 checked_at으로
    latest_valid_quote_at을 불러 구한다.
    """
    require_aware(checked_at, "checked_at")
    if verdict.side is not Side.BUY or verdict.session != "ENTRY":
        raise DataError("진입 매수 판단만 재심사할 수 있습니다")
    if verdict.policy_version != policy.version:
        raise DataError("판단과 재심사의 정책 버전이 다릅니다")
    if checked_at < verdict.checked_at:
        raise DataError("재심사 시각이 판단 시각보다 이릅니다")
    if quote is not None and quote.symbol != verdict.symbol:
        raise DataError(f"{verdict.symbol}: 다른 종목({quote.symbol})의 호가입니다")
    cost = _cost(buy_cost)
    if verdict.final_qty == 0:
        return verdict

    problems = list(
        _account_blocks(account, day_start, peak_close, active_halts, checked_at, policy)
    )
    if not regular_session:
        problems.append("NOT_REGULAR_SESSION")
    if checked_at >= at_kst(verdict.trading_date, policy.entry_until):
        problems.append("ENTRY_WINDOW_CLOSED")
    problems += _entry_quote_problems(quote, latest_quote_at, checked_at, policy)
    if account.exposure(verdict.symbol) > 0:
        problems.append("ALREADY_EXPOSED")
    if orderable_qty is None:
        problems.append("ORDERABLE_QTY_UNKNOWN")
    else:
        require_int(orderable_qty, "orderable_qty")

    quantity, reasons, price = 0, tuple(problems), verdict.limit_price
    if not problems:
        limit = principal_limit(
            base_equity=Fraction(verdict.base_equity),
            equity=Fraction(account.equity),
            symbol_exposure=Fraction(0),
            gross_exposure=Fraction(account.gross_exposure),
            cash=Fraction(account.orderable_cash),
            buy_cost=cost,
            policy=policy,
        )
        _, allowed, reasons = _integer_quantities(
            limit, verdict.base_equity, quote, orderable_qty, policy
        )
        quantity, price = min(verdict.final_qty, allowed), quote.ask
        if quantity == verdict.final_qty:
            reasons = verdict.reasons
        elif not reasons:
            reasons = ("BASE_WEIGHT",)
    return RiskVerdict(
        symbol=verdict.symbol,
        side=verdict.side,
        trading_date=verdict.trading_date,
        session=verdict.session,
        decision=_decision(verdict.target_qty, quantity),
        target_qty=verdict.target_qty,
        rule_qty=quantity,
        final_qty=quantity,
        limit_price=price,
        base_equity=verdict.base_equity,
        ai=verdict.ai,
        reasons=reasons,
        checked_at=checked_at,
        policy_version=verdict.policy_version,
    )
