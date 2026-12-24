"""v0.181.391: the client says when the coordinator that runs is another release than the
checkout it starts from holds (it took up a running coordinator after the checkout moved), and
offers the restart."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import foundry_router
from foundry_client import components as C
from tests.client.test_client_w5 import cfg, mk            # noqa: F401  (cfg: a fixture)


@pytest.fixture(autouse=True)
def _a_coordinator_of_this_tests_own(monkeypatch):
    """tests/client/conftest.py makes every pid a dead one; here this test process stands in
    for the coordinator, and the client is an installed one whose venv holds the deploy
    checkout, so the tree compared with is the test's own."""
    monkeypatch.setattr(C, "pid_alive", lambda pid: pid == os.getpid())
    monkeypatch.setattr(C, "frozen", lambda: True)
    monkeypatch.setattr(C, "manager_python", lambda cfg: "python")


def world(tmp_path, running="0.181.385", checkout="0.181.388", pid=None, beat=True, **hb):
    state, deploy = tmp_path / "state", tmp_path / "deploy"
    (deploy / "foundry_router").mkdir(parents=True)
    state.mkdir()
    (deploy / "foundry_router" / "__init__.py").write_text(
        f'"""x"""\n__version__ = "{checkout}"\n', encoding="utf-8")
    if beat:
        doc = {"pid": os.getpid() if pid is None else pid, "ts": time.time(),
               "release": running, "version": running, **hb}
        (state / "coordinator.heartbeat").write_text(json.dumps(
            {k: v for k, v in doc.items() if v is not None}), encoding="utf-8")
    return {"client": {"state_dir": str(state)}, "workspace": {"deploy": str(deploy)}}


def test_a_coordinator_on_another_release_than_its_checkout_is_said(tmp_path):
    got = C.other_version(world(tmp_path))
    assert (got["running"], got["checkout"]) == ("0.181.385", "0.181.388")
    assert got["text"] == ("It runs v0.181.385; the checkout it starts from holds v0.181.388. "
                           "That code runs only after a restart.")
    # a checkout moved back to an older release is said the same way
    back = C.other_version(world(tmp_path / "back", running="0.181.388", checkout="0.181.385"))
    assert (back["running"], back["checkout"]) == ("0.181.388", "0.181.385")


def test_the_same_release_says_nothing(tmp_path):
    assert C.other_version(world(tmp_path / "same", running="0.181.388")) == {}
    assert C.other_version(world(tmp_path / "v", running="v0.181.388")) == {}       # a leading v
    assert C.other_version(world(tmp_path / "upper", running="V0.181.388")) == {}
    # the heartbeat's release is what is compared; an older heartbeat names only `version`
    assert C.other_version(world(tmp_path / "rel", running="0.181.388", version="0.0.1")) == {}
    assert C.other_version(world(tmp_path / "old", running="0.181.385", release=None))["running"] \
        == "0.181.385"


@pytest.mark.parametrize("case", ["no heartbeat", "its process ended", "no pid", "stale",
                                  "no version", "a version that is no text", "not json",
                                  "no checkout", "a checkout with no version", "no state folder"])
def test_what_cannot_be_told_says_nothing(tmp_path, case):
    """Each for its own reason: the same world with nothing missing does say it."""
    assert C.other_version(world(tmp_path / "whole"))["running"] == "0.181.385"
    cfg = world(tmp_path / "w", beat=case != "no heartbeat",
                pid={"its process ended": os.getpid() + 1, "no pid": 0}.get(case),
                **({"ts": time.time() - C.HEARTBEAT_FRESH_S - 5} if case == "stale" else {}),
                **({"release": None, "version": None} if case == "no version" else {}),
                **({"release": {"coordinator": "0.181.385"}}
                   if case == "a version that is no text" else {}))
    if case == "not json":
        Path(cfg["client"]["state_dir"], "coordinator.heartbeat").write_text("{not json", encoding="utf-8")
    if case == "no checkout":
        cfg["workspace"]["deploy"] = ""
    if case == "a checkout with no version":
        Path(cfg["workspace"]["deploy"], "foundry_router", "__init__.py").unlink()
    if case == "no state folder":
        cfg["client"]["state_dir"] = ""
    assert C.other_version(cfg) == {}


def test_the_tree_compared_with_is_the_one_a_coordinator_would_start_from(tmp_path, monkeypatch):
    cfg = world(tmp_path, running="0.0.1")
    assert C.other_version(cfg)["checkout"] == "0.181.388"            # installed, with its venv
    monkeypatch.setattr(C, "manager_python", lambda cfg: "")
    assert C.launch_version(cfg) == "" and C.other_version(cfg) == {}  # installed, no venv
    monkeypatch.setattr(C, "frozen", lambda: False)                    # a source install whose
    assert C.launch_version(cfg) == foundry_router.__version__         # deploy folder holds no
    assert C.other_version(cfg)["checkout"] == foundry_router.__version__     # packages: its own tree
    # a source install starts the coordinator in the deploy checkout: when that holds the
    # packages, it is the code that runs, whatever tree the client itself runs from
    Path(cfg["workspace"]["deploy"], "foundry_client").mkdir()
    assert C.launch_version(cfg) == "0.181.388"
    assert C.other_version(cfg)["checkout"] == "0.181.388"


def _manager(cfg, tmp_path, state="running"):
    w = world(tmp_path / "w")
    cfg["client"]["state_dir"] = w["client"]["state_dir"]
    cfg["workspace"]["deploy"] = w["workspace"]["deploy"]
    m = mk(cfg)
    m.OTHER_VERSION_EVERY_S = 0.0
    m.procs["coordinator"].state = state
    return m


def test_the_coordinators_row_of_the_status_carries_it(cfg, tmp_path):
    m = _manager(cfg, tmp_path)
    one = m.status("coordinator")["other_version"]
    assert (one["running"], one["checkout"]) == ("0.181.385", "0.181.388")
    assert one["safe"] is bool(m.procs["coordinator"].spec.safe_restart)
    rows = {c["name"]: c["other_version"] for c in m.status()["components"]}
    assert rows["coordinator"] == one
    assert [n for n, v in rows.items() if v and n != "coordinator"] == []     # no other row
    m.procs["coordinator"].state = "unhealthy"
    assert m.status("coordinator")["other_version"]
    m.procs["coordinator"].state = "stopped"
    assert m.status("coordinator")["other_version"] == {}
    m.procs["coordinator"].state = "running"
    m.procs["coordinator"].pending_restart = "safe"                     # the restart is on its way
    assert m.status("coordinator")["other_version"] == {}


def test_nothing_is_said_while_the_client_updates_itself_and_a_fault_is_never_the_pages(
        cfg, tmp_path, monkeypatch):
    m = _manager(cfg, tmp_path)
    assert m.status("coordinator")["other_version"]
    monkeypatch.setattr(m, "_self_update", lambda: {"running": True})
    assert m.status("coordinator")["other_version"] == {}
    monkeypatch.setattr(m, "_self_update", lambda: {})

    def broken(cfg):
        raise OSError("the disk is gone")
    monkeypatch.setattr(C, "other_version", broken)
    assert m.status("coordinator")["other_version"] == {}


def test_the_files_are_read_at_most_every_few_seconds(cfg, tmp_path, monkeypatch):
    m = _manager(cfg, tmp_path)
    m.OTHER_VERSION_EVERY_S = 3600.0
    calls = []
    real = C.other_version
    monkeypatch.setattr(C, "other_version", lambda cfg: calls.append(1) or real(cfg))
    for _ in range(5):
        assert m.status("coordinator")["other_version"]["running"] == "0.181.385"
        m.status()
    assert len(calls) == 1


def test_the_button_says_which_restart_it_is(cfg, tmp_path):
    m = _manager(cfg, tmp_path)
    spec = m.procs["coordinator"].spec
    for safe in (True, False):
        spec.safe_restart = safe
        assert m.status("coordinator")["other_version"]["safe"] is safe
    page = (Path(C.__file__).parent / "static" / "client.html").read_text(encoding="utf-8")
    at = page.index("c.other_version && c.other_version.text")
    piece = page[at:at + 400]
    assert "esc(c.other_version.text)" in piece
    assert 'data-do="restart" data-c="${c.name}">${c.other_version.safe ? ' \
           '"Restart at a safe point" : "Restart now"}</button>' in piece
