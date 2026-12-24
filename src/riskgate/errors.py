"""판단 핵심에서 쓰는 오류. 호출한 쪽은 이 오류를 신규 매수 불가로 처리해야 한다."""


class RiskGateError(ValueError):
    """모든 오류의 공통 부모."""


class DataError(RiskGateError):
    """입력 값, 단위, 시각이 규칙에 맞지 않는다."""


class FutureDataError(DataError):
    """판단 시각에 알 수 없던 자료가 섞였다."""


class NotReadyError(RiskGateError):
    """필요한 자료가 확정되지 않아 결과를 만들 수 없다."""


class InvariantError(RiskGateError):
    """수량 불변식이 깨졌다. 운용 중이라면 전체 주문 중지 사유다."""


class TransitionError(RiskGateError):
    """주문 상태 전이표에 없는 변경이거나, 누적 체결량이 규칙에 맞지 않는다."""
