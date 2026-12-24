"""키움 모의투자 일봉 조회 시험 (RG-CTO-003A). 운용 코드가 아니다.

모의투자 서버에서 일봉만 조회한다. 계좌와 주문 기능은 없다.
앱키와 시크릿은 Windows 클립보드에서만 읽고 저장하지 않는다.

실행: python -I tools/kiwoom_probe.py   (인자를 받지 않는다)
"""

import csv
import ctypes
import http.client
import json
import re
import signal
import ssl
import sys
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import cache
from pathlib import Path

# ---------------------------------------------------------------- 고정값

HOST = "mockapi.kiwoom.com"  # 모의투자 전용. 바꾸는 설정, 인자, 환경 변수를 만들지 않는다
API_PATHS = {
    "au10001": "/oauth2/token",
    "au10002": "/oauth2/revoke",
    "ka11081": "/api/dostk/chart",
    "ka10081": "/api/dostk/chart",
}
LIST_KEYS = {"ka11081": "result_list", "ka10081": "stk_dt_pole_chart_qry"}
OUT_ROOT = Path("C:/dev/riskgate-data/kiwoom-probe")

MIN_INTERVAL = 1.1  # 같은 API의 이전 응답 이후 최소 간격(초)
MAX_CALLS = 120  # 토큰 발급과 폐기를 포함한 전체 상한
MAX_PAGES_PER_SYMBOL = 5
MAX_FAILURES_IN_ROW = 3
TIMEOUT = 10  # 초
MAX_BODY = 20_000_000  # 바이트
MAX_KEY_TRIES = 3  # 앱키와 시크릿키 각각
CF_UNICODETEXT = 13  # Windows 클립보드의 글자 형식 번호

SAMPLE_DAYS = 60
CHECK_DAYS = 21
LOCK_END = date(2025, 12, 31)  # 이 날짜까지의 가격은 읽지도 저장하지도 않는다
KST = timezone(timedelta(hours=9), "KST")

# 시험용, 전략 종목군 아님. 공식 명부와 대조하지 않은 KOSPI 보통주 목록이다.
TEST_SYMBOLS = {
    "005930": "삼성전자", "000660": "SK하이닉스", "005380": "현대차", "000270": "기아",
    "005490": "POSCO홀딩스", "035420": "NAVER", "035720": "카카오", "051910": "LG화학",
    "006400": "삼성SDI", "068270": "셀트리온", "105560": "KB금융", "055550": "신한지주",
    "086790": "하나금융지주", "012330": "현대모비스", "028260": "삼성물산", "066570": "LG전자",
    "015760": "한국전력", "017670": "SK텔레콤", "030200": "KT", "033780": "KT&G",
}
HISTORY_SYMBOL = "005930"

# 명세의 errorCodeList에서 가져온 번호. 여기에 없는 번호는 "코드 미상"으로만 적는다.
AUTH_CODES = {
    "1513", "1514", "1515", "1516", "8001", "8002", "8003", "8005", "8006", "8009", "8010",
    "8011", "8012", "8020", "8030", "8031", "8040", "8050", "8103",
}
RATE_CODES = {"1687", "1700", "1701", "1702"}
UNSUPPORTED_CODE = "8104"
OTHER_CODES = {
    "1501", "1504", "1505", "1511", "1512", "1517", "1518", "1901", "1902", "1903", "1904",
    "1999", "8015", "8016", "8200",
}
KNOWN_CODES = AUTH_CODES | RATE_CODES | OTHER_CODES | {UNSUPPORTED_CODE}

_monotonic = time.monotonic
_sleep = time.sleep


def _now() -> datetime:
    return datetime.now(KST)


# ---------------------------------------------------------------- 오류
# 오류 메시지에는 이 파일에 적힌 문장과 확인된 오류 번호만 넣는다. 서버 원문은 넣지 않는다.


class Stop(Exception):
    """전체 시험을 바로 멈춘다."""


class BudgetExceeded(Stop):
    """호출 횟수 상한에 닿았다."""


class CallFailed(Exception):
    """호출 하나가 실패했다. kind: TIMEOUT, NETWORK, MALFORMED, UNSUPPORTED, API_ERROR"""

    def __init__(self, kind: str, note: str):
        super().__init__(note)
        self.kind = kind


# ---------------------------------------------------------------- 출력


class Output:
    """화면과 요약 파일로 나가는 모든 문장이 거치는 마지막 방어선."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def protect(self, value: str) -> None:
        self._secrets.add(value)

    def clean(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[삭제됨]")
        return text

    def say(self, text: str) -> None:
        print(self.clean(text), flush=True)


# ---------------------------------------------------------------- 전송


@cache
def _tls_context() -> ssl.SSLContext:
    """인증서와 호스트 이름을 검증한다.

    ssl.create_default_context는 SSLKEYLOGFILE 환경 변수가 있으면 통신 키를 파일에 남기므로
    쓰지 않는다.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # 검증이 기본으로 켜져 있다
    context.load_default_certs()
    return context


def _post(host: str, path: str, headers: dict[str, str], body: bytes):
    """HTTPS POST 한 번. http.client는 리디렉션을 따라가지 않고 프록시 환경 변수도 쓰지 않는다."""
    if host != HOST or path not in API_PATHS.values():
        raise Stop("허용되지 않은 주소라서 보내지 않았습니다")
    connection = None
    try:
        connection = http.client.HTTPSConnection(host, 443, timeout=TIMEOUT, context=_tls_context())
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read(MAX_BODY + 1)
        result = response.status, response.getheader("cont-yn"), response.getheader("next-key"), raw
    except TimeoutError:
        raise CallFailed("TIMEOUT", "응답 시간 초과") from None
    except ssl.SSLCertVerificationError:
        raise Stop("서버 인증서 검증 실패") from None
    except Exception as error:  # 원래 메시지에 헤더 값이 들어갈 수 있어 종류만 남긴다
        raise CallFailed("NETWORK", f"통신 오류({type(error).__name__})") from None
    finally:
        if connection is not None:
            connection.close()
    if len(raw) > MAX_BODY:
        raise CallFailed("MALFORMED", "응답이 너무 큼")
    return result


def _error_code(data: dict) -> str | None:
    """응답에서 명세에 있는 오류 번호만 찾는다. 오류 응답의 구조는 명세에 없다."""
    code = str(data.get("return_code"))
    if code in KNOWN_CODES:
        return code
    found = set(re.findall(r"(?<!\d)\d{4}(?!\d)", str(data.get("return_msg", "")))) & KNOWN_CODES
    return found.pop() if len(found) == 1 else None


def _is_success(data: dict) -> bool:
    code = data.get("return_code")
    return (type(code) is int and code == 0) or code == "0"


def _is_header_safe(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]+", value) is not None


@dataclass
class Reply:
    data: dict
    next_key: str | None  # 다음 쪽이 있을 때만 값이 있다
    received_at: datetime


class Client:
    def __init__(self, appkey: str, secretkey: str, output: Output):
        self._appkey, self._secretkey, self._output = appkey, secretkey, output
        self._token: str | None = None
        self._last_end: dict[str, float] = {}
        self._failures = 0
        self.calls: Counter[str] = Counter()
        self.token_state = "발급하지 않음"

    def _send(self, api_id: str, body: dict, headers: dict[str, str] | None = None) -> Reply:
        if api_id not in API_PATHS:
            raise Stop("허용되지 않은 API ID라서 보내지 않았습니다")
        # 폐기에 쓸 1회는 항상 남겨 둔다
        limit = MAX_CALLS if api_id == "au10002" else MAX_CALLS - 1
        if self.calls.total() >= limit:
            raise BudgetExceeded(f"호출 상한 {MAX_CALLS}회에 닿음")
        while api_id in self._last_end:
            wait = self._last_end[api_id] + MIN_INTERVAL - _monotonic()
            if wait <= 0:
                break
            _sleep(wait)

        self.calls[api_id] += 1
        try:
            status, cont, next_key, raw = _post(
                HOST,
                API_PATHS[api_id],
                {"Content-Type": "application/json;charset=UTF-8"} | (headers or {}),
                json.dumps(body).encode("utf-8"),
            )
        finally:
            self._last_end[api_id] = _monotonic()
        received_at = _now()

        if 300 <= status < 400:
            raise Stop("서버가 다른 주소로 보내려 해서 따라가지 않고 멈춤")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = None
        code = _error_code(data) if isinstance(data, dict) else None
        label = f"오류 {code}" if code else f"코드 미상, HTTP {status}"
        if code in RATE_CODES or status == 429:
            raise Stop(f"호출 제한 오류({label})")
        if code in AUTH_CODES or status in (401, 403):
            raise Stop(f"인증 실패({label})")
        if code == UNSUPPORTED_CODE:
            raise CallFailed("UNSUPPORTED", "모의투자 미지원(오류 8104)")
        if not isinstance(data, dict):
            raise CallFailed("MALFORMED", f"JSON 형식이 아님(HTTP {status})")
        if status != 200 or not _is_success(data):
            raise CallFailed("API_ERROR", f"API 오류({label})")

        if cont == "Y":
            if not _is_header_safe(next_key):
                raise CallFailed("MALFORMED", "연속 조회 키가 없거나 형식이 잘못됨")
            return Reply(data, next_key, received_at)
        return Reply(data, None, received_at)

    # ---- 토큰

    def issue_token(self) -> None:
        self.token_state = "발급 여부 불명"  # 응답을 못 받으면 서버에 토큰이 남았을 수 있다
        try:
            reply = self._send(
                "au10001",
                {
                    "grant_type": "client_credentials",
                    "appkey": self._appkey,
                    "secretkey": self._secretkey,
                },
            )
        except Stop as error:
            if "인증 실패" in str(error) or "호출 제한" in str(error):
                self.token_state = "발급하지 않음"
            raise
        except CallFailed as error:
            if error.kind in ("UNSUPPORTED", "API_ERROR"):
                self.token_state = "발급하지 않음"
            raise Stop(f"토큰 발급 실패: {error}") from None
        token = reply.data.get("token")
        if isinstance(token, str) and token:
            self._token = token  # 형식 검사보다 먼저 보관해야 잘못된 토큰도 폐기를 시도한다
            self._output.protect(token)
            self.token_state = "발급됨"
        if not _is_header_safe(token):
            raise Stop("토큰 발급 실패: 응답의 토큰 형식이 잘못됨")

    def revoke_token(self) -> tuple[str, str]:
        """(판정, 설명). 어떤 오류에서도 예외를 내지 않는다."""
        if self._token is None:
            if self.token_state == "발급하지 않음":
                return "NOT RUN", "발급된 토큰이 없어 폐기할 것이 없음"
            return "BLOCKED", "발급 응답을 받지 못해 폐기할 수 없음. 토큰이 있다면 만료될 때까지 남음"
        try:
            self._send(
                "au10002",
                {"appkey": self._appkey, "secretkey": self._secretkey, "token": self._token},
            )
        except (Stop, CallFailed) as error:
            return "FAIL", f"토큰 폐기 실패: {error}. 만료될 때까지 남을 수 있음"
        except Exception as error:
            return "FAIL", f"토큰 폐기 실패: 내부 오류({type(error).__name__})"
        self._token = None
        return "PASS", "토큰 폐기 성공"

    # ---- 일봉

    def daily_page(
        self, api_id: str, symbol: str, base: date, next_key: str | None = None
    ) -> tuple[list[dict], Reply]:
        if api_id not in LIST_KEYS:
            raise Stop("일봉 API가 아니라서 보내지 않았습니다")
        headers = {"api-id": api_id, "authorization": f"Bearer {self._token}"}
        if next_key is not None:
            headers |= {"cont-yn": "Y", "next-key": next_key}
        body = {"stk_cd": symbol, "base_dt": base.strftime("%Y%m%d"), "upd_stkpc_tp": "0"}
        try:
            reply = self._send(api_id, body, headers)
            rows = reply.data.get(LIST_KEYS[api_id])
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise CallFailed("MALFORMED", "일봉 목록이 없거나 형식이 잘못됨")
            if reply.data.get("stk_cd") not in (None, "", symbol):
                raise CallFailed("MALFORMED", "요청과 다른 종목의 응답")
        except CallFailed as error:
            self._failures = self._failures + 1 if error.kind in ("TIMEOUT", "NETWORK") else 0
            if self._failures >= MAX_FAILURES_IN_ROW:
                raise Stop(f"통신 실패 {MAX_FAILURES_IN_ROW}회 연속({error})") from None
            raise
        self._failures = 0
        return rows, reply


# ---------------------------------------------------------------- 일봉 해석


@dataclass(frozen=True)
class Bar:
    symbol: str
    day: date
    open: int
    high: int
    low: int
    close: int
    volume: int
    value_million: int
    queried_at: datetime
    api_id: str


def parse_day(row: dict) -> date:
    text = row.get("dt")
    if not isinstance(text, str) or re.fullmatch(r"[0-9]{8}", text) is None:
        raise CallFailed("MALFORMED", "날짜 형식이 잘못된 행이 있음")
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        raise CallFailed("MALFORMED", "없는 날짜의 행이 있음") from None


def _number(row: dict, key: str, *, signed: bool) -> int:
    """가격 앞의 부호는 등락 방향이므로 뗀다. 빈 값을 0으로 바꾸지 않는다."""
    text = row.get(key)
    if not isinstance(text, str) or re.fullmatch(r"[+-]?[0-9]+" if signed else r"[0-9]+", text) is None:
        raise ValueError(key)
    return int(text.lstrip("+-"))


def parse_bar(api_id: str, symbol: str, day: date, row: dict, queried_at: datetime) -> Bar:
    prices = [_number(row, k, signed=True) for k in ("open_pric", "high_pric", "low_pric", "cur_prc")]
    return Bar(
        symbol, day, *prices, _number(row, "trde_qty", signed=False),
        _number(row, "trde_prica", signed=False), queried_at, api_id,
    )


@dataclass
class Fetch:
    """종목 하나, API 하나의 결과."""

    symbol: str
    api_id: str
    state: str = "NOT_RUN"  # OK, EMPTY, UNSUPPORTED, ERROR, NOT_RUN
    note: str = ""
    queried_at: datetime | None = None
    pages: int = 0
    sample_days: list[date] = field(default_factory=list)  # 당일 제외, 최신순
    duplicates: int = 0
    bars: dict[date, Bar] = field(default_factory=dict)
    has_today: bool = False
    locked_rows: int = 0  # 표본 안에 있어 건수만 센 2025년 이전 행
    bad_rows: int = 0
    future_rows: int = 0


def fetch_symbol(client: Client, api_id: str, symbol: str, base: date) -> Fetch:
    result = Fetch(symbol, api_id)
    collected: list[tuple[date, dict, datetime]] = []
    next_key = None
    while result.pages < MAX_PAGES_PER_SYMBOL:
        rows, reply = client.daily_page(api_id, symbol, base, next_key)
        result.pages += 1
        result.queried_at = result.queried_at or reply.received_at
        collected += [(parse_day(row), row, reply.received_at) for row in rows]
        next_key = reply.next_key
        if next_key is None or len({d for d, _, _ in collected if d < base}) >= SAMPLE_DAYS:
            break
    if not collected:
        result.state = "EMPTY"
        return result

    result.state = "OK"
    result.sample_days = sorted({d for d, _, _ in collected if d < base}, reverse=True)[:SAMPLE_DAYS]
    result.future_rows = sum(d > base for d, _, _ in collected)
    wanted = {*result.sample_days, base}
    seen: set[date] = set()
    for day, row, received_at in collected:
        if day not in wanted:
            continue  # 표본 밖의 행은 날짜 외에는 읽지 않는다
        if day in seen:
            result.duplicates += 1
        if day <= LOCK_END:
            result.locked_rows += 1
        elif day not in seen:
            try:
                result.bars[day] = parse_bar(api_id, symbol, day, row, received_at)
            except ValueError:
                result.bad_rows += 1
        seen.add(day)
    result.has_today = base in seen
    return result


@dataclass
class History:
    """삼성전자의 과거 제공 범위. 날짜만 가진다."""

    state: str = "NOT_RUN"  # DONE, CAPPED, OVERLAP, ERROR, NOT_RUN
    note: str = ""
    pages: int = 0
    rows: int = 0
    first_page_rows: int = 0
    newest: date | None = None
    oldest: date | None = None


def fetch_history(client: Client, base: date, result: History) -> None:
    next_key = None
    try:
        while True:
            rows, reply = client.daily_page("ka11081", HISTORY_SYMBOL, base, next_key)
            days = [parse_day(row) for row in rows]  # 날짜 외의 값은 읽지 않는다
            result.pages += 1
            result.rows += len(days)
            if result.pages == 1:
                result.first_page_rows = len(days)
            if days:
                if result.oldest is not None and max(days) >= result.oldest:
                    result.state, result.note = "OVERLAP", "다음 쪽의 날짜가 앞쪽과 겹침"
                    return
                result.newest = result.newest or max(days)
                result.oldest = min(days)
            elif reply.next_key is not None:
                result.state, result.note = "ERROR", "빈 쪽인데 다음 쪽이 있다고 응답함"
                return
            next_key = reply.next_key
            if next_key is None:
                result.state = "DONE"
                return
    except BudgetExceeded as error:
        result.state, result.note = "CAPPED", str(error)
    except CallFailed as error:
        result.state, result.note = "ERROR", str(error)


# ---------------------------------------------------------------- 실행 순서


@dataclass
class Run:
    started_at: datetime
    fetches: dict[str, dict[str, Fetch]] = field(
        default_factory=lambda: {
            api: {s: Fetch(s, api) for s in TEST_SYMBOLS} for api in ("ka11081", "ka10081")
        }
    )
    history: History = field(default_factory=History)
    seconds: dict[str, float] = field(default_factory=dict)
    stop_reason: str | None = None
    calls: Counter = field(default_factory=Counter)
    revoke: tuple[str, str] = ("NOT RUN", "발급된 토큰이 없어 폐기할 것이 없음")

    @property
    def base(self) -> date:
        return self.started_at.date()

    def of(self, api_id: str, state: str = "OK") -> list[Fetch]:
        return [f for f in self.fetches[api_id].values() if f.state == state]


def collect(client: Client, run: Run, output: Output) -> None:
    for api_id in ("ka11081", "ka10081"):
        output.say(f"{api_id}: {len(TEST_SYMBOLS)}종목 조회 중")
        began = _monotonic()
        for symbol in TEST_SYMBOLS:
            try:
                run.fetches[api_id][symbol] = fetch_symbol(client, api_id, symbol, run.base)
            except CallFailed as error:
                state = "UNSUPPORTED" if error.kind == "UNSUPPORTED" else "ERROR"
                run.fetches[api_id][symbol] = Fetch(symbol, api_id, state, str(error))
                if state == "UNSUPPORTED":
                    break  # 같은 API를 더 불러도 결과가 같다
        run.seconds[api_id] = _monotonic() - began
    if run.of("ka11081"):
        output.say("ka11081: 삼성전자 과거 제공 범위 확인 중")
        began = _monotonic()
        try:
            fetch_history(client, run.base, run.history)
        finally:
            run.seconds["history"] = _monotonic() - began


# ---------------------------------------------------------------- 판정


def _failures(run: Run, api_id: str) -> str:
    notes = Counter(f.note or f.state for f in run.fetches[api_id].values() if f.state != "OK")
    return "; ".join(f"{note} {n}종목" for note, n in notes.items()) or "없음"


def judge(run: Run) -> list[tuple[str, str, str]]:
    """(항목, 판정, 근거). 자료를 얻지 못한 항목을 PASS로 적지 않는다."""
    total = len(TEST_SYMBOLS)
    main, other = run.of("ka11081"), run.of("ka10081")
    waiting = "BLOCKED" if run.stop_reason or run.calls else "NOT RUN"
    items = []

    # 1. 지원 여부
    unsupported, empty = run.of("ka11081", "UNSUPPORTED"), run.of("ka11081", "EMPTY")
    detail = f"정상 {len(main)}/{total}종목, 빈 응답 {len(empty)}종목, 그 밖: {_failures(run, 'ka11081')}"
    if unsupported:
        verdict = "FAIL"
        detail = "오류 8104(모의투자 미지원). " + detail
    elif main:
        verdict = "PASS"
    elif len(empty) == total:
        verdict, detail = "FAIL", "8104는 아니지만 모든 종목이 빈 응답. " + detail
    else:
        verdict = waiting
    items.append(("ka11081 모의투자 지원", verdict, detail))

    # 2. 누락과 중복. 공식 달력이 없어 다른 종목에 있는 날짜와 비교한다
    union = sorted({d for f in main for d in f.sample_days}, reverse=True)[:CHECK_DAYS]
    missing = {f.symbol: sum(d not in f.sample_days for d in union) for f in main}
    duplicated = {f.symbol: f.duplicates for f in main if f.duplicates}
    gaps = {s: n for s, n in missing.items() if n}
    detail = (
        f"비교한 날짜 {len(union)}개, 종목 {len(main)}/{total}개, 누락 {gaps or 0}, "
        f"중복(표본 전체) {duplicated or 0}. "
        "한계: 거래일 달력이 없어 모든 종목에서 함께 빠진 날과 잘못 들어온 휴장일은 찾지 못함"
    )
    if len(main) < 2:
        verdict = waiting
    elif gaps or duplicated or len(union) < CHECK_DAYS:
        verdict = "FAIL"
    else:
        verdict = "PASS" if len(main) == total else "BLOCKED"
    items.append((f"최근 {CHECK_DAYS}거래일 누락·중복", verdict, detail))

    # 3. 당일 행과 거래량 0인 행 (관찰)
    today = [f.bars[run.base] for f in main if run.base in f.bars]
    zero = [b for f in main for b in f.bars.values() if b.volume == 0 and b.day != run.base]
    shapes = Counter(
        "시·고·저·종 같음" if b.open == b.high == b.low == b.close
        else "시·고·저가 0" if b.open == b.high == b.low == 0
        else "그 밖"
        for b in zero + [b for b in today if b.volume == 0]
    )
    detail = (
        f"당일({run.base}) 행이 온 종목 {sum(f.has_today for f in main)}/{len(main)}, "
        f"그중 거래량 0은 {sum(b.volume == 0 for b in today)}. "
        f"과거 표본의 거래량 0 행 {len(zero)}건. 거래량 0 행의 가격 모양 {dict(shapes) or '해당 없음'}. "
        f"해석하지 못한 행 {sum(f.bad_rows for f in main)}건, 미래 날짜 행 {sum(f.future_rows for f in main)}건. "
        f"조회 시각 {_span(main)}. 조회한 시각의 관찰이며 다른 시간대에는 다를 수 있음"
    )
    items.append(("당일 행·거래량 0 행 관찰", "PASS" if main else waiting, detail))

    # 4. 두 일봉의 차이. 당일 행은 두 조회 사이에 값이 변하므로 뺀다
    diffs: dict[str, list[int]] = {k: [] for k in ("open", "high", "low", "close", "value_million")}
    compared = unmatched = pairs = 0
    for a in main:
        b = run.fetches["ka10081"][a.symbol]
        if b.state != "OK":
            continue
        pairs += 1
        days_a, days_b = set(a.bars) - {run.base}, set(b.bars) - {run.base}
        unmatched += len(days_a ^ days_b)
        for day in days_a & days_b:
            compared += 1
            for key, found in diffs.items():
                gap = abs(getattr(a.bars[day], key) - getattr(b.bars[day], key))
                if gap:
                    found.append(gap)
    names = dict(open="시가", high="고가", low="저가", close="종가", value_million="거래대금(백만원)")
    detail = (
        f"종목 {pairs}/{total}개, {compared}행 비교. "
        + ", ".join(f"{names[k]} 차이 {len(v)}행(최대 {max(v, default=0)})" for k, v in diffs.items())
        + f". 한쪽에만 있는 행 {unmatched}건. 당일 행 제외. PASS는 비교를 마쳤다는 뜻이며 값이 같다는 뜻이 아님"
    )
    if not compared:
        verdict = waiting
    else:
        verdict = "PASS" if pairs == total and not unmatched else "FAIL" if unmatched else "BLOCKED"
    if not other:
        detail = f"ka10081 자료 없음: {_failures(run, 'ka10081')}"
    items.append(("ka11081과 ka10081 비교", verdict, detail))

    # 5~6. 연속 조회와 과거 제공 시작일
    h = run.history
    pages = f"{h.pages}쪽, {h.rows}행, 첫 쪽 {h.first_page_rows}행"
    if h.state in ("NOT_RUN", "ERROR") and h.pages < 2:
        verdict = waiting
    elif h.state == "OVERLAP" or h.state == "ERROR":
        verdict = "FAIL"
    else:
        verdict = "PASS" if h.pages >= 2 else "NOT RUN"
    note = f". {h.note}" if h.note else ". 다음 쪽이 없어 연속 조회를 하지 못함" if h.state == "DONE" and h.pages == 1 else ""
    items.append(("연속 조회 동작", verdict, pages + note))
    span = f"{h.oldest} ~ {h.newest}" if h.oldest else "확인한 날짜 없음"
    if h.state == "DONE" and h.oldest:
        verdict, detail = "PASS", f"제공 범위 {span}"
    else:
        verdict, detail = waiting, f"끝까지 확인하지 못함. 확인한 범위 {span}. {h.note}"
    items.append(("삼성전자 과거 제공 시작일", verdict, detail + ". 날짜만 기록하고 가격은 읽지 않음"))

    # 7. 소요 시간
    done = {k: round(v, 1) for k, v in run.seconds.items()}
    complete = len(main) == total and len(other) == total
    detail = f"초 단위 {done or '측정 없음'}. 호출 {dict(run.calls)}, 합계 {sum(run.calls.values())}/{MAX_CALLS}회"
    items.append(("전체 소요 시간", "PASS" if complete else waiting, detail))

    items.append(("KRX 공식 자료와 0원 대조", "NOT RUN", "KRX 자료가 없음"))
    items.append(("토큰 폐기", *run.revoke))
    return items


def _span(fetches: list[Fetch]) -> str:
    times = [f.queried_at for f in fetches if f.queried_at]
    return f"{min(times):%H:%M:%S}~{max(times):%H:%M:%S} KST" if times else "없음"


def save(run: Run, folder: Path, output: Output) -> list[tuple[str, str, str]]:
    bars = [b for by_symbol in run.fetches.values() for f in by_symbol.values() for b in f.bars.values()]
    if any(b.day <= LOCK_END for b in bars):
        raise Stop("잠긴 기간의 가격이 섞여 저장하지 않음")
    with open(folder / "bars.csv", "x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(
            ["symbol", "trading_date", "open", "high", "low", "close", "volume",
             "value_million_krw", "queried_at", "api_id"]
        )
        for b in sorted(bars, key=lambda b: (b.api_id, b.symbol, b.day)):
            writer.writerow(
                [b.symbol, b.day.isoformat(), b.open, b.high, b.low, b.close, b.volume,
                 b.value_million, b.queried_at.isoformat(timespec="seconds"), b.api_id]
            )

    items = judge(run)
    locked = {api: sum(f.locked_rows for f in fs.values()) for api, fs in run.fetches.items()}
    lines = [
        "# 키움 모의투자 일봉 조회 시험 결과",
        "",
        f"- 시작: {run.started_at.isoformat(timespec='seconds')}",
        f"- 서버: {HOST} (모의투자)",
        f"- 끝난 방식: {run.stop_reason or '정상 종료'}",
        f"- 저장한 행: {len(bars)}",
        f"- 가격을 읽지 않고 건수만 센 2025년 이전 행(표본 {SAMPLE_DAYS}거래일 안): {locked}",
        "- 대상 종목은 시험용이며 전략 종목군이 아니다. 투자 성과를 뜻하지 않는다.",
        "- 가격은 원주가(upd_stkpc_tp=0)로 요청했다. ka11081 명세는 0의 뜻을 따로 적지 않는다.",
        "",
        "| 항목 | 판정 | 근거 |",
        "|---|---|---|",
        *(f"| {name} | {verdict} | {detail} |" for name, verdict, detail in items),
        "",
        "## 대상 종목",
        "",
        ", ".join(f"{code} {name}" for code, name in TEST_SYMBOLS.items()),
        "",
    ]
    with open(folder / "summary.md", "x", encoding="utf-8") as file:
        file.write(output.clean("\n".join(lines)))
    return items


# ---------------------------------------------------------------- 시작


@cache
def _libraries():
    """클립보드에 필요한 Windows 함수. 시험에서는 가짜로 바꾼다."""
    if sys.platform != "win32":
        raise Stop("Windows 클립보드를 쓸 수 없는 환경이라 멈춤")
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    for function in (kernel32.GlobalLock, kernel32.GlobalUnlock, kernel32.GlobalSize):
        function.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalSize.restype = ctypes.c_size_t
    return user32, kernel32


@contextmanager
def _open_clipboard():
    """클립보드를 잠깐 연다. 다른 프로그램이 쓰는 중이면 0.5초까지만 기다린다."""
    user32, kernel32 = _libraries()
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        _sleep(0.05)
    else:
        raise Stop("클립보드를 열 수 없어 멈춤")
    try:
        yield user32, kernel32
    finally:
        user32.CloseClipboard()


def _clipboard_text(user32, kernel32) -> str | None:
    """열려 있는 클립보드의 글자. 글자가 아니면 None."""
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    pointer = kernel32.GlobalLock(handle) if handle else None
    if not pointer:
        raise Stop("클립보드를 읽을 수 없어 멈춤")
    try:
        text = ctypes.wstring_at(pointer, kernel32.GlobalSize(handle) // 2)
    finally:
        kernel32.GlobalUnlock(handle)
    return text.split("\0", 1)[0]


def read_clipboard() -> tuple[str | None, str]:
    """(글자, 읽지 못한 이유)"""
    with _open_clipboard() as (user32, kernel32):
        if not user32.CountClipboardFormats():
            return None, "클립보드가 비어 있음"
        text = _clipboard_text(user32, kernel32)
        return text, "" if text is not None else "클립보드 내용이 글자가 아님"


def clear_clipboard_if(expected: str) -> str:
    """내용이 그대로일 때만 비운다. 비교와 비우기 사이에는 다른 프로그램이 끼어들 수 없다."""
    try:
        with _open_clipboard() as (user32, kernel32):
            if _clipboard_text(user32, kernel32) != expected:
                return "CHANGED"
            return "CLEARED" if user32.EmptyClipboard() else "FAILED"
    except Stop:
        return "FAILED"


def wait_for_enter() -> None:
    """Enter를 기다린다. 그동안 들어온 글자는 표시하지 않고 버린다."""
    import msvcrt  # Windows에만 있다. _libraries가 먼저 환경을 확인한다

    def discard_one() -> bool:
        key = msvcrt.getwch()
        if key in "\x00\xe0":  # 방향키 등은 두 글자로 들어온다
            msvcrt.getwch()
            return False
        if key == "\x03":
            raise KeyboardInterrupt
        return key in "\r\n"

    while msvcrt.kbhit():  # 안내가 나오기 전에 입력된 글자
        discard_one()
    while not discard_one():
        pass
    while msvcrt.kbhit():  # 붙여넣은 나머지가 종료 뒤 셸로 넘어가지 않게 한다
        discard_one()


def _describe(value: str) -> str:
    """값을 드러내지 않고 형식만 설명한다."""
    control = sum(unicodedata.category(c) == "Cc" for c in value)
    space = sum(c.isspace() and unicodedata.category(c) != "Cc" for c in value)
    foreign = sum(ord(c) > 127 for c in value)
    return f"글자 수 {len(value)}, 제어문자 {control}, 공백 {space}, ASCII가 아닌 글자 {foreign}"


def read_secret(label: str, button: str, output: Output, other: str | None = None) -> str:
    """클립보드에서 키 하나를 받는다. 다른 입력 방식으로 바꾸지 않는다."""
    if not sys.stdin.isatty():
        raise Stop("터미널에서 직접 실행해야 합니다")
    _libraries()
    for attempt in range(1, MAX_KEY_TRIES + 1):
        output.say(
            f"[{label} {attempt}/{MAX_KEY_TRIES}] 웹에서 {button}의 복사를 누른 뒤 이 창에서 Enter를 누르세요."
        )
        wait_for_enter()
        text, problem = read_clipboard()
        if text is not None:
            cleared = clear_clipboard_if(text)
            value = text.strip()
            if len(value) < 8 or not _is_header_safe(value):
                problem = f"형식이 잘못됨({_describe(value)})"
            elif value == other:
                problem = "앱키와 같은 값임"
            if cleared == "CLEARED":
                output.say("  클립보드를 비웠습니다.")
            elif cleared == "CHANGED":
                output.say("  클립보드 내용이 그사이 바뀌어 비우지 않았습니다.")
            else:
                output.say("  클립보드를 비우지 못했습니다. 다른 글자를 복사해 직접 지우세요.")
            if not problem:
                output.protect(value)
                output.say(f"  {label}를 받았습니다.")
                return value
        output.say(f"  {label}를 받지 못함: {problem}. 값은 표시하지 않습니다.")
    raise Stop(f"{label}를 {MAX_KEY_TRIES}회 안에 받지 못해 접속하지 않음")


def main(argv: list[str]) -> int:
    output = Output()
    if argv:
        output.say("인자를 받지 않습니다. 키를 인자로 넣었다면 터미널 기록에서 지우세요.")
        return 2
    run = Run(_now())
    folder = OUT_ROOT / f"{run.started_at:%Y%m%d-%H%M%S}"
    try:
        folder.mkdir(parents=True, exist_ok=False)
    except OSError as error:
        output.say(f"결과 폴더를 만들지 못해 시작하지 않음({type(error).__name__})")
        return 1

    client, exit_code = None, 0
    try:
        output.say(f"모의투자 전용: {HOST}. 일봉만 조회합니다. 중단은 Ctrl+C입니다.")
        output.say("키는 Windows 클립보드 기록(Win+V)에 남을 수 있습니다. 끝난 뒤 기록에서도 지우세요.")
        appkey = read_secret("앱키", "App Key", output)
        client = Client(appkey, read_secret("시크릿키", "App Secret", output, appkey), output)
        client.issue_token()
        collect(client, run, output)
    except KeyboardInterrupt:
        run.stop_reason, exit_code = "사용자 중단", 130
    except (Stop, CallFailed) as error:
        run.stop_reason, exit_code = str(error), 1
    except Exception as error:  # 원문과 호출 기록을 출력하지 않는다
        run.stop_reason, exit_code = f"내부 오류({type(error).__name__})", 1

    # 폐기와 저장을 마칠 때까지 Ctrl+C를 받지 않는다
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        if client is not None:
            run.revoke = client.revoke_token()
            run.calls = client.calls
        output.say(f"끝난 방식: {run.stop_reason or '정상 종료'}")
        output.say(f"토큰 폐기: {run.revoke[0]} - {run.revoke[1]}")
        try:
            for name, verdict, _ in save(run, folder, output):
                output.say(f"  {verdict:8} {name}")
            output.say(f"요약 파일: {folder / 'summary.md'}")
        except Exception as error:
            output.say(f"결과 저장 실패({type(error).__name__})")
            exit_code = exit_code or 1
        if run.revoke[0] in ("FAIL", "BLOCKED"):
            exit_code = exit_code or 1
    finally:
        signal.signal(signal.SIGINT, previous)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
