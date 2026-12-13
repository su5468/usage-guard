"""가짜 API 서버로 프록시·훅·설치를 시험합니다.

실행:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="ug-test-")
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(TMP, "claude")
os.environ.pop("CLAUDE_USAGE_GUARD_HOME", None)
os.environ.pop("ANTHROPIC_BASE_URL", None)

# 진짜 Claude 대신 쓰는 가짜. 응답 내용은 FAKE_REPLY 파일에서 읽습니다.
FAKE_REPLY = os.path.join(TMP, "reply.json")
FAKE_CLAUDE = os.path.join(TMP, "fake_claude.py")
with open(FAKE_CLAUDE, "w", encoding="utf-8") as _f:
    _f.write("""
import json, os, sys, time
assert os.environ.get("CLAUDE_USAGE_GUARD_CHILD") == "1"
assert "CLAUDE_CODE_MESSAGING_TOKEN" not in os.environ
reply = json.load(open(%r, encoding="utf-8"))
for line in sys.stdin:
    req = json.loads(line)
    if req["request"]["subtype"] == "get_usage":
        if reply == "hang":
            time.sleep(60)
        if reply == "exit":
            sys.exit(1)
        print("not json")
        print(json.dumps({"type": "control_response", "response": {"request_id": req["request_id"], **reply}}), flush=True)
""" % FAKE_REPLY)
os.environ["CLAUDE_USAGE_GUARD_CLAUDE"] = FAKE_CLAUDE

from claude_usage_guard import config, installer, paths, poller, process, proxy, route, usage  # noqa: E402

SECRET = "fake-login-token-that-must-never-be-logged"
RESET_5H = int(time.time()) + 3600
RESET_7D = int(time.time()) + 4 * 86400


def set_reply(five=20.0, seven=14.0, **overrides) -> None:
    """가짜 Claude의 get_usage 응답을 정합니다 (실제 응답에서 쓰는 부분만)."""
    reply = {"subtype": "success", "response": {"rate_limits_available": True, "rate_limits": {
        "five_hour": {"utilization": round(five), "utilization_precise": five, "resets_at": "2099-01-01T00:00:00.009996+00:00"},
        "seven_day": {"utilization": round(seven), "utilization_precise": seven, "resets_at": "2099-01-02T00:00:00+00:00"},
    }, **overrides}}
    set_raw_reply(reply)


def set_raw_reply(reply) -> None:
    with open(FAKE_REPLY, "w", encoding="utf-8") as f:
        json.dump(reply, f)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeAPI(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []
    utilization_5h = "0.42"

    def log_message(self, *a):
        pass

    def _ratelimit_headers(self):
        self.send_header("anthropic-ratelimit-unified-status", "allowed")
        self.send_header("anthropic-ratelimit-unified-5h-utilization", FakeAPI.utilization_5h)
        self.send_header("anthropic-ratelimit-unified-5h-reset", str(RESET_5H))
        self.send_header("anthropic-ratelimit-unified-5h-status", "allowed")
        self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.31")
        self.send_header("anthropic-ratelimit-unified-7d-reset", str(RESET_7D))
        self.send_header("anthropic-ratelimit-unified-representative-claim", "five_hour")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakeAPI.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self._ratelimit_headers()
        self.end_headers()
        for i in range(3):
            event = f"event: message\ndata: {{\"i\": {i}}}\n\n".encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
            self.wfile.flush()
            time.sleep(0.3)
        self.wfile.write(b"0\r\n\r\n")

    def do_GET(self):
        FakeAPI.seen.append({"path": self.path, "headers": dict(self.headers), "body": b""})
        body = b'{"data": []}'
        self.send_response(401 if self.path.startswith("/v1/models") else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cfg = config.load()
        cfg["upstream"] = f"http://127.0.0.1:{cls.api.server_address[1]}"
        cls.guard = proxy.make_server(cfg, port=0)
        cls.port = cls.guard.server_address[1]
        threading.Thread(target=cls.guard.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.guard.shutdown()
        cls.guard.server_close()
        cls.api.shutdown()
        cls.api.server_close()

    def setUp(self):
        FakeAPI.seen.clear()
        try:
            paths.usage_file().unlink()
        except OSError:
            pass

    def _post(self, conn=None):
        conn = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps({"model": "x", "stream": True, "messages": []}).encode()
        conn.request("POST", "/v1/messages?beta=true", body=payload, headers={
            "Authorization": f"Bearer {SECRET}", "Content-Type": "application/json",
        })
        return conn, conn.getresponse()

    def test_streams_without_buffering(self):
        start = time.monotonic()
        conn, resp = self._post()
        first = resp.read1(1024)
        t_first = time.monotonic() - start
        rest = resp.read()
        t_total = time.monotonic() - start
        self.assertEqual(resp.status, 200)
        self.assertIn(b'"i": 0', first)
        self.assertIn(b'"i": 2', first + rest)
        self.assertLess(t_first, 0.25, "첫 이벤트가 바로 와야 합니다")
        self.assertGreater(t_total, 0.6)
        conn.close()

    def test_forwards_request_and_records_usage(self):
        conn, resp = self._post()
        resp.read()
        conn.close()
        seen = FakeAPI.seen[-1]
        self.assertEqual(seen["path"], "/v1/messages?beta=true")
        self.assertEqual(seen["headers"].get("Authorization"), f"Bearer {SECRET}")
        self.assertIn(b'"stream": true', seen["body"])
        snap = usage.read_snapshot()
        self.assertEqual(snap["windows"]["five_hour"]["used_percentage"], 42.0)
        self.assertEqual(snap["windows"]["five_hour"]["resets_at"], RESET_5H)
        self.assertEqual(snap["windows"]["seven_day"]["used_percentage"], 31.0)
        self.assertEqual(snap["representative_claim"], "five_hour")

    def test_keepalive_two_requests_one_connection(self):
        conn, resp = self._post()
        resp.read()
        conn.request("GET", "/v1/plain")
        resp2 = conn.getresponse()
        self.assertEqual(resp2.read(), b'{"data": []}')
        conn.close()

    def test_secret_never_logged(self):
        conn, resp = self._post()
        resp.read()
        conn.close()
        for handler in proxy.get_logger("proxy").handlers:
            handler.flush()
        log = paths.log_file("proxy")
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        self.assertIn("/v1/messages", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("beta=true", text)
        self.assertNotIn(SECRET, paths.usage_file().read_text(encoding="utf-8"))

    def test_health_endpoint(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/__usage_guard/health")
        data = json.loads(conn.getresponse().read())
        self.assertTrue(data["ok"])
        conn.close()

    def test_upstream_down_returns_502(self):
        cfg = config.load()
        cfg["upstream"] = f"http://127.0.0.1:{free_port()}"
        guard = proxy.make_server(cfg, port=0)
        threading.Thread(target=guard.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", guard.server_address[1], timeout=5)
            conn.request("GET", "/v1/models")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 502)
            self.assertEqual(json.loads(resp.read())["type"], "error")
            conn.close()
        finally:
            guard.shutdown()
            guard.server_close()

    def test_start_does_not_look_up_host_name(self):
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("macOS에서 몇 초씩 걸리는 조회입니다")):
            guard = proxy.GuardServer(("127.0.0.1", 0), "http://127.0.0.1:1", 5, logging.getLogger("test"))
        self.addCleanup(guard.server_close)
        self.assertEqual(guard.server_port, guard.server_address[1])

    def test_refuses_non_loopback_bind(self):
        cfg = config.load()
        cfg["host"] = "0.0.0.0"
        with self.assertRaises(ValueError):
            proxy.make_server(cfg, port=0)


class RawUpstream:
    """정해진 바이트를 그대로 보내고 연결을 끊는 업스트림."""

    def __init__(self, payload: bytes):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.payload = payload
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.recv(65536)
            conn.sendall(self.payload)
            time.sleep(0.1)
            conn.close()


class ProxyRobustnessTests(unittest.TestCase):
    def _request(self, payload=b"", method="GET", path="/v1/x", headers=None):
        upstream = RawUpstream(payload)
        self.addCleanup(upstream.sock.close)
        cfg = config.load()
        cfg["upstream"] = f"http://127.0.0.1:{upstream.sock.getsockname()[1]}"
        guard = proxy.make_server(cfg, port=0)
        thread = threading.Thread(target=guard.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(guard.server_close)
        self.addCleanup(guard.shutdown)
        self.guard_thread = thread
        conn = http.client.HTTPConnection("127.0.0.1", guard.server_address[1], timeout=3)
        self.addCleanup(conn.close)
        conn.request(method, path, headers=headers or {})
        return conn.getresponse()

    def test_truncated_response_fails_fast(self):
        for framing in (b"Content-Length: 100\r\n\r\nshort", b"Transfer-Encoding: chunked\r\n\r\n5\r\nshort\r\n"):
            with self.subTest(framing=framing):
                resp = self._request(b"HTTP/1.1 200 OK\r\n" + framing)
                with self.assertRaises(http.client.IncompleteRead):  # 기다리다 timeout이 나면 안 됩니다.
                    resp.read()

    def test_bad_usage_header_does_not_break_response(self):
        resp = self._request(b"HTTP/1.1 200 OK\r\nanthropic-ratelimit-unified-5h-utilization: 0.5\r\n"
                             b"anthropic-ratelimit-unified-5h-reset: inf\r\nContent-Length: 2\r\n\r\nok")
        self.assertEqual(resp.read(), b"ok")

    def test_record_failure_does_not_break_response(self):
        with mock.patch.object(usage, "write_snapshot", side_effect=RuntimeError("boom")):
            resp = self._request(b"HTTP/1.1 200 OK\r\nanthropic-ratelimit-unified-5h-utilization: 0.5\r\n"
                                 b"Content-Length: 2\r\n\r\nok")
            self.assertEqual(resp.read(), b"ok")

    def test_server_and_date_not_duplicated(self):
        resp = self._request(b"HTTP/1.1 200 OK\r\nServer: up\r\nDate: X\r\nContent-Length: 2\r\n\r\nok")
        self.assertEqual(resp.headers.get_all("Server"), ["up"])
        self.assertEqual(resp.headers.get_all("Date"), ["X"])

    def test_web_page_cannot_control_proxy(self):
        shutdown = "/__usage_guard/shutdown"
        attempts = (
            ("POST", shutdown, {}),  # 사전 확인 없이 보낼 수 있는 단순 요청
            ("POST", shutdown, {"Origin": "https://evil.example", "X-Usage-Guard": "1"}),
            ("POST", shutdown, {"Host": "evil.example", "X-Usage-Guard": "1"}),  # DNS 리바인딩
            ("GET", "/__usage_guard/health", {"Host": "evil.example"}),
        )
        for method, path, headers in attempts:
            with self.subTest(path=path, headers=headers):
                resp = self._request(method=method, path=path, headers=headers)
                self.assertEqual(resp.status, 403)
                resp.read()
                time.sleep(0.2)
                self.assertTrue(self.guard_thread.is_alive())


class ConfigTests(unittest.TestCase):
    def setUp(self):
        paths.config_file().parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: paths.config_file().unlink(missing_ok=True))

    def test_bom_is_accepted(self):
        paths.config_file().write_text('{"thresholds": {"five_hour": {"stop": 50}}}', encoding="utf-8-sig")
        self.assertEqual(config.load()["thresholds"]["five_hour"]["stop"], 50)
        self.assertEqual(config.load()["thresholds"]["five_hour"]["warn"], 60)

    def test_broken_config_is_reported_and_never_overwritten(self):
        for text in ('{"port": 8899,}', '{"thresholds": {"five_hour": {"stop": "많이"}}}', '{"port": "abc"}', "[]"):
            with self.subTest(text=text):
                paths.config_file().write_text(text, encoding="utf-8")
                cfg, problems = config.load_checked()
                self.assertTrue(problems)
                self.assertEqual(cfg["thresholds"], config.DEFAULTS["thresholds"])
                for action in (lambda: installer.install(autostart=False, start=False),
                               lambda: installer.set_env(True), installer.uninstall):
                    with self.assertRaises(SystemExit):
                        action()
                self.assertEqual(paths.config_file().read_text(encoding="utf-8"), text)


class UsageTests(unittest.TestCase):
    def test_rejected_holds_until_reset(self):
        cfg = config.load()
        now = time.time()
        window = {"five_hour": {"used_percentage": 100.0, "resets_at": now + 60}}
        snap = {"updated_epoch": now, "status": "rejected", "representative_claim": "five_hour", "windows": window}
        self.assertEqual(usage.evaluate(snap, cfg, now)["level"], "stop")
        self.assertEqual(usage.evaluate(snap, cfg, now + 61)["level"], "ok")
        # 7일 한도에 걸렸다면 5시간 창이 초기화돼도 풀리면 안 됩니다.
        weekly = {**snap, "representative_claim": "seven_day", "resets_at": now + 86400}
        self.assertEqual(usage.evaluate(weekly, cfg, now + 61)["level"], "stop")

    def test_rejected_without_windows(self):
        cfg = config.load()
        now = time.time()
        snap = {"updated_epoch": now, "status": "rejected", "windows": {}}
        self.assertEqual(usage.evaluate(snap, cfg, now)["level"], "stop")
        self.assertEqual(usage.evaluate(snap, cfg, now + 6 * 3600)["level"], "unknown")

    def test_levels(self):
        cfg = config.load()
        now = time.time()
        snap = {"updated_epoch": now, "windows": {
            "five_hour": {"used_percentage": 85.0, "resets_at": now + 3 * 3600},
            "seven_day": {"used_percentage": 50.0, "resets_at": now + 86400},
        }}
        ev = usage.evaluate(snap, cfg, now)
        self.assertEqual(ev["level"], "wrapup")
        self.assertEqual(ev["windows"]["seven_day"]["level"], "ok")

    def test_reset_passed_counts_as_zero(self):
        cfg = config.load()
        now = time.time()
        snap = {"updated_epoch": now - 7200, "windows": {
            "five_hour": {"used_percentage": 99.0, "resets_at": now - 10},
        }}
        ev = usage.evaluate(snap, cfg, now)
        self.assertEqual(ev["level"], "ok")
        self.assertTrue(ev["windows"]["five_hour"]["reset_passed"])

    def test_no_unified_headers(self):
        self.assertIsNone(usage.extract({"anthropic-ratelimit-requests-remaining": "10"}))
        self.assertEqual(usage.evaluate(None, config.load())["level"], "unknown")


class PaceTests(unittest.TestCase):
    """같은 사용률이라도 초기화까지 버틸 수 있으면 단계를 낮춥니다."""

    NOW = 1_800_000_000.0

    def _eval(self, pct, left, key="five_hour", cfg=None, points=None, **snap):
        resets = self.NOW + left
        data = {"updated_epoch": self.NOW, "windows": {key: {"used_percentage": pct, "resets_at": resets}}, **snap}
        if points:
            data["history"] = {key: {"resets_at": resets, "points": [[self.NOW - ago, v] for ago, v in points]}}
        return usage.evaluate(data, {**config.DEFAULTS, **(cfg or {})}, self.NOW)

    def test_documented_examples(self):
        hour, day = 3600, 86400
        for key, pct, left, level in (
            ("five_hour", 95, 60, "warn"), ("five_hour", 95, hour, "stop"),
            ("five_hour", 82, hour / 2, "warn"), ("five_hour", 82, 2 * hour, "wrapup"),
            ("five_hour", 62, hour, "ok"), ("five_hour", 62, 3 * hour, "warn"),
            ("seven_day", 91, 12 * hour, "warn"), ("seven_day", 91, 3 * day, "wrapup"),
            ("seven_day", 98, 3 * hour, "wrapup"), ("seven_day", 98, 4 * hour, "stop"),
            ("seven_day", 72, 1.5 * day, "ok"), ("seven_day", 72, 3 * day, "warn"),
        ):
            with self.subTest(key=key, pct=pct, left=left):
                self.assertEqual(self._eval(pct, left, key)["level"], level)

    def test_recent_burst_is_not_averaged_away(self):
        self.assertEqual(self._eval(82, 1800)["level"], "warn")
        burst = self._eval(82, 1800, points=[(1200, 60), (600, 70)])
        self.assertEqual(burst["level"], "wrapup")
        self.assertIsNotNone(burst["windows"]["five_hour"]["limit_at"])
        self.assertEqual(self._eval(82, 1800, points=[(60, 60)])["level"], "warn", "너무 짧은 간격으로는 재지 않습니다")

    def test_weekly_pace_includes_rest(self):
        hour = 3600
        # 방금 30분 동안 많이 썼어도, 그 속도가 며칠 내내 이어진다고 보지 않습니다.
        working = [(1800, 90), (600, 90.5)]
        self.assertEqual(self._eval(91, 12 * hour, "seven_day", points=working)["level"], "warn")
        self.assertEqual(self._eval(91, 12 * hour, "seven_day", points=[(5 * hour, 80)])["level"], "warn")
        # 하루 전체로 봐도 빠르면 낮추지 않습니다.
        self.assertEqual(self._eval(91, 12 * hour, "seven_day", points=[(24 * hour, 70), *working])["level"], "wrapup")

    def test_windows_are_judged_separately(self):
        def both(five_left, seven_left):
            return usage.evaluate({"updated_epoch": self.NOW, "windows": {
                "five_hour": {"used_percentage": 95, "resets_at": self.NOW + five_left},
                "seven_day": {"used_percentage": 91, "resets_at": self.NOW + seven_left}}}, config.DEFAULTS, self.NOW)
        self.assertEqual(both(60, 3 * 86400)["level"], "wrapup", "7일 한도 단계가 더 높으면 그것을 따릅니다")
        self.assertEqual(both(3600, 3600)["level"], "stop")
        self.assertEqual(both(60, 3600)["level"], "warn")

    def test_weekly_history_is_thinned(self):
        snap, resets = None, self.NOW + 5 * 86400
        for minute in range(0, 48 * 60, 2):
            snap = usage.merge(snap, {"updated_epoch": self.NOW + minute * 60, "windows": {
                "seven_day": {"used_percentage": minute / 60, "resets_at": resets}}})
        points = snap["history"]["seven_day"]["points"]
        self.assertTrue(40 <= len(points) <= 49, len(points))
        self.assertGreater(points[-1][0] - points[0][0], 22 * 3600)

    def test_grace_before_reset(self):
        burst = [(600, 80)]
        self.assertEqual(self._eval(97, 599, points=burst)["windows"]["five_hour"]["relaxed_by"], "reset_soon")
        self.assertEqual(self._eval(97, 601, points=burst)["level"], "stop")
        self.assertEqual(self._eval(100, 300)["level"], "stop", "100%부터는 추가 요금이 나갈 수 있습니다")
        self.assertEqual(self._eval(99.9, 300, "seven_day", points=[(8 * 3600, 50)])["level"], "stop", "7일 창에는 없습니다")

    def test_never_raises_level_and_hides_early_guess(self):
        early = self._eval(20, 4.6 * 3600)
        self.assertEqual(early["level"], "ok")
        self.assertIsNone(early["windows"]["five_hour"]["projected_percentage"])
        later = self._eval(50, 3 * 3600)
        self.assertEqual(later["level"], "ok")
        self.assertIn("뒤 한도 도달", usage.summary_lines(later, self.NOW)[0])

    def test_unknown_reset_or_rejected_is_not_relaxed(self):
        snap = {"updated_epoch": self.NOW, "windows": {"five_hour": {"used_percentage": 95, "resets_at": None}}}
        self.assertEqual(usage.evaluate(snap, config.DEFAULTS, self.NOW)["level"], "stop")
        self.assertEqual(self._eval(95, 60, status="rejected", representative_claim="five_hour")["level"], "stop")
        self.assertEqual(self._eval(95, 10 * 3600)["level"], "stop", "창 길이보다 먼 초기화 시각은 믿지 않습니다")

    def test_can_be_turned_off(self):
        ev = self._eval(95, 60, cfg={"pace_aware": False})
        self.assertEqual(ev["level"], "stop")
        self.assertIsNone(ev["windows"]["five_hour"]["projected_percentage"])

    def test_base_level_keeps_polling_fast(self):
        ev = self._eval(62, 3600)
        self.assertEqual((ev["level"], ev["base_level"]), ("ok", "warn"))

    def test_history(self):
        snap, resets = None, self.NOW + 7200
        for minute in range(0, 61):
            for second in (0, 20):  # 프록시처럼 자주 기록해도 솎아 냅니다
                snap = usage.merge(snap, {"updated_epoch": self.NOW + minute * 60 + second, "windows": {
                    "five_hour": {"used_percentage": 10 + minute, "resets_at": resets + second % 2}}})
        points = snap["history"]["five_hour"]["points"]
        self.assertLessEqual(len(points), 32)
        self.assertLessEqual(points[-1][0] - points[0][0], 1800)
        snap = usage.merge(snap, {"updated_epoch": resets + 5, "windows": {
            "five_hour": {"used_percentage": 1, "resets_at": resets + 18000}}})
        self.assertEqual(len(snap["history"]["five_hour"]["points"]), 1, "초기화되면 새로 시작합니다")

    def test_damaged_history_is_ignored(self):
        for bad in ("x", {"five_hour": 3}, {"five_hour": {"points": [1, ["a", None], [1]]}}):
            self.assertEqual(self._eval(95, 60, history=bad)["level"], "warn")
            new = {"updated_epoch": self.NOW, "windows": {"five_hour": {"used_percentage": 1, "resets_at": self.NOW + 9}}}
            usage.merge({"windows": {}, "history": bad}, new)


def run_hook(event: str, payload: dict, **extra_env) -> dict | None:
    env = {**os.environ, **extra_env}
    env["PYTHONPATH"] = str(ROOT)
    out = subprocess.run(
        [sys.executable, "-m", "claude_usage_guard", "hook", event],
        input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=20,
    )
    assert out.returncode == 0, out.stderr
    text = out.stdout.decode().strip()
    return json.loads(text) if text else None


class HookTests(unittest.TestCase):
    def _write(self, pct5, pct7=10.0, left=3 * 3600):
        now = time.time()
        usage.write_snapshot({"updated_epoch": now, "status": "allowed", "windows": {
            "five_hour": {"used_percentage": pct5, "resets_at": now + left},
            "seven_day": {"used_percentage": pct7, "resets_at": now + 86400},
        }})
        route.update_state(last_attempt=now, failures=0, active="poll", notice=None)  # 조회가 끼어들지 않게

    def setUp(self):
        for p in (paths.pause_file(),):
            try:
                p.unlink()
            except OSError:
                pass

    def test_post_tool_notifies_once_per_level(self):
        sid = {"session_id": "s-post", "tool_name": "Bash"}
        self._write(30)
        self.assertIsNone(run_hook("post-tool", sid))
        self._write(65)
        out = run_hook("post-tool", sid)
        self.assertIn("warn", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(run_hook("post-tool", sid), "같은 단계는 다시 알리지 않습니다")
        self._write(85)
        out = run_hook("post-tool", sid)
        self.assertIn("wrapup", out["hookSpecificOutput"]["additionalContext"])
        self._write(5)  # 초기화
        self.assertIsNone(run_hook("post-tool", sid))
        self._write(65)
        self.assertIsNotNone(run_hook("post-tool", sid), "초기화 뒤 다시 올라가면 또 알립니다")

    def test_flapping_level_is_told_once(self):
        sid = {"session_id": "s-flap", "tool_name": "Bash"}
        self._write(85)
        self.assertIsNotNone(run_hook("post-tool", sid))
        self._write(85, left=1800)  # 예상치가 100% 아래로 내려가 주의로 낮아짐
        self.assertIsNone(run_hook("post-tool", sid))
        self._write(86)
        self.assertIsNone(run_hook("post-tool", sid), "사용률은 그대로인데 예상치만 오르내리면 다시 알리지 않습니다")

    def test_pre_tool_depends_on_time_left(self):
        payload = {"session_id": "s-left", "tool_name": "Bash"}
        self._write(95, left=3600)
        out = run_hook("pre-tool", payload)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("뒤 한도 도달", out["permissionDecisionReason"])
        self._write(95, left=60)
        self.assertIsNone(run_hook("pre-tool", payload))

    def test_pre_tool_blocks_at_stop_and_pause_releases(self):
        self._write(97)
        out = run_hook("pre-tool", {"session_id": "s-pre", "tool_name": "Bash"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        from claude_usage_guard.fsutil import atomic_write_json
        atomic_write_json(paths.pause_file(), {"until": time.time() + 60})
        self.assertIsNone(run_hook("pre-tool", {"session_id": "s-pre", "tool_name": "Bash"}))

    def test_pre_tool_allows_below_stop(self):
        self._write(90)
        self.assertIsNone(run_hook("pre-tool", {"session_id": "s", "tool_name": "Bash"}))

    def test_session_start_context(self):
        self._write(42)
        out = run_hook("session-start", {"session_id": "s-ss"})
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("42.0%", text)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")

    def test_garbage_input_is_silent(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        out = subprocess.run([sys.executable, "-m", "claude_usage_guard", "hook", "pre-tool"],
                             input=b"not json", capture_output=True, env=env, timeout=20)
        self.assertEqual(out.returncode, 0)


class InstallTests(unittest.TestCase):
    def test_install_idempotent_and_uninstall_restores(self):
        settings_path = paths.user_settings_file()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        original = {
            "model": "opus",
            "env": {"ANTHROPIC_BASE_URL": "https://gateway.example.com", "FOO": "1"},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}]},
        }
        settings_path.write_text(json.dumps(original), encoding="utf-8")
        port = free_port()

        installer.install(source="proxy", set_env=True, autostart=False, start=False, port=port)
        installer.install(source="proxy", set_env=True, autostart=False, start=False, port=port)  # 두 번 실행해도 중복 없음

        s = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(s["env"]["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{port}")
        self.assertEqual(s["env"]["FOO"], "1")
        self.assertEqual(s["model"], "opus")
        ours = [h for g in s["hooks"]["PreToolUse"] for h in g["hooks"] if installer._is_ours(h)]
        self.assertEqual(len(ours), 1)
        self.assertEqual(len(s["hooks"]["PostToolUse"]), 1)
        self.assertEqual(len(s["hooks"]["SessionStart"]), 1)
        self.assertEqual(ours[0]["args"][1:], ["hook", "pre-tool"])
        self.assertEqual(config.load()["upstream"], "https://gateway.example.com")

        skill = (paths.user_skills_dir() / "usage-guard" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("{{", skill)
        self.assertIn("ug.py", skill)
        self.assertTrue(paths.launcher_file().exists())
        self.assertTrue(any(paths.backup_dir().iterdir()))

        # 설치된 런처로 실제 백그라운드 실행/종료
        cfg = config.load()
        ok, msg = process.start_background(cfg)
        self.assertTrue(ok, msg)
        self.assertIsNotNone(process.health(cfg))
        ok, msg = process.stop(cfg)
        self.assertTrue(ok, msg)
        self.assertIsNone(process.health(cfg))

        installer.uninstall()
        s = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(s, original)
        self.assertFalse((paths.user_skills_dir() / "usage-guard").exists())

    def _fresh(self, settings=None):
        """설치한 적 없는 상태로 만듭니다."""
        shutil.rmtree(paths.claude_dir(), ignore_errors=True)
        paths.claude_dir().mkdir(parents=True, exist_ok=True)
        self._write_settings(settings or {})

    def _write_settings(self, data):
        paths.user_settings_file().write_text(json.dumps(data), encoding="utf-8")

    def _base_url(self, path=None):
        data = json.loads((path or paths.user_settings_file()).read_text(encoding="utf-8"))
        return (data.get("env") or {}).get("ANTHROPIC_BASE_URL")

    def test_port_change_does_not_chain_to_old_proxy(self):
        self._fresh()
        project = Path(TMP) / "proj"
        installer.install(source="proxy", autostart=False, start=False, port=18001)
        installer.install(project=project, autostart=False, start=False)
        installer.install(source="proxy", autostart=False, start=False, port=18002)
        cfg = config.load()
        self.assertEqual(cfg["upstream"], "https://api.anthropic.com")
        self.assertIsNone(cfg["previous_base_url"])
        self.assertEqual(self._base_url(), "http://127.0.0.1:18002")
        self.assertEqual(self._base_url(paths.project_settings_file(project)), "http://127.0.0.1:18002")
        installer.uninstall()
        self.assertIsNone(self._base_url())

    def test_local_gateway_on_default_port_is_kept(self):
        """8787을 쓰던 것이 사용자의 게이트웨이라면 그대로 이어 붙여야 합니다."""
        self._fresh({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}})
        installer.install(source="proxy", autostart=False, start=False, port=18003)
        self.assertEqual(config.load()["upstream"], "http://127.0.0.1:8787")
        installer.uninstall()
        self.assertEqual(self._base_url(), "http://127.0.0.1:8787")

    def test_old_gateway_not_revived_after_uninstall(self):
        self._fresh({"env": {"ANTHROPIC_BASE_URL": "https://old.example"}})
        installer.install(autostart=False, start=False)
        installer.uninstall()
        self._write_settings({})
        installer.install(autostart=False, start=False)
        self.assertEqual(config.load()["upstream"], "https://api.anthropic.com")
        installer.uninstall()

    def test_start_restarts_only_when_config_changed(self):
        self._fresh()
        installer.install(source="proxy", autostart=False, start=True, port=free_port())
        self.addCleanup(lambda: process.stop(config.load()))
        cfg = config.load()
        first = process.health(cfg)
        self.assertTrue(process.start_background(cfg)[0])
        self.assertEqual(process.health(cfg)["pid"], first["pid"])
        cfg["upstream"] = "https://new.example"
        config.save(cfg)
        ok, msg = process.start_background(cfg)
        self.assertTrue(ok, msg)
        after = process.health(cfg)
        self.assertNotEqual(after["pid"], first["pid"])
        self.assertEqual(after["upstream"], "https://new.example")

    def test_installed_launcher_runs_hook(self):
        self._fresh()
        installer.install(autostart=False, start=False)
        now = time.time()
        usage.write_snapshot({"updated_epoch": now, "windows": {
            "five_hour": {"used_percentage": 99.0, "resets_at": now + 3 * 3600}}})
        self.addCleanup(lambda: paths.usage_file().unlink(missing_ok=True))
        out = subprocess.run([sys.executable, str(paths.launcher_file()), "hook", "pre-tool"],
                             input=b'{"tool_name": "Bash"}', capture_output=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        installer.uninstall()

    def test_env_toggle(self):
        port = free_port()
        installer.install(source="proxy", set_env=False, autostart=False, start=False, port=port)
        s = json.loads(paths.user_settings_file().read_text(encoding="utf-8"))
        self.assertNotIn("ANTHROPIC_BASE_URL", s.get("env", {}))
        installer.set_env(True)
        s = json.loads(paths.user_settings_file().read_text(encoding="utf-8"))
        self.assertEqual(s["env"]["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{port}")
        # 끌 때는 지우지 않고 원래 주소를 적어야 열려 있는 세션에도 반영됩니다.
        installer.set_env(False)
        self.assertEqual(self._base_url(), "https://api.anthropic.com")
        installer.uninstall()
        self.assertIsNone(self._base_url())

    def test_custom_home_hooks_are_recognised(self):
        self._fresh()
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_GUARD_HOME": os.path.join(TMP, "custom")}):
            for _ in range(2):
                installer.install(autostart=False, start=False)
            s = json.loads(paths.user_settings_file().read_text(encoding="utf-8"))
            self.assertEqual({event: len(groups) for event, groups in s["hooks"].items()},
                             {event: 1 for event, _, _ in installer.HOOK_EVENTS})
            installer.uninstall()
        self.assertEqual(json.loads(paths.user_settings_file().read_text(encoding="utf-8")), {})

    def test_reinstall_never_removes_running_code(self):
        self._fresh()
        installer.install(autostart=False, start=False)
        pkg = paths.lib_dir() / "claude_usage_guard"
        (pkg / "removed_module.py").write_text("", encoding="utf-8")
        with mock.patch.object(shutil, "rmtree", side_effect=AssertionError("설치 중에 폴더를 지우면 안 됩니다")):
            installer.install(autostart=False, start=False)
        self.assertTrue((pkg / "skill" / "SKILL.md").exists())
        self.assertFalse((pkg / "removed_module.py").exists())
        installer.uninstall()

    def test_refuses_broken_settings(self):
        settings_path = paths.user_settings_file()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text("{ broken", encoding="utf-8")
        with self.assertRaises(SystemExit):
            installer.install(autostart=False, start=False)
        self.assertEqual(settings_path.read_text(encoding="utf-8"), "{ broken")
        settings_path.unlink()


class PollTests(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(paths.claude_dir(), ignore_errors=True)
        self.cfg = config.load()

    def test_poll_writes_snapshot(self):
        set_reply(five=42.04, seven=31)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_MESSAGING_TOKEN": "secret"}):
            poller.poll(self.cfg, 10)
        snap = usage.read_snapshot()
        self.assertEqual(snap["windows"]["five_hour"]["used_percentage"], 42.0)
        self.assertEqual(snap["windows"]["five_hour"]["resets_at"], 4070908800)
        self.assertEqual(usage.evaluate(snap, self.cfg)["level"], "ok")

    def test_poll_failures(self):
        cases = ("exit", {"subtype": "error", "error": "unknown request"},
                 {"subtype": "success", "response": {"rate_limits_available": True, "rate_limits": None}},
                 {"subtype": "success", "response": {"rate_limits_available": True, "rate_limits": {"renamed": {}}}})
        for reply in cases:
            with self.subTest(reply=reply):
                set_raw_reply(reply)
                with self.assertRaises(poller.PollError) as ctx:
                    poller.poll(self.cfg, 10)
                self.assertFalse(ctx.exception.permanent)
        self.assertIsNone(usage.read_snapshot())

    def test_poll_timeout(self):
        set_raw_reply("hang")
        start = time.monotonic()
        with self.assertRaises(poller.PollError):
            poller.poll(self.cfg, 1)
        self.assertLess(time.monotonic() - start, 5)

    def test_poll_interval(self):
        now = time.time()
        self.assertTrue(route.poll_due(self.cfg, "unknown", now))
        route.update_state(last_attempt=now)
        self.assertFalse(route.poll_due(self.cfg, "ok", now + 130))
        self.assertTrue(route.poll_due(self.cfg, "warn", now + 130))
        self.assertTrue(route.poll_due(self.cfg, "ok", now + 301))
        self.assertFalse(route.poll_due({**self.cfg, "source": "proxy"}, "ok", now + 301))

    def test_child_claude_does_not_run_hooks(self):
        self.assertIsNone(run_hook("session-start", {"session_id": "c"}, CLAUDE_USAGE_GUARD_CHILD="1"))


class PortabilityTests(unittest.TestCase):
    def test_find_claude_ignores_node(self):
        node = Path(TMP) / "node.exe"
        claude = Path(TMP) / "claude.exe"
        node.touch()
        claude.touch()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_EXECPATH": str(node)}), \
                mock.patch.object(poller.shutil, "which", return_value=str(claude)):
            os.environ.pop("CLAUDE_USAGE_GUARD_CLAUDE")
            self.assertEqual(poller.find_claude({}), str(claude))
            os.environ["CLAUDE_CODE_EXECPATH"] = str(claude)
            self.assertEqual(poller.find_claude({}), str(claude))

    def test_timeout_kills_wrapped_claude(self):
        """npm의 claude.cmd처럼 껍데기가 실제 프로그램을 띄우는 경우에도 제때 끝나야 합니다."""
        folder = Path(tempfile.mkdtemp(dir=TMP))
        if os.name == "nt":
            wrapper = folder / "claude.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{FAKE_CLAUDE}" %*\r\n', encoding="oem")
        else:
            wrapper = folder / "claude"
            wrapper.write_text(f'#!/bin/sh\n"{sys.executable}" "{FAKE_CLAUDE}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_GUARD_CLAUDE": str(wrapper)}):
            set_reply(five=12)
            self.assertEqual(poller.poll(config.load(), 10)["windows"]["five_hour"]["used_percentage"], 12)
            set_raw_reply("hang")
            start = time.monotonic()
            with self.assertRaises(poller.PollError):
                poller.poll(config.load(), 1.5)
            self.assertLess(time.monotonic() - start, 8)

    def test_symlinked_settings_stay_symlinked(self):
        folder = Path(tempfile.mkdtemp(dir=TMP))
        real, link = folder / "dotfiles.json", folder / "settings.json"
        real.write_text("{}", encoding="utf-8")
        try:
            link.symlink_to(real)
        except OSError:
            self.skipTest("심볼릭 링크를 만들 권한이 없습니다")
        installer.save_settings(link, {"a": 1})
        self.assertTrue(link.is_symlink())
        self.assertEqual(json.loads(real.read_text(encoding="utf-8")), {"a": 1})

    @unittest.skipIf(os.name == "nt", "파일 권한은 macOS/Linux만")
    def test_file_mode_is_kept(self):
        path = Path(tempfile.mkdtemp(dir=TMP)) / "settings.json"
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o640)
        installer.save_settings(path, {})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_output_without_korean_codepage(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "cp1252"}
        out = subprocess.run([sys.executable, "-m", "claude_usage_guard", "resume"], capture_output=True, env=env, timeout=20)
        self.assertIn("일시 해제", out.stdout.decode("utf-8"))

    def test_user_command_runs_in_shell(self):
        installer.install(autostart=False, start=False)
        command = process.user_command("resume")
        shell = ["powershell.exe", "-NoProfile", "-Command", command] if os.name == "nt" else ["sh", "-c", command]
        out = subprocess.run(shell, capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        installer.uninstall()


class RepairTests(unittest.TestCase):
    """훅에 적어 둔 Python이나 uv가 지워졌을 때."""

    def setUp(self):
        shutil.rmtree(paths.claude_dir(), ignore_errors=True)
        self.uv = os.path.join(TMP, "bin", "uv")
        os.makedirs(os.path.dirname(self.uv), exist_ok=True)
        Path(self.uv).touch()
        patcher = mock.patch.object(process, "find_uv", lambda: self.uv if os.path.exists(self.uv) else None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(installer.uninstall)
        self.gone = os.path.join(TMP, "gone", "python")

    def _install(self):
        with mock.patch.object(process, "stable_python", lambda: self.gone):
            installer.install(autostart=False, start=False)

    def _settings(self):
        return json.loads(paths.user_settings_file().read_text(encoding="utf-8"))

    def _commands(self):
        return {e: g[-1]["hooks"][0]["command"] for e, g in self._settings()["hooks"].items()}

    def test_only_session_start_uses_uv(self):
        self._install()
        commands = self._commands()
        self.assertEqual(commands.pop("SessionStart"), self.uv)
        args = self._settings()["hooks"]["SessionStart"][0]["hooks"][0]["args"]
        self.assertEqual(args[args.index("--directory") + 1], str(paths.guard_dir()))
        self.assertEqual(args[args.index("--python") + 1], ">=3.8")
        self.assertIn("--no-python-downloads", args)
        self.assertEqual(set(commands.values()), {self.gone})
        installer.install(autostart=False, start=False)
        self.assertEqual({e: len(g) for e, g in self._settings()["hooks"].items()},
                         {e: 1 for e, _, _ in installer.HOOK_EVENTS})

    def test_missing_python_is_repaired(self):
        self._install()
        settings = self._settings()
        settings["model"] = "opus"
        settings["hooks"]["PreToolUse"].insert(0, {"hooks": [{"type": "command", "command": "nonexistent-tool"}]})
        del settings["hooks"]["PostToolUse"]  # 사용자가 일부러 지운 훅은 되살리지 않습니다.
        paths.user_settings_file().write_text(json.dumps(settings), encoding="utf-8")
        self.assertEqual(installer.repair(), [str(paths.user_settings_file())])
        after = self._settings()
        self.assertEqual(after["model"], "opus")
        self.assertEqual(after["hooks"]["PreToolUse"][0], settings["hooks"]["PreToolUse"][0])
        self.assertNotIn("PostToolUse", after["hooks"])
        good = process.stable_python()
        self.assertEqual(self._commands(), {"SessionStart": self.uv, "UserPromptSubmit": good, "PreToolUse": good})
        skill = (paths.user_skills_dir() / "usage-guard" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(installer._fwd(good), skill)
        self.assertNotIn(installer._fwd(self.gone), skill)
        before = paths.user_settings_file().stat().st_mtime_ns
        self.assertEqual(installer.repair(), [])
        self.assertEqual(paths.user_settings_file().stat().st_mtime_ns, before, "고칠 것이 없으면 쓰지 않습니다")

    def test_missing_uv_is_repaired(self):
        installer.install(autostart=False, start=False)
        os.unlink(self.uv)
        self.assertTrue(installer.repair())
        self.assertEqual(set(self._commands().values()), {process.stable_python()})

    def test_session_start_hook_repairs_and_reports(self):
        self._install()
        out = subprocess.run([sys.executable, str(paths.launcher_file()), "hook", "session-start"],
                             input=b"{}", capture_output=True, timeout=60)
        self.assertIn("새 경로로 고쳤습니다", json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn(self.gone, self._commands().values())

    def test_broken_settings_are_left_alone(self):
        self._install()
        paths.user_settings_file().write_text("{ broken", encoding="utf-8")
        self.assertEqual(installer.repair(), [])
        self.assertEqual(paths.user_settings_file().read_text(encoding="utf-8"), "{ broken")
        paths.user_settings_file().write_text("{}", encoding="utf-8")


class StablePythonTests(unittest.TestCase):
    def _stable(self, executable, base=None):
        with mock.patch.object(sys, "executable", str(executable)), \
                mock.patch.object(sys, "base_prefix", "base"), \
                mock.patch.object(sys, "prefix", "venv" if base else "base"), \
                mock.patch.object(sys, "_base_executable", str(base or executable), create=True):
            return process.stable_python()

    def test_uv_paths(self):
        root = Path(tempfile.mkdtemp(dir=TMP))
        exact = root / "cpython-3.13.4-windows-x86_64-none" / "python.exe"
        link = root / "cpython-3.13-windows-x86_64-none" / "python.exe"
        exact.parent.mkdir()
        exact.touch()
        venv = root / "proj" / ".venv" / "Scripts" / "python.exe"
        self.assertEqual(self._stable(exact), str(exact))
        self.assertEqual(self._stable(venv, base=exact), str(exact), "가상환경 경로를 적으면 안 됩니다")
        link.parent.mkdir()
        link.touch()
        self.assertEqual(self._stable(exact), str(link), "패치 업그레이드에도 유지되는 링크를 씁니다")
        self.assertEqual(self._stable(venv, base=exact), str(link))

    def test_ordinary_python_is_unchanged(self):
        self.assertEqual(self._stable(Path(TMP) / "Python312" / "python.exe"), str(Path(TMP) / "Python312" / "python.exe"))


class RouteTests(unittest.TestCase):
    """조회 실패 시 프록시 전환과, 프록시가 죽었을 때의 복귀."""

    def setUp(self):
        shutil.rmtree(paths.claude_dir(), ignore_errors=True)
        paths.claude_dir().mkdir(parents=True, exist_ok=True)
        self.settings = paths.user_settings_file()
        patcher = mock.patch.object(route, "SETTLE_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: process.stop(config.load()))

    def _install(self, source="auto", env=None, **kwargs):
        self.settings.write_text(json.dumps({"env": env} if env else {}), encoding="utf-8")
        self.port = free_port()
        return installer.install(source=source, autostart=False, port=self.port, **kwargs)

    def _url(self):
        return route.base_url_in(json.loads(self.settings.read_text(encoding="utf-8")))

    def _own(self):
        return f"http://127.0.0.1:{self.port}"

    def test_auto_install_leaves_base_url_alone(self):
        set_reply()
        msgs = self._install()
        self.assertIn("사용량 조회: 성공", msgs)
        self.assertIsNone(self._url())
        self.assertIsNone(process.health(config.load()))

    def test_fallback_after_repeated_failures_and_recovery(self):
        set_reply()
        self._install()
        set_raw_reply("exit")
        cfg = config.load()
        route.refresh(cfg)
        route.refresh(cfg)
        self.assertIsNone(self._url(), "한두 번 실패로는 바꾸지 않습니다")
        route.refresh(cfg)
        self.assertEqual(self._url(), self._own())
        self.assertIsNotNone(process.health(cfg))
        self.assertEqual(route.read_state()["active"], "proxy")
        out = run_hook("user-prompt", {"session_id": "f"})
        self.assertIn("Remote Control", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(run_hook("user-prompt", {"session_id": "f"}), "같은 소식은 한 번만")
        set_reply()
        self.assertTrue(route.refresh(cfg)[0])
        self.assertEqual(self._url(), "https://api.anthropic.com")
        self.assertEqual(route.read_state()["active"], "poll")
        installer.uninstall()
        self.assertIsNone(self._url())

    def test_no_fallback_when_proxy_cannot_help(self):
        for source, reply in (("get_usage", "exit"),
                              ("auto", {"subtype": "success", "response": {"rate_limits_available": False}})):
            with self.subTest(source=source):
                set_raw_reply(reply)
                self._install(source=source, start=False)
                for _ in range(4):
                    route.refresh(config.load())
                self.assertIsNone(self._url())
                self.assertIsNone(process.health(config.load()))

    def test_fallback_does_not_point_to_proxy_that_cannot_start(self):
        set_raw_reply("exit")
        self._install(start=False)
        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", self.port))
            blocker.listen(1)
            with mock.patch.object(process, "start_background", return_value=(False, "포트 사용 중")):
                for _ in range(3):
                    route.refresh(config.load())
        self.assertIsNone(self._url())

    def test_fallback_keeps_unknown_gateway(self):
        set_raw_reply("exit")
        self._install(start=False)
        self.settings.write_text('{"env": {"ANTHROPIC_BASE_URL": "https://new-gw.example"}}', encoding="utf-8")
        for _ in range(3):
            route.refresh(config.load())
        self.assertEqual(self._url(), "https://new-gw.example")

    def test_dead_proxy_is_restarted(self):
        self._install(source="proxy", start=False)
        self.assertIsNone(process.health(config.load()))
        run_hook("user-prompt", {"session_id": "r"}, ANTHROPIC_BASE_URL=self._own())
        self.assertIsNotNone(process.health(config.load()))
        self.assertEqual(self._url(), self._own())

    def test_dead_proxy_that_cannot_restart_reverts_url(self):
        self._install(source="proxy", start=False, env={"ANTHROPIC_BASE_URL": "https://gw.example"})
        cfg = config.load()
        with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": self._own()}), \
                mock.patch.object(process, "start_background", return_value=(False, "x")):
            route.ensure_route(cfg)
        self.assertEqual(self._url(), "https://gw.example")
        self.assertIn("되돌렸습니다", route.read_state()["notice"]["text"])
        # 새 세션을 열 때 프록시가 다시 켜지면 원래 선택(proxy)으로 돌아갑니다.
        route.restore_proxy_if_wanted(cfg)
        self.assertEqual(self._url(), self._own())
        installer.uninstall()
        self.assertEqual(self._url(), "https://gw.example")

    def test_healthy_or_foreign_url_is_untouched(self):
        self._install(source="proxy", start=False)
        cfg = config.load()
        with mock.patch.object(process, "start_background") as start:
            for url in ("https://api.anthropic.com", "http://127.0.0.1:1"):
                with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": url}):
                    route.ensure_route(cfg)
            start.assert_not_called()
        self.assertEqual(self._url(), self._own())

    def test_stop_command_reverts_url_first(self):
        from claude_usage_guard import cli
        self._install(source="proxy")
        self.assertEqual(self._url(), self._own())
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["stop"])
        self.assertEqual(self._url(), "https://api.anthropic.com")
        self.assertIsNone(process.health(config.load()))

    def test_switching_from_proxy_to_auto(self):
        set_reply()
        self._install(source="proxy", start=False)
        installer.install(source="auto", autostart=False)
        self.assertEqual(self._url(), "https://api.anthropic.com")


if __name__ == "__main__":
    unittest.main()
