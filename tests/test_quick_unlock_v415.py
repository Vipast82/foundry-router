"""v0.181.415: a stop because of speed ends in one step, with the owner's password. The server decides
all of it; a stop that has to do with the prompt cache keeps the long way (usage_stop.quick)."""
import json
import re
import shutil
import subprocess
import threading
import types
from pathlib import Path

import pytest

from foundry_router import client_auth, usage_stop as us, users as U
from foundry_router.config import AppConfig, BackendConfig, ClientConfig
from foundry_router.usage_guard import _iso
from tests.test_usage_guard_v403 import DAY, NOW, env  # noqa: F401 (fixture)
from tests.test_usage_stop_v403 import CONFIRM, call, checks, Pool, stopped
from tests.test_users_v315 import KEY, PW, H, _admin, _csrf, _login, _on, env as users_env  # noqa: F401

ACCOUNT, URL = "claude:claude", "/admin/api/usage-guard/quick"


def read(e, used, hours=.2, account=ACCOUNT):
    e.now += hours * 3600
    e.g._keep(account, e.now, used, NOW + 5 * DAY)


def fast(e, used=30.0, kind="daily"):
    read(e, used)
    e.g._start(f"{kind}:{ACCOUNT}", "Claude (claude): too fast", "d", "claude")
    return e.g.stop()["id"]


def refused(e, code, *a, **kw):
    was = e.g.stop()
    with pytest.raises(us.StopError) as x:
        e.g.quick("anna", *a, **kw)
    assert x.value.code == code and e.g.stop() == was
    return str(x.value)


# ------------------------------------------------------------------ which stop, and how much

@pytest.mark.parametrize("kind", ["daily", "runout"])
@pytest.mark.parametrize("pct", us.QUICK)
def test_it_goes_on_for_just_that_much(env, kind, pct):  # noqa: F811
    e = env(again_after_pct=3)
    sid = fast(e, kind=kind)
    assert e.g.holds_call(call())
    got = e.g.quick("anna", pct, sid)
    assert got["until"] == 30 + pct and not e.g.holds_call(call())
    read(e, 30 + pct - .5)
    e.g.judge_stop()
    assert not e.g.stop()                        # `again_after_pct` is another way's
    read(e, 30.0 + pct)
    e.g.judge_stop()
    assert e.g.stop()["kind"] == kind and e.g.cfg.again_after_pct == 3
    [past] = e.g.past()
    assert (past["how"], past["pct"], past["by"]) == ("quick", pct, "anna")
    assert any(x["actor"] == "anna" and f"{pct}% more (quick, without a check)" in x["what"] for x in e.g.log())


def test_its_share_holds_when_the_alarm_is_over_and_for_a_day(env):  # noqa: F811
    e = env()
    sid = fast(e)
    e.g.quick("anna", 5, sid)
    e.g._end(f"daily:{ACCOUNT}", "over", "slower")
    read(e, 35.0)
    e.g.judge_stop()
    s = e.g.stop()
    assert s["kind"] == "watch" and "first day is 5%" in s["detail"]
    assert e.g.long_way(s) == ""                 # stopped again at a further share: speed too
    e.g.quick("anna", 10, s["id"])
    read(e, 36.0, 25)
    e.g.judge_stop()
    assert not e.g.stop() and e.g._get("allow:claude") == {}


@pytest.mark.parametrize("pct", [0, 1, 6, 15, 25, 31, 40, 100, -5, 5.0, 20.0, "5", "20", True, None, [5]])
def test_the_four_amounts_are_the_only_ones(env, pct):  # noqa: F811
    e = env()
    assert us.QUICK == (5, 10, 20, 30)
    assert refused(e, "bad_request", pct, fast(e)) == "it can go on for 5, 10, 20 or 30 percent more"
    assert e.g.boxes()[0]["amounts"] == [5, 10, 20, 30]


def test_a_stop_because_of_the_cache_keeps_the_long_way(env):  # noqa: F811
    e = env()
    read(e, 30.0)
    stopped(e)
    assert "prompt cache" in refused(e, "long_way", 5, e.g.stop()["id"])
    assert "prompt cache" in e.g.boxes()[0]["long_way"]


def test_a_cache_alarm_since_then_takes_the_long_way_also_when_it_is_over(env):  # noqa: F811
    e = env()
    sid = fast(e)
    assert e.g.boxes()[0]["long_way"] == ""
    stop = e.g.stop()
    e.g._start("cache:claude", "read again", "d", "claude")
    refused(e, "long_way", 5, sid)
    e.g._end("cache:claude", "over", "better")
    refused(e, "long_way", 5, sid)
    # one that an older version wrote down does not say what it was about
    e.g._put("stop:claude", {**stop, "also": [{"ts": 1, "title": "?"}]})
    refused(e, "long_way", 5, sid)
    e.g._put("stop:claude", {k: v for k, v in stop.items() if k != "beside"})
    refused(e, "long_way", 5, sid)


def test_a_cache_alarm_that_was_on_before_counts_too(env):  # noqa: F811
    e = env()
    e.g._put("alarm:cache:claude", {"on": True, "since": 1, "title": "t", "detail": "d", "provider": "claude"})
    sid = fast(e)
    e.g._end("cache:claude", "over", "better")
    refused(e, "long_way", 5, sid)


def test_after_a_cache_stop_without_a_check_the_next_one_is_no_matter_of_speed(env):  # noqa: F811
    e = env()
    read(e, 30.0)
    stopped(e)
    e.g.override("anna", CONFIRM)
    e.g._end("cache:claude", "over", "better")
    for used in (35.0, 40.0):                    # and so on, however often it is let go on that way
        read(e, used)
        e.g.judge_stop()
        assert e.g.stop()["kind"] == "watch"
        refused(e, "long_way", 5, e.g.stop()["id"])
        e.g.override("anna", CONFIRM)


def test_after_a_passed_check_it_is(env):  # noqa: F811
    import asyncio
    e = env()
    read(e, 30.0)
    stopped(e)
    checks(e, Pool(lambda before: before))
    e.g.set_cause("anna", "a cause that is long enough")
    assert asyncio.run(e.g.run_check("anna"))["state"] == "checked"
    e.g.resume("anna")
    read(e, 33.0)
    e.g.judge_stop()
    assert e.g.stop()["kind"] == "watch" and e.g.long_way(e.g.stop()) == ""


def test_a_cache_alarm_while_it_goes_on_without_a_check_is_remembered(env):  # noqa: F811
    e = env()
    fast(e)
    e.g.override("anna", CONFIRM)
    e.g._end(f"daily:{ACCOUNT}", "over", "slower")
    e.g._start("cache:claude", "read again", "d", "claude")
    assert not e.g.stop()                        # allowed, as decided
    e.g._end("cache:claude", "over", "better")
    read(e, 35.0)
    e.g.judge_stop()
    refused(e, "long_way", 5, e.g.stop()["id"])


@pytest.mark.parametrize("allow, long", [({}, True), ({"cache": True}, True), ({"cache": False}, False)])
def test_a_permission_of_an_older_version_does_not_say_it_and_counts(env, allow, long):  # noqa: F811
    e = env()
    read(e, 30.0)
    e.g._put("allow:claude", {"how": "override", "ts": e.now, "by": "anna", "used": {ACCOUNT: 30.0}, **allow})
    read(e, 35.0)
    e.g.judge_stop()
    assert bool(e.g.long_way(e.g.stop())) is long


def test_a_day_with_a_poor_cache_counts(env):  # noqa: F811
    e = env()
    e.svc.pool.backends["claude"].models = ["claude-opus-5-6"]
    e.svc.pool.backends["claude"].config = BackendConfig(name="claude", type="anthropic-compatible", url="http://192.0.2.7:3456")
    assert ("claude", "claude") in e.g.plans()
    sid = fast(e)
    assert e.g.long_way(e.g.stop()) == ""
    e.g._put("share:claude", {"day": _iso(e.now)[:10]})
    refused(e, "long_way", 5, sid)
    e.g._drop("stop:claude")
    sid = fast(e)
    e.g._put("share:claude", {"day": "2020-01-01"})
    refused(e, "long_way", 5, sid)               # it was so when it stopped


def row(p="claude", **kw):
    return [f"stop:{p}", json.dumps({"id": 3, "provider": p, "kind": "daily", "alarm": "daily:x", "beside": [], "also": [], **kw})]


@pytest.mark.parametrize("had, now, cache", [
    (row(), row(kind="cache"), True), (row(kind="cache"), row(), True), (row(), row(), False),
    (row(), ["allow:claude", json.dumps({"how": "override", "cache": True})], True),
    (row(), ["allow:claude", json.dumps({"how": "quick", "pct": 5})], False),
    (row(), row("gpt", kind="cache"), False)])
def test_going_back_makes_no_speed_stop_of_a_cache_stop(tmp_path, had, now, cache):
    from foundry_router.db import Database
    from foundry_router.update_copy import merge, write_limits
    both = merge({"rows": [had]}, {"rows": [now]})
    rows = {k: json.loads(v) for k, v in both["rows"]}
    assert us.by_cache(rows["stop:claude"]) is cache and "allow:claude" not in rows
    db = Database(tmp_path / "x.sqlite")         # the copy has its own stop already
    db.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
    db.execute("INSERT INTO ug_state (key, value) VALUES (?,?)", tuple(row()))
    write_limits(tmp_path, both)
    store = types.SimpleNamespace(config=AppConfig(), save=lambda m: None)
    us.keep_limits(store, db, tmp_path)
    got = json.loads(db.query_one("SELECT value FROM ug_state WHERE key='stop:claude'")["value"])
    assert us.by_cache(got) is cache and got["id"] == 3


def test_the_week_is_read_often_while_it_goes_on(env, monkeypatch):  # noqa: F811
    import asyncio
    e, n = env(), []
    e.g.quick("anna", 5, fast(e))

    async def weekly():
        n.append(e.now)
        return 0
    monkeypatch.setattr(e.g, "read_weekly", weekly)
    for _ in range(12):
        e.now += 60
        asyncio.run(e.g.tick())
    assert len(n) >= 6


def test_switched_off_while_it_stops_keeps_the_alert(env):  # noqa: F811
    e = env()
    read(e, 30.0)
    e.g.cfg.enabled = False
    e.g._trip("claude", ACCOUNT, "daily", f"daily:{ACCOUNT}", "too fast", "d")
    assert any(t.startswith("Claude is stopped") for t in e.alerts())


def test_what_cannot_be_read_keeps_no_stop_from_being_written(env, monkeypatch):  # noqa: F811
    e = env()
    monkeypatch.setattr(e.g, "plans", lambda: 1 / 0)
    monkeypatch.setattr(e.g, "_week", lambda p: 1 / 0)
    e.g._start(f"daily:{ACCOUNT}", "too fast", "d", "claude")
    assert us.by_cache(e.g.stop()) and any(t.startswith("Claude is stopped") for t in e.alerts())


@pytest.mark.parametrize("pct", us.QUICK)
def test_a_new_cache_alarm_stops_it_at_once(env, pct):  # noqa: F811
    e = env()
    e.g.quick("anna", pct, fast(e))
    e.g._start("cache:claude", "read again", "d", "claude")
    assert e.g.stop()["kind"] == "cache"


def test_a_kind_nobody_knows_and_no_figures_take_the_long_way(env):  # noqa: F811
    e = env()
    sid = fast(e)
    e.g._put("stop:claude", {**e.g.stop(), "kind": "something"})
    refused(e, "long_way", 5, sid)
    e = env()
    e.g._drop("stop:claude")
    e.db.execute("DELETE FROM ug_weekly")
    e.g._start(f"runout:{ACCOUNT}", "t", "d", "claude")
    assert "no weekly figures" in refused(e, "long_way", 5, e.g.stop()["id"])


def test_twice_is_once_and_another_stop_is_not_this_one(env):  # noqa: F811
    e = env()
    sid = fast(e)
    out, gate = [], threading.Barrier(2)

    def press(pct):
        gate.wait()
        try:
            out.append(e.g.quick("anna", pct, sid)["pct"])
        except us.StopError as x:
            out.append(x.code)
    ts = [threading.Thread(target=press, args=(p,)) for p in us.QUICK]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count("already") == len(us.QUICK) - 1 and e.g._get("allow:claude")["pct"] in out and len(e.g.past()) == 1
    read(e, 30.0 + e.g._get("allow:claude")["pct"])
    e.g.judge_stop()
    assert "read the new reason" in refused(e, "changed", 5, sid)
    for odd in (None, str(e.g.stop()["id"]), True):
        refused(e, "changed", 5, odd)
    e.g.override("anna", CONFIRM)
    refused(e, "not_stopped", 5, sid)
    refused(e, "bad_request", 5, sid, "gemini")


def test_one_provider_leaves_the_other_stopped(env):  # noqa: F811
    e = env()
    sid = fast(e)
    read(e, 50.0, 0, "gpt:codex")
    e.g._start("daily:gpt:codex", "ChatGPT", "d", "gpt")
    e.g.quick("anna", 5, sid)
    assert [s["provider"] for s in e.g.stops()] == ["gpt"]


def test_the_cutoff_is_never_passed_and_is_said_before(env):  # noqa: F811
    e = env()
    e.svc.config_store.config = AppConfig.model_validate({"backend_pool": {"internal": {"backends": [
        {"name": "claude", "type": "anthropic-compatible", "url": "http://192.0.2.7:3456", "usage_limit_pct": 75},
        {"name": "one", "type": "openai-compatible", "flavor": "cliproxyapi", "url": "http://192.0.2.8/v1", "usage_limit_pct": 80}]}}})
    sid = fast(e, 68.0)
    box = e.g.boxes()[0]
    assert (box["cutoff"], box["left"], box["long_way"]) == (75, 7, "")
    e.g._put("stop:claude", {**e.g.stop()})
    assert e.g.quick("anna", 5, sid)["cutoff"] is None
    e.g._put("stop:claude", {"id": 5, "provider": "claude", "kind": "daily", "beside": [], "alarm": "daily:x",
                             "title": "t", "since": 1, "why": "w", "state": "stopped"})
    assert e.g.quick("anna", 10, 5)["cutoff"] == 75
    read(e, 75.0)
    e.g._put("stop:claude", {"id": 6, "provider": "claude", "kind": "daily", "beside": [], "alarm": "daily:x",
                             "title": "t", "since": 1, "why": "w", "state": "stopped"})
    assert "cutoff of 75% is reached" in refused(e, "long_way", 5, 6)
    # two accounts, one at its cutoff: the other can go on
    read(e, 80.0, 0, "one:codex")
    assert e.g._week("gpt")["left"] == 0
    read(e, 40.0, 0, "one:codex-2")
    assert e.g._week("gpt")["used"] == 40


def test_the_box_counts_the_sprints_that_wait(env):  # noqa: F811
    e = env()
    fast(e)
    rows = [{"next_action": "waiting: Claude is stopped: too fast"}, {"pause_reason": "a usage alarm has stopped its model's provider"},
            {"next_action": "waiting: ChatGPT is stopped: too fast"}, {"note": "waiting: Claude is stopped"}, {}]
    for i, d in enumerate(rows):
        e.db.execute("INSERT INTO cc_tasks (project_id, task_id, state, data) VALUES ('p',?,'QUEUED',?)", (f"T{i}", json.dumps(d)))
    assert e.g.boxes()[0]["waiting"] == 2
    e.g._put("stop:gpt", {**e.g.stop(), "provider": "gpt"})         # which one stopped the running one?
    assert [b["waiting"] for b in e.g.boxes()] == [1, 1]


# ------------------------------------------------------------------ who

def start(svc, kind="daily"):
    svc.usage_guard._keep("m:claude", svc.usage_guard.clock(), 30.0, svc.usage_guard.clock() + 5 * DAY)
    svc.usage_guard._start(f"{kind}:m" + (":claude" if kind != "cache" else ""), "Claude (m): too fast", "d", "claude")
    return {"provider": "claude", "pct": 5, "stop": svc.usage_guard.stop()["id"]}


def everywhere(svc, tmp=()):
    """All the router has written down."""
    return "".join(json.dumps(svc.db.query(f"SELECT * FROM \"{t['name']}\""), default=str) for t in svc.db.query(
        "SELECT name FROM sqlite_master WHERE type='table'"))


def test_with_users_the_password_is_asked_for_every_time(users_env, caplog):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    _on(users_env, allow_http_login=True)
    body = start(svc)
    full = {**body, "password": PW}
    assert c.post(URL, json=full).status_code == 401                     # nobody is signed in
    chat = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN}
    for h in (H, chat, {**chat, client_auth.INTERNAL_ACTOR_HEADER: "user:victor"}, {**H, us.PROOF_HEADER: KEY}):
        for secret in (PW, KEY):
            assert c.post(URL, json={**full, "password": secret}, headers=h).status_code == 403
    assert c.post("/auth/login", json={"key": KEY}).status_code == 200   # a key that signed in is no person
    assert c.post(URL, json=full, headers=_csrf(c)).status_code == 403
    c.cookies.clear()
    assert _login(c).status_code == 200
    h = _csrf(c)
    box = c.get(URL.replace("quick", "box")).json()
    assert box["may"] and box["user"] == "victor" and box["stops"][0]["long_way"] == ""
    assert c.post(URL, json=full).status_code == 403                     # another site's page
    for wrong in ({}, {"password": ""}, {"password": None}, {"password": [PW]}, {"password": KEY}):
        r = c.post(URL, json={**body, **wrong}, headers={**h, us.PROOF_HEADER: KEY})
        if r.status_code == 429:
            break
        assert (r.status_code, r.json()["code"]) == (403, "wrong_password")
    svc.users._tries.clear()
    assert svc.usage_guard.stop()
    r = c.post(URL, json=full, headers=h)
    assert r.status_code == 200 and r.json()["went"]["until"] == 35 and r.json()["stops"] == []
    assert svc.usage_guard.log()[0]["actor"] == "victor"
    r = c.post(URL, json=full, headers=h)
    assert r.status_code == 409 and "already" in r.json()["error"]
    assert PW not in everywhere(svc) + caplog.text + r.text


def test_wrong_passwords_make_wait_like_the_sign_in(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    _on(users_env, allow_http_login=True)
    body = start(svc)
    assert _login(c).status_code == 200
    h, seen = _csrf(c), []
    for _ in range(U.TRY_LIMIT + 1):
        r = c.post(URL, json={**body, "password": "wrong"}, headers=h)
        seen.append(r.status_code)
    assert seen == [403] * U.TRY_LIMIT + [429] and int(r.headers["retry-after"]) > 0
    assert c.post(URL, json={**body, "password": PW}, headers=h).status_code == 429       # also the right one
    assert _login(c).status_code == 429 and svc.usage_guard.stop()                       # one count for both


def test_a_password_goes_over_https_only(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    _on(users_env, allow_http_login=True)
    body = start(svc)
    c.base_url = "http://testserver"
    assert _login(c).status_code == 200
    svc.config_store.config.users_auth.allow_http_login = False
    r = c.post(URL, json={**body, "password": PW}, headers=_csrf(c))
    assert (r.status_code, r.json()["code"]) == (403, "https_only") and svc.usage_guard.stop()


def test_an_admin_who_is_none_any_more(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    for change in ({"role": "user"}, {"enabled": 0}, {"pw_hash": None}):
        svc.users._tries.clear()
        was = svc.db.query_one("SELECT * FROM users WHERE name='victor'")
        k, v = next(iter(change.items()))
        svc.db.execute(f"UPDATE users SET {k}=? WHERE name='victor'", (v,))
        with pytest.raises(U.UserError):
            svc.users.again("victor", PW, "192.0.2.9")
        svc.db.execute(f"UPDATE users SET {k}=? WHERE name='victor'", (was[k],))
    svc.users._tries.clear()
    svc.users.again("victor", PW, "192.0.2.9")
    assert not svc.users._tries


def test_without_users_the_admin_key_is_typed_again(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    body, ca = start(svc), svc.config_store.config.client_auth
    ca.protect_admin = False
    r = c.post(URL, json={**body, "password": KEY}, headers=H)
    assert (r.status_code, r.json()["code"]) == (403, "protect_first")   # the page is open to all
    box = c.get(URL.replace("quick", "box")).json()
    assert not box["may"] and "protect the page first" in box["need"]
    ca.protect_admin = True
    svc.config_store.config.clients += [
        ClientConfig(name="tool", key="tool-key-1234567890", scopes=["inference"]),
        ClientConfig(name="coordinator", key="coord-key-123456789", scopes=["admin", "orchestration"]),
        ClientConfig(name="project", key="project-key-12345678", scopes=["admin"], projects=["demo"])]
    assert c.get(URL.replace("quick", "box"), headers=H).json()["may"]
    for secret in (None, "", "tool-key-1234567890", "coord-key-123456789", "project-key-12345678"):      # sent along is not typed
        U.store_svc(svc)._tries.clear()
        r = c.post(URL, json={**body, "password": secret}, headers={**H, us.PROOF_HEADER: KEY})
        assert (r.status_code, r.json()["code"]) == (403, "wrong_password"), secret
    seen = [c.post(URL, json={**body, "password": "x"}, headers=H).status_code for _ in range(U.TRY_LIMIT)]
    assert seen[0] == 403 and seen[-1] == 429
    assert c.post(URL, json={**body, "password": KEY}, headers=H).status_code == 429
    U.store_svc(svc)._tries.clear()
    for h in ({client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN},):
        assert c.post(URL, json={**body, "password": KEY}, headers=h).status_code == 403
    token = us.BY_TOOL.set(True)                 # a chat's tool, also behind a confirmed card
    try:
        import asyncio
        with pytest.raises(us.StopError):
            asyncio.run(us.typed_again(types.SimpleNamespace(scope={}, app=users_env["app"]), svc, KEY))
    finally:
        us.BY_TOOL.reset(token)
    assert svc.usage_guard.stop()
    r = c.post(URL, json={**body, "password": KEY}, headers=H)
    assert r.status_code == 200 and svc.usage_guard.log()[0]["actor"].startswith("the admin key '")
    assert KEY not in everywhere(svc) + r.text


def test_the_server_refuses_a_direct_call_for_a_cache_stop_and_other_amounts(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    svc.config_store.config.client_auth.protect_admin = True
    body = {**start(svc, "cache"), "password": KEY}
    r = c.post(URL, json=body, headers=H)
    assert (r.status_code, r.json()["code"]) == (409, "long_way")
    assert c.post(URL, json={**body, "pct": 50}, headers=H).status_code == 400
    assert c.post(URL, json=[body], headers=H).status_code == 400
    assert c.post(URL, content=b"{" + b" " * 9000, headers=H).status_code == 413
    assert svc.usage_guard.stop()["kind"] == "cache"


def test_no_session_chat_owner_or_button_has_a_way(app, client):
    from foundry_router import alert_buttons
    from foundry_router.chat_router_tools import FULL_ADMIN_KEEP, WRITE_DENY
    assert FULL_ADMIN_KEEP.match(URL) and any(rx.match(URL) for rx, _ in WRITE_DENY)
    root = Path(us.__file__).parent
    users = [p.relative_to(root).as_posix() for p in root.rglob("*.py")
             if re.search(r"usage_guard\.quick\b|\.typed_again\b|import .*typed_again", p.read_text(encoding="utf-8"))]
    assert users == ["ui/alerts_routes.py"]
    assert "usage" not in alert_buttons.CLASSES


def test_an_alert_about_a_stop_has_a_link_and_no_button(app, client, monkeypatch):
    from foundry_router import alert_buttons
    from foundry_router.config import AlertsConfig, AlertWay
    svc = app.state.services
    way = AlertWay(name="phone", kind="ntfy", webhook_url="http://192.0.2.10:8090/t", webhook_token="tk",
                   buttons=True, classes={"usage": True})
    cfg = AlertsConfig(enabled=True, page_url="https://router.example.com/ui", ways=[way])
    monkeypatch.setattr(svc.alerts, "token_fits", lambda w: True)
    svc.config_store.config.client_auth.protect_admin = True
    start(svc)
    a = next(x for x in svc.control.alerts(None, "open", 50) if x["title"].startswith("Claude is stopped"))
    assert "with your password in the box at the top" in a["detail"]
    row = {**a, "cls": "usage", "alert_id": a["alert_id"], "way": "phone", "body": a["detail"]}
    assert alert_buttons.why_not(svc.alerts, cfg, way) == "" and alert_buttons.offer(svc.alerts, cfg, way, row) is None
    assert svc.alerts.link(cfg, "usage") == "https://router.example.com/ui#Alerts%20%26%20digest"
    assert svc.alerts.link(AlertsConfig(), "usage") == ""


# ------------------------------------------------------------------ the box

STATIC = Path(us.__file__).parent / "ui/static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
STOP = {"provider": "claude", "name": "Claude", "id": 7, "since": 1000, "why": "too much of the week was used within a day",
        "title": "t", "amounts": [5, 10, 20, 30], "long_way": "", "waiting": 2, "used": 73.0, "resets_at": 900000, "cutoff": 95, "left": 22}


def box(tmp_path, body):
    f = tmp_path / "t.js"
    f.write_text(f"""
const P = require({json.dumps(str(Path(__file__).with_name("dash_dom.js")))});
document.head = {{append() {{}}}};
{(STATIC / "stopbox.js").read_text(encoding="utf-8")}
const st = {json.dumps(STOP)}, calls = [], page = {{stops: [st], may: true, code: "sign_in_needed", need: "n", user: "anna"}};
let reply = () => ({{status: 200, data: {{went: {{name: "Claude", pct: 5, until: 78, cutoff: null}}, stops: []}}}});
globalThis.fetch = async (url, o) => {{ calls.push([url.split("/").pop(), o.body ? JSON.parse(o.body) : null]);
  const r = o.body ? await reply() : {{status: 200, data: JSON.parse(JSON.stringify(page))}}; return {{status: r.status, ok: r.status < 300, json: async () => r.data}}; }};
const el = P.main, q = s => el.querySelector(s), all = s => el.querySelectorAll(s), out = x => console.log(JSON.stringify(x));
const press = async (n, pw) => {{ q("[data-sb-pw]").value = pw; q("form").fire("submit", {{submitter: {{value: String(n)}}}}); for (let i = 0; i < 8; i++) await P.turn(); }};
(async () => {{ await StopBox.start(el, {{headers: () => ({{}})}}); await P.turn(); {body} }})().catch(e => {{ console.error(e.stack); process.exit(1); }});
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@node
def test_one_press_with_the_password(tmp_path):
    out = box(tmp_path, """
const head = q("summary").textContent, facts = q("[data-sb-t=facts]") || all("[data-sb-t]")[1], buttons = all("[data-sb-go]").map(b => b.textContent);
await press(10, "secret"); const sent = calls.filter(c => c[1]);
out({head, facts: facts.textContent, buttons, sent, after: el.textContent, form: !!q("form"), focus: document.activeElement.getAttribute ? document.activeElement.attrs.role : ""});
""")
    assert out["head"] == "Claude is stopped: 73% of the week used"
    assert out["facts"].startswith("Too much of the week was used within a day. Stopped since") and "2 sprints wait." in out["facts"]
    assert out["buttons"] == ["Go on for 5% more", "Go on for 10% more", "Go on for 20% more", "Go on up to your cutoff of 95% (22% left)"]
    assert out["sent"] == [["quick", {"provider": "claude", "pct": 10, "stop": 7, "password": "secret"}]]
    assert "Claude goes on. It stops again at about 78%." in out["after"] and not out["form"] and out["focus"] == "status"


@node
def test_what_is_typed_stays_while_the_figures_change_and_goes_after_a_press(tmp_path):
    out = box(tmp_path, """
const f = q("[data-sb-pw]"); f.value = "half"; f.focus(); page.stops = [{...st, used: 73.4, waiting: 3}];
await StopBox.look(); await P.turn(); const same = q("[data-sb-pw]") === f && f.value === "half" && document.activeElement === f, head = q("summary").textContent;
reply = () => ({status: 403, data: {error: "that is not your password", code: "wrong_password"}});
await press(5, "wrong"); out({same, head, left: q("[data-sb-pw]").value, say: q(".sb-say").textContent, on: all("[data-sb-go]").every(b => !b.disabled)});
""")
    assert out == {"same": True, "head": "Claude is stopped: 73.4% of the week used", "left": "",
                   "say": "That is not your password.", "on": True}


@node
def test_the_enter_key_gives_the_smallest_amount(tmp_path):
    out = box(tmp_path, """
q("[data-sb-pw]").value = "secret"; q("form").fire("submit", {}); for (let i = 0; i < 8; i++) await P.turn();
out([all("[data-sb-go]").length, calls.filter(c => c[1])[0][1].pct]);
""")
    assert out[1] == 5


@node
def test_two_quick_presses_ask_once_and_no_password_asks_nothing(tmp_path):
    out = box(tmp_path, """
await press(5, ""); const none = calls.filter(c => c[1]).length; let free; reply = () => new Promise(r => { free = r; });
await press(5, "secret"); await press(10, "secret"); const n = calls.filter(c => c[1]).length;
free({status: 200, data: {went: {name: "Claude", pct: 5, until: 78, cutoff: 75}, stops: []}}); for (let i = 0; i < 8; i++) await P.turn();
out({none, n, say: el.textContent});
""")
    assert (out["none"], out["n"]) == (0, 1) and "Your cutoff of 75% still holds." in out["say"]


@node
def test_a_stop_that_changed_is_drawn_anew_and_a_cache_stop_has_no_buttons(tmp_path):
    out = box(tmp_path, """
reply = () => { page.stops = [{...st, long_way: "The cause has to be found first"}]; return {status: 409, data: {error: "it changed", code: "long_way"}}; };
await press(5, "secret"); const a = {buttons: all("[data-sb-go]").length, pw: all("[data-sb-pw]").length, text: el.textContent, say: q(".sb-say").textContent};
page.stops = []; await StopBox.look(); await P.turn(); out({...a, gone: el.textContent});
""")
    assert (out["buttons"], out["pw"], out["say"], out["gone"]) == (0, 0, "It changed.", "")
    assert "The cause has to be found first." in out["text"] and "Look into it on Alerts" in out["text"]


@node
def test_the_cutoff_and_an_open_page_are_said_before(tmp_path):
    out = box(tmp_path, """
const b = left => StopBox.buttons({...st, cutoff: 75, left}).map(x => x.join("|"));
page.may = false; page.code = "protect_first"; page.need = "protect the page first"; await StopBox.look(); await P.turn();
const two = b(2), rest = Object.fromEntries([5, 7, 10, 15, 25, 30, 31].map(n => [n, b(n)])), sent = StopBox.buttons({...st, left: null, amounts: [3, 4]}).map(x => x[0]);
out({two, rest, sent, none: b(null), text: el.textContent, pw: all("[data-sb-pw]").length});
""")
    up = "Go on up to your cutoff of 75% ({}% left)"
    go = [f"{n}|Go on for {n}% more" for n in (5, 10, 20, 30)]
    assert out["two"] == ["5|" + up.format(2)]
    assert out["rest"] == {"5": go[:1], "7": [*go[:1], "10|" + up.format(7)], "10": go[:2], "15": [*go[:2], "20|" + up.format(15)],
                           "25": [*go[:3], "30|" + up.format(25)], "30": go, "31": go}
    assert out["none"] == go and out["sent"] == [3, 4]              # what the router sent, no list of its own
    assert "protect the page first" in out["text"] and out["pw"] == 0


@node
def test_what_is_typed_stays_when_the_other_one_stops_and_the_timer_goes_on(tmp_path):
    out = box(tmp_path, """
let n = 0; globalThis.setTimeout = () => { n++; return 1; };
const f = q("[data-sb-pw]"); f.value = "half"; f.focus(); page.stops = [st, {...st, provider: "gpt", name: "ChatGPT", id: 9}];
await StopBox.look(); await P.turn(); const g = q("[data-sb-pw]"), s = [g !== f, g.value, document.activeElement === g];
page.stops = [{...st, id: 11}]; await StopBox.look(); await P.turn(); s.push(q("[data-sb-pw]").value);
reply = () => new Promise(() => {}); await press(5, "secret"); const before = n; await StopBox.look(); s.push(n - before); out(s);
""")
    assert out == [True, "half", True, "", 1]


@node
def test_a_folded_box_stays_folded_until_another_stop(tmp_path):
    out = box(tmp_path, """
const d = () => q("details"), s = [d().open]; d().open = false; d().fire("toggle");
page.stops = [{...st, long_way: "x"}]; await StopBox.look(); await P.turn(); s.push(d().open);
page.stops = [{...st, id: 8}]; await StopBox.look(); await P.turn(); s.push(d().open); out(s);
""")
    assert out == [True, False, True]


def test_the_page_has_the_box_and_the_field_a_password_manager_fills(client):
    page, js = (STATIC / "index.html").read_text(encoding="utf-8"), (STATIC / "stopbox.js").read_text(encoding="utf-8")
    assert page.index("</header>") < page.index('<div id="stopbox">') < page.index('<nav id="nav">')
    assert 'src="/ui/stopbox.js' in page and client.get("/ui/stopbox.js").status_code == 200
    assert 'type="password" name="password" autocomplete="current-password"' in js
    assert "localStorage" not in js and "sessionStorage" not in js and "console." not in js
