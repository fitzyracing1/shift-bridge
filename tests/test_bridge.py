import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

from mock_bridge import MockBridge  # noqa: E402
from shift_bridge.http_transport import make_http_server  # noqa: E402
from shift_bridge.protocol import BridgeServer  # noqa: E402
from shift_bridge.upstream import UpstreamClient, load_bridge_token  # noqa: E402

MOCK_TOKEN = "mock-bridge-token"


def rpc(i, method, params=None):
    m = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        m["params"] = params
    return m


def text(result):
    return json.loads(result["content"][0]["text"])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("SUPER_PHONE_TOKEN", "SUPERUSER_TOKEN_FILE", "HOME", "SHIFT_BRIDGE_CONFIG_DIR")}
        os.environ["HOME"] = self.tmp.name
        os.environ.pop("SUPER_PHONE_TOKEN", None)
        os.environ.pop("SUPERUSER_TOKEN_FILE", None)
        os.environ["SHIFT_BRIDGE_CONFIG_DIR"] = os.path.join(self.tmp.name, "cfg")

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def server_for(self, url, token=MOCK_TOKEN):
        return BridgeServer(lambda: UpstreamClient(url, token, timeout=5))


class TokenTests(Base):
    def test_token_sources_and_order(self):
        tok, src = load_bridge_token()
        self.assertIsNone(tok)
        os.makedirs(os.path.join(self.tmp.name, ".superuser"))
        with open(os.path.join(self.tmp.name, ".superuser", "token"), "w") as fh:
            fh.write("file-token\n")
        self.assertEqual(load_bridge_token()[0], "file-token")
        os.environ["SUPER_PHONE_TOKEN"] = "env-token"
        self.assertEqual(load_bridge_token(), ("env-token", "SUPER_PHONE_TOKEN"))
        p = os.path.join(self.tmp.name, "explicit")
        with open(p, "w") as fh:
            fh.write("explicit-token")
        self.assertEqual(load_bridge_token(p)[0], "explicit-token")


class ProxyTests(Base):
    def test_stdio_proxy_lists_and_forwards_with_bearer(self):
        with MockBridge() as mb:
            msgs = [
                rpc(1, "initialize", {"protocolVersion": "2024-11-05"}),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                rpc(2, "tools/list"),
                rpc(3, "tools/call", {"name": "run_shell", "arguments": {"command": "id"}}),
                rpc(4, "tools/call", {"name": "run_shell", "arguments": {"command": "id", "confirm": True}}),
                rpc(5, "tools/call", {"name": "bridge_status"}),
                rpc(6, "tools/call", {"name": "bridge_pending_approvals"}),
                rpc(7, "ping"),
                "{bad",
                rpc(8, "nope"),
            ]
            env = dict(os.environ, PYTHONPATH=SRC, SUPER_PHONE_TOKEN=MOCK_TOKEN)
            p = subprocess.run([sys.executable, "-m", "shift_bridge", "serve", "--upstream", mb.url],
                               input="".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in msgs),
                               capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn(MOCK_TOKEN, p.stdout)
            self.assertNotIn(MOCK_TOKEN, p.stderr)
            out = {m.get("id"): m for m in (json.loads(l) for l in p.stdout.splitlines() if l.strip())}
            self.assertEqual(len(out), 9)
            self.assertEqual(out[1]["result"]["protocolVersion"], "2024-11-05")
            self.assertEqual(out[1]["result"]["serverInfo"]["name"], "shift-bridge")
            names = [t["name"] for t in out[2]["result"]["tools"]]
            for n in ("run_shell", "system_info", "bridge_status", "bridge_pending_approvals", "bridge_audit_log"):
                self.assertIn(n, names)
            # approval passthrough: upstream's refusal is returned unchanged
            self.assertTrue(out[3]["result"]["isError"])
            self.assertIn("approval required", out[3]["result"]["content"][0]["text"])
            self.assertFalse(out[4]["result"]["isError"])
            self.assertIn("ran: id", out[4]["result"]["content"][0]["text"])
            st = text(out[5]["result"])
            self.assertTrue(st["reachable"])
            self.assertEqual(st["serverInfo"]["name"], "superuser")
            self.assertFalse(text(out[6]["result"])["available"])
            self.assertEqual(out[7]["result"], {})
            self.assertEqual(out[None]["error"]["code"], -32700)
            self.assertEqual(out[8]["error"]["code"], -32601)
            self.assertTrue(mb.auth_headers)
            self.assertTrue(all(h == "Bearer " + MOCK_TOKEN for h in mb.auth_headers))
            self.assertIn(("run_shell", {"command": "id"}), mb.calls)

    def test_sse_upstream(self):
        with MockBridge(sse=True) as mb:
            s = self.server_for(mb.url)
            r = s.handle_message(rpc(1, "tools/list"))[0]
            self.assertIn("run_shell", [t["name"] for t in r["result"]["tools"]])

    def test_audit_passthrough_when_upstream_has_tool(self):
        extra = [{"name": "audit_recent", "description": "audit", "inputSchema": {"type": "object"}}]
        with MockBridge(extra_tools=extra) as mb:
            s = self.server_for(mb.url)
            r = s.handle_message(rpc(1, "tools/call", {"name": "bridge_audit_log", "arguments": {"limit": 5}}))[0]
            self.assertIn("allow", r["result"]["content"][0]["text"])

    def test_wrong_token(self):
        with MockBridge() as mb:
            s = self.server_for(mb.url, "wrong")
            r = s.handle_message(rpc(1, "tools/call", {"name": "system_info"}))[0]["result"]
            self.assertTrue(r["isError"])
            self.assertEqual(text(r)["error"], "bridge_unauthorized")
            r = s.handle_message(rpc(2, "tools/list"))[0]["result"]
            self.assertEqual(r["_meta"]["shift-bridge/upstream_error"]["error"], "bridge_unauthorized")
            self.assertIn("bridge_status", [t["name"] for t in r["tools"]])

    def test_missing_token(self):
        with MockBridge() as mb:
            s = self.server_for(mb.url, None)
            r = s.handle_message(rpc(1, "tools/call", {"name": "bridge_status"}))[0]["result"]
            self.assertEqual(text(r)["error"], "bridge_token_missing")
            self.assertEqual(mb.auth_headers, [])

    def test_bridge_not_running(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        srv = self.server_for("http://127.0.0.1:%d/mcp" % port)
        r = srv.handle_message(rpc(1, "tools/call", {"name": "system_info"}))[0]["result"]
        self.assertTrue(r["isError"])
        err = text(r)
        self.assertEqual(err["error"], "bridge_unreachable")
        self.assertIn("superuser --http", err["hint"])
        r = srv.handle_message(rpc(2, "tools/call", {"name": "bridge_status"}))[0]["result"]
        self.assertFalse(text(r)["reachable"])
        r = srv.handle_message(rpc(3, "resources/list"))[0]
        self.assertEqual(r["result"], {"resources": []})
        env = dict(os.environ, PYTHONPATH=SRC, SUPER_PHONE_TOKEN=MOCK_TOKEN)
        p = subprocess.run([sys.executable, "-m", "shift_bridge", "status", "--upstream", "http://127.0.0.1:%d" % port, "--json"],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout)["error"], "bridge_unreachable")
        self.assertNotIn(MOCK_TOKEN, p.stdout + p.stderr)

    def test_upstream_errors_and_protocol_errors(self):
        with MockBridge() as mb:
            s = self.server_for(mb.url)
            r = s.handle_message(rpc(1, "tools/call", {"name": "missing_tool"}))[0]
            self.assertEqual(r["error"]["code"], -32602)
            self.assertEqual(s.handle_message(rpc(2, "tools/call", {}))[0]["error"]["code"], -32602)
            self.assertEqual(s.handle_message([1])[0][0]["error"]["code"], -32600)


class AdapterHTTPTests(Base):
    def test_http_transport_in_front_of_mock_bridge(self):
        with MockBridge() as mb:
            httpd = make_http_server("127.0.0.1", 0, lambda: self.server_for(mb.url), "adapter-token", True)
            port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                def req(method, path, body=None, headers=None):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
                    r = c.getresponse()
                    raw = r.read()
                    hs = {k.lower(): v for k, v in r.getheaders()}
                    c.close()
                    return r.status, hs, (json.loads(raw) if raw else None)

                st, h, b = req("GET", "/health")
                self.assertEqual(b["server"], "shift-bridge")
                st, h, b = req("POST", "/mcp", rpc(1, "initialize", {"protocolVersion": "2025-03-26"}))
                self.assertEqual(st, 401)
                auth = {"Authorization": "Bearer adapter-token", "Content-Type": "application/json"}
                st, h, b = req("POST", "/mcp", rpc(1, "initialize", {"protocolVersion": "2025-03-26"}), auth)
                self.assertEqual(st, 200)
                sid = {"Mcp-Session-Id": h["mcp-session-id"]}
                st, h, b = req("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, dict(auth, **sid))
                self.assertEqual(st, 202)
                st, h, b = req("POST", "/mcp", rpc(2, "tools/list"), dict(auth, **sid))
                self.assertIn("system_info", [t["name"] for t in b["result"]["tools"]])
                st, h, b = req("POST", "/mcp", rpc(3, "tools/call", {"name": "system_info"}), dict(auth, **sid))
                self.assertFalse(b["result"]["isError"])
                st, h, b = req("DELETE", "/mcp", None, dict(auth, **sid))
                self.assertEqual(st, 200)
            finally:
                httpd.shutdown()
                httpd.server_close()
                th.join(timeout=5)

    def test_status_cli_ok(self):
        with MockBridge() as mb:
            env = dict(os.environ, PYTHONPATH=SRC, SUPER_PHONE_TOKEN=MOCK_TOKEN)
            p = subprocess.run([sys.executable, "-m", "shift_bridge", "status", "--upstream", mb.url, "--json"],
                               capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(p.stdout)
            self.assertTrue(data["ok"])
            self.assertIn("run_shell", data["tools"])
            self.assertNotIn(MOCK_TOKEN, p.stdout)


if __name__ == "__main__":
    unittest.main()
