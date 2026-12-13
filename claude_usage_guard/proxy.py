"""로컬 중계 프록시.

Claude Code ──(http)──▶ 127.0.0.1:8787 ──(https)──▶ api.anthropic.com

- 요청과 응답은 그대로 넘깁니다. 응답 본문은 받는 즉시 흘려보내서 스트리밍이 끊기지 않게 합니다.
- 응답 헤더에서 사용량 값만 뽑아 usage.json에 씁니다.
- 로그에는 메서드, 경로, 상태 코드, 걸린 시간만 남깁니다. 요청 헤더(로그인 토큰)와 본문은 절대 남기지 않습니다.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import socket
import socketserver
import ssl
import threading
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from . import __version__, config, paths, usage
from .fsutil import code_fingerprint
from .logutil import get_logger

CONTROL_PREFIX = "/__usage_guard"
CONTROL_HEADER = "X-Usage-Guard"  # 웹페이지는 이 헤더를 마음대로 붙일 수 없습니다 (CORS 사전 확인에서 막힘).
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "expect",
}
CHUNK = 64 * 1024
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class GuardServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows에서는 켜면 두 프로세스가 같은 포트를 잡을 수 있습니다.
    # macOS/Linux에서는 꺼 두면 재시작 직후 한동안 포트를 다시 열 수 없습니다.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, upstream: str, timeout: float, logger: logging.Logger):
        super().__init__(address, Handler)
        parts = urlsplit(upstream)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"upstream 주소가 올바르지 않습니다: {upstream}")
        self.upstream = upstream
        self.up_scheme = parts.scheme
        self.up_host = parts.hostname
        self.up_port = parts.port or (443 if parts.scheme == "https" else 80)
        self.up_netloc = parts.netloc
        self.up_base_path = parts.path.rstrip("/")
        self.up_timeout = timeout
        self.ssl_context = ssl.create_default_context() if parts.scheme == "https" else None
        self.logger = logger
        self.snapshot_lock = threading.Lock()
        self.started_at = time.time()
        self.fingerprint = code_fingerprint()

    def server_bind(self) -> None:
        # HTTPServer는 여기서 컴퓨터 이름을 조회하는데(getfqdn), macOS에서는 몇 초씩 걸려
        # 프록시가 제때 켜지지 않습니다. 이 이름은 쓰지 않으므로 조회하지 않습니다.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        """연결 끊김은 흔한 일이라 무시하고, 나머지는 종류만 기록합니다 (내용은 남기지 않음)."""
        exc_type = sys.exc_info()[0]
        if exc_type and not issubclass(exc_type, (ConnectionError, socket.timeout)):
            self.logger.warning("요청 처리 중 오류: %s", exc_type.__name__)

    def _system_proxy(self) -> tuple[str, int, dict] | None:
        """HTTPS_PROXY 같은 시스템 프록시(회사망 등)를 쓰고 있으면 그 경유 정보를 돌려줍니다."""
        if self.up_scheme != "https" or urllib.request.proxy_bypass(self.up_host):
            return None
        proxy_url = urllib.request.getproxies().get("https")
        if not proxy_url:
            return None
        parts = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
        if not parts.hostname:
            return None
        headers = {}
        if parts.username:
            cred = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(cred).decode()
        return parts.hostname, parts.port or 8080, headers

    def new_upstream_connection(self) -> http.client.HTTPConnection:
        if self.up_scheme == "https":
            via = self._system_proxy()
            if via:
                host, port, headers = via
                conn = http.client.HTTPSConnection(host, port, timeout=self.up_timeout, context=self.ssl_context)
                conn.set_tunnel(self.up_host, self.up_port, headers=headers)
                return conn
            return http.client.HTTPSConnection(
                self.up_host, self.up_port, timeout=self.up_timeout, context=self.ssl_context
            )
        return http.client.HTTPConnection(self.up_host, self.up_port, timeout=self.up_timeout)

    def record_usage(self, headers) -> None:
        # 기록은 부가 기능입니다. 무엇이 잘못되든 응답 전달을 막으면 안 됩니다.
        try:
            snap = usage.extract(headers)
            if snap is None:
                return
            with self.snapshot_lock:
                usage.write_snapshot(usage.merge(usage.read_snapshot(), snap))
        except Exception as exc:
            self.logger.warning("사용량 기록 실패: %r", exc)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"usage-guard/{__version__}"
    server: GuardServer

    # 기본 접속 로그는 끕니다 (아래에서 필요한 것만 남김).
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self): self._dispatch()
    def do_POST(self): self._dispatch()
    def do_PUT(self): self._dispatch()
    def do_PATCH(self): self._dispatch()
    def do_DELETE(self): self._dispatch()
    def do_HEAD(self): self._dispatch()
    def do_OPTIONS(self): self._dispatch()

    # ---- 내부 제어용 주소 -------------------------------------------------
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _control_allowed(self) -> bool:
        """웹페이지(CSRF, DNS 리바인딩)가 제어 주소를 부르는 것을 막습니다."""
        try:
            host = urlsplit("//" + (self.headers.get("Host") or "")).hostname
        except ValueError:
            return False
        if host not in LOOPBACK or self.headers.get("Origin"):
            return False
        return self.command in ("GET", "HEAD") or self.headers.get(CONTROL_HEADER) is not None

    def _control(self) -> None:
        self._read_body()
        if not self._control_allowed():
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return
        action = self.path[len(CONTROL_PREFIX):].strip("/").split("?")[0]
        if action == "health":
            self._send_json(200, {
                "ok": True, "pid": os.getpid(), "version": __version__,
                "upstream": self.server.upstream, "uptime_seconds": int(time.time() - self.server.started_at),
                "fingerprint": self.server.fingerprint, "upstream_timeout": self.server.up_timeout,
            })
        elif action == "shutdown" and self.command == "POST":
            self._send_json(200, {"ok": True, "stopping": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self._send_json(404, {"ok": False, "error": "unknown control action"})

    # ---- 중계 ---------------------------------------------------------
    def _read_body(self) -> bytes | None:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            while True:
                size_line = self.rfile.readline(65537)
                size = int(size_line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    # 트레일러 헤더를 빈 줄까지 버립니다.
                    while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline(65537)
            return b"".join(chunks)
        length = self.headers.get("Content-Length")
        if length:
            return self.rfile.read(int(length))
        return None

    def _dispatch(self) -> None:
        if self.client_address[0] not in LOOPBACK and not self.client_address[0].startswith("127."):
            self._send_json(403, {"ok": False, "error": "loopback only"})
            return
        if self.path.startswith(CONTROL_PREFIX):
            self._control()
            return
        self._relay()

    def _relay(self) -> None:
        srv = self.server
        started = time.monotonic()
        body = self._read_body()

        out_headers: list[tuple[str, str]] = []
        for key, value in self.headers.items():
            low = key.lower()
            if low in HOP_BY_HOP or low in ("host", "content-length"):
                continue
            out_headers.append((key, value))
        out_headers.append(("Host", srv.up_netloc))
        if body is not None:
            out_headers.append(("Content-Length", str(len(body))))

        conn = srv.new_upstream_connection()
        try:
            conn.putrequest(self.command, srv.up_base_path + self.path, skip_host=True, skip_accept_encoding=True)
            for key, value in out_headers:
                conn.putheader(key, value)
            conn.endheaders(message_body=body)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            srv.logger.warning("%s %s -> 업스트림 연결 실패: %s", self.command, self.path.split("?")[0], exc)
            self._send_json(502, {
                "type": "error",
                "error": {"type": "api_error", "message": f"usage-guard: upstream unreachable ({exc})"},
            })
            return

        try:
            resp_headers = resp.getheaders()
            srv.record_usage(resp_headers)
            self._stream_back(resp, resp_headers)
            srv.logger.info(
                "%s %s -> %s (%.0fms)", self.command, self.path.split("?")[0], resp.status,
                (time.monotonic() - started) * 1000,
            )
        except (OSError, http.client.HTTPException) as exc:
            # 클라이언트가 중간에 끊었거나 (사용자가 취소 등) 업스트림이 멈추거나 끊긴 경우.
            # 연결을 닫아야 클라이언트가 나머지를 기다리지 않고 바로 실패를 압니다.
            self.close_connection = True
            srv.logger.info("%s %s -> 스트림 중단: %s", self.command, self.path.split("?")[0], type(exc).__name__)
        finally:
            conn.close()

    def _stream_back(self, resp: http.client.HTTPResponse, resp_headers) -> None:
        no_body = self.command == "HEAD" or resp.status in (204, 304) or 100 <= resp.status < 200
        length = resp.getheader("Content-Length")
        upstream_chunked = "chunked" in (resp.getheader("Transfer-Encoding") or "").lower()
        use_length = length is not None and not upstream_chunked

        # send_response()는 Server와 Date를 덧붙여 업스트림 것과 겹치므로 쓰지 않습니다.
        self.send_response_only(resp.status, resp.reason)
        for key, value in resp_headers:
            low = key.lower()
            if low in HOP_BY_HOP or low == "content-length":
                continue
            self.send_header(key, value)
        if no_body:
            if length is not None:
                self.send_header("Content-Length", length)
            self.end_headers()
            return
        if use_length:
            self.send_header("Content-Length", length)
        else:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

        received = 0
        while True:
            data = resp.read1(CHUNK)
            if not data:
                break
            received += len(data)
            if use_length:
                self.wfile.write(data)
            else:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()
        if use_length and received < int(length):
            raise http.client.IncompleteRead(b"", int(length) - received)
        if not use_length:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()


def make_server(cfg: dict, port: int | None = None) -> GuardServer:
    host = cfg["host"]
    if host not in LOOPBACK and not str(host).startswith("127."):
        raise ValueError("보안을 위해 프록시는 127.0.0.1에서만 열 수 있습니다.")
    logger = get_logger()
    return GuardServer(
        (host, cfg["port"] if port is None else port),
        cfg["upstream"],
        float(cfg.get("upstream_timeout_seconds", 600)),
        logger,
    )


def serve_forever(cfg: dict) -> int:
    """포그라운드 실행. pid 파일을 쓰고, 종료할 때 지웁니다."""
    logger = get_logger()
    for problem in config.load_checked()[1]:
        logger.warning("%s", problem)
    try:
        server = make_server(cfg)
    except OSError as exc:
        logger.error("프록시를 열 수 없습니다 (%s:%s): %s", cfg["host"], cfg["port"], exc)
        print(f"프록시를 열 수 없습니다 ({cfg['host']}:{cfg['port']}): {exc}")
        return 1
    pid_path = paths.pid_file()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    logger.info("프록시 시작: %s:%s -> %s (pid %s)", cfg["host"], cfg["port"], cfg["upstream"], os.getpid())
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
        logger.info("프록시 종료 (pid %s)", os.getpid())
    return 0
