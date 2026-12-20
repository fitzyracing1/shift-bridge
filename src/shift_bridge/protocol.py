"""MCP server that proxies to the upstream Super phone bridge and adds helper tools."""
from __future__ import annotations

import json
from typing import Any, Optional, Tuple

from . import SERVER_NAME, __version__
from .upstream import UpstreamClient, UpstreamError

SUPPORTED_VERSIONS = ["2025-03-26", "2024-11-05"]
LATEST_VERSION = SUPPORTED_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

FORWARD_METHODS = {
    "tools/list", "tools/call", "resources/list", "resources/read", "resources/templates/list",
    "prompts/list", "prompts/get", "completion/complete", "logging/setLevel",
}

HELPER_TOOLS = [
    {
        "name": "bridge_status",
        "description": "Check whether the Super phone bridge is reachable and authenticated; returns upstream serverInfo and capabilities. Never returns the token.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "bridge_pending_approvals",
        "description": "Best-effort passthrough: if the upstream bridge exposes an approvals/pending tool or resource, return it; otherwise explain that approvals are handled by the bridge itself.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "bridge_audit_log",
        "description": "Best-effort passthrough: if the upstream bridge exposes an audit tool or resource, return recent audit entries; otherwise explain how to read the bridge audit log on the phone.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
]
HELPER_NAMES = {t["name"] for t in HELPER_TOOLS}


def make_error(id_: Any, code: int, message: str, data: Any = None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


def make_result(id_: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def tool_error(err: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(err, indent=2)}], "structuredContent": err, "isError": True}


def tool_ok(data: Any) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}],
            "structuredContent": data if isinstance(data, dict) else {"items": data}, "isError": False}


class BridgeServer:
    def __init__(self, upstream_factory) -> None:
        self.upstream_factory = upstream_factory
        self.upstream: Optional[UpstreamClient] = None
        self.initialized = False

    def _client(self) -> UpstreamClient:
        if self.upstream is None:
            self.upstream = self.upstream_factory()
        return self.upstream

    # ---- parsing (same JSON-RPC rules as a normal MCP server) ----------
    def handle_bytes(self, raw: bytes) -> Tuple[Optional[Any], bool]:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return make_error(None, PARSE_ERROR, "Parse error"), False
        return self.handle_message(msg)

    def handle_message(self, msg: Any) -> Tuple[Optional[Any], bool]:
        if isinstance(msg, list):
            if not msg:
                return make_error(None, INVALID_REQUEST, "Invalid Request: empty batch"), False
            out = []
            for item in msg:
                r, _ = self._single(item)
                if r is not None:
                    out.append(r)
            return (out or None), not out
        return self._single(msg)

    def _single(self, msg: Any) -> Tuple[Optional[dict], bool]:
        if not isinstance(msg, dict):
            return make_error(None, INVALID_REQUEST, "Invalid Request: expected an object"), False
        has_id = "id" in msg
        id_ = msg.get("id")
        if msg.get("jsonrpc") != "2.0":
            return make_error(id_ if has_id else None, INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'"), False
        if "method" not in msg:
            if "result" in msg or "error" in msg:
                return None, True
            return make_error(id_ if has_id else None, INVALID_REQUEST, "Invalid Request: missing method"), False
        method = msg["method"]
        if not isinstance(method, str):
            return make_error(id_ if has_id else None, INVALID_REQUEST, "Invalid Request: method must be a string"), False
        if not has_id:
            if method == "notifications/initialized":
                self.initialized = True
            return None, True
        params = msg.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return make_error(id_, INVALID_PARAMS, "Invalid params: params must be an object"), False
        try:
            return self._dispatch(id_, method, params), False
        except Exception as exc:  # pragma: no cover
            return make_error(id_, INTERNAL_ERROR, "Internal error: %s" % exc.__class__.__name__), False

    # ---- dispatch --------------------------------------------------------
    def _dispatch(self, id_: Any, method: str, params: dict) -> dict:
        if method == "initialize":
            req = params.get("protocolVersion")
            version = req if req in SUPPORTED_VERSIONS else LATEST_VERSION
            return make_result(id_, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False},
                                  "prompts": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": ("Proxy to the Super phone bridge. Tools from the bridge are listed as-is and calls are "
                                  "forwarded unchanged, so the bridge's approvals, guardrails and audit log still apply. "
                                  "Helper tools: bridge_status, bridge_pending_approvals, bridge_audit_log."),
            })
        if method == "ping":
            return make_result(id_, {})
        if method == "tools/list":
            return self._tools_list(id_, params)
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return make_error(id_, INVALID_PARAMS, "Invalid params: 'name' must be a non-empty string")
            if name in HELPER_NAMES:
                return make_result(id_, self._helper(name, params.get("arguments") or {}))
            return self._forward(id_, method, params)
        if method in FORWARD_METHODS:
            return self._forward(id_, method, params)
        if method.startswith("notifications/"):
            return make_error(id_, INVALID_REQUEST, "Invalid Request: %s must be a notification" % method)
        return make_error(id_, METHOD_NOT_FOUND, "Method not found: %s" % method)

    def _forward(self, id_: Any, method: str, params: dict) -> dict:
        try:
            up = self._client().request(method, params)
        except UpstreamError as exc:
            if method == "tools/call":
                # surface bridge outages as a tool error result so clients can show the hint
                return make_result(id_, tool_error(exc.to_dict()))
            if method in ("resources/list", "prompts/list", "resources/templates/list") and exc.code in ("bridge_unreachable",):
                key = {"resources/list": "resources", "prompts/list": "prompts", "resources/templates/list": "resourceTemplates"}[method]
                return make_result(id_, {key: []})
            return make_error(id_, INTERNAL_ERROR, "Upstream bridge error: %s" % exc, exc.to_dict())
        if "error" in up:
            err = up["error"] if isinstance(up["error"], dict) else {"code": INTERNAL_ERROR, "message": str(up["error"])}
            return {"jsonrpc": "2.0", "id": id_, "error": err}
        return make_result(id_, up.get("result"))

    def _tools_list(self, id_: Any, params: dict) -> dict:
        tools = []
        warning = None
        try:
            up = self._client().request("tools/list", params)
            if "result" in up and isinstance(up["result"], dict):
                tools = list(up["result"].get("tools") or [])
            elif "error" in up:
                warning = up["error"]
        except UpstreamError as exc:
            warning = exc.to_dict()
        names = {t.get("name") for t in tools if isinstance(t, dict)}
        tools = [t for t in tools if isinstance(t, dict)] + [dict(h) for h in HELPER_TOOLS if h["name"] not in names]
        result = {"tools": tools}
        if warning is not None:
            result["_meta"] = {"shift-bridge/upstream_error": warning}
        return make_result(id_, result)

    # ---- helpers ---------------------------------------------------------
    def _helper(self, name: str, args: dict) -> dict:
        client = self._client()
        if name == "bridge_status":
            info = {"upstream_url": client.url, "token_configured": bool(client._token)}
            try:
                res = client.initialize()
                info.update({"reachable": True, "authenticated": True, "serverInfo": res.get("serverInfo"),
                             "protocolVersion": res.get("protocolVersion"), "capabilities": res.get("capabilities")})
                return tool_ok(info)
            except UpstreamError as exc:
                info.update({"reachable": exc.code != "bridge_unreachable", "authenticated": False})
                info.update(exc.to_dict())
                return tool_error(info)
        if name == "bridge_pending_approvals":
            return self._passthrough_named(("approval", "pending"), None)
        if name == "bridge_audit_log":
            limit = args.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int):
                return tool_error({"error": "invalid_arguments", "message": "limit must be an integer"})
            return self._passthrough_named(("audit",), {"limit": limit})
        return tool_error({"error": "unknown_helper"})

    def _passthrough_named(self, keywords, call_args) -> dict:
        try:
            up = self._client().request("tools/list", {})
            tools = (up.get("result") or {}).get("tools") or []
            for t in tools:
                n = str(t.get("name", "")).lower()
                if any(k in n for k in keywords) and n not in HELPER_NAMES:
                    res = self._client().request("tools/call", {"name": t["name"], "arguments": call_args or {}})
                    if "result" in res:
                        return res["result"]
                    return tool_error({"error": "upstream_error", "upstream": res.get("error")})
            res = self._client().request("resources/list", {})
            for r in (res.get("result") or {}).get("resources") or []:
                blob = (str(r.get("uri", "")) + " " + str(r.get("name", ""))).lower()
                if any(k in blob for k in keywords):
                    rr = self._client().request("resources/read", {"uri": r["uri"]})
                    if "result" in rr:
                        return tool_ok({"resource": r["uri"], "contents": rr["result"].get("contents")})
        except UpstreamError as exc:
            return tool_error(exc.to_dict())
        return tool_ok({
            "available": False,
            "message": ("The upstream bridge does not expose a %s tool or resource. The Super phone bridge enforces "
                         "approvals itself (HIGH risk calls need confirm=true) and writes its own append-only audit log "
                         "on the phone; nothing is bypassed by shift-bridge.") % "/".join(keywords),
        })
