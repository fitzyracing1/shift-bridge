"""Client for the upstream Super phone bridge (MCP Streamable HTTP at /mcp).

The Super phone bridge (fitzyracing1/Super branch try/phone-bridge, `superuser --http`)
listens on 127.0.0.1:8765 and serves MCP over Streamable HTTP at /mcp. Every request
must carry `Authorization: Bearer <token>`; the token lives in ~/.superuser/token
(or the file named by SUPERUSER_TOKEN_FILE). This module never logs the token.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Optional, Tuple

DEFAULT_UPSTREAM = "http://127.0.0.1:8765/mcp"


class UpstreamError(Exception):
    def __init__(self, message: str, code: str = "bridge_error", status: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status

    def to_dict(self) -> dict:
        d = {"error": self.code, "message": str(self)}
        if self.status is not None:
            d["status"] = self.status
        if self.code == "bridge_unreachable":
            d["hint"] = ("Start the phone bridge in Termux: AI_DEFENSE_ENABLED=false superuser --http "
                         "(listens on 127.0.0.1:8765).")
        elif self.code == "bridge_unauthorized":
            d["hint"] = ("The bridge rejected the bearer token. Check ~/.superuser/token on the phone "
                         "or set SUPER_PHONE_TOKEN.")
        elif self.code == "bridge_token_missing":
            d["hint"] = "No bridge token found. Start the bridge once to create ~/.superuser/token, or set SUPER_PHONE_TOKEN."
        return d


def default_token_file() -> str:
    env = os.environ.get("SUPERUSER_TOKEN_FILE")
    return os.path.expanduser(env) if env else os.path.join(os.path.expanduser("~"), ".superuser", "token")


def load_bridge_token(token_file: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Return (token, source description). Never returns the token in the source string.

    Order: explicit token file, $SUPER_PHONE_TOKEN, $SUPERUSER_TOKEN_FILE or ~/.superuser/token.
    """
    if token_file:
        try:
            with open(os.path.expanduser(token_file), "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            return (val or None), "token file"
        except OSError:
            return None, "token file (unreadable)"
    env = os.environ.get("SUPER_PHONE_TOKEN")
    if env and env.strip():
        return env.strip(), "SUPER_PHONE_TOKEN"
    path = default_token_file()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        return (val or None), path
    except OSError:
        return None, path + " (not found)"


def normalize_upstream(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.endswith("/mcp"):
        url += "/mcp"
    return url


def _parse(ctype: str, raw: bytes) -> Any:
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in (ctype or ""):
        messages = []
        data_lines = []
        for line in text.splitlines() + [""]:
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                try:
                    messages.append(json.loads("\n".join(data_lines)))
                except ValueError:
                    pass
                data_lines = []
        for m in messages:
            if isinstance(m, dict) and ("result" in m or "error" in m):
                return m
        return messages[0] if messages else None
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


class UpstreamClient:
    """Minimal MCP client for one upstream Streamable HTTP session."""

    def __init__(self, url: str = DEFAULT_UPSTREAM, token: Optional[str] = None, timeout: float = 60.0,
                 protocol_version: str = "2025-03-26") -> None:
        self.url = normalize_upstream(url)
        self._token = token
        self.timeout = timeout
        self.protocol_version = protocol_version
        self.session_id: Optional[str] = None
        self.initialized = False
        self.server_info: Optional[dict] = None
        self.capabilities: Optional[dict] = None
        self._next_id = 1000

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self._token:
            h["Authorization"] = "Bearer " + self._token
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.initialized:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    def _send(self, message: dict) -> Tuple[int, Any, Optional[str]]:
        if not self._token:
            raise UpstreamError("no bridge token available", "bridge_token_missing")
        data = json.dumps(message).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, method="POST")
        for k, v in self._headers().items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(8 << 20)
                return resp.status, _parse(resp.headers.get("Content-Type", ""), raw), resp.headers.get("Mcp-Session-Id")
        except urllib.error.HTTPError as exc:
            raw = exc.read(1 << 20) if hasattr(exc, "read") else b""
            if exc.code == 401:
                raise UpstreamError("bridge returned 401 unauthorized", "bridge_unauthorized", 401)
            if exc.code == 404 and self.session_id:
                # session expired upstream
                self.session_id = None
                self.initialized = False
                raise UpstreamError("bridge session expired", "bridge_session_expired", 404)
            return exc.code, _parse(exc.headers.get("Content-Type", "") if exc.headers else "", raw), None
        except urllib.error.URLError as exc:
            raise UpstreamError("phone bridge is not reachable at %s (%s)" % (self.url, exc.reason), "bridge_unreachable")
        except (OSError, TimeoutError) as exc:
            raise UpstreamError("phone bridge connection failed: %s" % exc, "bridge_unreachable")

    def initialize(self) -> dict:
        self.session_id = None
        self.initialized = False
        status, body, sid = self._send({
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": self.protocol_version, "capabilities": {},
                       "clientInfo": {"name": "shift-bridge", "version": "0.1.0"}},
        })
        if not isinstance(body, dict) or "result" not in body:
            raise UpstreamError("bridge initialize failed (HTTP %s)" % status, "bridge_bad_response", status)
        self.session_id = sid
        result = body["result"]
        self.server_info = result.get("serverInfo")
        self.capabilities = result.get("capabilities")
        if isinstance(result.get("protocolVersion"), str):
            self.protocol_version = result["protocolVersion"]
        self.initialized = True
        try:
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except UpstreamError:
            pass
        return result

    def request(self, method: str, params: Optional[dict] = None) -> dict:
        """Forward a JSON-RPC request upstream and return the upstream response object."""
        if not self.initialized:
            self.initialize()
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            status, body, _ = self._send(msg)
        except UpstreamError as exc:
            if exc.code == "bridge_session_expired":
                self.initialize()
                status, body, _ = self._send(msg)
            else:
                raise
        if not isinstance(body, dict):
            raise UpstreamError("bridge returned a non-JSON-RPC response (HTTP %s)" % status, "bridge_bad_response", status)
        return body

    def close(self) -> None:
        if self.session_id and self._token:
            req = urllib.request.Request(self.url, method="DELETE")
            for k, v in self._headers().items():
                req.add_header(k, v)
            try:
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
        self.session_id = None
        self.initialized = False
