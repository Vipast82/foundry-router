"""v0.181.404, self_update.py and update_box.py: a newer signed release is shown, only the owner
starts an update or lets the router do it by itself, and the helper gets a version and no more."""
import json
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime

import pytest

from foundry_router import client_auth, self_update as su, update_box as box, usage_stop as us
from foundry_router.config import ClientConfig, UpdatesConfig
from foundry_router.main import create_app
from tests.test_users_v315 import KEY, H, _admin, _csrf, _login, _on, env as users_env  # noqa: F401

NEW, NEXT = "0.999.1", "0.999.2"
A = "/admin/api/update"
CHAT = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN}
OK = {**H, us.PROOF_HEADER: KEY}


@pytest.fixture
def u(users_env, monkeypatch, tmp_path):  # noqa: F811
    data = tmp_path / "update-data"
    data.mkdir()
    monkeypatch.setattr(su, "_data", lambda: data)
    monkeypatch.setattr(su, "_gap", {"n": 0})
    svc = users_env["svc"]
    monkeypatch.setattr(su, "newest", lambda: rel())
    svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=True))

    class U:
        c, s, d, env = users_env["c"], svc, data, users_env
    says(data)
    su.look(svc)
    return U


def rel(v=NEW, signed=True):
    return {"version": v, "name": f"v{v}", "at": "2026-12-26T01:00:00Z", "url": "https://github.com/x",
            "notes": "## What\n<img src=x onerror=alert(1)>", "signed": signed, "why": ""}


def says(data, last=None, stuck=None, beat=None, **facts):
    box.put(data, json.dumps({"helper": "1", "beat": beat if beat is not None else time.time(), "stuck": stuck, "last": last,
                              "facts": {"folder": "/srv/router", "free_kb": 90 << 20, "docker_free_kb": 90 << 20,
                                        "blocked": "", **facts}}).encode())


def start(u, headers=OK, **b):
    return u.c.post(A + "/start", json={"version": NEW, **b}, headers=headers)


# ------------------------------------------------------------------ who may

def test_nobody_but_the_owner_starts_one(u):
    u.s.config_store.config.clients.append(ClientConfig(name="tool", key="tool-key-1234567890", scopes=["inference"]))
    for h in (H, {**H, us.PROOF_HEADER: "wrong"}, {**H, us.PROOF_HEADER: "tool-key-1234567890"},
              {**CHAT, us.PROOF_HEADER: KEY}, {**CHAT, client_auth.INTERNAL_ACTOR_HEADER: "user:victor"}):
        r = start(u, h)
        assert r.status_code == 403 and r.json()["code"] == "admin_key_needed", r.text
    assert box.waiting(u.d) == ""
    r = start(u)
    assert r.status_code == 200, r.text
    m = re.fullmatch(r"update 0\.999\.1 ([0-9a-f]{32})", box.waiting(u.d))
    assert m and r.json()["asked"]["id"] == m.group(1) and r.json()["asked"]["by"].startswith("the admin key")
    assert start(u).json()["code"] == "under_way"


def test_an_open_page_shows_the_command_and_starts_nothing(u):
    u.s.config_store.config.client_auth.protect_admin = False
    assert start(u).json()["code"] == "protect_first" and box.waiting(u.d) == ""
    r = u.c.put("/admin/api/config/updates", json={"auto": True}, headers=OK)
    assert r.status_code == 403 and r.json()["code"] == "protect_first"
    v = u.c.get(A, headers=H).json()
    assert v["available"] and not v["may"] and v["code"] == "protect_first"
    assert v["command"] == "bash install/router-update.sh now" and v["folder"] == "/srv/router"


def test_with_users_on_only_an_admins_own_sign_in(u):
    u.s.config_store.config.client_auth.protect_admin = False
    _admin(u.env)
    _on(u.env, allow_http_login=True)
    assert start(u, OK).json()["code"] == "sign_in_needed"
    assert _login(u.c).status_code == 200
    assert start(u, _csrf(u.c)).status_code == 200
    assert "victor" in su.kept(u.s)["asked"]["by"]


def test_no_other_way_to_switch_it_on(u):
    """Whatever page or tool writes the configuration, ConfigStore.save asks."""
    from foundry_router import chat_router_tools as T
    bundle = {"format": "foundry-router-export", "config": {**u.s.config_store.raw, "updates": {"auto": True}}}
    r = u.c.post("/admin/api/import", json={"bundle": bundle, "sections": ["config"]}, headers=H)
    assert r.status_code == 403 and r.json()["code"] == "admin_key_needed", r.text
    assert not u.s.config_store.config.updates.auto
    with pytest.raises(us.UsageLimitRefused):
        u.s.config_store.save(lambda raw: raw.update(updates={"auto": True}))
    for p in ("update/start", "update/check", "update/cancel", "config/updates"):
        assert T._admin_path_problem("/admin/api/" + p, "POST"), p
        assert T._admin_path_problem("/admin/api/" + p, "POST", True), p
    assert "updates" in T.ADMIN_SECTIONS
    # off again, and how often to look, need no proof; another time while it is on does
    assert u.c.put("/admin/api/config/updates", json={"auto": True, "auto_at": "03:30"}, headers=OK).status_code == 200
    assert u.c.put("/admin/api/config/updates", json={"auto_at": "12:00"}, headers=H).status_code == 403
    assert u.c.put("/admin/api/config/updates", json={"check_hours": 24}, headers=H).status_code == 200
    r = u.c.put("/admin/api/config/updates", json={"auto": False}, headers=H)
    assert r.status_code == 200 and r.json()["settings"] == {"check": True, "check_hours": 24, "auto": False,
                                                              "auto_at": "03:30"}


@pytest.mark.parametrize("bad", [{"auto_at": "24:00"}, {"auto_at": "4"}, {"check_hours": 0}, {"what": 1}, {}])
def test_settings_that_are_wrong(u, bad):
    assert u.c.put("/admin/api/config/updates", json=bad, headers=OK).status_code == 400


def test_a_key_that_the_configuration_names_switches_nothing_on(u, monkeypatch):
    """${NAME} in the configuration and the key's value changed afterwards: asked about all the same."""
    from foundry_router import provider_keys as pk
    monkeypatch.setattr("foundry_router.secrets_api._need_transport", lambda r: None)
    p = "/admin/api/provider-keys/AUTO_X"
    folder = u.s.config_store.path.parent
    assert u.c.put(p, json={"value": "false"}, headers=H).status_code == 200
    u.s.config_store.save(lambda raw: raw.update(updates={"auto": "${AUTO_X}"}))
    for call in (lambda: u.c.put(p, json={"value": "true"}, headers=H),):
        r = call()
        assert r.status_code == 403 and r.json()["code"] == "admin_key_needed"
        assert not u.s.config_store.config.updates.auto and pk.read(folder)["AUTO_X"] == "false"
    # nor by the next start, or the next save of something else
    u.s.config_store.save(lambda raw: raw.update(updates={**raw["updates"], "check_hours": 7}))
    assert not u.s.config_store.load().updates.auto
    r = u.c.put(p, json={"value": "maybe"}, headers=H)
    assert r.status_code == 400 and "nothing was changed" in r.json()["error"] and pk.read(folder)["AUTO_X"] == "false"
    assert u.c.put(p, json={"value": "true"}, headers=OK).status_code == 200
    assert u.s.config_store.config.updates.auto


def test_a_start_cut_off_right_after_a_restore_keeps_what_was_before(tmp_path):
    from foundry_router import backup
    db, cfg = tmp_path / "foundry.sqlite", tmp_path / "config.yaml"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE ug_state (key TEXT PRIMARY KEY, value TEXT);"
                      "INSERT INTO ug_state VALUES ('stop:claude', '{}');")
    con.close()
    cfg.write_text("updates: {auto: false}")
    assert backup.before_restore(tmp_path, db, cfg) == (
        {"stops": [], "by_itself": (False, ""), "paid": False, "keep_admins": [], "keep_projects": []}, False)
    assert not (tmp_path / "restore").exists()
    backup.pending_dir(tmp_path).mkdir(parents=True)
    first, again = backup.before_restore(tmp_path, db, cfg)
    assert first == {"stops": [("stop:claude", "{}")], "by_itself": (False, "04:00"),
                     "paid": False, "keep_admins": [], "keep_projects": []} and not again
    # the files of the backup are in place, and the start was cut off
    db.unlink()
    cfg.write_text("updates: {auto: true}")
    shutil.rmtree(backup.pending_dir(tmp_path))
    assert backup.before_restore(tmp_path, db, cfg) == (first, True)
    # the whole start: nothing of the backup's own is switched on, and the note is gone
    app = create_app(cfg, db)
    s = app.state.services
    assert not s.config_store.config.updates.auto and not (tmp_path / "restore" / "before.json").exists()
    assert s.db.query("SELECT key FROM ug_state WHERE key LIKE 'stop:%'") == [{"key": "stop:claude"}]


def test_a_restored_backup_starts_nothing(u, tmp_path):
    from foundry_router import backup
    with pytest.raises(backup.BackupError):
        backup._safe_name("data/update/request")
    r = u.c.post("/admin/api/backup/restore", json={"passphrase": "x"}, headers=H)
    assert r.status_code == 403 and r.json()["code"] == "admin_key_needed"
    assert u.c.post("/admin/api/backup/restore", json={"passphrase": "x"}, headers=OK).status_code == 400   # (no file)
    u.s.config_store.config.client_auth.protect_admin = False
    assert u.c.post("/admin/api/backup/restore", json={"passphrase": "x"}, headers=H).status_code == 400    # a new router
    u.s.config_store.config.client_auth.protect_admin = True
    for before, stays in (((False, ""), False), ((True, "03:00"), False), ((True, "04:00"), True)):
        u.c.put("/admin/api/config/updates", json={"auto": True, "auto_at": "04:00"}, headers=OK)
        su._keep(u.s, gap={"version": NEW, "at": time.time()}, asked={"version": NEW, "at": 1})
        su.after_restore(u.s.config_store, u.s.db, before)
        assert u.s.config_store.config.updates.auto is stays
        assert not {"gap", "asked"} & set(su.kept(u.s)) and su.kept(u.s)["newest"]
        assert su.kept(u.s)["told"] == su.helper()["last"].get("at")
    f = tmp_path / "c.yaml"
    f.write_text("updates: {auto: true, auto_at: '05:00'}")
    assert su.by_itself(f) == (True, "05:00") and su.by_itself(tmp_path / "none") == (False, "")
    f.write_text("[1")
    assert su.by_itself(f) == (False, "")


# ------------------------------------------------------------------ which release

@pytest.mark.parametrize("version", ["0.1.1", NEXT, "", f"{NEW} x", f"{NEW}\nupdate 9.9.9"])
def test_only_the_release_that_was_shown(u, version):
    r = start(u, version=version)
    assert r.status_code == 409 and r.json()["code"] == "not_available" and box.waiting(u.d) == ""


def test_an_unsigned_an_older_or_the_same_release_is_none(u, monkeypatch):
    for r in (rel(signed=False), rel("0.1.0"), rel(su.here())):
        monkeypatch.setattr(su, "newest", lambda r=r: r)
        su._keep(u.s, newest=None)
        su.look(u.s)
        assert su.available(u.s) == {} and start(u).status_code == 409
        assert u.c.get(A + "/notice", headers=H).json()["available"] == ""


def test_the_newest_release_is_read_with_its_signature(monkeypatch):
    from foundry_router import release_copy as RC
    body = {"tag_name": f"v{NEW}", "name": "x", "body": "notes", "published_at": "2026-12-26T01:00:00Z",
            "html_url": "https://github.com/x", "draft": False, "prerelease": False, "assets": [
                {"name": n, "size": 3, "browser_download_url": f"https://github.com/{n}"}
                for n in ("SHA256SUMS", "SHA256SUMS.sig")]}
    asked = []
    monkeypatch.setattr(RC, "_gh_json", lambda p: (asked.append(p), (200, body))[1])
    monkeypatch.setattr(RC, "_gh_bytes", lambda url, *a, **k: (200, url[-4:].encode()))
    monkeypatch.setattr(RC, "_verify_sig", lambda s, sig, v: {"sig": "valid" if (s, sig, v) == (b"SUMS", b".sig", NEW)
                                                              else "invalid", "sig_reason": ""})
    r = su.newest()
    assert r["signed"] and r["version"] == NEW and r["notes"] == "notes"
    assert asked == ["/repos/Vipast82/foundry-router/releases/latest"]
    monkeypatch.setattr(RC, "_verify_sig", lambda *a: {"sig": "invalid", "sig_reason": "another key"})
    assert not su.newest()["signed"]
    body["assets"] = []
    assert not su.newest()["signed"]


def test_check_now_at_most_once_a_minute(u):
    r = u.c.post(A + "/check", headers=H)
    assert r.status_code == 429 and r.json()["code"] == "too_soon"
    su._keep(u.s, looked=time.time() - 61)
    assert u.c.post(A + "/check", headers=H).status_code == 200


def test_no_answer_from_github_keeps_what_was_known(u, monkeypatch):
    def down():
        raise OSError("no route")
    monkeypatch.setattr(su, "newest", down)
    su.look(u.s)
    assert su.available(u.s)["version"] == NEW and su.kept(u.s)["error"] == "OSError"


# ------------------------------------------------------------------ what stands in the way

@pytest.mark.parametrize("how,code,words", [
    ({"beat": 1}, "no_helper", "does not answer"),
    ({"stuck": "A person has to look"}, "stuck", "person"),
    ({"blocked": "chmod o-w it first"}, "blocked", "chmod"),
    ({"free_kb": 1000}, "no_room", "are missing. Shrink the database on Logs -> Storage"),
    ({"docker_free_kb": 1000}, "no_room", "Docker's disk"),
    ({"last": {"state": "working", "step": "build", "at": time.time() + 60}}, "under_way", "under way")])
def test_what_stands_in_the_way_is_said(u, how, code, words):
    says(u.d, **how)
    r = start(u, anyway=True)
    assert r.status_code == 409 and r.json()["code"] == code and words in r.json()["error"]
    assert box.waiting(u.d) == "" and u.c.get(A, headers=H).json()["blocked"]["code"] == code


def test_without_a_helper(u):
    (u.d / "update" / "status.json").unlink()
    r = start(u)
    assert r.json()["code"] == "no_helper" and "not set up" in r.json()["error"]


def test_what_is_running_is_named_and_may_be_interrupted(u, monkeypatch):
    monkeypatch.setattr(u.s.pool, "active_calls", lambda: [{"model": "m", "count": 1, "seconds": 3.0}], raising=False)
    u.s.db.execute("INSERT INTO work_tasks (project_id, task_id, state, data, updated_ts) VALUES (?,?,?,?,?)",
                   ("game", "S-1", "IMPLEMENTING", "{}", time.time()))
    r = start(u)
    assert r.status_code == 409 and r.json()["code"] == "busy"
    assert r.json()["busy"]["sprints"][0]["id"] == "S-1" and r.json()["busy"]["calls"][0]["model"] == "m"
    assert start(u, anyway=True).status_code == 200 and box.waiting(u.d)


def test_waiting_for_a_gap(u, monkeypatch):
    calls = [{"model": "m", "count": 1, "seconds": 3.0}]
    monkeypatch.setattr(u.s.pool, "active_calls", lambda: calls, raising=False)
    r = start(u, when="gap")
    assert r.status_code == 200 and r.json()["gap"]["version"] == NEW and box.waiting(u.d) == ""
    assert [su.tick(u.s) for _ in range(4)] == ["waits"] * 4
    calls.clear()
    assert [su.tick(u.s) for _ in range(3)] == ["waits", "waits", "started"] and box.waiting(u.d)
    assert su.kept(u.s).get("gap") is None
    assert u.c.post(A + "/cancel", headers=H).status_code == 200 and box.waiting(u.d) == ""


def test_between_the_click_and_the_first_word_of_the_helper(u):
    assert start(u).status_code == 200
    id_ = su.kept(u.s)["asked"]["id"]
    assert box.take(u.d)                                     # fetched, nothing said yet
    v = u.c.get(A, headers=H).json()
    assert v["waiting"] and v["blocked"]["code"] == "under_way"
    assert u.c.get(A + "/notice", headers=H).json()["under_way"]
    assert start(u).json()["code"] == "under_way" and box.waiting(u.d) == "" and su.tick(u.s) == ""
    says(u.d, last={"state": "failed", "step": "check", "version": NEW, "from": "", "at": time.time(), "id": id_})
    assert not u.c.get(A, headers=H).json()["waiting"]
    # and one that nothing is ever heard of again does not stand in the way for good
    su._keep(u.s, told=su.helper()["last"]["at"], asked={"version": NEW, "id": "b", "at": time.time() - 200})
    assert start(u).status_code == 200


def test_a_call_in_the_last_moment_only_makes_it_wait(u, monkeypatch):
    seen = {"n": 0}

    def calls():
        seen["n"] += 1
        return [{"model": "m", "count": 1, "seconds": 0.1}] if seen["n"] % 4 == 0 else []
    monkeypatch.setattr(u.s.pool, "active_calls", calls, raising=False)
    su._keep(u.s, gap={"version": NEW, "by": "x", "at": time.time()})
    assert [su.tick(u.s) for _ in range(3)][-1] == "waits" and su.kept(u.s)["gap"]
    su._keep(u.s, gap=None)
    auto_on(u)
    seen["n"] = 0
    assert three(u, at(4)) == "waits" and not su.kept(u.s).get("auto_day")
    assert not u.s.db.query_one("SELECT COUNT(*) AS n FROM cc_alerts WHERE title LIKE '%not installed'")["n"]


def test_a_stop_that_came_after_the_click_holds_the_gap(u):
    su._keep(u.s, gap={"version": NEW, "by": "x", "at": time.time() - 60})
    u.s.usage_guard._start("daily:m:gpt", "ChatGPT: too fast", "d", "gpt")
    assert three(u, time.time()) == "waits" and su.kept(u.s)["gap"] and box.waiting(u.d) == ""
    assert u.c.get(A, headers=H).json()["gap"]["held"] == "ChatGPT"
    assert su.tick(u.s, time.time() + 25 * 3600) == "gave up"
    assert "ChatGPT was stopped meanwhile" in u.s.db.query_one("SELECT detail FROM cc_alerts WHERE title LIKE '%not installed'")["detail"]
    su._keep(u.s, gap={"version": NEW, "by": "x", "at": time.time() + 1})      # asked for while it was stopped
    assert three(u, time.time() + 2) == "started"


def test_a_gap_and_another_release(u, monkeypatch):
    su._keep(u.s, gap={"version": NEW, "by": "x", "at": time.time()})
    monkeypatch.setattr(su, "newest", lambda: rel(NEXT, signed=False))
    su.look(u.s)
    assert su.available(u.s)["version"] == NEW                      # the next one is still being signed
    monkeypatch.setattr(su, "newest", lambda: rel(NEXT))
    su.look(u.s)
    assert su.tick(u.s) == "newer one" and su.kept(u.s).get("gap") is None
    su._keep(u.s, gap={"version": su.here(), "by": "x", "at": time.time()})
    assert su.tick(u.s) == "" and su.kept(u.s).get("gap") is None


def test_the_clock_and_when_to_look(u, monkeypatch):
    n = []
    monkeypatch.setattr(su, "look", lambda svc: (n.append(1), su._keep(svc, looked=time.time()))[1])
    su._keep(u.s, looked=time.time() + 9e6)                         # the clock was set back
    su.tick(u.s)
    su.tick(u.s)
    assert len(n) == 1
    u.s.config_store.config.updates.check = False
    su._keep(u.s, looked=1)
    su.tick(u.s)
    assert len(n) == 1
    u.s.config_store.config.updates.auto = True                     # by itself needs to know
    su.tick(u.s)
    assert len(n) == 2


def test_no_service_no_button(u):
    says(u.d)
    st = json.loads((u.d / "update" / "status.json").read_text())
    box.put(u.d, json.dumps({**st, "service": False}).encode())     # `router-update.sh now` was here
    assert start(u).json()["code"] == "no_helper"


def test_a_gap_that_never_comes(u, monkeypatch):
    monkeypatch.setattr(u.s.pool, "active_calls", lambda: [{"model": "m", "count": 1, "seconds": 3.0}], raising=False)
    start(u, when="gap")
    assert su.tick(u.s, time.time() + 25 * 3600) == "gave up" and su.kept(u.s).get("gap") is None


# ------------------------------------------------------------------ by itself

def at(h, m=0):
    return datetime(2026, 12, 27, h, m).timestamp()


def auto_on(u, **kw):
    assert u.c.put("/admin/api/config/updates", json={"auto": True, **kw}, headers=OK).status_code == 200
    u.s.config_store.config.client_auth.protect_admin = True
    su._keep(u.s, looked=at(23, 59))


def three(u, now):
    return [su.tick(u.s, now) for _ in range(3)][-1]


@pytest.mark.parametrize("a,h,inside", [("04:00", at(4), True), ("04:00", at(5, 59), True), ("04:00", at(6), False),
                                        ("04:00", at(3, 59), False), ("23:30", at(0, 30), True), ("23:30", at(2), False)])
def test_the_time_window(a, h, inside):
    assert su.in_window(a, h) is inside


def test_by_itself_only_when_switched_on_and_in_its_time(u):
    assert three(u, at(4)) == "" and box.waiting(u.d) == ""
    auto_on(u)
    assert three(u, at(12)) == "" and box.waiting(u.d) == ""
    assert three(u, at(4, 10)) == "started" and box.waiting(u.d)
    assert su.kept(u.s)["asked"]["auto"] is True


@pytest.mark.parametrize("why", ["open", "stopped", "failed", "helper", "running"])
def test_by_itself_never(u, monkeypatch, why):
    auto_on(u)
    if why == "open":
        u.s.config_store.config.client_auth.protect_admin = False
    elif why == "stopped":
        u.s.usage_guard._start("daily:m:gpt", "ChatGPT: too fast", "d", "gpt")
        assert u.s.usage_guard.stops()
    elif why == "failed":
        su._keep(u.s, failed=[NEW])
    elif why == "helper":
        says(u.d, beat=1)
    else:
        monkeypatch.setattr(u.s.pool, "active_calls", lambda: [{"model": "m", "count": 1, "seconds": 3.0}], raising=False)
    assert three(u, at(4)) in ("", "waits") and box.waiting(u.d) == ""


def test_by_itself_never_without_room_and_it_says_so_once_a_day(u):
    auto_on(u)
    says(u.d, free_kb=1000)
    assert three(u, at(4)) == "no_room"
    assert three(u, at(4, 30)) == "" and box.waiting(u.d) == ""
    assert u.s.db.query_one("SELECT COUNT(*) AS n FROM cc_alerts WHERE title LIKE '%was not installed'")["n"] == 1
    u.c.put("/admin/api/config/updates", json={"auto_at": "23:30"}, headers=OK)
    su._keep(u.s, looked=at(23, 59))
    assert three(u, at(23, 40)) == "no_room"
    assert three(u, at(23, 40) + 1800) == ""                        # the same window after midnight


# ------------------------------------------------------------------ the result

def test_a_result_is_told_once_and_a_failed_release_is_remembered(u):
    says(u.d, last={"state": "back", "step": "wait", "version": NEW, "from": su.here(), "at": 5, "reason": "it did not start"})
    assert su.tick(u.s) == "back" and su.tick(u.s) == ""
    a = u.s.db.query_one("SELECT title, detail FROM cc_alerts WHERE title LIKE 'The router went back%'")
    assert NEW in a["title"] and "did not start" in a["detail"] and su.kept(u.s)["failed"] == [NEW]
    assert start(u).status_code == 200                  # by hand he may try it again
    says(u.d, last={"state": "done", "step": "", "version": su.here(), "from": "0.1.1", "at": 6, "reason": ""})
    assert su.tick(u.s) == "done"
    a = u.s.db.query_one("SELECT detail FROM cc_alerts WHERE title LIKE 'The router runs%'")
    assert "secret store is locked" in a["detail"]


def test_a_request_that_nobody_fetches_is_taken_back(u):
    assert start(u).status_code == 200
    su._keep(u.s, asked={**su.kept(u.s)["asked"], "at": time.time() - 100})
    assert su.tick(u.s) == "unfetched" and box.waiting(u.d) == "" and not su.kept(u.s).get("auto_day")
    su._keep(u.s, asked={"version": NEW, "id": "a", "auto": True, "at": time.time() - 100})
    box.ask(u.d, NEW, "a" * 32)
    assert su.tick(u.s) == "unfetched" and su.kept(u.s)["auto_day"]      # not again and again in one night


# ------------------------------------------------------------------ the two notes (update_box.py)

def test_the_request_is_read_once_and_not_when_it_is_old(tmp_path, capsys):
    box.ask(tmp_path, NEW, "a" * 32)
    assert box.main(["take"], str(tmp_path)) == 0 and capsys.readouterr().out == f"update {NEW} {'a' * 32}\n"
    assert box.main(["take"], str(tmp_path)) == 0 and capsys.readouterr().out == ""
    box.ask(tmp_path, NEW, "a" * 32)
    assert box.take(tmp_path, time.time() + 601) == "" and box.waiting(tmp_path) == ""
    for bad in (("1.2", "a" * 32), (NEW, "z" * 32), (NEW + "\n", "a" * 32)):
        with pytest.raises(ValueError):
            box.ask(tmp_path, *bad)


@pytest.mark.parametrize("text", [b"", b"[]", b"{", b"x" * 300_000, b'"a"'], ids=range(5))
def test_a_status_that_is_none(tmp_path, text):
    assert not box.put(tmp_path, text) and box.status(tmp_path) == {}


@pytest.mark.skipif(os.name == "nt", reason="links")
def test_links_and_pipes_are_not_followed(tmp_path):
    out = tmp_path / "out"
    out.write_text(f"update {NEW} {'a' * 32}")
    d = tmp_path / "d"
    (d / "update").mkdir(parents=True)
    os.symlink(out, d / "update" / "request")
    assert box.take(d) == "" and out.exists() and not (d / "update" / "request").is_symlink()
    os.mkfifo(d / "update" / "request")
    assert box.take(d) == ""
    os.symlink(out, d / "update" / "status.json")
    assert box.put(d, b"{}") and out.read_text().startswith("update") and box.status(d) == {}


def test_a_letter_cut_in_half_does_not_hide_the_status(tmp_path):
    assert box.put(tmp_path, b'{"last": {"log": "a\xc3"}}')
    assert box.status(tmp_path)["last"]["log"] == "a\ufffd"


def test_the_copy_before_makes_room(u):
    says(u.d, free_kb=1000)
    assert su.room(u.s, su.helper()["facts"])["missing"] > 0
    says(u.d, free_kb=1000, keep_kb=90 << 20)
    assert su.room(u.s, su.helper()["facts"])["missing"] == 0


def test_strange_things_from_the_helper_do_not_break_the_page(u):
    for s in ({"beat": "x", "last": [], "facts": 3, "stuck": {}}, {"beat": None, "last": {"state": 5, "at": "x"}},
              {"facts": {"free_kb": "x", "blocked": ["a"]}, "beat": time.time()}):
        box.put(u.d, json.dumps(s).encode())
        assert u.c.get(A, headers=H).status_code == 200 and u.c.get(A + "/notice", headers=H).status_code == 200
        su.tick(u.s)


def test_the_defaults():
    assert UpdatesConfig().model_dump() == {"check": True, "check_hours": 6, "auto": False, "auto_at": "04:00"}
