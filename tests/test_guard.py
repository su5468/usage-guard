"""가짜 API 서버로 프록시·훅·설치를 시험합니다.

실행:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="ug-test-")
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(TMP, "claude")
os.environ.pop("CLAUDE_USAGE_GUARD_HOME", None)
os.environ.pop("ANTHROPIC_BASE_URL", None)

from claude_usage_guard import config, installer, paths, process, proxy, usage  # noqa: E402

SECRET = "sk-ant-oat01-SECRET-TOKEN-SHOULD-NEVER-BE-LOGGED"
RESET_5H = int(time.time()) + 3600
RESET_7D = int(time.time()) + 4 * 86400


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

    def test_refuses_non_loopback_bind(self):
        cfg = config.load()
        cfg["host"] = "0.0.0.0"
        with self.assertRaises(ValueError):
            proxy.make_server(cfg, port=0)


class UsageTests(unittest.TestCase):
    def test_levels(self):
        cfg = config.load()
        now = time.time()
        snap = {"updated_epoch": now, "windows": {
            "five_hour": {"used_percentage": 85.0, "resets_at": now + 600},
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


def run_hook(event: str, payload: dict) -> dict | None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    out = subprocess.run(
        [sys.executable, "-m", "claude_usage_guard", "hook", event],
        input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=20,
    )
    assert out.returncode == 0, out.stderr
    text = out.stdout.decode().strip()
    return json.loads(text) if text else None


class HookTests(unittest.TestCase):
    def _write(self, pct5, pct7=10.0):
        now = time.time()
        usage.write_snapshot({"updated_epoch": now, "status": "allowed", "windows": {
            "five_hour": {"used_percentage": pct5, "resets_at": now + 3600},
            "seven_day": {"used_percentage": pct7, "resets_at": now + 86400},
        }})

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

        installer.install(set_env=True, autostart=False, start=False, port=port)
        installer.install(set_env=True, autostart=False, start=False, port=port)  # 두 번 실행해도 중복 없음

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

    def test_env_toggle(self):
        port = free_port()
        installer.install(set_env=False, autostart=False, start=False, port=port)
        s = json.loads(paths.user_settings_file().read_text(encoding="utf-8"))
        self.assertNotIn("ANTHROPIC_BASE_URL", s.get("env", {}))
        installer.set_env(True)
        s = json.loads(paths.user_settings_file().read_text(encoding="utf-8"))
        self.assertEqual(s["env"]["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{port}")
        installer.uninstall()

    def test_refuses_broken_settings(self):
        settings_path = paths.user_settings_file()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text("{ broken", encoding="utf-8")
        with self.assertRaises(SystemExit):
            installer.install(autostart=False, start=False)
        self.assertEqual(settings_path.read_text(encoding="utf-8"), "{ broken")
        settings_path.unlink()


if __name__ == "__main__":
    unittest.main()
