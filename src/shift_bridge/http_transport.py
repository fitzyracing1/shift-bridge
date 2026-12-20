"""Streamable HTTP transport (MCP 2025-03-26) on the stdlib http.server."""
from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional
from urllib.parse import urlparse

from . import SERVER_NAME, __version__
from .auth import check_bearer
from .protocol import BridgeServer as MCPServer
from .util import dumps, log

MAX_BODY_BYTES = 4 * 1024 * 1024
SESSION_HEADER = "Mcp-Session-Id"
MAX_SESSIONS = 256
SESSION_TTL = 24 * 3600


class BindError(Exception):
    pass


def is_loopback_host(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class _Sessions:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sessions: Dict[str, dict] = {}

    def create(self, registry_factory) -> str:
        sid = secrets.token_urlsafe(24)
        with self.lock:
            now = time.time()
            for k in [k for k, v in self.sessions.items() if now - v["seen"] > SESSION_TTL]:
                del self.sessions[k]
            while len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=lambda k: self.sessions[k]["seen"])
                del self.sessions[oldest]
            self.sessions[sid] = {"server": registry_factory(), "seen": now}
        return sid

    def get(self, sid: str) -> Optional[MCPServer]:
        with self.lock:
            s = self.sessions.get(sid)
            if s is None:
                return None
            s["seen"] = time.time()
            return s["server"]

    def delete(self, sid: str) -> bool:
        with self.lock:
            return self.sessions.pop(sid, None) is not None


class MCPHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, registry_factory, token: Optional[str], require_auth: bool = True,
                 allowed_origins=None):
        host = addr[0]
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__(addr, MCPRequestHandler)
        self.registry_factory = registry_factory
        self.token = token
        self.require_auth = require_auth
        self.sessions = _Sessions()
        self.allowed_origins = allowed_origins


class MCPRequestHandler(BaseHTTPRequestHandler):
    server_version = "shift-bridge/" + __version__
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # log to stderr, never include auth headers
        log("http " + (fmt % args))

    # ---- helpers -------------------------------------------------------
    def _send(self, status: int, body: Optional[bytes] = None, ctype: str = "application/json",
              headers: Optional[dict] = None) -> None:
        self._drain_body()
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body) if body is not None else 0))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body is not None and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj, headers: Optional[dict] = None) -> None:
        self._send(status, dumps(obj).encode("utf-8"), "application/json", headers)

    def _rpc_error(self, status: int, code: int, message: str, headers: Optional[dict] = None) -> None:
        self._json(status, {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}, headers)

    def _drain_body(self) -> None:
        """Consume an unread request body so a kept-alive connection stays in sync."""
        if getattr(self, "_body_consumed", False):
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked" or length > MAX_BODY_BYTES:
            self.close_connection = True
            return
        while length > 0:
            chunk = self.rfile.read(min(65536, length))
            if not chunk:
                break
            length -= len(chunk)

    def _path(self) -> str:
        return urlparse(self.path).path.rstrip("/") or "/"

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        srv: MCPHTTPServer = self.server  # type: ignore
        if srv.allowed_origins and origin in srv.allowed_origins:
            return True
        try:
            host = urlparse(origin).hostname or ""
        except ValueError:
            return False
        return is_loopback_host(host)

    def _authorized(self) -> bool:
        srv: MCPHTTPServer = self.server  # type: ignore
        if not srv.require_auth:
            return True
        return check_bearer(self.headers.get("Authorization"), srv.token or "")

    def _guard(self) -> bool:
        if not self._origin_ok():
            self._rpc_error(403, -32000, "Forbidden: Origin not allowed")
            return False
        if not self._authorized():
            self._rpc_error(401, -32001, "Unauthorized: missing or invalid bearer token",
                            {"WWW-Authenticate": 'Bearer realm="shift-bridge"'})
            return False
        return True

    # ---- methods -------------------------------------------------------
    def handle_one_request(self):
        self._body_consumed = False
        super().handle_one_request()

    def do_GET(self):
        self._body_consumed = True
        path = self._path()
        if path == "/health":
            self._json(200, {"ok": True, "server": SERVER_NAME, "version": __version__})
            return
        if path != "/mcp":
            self._json(404, {"error": "not_found"})
            return
        if not self._guard():
            return
        # This server does not push server-initiated messages, so no SSE stream.
        self._rpc_error(405, -32000, "Method Not Allowed: this server offers no SSE stream; use POST",
                        {"Allow": "POST, DELETE"})

    def do_DELETE(self):
        self._body_consumed = True
        if self._path() != "/mcp":
            self._json(404, {"error": "not_found"})
            return
        if not self._guard():
            return
        sid = self.headers.get(SESSION_HEADER)
        if not sid:
            self._rpc_error(400, -32600, "Bad Request: missing Mcp-Session-Id")
            return
        srv: MCPHTTPServer = self.server  # type: ignore
        if srv.sessions.delete(sid):
            self._send(200)
        else:
            self._rpc_error(404, -32001, "Session not found")

    def do_POST(self):
        if self._path() != "/mcp":
            self._json(404, {"error": "not_found"})
            # drain body to keep connection sane
            return
        if not self._guard():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and ctype != "application/json":
            self._rpc_error(415, -32600, "Unsupported Media Type: expected application/json")
            return
        accept = self.headers.get("Accept")
        if accept and "application/json" not in accept and "*/*" not in accept:
            self._rpc_error(406, -32600, "Not Acceptable: client must accept application/json")
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._rpc_error(400, -32600, "Bad Request: invalid Content-Length")
            return
        if length > MAX_BODY_BYTES:
            self._rpc_error(413, -32600, "Payload Too Large")
            self.close_connection = True
            return
        body = self.rfile.read(length) if length > 0 else b""
        self._body_consumed = True
        srv: MCPHTTPServer = self.server  # type: ignore

        try:
            msg = json.loads(body.decode("utf-8")) if body.strip() else None
            parse_ok = msg is not None
        except (ValueError, UnicodeDecodeError):
            msg, parse_ok = None, False
        if not parse_ok:
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return

        is_init = isinstance(msg, dict) and msg.get("method") == "initialize"
        sid = self.headers.get(SESSION_HEADER)
        headers = {}
        if is_init:
            new_sid = srv.sessions.create(srv.registry_factory)
            mcp = srv.sessions.get(new_sid)
            headers[SESSION_HEADER] = new_sid
        else:
            if not sid:
                self._rpc_error(400, -32600, "Bad Request: missing Mcp-Session-Id (initialize first)")
                return
            mcp = srv.sessions.get(sid)
            if mcp is None:
                self._rpc_error(404, -32001, "Session not found or terminated")
                return
        resp, _ = mcp.handle_message(msg)
        if resp is None:
            self._send(202, None, headers=headers)
            return
        self._json(200, resp, headers)

    def do_PUT(self):
        self._rpc_error(405, -32000, "Method Not Allowed", {"Allow": "GET, POST, DELETE"})

    do_PATCH = do_PUT


def make_http_server(host: str, port: int, server_factory, token: Optional[str],
                     require_auth: bool = True, allow_remote_bind: bool = False,
                     allowed_origins=None) -> MCPHTTPServer:
    if not is_loopback_host(host) and not allow_remote_bind:
        raise BindError(
            "refusing to bind non-loopback host %r; pass --allow-remote-bind to override "
            "(only behind a trusted tunnel or network)" % host
        )
    if require_auth and not token:
        raise BindError("HTTP transport requires a bearer token")
    return MCPHTTPServer((host, port), server_factory, token, require_auth, allowed_origins)


def serve_http(httpd: MCPHTTPServer) -> int:
    host, port = httpd.server_address[:2]
    log("Streamable HTTP listening on http://%s:%s/mcp (auth %s)" % (
        host, port, "required" if httpd.require_auth else "DISABLED"))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
