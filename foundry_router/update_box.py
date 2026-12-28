"""The two notes between the router and the update helper on its machine (v0.181.404,
docs/ROUTER_UPDATE.md). Both lie in /data/update.

    request        "update X.Y.Z <number used once>": what the page asks for, one line
    status.json    what the helper says: whether it is there, what it found, how an update goes

The helper runs outside the container and as root, so it opens neither file itself. It runs this
in the container, as the router's own user:

    python -m foundry_router.update_box take     print the request and remove it
    python -m foundry_router.update_box put      standard input -> status.json

Nothing in the status is believed for more than showing it. A request can only ask for a version;
the helper checks for itself that the release is newer and signed.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Optional

LINE = re.compile(r"update \d{1,6}\.\d{1,6}\.\d{1,6} [0-9a-f]{32}")
STATUS_CAP = 200_000
STALE_S = 600                      # an older request was never fetched: it no longer counts


def folder(data: Path) -> Path:
    f = Path(data) / "update"
    if f.is_symlink():
        f.unlink()
    f.mkdir(mode=0o700, parents=True, exist_ok=True)
    return f


def _read(p: Path, cap: int) -> bytes:
    """A small file of its own ("" for a link, a pipe, or one that is too large)."""
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except OSError:
        return b""
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return b""
        return f.read(cap)


def _write(p: Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def ask(data: Path, version: str, nonce: str) -> None:
    line = f"update {version} {nonce}"
    if not LINE.fullmatch(line):
        raise ValueError("not a version")
    _write(folder(data) / "request", (line + "\n").encode())


def waiting(data: Path) -> str:
    """The request that the helper has not fetched yet, or ""."""
    line = _read(folder(data) / "request", 200).decode("ascii", "replace").strip()
    return line if LINE.fullmatch(line) else ""


def withdraw(data: Path) -> None:
    (folder(data) / "request").unlink(missing_ok=True)


def take(data: Path, now: Optional[float] = None) -> str:
    p = folder(data) / "request"
    line = waiting(data)
    try:
        old = (time.time() if now is None else now) - os.lstat(p).st_mtime > STALE_S
    except OSError:
        return ""
    if p.is_dir() and not p.is_symlink():
        return ""
    p.unlink(missing_ok=True)
    return "" if old else line


def put(data: Path, text: bytes) -> bool:
    if len(text) > STATUS_CAP:
        return False
    clean = text.decode("utf-8", "replace")          # (a line of a log may have been cut inside a letter)
    try:
        if not isinstance(json.loads(clean), dict):
            return False
    except ValueError:
        return False
    _write(folder(data) / "status.json", clean.encode())
    return True


def status(data: Path) -> dict:
    try:
        v = json.loads(_read(folder(data) / "status.json", STATUS_CAP) or b"{}")
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def main(argv: Optional[list] = None, data: Optional[str] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    d = Path(data or os.environ.get("FOUNDRY_DATA_DIR") or "/data")
    if args == ["take"]:
        line = take(d)
        if line:
            print(line)
        return 0
    if args == ["put"]:
        return 0 if put(d, sys.stdin.buffer.read(STATUS_CAP + 1)) else 1
    print("usage: update_box take | put", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
