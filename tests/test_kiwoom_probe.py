"""일봉 조회 시험 프로그램의 시험. 네트워크를 쓰지 않으며 모든 응답은 DEMO 가짜 응답이다."""

import csv
import ctypes
import json
import socket
import ssl
import types
from datetime import date, datetime, timedelta

import kiwoom_probe as probe
import pytest

APPKEY = "DEMO-APPKEY-0123456789"
SECRET = "DEMO-SECRET-0123456789"
TOKEN = "DEMO-TOKEN-0123456789"
NOW = datetime(2026, 12, 28, 18, 0, tzinfo=probe.KST)
OK = {"return_code": 0, "return_msg": "정상"}
REAL_LIBRARIES = probe._libraries.__wrapped__  # 다른 운영체제를 거부하는지만 확인한다


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Server:
    """가짜 서버. handle(요청)이 (상태, 본문, 헤더)를 돌려주거나 예외를 낸다."""

    def __init__(self, clock):
        self.clock = clock
        self.requests = []
        self.overrides = {}  # API ID -> 함수
        self.pages = [weekdays(date(2026, 12, 28), 100)]  # 쪽마다 날짜 목록

    def handle(self, request):
        api = request["api"]
        if api in self.overrides:
            return self.overrides[api](request)
        if api == "au10001":
            return 200, OK | {"token": TOKEN, "token_type": "bearer"}, {}
        if api == "au10002":
            return 200, OK, {}
        page = int(request["headers"].get("next-key", "0"))
        body = OK | {
            "stk_cd": request["body"]["stk_cd"],
            probe.LIST_KEYS[api]: [row(d) for d in self.pages[page]],
        }
        more = page + 1 < len(self.pages)
        return 200, body, {"cont-yn": "Y", "next-key": str(page + 1)} if more else {"cont-yn": "N"}

    def of(self, api):
        return [r for r in self.requests if r["api"] == api]


class Windows:
    """가짜 user32, kernel32, msvcrt. 실제 클립보드에 닿지 않는다.

    copies: Enter를 누를 때마다 클립보드에 들어갈 내용. None은 비어 있음, bytes는 글자가 아님.
    """

    def __init__(self, copies):
        self.copies = list(copies)
        self.content = None
        self.opened = False
        self.reads = self.enters = self.opens = 0
        self.can_open = lambda count: True
        self.can_lock = self.can_empty = True
        self.after_close = lambda: None
        self.typed = []

    # user32
    def OpenClipboard(self, owner):
        assert not self.opened
        self.opens += 1
        self.opened = self.can_open(self.opens)
        return self.opened

    def CloseClipboard(self):
        assert self.opened
        self.opened = False
        self.after_close()

    def CountClipboardFormats(self):
        assert self.opened
        return self.content is not None

    def IsClipboardFormatAvailable(self, kind):
        return kind == 13 and isinstance(self.content, str)

    def GetClipboardData(self, kind):
        assert self.opened
        self.reads += 1
        self.buffer = ctypes.create_unicode_buffer(self.content + "\0남은 메모리")
        return 1

    def EmptyClipboard(self):
        assert self.opened
        if self.can_empty:
            self.content = None
        return self.can_empty

    # kernel32
    def GlobalLock(self, handle):
        return ctypes.addressof(self.buffer) if self.can_lock else None

    def GlobalSize(self, handle):
        return ctypes.sizeof(self.buffer)

    def GlobalUnlock(self, handle):
        return 0

    # msvcrt
    def kbhit(self):
        return bool(self.typed)

    def getwch(self):
        if self.typed:
            return self.typed.pop(0)
        self.enters += 1
        copied = self.copies.pop(0)
        if copied is KeyboardInterrupt:
            return "\x03"
        self.content = copied
        return "\r"


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    """모든 시험에서 실제 클립보드와 키보드를 막는다."""
    fake = Windows([APPKEY, SECRET])
    monkeypatch.setattr(probe, "_libraries", lambda: (fake, fake))
    monkeypatch.setitem(
        probe.sys.modules, "msvcrt", types.SimpleNamespace(kbhit=fake.kbhit, getwch=fake.getwch)
    )
    return fake


def weekdays(last, count, skip=()):
    days, day = [], last
    while len(days) < count:
        if day.weekday() < 5 and day not in skip:
            days.append(day)
        day -= timedelta(days=1)
    return days


def row(day, **changes):
    return {
        "dt": day.strftime("%Y%m%d"), "open_pric": "+100", "high_pric": "+110", "low_pric": "-90",
        "cur_prc": "-105", "trde_qty": "10", "trde_prica": "7",
    } | changes


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("시험이 네트워크에 접속하려 함")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def server(monkeypatch, tmp_path):
    clock = Clock()
    fake = Server(clock)

    class Response:
        def __init__(self, status, body, headers):
            self.status = status
            self._raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self._headers = headers

        def read(self, limit):
            return self._raw[:limit]

        def getheader(self, name):
            return self._headers.get(name)

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
            self.target = (host, port, timeout)

        def request(self, method, path, body, headers):
            data = json.loads(body)
            by_path = {"/oauth2/token": "au10001", "/oauth2/revoke": "au10002"}
            self.sent = {
                "api": by_path.get(path) or headers["api-id"], "host": self.target[0],
                "port": self.target[1], "path": path, "body": data, "headers": headers,
                "at": clock.now,
            }
            fake.requests.append(self.sent)

        def getresponse(self):
            clock.now += 0.2
            return Response(*fake.handle(self.sent))

        def close(self):
            pass

    monkeypatch.setattr(probe.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(probe, "_monotonic", clock.monotonic)
    monkeypatch.setattr(probe, "_sleep", clock.sleep)
    monkeypatch.setattr(probe, "_now", lambda: NOW)
    monkeypatch.setattr(probe, "OUT_ROOT", tmp_path / "out")
    monkeypatch.setattr(probe.sys.stdin, "isatty", lambda: True, raising=False)
    return fake


def run_probe(capsys):
    """실행 결과. 모든 시험에서 비밀값 노출을 함께 검사한다."""
    code = probe.main([])
    printed = capsys.readouterr()
    screen = printed.out + printed.err
    files = {p.name: p.read_text("utf-8") for p in probe.OUT_ROOT.rglob("*") if p.is_file()}
    for text in (screen, *files.values()):
        for secret in (APPKEY, SECRET, TOKEN, "Bearer", "SERVER-RAW"):
            assert secret not in text
    summary = {
        cells[1]: (cells[2], cells[3])
        for line in files["summary.md"].splitlines()
        if len(cells := [c.strip() for c in line.split("|")]) == 5
    }
    return code, screen, files, summary


def client():
    result = probe.Client(APPKEY, SECRET, probe.Output())
    result._token = TOKEN
    return result


def failing(status=200, code=None, msg="SERVER-RAW", body=None):
    return lambda request: (status, body or {"return_code": code, "return_msg": msg}, {})


def raising(error):
    def handler(request):
        raise error

    return handler


# ---- 안전 조건 1: 주소


def test_other_host_or_path_is_refused_before_connecting(server):
    for host in ("api.kiwoom.com", "mockapi.kiwoom.com.example", "localhost"):
        with pytest.raises(probe.Stop, match="허용되지 않은 주소"):
            probe._post(host, "/oauth2/token", {}, b"{}")
    with pytest.raises(probe.Stop, match="허용되지 않은 주소"):
        probe._post(probe.HOST, "/api/dostk/ordr", {}, b"{}")
    assert server.requests == []


def test_environment_and_arguments_cannot_change_the_host(server, monkeypatch, capsys):
    for name in ("HTTPS_PROXY", "ALL_PROXY", "KIWOOM_HOST", "KIWOOM_BASE_URL"):
        monkeypatch.setenv(name, "https://api.kiwoom.com")
    run_probe(capsys)
    assert {(r["host"], r["port"]) for r in server.requests} == {("mockapi.kiwoom.com", 443)}
    sent = len(server.requests)
    assert probe.main(["--host=api.kiwoom.com"]) == 2
    assert "api.kiwoom.com" not in capsys.readouterr().out
    assert len(server.requests) == sent


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_is_not_followed(server, capsys, status):
    server.overrides["ka11081"] = lambda r: (status, OK, {"location": "https://api.kiwoom.com/"})
    code, screen, _, _ = run_probe(capsys)
    assert code == 1 and "다른 주소" in screen
    assert [r["api"] for r in server.requests] == ["au10001", "ka11081", "au10002"]


def test_certificate_is_verified_and_failure_stops(server, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
    context = probe._tls_context.__wrapped__()  # 저장된 값 대신 새로 만든다
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    assert context.keylog_filename is None
    server.overrides["ka11081"] = raising(ssl.SSLCertVerificationError("SERVER-RAW"))
    code, screen, _, _ = run_probe(capsys)
    assert code == 1 and "인증서 검증 실패" in screen
    assert len(server.of("ka11081")) == 1


# ---- 안전 조건 2: API ID


def test_only_four_apis_are_allowed(server):
    assert set(probe.API_PATHS) == {"au10001", "au10002", "ka11081", "ka10081"}
    for api in ("kt10000", "kt10001", "kt10003", "kt00018", "ka00001", "ka10080", ""):
        with pytest.raises(probe.Stop, match="허용되지 않은 API"):
            client()._send(api, {})
        with pytest.raises(probe.Stop):
            client().daily_page(api, "005930", NOW.date())
    assert server.requests == []


# ---- 안전 조건 3: 클립보드 입력


def stopped_before_connecting(server, capsys):
    code, screen, _, summary = run_probe(capsys)
    assert code == 1 and server.requests == []
    assert summary["토큰 폐기"][0] == "NOT RUN"
    return screen


def test_keys_come_only_from_the_clipboard(server, windows, monkeypatch, capsys):
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda f, mode="r", **k: opened.append(mode) or real_open(f, mode, **k))
    monkeypatch.setenv("KIWOOM_APPKEY", "ENV-VALUE-SHOULD-NOT-BE-USED")
    _, screen, _, _ = run_probe(capsys)
    assert server.of("au10001")[0]["body"] == {
        "grant_type": "client_credentials", "appkey": APPKEY, "secretkey": SECRET
    }
    assert opened and set(opened) == {"x"}  # 새 파일 쓰기만 하고 읽지 않는다
    assert windows.enters == 2 and windows.content is None
    assert windows.reads == 4  # 키마다 읽기 1회, 비우기 전 비교 1회
    assert "Win+V" in screen and screen.count("클립보드를 비웠습니다") == 2


def test_surrounding_space_and_newlines_are_removed(server, windows, capsys):
    windows.copies = [f"  {APPKEY}\r\n", f"\t{SECRET}\u00a0\n"]
    code, _, _, _ = run_probe(capsys)
    body = server.of("au10001")[0]["body"]
    assert code == 0 and (body["appkey"], body["secretkey"]) == (APPKEY, SECRET)
    assert windows.content is None


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (None, "클립보드가 비어 있음"),
        (b"image", "클립보드 내용이 글자가 아님"),
        ("", "글자 수 0, 제어문자 0, 공백 0, ASCII가 아닌 글자 0"),
        ("\x16", "글자 수 1, 제어문자 1, 공백 0, ASCII가 아닌 글자 0"),
        ("WRONG12", "글자 수 7, 제어문자 0, 공백 0, ASCII가 아닌 글자 0"),
        ("WRONG\x16VALUE\nX", "글자 수 13, 제어문자 2, 공백 0, ASCII가 아닌 글자 0"),
        ("WRONG VALUE X", "글자 수 13, 제어문자 0, 공백 2, ASCII가 아닌 글자 0"),
        ("WRONG값VALUE키", "글자 수 12, 제어문자 0, 공백 0, ASCII가 아닌 글자 2"),
    ],
)
def test_bad_clipboard_is_explained_and_stops_after_three_tries(server, windows, capsys, bad, reason):
    windows.copies = [bad] * 4
    screen = stopped_before_connecting(server, capsys)
    assert windows.enters == 3 and screen.count(reason) == 3
    assert "3회 안에 받지 못해" in screen and "WRONG" not in screen


def test_each_key_has_its_own_three_tries(server, windows, capsys):
    windows.copies = ["WRONG", None, APPKEY, "WRONG", None, SECRET]
    code, screen, _, _ = run_probe(capsys)
    assert code == 0 and windows.enters == 6 and "WRONG" not in screen


def test_length_is_not_fixed(server, windows, capsys):
    windows.copies = ["DEMO-APP", "DEMO-SECRET-" + "x" * 80]
    code = probe.main([])
    screen = capsys.readouterr().out
    assert code == 0 and "DEMO-APP" not in screen and "DEMO-SECRET" not in screen


def test_same_value_for_both_keys_is_refused(server, windows, capsys):
    windows.copies = [APPKEY, f"{APPKEY}\n", SECRET]
    code, screen, _, _ = run_probe(capsys)
    assert code == 0 and "앱키와 같은 값임" in screen
    assert server.of("au10001")[0]["body"]["secretkey"] == SECRET


def test_same_value_three_times_stops(server, windows, capsys):
    windows.copies = [APPKEY] * 4
    assert "시크릿키를 3회 안에" in stopped_before_connecting(server, capsys)


@pytest.mark.parametrize("broken", ["open", "lock"])
def test_unreadable_clipboard_stops_without_another_input_method(server, windows, capsys, broken):
    if broken == "open":
        windows.can_open = lambda count: False
    else:
        windows.can_lock = False
    screen = stopped_before_connecting(server, capsys)
    assert "수 없어 멈춤" in screen and windows.enters == 1
    assert not windows.opened


def test_clipboard_in_use_for_a_moment_is_waited_for(server, windows, capsys):
    windows.can_open = lambda count: count > 3
    code, _, _, _ = run_probe(capsys)
    assert code == 0


def read_one(capsys):
    """앱키 하나만 받는다. 화면 내용을 돌려준다."""
    assert probe.read_secret("앱키", "App Key", probe.Output()) == APPKEY
    screen = capsys.readouterr().out
    assert APPKEY not in screen
    return screen


@pytest.mark.parametrize("broken", ["empty", "reopen"])
def test_failure_to_clear_is_told_and_does_not_stop(windows, capsys, server, broken):
    if broken == "empty":
        windows.can_empty = False
    else:
        windows.can_open = lambda count: windows.reads == 0  # 읽은 뒤에는 다시 열리지 않음
    screen = read_one(capsys)
    assert "직접 지우세요" in screen and "비웠습니다" not in screen


def test_changed_clipboard_is_not_cleared(server, windows, capsys):
    def replace():
        if windows.content == APPKEY:
            windows.content = "OTHER-CONTENT"

    windows.after_close = replace
    screen = read_one(capsys)
    assert windows.content == "OTHER-CONTENT"
    assert "바뀌어 비우지 않았습니다" in screen and "OTHER-CONTENT" not in screen


def test_typed_characters_are_discarded_and_never_shown(server, windows, capsys):
    windows.typed = [*"TYPED-BEFORE", "\r", "\xe0", "\r"]  # 안내 전에 들어온 글자와 방향키
    code, screen, _, _ = run_probe(capsys)
    assert code == 0 and "TYPED" not in screen
    assert windows.typed == [] and windows.enters == 2
    assert "받지 못함" not in screen  # 미리 친 Enter를 입력 완료로 보지 않는다


def test_leftover_paste_is_discarded_after_enter(windows, monkeypatch):
    keys = [*"PASTED", "\r", *"LEFT", "\n"]  # 여러 줄을 붙여넣은 경우
    ready = iter([False])  # 안내 전에는 입력이 없음
    monkeypatch.setitem(
        probe.sys.modules, "msvcrt",
        types.SimpleNamespace(kbhit=lambda: next(ready, bool(keys)), getwch=lambda: keys.pop(0)),
    )
    probe.wait_for_enter()
    assert keys == []


@pytest.mark.parametrize("copies", [[KeyboardInterrupt], [APPKEY, KeyboardInterrupt]])
def test_ctrl_c_while_waiting_never_connects(server, windows, capsys, copies):
    windows.copies = copies
    code, screen, _, summary = run_probe(capsys)
    assert code == 130 and "사용자 중단" in screen
    assert server.requests == [] and summary["토큰 폐기"][0] == "NOT RUN"


def test_refuses_without_a_terminal_or_windows(server, windows, monkeypatch, capsys):
    monkeypatch.setattr(probe.sys.stdin, "isatty", lambda: False, raising=False)
    assert "터미널에서" in stopped_before_connecting(server, capsys)
    assert windows.opens == 0


def test_other_platforms_are_refused(monkeypatch):
    monkeypatch.setattr(probe.sys, "platform", "linux")
    with pytest.raises(probe.Stop, match="쓸 수 없는 환경"):
        REAL_LIBRARIES()


# ---- 안전 조건 4: 노출 (run_probe가 모든 시험에서 함께 검사한다)


def test_secret_echoed_by_the_server_is_not_shown(server, capsys):
    echo = f"SERVER-RAW {APPKEY} {SECRET} {TOKEN}"
    server.overrides["ka11081"] = failing(code=3, msg=echo)
    server.overrides["ka10081"] = raising(RuntimeError(f"Invalid header value 'Bearer {TOKEN}'"))
    server.overrides["au10002"] = failing(500, 3, echo)
    run_probe(capsys)


def test_unexpected_internal_error_shows_only_its_type(server, monkeypatch, capsys):
    def broken(*args):
        raise RuntimeError(f"SERVER-RAW {TOKEN}")

    monkeypatch.setattr(probe, "fetch_symbol", broken)
    code, screen, _, _ = run_probe(capsys)
    assert code == 1 and "내부 오류(RuntimeError)" in screen and "Traceback" not in screen
    assert len(server.of("au10002")) == 1


def test_output_replaces_secrets_as_a_last_resort():
    output = probe.Output()
    output.protect(TOKEN)
    assert output.clean(f"a {TOKEN} b") == "a [삭제됨] b"


# ---- 안전 조건 5: 간격, 상한, 즉시 중지


def test_same_api_waits_at_least_1_1_seconds(server, capsys):
    server.pages = [weekdays(date(2026, 12, 28), 100), weekdays(date(2026, 6, 1), 50)]
    run_probe(capsys)
    for api in ("ka11081", "ka10081"):
        times = [r["at"] for r in server.of(api)]
        assert len(times) >= 20
        # 응답이 온 뒤(0.2초)부터 1.1초를 센다
        assert min(b - a for a, b in zip(times, times[1:])) >= 1.3 - 1e-6


def test_total_calls_never_exceed_the_cap_and_token_is_still_revoked(server, capsys):
    server.pages = [weekdays(date(2026, 12, 28) - timedelta(days=140 * i), 100) for i in range(200)]
    code, _, _, summary = run_probe(capsys)
    assert len(server.requests) == probe.MAX_CALLS
    assert server.requests[-1]["api"] == "au10002"
    verdict, detail = summary["삼성전자 과거 제공 시작일"]
    assert verdict == "BLOCKED" and "호출 상한" in detail and "~ 2026-12-28" in detail
    assert summary["연속 조회 동작"][0] == "PASS"
    assert summary["토큰 폐기"][0] == "PASS" and code == 0


@pytest.mark.parametrize(
    ("handler", "text"),
    [
        (failing(code=3, msg="SERVER-RAW[8005:SERVER-RAW]"), "오류 8005"),
        (failing(code="8031"), "오류 8031"),
        (failing(401, 3), "코드 미상, HTTP 401"),
        (failing(code=5, msg="SERVER-RAW[1700:SERVER-RAW]"), "오류 1700"),
        (failing(429, body=b"<html>SERVER-RAW"), "코드 미상, HTTP 429"),
    ],
)
def test_auth_or_rate_error_stops_at_once_and_revokes(server, capsys, handler, text):
    server.overrides["ka11081"] = handler
    code, screen, _, summary = run_probe(capsys)
    assert code == 1 and text in screen
    assert [r["api"] for r in server.requests] == ["au10001", "ka11081", "au10002"]
    assert summary["ka11081 모의투자 지원"][0] == "BLOCKED"


def test_rejected_key_stops_without_revoke(server, capsys):
    server.overrides["au10001"] = failing(code=3, msg="SERVER-RAW[8001:SERVER-RAW]")
    code, screen, _, summary = run_probe(capsys)
    assert code == 1 and "오류 8001" in screen
    assert [r["api"] for r in server.requests] == ["au10001"]
    assert summary["토큰 폐기"][0] == "NOT RUN"


def test_timeout_is_not_retried_and_three_in_a_row_stop(server, capsys):
    server.overrides["ka11081"] = raising(TimeoutError("SERVER-RAW"))
    code, screen, _, summary = run_probe(capsys)
    assert code == 1 and "통신 실패 3회 연속" in screen
    symbols = [r["body"]["stk_cd"] for r in server.of("ka11081")]
    assert len(symbols) == len(set(symbols)) == 3
    assert summary["토큰 폐기"][0] == "PASS"


# ---- 안전 조건 6: 폐기


@pytest.mark.parametrize("api", ["ka11081", "ka10081"])
def test_ctrl_c_revokes_and_saves(server, capsys, api):
    server.overrides[api] = raising(KeyboardInterrupt())
    code, screen, _, summary = run_probe(capsys)
    assert code == 130 and "사용자 중단" in screen and "토큰 폐기: PASS" in screen
    assert server.requests[-1]["api"] == "au10002"
    assert server.of("au10002")[0]["body"]["token"] == TOKEN
    assert summary["전체 소요 시간"][0] == "BLOCKED"


def test_ctrl_c_is_ignored_while_revoking(server, capsys):
    before = probe.signal.getsignal(probe.signal.SIGINT)
    seen = []

    def handler(request):
        seen.append(probe.signal.getsignal(probe.signal.SIGINT))
        return 200, OK, {}

    server.overrides["au10002"] = handler
    run_probe(capsys)
    assert seen == [probe.signal.SIG_IGN]
    assert probe.signal.getsignal(probe.signal.SIGINT) is before


@pytest.mark.parametrize("handler", [failing(code=3, msg="[8015:SERVER-RAW]"), raising(TimeoutError())])
def test_failed_revoke_is_reported(server, capsys, handler):
    server.overrides["au10002"] = handler
    code, screen, _, summary = run_probe(capsys)
    assert code == 1 and "토큰 폐기: FAIL" in screen
    assert summary["토큰 폐기"][0] == "FAIL"


@pytest.mark.parametrize("error", [TimeoutError(), KeyboardInterrupt()])
def test_lost_token_response_is_reported_as_unknown(server, capsys, error):
    server.overrides["au10001"] = raising(error)
    code, _, _, summary = run_probe(capsys)
    assert code != 0 and summary["토큰 폐기"][0] == "BLOCKED"


def test_malformed_token_is_still_revoked(server, capsys):
    server.overrides["au10001"] = lambda r: (200, OK | {"token": "DEMO bad\ntoken"}, {})
    code, screen, _, _ = run_probe(capsys)
    assert code == 1 and "토큰 형식" in screen and "bad" not in screen
    assert [r["api"] for r in server.requests] == ["au10001", "au10002"]


# ---- 응답 처리와 판정


def test_normal_run(server, capsys):
    code, _, files, summary = run_probe(capsys)
    assert code == 0
    assert {k: v[0] for k, v in summary.items() if k != "항목" and not k.startswith("---")} == {
        "ka11081 모의투자 지원": "PASS", "최근 21거래일 누락·중복": "PASS",
        "당일 행·거래량 0 행 관찰": "PASS", "ka11081과 ka10081 비교": "PASS",
        "연속 조회 동작": "NOT RUN", "삼성전자 과거 제공 시작일": "PASS",
        "전체 소요 시간": "PASS", "KRX 공식 자료와 0원 대조": "NOT RUN", "토큰 폐기": "PASS",
    }
    rows = list(csv.DictReader(files["bars.csv"].splitlines()))
    assert len(rows) == 2 * 20 * 61  # 당일 1행 + 이전 60거래일
    assert rows[-1] == {
        "symbol": "105560", "trading_date": "2026-12-28", "open": "100", "high": "110", "low": "90",
        "close": "105", "volume": "10", "value_million_krw": "7",
        "queried_at": "2026-12-28T18:00:00+09:00", "api_id": "ka11081",
    }
    request = server.of("ka11081")[0]
    assert request["body"] == {"stk_cd": "005930", "base_dt": "20261228", "upd_stkpc_tp": "0"}
    assert request["headers"]["authorization"] == f"Bearer {TOKEN}"


def test_existing_result_is_not_overwritten(server, capsys):
    run_probe(capsys)
    sent = len(server.requests)
    assert probe.main([]) == 1
    assert "시작하지 않음" in capsys.readouterr().out
    assert len(server.requests) == sent


def test_continuation_sends_the_key_and_records_the_oldest_date(server, capsys):
    server.pages = [weekdays(date(2026, 12, 28), 40), weekdays(date(2026, 10, 30), 40)]
    _, files_screen, files, summary = run_probe(capsys)
    second = server.of("ka11081")[1]["headers"]
    assert (second["cont-yn"], second["next-key"]) == ("Y", "1")
    assert summary["연속 조회 동작"][0] == "PASS"
    oldest = min(server.pages[1])
    assert summary["삼성전자 과거 제공 시작일"] == (
        "PASS", f"제공 범위 {oldest} ~ 2026-12-28. 날짜만 기록하고 가격은 읽지 않음"
    )
    assert len(list(csv.DictReader(files["bars.csv"].splitlines()))) == 2 * 20 * 61


def test_overlapping_pages_fail(server, capsys):
    server.pages = [weekdays(date(2026, 12, 28), 70), weekdays(date(2026, 12, 28), 70)]
    _, _, _, summary = run_probe(capsys)
    assert summary["연속 조회 동작"][0] == "FAIL"
    assert summary["삼성전자 과거 제공 시작일"][0] == "BLOCKED"


def test_8104_and_empty_are_distinguished(server, capsys):
    server.overrides["ka11081"] = failing(code=20, msg="SERVER-RAW[8104:SERVER-RAW]")
    _, _, _, summary = run_probe(capsys)
    verdict, detail = summary["ka11081 모의투자 지원"]
    assert verdict == "FAIL" and detail.startswith("오류 8104")
    assert len(server.of("ka11081")) == 1 and len(server.of("ka10081")) == 20


def test_empty_response_everywhere(server, capsys):
    server.pages = [[]]
    _, _, files, summary = run_probe(capsys)
    verdict, detail = summary["ka11081 모의투자 지원"]
    assert verdict == "FAIL" and "모든 종목이 빈 응답" in detail and not detail.startswith("오류 8104")
    assert summary["최근 21거래일 누락·중복"][0] != "PASS"
    assert len(files["bars.csv"].splitlines()) == 1


@pytest.mark.parametrize(
    "body",
    [
        b"<html>SERVER-RAW", b"[]", b"", OK, OK | {"result_list": "SERVER-RAW"},
        OK | {"result_list": [row(date(2026, 12, 24), dt="SERVER-RAW")]},
        OK | {"result_list": [row(date(2026, 12, 24), dt="20261399")]},
        OK | {"stk_cd": "999999", "result_list": []},
        {"result_list": []}, {"return_code": False, "result_list": []},
    ],
)
def test_malformed_response_is_an_error_not_a_pass(server, capsys, body):
    server.overrides["ka11081"] = lambda r: (200, body, {})
    code, _, _, summary = run_probe(capsys)
    assert code == 0  # 일봉 API의 형식 오류는 기록하고 나머지 시험을 계속한다
    assert summary["ka11081 모의투자 지원"][0] == "BLOCKED"
    assert summary["ka11081과 ka10081 비교"][0] != "PASS"


def test_blank_price_is_counted_not_zero_filled(server, capsys):
    day = date(2026, 12, 24)
    server.overrides["ka11081"] = lambda r: (
        200, OK | {"result_list": [row(day, open_pric=""), row(date(2026, 12, 23))]}, {}
    )
    _, _, files, summary = run_probe(capsys)
    assert "해석하지 못한 행 20건" in summary["당일 행·거래량 0 행 관찰"][1]
    assert "2026-12-24,0" not in files["bars.csv"]


def test_missing_and_duplicate_days_are_found(server, capsys):
    full = weekdays(date(2026, 12, 28), 100)

    def handler(request):
        days = list(full)
        if request["body"]["stk_cd"] == "000660":
            days.remove(date(2026, 12, 22))
        if request["body"]["stk_cd"] == "005380":
            days.insert(3, days[3])
        return 200, OK | {"result_list": [row(d) for d in days]}, {}

    server.overrides["ka11081"] = handler
    _, _, _, summary = run_probe(capsys)
    verdict, detail = summary["최근 21거래일 누락·중복"]
    assert verdict == "FAIL"
    assert "누락 {'000660': 1}" in detail and "중복(표본 전체) {'005380': 1}" in detail
    assert "달력이 없어" in detail


def test_today_and_zero_volume_rows_are_described(server, capsys):
    same = dict(open_pric="100", high_pric="100", low_pric="100", cur_prc="100", trde_qty="0", trde_prica="0")

    def handler(request):
        days = weekdays(date(2026, 12, 28), 100)
        return 200, OK | {"result_list": [row(days[0], **same)] + [row(d) for d in days[1:]]}, {}

    server.overrides["ka11081"] = handler
    _, _, _, summary = run_probe(capsys)
    detail = summary["당일 행·거래량 0 행 관찰"][1]
    assert "행이 온 종목 20/20, 그중 거래량 0은 20" in detail
    assert "{'시·고·저·종 같음': 20}" in detail and "18:00:00" in detail


def test_differences_between_the_two_apis_are_measured(server, capsys):
    server.overrides["ka10081"] = lambda r: (
        200,
        OK | {"stk_dt_pole_chart_qry": [
            row(d, cur_prc="108" if d == date(2026, 12, 24) else "105")
            for d in weekdays(date(2026, 12, 28), 100)
        ]},
        {},
    )
    _, _, _, summary = run_probe(capsys)
    verdict, detail = summary["ka11081과 ka10081 비교"]
    assert verdict == "PASS"
    assert "1200행 비교" in detail and "종가 차이 20행(최대 3)" in detail and "시가 차이 0행" in detail


# ---- 2025년 잠금


def test_2025_prices_are_never_read_or_saved(server, capsys, monkeypatch):
    # 2026-01-15에 실행하면 최근 60거래일에 2025년이 들어간다
    monkeypatch.setattr(probe, "_now", lambda: datetime(2026, 1, 15, 18, 0, tzinfo=probe.KST))
    days = weekdays(date(2026, 1, 15), 100)
    marked = [row(d) if d.year == 2026 else row(d, cur_prc="77777", open_pric="77777") for d in days]
    server.overrides["ka11081"] = lambda r: (200, OK | {"result_list": marked}, {})
    parsed = []
    real = probe.parse_bar
    monkeypatch.setattr(probe, "parse_bar", lambda *a: parsed.append(a[2]) or real(*a))
    _, screen, files, summary = run_probe(capsys)

    assert min(parsed).year == 2026
    in_2025 = sum(d.year == 2025 for d in days[1:61])
    assert in_2025 > 0
    assert f"'ka11081': {in_2025 * 20}" in files["summary.md"]
    assert "77777" not in screen + "".join(files.values())
    assert not any(line.split(",")[1].startswith("2025") for line in files["bars.csv"].splitlines()[1:])
    assert summary["최근 21거래일 누락·중복"][0] == "PASS"  # 날짜 비교는 가능하다


def test_rows_outside_the_sample_are_not_parsed(server, capsys, monkeypatch):
    server.pages = [weekdays(date(2026, 12, 28), 600)]
    parsed = []
    real = probe.parse_bar
    monkeypatch.setattr(probe, "parse_bar", lambda *a: parsed.append(a[2]) or real(*a))
    run_probe(capsys)
    assert set(parsed) == set(server.pages[0][:61])


def test_symbol_list_is_marked_as_test_only(server, capsys):
    assert len(probe.TEST_SYMBOLS) == 20
    _, _, files, _ = run_probe(capsys)
    assert "전략 종목군이 아니다" in files["summary.md"]
