"""Stand-in commands for the tests (a fake docker, curl, ssh hook ... that a script finds on PATH).

Linux runs a file only with its executable bit. Windows has no such bit, so a stand-in written
without it works there, while on Linux bash passes over it and runs the machine's real command (or
ends with 126): from v0.181.300 to v0.181.363 the Linux check failed on that. So every file that
begins with `#!` is written here; tests/test_stand_in_v364.py looks for one that is not."""
from pathlib import Path


def stand_in(path, text) -> Path:
    """Write `text` (str or bytes) with LF line ends; one that begins with `#!` can be run."""
    path = Path(path)
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    path.write_bytes(data)
    if data.startswith(b"#!"):
        path.chmod(0o755)
    return path
