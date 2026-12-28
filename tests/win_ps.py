"""The PowerShells the Windows scripts' tests run in: only on Windows.

GitHub's Ubuntu runner has a `pwsh` too, but Foundry's .ps1 files are for Windows: they need its
accounts, drive paths, access rules and `cmd`. The v0.181.368 release was not signed because 96 of
these tests ran there. A test that only parses a script, or runs a part that needs nothing of
Windows, may look for any pwsh itself; tests/test_win_ps_v369.py lists those."""
import shutil
import sys
from pathlib import Path

import pytest

PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def shells(platform: str = sys.platform) -> list:
    """PowerShell 7 and Windows PowerShell 5.1, those that are installed; none off Windows."""
    if platform != "win32":
        return []
    return [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]


SHELLS = shells()
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell on Windows")
