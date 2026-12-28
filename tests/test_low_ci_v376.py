"""v0.181.376: where the tools must be there, a missing one stops the run instead of skipping its tests."""
from types import SimpleNamespace

import pytest

from tests.conftest import pytest_configure


def test_a_named_tool_that_is_missing_stops_the_run(monkeypatch):
    lines = []
    cfg = SimpleNamespace(addinivalue_line=lambda *a: lines.append(a))
    monkeypatch.setenv("FOUNDRY_TESTS_NEED", "git no-such-tool-here")
    with pytest.raises(pytest.UsageError, match="not installed here: no-such-tool-here"):
        pytest_configure(cfg)
    monkeypatch.setenv("FOUNDRY_TESTS_NEED", "git")
    pytest_configure(cfg)
    monkeypatch.delenv("FOUNDRY_TESTS_NEED")
    pytest_configure(cfg)
    assert len(lines) == 2
