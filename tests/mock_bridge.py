"""A local mock of the Super phone bridge: Streamable HTTP MCP at /mcp with bearer auth."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = [
    {"name": "run_shell", "description": "Run a shell command (HIGH risk needs confirm=true)",
     "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}, "confirm": {"type": "boolean"}}}},
    {"name": "system_info", "description": "System info", "inputSchema": {"type": "object", "properties": {}}},
]


class MockBridge:
    def __init__(self, token="mock-bridge-token", sse=False, extra_tools=None):
        self.token = token
        self.sse = sse
        self.tools = TOOLS + list(extra_tools or [])
        self.calls = []
        self.auth_headers = []
        self.sessions = set()
        mock = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, status, body=None, ctype="application/json", headers=None):
                data = None
                if body is not None:
                    if mock.sse and ctype == "application/json" and status == 200:
                        data = ("event: message\ndata: " + json.dumps(body) + "\n\n").encode()
                        ctype = "text/event-stream"
                    else:
                        data = json.dumps(body).encode()
                self.send_response(status)
                if data is not None:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data) if data else 0))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                auth = self.headers.get("Authorization", "")
                mock.auth_headers.append(auth)
                if auth != "Bearer " + mock.token:
                    self._send(401, {"error": "unauthorized"})
                    return
                msg = json.loads(raw)
                if "id" not in msg:
                    self._send(202)
                    return
                method = msg.get("method")
                params = msg.get("params") or {}
                rid = msg["id"]
                if method == "initialize":
                    sid = "sess-%d" % (len(mock.sessions) + 1)
                    mock.sessions.add(sid)
                    self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {
                        "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "superuser", "version": "mock"}}},
                        headers={"Mcp-Session-Id": sid})
                    return
                if self.headers.get("Mcp-Session-Id") not in mock.sessions:
                    self._send(400, {"error": "missing session"})
                    return
                if method == "tools/list":
                    res = {"tools": mock.tools}
                elif method == "tools/call":
                    name = params.get("name")
                    args = params.get("arguments") or {}
                    mock.calls.append((name, args))
                    if name == "run_shell" and not args.get("confirm"):
                        res = {"content": [{"type": "text", "text": "approval required: re-run with confirm=true"}], "isError": True}
                    elif name == "run_shell":
                        res = {"content": [{"type": "text", "text": "ran: " + str(args.get("command"))}], "isError": False}
                    elif name == "system_info":
                        res = {"content": [{"type": "text", "text": "{\"os\": \"android\"}"}], "isError": False}
                    elif name == "audit_recent":
                        res = {"content": [{"type": "text", "text": "[{\"event\": \"allow\"}]"}], "isError": False}
                    else:
                        self._send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown tool"}})
                        return
                elif method == "resources/list":
                    res = {"resources": []}
                elif method == "ping":
                    res = {}
                else:
                    self._send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
                    return
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": res})

            def do_DELETE(self):
                mock.sessions.discard(self.headers.get("Mcp-Session-Id"))
                self._send(200)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d/mcp" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
