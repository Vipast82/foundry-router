"""tests/win_ps.py is the one list of PowerShells for the Windows scripts' tests (v0.181.369)."""
import re
from pathlib import Path

from tests import win_ps

TESTS = Path(__file__).resolve().parent
# these only parse a script, or run a part of one that needs nothing of Windows: any pwsh will do
ANY_PWSH = {"coordinator/test_lane_windows.py", "test_foundry_workstation_v313.py", "test_junction_install.py"}


def _looks_for_pwsh(text: str) -> bool:
    return bool(re.search(r"""which\(\s*["']pwsh""", text))


def test_a_pwsh_on_linux_is_no_windows_powershell(monkeypatch):
    monkeypatch.setattr(win_ps.shutil, "which", lambda n: "/usr/bin/pwsh")
    assert win_ps.shells("linux") == [] and win_ps.shells("darwin") == []
    assert win_ps.shells("win32")[0] == "/usr/bin/pwsh"


def test_no_test_looks_for_pwsh_by_itself():
    found = {p.relative_to(TESTS).as_posix() for p in TESTS.rglob("*.py")
             if p.name not in ("win_ps.py", Path(__file__).name)
             and _looks_for_pwsh(p.read_text(encoding="utf-8"))}
    assert found == ANY_PWSH, "use tests/win_ps.py: GitHub's Ubuntu runner has a pwsh"


def test_the_check_sees_one():
    assert _looks_for_pwsh('SHELLS = [shutil.which("pwsh")]') and _looks_for_pwsh("which('pwsh')")
    assert not _looks_for_pwsh('n == "pwsh"')
