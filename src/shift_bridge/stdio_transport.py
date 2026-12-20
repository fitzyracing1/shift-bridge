"""Newline-delimited JSON-RPC over stdin/stdout."""
from __future__ import annotations

import sys
from typing import BinaryIO, Optional

from .protocol import BridgeServer as MCPServer
from .util import dumps, log

MAX_LINE_BYTES = 8 * 1024 * 1024


def serve_stdio(server: MCPServer, stdin: Optional[BinaryIO] = None, stdout: Optional[BinaryIO] = None) -> int:
    inp = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    log("stdio transport ready")
    while True:
        line = inp.readline(MAX_LINE_BYTES + 1)
        if not line:
            break
        if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
            # discard the rest of the oversized line
            while True:
                rest = inp.readline(MAX_LINE_BYTES)
                if not rest or rest.endswith(b"\n"):
                    break
            _write(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: message too large"}})
            continue
        if not line.strip():
            continue
        try:
            resp, _ = server.handle_bytes(line)
        except Exception as exc:  # pragma: no cover
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "Internal error: %s" % exc.__class__.__name__}}
        if resp is not None:
            _write(out, resp)
    log("stdin closed; exiting")
    return 0


def _write(out: BinaryIO, obj) -> None:
    out.write(dumps(obj).encode("utf-8") + b"\n")
    out.flush()
