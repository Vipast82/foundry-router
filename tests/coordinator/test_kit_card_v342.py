"""v0.181.342 (gap audit item 32, plan 7.2): the New game page's Kit card. Check the kit and
Upgrade the kit are control actions (kit_status, kit_upgrade) the router stores for a game a
coordinator runs and the coordinator runs through `kit status` / `kit upgrade`, the upgrade's
branch queued as a Repo change. End to end: the router's real ControlCenter, the real control
channel and coordinator, and the real kit upgrade on a seeded kit game."""

import pytest

from foundry_coordinator import newgame as NG
from foundry_router.control_center import ControlError
from tests.coordinator.test_control_bridge import act
from tests.coordinator.test_control_bridge import env  # noqa: F401
from tests.coordinator.test_kit_upgrade_v334 import kit  # noqa: F401
from tests.coordinator.test_kit_upgrade_v334 import kit_v11, seed


def _head(g):
    import subprocess
    return subprocess.run(["git", "-C", str(g), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def _dirty(g):
    import subprocess
    return subprocess.run(["git", "-C", str(g), "status", "--porcelain"], capture_output=True,
                          text=True, check=True).stdout.strip()


def _point_at(env, g):
    """The coordinator's project now works in the seeded kit game."""
    P = env["c"].projects["game"]
    object.__setattr__(P.profile, "workspace", str(g))


def test_a_kit_action_needs_a_coordinator_that_runs_the_game(env):     # noqa: F811
    cc = env["cc"]
    with pytest.raises(ControlError) as e:
        act(cc, kind="kit_status", task_id="")
    assert e.value.status == 409 and "no coordinator runs game" in str(e.value)
    env["ch"].poll()                                     # the heartbeat declares the game
    a = act(cc, kind="kit_status", task_id="")
    assert a["status"] == "accepted" and a["summary"] == "check game's kit (kit status)"
    with pytest.raises(ControlError) as e:              # a session limited to other games
        cc.create_action("son", ["other"], {"kind": "kit_upgrade", "project_id": "game",
                                            "idempotency_key": "k-limited-1"})
    assert e.value.status == 403


def test_a_game_made_without_the_kit_is_rejected_with_the_reason(env):  # noqa: F811
    cc, ch = env["cc"], env["ch"]
    ch.poll()
    a = act(cc, kind="kit_status", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "rejected" and "KIT NOT DONE" in v["status_detail"]
    assert any("KIT NOT DONE" in x for x in v["result"]["lines"])


def test_check_and_upgrade_the_kit_end_to_end(env, kit, tmp_path, monkeypatch):  # noqa: F811
    cc, ch = env["cc"], env["ch"]
    kd, root = kit
    sub = tmp_path / "kitgame"                          # the env's own repo is tmp_path/game
    sub.mkdir()
    g = seed(sub, kd)
    monkeypatch.setattr(NG, "KIT_DIR", kd)
    # the env's T1 is mid-sprint: the real safe point refuses the upgrade (its own test below
    # tries the other refusals); then the checkout counts as quiet
    from foundry_coordinator import prep_queue as PQ0              # the coordinator's own kit
    _point_at(env, g)
    ch.poll()
    a = act(cc, kind="kit_status", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "applied", (v["status_detail"], v.get("result"))
    assert v["status_detail"].startswith("kit v1.0.0 -> v1.0.0")
    kit_v11(kd, root)
    a = act(cc, kind="kit_status", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "applied" and v["status_detail"].startswith("kit v1.0.0 -> v1.1.0")
    assert any(x.startswith("TAKE    docs/C.md") for x in v["result"]["lines"])
    head = _head(g)                                                    # status changes nothing
    a = act(cc, kind="kit_upgrade", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "rejected" and "not now: T1 is IMPLEMENTING" in v["status_detail"]
    monkeypatch.setattr(PQ0, "safe_point", lambda c, P, cfg=None: (True, ""))
    a = act(cc, kind="kit_upgrade", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "applied", (v["status_detail"], v.get("result"))
    assert v["status_detail"].startswith("KIT QUEUED as Repo change ")
    eid = v["result"]["queued"]
    from foundry_coordinator import prep_queue as PQ
    e = [x for x in PQ.entries(env["store"], "game") if x["id"] == eid][0]
    assert e["kind"] == "branch" and e["source"].startswith("kit/upgrade-1.1.0-")
    assert "control center" in e["created_by"]
    assert _head(g) == head and not _dirty(g)                         # the tree is untouched
    ev = env["store"].events("game")
    assert any(x["kind"] == "kit_upgrade" for x in ev)
    # a second upgrade while that Repo change waits is refused, naming it
    a = act(cc, kind="kit_upgrade", task_id="")
    ch.poll()
    v = cc.action_view(a["action_id"])
    assert v["status"] == "rejected" and eid in v["status_detail"]
    assert "still pending" in v["status_detail"]
    assert len([x for x in PQ.entries(env["store"], "game") if x["kind"] == "branch"]) == 1


def test_a_read_only_key_and_an_older_coordinator_are_refused(env, monkeypatch):  # noqa: F811
    cc, ch = env["cc"], env["ch"]
    ch.poll()
    with pytest.raises(ControlError) as e:              # a key without the operator scope
        cc.create_action("viewer", [], {"kind": "kit_status", "project_id": "game",
                                        "idempotency_key": "k-readonly-1"}, scopes=["read"])
    assert e.value.status == 403 and "the kit actions need an operator session" in str(e.value)
    # a coordinator from before v0.181.342 declares no kit feature: refused, never left waiting
    import json
    for r in cc.db.query("SELECT source_id, detail FROM cc_sources"):
        d = json.loads(r["detail"] or "{}")
        d["features"] = [f for f in d.get("features") or [] if f != "kit"]
        with cc._tx() as c:
            c.execute("UPDATE cc_sources SET detail=? WHERE source_id=?",
                      (json.dumps(d), r["source_id"]))
    assert cc.coordinator_online("game") and not cc.coordinator_online("game", "kit")
    with pytest.raises(ControlError) as e:
        act(cc, kind="kit_upgrade", task_id="")
    assert e.value.status == 409 and e.value.code == "no_kit_feature"


def _upgrade(env):
    cc, ch = env["cc"], env["ch"]
    a = act(cc, kind="kit_upgrade", task_id="")
    ch.poll()
    return cc.action_view(a["action_id"])


def test_an_upgrade_waits_for_a_quiet_checkout_and_pushed_commits(env, kit, tmp_path,  # noqa: F811
                                                                  monkeypatch):
    import subprocess
    from foundry_coordinator import prep_queue as PQ
    kd, root = kit
    sub = tmp_path / "kitgame"
    sub.mkdir()
    g = seed(sub, kd)
    monkeypatch.setattr(NG, "KIT_DIR", kd)
    _point_at(env, g)
    kit_v11(kd, root)
    env["ch"].poll()
    monkeypatch.setattr(PQ, "safe_point", lambda c, P, cfg=None: (False, "T1 is IMPLEMENTING "
                                                                         "(mid-sprint)"))
    v = _upgrade(env)
    assert v["status"] == "rejected" and "not now: T1 is IMPLEMENTING" in v["status_detail"]
    monkeypatch.setattr(PQ, "safe_point", lambda c, P, cfg=None: (True, ""))
    # HEAD ahead of its upstream: a commit the remote lacks would ride on the kit branch
    bare = tmp_path / "kitgame-remote.git"
    git = lambda *a: subprocess.run(["git", "-C", str(g), *a], capture_output=True,  # noqa: E731
                                    text=True, check=True)
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git("remote", "add", "origin", str(bare))
    git("push", "-q", "-u", "origin", "HEAD")
    (g / "local.txt").write_text("x\n", encoding="utf-8")
    git("add", "local.txt")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "local only")
    v = _upgrade(env)
    assert v["status"] == "rejected" and "HEAD has 1 commit(s) the remote does not" in \
        v["status_detail"]
    assert not [x for x in PQ.entries(env["store"], "game") if x["kind"] == "branch"]
    git("push", "-q")
    v = _upgrade(env)
    assert v["status"] == "applied", (v["status_detail"], v.get("result"))
    eid = v["result"]["queued"]
    # a failed kit Repo change holds the next upgrade as a pending one does
    PQ._set(env["store"], eid, status="failed")
    v = _upgrade(env)
    assert v["status"] == "rejected" and f"{eid}" in v["status_detail"] and "still failed" in \
        v["status_detail"]


def test_the_coordinator_declares_the_kit_actions(env):                 # noqa: F811
    b = env["ch"]._beat()
    assert {"kit_status", "kit_upgrade"} <= set(b["source"]["capabilities"]["actions"])
    assert "kit" in b["features"]
