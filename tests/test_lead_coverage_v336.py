"""v0.181.336 (gap audit release 2, Lead coverage), router side: checks that skipped in
silence now alert (a locked secret store under the mirror check and an enrolment, a New game
repo the undo could not take back), and self-repair comes before an alert (a failed mirror
is synced once through Forgejo; a failed git server backup is asked for once more)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from foundry_router import git_repos as GR
from foundry_router import git_servers as GS
from tests.test_git_repos_v333 import _iso, _known, _token, env  # noqa: F401  (fixture)
from tests.test_git_servers_v332 import _add, _body, probed  # noqa: F401  (fixture)


# ---- the mirror check: one sync before the alert ---------------------------------------------

def test_a_failing_mirror_is_synced_once_before_it_alerts(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _known(env, "pm")
    _token(env, "pm")
    env["fake"].repos[("victor", "pm")] = {"keys": [], "push_mirrors": [], "mirror": False}
    m = GR.add_mirror(svc, "git-lan", "pm", "push", "victor", "pm",
                      "https://github.com/v/pm.git", "GITHUB_MIRROR_TOKEN", "test")
    synced = []
    monkeypatch.setattr(GR, "sync_mirror", lambda svc_, row: synced.append(row["id"]) or "")
    key = f"git_mirror:pm:push:{m['id']}"
    now = time.time()
    pm = env["fake"].repos[("victor", "pm")]["push_mirrors"][0]
    pm["last_update"], pm["last_error"] = _iso(now - 60), "authentication failed"
    assert GR.check_mirrors(svc, now) == 0 and synced == [m["id"]]       # synced, not alerted
    assert not svc.db.query_one("SELECT 1 AS x FROM cc_alerts WHERE dedupe_key=?", (key,))
    assert GR.check_mirrors(svc, now) == 1 and synced == [m["id"]]       # did not help: alert
    pm["last_error"] = ""
    assert GR.check_mirrors(svc, now) == 0                               # clean again
    pm["last_error"] = "authentication failed"
    assert GR.check_mirrors(svc, now) == 0 and len(synced) == 2          # a new run: sync first


def test_a_refused_sync_alerts_at_once(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _known(env, "pm3")
    _token(env, "pm3")
    env["fake"].repos[("victor", "pm3")] = {"keys": [], "push_mirrors": [], "mirror": False}
    GR.add_mirror(svc, "git-lan", "pm3", "push", "victor", "pm3",
                  "https://github.com/v/pm3.git", "GITHUB_MIRROR_TOKEN", "test")
    now = time.time()
    pm = env["fake"].repos[("victor", "pm3")]["push_mirrors"][0]
    pm["last_update"], pm["last_error"] = _iso(now - 60), "authentication failed"
    # the fake Forgejo has no sync route: refused, so the alert is not held back
    assert GR.check_mirrors(svc, now) == 1
    assert any(c[0] == "POST" and c[1].endswith("/push_mirrors-sync")
               for c in env["fake"].calls)


def test_a_mirror_that_is_gone_alerts_without_a_sync(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _known(env, "pm4")
    _token(env, "pm4")
    env["fake"].repos[("victor", "pm4")] = {"keys": [], "push_mirrors": [], "mirror": False}
    GR.add_mirror(svc, "git-lan", "pm4", "push", "victor", "pm4",
                  "https://github.com/v/pm4.git", "GITHUB_MIRROR_TOKEN", "test")
    monkeypatch.setattr(GR, "sync_mirror", lambda *a: pytest.fail("synced"))
    env["fake"].repos[("victor", "pm4")]["push_mirrors"].clear()      # removed in Forgejo
    assert GR.check_mirrors(svc, time.time()) == 1


def test_sync_mirror_names_the_forgejo_routes(monkeypatch):
    calls = []
    monkeypatch.setattr(GR, "server_row", lambda svc, name: {"name": name})
    monkeypatch.setattr(GR, "api", lambda svc, row, method, path, **kw: (
        calls.append((method, path)) or (200, {})))
    svc = SimpleNamespace()
    assert GR.sync_mirror(svc, {"server": "s", "owner": "o", "repo": "r", "kind": "push"}) == ""
    assert GR.sync_mirror(svc, {"server": "s", "owner": "o", "repo": "r", "kind": "pull"}) == ""
    assert calls == [("POST", "/api/v1/repos/o/r/push_mirrors-sync"),
                     ("POST", "/api/v1/repos/o/r/mirror-sync")]
    monkeypatch.setattr(GR, "api", lambda *a, **k: (403, {"message": "no"}))
    assert "refused" in GR.sync_mirror(svc, {"server": "s", "owner": "o", "repo": "r",
                                             "kind": "pull"})


def test_a_locked_store_under_the_mirror_check_alerts(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _known(env, "au2")
    GR.add_mirror(svc, "git-lan", "au2", "pull", "victor", "AU2",
                  "https://github.com/Vipast82/AnimalUprising.git", "", "test")

    def locked(svc_, m):
        raise GS.GitServerError("locked", "secrets_locked", 503)
    monkeypatch.setattr(GR, "read_mirror", locked)
    assert GR.check_mirrors(svc) == 0
    a = svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key='secrets_locked'")
    assert a and a["status"] == "new" and "mirror" in a["title"]


# ---- an enrolment refused by a locked store ------------------------------------------------

def test_an_enrolment_refused_by_a_locked_store_alerts(app, client, probed):  # noqa: F811
    code = _add(client)["code"]
    r = client.post(GS.ENROLL_PATH, json=_body(code))
    assert r.status_code == 503
    svc = app.state.services
    a = svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key='secrets_locked'")
    assert a and "could not enrol" in a["title"] and "git-lan" in a["detail"]


# ---- a failed backup is tried once more ---------------------------------------------------

def _svc():
    return SimpleNamespace(config_store=SimpleNamespace(config=SimpleNamespace(
        git_servers=SimpleNamespace(backup_alert_hours=36, offline_alert_hours=6))))


def test_a_failed_backup_is_asked_for_once_before_it_alerts():
    svc = _svc()
    now = time.time()
    failed = {"backup": {"ok": False, "detail": "the copy failed", "last_ts": now - 86400,
                         "tried_ts": now - 60}}
    row = {"name": "git-lan", "enrolled_ts": now - 7 * 86400, "last_seen": now,
           "status": json.dumps(failed)}
    assert GS.backup_now(svc, "git-lan", failed, now) is True
    assert GS.backup_now(svc, "git-lan", failed, now) is False          # asked once
    state, probs = GS.graded(svc, row, now)
    assert probs and probs[0][1] == "note" and "a new one was asked for" in probs[0][0]
    # the retry failed too (a new tried_ts): the alert
    again = {"backup": {**failed["backup"], "tried_ts": now + 600}}
    assert GS.backup_now(svc, "git-lan", again, now + 700) is False
    state, probs = GS.graded(svc, {**row, "status": json.dumps(again)}, now + 700)
    assert probs[0][1] == "high" and "failed" in probs[0][0]
    # the retry never reported: the alert after the wait
    state, probs = GS.graded(svc, row, now + GS.BACKUP_RETRY_WAIT_S + 1)
    assert probs[0][1] == "high"
    # an older installer reports no tried_ts: never asked, alerted at once as before
    old = {"backup": {k: v for k, v in failed["backup"].items() if k != "tried_ts"}}
    assert GS.backup_now(svc, "old-git", old, now) is False
    state, probs = GS.graded(svc, {**row, "name": "old-git", "status": json.dumps(old)}, now)
    assert probs[0][1] == "high"
    # a good backup ends the run: the next failure is asked for again
    good = {"backup": {"ok": True, "last_ts": now + 800, "tried_ts": now + 800}}
    assert GS.backup_now(svc, "git-lan", good, now + 800) is False
    assert GS.backup_now(svc, "git-lan", failed, now + 900) is True


def test_the_report_answer_carries_the_backup_request(app, client, probed):  # noqa: F811
    from tests.test_git_servers_v332 import _unlock
    _unlock(client)
    code = _add(client)["code"]
    e = client.post(GS.ENROLL_PATH, json=_body(code)).json()
    h = {"authorization": "Bearer " + e["report_token"]}
    st = {"foundry": "0.181.336", "backup": {"ok": False, "detail": "copy failed",
                                             "last_ts": time.time() - 3600,
                                             "tried_ts": time.time()}}
    r = client.post(GS.STATUS_PATH, json=st, headers=h).json()
    assert r["backup_now"] is True
    assert "backup_now" not in client.post(GS.STATUS_PATH, json=st, headers=h).json()
    row = GS.store_svc(app.state.services).get("git-lan")
    assert json.loads(row["status"])["backup"]["tried_ts"] > 0


def test_the_installer_starts_a_backup_when_asked():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "install" / "git-server.sh").read_text(
        encoding="utf-8")
    assert 'data.get("backup_now") is True' in text
    assert '"systemctl", "start", "--no-block", "foundry-git-backup.service"' in text


def test_the_installer_report_carries_the_backup_try_time(tmp_path):
    """The status helper's own Python (run here as written) keeps tried_ts."""
    import subprocess
    import sys
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "install" / "git-server.sh").read_text(
        encoding="utf-8")
    blocks = [b.split("\nPY\n", 1)[0] for b in text.split("<<'PY'\n")[1:]]
    [code] = [b for b in blocks if 'out["backup"] = ' in b]
    bj = tmp_path / "backup.json"
    bj.write_text(json.dumps({"ok": False, "detail": "x", "last_ts": 1.0, "tried_ts": 2.0}))
    r = subprocess.run([sys.executable, "-c", code, str(bj), "0.181.336", "13.0.1", "40", "100",
                        "3", "60"], capture_output=True, text=True, check=True)
    assert json.loads(r.stdout)["backup"]["tried_ts"] == 2.0


# ---- a New game the undo could not take back ------------------------------------------------

def test_a_lan_undo_that_did_not_finish_alerts(monkeypatch):
    from foundry_router import new_game as NG
    alerts, logs = [], []
    svc = SimpleNamespace(db=SimpleNamespace(log_event=lambda *a: logs.append(a)),
                          control=SimpleNamespace(raise_alert=lambda *a: alerts.append(a)))
    monkeypatch.setattr(GR, "undo_repo", lambda *a: ["the repo victor/crash"])
    NG._undo_lan(svc, {"server": "git-lan", "owner": "victor", "repo": "crash"}, "crash")
    [a] = alerts
    assert a[0] == "new_game_undo:crash" and a[1] == "git_server"
    assert "victor/crash" in a[4] and logs
    alerts.clear()
    monkeypatch.setattr(GR, "undo_repo", lambda *a: [])
    NG._undo_lan(svc, {"server": "git-lan", "owner": "victor", "repo": "crash"}, "crash")
    assert alerts == []


# ---- a slot release the old project's coordinator queued -----------------------------------

def test_a_queued_release_can_be_cancelled_and_a_late_release_gives_it_back(app, client,
                                                                          monkeypatch):
    from foundry_router import slot_pool as RSP
    from tests.test_slot_pool_v307 import _beat, _slot
    monkeypatch.setattr(RSP, "RUN_INLINE", True)
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "queued", "a gate holds slot-2", {})
    r = client.post("/admin/api/machines/slot-2/assign/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["move"]["state"] == "cancelled"
    # the coordinator releases it later anyway: the slot is given back to its project
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    back = [x for x in svc.control.claim("coordinator:ws", ["animaluprising"], [])
            if x["kind"] == "slot_assigned"]
    assert back and back[0]["payload"]["slot"] == "slot-2"
