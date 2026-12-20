"""Command-line interface for shift-bridge."""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from . import __version__
from .auth import generate_token, resolve_token, save_token
from .http_transport import BindError, make_http_server, serve_http
from .protocol import BridgeServer
from .stdio_transport import serve_stdio
from .upstream import DEFAULT_UPSTREAM, UpstreamClient, UpstreamError, load_bridge_token, normalize_upstream

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shift-bridge",
                                description="Expose the Super Termux phone bridge (Streamable HTTP MCP) as an MCP server.")
    p.add_argument("--version", action="version", version="shift-bridge " + __version__)
    sub = p.add_subparsers(dest="command")

    def upstream_args(sp):
        sp.add_argument("--upstream", default=DEFAULT_UPSTREAM,
                        help="phone bridge MCP URL, local or tunneled (default %s)" % DEFAULT_UPSTREAM)
        sp.add_argument("--bridge-token-file", help="file containing the bridge token (default $SUPERUSER_TOKEN_FILE or ~/.superuser/token)")
        sp.add_argument("--upstream-timeout", type=float, default=60.0)

    serve = sub.add_parser("serve", help="run the MCP adapter (stdio by default)")
    upstream_args(serve)
    serve.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    serve.add_argument("--stdio", action="store_true")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8766, help="HTTP port for this adapter (default 8766)")
    serve.add_argument("--token", help="bearer token clients must send to this adapter over HTTP")
    serve.add_argument("--allow-remote-bind", action="store_true")

    st = sub.add_parser("status", help="check the upstream bridge (never prints the token)")
    upstream_args(st)
    st.add_argument("--json", action="store_true")

    tok = sub.add_parser("token", help="show or rotate this adapter's own HTTP bearer token")
    tok.add_argument("--rotate", action="store_true")

    upstream_args(p)
    p.add_argument("--http", action="store_true")
    p.add_argument("--stdio", action="store_true")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--token", help="bearer token clients must send to this adapter over HTTP")
    p.add_argument("--allow-remote-bind", action="store_true")
    return p


def _factory(args):
    token, source = load_bridge_token(args.bridge_token_file)
    url = normalize_upstream(args.upstream)
    return (lambda: BridgeServer(lambda: UpstreamClient(url, token, args.upstream_timeout))), token, source, url


def cmd_serve(args) -> int:
    factory, token, source, url = _factory(args)
    sys.stderr.write("[shift-bridge] upstream %s; bridge token source: %s%s\n" % (
        url, source, "" if token else " (no token found)"))
    if args.http and args.stdio:
        print("error: choose either --http or --stdio", file=sys.stderr)
        return 2
    if not args.http:
        return serve_stdio(factory())
    own, own_source = resolve_token(args.token)
    sys.stderr.write("[shift-bridge] adapter HTTP token source: %s\n" % own_source)
    try:
        httpd = make_http_server(args.host, args.port, factory, own, True, args.allow_remote_bind)
    except BindError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("error: cannot bind %s:%s: %s" % (args.host, args.port, exc), file=sys.stderr)
        return 2
    return serve_http(httpd)


def cmd_status(args) -> int:
    token, source = load_bridge_token(args.bridge_token_file)
    client = UpstreamClient(args.upstream, token, args.upstream_timeout)
    rep = {"upstream_url": client.url, "token_source": source, "token_configured": bool(token)}
    try:
        res = client.initialize()
        rep.update({"ok": True, "serverInfo": res.get("serverInfo"), "protocolVersion": res.get("protocolVersion")})
        tl = client.request("tools/list", {})
        rep["tools"] = [t.get("name") for t in (tl.get("result") or {}).get("tools") or []]
        client.close()
    except UpstreamError as exc:
        rep.update({"ok": False})
        rep.update(exc.to_dict())
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print("upstream: %s" % rep["upstream_url"])
        print("token:    %s (%s)" % ("configured" if token else "missing", source))
        if rep["ok"]:
            print("bridge:   ok, %s" % (rep.get("serverInfo") or {}).get("name"))
            print("tools:    %s" % ", ".join(rep.get("tools") or []))
        else:
            print("bridge:   FAIL: %s" % rep.get("message"))
            if rep.get("hint"):
                print("hint:     %s" % rep["hint"])
    return 0 if rep["ok"] else 1


def cmd_token(args) -> int:
    if args.rotate:
        tok = generate_token()
        path = save_token(tok)
        print(tok)
        print("rotated; saved to %s" % path, file=sys.stderr)
        return 0
    tok, source = resolve_token(None)
    print(tok)
    print("source: %s" % source, file=sys.stderr)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "token":
        return cmd_token(args)
    return cmd_serve(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
