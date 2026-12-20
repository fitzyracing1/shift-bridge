# shift-bridge

Option 4 of [Shift](https://github.com/fitzyracing1/shift): **expose an existing Termux phone bridge as MCP**.

Joshua's existing phone bridge is Super's remote MCP bridge (`fitzyracing1/Super`, branch `try/phone-bridge`, started with `superuser --http`). It listens on `127.0.0.1:8765` and is itself an MCP **Streamable HTTP** server at `/mcp`. Every request needs `Authorization: Bearer <token>`, and the token is stored at `~/.superuser/token` (mode `0600`; override the path with `SUPERUSER_TOKEN_FILE`).

`shift-bridge` is a zero-dependency MCP adapter in front of that bridge:

- **stdio** (`shift-bridge serve --stdio`, default), so a local or SSH MCP client can use the phone bridge without speaking HTTP.
- **Streamable HTTP** (`shift-bridge serve --http --port 8766`) with its own bearer token, `/mcp`, `/health`, sessions.
- It forwards `tools/list`, `tools/call`, resources and prompts to the bridge unchanged, so the bridge's approvals (`confirm=true` for HIGH risk), guardrails and audit log still apply.
- It adds helper tools: `bridge_status` (reachable/authenticated, upstream serverInfo), `bridge_pending_approvals` and `bridge_audit_log` (best-effort passthrough if the bridge exposes such a tool or resource; otherwise they explain that the bridge handles approvals and audit itself).
- Clear errors when the bridge is not running (`bridge_unreachable` with a hint to start `superuser --http`), when the token is wrong (`bridge_unauthorized`) or missing (`bridge_token_missing`).
- It can also point at the tunneled bridge URL: `--upstream https://<name>.trycloudflare.com/mcp`.

Python 3.9+ standard library only. MIT licensed.

Siblings: [shift-mcp](https://github.com/fitzyracing1/shift-mcp), [shift-connect](https://github.com/fitzyracing1/shift-connect), [shift-live](https://github.com/fitzyracing1/shift-live).

## Bridge contract used

| Item | Value |
| --- | --- |
| Endpoint | `http://127.0.0.1:8765/mcp` (Streamable HTTP, JSON or SSE responses) |
| Auth header | `Authorization: Bearer <token>` (missing or wrong: `401`) |
| Token | `~/.superuser/token`, or `SUPER_PHONE_TOKEN`, or `--bridge-token-file` |
| Session | `Mcp-Session-Id` from the `initialize` response is sent on later requests |

## Install and use (Termux)

~~~sh
pip install git+https://github.com/fitzyracing1/shift-bridge

# the Super bridge must be running (separate session):
AI_DEFENSE_ENABLED=false superuser --http

shift-bridge status            # checks reachability and auth; never prints the token
shift-bridge serve --stdio
shift-bridge serve --http --port 8766
shift-bridge token             # this adapter's own HTTP token
~~~

stdio client config:

~~~json
{"mcpServers": {"super-phone": {"command": "shift-bridge", "args": ["serve", "--stdio"]}}}
~~~

The adapter reads the bridge token itself; it is never echoed in status output, logs or tool results.

## Development

~~~sh
python3 -m unittest discover -s tests -v
~~~

Tests run against a live local mock of the bridge (`tests/mock_bridge.py`).

## License

MIT (c) 2026 Joshua Almeida (fitzyracing1)
