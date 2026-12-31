"""v0.181.340: the gap audit's kit leftovers and training session reads (release 6, items 36,
37), and the doc fixes of item 33 that live in code (the doctor's fix texts, gen_assetids).
"""
import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from foundry_router import training_prep as TP
from foundry_training.store import TrainingStore
from tests.test_isolation_v317 import H, env  # noqa: F401
from tests.test_new_game_v321 import GAME, _user, g
from tests.test_new_game_v321 import env as ngenv  # noqa: F401
from tests.test_training_usage_v326 import _call
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "kits" / "roblox"
TEMPLATE = KIT / "template"


# ----------------------------------------------------------------------------- kit (item 36)

def test_the_kit_ships_a_neutral_visual_harness():
    vh = (TEMPLATE / "tests" / "lib" / "VisHarness.lua").read_text(encoding="utf-8")
    vd = (TEMPLATE / "tests" / "lib" / "VisDiff.lua").read_text(encoding="utf-8")
    spec = TEMPLATE / "tests" / "lune" / "specs" / "VisDiff.spec.luau"
    assert spec.exists()
    for text in (vh, vd):
        for word in ("UiV3", "ButtonActions", "DefensesTowerAdapter", "Boon", "hero.", "AnimalUprising",
                     "VIS-1a_PLAN"):
            assert word not in text, word
    # the game's seams, never a hard-coded UI module
    for seam in ("click", "verb", "pointer", "open", "closeAll", "depth"):
        assert f"Harness.seams.{seam}" in vh, seam
    assert 'require(TestLib:WaitForChild("VisDiff"))' in vh
    assert 'VisDiff.EVIDENCE = "docs/evidence"' in vd
    rule = (TEMPLATE / "docs" / "VISUAL_FEEDBACK_RULE.md").read_text(encoding="utf-8")
    assert "ships no harness" not in rule and "tests/lib/VisHarness.lua" in rule


def test_the_unused_agent_config_is_gone_and_the_kit_is_1_2_0_or_later():
    import tomllib
    assert not (KIT / "agent_config.template.jsonc").exists()
    manifest = tomllib.loads((KIT / "kit.toml").read_text(encoding="utf-8"))
    v = (KIT / "KIT_VERSION").read_text(encoding="utf-8").strip()
    assert manifest["kit"]["version"] == v
    assert tuple(map(int, v.split("."))) >= (1, 2, 0)
    assert "docs/ENVIRONMENT.md" in manifest["files"]["asset_pack"]
    assert (TEMPLATE / "docs" / "ENVIRONMENT.md").exists()


def test_selftest_all_runs_every_tool_with_a_selftest():
    src = (TEMPLATE / "tools" / "assets" / "selftest_all.py").read_text(encoding="utf-8")
    for tool in ("palette_sample.py", "rbxm_ids.py", "prop_clip_json.py", "gen_assetids.py"):
        assert f'"{tool}"' in src, tool
    assert '"gen_assetids.py": "gen_assetids selftest: PASS"' in src


def test_gen_assetids_takes_a_models_snapshot(tmp_path):
    """A game whose models live in the place registers the snapshot under assets/models/."""
    r = subprocess.run([sys.executable, str(TEMPLATE / "tools" / "assets" / "gen_assetids.py"),
                        "--selftest"], capture_output=True, text=True, cwd=str(tmp_path))
    assert r.returncode == 0 and "gen_assetids selftest: PASS" in r.stdout, r.stdout + r.stderr


def test_the_kit_docs_name_what_the_code_does():
    sync = (TEMPLATE / "docs" / "STUDIO_SYNC.md").read_text(encoding="utf-8")
    assert "execute_luau" in sync and "import/<date>-<id>" in sync
    assert "whatever its sync mode" in sync
    te = (TEMPLATE / "docs" / "runbooks" / "TEST_EXPERIENCE.md").read_text(encoding="utf-8")
    assert "every game on a Studio slot" in te
    mem = (TEMPLATE / "docs" / "memory" / "README.md").read_text(encoding="utf-8")
    assert 'MEMORY_NOTE: file=<' in mem
    ap = (TEMPLATE / "docs" / "ASSET_PIPELINE.md").read_text(encoding="utf-8")
    assert "state/KNOWN_ISSUES.md" not in ap
    rb = (TEMPLATE / "docs" / "PIPELINE_RUNBOOK.md").read_text(encoding="utf-8")
    assert "(--user-id U | --group-id G)" in rb


# ----------------------------------------------------------------------------- ports (item 36)

def test_the_runner_reads_rojos_port_from_game_toml(tmp_path):
    from foundry_coordinator.projects.roblox import studio_gate as SG
    assert SG.rojo_port(str(tmp_path)) == 34872
    (tmp_path / "default.project.json").write_text('{"servePort": 35000}', encoding="utf-8")
    assert SG.rojo_port(str(tmp_path)) == 35000
    (tmp_path / "game.toml").write_text("[ports]\nrojo = 34880\npush_bridge = 34881\n",
                                        encoding="utf-8")
    assert SG.rojo_port(str(tmp_path)) == 34880
    (tmp_path / "game.toml").write_text("[ports]\nrojo = \"x\"\n", encoding="utf-8")
    assert SG.rojo_port(str(tmp_path)) == 35000


def test_the_doctor_warns_when_the_ports_differ_from_game_toml(tmp_path):
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    a = SimpleNamespace(p=SimpleNamespace(workspace=str(tmp_path)), cfg={})
    assert RobloxGameAdapter.port_drift(a) == []                 # no game.toml (AU): nothing
    (tmp_path / "game.toml").write_text("[ports]\nrojo = 34872\npush_bridge = 34873\n",
                                        encoding="utf-8")
    assert RobloxGameAdapter.port_drift(a)[0][0] == "PASS"
    a.cfg = {"rojo_port": 34874}
    got = RobloxGameAdapter.port_drift(a)
    assert got[0][0] == "WARN" and "roblox.rojo_port = 34874" in got[0][2]


def test_the_doctor_fix_texts():
    src = (ROOT / "foundry_coordinator" / "projects" / "roblox" / "studio_gate.py").read_text(
        encoding="utf-8")
    assert "create the missing devices" in src and "game.toml [ports] rojo; a kit" in src


def test_a_new_game_gets_ports_no_other_game_uses(ngenv):              # noqa: F811
    from foundry_coordinator import newgame as NG
    from foundry_router import new_game as RNG
    svc = ngenv["svc"]
    c, h = _user(ngenv)
    used = RNG.ports_in_use(svc)
    want = RNG.pick_ports(svc)
    assert want[0] not in used and want[1] not in used
    out = c.post("/control/api/newgame", json=g("portgame1"), headers=h)
    assert out.status_code == 200, out.text
    rb = svc.automation.draft("portgame1")["doc"]["settings"]["roblox"]
    got = (rb.get("rojo_port", NG.DEFAULT_ROJO_PORT), rb.get("push_bridge_port",
                                                            NG.DEFAULT_PUSH_BRIDGE_PORT))
    assert got == want
    # the seed command carries them, so game.toml matches the draft
    argv = shlex.split(out.json()["seed_command"])
    p = argparse.ArgumentParser()
    NG.add_parser(p.add_subparsers(dest="cmd"))
    a = p.parse_args(argv[3:])
    assert (a.rojo_port, a.push_bridge_port) == want
    # the next game gets the next free pair, in its draft and its seed command
    out2 = c.post("/control/api/newgame", json=g("portgame2"), headers=h)
    assert out2.status_code == 200, out2.text
    rb2 = svc.automation.draft("portgame2")["doc"]["settings"]["roblox"]
    got2 = (rb2.get("rojo_port", NG.DEFAULT_ROJO_PORT), rb2.get("push_bridge_port",
                                                               NG.DEFAULT_PUSH_BRIDGE_PORT))
    assert got2[0] not in got and got2[1] not in got and got2[1] == got2[0] + 1
    assert "rojo_port" in rb2 and "push_bridge_port" in rb2        # mcp_push: still recorded
    a2 = p.parse_args(shlex.split(out2.json()["seed_command"])[3:])
    assert (a2.rojo_port, a2.push_bridge_port) == got2


def test_ports_taken_while_the_page_was_open_are_refused(ngenv, monkeypatch):  # noqa: F811
    from foundry_router import new_game as RNG
    svc = ngenv["svc"]
    c, h = _user(ngenv)
    assert c.post("/control/api/newgame", json=g("portgame3"), headers=h).status_code == 200
    taken = RNG.ports_in_use(svc)
    pair = next((p, p + 1) for p in sorted(taken) if taken.get(p) == "portgame3"
                and taken.get(p + 1) == "portgame3")
    monkeypatch.setattr(RNG, "pick_ports", lambda svc: pair)      # the stale pick
    r = c.post("/control/api/newgame", json=g("portgame4"), headers=h)
    assert r.status_code == 409 and "ports" in r.text, r.text
    assert not [p for p in svc.automation.projects() if p["project"] == "portgame4"]


def test_unreadable_ports_refuse_the_pick(monkeypatch):
    import pytest
    from foundry_router import new_game as RNG

    def boom(svc, skip=""):
        raise RuntimeError("db gone")
    monkeypatch.setattr(RNG, "ports_in_use", boom)
    with pytest.raises(RNG.GameError) as e:
        RNG.pick_ports(None)
    assert e.value.status == 503 and e.value.code == "ports"


def test_ports_in_use_counts_the_defaults_of_a_project_naming_none(monkeypatch):
    from foundry_router import new_game as RNG
    rows = [("au", {"settings.roblox.studio_sync": "rojo"}),
            ("g1", {"settings.roblox.rojo_port": 34874, "settings.roblox.push_bridge_port": 34875})]
    monkeypatch.setattr(RNG, "_flat_settings", lambda svc: iter(rows))
    used = RNG.ports_in_use(None)
    assert used == {34872: "au", 34873: "au", 34874: "g1", 34875: "g1"}
    assert RNG.pick_ports(None) == (34876, 34877)
    cmd = RNG.seed_command({**GAME, "id": "x", "studio_sync": "mcp_push", "assets": True,
                            "live_universe_id": 0, "rojo_port": 34876, "push_bridge_port": 34877})
    assert "--rojo-port 34876" in cmd and "--push-bridge-port 34877" in cmd
    plain = RNG.seed_command({**GAME, "id": "x", "studio_sync": "mcp_push", "assets": True,
                              "live_universe_id": 0, "rojo_port": 34872, "push_bridge_port": 34873})
    assert "--rojo-port" not in plain


# ----------------------------------------------------------------------------- training (item 37)

def _owner(env, kind, name, owner):
    r = env["c"].post("/admin/api/owners", headers=H, json={"kind": kind, "name": name,
                                                            "owner": owner})
    assert r.status_code == 200, r.text


def test_a_session_moved_to_another_project_by_the_same_key_stays_out_of_a_build(tmp_path):
    from foundry_router import training_prep_worker as w
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    _call(st, "sonsgame", "S", 100, "coordinator")       # the son's project
    _call(st, "au", "S", 200, "coordinator")             # the same key goes on in AU
    _call(st, "au", "S", 50, "other-key")                # an earlier call, another key: in
    _call(st, "au", "Q", 300, "coordinator")             # another session: in
    lo = {"spans": [{"kind": "project", "name": "sonsgame", "start": 0.0, "end": None,
                     "owner": "son"}], "moved": [["coordinator", "S", 100.0]]}
    m = w.write_version(st, tmp_path / "o", "all-sessions", 32768, "json", today="2026-12-15",
                        leave_out=json.loads(json.dumps(lo)))
    text = (tmp_path / "o" / "2026-12-15" / "train.jsonl").read_text(encoding="utf-8")
    assert "Built Q." in text
    # the son's project call and the key's later call in AU (the build cuts AU's session S
    # there); the other key's earlier AU call stays
    assert m["left_out"]["calls"] == 2, m
    assert text.count("Built S.") == 1
    # without the router's moved list the build finds the session in the training store
    m0 = w.write_version(st, tmp_path / "p", "all-sessions", 32768, "json", today="2026-12-15",
                         leave_out=json.loads(json.dumps({**lo, "moved": []})))
    assert m0["left_out"]["calls"] == 2, m0


def test_span_test_reads_moved_sessions():
    t = TP.span_test({"spans": [], "moved": [["k", "S", 100.0], ["k2", "S", None]]}, late=False)
    assert t.wants_session is True
    assert t("au", "k", 150, session="S") is True
    assert not t("au", "k", 50, session="S")
    assert not t("au", "other", 150, session="S")
    assert not t("au", "k", 150, session="T")
    assert not t("au", "k", 150)                                  # no session: spans only
    assert t("au", "k2", 1, session="S") is True                  # no time: from the start
    assert TP.span_test({"spans": []}, late=False) is None


def test_an_open_project_span_is_followed_into_another_project(env):   # noqa: F811
    """The son owns sonsgame now; the shared key goes on with his session in AU."""
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "son")
    cs = svc.capture.store
    now = time.time()
    ids = [cs.insert({"record_uid": f"o{n}", "ts": now + n, "kind": "backend_call",
                      "client_id": "coordinator", "session_id": "O", "project_id": pid})
           for n, pid in enumerate(["sonsgame", "animaluprising"])]
    lo = {**TP.leave_out(svc), "at": now + 10 ** 7}
    out = TP.left_out_rows(svc, lo)
    assert out({"id": ids[1], "project_id": "animaluprising", "client_id": "coordinator",
                "ts": now + 1, "session_id": "O"})
    assert not out({"id": ids[1], "project_id": "animaluprising", "client_id": "other",
                    "ts": now + 1, "session_id": "O"})
    assert any(m[:2] == ["coordinator", "O"] for m in TP.moved_sessions(svc, lo))


def test_a_kept_read_is_saved_at_most_every_few_minutes(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    calls = []
    monkeypatch.setattr(TP, "_fingerprint", lambda st, to: (None, None))
    real = svc.db.execute

    class Db:
        def __getattr__(self, n):
            return getattr(svc.db, n)

        def execute(self, q, *a):
            if "INSERT OR REPLACE INTO training_session_reads" in q:
                calls.append(q)
            return real(q, *a)
    s2 = SimpleNamespace(db=Db(), capture=svc.capture)
    x = {"kind": "project", "name": "p", "start": 0.0, "end": None}
    c = {"end": None, "to": 5, "sets": {}, "dirty": True}
    TP._save_read(s2, svc.capture.store, x, c, now=1000.0)
    c["dirty"] = True
    TP._save_read(s2, svc.capture.store, x, c, now=1000.0 + TP.SAVE_EVERY_S - 1)
    assert len(calls) == 1 and c["dirty"]
    TP._save_read(s2, svc.capture.store, x, c, now=1000.0 + TP.SAVE_EVERY_S)
    assert len(calls) == 1 and not c["dirty"]          # the sets as kept: the position only
    kept = svc.db.query_one("SELECT to_id FROM training_session_reads WHERE k=?",
                            (TP._read_key(x),))
    assert kept["to_id"] == 5
    c.update(dirty=True, changed=True, to=9)
    TP._save_read(s2, svc.capture.store, x, c, now=1000.0 + 2 * TP.SAVE_EVERY_S)
    assert len(calls) == 2 and not c["dirty"] and not c["changed"]


def test_moved_sessions_and_the_kept_session_reads(env):              # noqa: F811
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "son")
    cs = svc.capture.store
    now = time.time()
    ids = [cs.insert({"record_uid": f"m{n}", "ts": now + n, "kind": "backend_call",
                      "client_id": "coordinator", "session_id": "M", "project_id": pid})
           for n, pid in enumerate(["sonsgame", "animaluprising"])]
    _owner(env, "project", "sonsgame", "victor")                  # the son's time ends
    lo = TP.leave_out(svc)
    moved = TP.moved_sessions(svc, lo)
    assert any(m[0] == "coordinator" and m[1] == "M" and abs(m[2] - now) < 1 for m in moved), moved
    out = TP.left_out_rows(svc, lo)
    assert out({"id": ids[1], "project_id": "animaluprising", "client_id": "coordinator",
                "ts": now + 1, "session_id": "M"})
    # the read is kept in the database: a router start carries on from where it stopped
    kept = svc.db.query("SELECT k, to_id FROM training_session_reads")
    assert kept and all(int(r["to_id"]) >= ids[1] for r in kept)
    seen = []
    real = TP._read_span

    def spy(st, x, c, top):
        seen.append(c["to"])
        return real(st, x, c, top)
    TP._SESSIONS.clear()                                          # as after a restart
    import pytest
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(TP, "_read_span", spy)
        TP.left_out_rows(svc, lo)
    assert seen and all(s >= ids[1] for s in seen), seen
    # a kept read whose noted row is another (a restored store) is read again
    svc.db.execute("UPDATE training_session_reads SET fp_uid = 'another'")
    TP._SESSIONS.clear()
    seen.clear()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(TP, "_read_span", spy)
        TP.left_out_rows(svc, lo)
    assert seen and all(s == 0 for s in seen), seen
    # a kept read past the store's newest row (a replaced store) is read again
    svc.db.execute("UPDATE training_session_reads SET to_id = to_id + 1000000")
    TP._SESSIONS.clear()
    seen.clear()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(TP, "_read_span", spy)
        TP.left_out_rows(svc, lo)
    assert seen and all(s == 0 for s in seen), seen


def test_the_build_refuses_when_moved_sessions_cannot_be_read(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "son")
    _owner(env, "project", "sonsgame", "victor")

    def boom(*a, **k):
        raise RuntimeError("store unreadable")

    def never(*a, **k):
        raise AssertionError("the worker must not start")
    monkeypatch.setattr(TP, "moved_sessions", boom)
    monkeypatch.setattr(TP.subprocess, "Popen", never)
    monkeypatch.setattr(TP, "running", lambda: False)
    out = TP.start(svc)
    assert "users' rows" in out.get("refused", ""), out


def test_the_build_finds_moved_sessions_in_the_training_store(tmp_path):
    """The capture store pruned the son's turn; the training store still has it, so the key's
    later call of the session in AU stays out (no moved list from the router at all)."""
    from foundry_router import training_prep_worker as w
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    _call(st, "sonsgame", "S", 100, "coordinator")
    _call(st, "au", "S", 200, "coordinator")
    _call(st, "au", "S", 300, "other-key")            # after the cut: the session ended there
    _call(st, "au", "R", 250, "")                      # no key: never followed
    lo = {"spans": [{"kind": "project", "name": "sonsgame", "start": 0.0, "end": 150.0,
                     "owner": "son"}]}
    m = w.write_version(st, tmp_path / "o", "all-sessions", 32768, "json", today="2026-12-15",
                        leave_out=json.loads(json.dumps(lo)))
    assert m["left_out"]["calls"] == 3, m             # the son's call, then AU's S from 200 on
    text = (tmp_path / "o" / "2026-12-15" / "train.jsonl").read_text(encoding="utf-8")
    assert "Built R." in text and "Built S." not in text


def test_a_row_with_no_key_is_followed_only_within_its_project(env):    # noqa: F811
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "son")
    cs = svc.capture.store
    now = time.time()
    ids = [cs.insert({"record_uid": f"k{n}", "ts": now + n, "kind": "backend_call",
                      "client_id": "", "session_id": "K", "project_id": pid})
           for n, pid in enumerate(["sonsgame", "animaluprising"])]
    lo = {**TP.leave_out(svc), "at": now + 10 ** 7}
    out = TP.left_out_rows(svc, lo)
    assert not out({"id": ids[1], "project_id": "animaluprising", "client_id": "",
                    "ts": now + 1, "session_id": "K"})
    assert not any(m[1] == "K" for m in TP.moved_sessions(svc, lo))


def test_one_dataset_start_at_a_time(env, monkeypatch):                  # noqa: F811
    import threading
    svc = env["svc"]
    gate, inside, calls = threading.Event(), threading.Event(), []

    def slow(svc, build=True):
        calls.append(1)
        inside.set()
        gate.wait(5)
        return {"state": "running"}
    monkeypatch.setattr(TP, "_start_one", slow)
    monkeypatch.setattr(TP, "running", lambda: False)
    t = threading.Thread(target=TP.start, args=(svc,))
    t.start()
    assert inside.wait(5)
    TP.start(svc)                                     # the second start returns at once
    gate.set()
    t.join(5)
    assert calls == [1]
    TP.start(svc)                                     # the lock was given back
    assert calls == [1, 1]


def test_the_clients_rojo_serves_on_the_kit_games_port(tmp_path):
    """Read at every client start from the game checkout (an install clones the game after
    it writes client.toml)."""
    from foundry_client import components as C
    from foundry_client import config
    game = tmp_path / "g"
    game.mkdir()
    cfg = config._merge(config.DEFAULTS, {"workspace": {"game": str(game)}})   # noqa: SLF001
    assert C.build(cfg)["rojo"].port == 34872                    # no game.toml (AU)
    (game / "game.toml").write_text("[ports]\nrojo = 34874\n", encoding="utf-8")
    assert C.build(cfg)["rojo"].port == 34872                    # not a kit game
    (game / "game.toml").write_text('[game]\nkit_version = "1.2.0"\n[ports]\nrojo = 34874\n',
                                    encoding="utf-8")
    spec = C.build(cfg)["rojo"]
    assert spec.port == 34874 and "34874" in spec.argv
    set_ = config._merge(cfg, {"components": {"rojo": {"port": 35000}}})      # noqa: SLF001
    assert C.build(set_)["rojo"].port == 35000                   # a port someone set stays


def test_nobody_left_out_reads_nothing_more():
    t = TP.span_test({"spans": [], "at": 1000.0})
    assert t is not None and not hasattr(t, "add_moved")          # the snapshot test alone
    t2 = TP.span_test({"spans": [{"kind": "client", "name": "k", "start": 0.0, "end": None}],
                       "at": 1000.0})
    assert hasattr(t2, "add_moved")
