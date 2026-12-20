"""Pairing code storage.

The pairing code is the only secret. It lives in ~/.config/reach/pairing-code
with owner-only permissions and is never written to logs.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

# No 0/O, 1/I/L: the code is typed by thumb on a phone.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 10


def config_dir() -> Path:
    base = os.environ.get("REACH_CONFIG_DIR")
    if base:
        return Path(base)
    return Path.home() / ".config" / "reach"


def _code_path() -> Path:
    return config_dir() / "pairing-code"


def new_code() -> str:
    code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    p = _code_path()
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(code + "\n")
    return code


def load_code() -> str:
    """Return the stored pairing code, creating one on first run."""
    p = _code_path()
    try:
        code = p.read_text().strip()
        if code:
            return code
    except FileNotFoundError:
        pass
    return new_code()


def normalize(code: str) -> str:
    """Uppercase and strip separators so 'abcde-fghjk' matches 'ABCDEFGHJK'."""
    return "".join(ch for ch in str(code).upper() if ch.isalnum())


def pretty(code: str) -> str:
    return code[:5] + "-" + code[5:]
