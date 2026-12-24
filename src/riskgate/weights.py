"""일봉 검증용 원금 비중 (FA-100 §9.1). 손익 계산과 백테스트는 하지 않는다."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction

from .errors import DataError, InvariantError
from .gate import GateResult, ModelGate, ModelScore, ScoreStatus, judge_score
from .policy import FA100, Policy
from .risk import Number, _cost, _positive, principal_limit
from .strategy import Selection, SelectionStatus


class Arm(StrEnum):
    """실험군. 데이터 시나리오 A/B/C와 다른 기호다."""

    BASE = "B"  # 기본전략만
    RULES = "C"  # 고정 규칙 추가
    RULES_AI = "D"  # AI 보류 추가


@dataclass(frozen=True, slots=True)
class WeightVerdict:
    """원금 비중 = 비용을 뺀 매수 원금 / 시작 순자산."""

    symbol: str
    rank: int
    target_weight: float
    rule_weight: float
    final_weight: float
    ai: GateResult | None
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        if not 0 <= self.final_weight <= self.rule_weight <= self.target_weight:
            raise InvariantError(f"{self.symbol}: 비중 불변식 위반")


def daily_weights(
    *,
    selection: Selection,
    arm: Arm,
    equity: Number,
    cash: Number,
    has_carryover: bool,
    active_halts: Iterable[str],
    buy_cost: Number,
    scores: Mapping[str, ModelScore] | None = None,
    gate: ModelGate | None = None,
    policy: Policy = FA100,
) -> tuple[WeightVerdict, ...]:
    """시가 매수에 쓸 원금 비중.

    호가 잔량, 스프레드, 시세 지연, 정수 반올림은 일봉으로 알 수 없어 적용하지 않는다.
    비용을 포함한 합계가 현금을 넘으면 모든 후보를 같은 비율로 줄인다. 이 축소는 AI 판단
    전에 하므로 보류된 몫이 다른 후보로 옮겨 가지 않는다.
    """
    arm = Arm(arm)
    start, available = _positive(equity), _positive(cash)
    if start is None:
        raise DataError("equity: 0보다 큰 유한한 수여야 합니다")
    if available is None and cash != 0:
        raise DataError("cash: 0 이상의 유한한 수여야 합니다")
    cost = _cost(buy_cost)
    if selection.status is not SelectionStatus.READY:
        return ()

    blocks = ["CARRYOVER_UNRESOLVED"] if has_carryover else []
    if arm is not Arm.BASE:
        blocks += [f"HALT:{reason}" for reason in active_halts]

    target = policy.base_weight
    planned: list[tuple[Fraction, tuple[str, ...]]] = []
    gross = Fraction(0)
    for _ in selection.candidates:
        if blocks:
            planned.append((Fraction(0), tuple(blocks)))
            continue
        weight, reasons = target, ()
        if arm is not Arm.BASE:
            limit = principal_limit(
                base_equity=Fraction(1),
                equity=Fraction(1),
                symbol_exposure=Fraction(0),
                gross_exposure=gross,
                cash=None,
                buy_cost=cost,
                policy=policy,
            )
            weight = limit.amount
            reasons = limit.binding if weight < target else ()
        gross += weight
        planned.append((weight, reasons))

    needed = gross * (1 + cost)
    cash_ratio = (available or Fraction(0)) / start
    if needed > cash_ratio:
        scale = cash_ratio / needed
        planned = [(weight * scale, reasons + ("CASH",)) for weight, reasons in planned]

    verdicts = []
    for candidate, (rule, reasons) in zip(selection.candidates, planned, strict=True):
        final, ai = rule, None
        if arm is Arm.RULES_AI and rule > 0:
            ai = judge_score(candidate.symbol, (scores or {}).get(candidate.symbol), gate)
            if not ai.allows_buy:
                final = Fraction(0)
                reasons += ("AI_HOLD" if ai.status is ScoreStatus.OK else f"AI_{ai.status.value}",)
        verdicts.append(
            WeightVerdict(
                candidate.symbol, candidate.rank, float(target), float(rule), float(final), ai, reasons
            )
        )
    return tuple(verdicts)
