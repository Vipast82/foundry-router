"""run_pytest never starts pytest with pythonw.exe: xdist workers inherit it and cannot talk."""
from types import SimpleNamespace

from foundry_coordinator import repair as RP


def _started_with(monkeypatch, tmp_path, python):
    seen = []

    def fake(cmd, **kw):
        seen.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(RP.procjob, "run", fake)
    RP.run_pytest(str(python), str(tmp_path), ["tests/test_x.py"], 5, collect_only=True)
    return seen[0][0]


def test_pythonw_becomes_the_python_beside_it(monkeypatch, tmp_path):
    (tmp_path / "python.exe").write_text("")
    (tmp_path / "pythonw.exe").write_text("")
    assert _started_with(monkeypatch, tmp_path, tmp_path / "pythonw.exe") == str(tmp_path / "python.exe")


def test_any_other_python_is_kept(monkeypatch, tmp_path):
    (tmp_path / "pythonw.exe").write_text("")      # no python.exe beside it
    assert _started_with(monkeypatch, tmp_path, tmp_path / "pythonw.exe") == str(tmp_path / "pythonw.exe")
    assert _started_with(monkeypatch, tmp_path, tmp_path / "python3") == str(tmp_path / "python3")
