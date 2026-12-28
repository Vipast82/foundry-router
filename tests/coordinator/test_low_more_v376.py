"""v0.181.376: a prepared step that runs too long ends with everything it started."""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import prep_queue as PQ


def test_a_step_that_times_out_leaves_nothing_running(tmp_path):
    late = tmp_path / "late.txt"
    child = tmp_path / "child.py"
    child.write_text(f"import time; time.sleep(6); open({str(late)!r}, 'w').close()", encoding="utf-8")
    parent = tmp_path / "parent.py"
    parent.write_text("import subprocess, sys; subprocess.run([sys.executable, sys.argv[1]])", encoding="utf-8")
    t0 = time.monotonic()
    with pytest.raises(PQ.PrepError, match="timed out after 2s"):
        PQ._after_action(SimpleNamespace(state_dir=str(tmp_path)), SimpleNamespace(id="g", profile=SimpleNamespace(workspace=str(tmp_path))), f'run:"{{python}}" "{parent}" "{child}"',
                         {"script_timeout_seconds": 2}, "b1")
    assert time.monotonic() - t0 < 5
    time.sleep(max(0, 7 - (time.monotonic() - t0)))
    assert not os.path.exists(late)
