"""Small shared helpers."""
from __future__ import annotations

import datetime as _dt
import json
import os
import sys


def config_dir() -> str:
    """Directory holding token, config.json and the audit log."""
    override = os.environ.get("SHIFT_BRIDGE_CONFIG_DIR")
    if override:
        return os.path.abspath(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "shift-bridge")


def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_private_file(path: str, data: str) -> None:
    """Write a file readable only by the owner (0600)."""
    ensure_private_dir(os.path.dirname(path))
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(msg: str) -> None:
    """Log to stderr only; stdout is reserved for the stdio transport."""
    try:
        sys.stderr.write("[shift-bridge] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def is_within(path: str, root: str) -> bool:
    """True if real path `path` is `root` or inside it."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives (Windows)
        return False
