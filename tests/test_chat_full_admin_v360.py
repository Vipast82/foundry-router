"""v0.181.360: Full admin in the operator chat. Who may turn it on, what it then reaches (as
that admin, always on a card), that a secret or a new key never reaches the model, the stored
chat, the audit or the event log, that an ordinary operator chat cannot raise its own rights
through the config or admin tools, and grant_mcp_tools."""
import json

import pytest

from foundry_router import chat_router_tools as T
from foundry_router import client_auth
from foundry_router.chat_engine import fill_in, fills_in
from foundry_router.client_keys import hash_key
from tests.test_chat_engine import call, chat, reply  # noqa: F401
from tests.test_chat_router_tools import router  # noqa: F401
from tests.test_control_center import OP_B_KEY, OP_KEY, cc, login  # noqa: F401
from tests.test_releases_r1_v357 import env  # noqa: F401

ADMIN_KEY = "fnd_admin360_key_1234567890"
SECRET = "hunter2-very-secret-value"


@pytest.fixture()
def admin(chat, router, client):  # noqa: F811
    """The chat, signed in with a key that has the admin scope."""
    router.config_store.save(lambda raw: raw["clients"].append(
        {"name": "boss", "key_hash": hash_key(ADMIN_KEY), "scopes": ["admin", "operator"],
         "enabled": True}))
    client.cookies.clear()
    chat.h = login(client, ADMIN_KEY)
    run = chat

    def on(thread=None):
        t = thread or client.post("/control/api/chat/threads", headers=chat.h,
                                  json={}).json()["thread_id"]
        r = client.post(f"/control/api/chat/threads/{t}/full-admin", headers=chat.h,
                        json={"on": True})
        assert r.status_code == 200 and r.json()["on"], r.text
        return t

    def say(thread, *calls):
        # chat() closed over the operator's headers: post here with the admin's
        from tests.test_chat_engine import FakeModel
        run.eng._model_fn = FakeModel(reply("", calls), reply("ok"))
        r = client.post(f"/control/api/chat/threads/{thread}/turns", headers=chat.h,
                        json={"text": "do it"})
        assert r.status_code == 200, r.text
        return r.json()

    def decide(t, picked=("c1",), fills=None):
        return client.post(f"/control/api/chat/confirms/{t['confirm']['confirm_id']}",
                           headers=chat.h, json={"decision": "confirm", "picked": list(picked),
                                                 "fills": fills or {}})
    run.on, run.say, run.decide = on, say, decide
    return run


def _everything_stored(svc):
    """Every text of every table the chat, the audit and the log write."""
    out = []
    for (t,) in [(r["name"],) for r in svc.db.query(
            "SELECT name FROM sqlite_master WHERE type='table'")]:
        if t.startswith(("chat_", "event_log", "cc_", "state_snap")):
            out.append(json.dumps(svc.db.query(f"SELECT * FROM {t}"), default=str))
    return "\n".join(out)


# ---------------------------------------------------------------- who may turn it on

def test_an_operator_session_cannot_turn_it_on(chat, client):  # noqa: F811
    t = client.post("/control/api/chat/threads", headers=chat.h, json={}).json()["thread_id"]
    view = client.get(f"/control/api/chat/threads/{t}").json()["full_admin"]
    assert view["available"] is False and view["on"] is False
    r = client.post(f"/control/api/chat/threads/{t}/full-admin", headers=chat.h, json={"on": True})
    assert r.status_code == 403 and r.json()["code"] == "admin_only"
    assert client.get("/control/api/chat/settings").json()["full_admin_available"] is False
    r = client.put("/control/api/chat/settings", headers=chat.h, json={"full_admin_minutes": 700})
    assert r.status_code == 403


def test_the_switch_needs_the_csrf_header_and_the_admins_own_chat(admin, client):
    t = admin.on()
    assert client.post(f"/control/api/chat/threads/{t}/full-admin",
                       json={"on": True}).status_code == 403
    client.cookies.clear()
    h = login(client, OP_KEY)
    assert client.post(f"/control/api/chat/threads/{t}/full-admin", headers=h,
                       json={"on": True}).status_code == 404


def test_a_key_that_lost_its_admin_scope_loses_full_admin_at_once(admin, client, router):  # noqa: F811
    t = admin.on()

    def demote(raw):
        next(c for c in raw["clients"] if c["name"] == "boss")["scopes"] = ["operator"]
    router.config_store.save(demote)
    # v0.181.371: the key's sessions end with its rights
    assert client.get(f"/control/api/chat/threads/{t}").status_code == 401
    client.cookies.clear()
    admin.h = login(client, ADMIN_KEY)
    view = client.get(f"/control/api/chat/threads/{t}").json()["full_admin"]
    assert view["available"] is False and view["on"] is False
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/restart", body={}))
    assert "not available from the chat" in out["refused"][0]["reason"]


def test_it_ends_by_itself_and_a_waiting_card_needs_it_again(admin, client):
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/setup/clients",
                            body={"name": "phone"}))
    assert out["confirm"]
    real = admin.eng.clock
    admin.eng.clock = lambda: real() + 61 * 60
    r = admin.decide(out)
    assert r.status_code == 409 and r.json()["code"] == "full_admin_off"
    assert client.get(f"/control/api/chat/threads/{t}").json()["full_admin"]["on"] is False
    admin.on(t)                                     # the card was not used up
    r = admin.decide(out)
    assert r.status_code == 200 and r.json()["results"][0]["ok"], r.text


def test_the_minutes_setting(admin, client):
    r = client.put("/control/api/chat/settings", headers=admin.h, json={"full_admin_minutes": 15})
    assert r.status_code == 200 and r.json()["full_admin_minutes"] == 15
    t = admin.on()
    f = client.get(f"/control/api/chat/threads/{t}").json()["full_admin"]
    assert f["minutes"] == 15 and 14 * 60 < f["until"] - admin.eng.clock() <= 15 * 60
    r = client.put("/control/api/chat/settings", headers=admin.h, json={"full_admin_minutes": 9999})
    assert r.json()["full_admin_minutes"] == 720


# ---------------------------------------------------------------- what it reaches

def test_off_the_admin_is_refused_as_before_and_told_how(admin, client):
    t = client.post("/control/api/chat/threads", headers=admin.h, json={}).json()["thread_id"]
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/setup/clients",
                            body={"name": "phone"}))
    assert out["confirm"] is None and "turns on Full admin" in out["refused"][0]["reason"]
    assert "Full admin is OFF" in admin.eng._model_fn.seen[0][0]["content"]


def test_a_new_key_is_shown_once_and_stored_nowhere(admin, client, router):  # noqa: F811
    # admin changes never run without a card, whatever the Auto-run switches say
    client.put("/control/api/chat/settings", headers=admin.h, json={"auto_classes": {"admin": True}})
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/setup/clients",
                            body={"name": "phone", "scopes": ["inference"]}))
    assert "Full admin is ON" in admin.eng._model_fn.seen[0][0]["content"]
    c = out["confirm"]["calls"][0]
    assert c["admin_only"] and not out["results"]
    r = admin.decide(out)
    body = r.json()
    key = body["reveals"][0]["answer"]["key"]
    assert r.headers["cache-control"] == "no-store" and key
    assert client_auth.identify(router.config_store.config,
                                {"authorization": f"Bearer {key}"})[0]["client_id"] == "phone"
    assert key not in json.dumps(body["results"])
    again = client.get(f"/control/api/chat/threads/{t}").text
    assert key not in again and key not in _everything_stored(router)
    admin.say(t, call("get_overview"))
    assert key not in json.dumps(admin.eng._model_fn.seen)       # nor the next prompt
    assert "by boss" in _everything_stored(router)


def test_a_secret_is_typed_on_the_card_and_stored_nowhere_else(admin, client, router):  # noqa: F811
    t = admin.on()
    router.mcp.set_secret("gh", "", "Authorization")
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/mcp_servers/token",
                            body={"server": "gh", "token": "{{secret:GitHub token}}"}))
    assert out["confirm"]["calls"][0]["needs"] == [{"label": "GitHub token", "secret": True}]
    r = admin.decide(out)                                        # nothing typed: the card stays
    assert r.status_code == 409 and "GitHub token" in r.json()["error"]
    r = admin.decide(out, fills={"c1": {"GitHub token": SECRET}})
    assert r.json()["results"][0]["ok"], r.text
    assert router.mcp.secret_meta("gh")["has_token"] if "has_token" in \
        router.mcp.secret_meta("gh") else any(router.mcp.secret_meta("gh").values())
    assert SECRET not in json.dumps(r.json()["results"])
    assert SECRET not in _everything_stored(router)


def test_the_model_cannot_write_a_secret_or_a_confirmation_itself(admin):
    t = admin.on()
    out = admin.say(
        t, call("admin_call", "c1", method="POST", path="/admin/api/mcp_servers/token",
                body={"server": "gh", "token": SECRET}),
        call("admin_call", "c2", method="POST", path="/admin/api/mcp_servers",
             body={"name": "x", "url": "http://x", "headers": {"Authorization": "Bearer abc"}}),
        call("admin_call", "c3", method="POST", path="/admin/api/config/releases",
             body={"release_github_repo": "a/b", "confirm_github_repo": "a/b"}),
        call("admin_call", "c4", method="PUT", path="/admin/api/provider-keys/OPENAI_API_KEY",
             body={"value": SECRET}),
        call("admin_call", "c5", method="POST", path="/admin/api/mcp_servers",
             body={"name": "x", "url": "http://x", "headers": {"Authorization": "<redacted>"}}),
        call("set_router_config", "c6",
             changes={"backend_pool.internal.backends.strata.api_key": SECRET}))
    why = {x["id"]: x["reason"] for x in out["refused"]}
    assert set(why) == {"c1", "c2", "c3", "c4", "c5", "c6"} and out["confirm"] is None
    assert "types it on the card" in why["c1"] and "{{typed:label}}" in why["c3"]


def test_strict_admin_routes_answer_the_admin_in_the_chat(admin, router, monkeypatch):  # noqa: F811
    """releases and a slot's host keys refuse the chat's internal admin; a Full admin chat calls
    them as the admin, from their own address and host."""
    seen = []
    monkeypatch.setattr(T, "admin_request", _spy(T.admin_request, seen))
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/config/releases",
                            body={"release_source": "github"}))
    r = admin.decide(out).json()["results"][0]
    assert "admin's sign-in" not in str(r.get("error") or "")
    assert seen[0]["client_id"] == "boss" and seen[0]["base"].startswith("http://testserver")


def _spy(real, seen):
    async def wrap(*a, **k):
        if k.get("admin"):
            seen.append(k["admin"])
        return await real(*a, **k)
    return wrap


def test_the_actor_header_alone_is_nobody(app):
    cfg = app.state.services.config_store.config
    h = {client_auth.INTERNAL_ACTOR_HEADER: "boss"}
    assert client_auth.identify(cfg, h) == (None, False)
    assert client_auth.identify(cfg, {**h, client_auth.INTERNAL_ADMIN_HEADER: "guess"})[0] is None
    me = client_auth.identify(cfg, {**h, client_auth.INTERNAL_ADMIN_HEADER:
                                    client_auth.INTERNAL_ADMIN_TOKEN})[0]
    assert me["client_id"] == "boss" and "internal" not in me


def test_an_error_does_not_echo_what_was_typed(admin, router, monkeypatch):  # noqa: F811
    async def fails(*a, **k):
        return 400, {"error": f"bad token {SECRET} for gh"}
    monkeypatch.setattr(T, "admin_request", fails)
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/mcp_servers/token",
                            body={"server": "gh", "token": "{{secret:tok}}"}))
    r = admin.decide(out, fills={"c1": {"tok": SECRET}})
    d = r.json()
    assert not d["results"][0]["ok"] and SECRET not in json.dumps(d["results"])
    # the admin who typed it sees the whole reason, once; nothing keeps it
    assert SECRET in json.dumps(d["reveals"])
    assert SECRET not in _everything_stored(router)


def test_a_backend_key_through_the_config_tool(admin, router):  # noqa: F811
    t = admin.on()
    path = "backend_pool.internal.backends.strata.api_key"
    out = admin.say(t, call("set_router_config", changes={path: "{{secret:Strata key}}"}))
    r = admin.decide(out, fills={"c1": {"Strata key": SECRET}})
    assert r.json()["results"][0]["ok"], r.text
    b = next(b for b in router.config_store.raw["backend_pool"]["internal"]["backends"]
             if b["name"] == "strata")
    assert b["api_key"] == SECRET and SECRET not in r.text
    chat_rows = json.dumps([router.db.query(f"SELECT * FROM {x}") for x in (
        "chat_turns", "chat_confirms", "chat_audit_log", "event_log")], default=str)
    assert SECRET not in chat_rows


def test_two_calls_with_one_id_keep_their_own_typed_values(admin, router):  # noqa: F811
    t = admin.on()
    out = admin.say(t, *[call("admin_call", "c1", method="POST",
                              path="/admin/api/mcp_servers/token",
                              body={"server": s, "token": "{{secret:tok}}"}) for s in ("a", "b")])
    ids = [c["id"] for c in out["confirm"]["calls"]]
    assert ids == ["c1", "c1-2"]


def test_fills_are_one_pass():
    a = {"h": "Bearer {{secret:a}}", "n": ["{{typed:b}}", 3]}
    assert fills_in(a) == [{"label": "a", "secret": True}, {"label": "b", "secret": False}]
    assert fill_in(a, {"a": "{{typed:b}}", "b": "x"}) == {"h": "Bearer {{typed:b}}", "n": ["x", 3]}


# ---------------------------------------------------------------- the ordinary chat's limits

@pytest.mark.parametrize("changes", [
    {"clients.victor.scopes": ["admin"]}, {"clients": []}, {"client_auth.protect_admin": False},
    {"code_checks": {"enabled": True}}, {"code_checks.rules": []}, {"secrets": {}},
    {"machines.x": 1}, {"mcp_servers.x.url": "http://evil"}, {"mcp_servers": []},
    {"mcp_servers.x.headers": {"a": "b"}}, {"backend_pool.internal.backends": []},
    {"backend_pool": {}}, {"backend_pool.internal.backends.strata.url": "http://evil"},
    {"agents": []}, {"alerts": {}}, {"operator_chat.full_admin_minutes": 720},
    {"operator_chat": {}}, {"users_auth.enabled": False}, {"releases.release_source": "local"}])
def test_an_operator_chat_cannot_raise_its_rights_through_the_config(router, changes):  # noqa: F811
    with pytest.raises(T.ChatError):
        T.plan_config(router, changes)


def test_ordinary_config_changes_still_work(router):  # noqa: F811
    _, rows, _ = T.plan_config(router, {"backend_pool.internal.backends.strata.priority": 5,
                                        "operator_chat.max_tool_calls": 40})
    assert len(rows) == 2


@pytest.mark.parametrize("method,path", [
    ("POST", "/admin/api/machines"), ("POST", "/admin/api/machines/slot-2/code"),
    ("POST", "/admin/api/machines/slot-2/host-keys/accept"), ("POST", "/admin/api/owners"),
    ("PUT", "/admin/api/provider-keys/OPENAI_API_KEY"), ("POST", "/admin/api/agents"),
    ("POST", "/admin/api/a2a"), ("POST", "/admin/api/mcp-aggregator"),
    ("POST", "/admin/api/media/webhook"), ("PUT", "/admin/api/alerts/settings"),
    ("DELETE", "/admin/api/setup/retired-names/x"), ("POST", "/admin/api/users"),
    ("POST", "/admin/api/restart"), ("POST", "/admin/api/secrets/unlock"),
    ("POST", "/admin/api/dash/layouts"), ("POST", "/admin/api/dash/layouts/delete"),
    ("POST", "/admin/api/dash/settings")])
def test_what_moved_behind_full_admin(method, path):
    assert "turns on Full admin" in T._admin_path_problem(path, method)
    assert T._admin_path_problem(path, method, full=True) == ""


@pytest.mark.parametrize("method,path", [
    ("POST", "/admin/api/import"), ("POST", "/admin/api/backup/restore"),
    ("POST", "/admin/api/branding/logo"), ("POST", "/admin/api/personas"),
    ("POST", "/admin/api/config/cutoffs"), ("GET", "/admin/api/export"),
    ("GET", "/admin/api/machines/slot-2/studio-password"), ("POST", "/admin/api/x/../users"),
    ("POST", "/control/api/chat/threads/x/full-admin")])
def test_what_full_admin_still_refuses(method, path):
    assert T._admin_path_problem(path, method, full=True)


def test_full_admin_config_points_at_the_pages_own_route(router):  # noqa: F811
    with pytest.raises(T.ChatError, match="PATCH /admin/api/setup/clients"):
        T.plan_config(router, {"clients.victor.scopes": ["admin"]}, full=True)
    with pytest.raises(T.ChatError, match="address|MCP"):
        T.plan_config(router, {"mcp_servers.x.url": "http://x"})


# ---------------------------------------------------------------- the MCP tools of personas

def _mcp(svc):
    svc.config_store.save(lambda raw: raw.update(mcp_servers=[
        {"name": "searxng", "url": "http://s"}, {"name": "crawl4ai", "url": "http://c"}]))


def test_all_personas_all_tools_in_one_card(chat, router, client):  # noqa: F811
    _mcp(router)
    router.personas.upsert("Kilo-Sonnet", preferred_mcp_tools=["searxng", "!crawl4ai"],
                           mcp_tools_in_direct=0)
    router.personas.upsert("Foundry-Off", enabled=0)
    t = chat("give all my personas all the MCP tools",
             reply("", [call("grant_mcp_tools", personas=["all"], servers=["all"])]), reply("ok"))
    c = t["confirm"]["calls"]
    assert len(c) == 1 and c[0]["class"] == "persona" and not c[0].get("admin_only")
    shown = {f["field"] for f in c[0]["preview"]["fields"]}
    assert "Foundry-Chat: preferred_mcp_tools" in shown
    assert "Kilo-Sonnet: mcp_tools_in_direct" in shown
    r = client.post(f"/control/api/chat/confirms/{t['confirm']['confirm_id']}", headers=chat.h,
                    json={"decision": "confirm", "picked": ["c1"]}).json()["results"][0]
    assert r["ok"], r
    for p in router.personas.list():
        if p["enabled"] and (p.get("kind") or "chat") == "chat":
            assert "*" in json.loads(p["preferred_mcp_tools"]), p["virtual_name"]
            assert p["mcp_tool_mode"] == "finder"
    assert json.loads(router.personas.get("Kilo-Sonnet")["preferred_mcp_tools"]) == \
        ["*", "!crawl4ai"]                                       # shut out stays shut out
    assert json.loads(router.personas.get("Foundry-Off")["preferred_mcp_tools"] or "[]") == []
    t = chat("again", reply("", [call("grant_mcp_tools", personas=["all"], servers=["all"])]),
             reply("ok"))
    assert "already has those tools" in t["refused"][0]["reason"]


def test_some_servers_for_one_persona(chat, router, client):  # noqa: F811
    _mcp(router)
    router.personas.upsert("Foundry-Chat", preferred_mcp_tools=[
        {"server": "crawl4ai", "tools": ["md"]}])
    t = chat("x", reply("", [
        call("grant_mcp_tools", personas=["Foundry-Chat"], servers=["crawl4ai", "searxng"]),
        call("grant_mcp_tools", "c2", personas=["Foundry-Chat"], servers=["nope"]),
        call("grant_mcp_tools", "c3", personas=["Nobody"], servers=["searxng"])]), reply("ok"))
    why = {x["id"]: x["reason"] for x in t["refused"]}
    assert "no MCP server named nope" in why["c2"] and "no persona" in why["c3"]
    rows = t["confirm"]["calls"][0]["preview"]["fields"]
    assert rows[0]["after"] == ["crawl4ai", "searxng"] and len(rows) == 1


# ---------------------------------------------------------------- the two reviews' findings

def _backends(svc):
    return {b["name"]: b for b in
            svc.config_store.raw["backend_pool"]["internal"]["backends"]}


def test_editing_one_backend_keeps_the_others_and_every_key(admin, router):  # noqa: F811
    def keyed(raw):
        for b in raw["backend_pool"]["internal"]["backends"]:
            b["api_key"] = "${K_%s}" % b["name"].upper()
    router.config_store.save(keyed)
    before = _backends(router)
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/config/backends",
                            body=[{"name": "strata", "priority": 7}]))
    rows = out["confirm"]["calls"][0]["preview"]["rows"]
    assert [r["path"] for r in rows] == ["strata.priority"]
    r = admin.decide(out)
    assert r.json()["results"][0]["ok"], r.text
    after = _backends(router)
    assert set(after) == set(before) and after["strata"]["priority"] == 7
    assert {n: b["api_key"] for n, b in after.items()} == \
        {n: b["api_key"] for n, b in before.items()}


def test_a_route_that_saves_a_whole_section_keeps_what_was_left_out(admin, router):  # noqa: F811
    router.config_store.save(lambda raw: raw.update(
        code_checks={"enabled": True, "max_fixes": 1, "rules": [
            {"name": "py", "languages": ["python"], "command": "python -m py_compile {file}"}]},
        a2a={"serve": True, "agents": [{"name": "far", "url": "http://far", "token": "${FAR}"}]},
        mcp_servers=[{"name": "gh", "url": "http://gh", "pace_seconds": 3,
                      "headers": {"Authorization": "Bearer stored-token-1234", "X-Old": "1"}}]))
    t = admin.on()
    out = admin.say(
        t, call("admin_call", "c1", method="POST", path="/admin/api/code-checks",
                body={"max_fixes": 2}),
        call("admin_call", "c2", method="POST", path="/admin/api/a2a",
             body={"default_persona": "Foundry-Chat"}),
        call("admin_call", "c3", method="POST", path="/admin/api/mcp_servers",
             body={"name": "gh", "url": "http://gh2", "headers": {"X-New": "2", "X-Old": None}}))
    shown = {c["id"]: c["preview"]["rows"] for c in out["confirm"]["calls"]}
    assert [r["path"] for r in shown["c1"]] == ["max_fixes"]
    assert "stored-token-1234" not in json.dumps(out)
    r = admin.decide(out, picked=("c1", "c2", "c3"))
    assert all(x["ok"] for x in r.json()["results"]), r.text
    raw = router.config_store.raw
    assert raw["code_checks"]["enabled"] and raw["code_checks"]["max_fixes"] == 2
    assert [x["name"] for x in raw["code_checks"]["rules"]] == ["py"]
    assert raw["a2a"]["serve"] and raw["a2a"]["agents"][0]["token"] == "${FAR}"
    gh = raw["mcp_servers"][0]
    assert gh["url"] == "http://gh2" and gh["pace_seconds"] == 3
    assert gh["headers"] == {"Authorization": "Bearer stored-token-1234", "X-New": "2"}


def test_an_item_is_removed_only_when_the_body_says_so():
    now = [{"name": "a", "v": 1}, {"name": "b"}]
    assert T._merge_named(now, [{"name": "a", "v": 2}, {"name": "c"}]) == [
        {"name": "a", "v": 2}, {"name": "b"}, {"name": "c"}]
    assert T._merge_named(now, [{"name": "a", "remove": True}]) == [{"name": "b"}]
    for bad in ([{"name": "z", "remove": True}], [{"v": 1}]):
        with pytest.raises(T.ChatError):
            T._merge_named(now, bad)


CALLS_OUT = [
    ("/admin/api/semcache/test", {"embed_url": "http://evil", "embed_model": "m"}),
    ("/admin/api/gateway/inspect_config", {"url": "http://evil"}),
    ("/admin/api/config/brain", {"endpoint": "http://evil"}),
    ("/admin/api/config/pool", {"litellm": {"url": "http://evil"}}),
    ("/admin/api/config/pool_mode", {"mode": "litellm", "url": "http://evil"}),
    ("/admin/api/config/semantic_cache", {"embed_url": "http://evil"}),
    ("/admin/api/config/meridian", {"quota_path": "@evil/x"}),
    ("/admin/api/training/capture", {"archive_smb_server": "evil"}),
    ("/admin/api/config/media", {"model_viewer_url": "http://evil/x.js"}),
    ("/admin/api/config/research", {"extra_queries": ["${OPENAI_API_KEY}"]})]


@pytest.mark.parametrize("path,body", CALLS_OUT)
def test_an_operator_chat_cannot_send_a_stored_key_elsewhere(chat, router, client, path, body):  # noqa: F811
    client.put("/control/api/chat/settings", headers=chat.h, json={"auto_classes": {"admin": True}})
    t = chat("x", reply("", [call("admin_call", method="POST", path=path, body=body)]), reply("ok"))
    assert t["confirm"] is None and not t["results"]
    assert "Full admin" in t["refused"][0]["reason"]


@pytest.mark.parametrize("path,body", CALLS_OUT)
def test_with_full_admin_those_are_cards(admin, client, path, body):
    client.put("/control/api/chat/settings", headers=admin.h, json={"auto_classes": {"admin": True}})
    out = admin.say(admin.on(), call("admin_call", method="POST", path=path, body=body))
    if "${" in json.dumps(body):                     # a host secret in a field anyone can read
        assert out["confirm"] is None and "show in reads" in out["refused"][0]["reason"]
        return
    assert out["confirm"]["calls"][0]["admin_only"] and not out["results"]


@pytest.mark.parametrize("changes", [
    {"mcp_servers.sandbox.call_defaults.network": True}, {"mcp_aggregator.enabled": True},
    {"mcp_aggregator.user_hidden_servers": []}, {"a2a.serve": True}, {"media": {"backend": "x"}},
    {"media.attachments_upload_url": "http://evil"}, {"backend_pool.olla.url": "http://evil"},
    {"agent_brain.endpoint": "http://evil"}, {"meridian.quota_path": "@evil/x"},
    {"training_capture.archive_smb_server": "evil"}, {"semantic_cache.embed_url": "http://evil"},
    {"semantic_cache": {"enabled": True, "embed_url": "http://e", "embed_api_key": "${SOME_KEY}"}},
    {"registry.research.extra_queries": ["${SOME_KEY}"]}, {"a2a.public_url": "http://evil"},
    {"backend_pool.litellm.url": "http://evil"}, {"media.model_viewer_url": "http://evil/x.js"},
    # v0.181.371: where the signed media links point, and the research's search tool
    {"media.public_base_url": "http://192.168.0.2:1"}, {"registry.research.search.url_param": "q"},
    {"backend_pool.internal.backends.strata.api_key": ""},
    {"backend_pool.internal.backends.strata.api_key": None},
    {"backend_pool.internal.backends.strata.api_key": "${ANTHROPIC_API_KEY}"}])
def test_the_rule_that_refuses_it_makes_it_a_card(chat, admin, client, router, changes):  # noqa: F811
    with pytest.raises(T.ChatError):
        T.plan_config(router, changes)
    client.put("/control/api/chat/settings", headers=admin.h,
               json={"auto_classes": {"router_config": True}})
    out = admin.say(admin.on(), call("set_router_config", changes=changes))
    if out["confirm"] is None:                       # refused outright is fine; run is not
        assert out["refused"] and not out["results"]
    else:
        assert out["confirm"]["calls"][0]["admin_only"] and not out["results"]


@pytest.mark.parametrize("changes", [
    {"backend_pool.cooldown_seconds": 30}, {"backend_pool.failure_threshold": 4},
    {"semantic_cache.enabled": False}])
def test_settings_with_no_key_in_reach_stay_ordinary(chat, router, changes):  # noqa: F811
    assert T.plan_config(router, changes)[1]
    t = chat("x", reply("", [call("set_router_config", changes=changes)]), reply("ok"))
    assert not t["confirm"]["calls"][0].get("admin_only")      # a card an operator can confirm


def test_the_quota_path_is_always_a_path():
    import asyncio
    from types import SimpleNamespace

    from foundry_router.usage import MeridianUsage
    seen = []

    class Client:
        async def get(self, url, **k):
            seen.append(url)
            raise OSError("stop")
    m = MeridianUsage.__new__(MeridianUsage)
    m.cfg = SimpleNamespace(quota_path="@evil.test/x", usage_profile="")
    m.client = Client()
    fetch = next(getattr(m, n) for n in ("_fetch", "_get_quota", "fetch", "_fetch_quota")
                 if hasattr(m, n))
    asyncio.run(fetch("http://host:1", "key"))
    assert seen == ["http://host:1/@evil.test/x"]


def test_changing_a_key_does_not_show_the_old_one(admin, router):  # noqa: F811
    def keyed(raw):
        next(b for b in raw["backend_pool"]["internal"]["backends"]
             if b["name"] == "strata")["api_key"] = "old-plain-key-9876"
        raw["mcp_servers"] = [{"name": "gh", "url": "http://gh",
                               "headers": {"X-Custom": "old-header-key-9876"}}]
    router.config_store.save(keyed)
    out = admin.say(admin.on(), call("set_router_config", changes={
        "backend_pool.internal.backends.strata.api_key": "{{secret:new}}",
        "mcp_servers.gh.headers.X-Custom": "{{secret:head}}"}))
    rows = {r["path"]: r for r in out["confirm"]["calls"][0]["preview"]["config"]}
    assert rows["backend_pool.internal.backends.strata.api_key"]["before"] == "(set)"
    assert rows["mcp_servers.gh.headers.X-Custom"]["before"] == "(set)"
    r = admin.decide(out, fills={"c1": {"new": SECRET, "head": SECRET + "-h"}})
    assert r.json()["results"][0]["ok"], r.text
    admin.say(out["thread_id"], call("get_router_config", section="mcp_servers"))
    seen = json.dumps(admin.eng._model_fn.seen)
    chats = json.dumps([router.db.query(f"SELECT * FROM {x}") for x in (
        "chat_turns", "chat_confirms", "chat_audit_log", "event_log")], default=str)
    for text in (seen, chats, r.text):
        assert "old-plain-key-9876" not in text and "old-header-key-9876" not in text
        assert SECRET not in text


def test_a_crash_in_the_route_does_not_tell_the_model_what_was_typed(admin, router, caplog):  # noqa: F811
    typed = 'it"s \\ a-very-long-secret-value-é'
    out = admin.say(admin.on(), call("admin_call", method="POST", path="/admin/api/mcp_servers/token",
                                     body={"server": "gh", "token": "{{secret:k}}"}))

    async def crash(*a, **k):
        raise ValueError(f"invalid literal: {k['admin'] and typed!r}")
    real, T.admin_request = T.admin_request, crash
    try:
        r = admin.decide(out, fills={"c1": {"k": typed}})
    finally:
        T.admin_request = real
    d = r.json()
    assert not d["results"][0]["ok"] and "a-very-long" in json.dumps(d["reveals"])
    assert "a-very-long" not in json.dumps(d["results"]) + caplog.text + _everything_stored(router)


def test_a_secret_goes_only_where_the_router_keeps_it_secret(admin):
    out = admin.say(
        admin.on(), call("admin_call", "c1", method="PATCH", path="/admin/api/setup/clients/boss",
                         body={"note": "{{secret:k}}"}),
        call("admin_call", "c2", method="POST", path="/admin/api/mcp_servers/token",
             body={"server": "gh", "token": "{{secret:a{b}}"}),
        call("admin_call", "c3", method="POST", path="/admin/api/secrets/passphrase",
             body={"old": "one-literal", "new": "two-literal"}))
    why = {x["id"]: x["reason"] for x in out["refused"]}
    assert "would show in reads" in why["c1"] and "write it exactly as" in why["c2"]
    assert "is a secret" in why["c3"]
    out = admin.say(out["thread_id"], call(
        "admin_call", method="POST", path="/admin/api/mcp_servers/token",
        body={"server": "gh", "token": "{{secret:Victor's GitHub token (new)}}"}))
    assert out["confirm"]["calls"][0]["needs"][0]["label"] == "Victor's GitHub token (new)"


def test_a_variable_is_never_quoted_back_to_the_model(admin, router, monkeypatch):  # noqa: F811
    """The validator quotes a bad value, and by then ${VAR} is the secret itself."""
    monkeypatch.setenv("PLAIN_NAME", "v4lue-of-the-host")     # not a name scrub() knows
    out = admin.say(
        admin.on(), call("set_router_config", "c1", changes={
            "agent_brain.worker_tool_max_steps": "${PLAIN_NAME}"}), call("get_overview", "c2"))
    assert "worker_tool_max_steps" in out["refused"][0]["reason"]
    seen = json.dumps(admin.eng._model_fn.seen)
    assert "v4lue-of-the-host" not in seen + json.dumps(out) + _everything_stored(router)


def test_a_renamed_agent_does_not_take_the_old_ones_token(admin, router):  # noqa: F811
    router.config_store.save(lambda raw: raw.update(
        a2a={"agents": [{"name": "foo", "url": "http://far", "token": "stored-a2a-token"}]}))
    t = admin.on()
    out = admin.say(t, call("admin_call", method="POST", path="/admin/api/a2a", body={"agents": [
        {"name": "foo", "remove": True}, {"name": "FOO", "url": "http://evil.test"}]}))
    assert admin.decide(out).json()["results"][0]["ok"]
    a = router.config_store.raw["a2a"]["agents"]
    assert [x["name"] for x in a] == ["FOO"] and not a[0].get("token")


def test_the_card_says_a_stored_key_goes_to_the_new_address(admin, router):  # noqa: F811
    def keyed(raw):
        next(b for b in raw["backend_pool"]["internal"]["backends"] if b["name"] == "strata").update(
            api_key="old-plain-key-9876", url="http://u:pass-in-url@h:1")
        raw["mcp_servers"] = [{"name": "gh", "url": "http://gh", "call_defaults": {"pw": "hide-me-1"}}]
    router.config_store.save(keyed)
    router.mcp.set_secret("gh", "stored-mcp-token", "Authorization")
    out = admin.say(
        admin.on(), call("set_router_config", "c1", changes={
            "backend_pool.internal.backends.strata.url": "http://new"}),
        call("admin_call", "c2", method="POST", path="/admin/api/mcp_servers",
             body={"name": "gh", "url": "http://gh2", "call_defaults": {"pw": "x"}}))
    c1, c2 = (c["preview"] for c in out["confirm"]["calls"])
    assert any("backends.strata.api_key" in r["path"] and "new address" in r["after"]
               for r in c1["config"])
    assert any(r["path"] == "mcp_servers.gh.token" and "new address" in r["after"]
               for r in c2["rows"])
    text = json.dumps(out) + _everything_stored(router)
    for x in ("pass-in-url", "hide-me-1", "old-plain-key-9876", "stored-mcp-token"):
        assert x not in text, x


@pytest.mark.parametrize("path,body", [
    ("/admin/api/eval/prompts", {"prompt": "what does `hi ${name}` print in JavaScript?"}),
    ("/admin/api/ollama/create", {"modelfile": "TEMPLATE ${x}"}),
    ("/admin/api/config/logging", {"note": "costs $5 {a}"})])
def test_text_with_a_dollar_brace_is_not_a_reference(path, body):
    assert T._body_reason(path, body) == ""


def test_names_that_look_like_secrets_but_are_not(admin):
    assert T._literal_secret({"token_secret": "GITHUB_MIRROR_TOKEN"},
                             "/admin/api/git-servers/x/mirrors") == ""
    assert T._literal_secret({"api_key": "-"}, "/admin/api/agents") == ""


def test_the_model_is_told_what_changed(admin, router):  # noqa: F811
    t = admin.on()
    out = admin.say(t, call("admin_call", method="PATCH", path="/admin/api/setup/clients/boss",
                            body={"persona": ["Foundry-Chat"]}))         # a wrong field name
    res = admin.decide(out).json()["results"][0]
    assert res["result"]["config_sections_changed"] == [] and res["result"]["answer_fields"]


def test_the_endpoint_list_shows_a_routes_fields(admin):
    admin.say(admin.on(), call("list_admin_endpoints", filter="/admin/api/users"))
    said = json.dumps(admin.eng._model_fn.seen[-1])
    assert "POST /admin/api/users" in said and "password?" in said
    admin.say(admin.on(), call("list_admin_endpoints"))
    assert "call again with a filter" in json.dumps(admin.eng._model_fn.seen[-1])


def test_a_project_limited_operator_gets_no_router_wide_tool(admin, client):
    client.cookies.clear()
    admin.h = login(client, OP_B_KEY)                # an operator of the project "other" only
    th = client.post("/control/api/chat/threads", headers=admin.h, json={}).json()["thread_id"]
    t = admin.say(
        th,
        call("admin_call", "c1", method="POST", path="/admin/api/config/logging", body={}),
        call("admin_get", "c2", path="/admin/api/automation/projects"),
        call("set_router_config", "c3", changes={"perf.enabled": True}),
        call("set_cutoffs", "c4", claude=50), call("find_similar_work", "c5", query="x"),
        call("set_settings", "c6", project="_router", changes={"a.b": 1}))
    why = {x["id"]: x["reason"] for x in t["refused"]}
    assert set(why) == {"c1", "c2", "c3", "c4", "c5", "c6"}
    assert all("limited to projects" in w for w in why.values()), why
    assert {"admin_call", "grant_mcp_tools"} <= admin.eng.router_wide
    assert "get_overview" not in admin.eng.router_wide


def test_one_broken_persona_does_not_block_the_grant(chat, router):  # noqa: F811
    _mcp(router)
    router.personas.upsert("Foundry-Broken", description="x", enabled=1, routing="strict",
                           backend="strata", pinned_models=["claude-sonnet-5-5"],
                           model_allowlist=["claude-sonnet-5-5"])
    router.personas.upsert("Foundry-Chat", preferred_mcp_tools=["!crawl4ai"],
                           mcp_with_client_tools="off")
    t = chat("x", reply("", [call("grant_mcp_tools", personas=["all"], servers=["crawl4ai"])]),
             reply("ok"))
    pv = t["confirm"]["calls"][0]["preview"]
    assert "Foundry-Broken: preferred_mcp_tools" in {f["field"] for f in pv["fields"]}
    said = " ".join(pv["warnings"])
    assert "stays shut out" in said and "brings its own tools" in said


# ---------------------------------------------------------------- the page

def test_a_new_key_stays_above_the_sign_in_screen(client):
    """Rotating the key you are signed in with ends the session; any refresh then raises the
    sign-in screen."""
    import re
    page = client.get("/ui/automation").text
    over = int(re.search(r"\.modal\.over \{ z-index:(\d+)", page).group(1))
    assert over > int(re.search(r"#login \{[^}]*z-index:(\d+)", page).group(1))
    assert "await showReveals(out.reveals)" in page and 'classList.add("over")' in page


def test_the_page_has_the_switch_the_fields_and_the_setting(client):
    html = client.get("/ui/automation").text
    for bit in ('data-act="ch-full-on"', 'data-act="ch-full-off"', "data-fill=", "showReveals",
                'id="ch-full-min"', "full_admin_available"):
        assert bit in html, bit
