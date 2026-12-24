"""AI 보류 판정 (FA-100 §7). 모델을 학습하거나 실행하지 않고 점수만 받는다."""

import math
from dataclasses import dataclass
from enum import StrEnum

from .errors import DataError


def _is_unit_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 1
    )


@dataclass(frozen=True, slots=True)
class ModelGate:
    """모델 버전과 경계값의 한 쌍. 모델이 바뀌면 옛 경계값을 다시 쓸 수 없다."""

    model_version: str
    threshold: float

    def __post_init__(self) -> None:
        if not self.model_version:
            raise DataError("model_version이 비어 있습니다")
        if not _is_unit_number(self.threshold):
            raise DataError("threshold는 0~1의 유한한 수여야 합니다")


@dataclass(frozen=True, slots=True)
class ModelScore:
    symbol: str
    model_version: str
    value: float | None


class ScoreStatus(StrEnum):
    OK = "OK"
    MISSING = "MISSING"
    VERSION_MISMATCH = "VERSION_MISMATCH"
    INVALID_OUTPUT = "INVALID_OUTPUT"


@dataclass(frozen=True, slots=True)
class GateResult:
    symbol: str
    status: ScoreStatus
    score: float | None
    hold: bool | None  # 점수가 비정상이면 None

    @property
    def allows_buy(self) -> bool:
        """정상 점수이고 보류가 아닐 때만 참. 점수가 없으면 매수할 수 없다."""
        return self.status is ScoreStatus.OK and self.hold is False


def judge_score(symbol: str, score: ModelScore | None, gate: ModelGate | None) -> GateResult:
    if gate is None or score is None or score.value is None:
        return GateResult(symbol, ScoreStatus.MISSING, None, None)
    if score.symbol != symbol:
        raise DataError(f"{symbol}: 다른 종목({score.symbol})의 점수입니다")
    if score.model_version != gate.model_version:
        return GateResult(symbol, ScoreStatus.VERSION_MISMATCH, None, None)
    if not _is_unit_number(score.value):
        return GateResult(symbol, ScoreStatus.INVALID_OUTPUT, None, None)
    return GateResult(symbol, ScoreStatus.OK, score.value, score.value >= gate.threshold)
