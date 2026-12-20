"""HTTP bearer token management."""
from __future__ import annotations

import hmac
import os
import secrets
from typing import Optional, Tuple

from .util import config_dir, write_private_file


def token_path() -> str:
    return os.path.join(config_dir(), "token")


def read_token_file() -> Optional[str]:
    try:
        with open(token_path(), "r", encoding="utf-8") as fh:
            tok = fh.read().strip()
        return tok or None
    except OSError:
        return None


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def save_token(token: str) -> str:
    write_private_file(token_path(), token + "\n")
    return token_path()


def resolve_token(cli_token: Optional[str] = None) -> Tuple[str, str]:
    """Return (token, source). Priority: --token, SHIFT_BRIDGE_TOKEN, token file, new file."""
    if cli_token:
        return cli_token, "--token"
    env = os.environ.get("SHIFT_BRIDGE_TOKEN")
    if env:
        return env, "SHIFT_BRIDGE_TOKEN"
    existing = read_token_file()
    if existing:
        try:
            os.chmod(token_path(), 0o600)
        except OSError:
            pass
        return existing, token_path()
    tok = generate_token()
    save_token(tok)
    return tok, token_path() + " (generated)"


def check_bearer(header: Optional[str], expected: str) -> bool:
    if not header or not expected:
        return False
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    given = parts[1].strip()
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
