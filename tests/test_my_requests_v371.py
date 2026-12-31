"""v0.181.371 (gap audit B10, B11, B13, B14): a user's own request rows on My account, the track a
slot is bound to, the note about a git server's weekly Proxmox backup, and old texts that are
gone."""
import json
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import git_servers as GS
from foundry_router import slot_pool as SP
from tests.test_git_servers_v332 import _enrolled, probed  # noqa: F401
from tests.test_training_usage_v326 import H, _login, env  # noqa: F401
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"


def _call(svc, summary, client, ago=0.0, ms=100, project="", error="", models=None):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=ago)).isoformat()
    svc.db.execute("INSERT INTO request_log (ts, persona, status, summary, project_id, client_id,"
                   " duration_ms, models_used, est_cost_usd, error, outcome, served_backend) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (ts, "Foundry-Chat", "error" if error else "ok", summary, project, client, ms,
                    json.dumps(models or []), 0.0123456, error, "error" if error else "ok",
                    "meridian"))


def test_a_user_reads_only_the_calls_of_their_own_keys(env):              # noqa: F811
    svc = env["svc"]
    time.sleep(0.2)          # each call below began 100 ms before it was written: after the key
    _call(svc, "mine", "sons-key", project="sonsgame",
          models=[{"model": "claude-secret", "backend": "meridian", "prompt_tokens": 5,
                   "completion_tokens": 2}, {"prompt_tokens": 7}])
    _call(svc, "admins on the sons game", "coordinator", project="sonsgame")
    _call(svc, "admins", "coordinator")
    _call(svc, "no key", None)
    _call(svc, "mine failed", "sons-key", error="account victor@example.com is out of quota")
    assert TestClient(env["peer"], base_url="https://testserver").get(
        "/auth/me/requests").status_code in (401, 403)
    c = _login(env)
    r = c.get("/auth/me/requests")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    rows = r.json()["requests"]
    assert [x["summary"] for x in rows] == ["mine failed", "mine"] and r.json()["more"] is False
    assert (rows[1]["input_tokens"], rows[1]["output_tokens"], rows[1]["cost_usd"]) == (12, 2, 0.0123)
    assert rows[0]["status"] == "error" and rows[1]["project"] == "sonsgame"
    for hidden in ("meridian", "claude-secret", "quota", "example.com", "admins"):
        assert hidden not in r.text
    # paging, and limits that are out of range
    p = c.get("/auth/me/requests?limit=1").json()
    assert [x["summary"] for x in p["requests"]] == ["mine failed"] and p["more"] is True
    p = c.get(f"/auth/me/requests?limit=1&before={p['requests'][0]['id']}").json()
    assert [x["summary"] for x in p["requests"]] == ["mine"] and p["more"] is False
    assert len(c.get("/auth/me/requests?limit=0&before=-4").json()["requests"]) == 1
    # an admin's own page: only their own named keys (none here)
    assert _login(env, "victor").get("/auth/me/requests").json()["requests"] == []
    from foundry_router.route_classes import OWN
    assert "/auth/me/requests" in OWN


def test_a_key_that_changed_hands_never_shows_the_owner_before(env):      # noqa: F811
    svc = env["svc"]
    _call(svc, "victors secret question", "coordinator", ago=60)
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "handed", "key_hash": "h" * 64, "scopes": ["inference"]}))
    _call(svc, "victors old question", "handed", ago=60)
    time.sleep(0.02)
    r = env["c"].post("/admin/api/owners", headers=H, json={"kind": "client", "name": "handed",
                                                            "owner": "son"})
    assert r.status_code == 200, r.text
    time.sleep(0.02)
    _call(svc, "victors long question", "handed", ms=30_000)   # began before, ended after
    _call(svc, "the sons question", "handed", ms=1)
    rows = _login(env).get("/auth/me/requests").json()["requests"]
    assert [(x["key"], x["summary"]) for x in rows] == [("handed", "the sons question")]
    # the left-out rows never stop the paging
    p = _login(env).get("/auth/me/requests?limit=1").json()
    assert p["more"] is True and p["next"]
    p = _login(env).get(f"/auth/me/requests?limit=1&before={p['next']}").json()
    assert p["requests"] == [] and p["more"] is False
    # and back: the next owner does not read the son's
    r = env["c"].post("/admin/api/owners", headers=H, json={"kind": "client", "name": "handed",
                                                            "owner": "victor"})
    assert r.status_code == 200, r.text
    assert _login(env, "victor").get("/auth/me/requests").json()["requests"] == []
    assert _login(env).get("/auth/me/requests").json()["requests"] == []


@pytest.mark.skipif(not shutil.which("node"), reason="no node")
def test_the_account_page_draws_the_rows():
    s = (STATIC / "account.html").read_text(encoding="utf-8")
    a = s.index("function reqRow(")
    fn = s[a:s.index("\n}", a) + 2]
    js = ("const esc = v => String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;')"
          ".replace(/\"/g,'&quot;');\n" + fn + "\nconsole.log(reqRow(" + json.dumps(
              {"id": 1, "ts": "2026-12-21T10:00:00+00:00", "key": "k", "project": "g",
               "persona": "P", "summary": "<img src=x>", "input_tokens": 1500,
               "output_tokens": 2, "duration_ms": 1200, "cost_usd": 0, "status": "ok"}) + "));")
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert "&lt;img" in r.stdout and "<img" not in r.stdout
    assert "/auth/me/requests" in s


def test_the_time_before_the_history_is_nobodys(env):                     # noqa: F811
    from foundry_router import training_prep as TP
    svc = env["svc"]
    _call(svc, "whose was it", "sons-key", ago=3600)
    TP.observe(svc, "client", "sons-key", "son")
    svc.db.execute("UPDATE training_owner_spans SET start_ts=0 WHERE name='sons-key'")
    svc.db.execute("INSERT OR REPLACE INTO training_spans_meta (k, v) VALUES ('migrated', ?)",
                   (str(time.time() - 60),))
    _call(svc, "the sons question", "sons-key", ms=1)
    rows = _login(env).get("/auth/me/requests").json()["requests"]
    assert [x["summary"] for x in rows] == ["the sons question"]


# ------------------------------------------------------------------ B11: the bound track

def test_a_slot_names_the_track_bound_to_it(app, client):
    from tests.test_gap_slots_v337 import _beat
    from tests.test_slot_pool_v307 import _slot
    svc = _slot(app, client)

    def rows():
        return next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
                    if x["name"] == "slot-2")["tracks"]
    assert rows() == []
    _beat(svc, "animaluprising", tracks={"animaluprising": {"tracks": [
        {"name": "ux", "state": "running", "slot": "slot-2", "current_sprint": "UX-4"},
        {"name": "lane-1", "state": "merging", "host": "slot-2"},
        {"name": "old", "state": "merged", "slot": "slot-2"},
        {"name": "other", "state": "running", "slot": "slot-3"}]}})
    assert rows() == [{"track": "lane-1", "sprint": ""}, {"track": "ux", "sprint": "UX-4"}]
    assert SP.slot_tracks(svc, "", "slot-2") == [] and SP.slot_tracks(svc, "crashmageddon",
                                                                      "slot-2") == []
    # nothing an offline coordinator said counts
    svc.db.execute("UPDATE cc_sources SET last_seen=0")
    assert rows() == []


# ------------------------------------------------------------------ B13: the Proxmox backup

def _problems(client):
    return client.get("/admin/api/git-servers").json()["servers"][0]


def test_a_git_server_asks_for_its_weekly_proxmox_backup(app, client, probed):   # noqa: F811
    svc = app.state.services
    assert client.post("/admin/api/git-servers/git-lan/pve-backup",
                       json={"on": True}).status_code == 404            # not enrolled
    _enrolled(client, probed)
    name = _problems(client)["name"]
    assert not [p for p in _problems(client)["problems"] if "Proxmox" in str(p)]   # a new one
    svc.db.execute("UPDATE git_servers SET enrolled_ts=?", (time.time() - 2 * 86400,))
    row = svc.db.query_one("SELECT * FROM git_servers WHERE name=?", (name,))
    sev = dict((t, s) for t, s in GS.graded(svc, row)[1])
    assert [s for t, s in sev.items() if "Proxmox" in t] == ["note"]       # shown, no alert
    assert client.post(f"/admin/api/git-servers/{name}/pve-backup",
                       json={"on": "yes"}).status_code == 400
    r = client.post(f"/admin/api/git-servers/{name}/pve-backup", content=b"{",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    r = client.post(f"/admin/api/git-servers/{name}/pve-backup", json={"on": True})
    assert r.status_code == 200 and r.json()["pve_backup_ts"] > 0
    g = _problems(client)
    assert g["pve_backup_ts"] and not [p for p in g["problems"] if "Proxmox" in str(p)]
    svc.db.execute("UPDATE git_servers SET pve_backup_ts=?", (time.time() - 100 * 86400,))
    assert [p for p in _problems(client)["problems"] if "last checked 100 days ago" in str(p)]
    client.post(f"/admin/api/git-servers/{name}/pve-backup", json={"on": False})
    assert _problems(client)["pve_backup_ts"] is None
    # an old database gets the column
    svc.db.execute("ALTER TABLE git_servers DROP COLUMN pve_backup_ts")
    GS.GitServers(svc.db).pve_backup(name, True)
    s = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "/pve-backup`" in s and "data-gs-pve" in s


# ------------------------------------------------------------------ B14: old texts

def test_old_texts_are_gone():
    assert not (ROOT / "tools" / "migrate_au_watcher.py").exists()
    for f in ("foundry_coordinator/projects/roblox/reference_render.py",
              "foundry_coordinator/projects/roblox/review_sheet.py",
              "foundry_coordinator/projects/roblox/studio_gate.py"):
        assert "AU checkout" not in (ROOT / f).read_text(encoding="utf-8")
    plan = (ROOT / "docs/plans/ROBLOX_GAME_FACTORY_PLAN.md").read_text(encoding="utf-8")
    assert "Nothing is built" not in plan and "Changed on purpose" in plan
    slots = (ROOT / "docs/INSTALL_SLOTS.md").read_text(encoding="utf-8")
    assert "Do not enrol a Windows slot yet" in slots and "a Windows slot holds lanes\n" not in slots
