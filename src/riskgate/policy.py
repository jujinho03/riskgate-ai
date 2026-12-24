"""연구 설계(FA-100)에서 정한 수치. 실행 중에 바꾸지 않는다.

비율은 Fraction으로 둔다. 0.15 같은 소수는 컴퓨터에서 정확히 표현되지 않아
한도와 정확히 같은 경계값에서 1주 차이가 날 수 있기 때문이다.
"""

from dataclasses import dataclass
from datetime import time, timedelta
from fractions import Fraction


@dataclass(frozen=True, slots=True)
class Policy:
    version: str = "fa100-2026-12-24"

    # 종목군과 변수 (FA-100 §2, §4)
    universe_size: int = 20
    adv_days: int = 20
    return_days: int = 20

    # 기본 전략 (§6)
    max_candidates: int = 5
    base_weight: Fraction = Fraction(20, 100)

    # 고정 한도 (§7)
    symbol_cap: Fraction = Fraction(15, 100)
    gross_cap: Fraction = Fraction(75, 100)
    stress_budget: Fraction = Fraction(45, 10_000)
    stress_shock: Fraction = Fraction(3, 100)
    daily_loss: Fraction = Fraction(2, 100)
    drawdown: Fraction = Fraction(5, 100)

    # 호가 품질 (§7)
    max_age: timedelta = timedelta(seconds=3)
    max_skew: timedelta = timedelta(seconds=2)
    max_spread: Fraction = Fraction(3, 1000)

    # 시각, 모두 KST (§3, §9)
    daily_ready: time = time(8, 30)
    prep_deadline: time = time(8, 55)
    entry_at: time = time(9, 5)
    entry_until: time = time(9, 6)

    # 청산과 취소 (§3.1, §6.1)
    exit_at: time = time(15, 10)
    exit_cancel_at: time = time(15, 11)
    residual_at: time = time(15, 15)
    residual_cancel_at: time = time(15, 16)
    recovery_cancel_after: timedelta = timedelta(seconds=60)
    min_time_to_close: timedelta = timedelta(minutes=1)


FA100 = Policy()

# 일봉 검증의 연구 가정이다. 실제 수수료나 세율이 아니다 (§9.2).
RESEARCH_BUY_COST = Fraction(5, 10_000)
RESEARCH_SELL_COST = Fraction(25, 10_000)
