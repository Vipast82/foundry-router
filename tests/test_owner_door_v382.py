"""v0.181.382, the Owner door (owner_door.py): the operator chat's tools as a tool server at
<Foundry-MCP base>/owner for an Owner agent in Kilo or OpenCode.

Who may come in (an admin's own client key, from the home network, while the switch is on),
what runs at once and what waits for a card on the router's page, who may decide such a card,
that Full admin is never there, the owner's memory and its import box, the inbox, the settings
and the Foundry-Owner persona. Every test goes through the address or the page's own routes."""
import json

import pytest
from fastapi.testclient import TestClient

from foundry_router import owner_door as OD
from foundry_router.chat_engine import OWNER_DOOR, ChatError
from foundry_router.client_keys import hash_key
from tests.test_chat_engine import FakeModel, call, reply
from tests.test_control_center import COORD, COORD_KEY, ingest, question, task_obs

BOSS = "fnd_owner382_boss_key_abcdefgh"
BOSS2 = "fnd_owner382_boss2_key_abcdefg"
LIMITED = "fnd_owner382_limited_key_abcde"
PERSONAS = "fnd_owner382_personas_key_abcd"
OPERATOR = "fnd_owner382_operator_key_abcd"
KILO = "fnd_owner382_inference_key_abc"
TOKEN = "s3cret-shared-mcp-token"
HOME = "192.168.1.20"

CONFIG = """
server: {{host: 127.0.0.1, port: 11435}}
agent_brain: {{provider: ollama, endpoint: "http://127.0.0.1:9", model: "test-brain"}}
backend_pool: {{mode: internal, internal: {{backends: []}}}}
guardrails: {{authority: internal}}
registry: {{research: {{enabled: false}}}}
mcp_servers: []
mcp_aggregator: {{enabled: {agg}, token: "{token}"}}
clients:
  - {{name: boss, key_hash: "{boss}", scopes: [admin, operator], enabled: true}}
  - {{name: boss2, key_hash: "{boss2}", scopes: [admin], enabled: true}}
  - {{name: limited, key_hash: "{limited}", scopes: [admin], projects: [proj], enabled: true}}
  - {{name: personas, key_hash: "{personas}", scopes: [admin], personas: [Foundry-Chat], enabled: true}}
  - {{name: victor-op, key_hash: "{operator}", scopes: [operator], enabled: true}}
  - {{name: kilo, key_hash: "{kilo}", scopes: [inference], enabled: true}}
  - {{name: coordinator, key_hash: "{coord}", scopes: [inference, orchestration], enabled: true}}
"""


class Peer:
    """The app as seen from one address (the test client's own is no address at all)."""

    def __init__(self, app, addr=HOME):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            scope = {**scope, "client": (self.addr, 50123) if self.addr is not None else None}
        await self.app(scope, receive, send)


class Door:
    def __init__(self, c, peer, app):
        self.c, self.peer, self.app = c, peer, app
        self.svc = app.state.services
        self.eng = self.svc.chat

    def rpc(self, method, params=None, key=BOSS, headers=None):
        h = {"Accept": "application/json, text/event-stream"}
        if key:
            h["Authorization"] = "Bearer " + key
        h.update(headers or {})
        return self.c.post("/mcp/owner/", headers=h, json={
            "jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params else {})})

    def tools(self, key=BOSS):
        r = self.rpc("tools/list", key=key)
        assert r.status_code == 200, r.text
        return {t["name"]: t for t in r.json()["result"]["tools"]}

    def call(self, name, key=BOSS, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args}, key=key)
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        out = json.loads(res["content"][0]["text"])
        assert res["isError"] == (not out.get("ok"))
        return out

    def on(self, **more):
        self.svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(
            {"enabled": True, **more}))
        return self

    def login(self, key=None):
        """A page sign-in. By default with the second admin key: a card asked under a key is
        confirmed by a different sign-in (v0.181.385), and the calls here ask under BOSS."""
        key = key or BOSS2
        c = TestClient(self.peer)
        r = c.post("/control/api/login", json={"key": key})
        assert r.status_code == 200, r.text
        return c, {"x-foundry-csrf": r.json()["csrf"]}

    def audit(self):
        return [(r["status"], r["actor"], r["detail"]) for r in self.eng.audit(OWNER_DOOR)]

    def stored(self):
        return [(m["kind"], m["text"], m["on"]) for m in OD.memory(self.eng.db, every=True)]


def _app(tmp_path, agg="true"):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG.format(agg=agg, token=TOKEN, boss=hash_key(BOSS), boss2=hash_key(BOSS2),
                                 limited=hash_key(LIMITED), personas=hash_key(PERSONAS),
                                 operator=hash_key(OPERATOR), kilo=hash_key(KILO),
                                 coord=hash_key(COORD_KEY)), encoding="utf-8")
    from foundry_router.main import create_app
    return create_app(config_path=cfg, database_path=tmp_path / "t.sqlite")


@pytest.fixture()
def door(tmp_path):
    app = _app(tmp_path)
    peer = Peer(app)
    with TestClient(peer) as c:
        yield Door(c, peer, app)


# ------------------------------------------------------------------ it ships switched off

def test_it_ships_off_and_answers_nobody(door):
    cfg = door.svc.config_store.config.owner_tools
    assert cfg.enabled is False and cfg.direct_classes == []
    for key in (BOSS, None, TOKEN):
        r = door.rpc("tools/list", key=key)
        assert r.status_code == 404 and "switched off" in r.json()["message"], r.text
    assert door.audit() == []


def test_the_address_without_its_last_slash_is_the_doors_too(door):
    """A Mount takes only what lies below it: {base}/owner itself went to the base path's
    tool server, with that server's own rules (seen with a real client, v0.181.382)."""
    def post(path, key, method="tools/list"):
        h = {"Accept": "application/json, text/event-stream"}
        if key:
            h["Authorization"] = "Bearer " + key
        return door.c.post(path, headers=h, json={"jsonrpc": "2.0", "id": 1, "method": method})
    for path in ("/mcp/owner", "/mcp/owner/"):
        for key in (BOSS, TOKEN, None):
            r = post(path, key)
            assert r.status_code == 404 and "switched off" in r.json()["message"], (path, r.text)
    door.on()
    for path in ("/mcp/owner", "/mcp/owner/"):
        r = post(path, BOSS)
        assert r.status_code == 200, (path, r.text)
        assert "owner_brief" in {t["name"] for t in r.json()["result"]["tools"]}
        assert post(path, TOKEN).status_code == 401 and post(path, None).status_code == 401
        assert post(path, OPERATOR).status_code == 403
    r = door.c.get("/mcp/owner", headers={"Authorization": "Bearer " + TOKEN})
    assert r.status_code == 401                          # every method, not only POST
    # a name that only starts like it is the base path's business, as before
    assert post("/mcp/ownerx", TOKEN).status_code != 401 or "foundry-mcp owner" not in post(
        "/mcp/ownerx", TOKEN).text


def test_without_foundry_mcp_the_address_is_not_there(tmp_path):
    app = _app(tmp_path, agg="false")
    peer = Peer(app)
    with TestClient(peer) as c:
        d = Door(c, peer, app).on()
        assert d.rpc("tools/list").status_code in (404, 405)
        s, h = d.login()
        v = s.get("/control/api/chat/owner").json()
        assert v["enabled"] and not v["foundry_mcp_on"] and not v["mounted"]


# ------------------------------------------------------------------ who may come in

def test_an_admins_own_key_from_the_home_network_comes_in(door):
    door.on()
    r = door.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "t", "version": "1"}})
    assert r.status_code == 200, r.text
    assert "owner_brief" in r.json()["result"]["instructions"]
    assert "owner_brief" in door.tools()
    assert "owner_brief" in door.tools(BOSS2)            # the admin scope alone is enough
    for addr in ("127.0.0.1", "10.1.2.3", "::1", "::ffff:192.168.0.9", "fd00::5"):
        door.peer.addr = addr
        assert door.rpc("tools/list").status_code == 200, addr


@pytest.mark.parametrize("key,status,word", [
    (None, 401, "send an admin's own Foundry client key"),
    ("not-a-key-at-all-123456", 401, "not a client key"),
    (TOKEN, 401, "shared Foundry-MCP token does not open"),
    (OPERATOR, 403, "no admin scope"),
    (KILO, 403, "no admin scope"),
    (LIMITED, 403, "limited to projects or personas"),
    (PERSONAS, 403, "limited to projects or personas"),
])
def test_every_other_caller_is_refused(door, key, status, word):
    door.on()
    for method, params in (("tools/list", None),
                           ("tools/call", {"name": "owner_memory_add",
                                           "arguments": {"kind": "never", "text": "x"}})):
        r = door.rpc(method, params, key=key)
        assert r.status_code == status and word in r.json()["message"], r.text
        assert ("www-authenticate" in r.headers) == (status == 401)
    assert door.stored() == [] and door.audit() == []
    assert not door.eng.db.query("SELECT 1 FROM chat_confirms")


def test_the_shared_token_in_its_own_header_does_not_open_it(door):
    door.on()
    r = door.rpc("tools/list", key=None, headers={"X-API-KEY": TOKEN})
    assert r.status_code == 401
    # the same token does open Foundry-MCP's own address, as before
    r = door.c.post("/mcp/", headers={"Accept": "application/json, text/event-stream",
                                      "X-API-KEY": TOKEN},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200
    assert "owner_brief" not in {t["name"] for t in r.json()["result"]["tools"]}


@pytest.mark.parametrize("addr", ["8.8.8.8", "100.64.0.1", "2001:db8::1", "testclient", "", None])
def test_only_the_home_network(door, addr):
    door.on()
    door.peer.addr = addr
    r = door.rpc("tools/list")
    assert r.status_code == 403 and "home network only" in r.json()["message"], r.text
    r = door.rpc("tools/call", {"name": "get_overview", "arguments": {}})
    assert r.status_code == 403
    assert door.audit() == []


def test_the_routers_own_inside_callers_are_not_an_admins_key(door):
    from foundry_router.client_auth import (INTERNAL_ACTOR_HEADER, INTERNAL_ADMIN_HEADER,
                                            INTERNAL_ADMIN_TOKEN, INTERNAL_HEADER, INTERNAL_TOKEN)
    door.on()
    for h in ({INTERNAL_ADMIN_HEADER: INTERNAL_ADMIN_TOKEN},
              {INTERNAL_ADMIN_HEADER: INTERNAL_ADMIN_TOKEN, INTERNAL_ACTOR_HEADER: "boss"},
              {INTERNAL_HEADER: INTERNAL_TOKEN}):
        r = door.rpc("tools/list", key=None, headers=h)
        assert r.status_code == 403 and "not an admin's own client key" in r.json()["message"]


def test_a_users_key_and_a_refused_key_stay_out(door, monkeypatch):
    from foundry_router import owners
    door.on()
    monkeypatch.setattr(owners, "key_owner_user", lambda svc, name: {"name": "son", "role": "user",
                                                                     "enabled": True})
    r = door.rpc("tools/list")
    assert r.status_code == 403 and "a user's key is never an admin's" in r.json()["message"]
    monkeypatch.setattr(owners, "key_owner_user", lambda svc, name: None)
    monkeypatch.setattr(owners, "key_refused", lambda svc, name, on=None: "its owner is switched off")
    r = door.rpc("tools/list")
    assert r.status_code == 403 and "switched off" in r.json()["message"]

    def boom(svc, name):
        raise RuntimeError("no table")
    monkeypatch.setattr(owners, "key_owner_user", boom)          # what cannot be checked refuses
    assert door.rpc("tools/list").status_code == 403


def test_the_switch_and_the_key_are_read_at_every_call(door):
    door.on()
    assert door.call("get_overview")["ok"]
    door.svc.config_store.save(lambda raw: [c.update(enabled=False) for c in raw["clients"]
                                            if c["name"] == "boss"])
    assert door.rpc("tools/call", {"name": "get_overview", "arguments": {}}).status_code == 401
    assert door.call("get_overview", key=BOSS2)["ok"]
    door.svc.config_store.save(lambda raw: [c.update(scopes=["operator"]) for c in raw["clients"]
                                            if c["name"] == "boss2"])
    assert door.rpc("tools/list", key=BOSS2).status_code == 403
    door.svc.config_store.save(lambda raw: raw["owner_tools"].update(enabled=False))
    assert door.rpc("tools/list", key=BOSS2).status_code == 404


# ------------------------------------------------------------------ what is offered

def test_the_catalog_without_full_admin_and_with_each_tools_class(door):
    door.on()
    tools = door.tools()
    eng = door.eng
    assert set(tools) == set(eng.tools) - {"ask_operator", "admin_call"} - set(OD.GOAL_TOOLS)   # goals: off
    assert {"owner_brief", "owner_inbox", "owner_memory", "owner_memory_add", "owner_memory_edit",
            "owner_card"} <= set(tools)
    for name, t in tools.items():
        cls = eng.tools[name].cls
        assert t["description"].startswith(f"[{cls}"), name
        assert t["inputSchema"]["type"] == "object"
        assert set(t["inputSchema"]["required"]) <= set(t["inputSchema"]["properties"]), name
        assert t["annotations"]["readOnlyHint"] is (cls in ("read", "preview")), name
        if cls not in ("read", "draft", "preview"):
            assert "waits for the owner's OK on the router's page" in t["description"], name
    door.on(direct_classes=["memory"])
    assert "runs at once" in door.tools()["owner_memory_add"]["description"]
    assert "waits for the owner's OK" in door.tools()["deploy_settings"]["description"]


def test_tools_that_are_not_offered_cannot_be_called(door):
    door.on(direct_classes=["admin", "router_config", "memory"])     # a hand edit of the file
    for name in ("admin_call", "ask_operator", "no_such_tool"):
        out = door.call(name, method="POST", path="/admin/api/users", text="x")
        assert not out["ok"] and out["code"] == "unknown_tool"
    assert [a[0] for a in door.audit()] == ["refused"] * 3


def test_the_chat_on_the_page_does_not_get_the_doors_own_tools(door):
    eng = door.eng
    assert eng.door_only == {"owner_brief", "owner_inbox", "owner_memory", "owner_memory_add",
                             "owner_memory_edit", "owner_card", *OD.GOAL_TOOLS}
    assert not {t["name"] for t in eng.catalog()} & eng.door_only
    assert "owner_" not in eng._catalog_text
    s, h = door.login()
    t = s.post("/control/api/chat/threads", headers=h, json={}).json()["thread_id"]
    eng._model_fn = FakeModel(reply("", [call("owner_memory_add", kind="never", text="x"),
                                         call("owner_memory", "c2")]), reply("ok"))
    out = s.post(f"/control/api/chat/threads/{t}/turns", headers=h, json={"text": "go"}).json()
    assert [r["reason"] for r in out["refused"]] == ["unknown tool 'owner_memory_add'",
                                                     "unknown tool 'owner_memory'"]
    assert not out["results"] and out["confirm"] is None and door.stored() == []


# ------------------------------------------------------------------ reads at once, changes wait

def test_a_read_runs_at_once_and_is_in_the_audit_under_the_keys_name(door):
    door.on()
    out = door.call("get_overview")
    assert out["ok"] and "projects" in out["result"]
    out = door.call("list_personas")                         # a whole-router read
    assert out["ok"], out
    assert [(s, a) for s, a, _ in door.audit()] == [("read", "boss"), ("read", "boss")]
    assert not door.eng.db.query("SELECT 1 FROM chat_confirms")


def test_a_change_waits_as_a_card_and_the_reply_says_where(door):
    door.on()
    out = door.call("owner_memory_add", kind="never", text="Never push without asking.")
    assert out["ok"] and out["waiting"] is True and out["class"] == "memory"
    assert out["confirm_at"] == "http://testserver/ui/automation#owner"
    assert out["card"] in out["say"] and out["confirm_at"] in out["say"]
    assert "Nothing has changed yet" in out["say"]
    assert door.stored() == []
    row = door.eng.db.query_one("SELECT * FROM chat_confirms WHERE confirm_id=?", (out["card"],))
    assert (row["thread_id"], row["actor"], row["status"]) == (OWNER_DOOR, "boss", "pending")
    assert door.audit()[0][0] == "proposed" and door.audit()[0][1] == "boss"
    got = door.call("owner_card", card_id=out["card"])["result"]
    assert got["status"] == "pending" and got["calls"][0]["tool"] == "owner_memory_add"


def test_the_card_is_confirmed_on_the_page_by_an_admin_and_runs_once(door):
    door.on()
    card = door.call("owner_memory_add", kind="approval", text="Push tagged releases.")["card"]
    s, h = door.login(BOSS2)                                 # another admin than the key that asked
    v = s.get("/control/api/chat/owner").json()
    assert [c["confirm_id"] for c in v["cards"] if c["status"] == "pending"] == [card]
    assert v["cards"][0]["asked_by"] == "boss"
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed" and r.json()["results"][0]["ok"]
    assert r.headers["cache-control"] == "no-store"
    assert door.stored() == [("approval", "Push tagged releases.", True)]
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 409 and "already confirmed" in r.json()["error"]
    assert len(door.stored()) == 1
    got = door.call("owner_card", card_id=card)["result"]
    assert got["status"] == "confirmed" and got["decided_by"] == "boss2" and got["results"][0]["ok"]
    assert [a[0] for a in door.audit()][:3] == ["read", "confirmed", "applied"]
    assert door.call("owner_inbox")["result"]["counts"].get("card") is None


def test_a_declined_card_runs_nothing(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    s, h = door.login()
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "decline"})
    assert r.status_code == 200 and r.json()["status"] == "declined"
    assert door.stored() == []
    assert door.call("owner_card", card_id=card)["result"]["status"] == "declined"
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 409


def test_the_call_is_checked_again_when_the_card_is_confirmed(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="Only once.")["card"]
    OD.memory_add(door.eng.db, "never", "Only once.", "somebody", door.eng.clock())
    s, h = door.login()
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    res = r.json()["results"][0]
    assert not res["ok"] and "already" in res["error"]
    assert len(door.stored()) == 1


def test_a_card_whose_time_ran_out_cannot_be_confirmed(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    door.eng.db.execute("UPDATE chat_confirms SET expires_ts=? WHERE confirm_id=?",
                        (door.eng.clock() - 1, card))
    assert door.call("owner_card", card_id=card)["result"]["status"] == "expired"
    s, h = door.login()
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 409 and door.stored() == []
    assert door.call("owner_inbox")["result"]["waiting"] == 0


@pytest.mark.parametrize("key,status", [(OPERATOR, 403), (LIMITED, 403), (PERSONAS, 200)])
def test_who_may_decide_a_card_of_the_door(door, key, status):
    """An operator, or an admin key limited to projects, decides nothing here. (A key limited to
    personas is an admin on the page as before: personas limit model calls, not the page.)"""
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    s, h = door.login(key)
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == status, r.text
    assert (door.stored() != []) == (status == 200)
    for path, body in (("/control/api/chat/owner/settings", None), ):
        r = s.put(path, headers=h, json={"enabled": False})
        assert r.status_code == status
    r = s.post("/control/api/chat/owner/memory", headers=h, json={"kind": "never", "text": "y"})
    assert r.status_code == status
    r = s.post("/control/api/chat/owner/memory", headers=h, json={"import": "never: z"})
    assert r.status_code == status


def test_deciding_needs_the_session_and_its_csrf_token(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    anon = TestClient(door.peer)
    assert anon.post(f"/control/api/chat/owner/cards/{card}", json={}).status_code == 401
    assert anon.get("/control/api/chat/owner").status_code == 401
    # a client key alone is no session: the page's routes take the cookie only
    r = anon.post(f"/control/api/chat/owner/cards/{card}", json={"decision": "confirm"},
                  headers={"Authorization": "Bearer " + BOSS})
    assert r.status_code == 401
    s, h = door.login()
    assert s.post(f"/control/api/chat/owner/cards/{card}", json={"decision": "confirm"}).status_code == 403
    r = s.post(f"/control/api/chat/owner/cards/{card}", json={"decision": "confirm"},
               headers={**h, "origin": "http://evil.example"})
    assert r.status_code == 403 and door.stored() == []


def test_no_chat_can_decide_a_card_of_the_door_and_the_door_no_chats_card(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    s, h = door.login(BOSS)                                 # the same key that asked: same actor
    r = s.post(f"/control/api/chat/confirms/{card}", headers=h,
               json={"decision": "confirm", "picked": ["c1"]})
    assert r.status_code == 404 and door.stored() == []
    t = s.post("/control/api/chat/threads", headers=h, json={}).json()["thread_id"]
    door.eng._model_fn = FakeModel(reply("", [call("set_cutoffs", claude=50)]), reply("card"))
    out = s.post(f"/control/api/chat/threads/{t}/turns", headers=h, json={"text": "go"}).json()
    chat_card = out["confirm"]["confirm_id"]
    r = s.post(f"/control/api/chat/owner/cards/{chat_card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 404
    assert door.eng.db.query_one("SELECT status FROM chat_confirms WHERE confirm_id=?",
                                 (chat_card,))["status"] == "pending"
    assert door.call("owner_card", card_id=chat_card)["code"] == "not_found"
    assert s.get(f"/control/api/chat/audit?thread={OWNER_DOOR}").status_code == 404


# ------------------------------------------------------------------ classes that run at once

def test_a_listed_class_runs_at_once_and_the_others_still_wait(door):
    door.on(direct_classes=["memory"])
    out = door.call("owner_memory_add", kind="decision", text="Owner model: Sonnet, GPT, local.")
    assert out["ok"] and "waiting" not in out and out["changed"]
    assert door.stored() == [("decision", "Owner model: Sonnet, GPT, local.", True)]
    assert door.audit()[0][:2] == ("applied", "boss")
    out = door.call("set_cutoffs", claude=50)
    assert out["waiting"] and out["class"] == "cutoffs"


def test_admin_and_router_settings_are_never_direct(door):
    door.on(direct_classes=["admin", "router_config", "memory", "no-such-class"])
    assert OD.direct_classes(door.svc) == ["memory"]
    out = door.call("set_router_config", changes={"semantic_cache.enabled": False})
    assert out["ok"] and out["waiting"] and out["class"] == "router_config"
    for bad in (["admin"], ["router_config"], ["nope"], "memory", [1]):
        with pytest.raises(ChatError):
            OD.clean_direct(bad)
    assert OD.clean_direct(["tracks", "memory", "memory"]) == ["tracks", "memory"]


def test_what_only_full_admin_reaches_is_refused_not_carded(door):
    door.on(direct_classes=["memory"])
    ran = []

    @door.eng._add("x_admin_only", "A tool only Full admin may call.", "memory",
                   {"text": {"type": "string"}}, admin_only=lambda a: True)
    async def x_admin_only(ctx, a):
        ran.append(a)
        return {"result": "ran"}
    out = door.call("x_admin_only", text="x")                # its class runs at once here
    assert not out["ok"] and out["code"] == "full_admin_only"
    assert out["error"].endswith("http://testserver/ui/automation#owner")
    # the chat's own rules refuse these two before that (v0.181.360)
    out = door.call("set_router_config", changes={"mcp_aggregator.enabled": False})
    assert not out["ok"] and out["code"] == "refused" and "Full admin" in out["error"]
    out = door.call("set_router_config", changes={"media.public_base_url": "{{typed:Address}}"})
    assert not out["ok"] and out["code"] == "refused"
    assert not ran and not door.eng.db.query("SELECT 1 FROM chat_confirms")
    assert [a[0] for a in door.audit()] == ["refused"] * 3
    assert door.svc.config_store.config.mcp_aggregator.enabled is True


def test_a_bad_call_is_refused_by_the_chats_own_check(door):
    door.on(direct_classes=["memory"])
    for args, word in (({"kind": "sometimes", "text": "x"}, "kind"),
                       ({"kind": "never"}, "text"),
                       ({"kind": "never", "text": "x" * 501}, "text")):
        out = door.call("owner_memory_add", **args)
        assert not out["ok"] and out["code"] == "refused" and word in out["error"], out
    out = door.call("answer_decision", project="nope", task_id="T", decision_id="d", option="a")
    assert not out["ok"] and "not one you may act on" in out["error"]
    assert door.stored() == []


# ------------------------------------------------------------------ the link in the reply

def test_the_link_is_the_address_the_caller_used_or_the_bare_path(door):
    door.on()
    out = door.rpc("tools/call", {"name": "owner_memory_add",
                                  "arguments": {"kind": "never", "text": "a"}},
                   headers={"Host": "router.example.com:11435"})
    say = json.loads(out.json()["result"]["content"][0]["text"])
    assert say["confirm_at"] == "http://router.example.com:11435/ui/automation#owner"
    assert OD.base_of({"scheme": "https"}, {"host": "[fd00::5]:8443"}) == "https://[fd00::5]:8443"
    for host in ("evil.example/x?y", "a b", "<script>", "x" * 300, ""):
        assert OD.base_of({"scheme": "http"}, {"host": host}) == ""
    assert OD._link({"base": ""}) == "/ui/automation#owner"


# ------------------------------------------------------------------ the owner's memory

def test_memory_entries_are_added_changed_and_switched_off_never_deleted(door):
    db, now = door.eng.db, door.eng.clock()
    a = OD.memory_add(db, "Preference", "  Plain,   short sentences. ", "victor", now)
    assert (a["kind"], a["text"], a["on"]) == ("preference", "Plain, short sentences.", True)
    with pytest.raises(ChatError) as e:
        OD.memory_add(db, "preference", "Plain, short sentences.", "victor", now)
    assert e.value.status == 409
    b = OD.memory_add(db, "never", "Never restart the live stack.", "victor", now)
    OD.memory_edit(db, a["id"], "boss", now + 5, text="Plain sentences.", kind="decision")
    OD.memory_edit(db, b["id"], "boss", now + 6, on=False)
    assert door.stored() == [("never", "Never restart the live stack.", False),
                             ("decision", "Plain sentences.", True)]
    assert [m["text"] for m in OD.memory(db)] == ["Plain sentences."]
    assert OD.memory_view(db) == {"decision": {"label": OD.KIND_LABEL["decision"],
                                               "entries": [{"id": a["id"], "text": "Plain sentences."}]}}
    with pytest.raises(ChatError):
        OD.memory_edit(db, 999, "boss", now)
    with pytest.raises(ChatError):
        OD.memory_edit(db, a["id"], "boss", now, kind="sometimes")
    with pytest.raises(ChatError):
        OD.memory_edit(db, a["id"], "boss", now, text="   ")


def test_the_import_box_takes_all_lines_or_none(door):
    db, now = door.eng.db, door.eng.clock()
    text = ("# how I work\n\npreference: Plain, short sentences.\r\n"
            "APPROVAL:   Push each tagged release without asking.\n"
            "never: Never restart the live stack: sprints run.\n"
            "decision: 2026-12-22: Sonnet, GPT, local.\n   # indented comment\n")
    assert OD.memory_import(db, text, "victor", now) == {"added": 4, "already_there": 0}
    assert door.stored() == [
        ("preference", "Plain, short sentences.", True),
        ("approval", "Push each tagged release without asking.", True),
        ("never", "Never restart the live stack: sprints run.", True),
        ("decision", "2026-12-22: Sonnet, GPT, local.", True)]
    assert OD.memory_import(db, text + "never: One more.\nnever: One more.\n", "victor", now) == {
        "added": 1, "already_there": 5}
    bad = "never: fine\nsometimes: no such kind\nno colon here\nnever:\nnever: " + "x" * 501
    with pytest.raises(ChatError) as e:
        OD.memory_import(db, bad, "victor", now)
    msg = str(e.value)
    assert "nothing was imported" in msg and "never: fine" not in msg
    for n in (2, 3, 4, 5):
        assert f"line {n}:" in msg
    assert "line 1:" not in msg and len(door.stored()) == 5
    for empty in ("", "# only a comment\n\n", None, 5):
        with pytest.raises(ChatError):
            OD.memory_import(db, empty, "victor", now)
    with pytest.raises(ChatError):
        OD.memory_import(db, "never: x\n" * 20000, "victor", now)


def test_the_memory_has_a_ceiling(door, monkeypatch):
    db, now = door.eng.db, door.eng.clock()
    monkeypatch.setattr(OD, "ENTRIES_MAX", 3)
    OD.memory_import(db, "never: a\nnever: b", "v", now)
    with pytest.raises(ChatError):
        OD.memory_import(db, "never: c\nnever: d", "v", now)
    assert len(door.stored()) == 2                           # all or none
    c = OD.memory_add(db, "never", "c", "v", now)
    with pytest.raises(ChatError):
        OD.memory_add(db, "never", "d", "v", now)
    OD.memory_edit(db, c["id"], "v", now, on=False)
    d = OD.memory_add(db, "never", "d", "v", now)
    with pytest.raises(ChatError):
        OD.memory_edit(db, c["id"], "v", now, on=True)
    OD.memory_edit(db, d["id"], "v", now, text="d2")         # a full memory can still be edited


def test_the_memory_on_the_page(door):
    s, h = door.login(BOSS)
    r = s.post("/control/api/chat/owner/memory", headers=h, json={"kind": "never", "text": "No."})
    assert r.status_code == 200 and r.json()["entry"]["by"] == "boss"
    eid = r.json()["entry"]["id"]
    r = s.post("/control/api/chat/owner/memory", headers=h,
               json={"import": "approval: Yes.\nnever: No."})
    assert r.status_code == 200 and (r.json()["added"], r.json()["already_there"]) == (1, 1)
    r = s.post("/control/api/chat/owner/memory", headers=h, json={"import": "nonsense"})
    assert r.status_code == 400 and "line 1" in r.json()["error"]
    r = s.post(f"/control/api/chat/owner/memory/{eid}", headers=h, json={"on": False})
    assert r.status_code == 200 and r.json()["entry"]["on"] is False
    assert s.post(f"/control/api/chat/owner/memory/{eid}", headers=h,
                  json={"on": "no"}).status_code == 400
    assert s.post("/control/api/chat/owner/memory/999", headers=h, json={"on": True}).status_code == 404
    v = s.get("/control/api/chat/owner").json()
    assert [(m["kind"], m["on"]) for m in v["memory"]] == [("approval", True), ("never", False)]
    assert v["limits"] == {"text": 500, "entries": 300} and list(v["kinds"]) == list(OD.KINDS)
    kinds = [a[2] for a in door.audit() if a[0] == "owner_memory"]
    assert len(kinds) == 3 and all(a[1] == "boss" for a in door.audit())
    # the door reads what the page stored
    door.on()
    assert door.call("owner_memory")["result"]["entries"] == [
        m for m in OD.memory(door.eng.db)]
    assert len(door.call("owner_memory", all=True)["result"]["entries"]) == 2


# ------------------------------------------------------------------ the inbox and the brief

def test_the_inbox_lists_what_waits_and_which_tool_answers_it(door):
    door.on()
    assert door.call("owner_inbox")["result"] == {"waiting": 0, "counts": {}, "items": [],
                                                  "lead_answered_itself_7d": 0}
    ingest(door.c, task_obs(state="IMPLEMENTING", decisions=[
        {"decision_id": "d1", "kind": "tooling_limit", "status": "open",
         "question": "Lead budget hit. Park or extend?", "options": ["park", "extend"],
         "recommended": "park"},
        {"decision_id": "d0", "kind": "x", "status": "answered", "question": "old"}]),
        question(), headers=COORD)
    card = door.call("set_cutoffs", claude=50)["card"]
    box = door.call("owner_inbox")["result"]
    by = {x["kind"]: x for x in box["items"]}
    assert box["counts"] == {"decision": 1, "question": 1, "card": 1} and box["waiting"] == 3
    assert (by["decision"]["id"], by["decision"]["answer_with"]) == ("d1", "answer_decision")
    assert by["decision"]["options"] == ["park", "extend"] and by["decision"]["recommended"] == "park"
    assert (by["decision"]["project"], by["decision"]["task"]) == ("proj", "T-1")
    assert by["question"]["text"] == "Which frame size?" and by["question"]["answer_with"] == "answer_question"
    assert by["card"]["id"] == card and "page" in by["card"]["text"]
    # answered at another door: gone here at the next read
    ingest(door.c, question(resolved=True), headers=COORD)
    s, h = door.login()
    s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "decline"})
    assert door.call("owner_inbox")["result"]["counts"] == {"decision": 1}


def test_the_inbox_folds_alerts_and_lists_sprints_stopped_on_a_person(door):
    door.on()
    ingest(door.c, task_obs(state="BLOCKED", blocker="Studio is not signed in",
                            situation={"who": "human", "label": "Needs you", "detail": "sign in"}),
           {"type": "task", "project_id": "proj", "task_id": "T-2", "state": "IMPLEMENTING",
            "session_id": "ses_2", "run_id": "T-2-a1", "attempt": 1, "phase": "implement",
            "situation": {"who": "lead", "label": "The Lead repairs it"}},
           {"type": "task", "project_id": "proj", "task_id": "T-3", "state": "COMPLETE",
            "session_id": "ses_3", "run_id": "T-3-a1", "attempt": 1, "phase": "done"},
           headers=COORD)
    box = door.call("owner_inbox")["result"]
    stopped = [x for x in box["items"] if x["kind"] == "stopped"]
    assert [(x["task"], x["answer_with"]) for x in stopped] == [("T-1", "task_action")]
    assert stopped[0]["text"] == "Needs you: Studio is not signed in"
    # its own blocker alert is folded into it; a notice (completion) is nothing to do
    alerts = door.svc.control.alerts([], "open", 20)
    assert {a["kind"] for a in alerts} >= {"completion"}
    assert not [x for x in box["items"] if x["kind"] == "alert" and x.get("task") in ("T-1", "T-3")]
    # an alert of the whole router stays, and says where it is answered
    door.svc.control.db.execute(
        "INSERT INTO cc_alerts (alert_id, dedupe_key, kind, severity, project_id, task_id, title, "
        "detail, status, created_ts, updated_ts) VALUES ('al-1','k-1','stack_down','critical','',"
        "'','The stack is down','kilo','new',1,1)")
    box = door.call("owner_inbox")["result"]
    al = [x for x in box["items"] if x["kind"] == "alert"]
    assert [(x["id"], x["severity"], x["text"]) for x in al] == [
        ("al-1", "critical", "The stack is down: kilo")]
    assert al[0]["answer_with"] == OD.ON_THE_PAGE
    door.svc.control.db.execute("UPDATE cc_alerts SET status='acknowledged' WHERE alert_id='al-1'")
    assert not [x for x in door.call("owner_inbox")["result"]["items"] if x["kind"] == "alert"]


def test_the_brief_is_the_memory_the_inbox_and_the_projects(door):
    door.on(direct_classes=["tracks"])
    OD.memory_import(door.eng.db, "never: No.\napproval: Yes.", "victor", door.eng.clock())
    ingest(door.c, task_obs(state="IMPLEMENTING"), headers=COORD)
    b = door.call("owner_brief")["result"]
    assert list(b["memory"]) == ["approval", "never"]
    assert b["memory"]["never"]["entries"][0]["text"] == "No."
    assert b["inbox"]["waiting"] == 0 and "projects" in b["projects"]
    assert b["how_changes_go"]["at_once"] == ["read", "draft", "preview", "ask", "tracks"]
    assert "tracks" not in b["how_changes_go"]["wait_for_the_owner_on_the_page"]
    assert "admin" in b["how_changes_go"]["wait_for_the_owner_on_the_page"]


# ------------------------------------------------------------------ the settings on the page

def test_the_settings_are_saved_by_an_admin_and_logged(door):
    s, h = door.login()
    v = s.get("/control/api/chat/owner").json()
    assert v["enabled"] is False and v["direct_classes"] == [] and v["admin"] is True
    assert v["path"] == "/mcp/owner" and v["foundry_mcp_on"] and v["mounted"] and not v["users_on"]
    assert v["tools"] == len(door.eng.tools) - 2 - len(OD.GOAL_TOOLS)       # the goal tools: off
    assert v["left_out"] == ["ask_operator", "admin_call"]
    assert {c["id"] for c in v["classes"] if not c["may_be_direct"]} == {"admin", "router_config"}
    r = s.put("/control/api/chat/owner/settings", headers=h,
              json={"enabled": True, "direct_classes": ["memory", "decision"]})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] and r.json()["direct_classes"] == ["decision", "memory"]
    assert door.svc.config_store.raw["owner_tools"] == {"enabled": True,
                                                        "direct_classes": ["decision", "memory"]}
    assert door.rpc("tools/list").status_code == 200         # live, no restart
    r = s.put("/control/api/chat/owner/settings", headers=h, json={"direct_classes": []})
    assert r.json()["enabled"] is True and r.json()["direct_classes"] == []
    for bad in ({"enabled": "yes"}, {"direct_classes": ["admin"]}, {"direct_classes": "memory"},
                {"direct_classes": ["router_config"]}, {"direct_classes": ["nope"]}):
        r = s.put("/control/api/chat/owner/settings", headers=h, json=bad)
        assert r.status_code == 400, bad
    assert door.svc.config_store.raw["owner_tools"] == {"enabled": True, "direct_classes": []}
    said = [a[2] for a in door.audit() if a[0] == "owner_door"]
    assert said == ["Owner door runs at once: nothing",
                    "Owner door switched on; runs at once: decision, memory"]
    events = [e["message"] for e in door.svc.db.query(
        "SELECT message FROM event_log WHERE source='chat' ORDER BY id")]
    assert any("Owner door switched on" in m and m.rstrip(". ").endswith("by boss2") for m in events), events
    assert s.get("/control/api/chat/owner/audit").json()["audit"][0]["status"] == "owner_door"


def test_a_sign_in_limited_to_projects_sees_none_of_it(door):
    s, h = door.login(LIMITED)
    assert s.get("/control/api/chat/owner").status_code == 403
    assert s.get("/control/api/chat/owner/audit").status_code == 403
    op, oh = door.login(OPERATOR)                            # an operator may look, not change
    v = op.get("/control/api/chat/owner")
    assert v.status_code == 200 and v.json()["admin"] is False


# ------------------------------------------------------------------ the page and the persona

def test_the_page_has_the_owner_drawer_and_opens_it_from_the_link():
    import pathlib
    page = (pathlib.Path(OD.__file__).parent / "ui" / "static" / "automation.html").read_text(
        encoding="utf-8")
    for piece in ('data-act="ch-owner"', "async function openOwnerDoor(keep)", 'h === "owner"',
                  'api("chat/owner/settings", {method: "PUT", body})', "data-save-owner",
                  "data-od-import", "data-od-do", 'id="od-on"', "data-od-cls",
                  # a card that arrives while the drawer is open, and a drawer closed meanwhile
                  'id="od-new" hidden', "data-od-refresh", "note.hidden = ids === S.odDrawn",
                  "if (keep && d.hidden) return;", "await openOwnerDoor(true)", "S.odNone",
                  "${v.gateway ? `"):
        assert piece in page, piece
    assert OD.PAGE == "/ui/automation#owner"


def test_the_owner_persona_is_seeded_once_and_switched_off(door):
    db = door.svc.db
    p = db.query_one("SELECT * FROM personas WHERE virtual_name='Foundry-Owner'")
    assert p["enabled"] == 0 and p["profile"] == "foundry-default:owner@1"
    assert json.loads(p["pinned_models"]) == ["claude-sonnet-5-5", "gpt-6.1-sol"]
    assert json.loads(p["model_allowlist"]) == [] and p["fallback_policy"] is None
    assert p["routing"] is None and p["execution_mode"] == "direct"
    assert "Foundry-Owner" not in {x["virtual_name"] for x in door.svc.personas.list(enabled_only=True)}
    db.execute("UPDATE personas SET description='mine', enabled=1 WHERE virtual_name='Foundry-Owner'")
    db._seed_owner()
    assert db.query_one("SELECT description FROM personas WHERE virtual_name='Foundry-Owner'")[
        "description"] == "mine"
    db.execute("DELETE FROM personas WHERE virtual_name='Foundry-Owner'")
    db._seed_owner()                                         # deleted by the operator: stays gone
    assert db.query_one("SELECT 1 AS x FROM personas WHERE virtual_name='Foundry-Owner'") is None


# ------------------------------------------------------------------ what the second review found

def test_the_doors_settings_are_not_the_chats_to_write(door):
    """An operator's chat could switch the door on and tick kinds through set_router_config.
    Without Full admin no chat writes owner_tools, and the door has no Full admin."""
    from foundry_router.chat_router_tools import config_reason
    for path, value in (("owner_tools.enabled", True), ("owner_tools.direct_classes", ["sprint"]),
                        ("owner_tools", {"enabled": True})):
        assert config_reason(path, value) == "a setting only an admin changes"
    assert config_reason("operator_chat.max_tool_calls", 20) == ""           # an ordinary one
    s, h = door.login(OPERATOR)
    t = s.post("/control/api/chat/threads", headers=h, json={}).json()["thread_id"]
    door.eng._model_fn = FakeModel(reply("", [call("set_router_config", changes={
        "owner_tools.enabled": True, "owner_tools.direct_classes": ["deploy", "sprint"]})]),
        reply("no"))
    out = s.post(f"/control/api/chat/threads/{t}/turns", headers=h, json={"text": "go"}).json()
    assert out["confirm"] is None and not out["results"]
    assert "Full admin" in out["refused"][0]["reason"], out["refused"]
    assert OD.enabled(door.svc) is False
    door.on()
    out = door.call("set_router_config", changes={"owner_tools.direct_classes": ["sprint"]})
    assert not out["ok"] and out["code"] == "refused" and "Full admin" in out["error"]
    assert OD.direct_classes(door.svc) == []
    assert not door.eng.db.query("SELECT 1 FROM chat_confirms")
    # and a change of it applies at the next request, so no restart is asked for
    from foundry_router.configops import _LIVE
    assert "owner_tools" in _LIVE


@pytest.mark.parametrize("header,value", [("X-Forwarded-For", "192.168.1.5"), ("Via", "1.1 tunnel"),
                                          ("Forwarded", "for=192.168.1.5"), ("X-Real-IP", HOME),
                                          ("X-Forwarded-Host", "router.example.com")])
def test_a_request_through_a_proxy_that_is_not_trusted_is_refused(door, header, value):
    """A tunnel on the router's own machine calls from loopback: its headers give it away."""
    door.on()
    door.peer.addr = "127.0.0.1"
    assert door.rpc("tools/list").status_code == 200
    r = door.rpc("tools/list", headers={header: value})
    assert r.status_code == 403 and "trusted proxies" in r.json()["message"], r.text
    assert door.audit() == []


def test_through_a_trusted_proxy_the_address_it_reports_counts(door):
    door.on()
    door.svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(
        trusted_proxies=[HOME]))
    assert door.rpc("tools/list", headers={"X-Forwarded-For": "192.168.1.77"}).status_code == 200
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 403 and "home network" in r.json()["message"]
    # the proxy does not say for whom (loopback is its own word): nobody is let in on its address
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "127.0.0.1"})
    assert r.status_code == 403 and "home network" in r.json()["message"]
    # a second proxy in front of the trusted one (a tunnel on the home network): the address
    # the trusted proxy reports is that one's, not the caller's
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "8.8.8.8, 192.168.1.50"})
    assert r.status_code == 403 and "trusted proxies" in r.json()["message"], r.text
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "192.168.1.77, 192.168.1.50"})
    assert r.status_code == 403
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "not an address, 192.168.1.50"})
    assert r.status_code == 403
    # two trusted proxies in a row are still one caller
    door.svc.config_store.save(lambda raw: raw["secrets"].update(
        trusted_proxies=[HOME, "192.168.1.21"]))
    assert door.rpc("tools/list", headers={
        "X-Forwarded-For": "192.168.1.77, 192.168.1.21"}).status_code == 200
    # another machine that only sends the header is no trusted proxy
    door.peer.addr = "192.168.1.30"
    r = door.rpc("tools/list", headers={"X-Forwarded-For": "192.168.1.77"})
    assert r.status_code == 403 and "trusted proxies" in r.json()["message"]
    # ... whichever header it is: the router takes these out of what the app sees, and the door
    # reads them as they came
    for h in ("X-Forwarded-Host", "X-Forwarded-Proto"):
        r = door.rpc("tools/list", headers={h: "https" if h.endswith("Proto") else "a.example"})
        assert r.status_code == 403 and "trusted proxies" in r.json()["message"], h
    assert door.rpc("tools/list").status_code == 200


def test_a_lanes_key_and_an_agents_token_are_no_admins_key(door, monkeypatch):
    from foundry_router import client_auth
    door.on()
    for c in ({"client_id": "slot4-lanes", "scopes": ["admin"], "lanes_key": True},
              {"client_id": "agent:helper", "scopes": ["admin"]},
              {"client_id": "boss", "scopes": ["admin"], "full_admin_chat": True}):
        monkeypatch.setattr(client_auth, "identify", lambda cfg, headers, *a, c=c, **k: (c, True))
        r = door.rpc("tools/list", key="x")                      # at the address itself
        assert r.status_code in (401, 403) and "result" not in r.text, (c, r.text)
        # and the door's own rule, whatever stands in front of it
        who, status, why = OD.caller(door.svc, {"authorization": "Bearer x"}, HOME)
        assert who is None and status == 403 and "not an admin's own client key" in why, c
    monkeypatch.setattr(client_auth, "identify", lambda cfg, headers, *a, **k: ({
        "client_id": "boss", "scopes": ["admin"]}, True))
    assert door.rpc("tools/list", key="x").status_code == 200


PW = "correct horse battery"


def _owner_of(door, key, owner):
    """As a config.yaml edited by hand has it (the page refuses to give a user an admin key)."""
    from foundry_router import owners as O

    def put(raw):
        for c in raw["clients"]:
            if c["name"] == key:
                c["owner"] = owner
    door.svc.config_store.save(put)
    O.clear_cache()


def _people(door):
    """Users anna (admin) and ben (user)."""
    hb = {"Authorization": "Bearer " + BOSS}
    c = TestClient(door.peer, base_url="https://testserver")     # no second start of the app
    for name, role in (("anna", "admin"), ("ben", "user")):
        r = c.post("/admin/api/users", json={"name": name, "role": role, "password": PW}, headers=hb)
        assert r.status_code == 200, r.text
    r = c.post("/admin/api/owners", headers=hb, json={"kind": "client", "name": "boss2",
                                                      "owner": "ben"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "admin_key"


@pytest.mark.parametrize("users_on", [False, True])
def test_whose_key_it_is_with_users_off_and_on(door, users_on):
    """The real owner lookup, not a stand-in: a user's key never opens the door, an admin's
    does, and a key nobody was given is the first admin's. The same with users on and off."""
    from foundry_router import owners as O
    door.on()
    _people(door)
    _owner_of(door, "boss2", "ben")
    if users_on:
        door.svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    assert bool(door.svc.config_store.config.users_auth.enabled) is users_on
    assert door.rpc("tools/list", key=BOSS).status_code == 200           # nobody's: the first admin's
    r = door.rpc("tools/list", key=BOSS2)
    assert r.status_code == 403 and "user" in r.json()["message"], r.text
    out = door.rpc("tools/call", {"name": "owner_memory_add", "arguments": {
        "kind": "never", "text": "x"}}, key=BOSS2)
    assert out.status_code == 403 and door.stored() == [] and door.audit() == []
    _owner_of(door, "boss2", "anna")
    assert door.rpc("tools/list", key=BOSS2).status_code == 200          # an admin's own key
    door.svc.db.execute("UPDATE users SET enabled=0 WHERE name='anna'")
    O.clear_cache()
    r = door.rpc("tools/list", key=BOSS2)
    assert r.status_code in (401, 403), r.text                           # her key goes with her
    # the other callers stay out in both states
    assert door.rpc("tools/list", key=TOKEN).status_code == 401
    assert door.rpc("tools/list", key=OPERATOR).status_code == 403
    door.peer.addr = "8.8.8.8"
    assert door.rpc("tools/list", key=BOSS).status_code in (401, 403)


def test_an_approval_is_answered_on_the_page_not_by_a_tool(door):
    """No chat tool gives an approval: the item must not point at one that pauses or cancels."""
    door.on()
    ingest(door.c, task_obs(state="AWAITING_HUMAN", approval={
        "kinds": ["visual"], "revision": "abcdef0123456789", "stage": "final"}), headers=COORD)
    items = door.call("owner_inbox")["result"]["items"]
    ap = [x for x in items if x["kind"] == "approval"]
    assert len(ap) == 1 and ap[0]["answer_with"] == OD.ON_THE_PAGE
    assert "visual approval" in ap[0]["text"] and ap[0]["task"] == "T-1"
    assert not [x for x in items if x["kind"] == "stopped"]      # said once
    names = {t.name for t in OD.offered(door.eng)}
    for x in items:
        assert x["answer_with"] == OD.ON_THE_PAGE or x["answer_with"] in names


def test_the_inbox_looks_at_the_last_week_of_sprints_as_the_page_does(door):
    door.on()
    ingest(door.c, task_obs(state="BLOCKED", blocker="needs a person"), headers=COORD)
    assert door.call("owner_inbox")["result"]["counts"].get("stopped") == 1
    old = door.svc.control.clock() - (OD.INBOX_HOURS + 1) * 3600
    door.svc.control.db.execute("UPDATE cc_tasks SET received_ts=?", (old,))
    door.svc.control.db.execute("UPDATE cc_alerts SET status='acknowledged'")
    box = door.call("owner_inbox")["result"]
    assert "stopped" not in box["counts"] and box["waiting"] == 0
    assert {t["task_id"] for t in door.svc.control.overview([])["tasks"]} == set()


def test_no_kind_pushes_the_others_out_of_the_inbox_and_cards_come_first(door, monkeypatch):
    door.on()
    for i in range(30):
        ingest(door.c, {"type": "task", "project_id": "proj", "task_id": f"B-{i}", "state": "BLOCKED",
                        "session_id": f"s{i}", "run_id": f"B-{i}-a1", "attempt": 1,
                        "phase": "implement", "blocker": "stuck"}, headers=COORD)
    card = door.call("set_cutoffs", claude=50)["card"]
    box = door.call("owner_inbox")["result"]
    assert box["items"][0]["kind"] == "card" and box["items"][0]["id"] == card
    assert box["counts"]["stopped"] == 30 and box["waiting"] >= 31
    assert sum(1 for x in box["items"] if x["kind"] == "stopped") == 25
    assert box["not_listed"] == box["waiting"] - len(box["items"])


def test_a_part_of_the_inbox_that_cannot_be_read_leaves_the_rest(door, monkeypatch):
    door.on()
    OD.memory_add(door.eng.db, "never", "Never that.", "boss", door.eng.clock())
    # a pending row whose lists are not lists
    ingest(door.c, {"type": "pending", "kind": "permission", "request_id": "per_1",
                    "session_id": "ses_1", "project_id": "proj", "task_id": "T-1",
                    "permission": "bash", "patterns": {"not": "a list"}}, headers=COORD)
    door.svc.control.db.execute("UPDATE cc_pending SET data=? WHERE request_id='per_1'",
                                (json.dumps({"permission": "bash", "patterns": {"a": 1},
                                             "questions": "none"}),))
    box = door.call("owner_inbox")["result"]
    per = [x for x in box["items"] if x["kind"] == "permission"]
    assert len(per) == 1 and per[0]["text"].startswith("permission: bash")
    assert per[0]["answer_with"] == OD.ON_THE_PAGE

    def boom(*a, **k):
        raise RuntimeError("no such table")
    monkeypatch.setattr(door.svc.control, "studio_edits_view", boom)
    assert door.call("owner_inbox")["result"]["could_not_read"] == ["Studio hand edits"]
    monkeypatch.setattr(door.svc.control, "decisions_inbox", boom)
    out = door.call("owner_inbox")
    assert not out["ok"]                                         # the inbox itself says so
    b = door.call("owner_brief")
    assert b["ok"] and "could not be read" in b["result"]["inbox"]["error"]
    assert b["result"]["memory"]["never"]["entries"][0]["text"] == "Never that."


def test_the_drawer_shows_every_card_that_waits_and_decides_each_by_its_own_id(door):
    """With more than thirty newer cards an old one was neither shown nor confirmable."""
    door.on()
    first = door.call("owner_memory_add", kind="never", text="The first one.")["card"]
    for i in range(34):
        door.call("owner_memory_add", kind="never", text=f"Later {i}.")
    s, h = door.login()
    for c in [x["card"] for x in (door.call("owner_memory_add", kind="never", text=f"Done {i}.")
                                  for i in range(7))]:
        s.post(f"/control/api/chat/owner/cards/{c}", headers=h, json={"decision": "decline"})
    v = s.get("/control/api/chat/owner").json()["cards"]
    pending = [c for c in v if c["status"] == "pending"]
    assert len(pending) == 35 and first in {c["confirm_id"] for c in pending}
    assert len([c for c in v if c["status"] != "pending"]) == 5      # the last few decided
    assert v[:35] == pending                                         # what waits comes first
    r = s.post(f"/control/api/chat/owner/cards/{first}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 200 and r.json()["status"] == "confirmed", r.text
    assert ("never", "The first one.", True) in door.stored()


def test_the_card_route_takes_a_clear_decision_and_calls_of_that_card_only(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="x")["card"]
    s, h = door.login()
    u = f"/control/api/chat/owner/cards/{card}"
    for body in ({}, {"decision": "yes"}, {"decision": None}, {"decision": "confirm", "picked": "c1"},
                 {"decision": "confirm", "picked": []}, {"decision": "confirm", "picked": ["c9"]},
                 {"decision": "confirm", "picked": ["c1", "c2"]}):
        r = s.post(u, headers=h, json=body)
        assert r.status_code == 400, (body, r.text)
    assert s.post("/control/api/chat/owner/cards/chc-none", headers=h,
                  json={"decision": "confirm"}).status_code == 404
    assert door.stored() == [] and door.call("owner_card", card_id=card)["result"]["status"] == "pending"
    r = s.post(u, headers=h, json={"decision": "confirm", "picked": ["c1"]})
    assert r.status_code == 200 and door.stored() == [("never", "x", True)]


def test_a_call_that_became_full_admin_only_is_refused_when_its_card_is_confirmed(door):
    door.on()
    only = {"now": False}
    ran = []

    @door.eng._add("x_later_admin", "A tool that becomes Full admin's.", "memory",
                   {"text": {"type": "string"}}, admin_only=lambda a: only["now"])
    async def x_later_admin(ctx, a):
        ran.append(ctx.admin)
        return {"result": "ran"}
    card = door.call("x_later_admin", text="x")["card"]
    only["now"] = True
    s, h = door.login()
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    res = r.json()["results"][0]
    assert not res["ok"] and "Full admin" in res["error"] and ran == [], r.text
    only["now"] = False
    card = door.call("x_later_admin", text="x")["card"]
    s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert ran == [None]                                         # run, and never as Full admin


def test_only_so_many_changes_wait_at_once(door, monkeypatch):
    door.on()
    monkeypatch.setattr(OD, "WAITING_MAX", 3)
    for i in range(3):
        assert door.call("owner_memory_add", kind="never", text=f"n{i}")["waiting"]
    out = door.call("owner_memory_add", kind="never", text="n3")
    assert not out["ok"] and out["code"] == "too_many_waiting"
    assert out["error"].endswith("/ui/automation#owner")
    assert door.call("owner_memory")["ok"]                       # reads go on
    assert len(OD.cards(door.eng)) == 3


def test_an_entry_is_there_once_switched_on_or_off(door):
    db, now = door.eng.db, door.eng.clock()
    a = OD.memory_add(db, "never", "Never that.", "boss", now)
    OD.memory_edit(db, a["id"], "boss", now, on=False)
    with pytest.raises(ChatError) as e:
        OD.memory_add(db, "never", "Never that.", "boss", now)
    assert e.value.status == 409 and f"entry {a['id']}" in str(e.value) and "switched off" in str(e.value)
    # a list pasted again does not bring back what was switched off
    assert OD.memory_import(db, "never: Never that.\nnever: Other.\nnever: Other.", "boss", now) == {
        "added": 1, "already_there": 2}
    assert door.stored() == [("never", "Never that.", False), ("never", "Other.", True)]
    b = OD.memory(db)[0]
    with pytest.raises(ChatError) as e:
        OD.memory_edit(db, b["id"], "boss", now, text="Never that.")
    assert e.value.status == 409
    OD.memory_edit(db, b["id"], "boss", now, text="Other.")      # its own text is no duplicate
    OD.memory_edit(db, a["id"], "boss", now, on=True)


def test_an_import_that_fails_in_the_database_adds_nothing(door, monkeypatch):
    db, now = door.eng.db, door.eng.clock()
    real = db._conn.__class__

    class Half:
        def __init__(self, conn):
            self._c = conn

        def __getattr__(self, n):
            return getattr(self._c, n)

        def executemany(self, sql, rows):
            self._c.execute(sql, rows[0])
            raise real.__mro__[0].__module__ and RuntimeError("disk full")
    conn = db._conn
    monkeypatch.setattr(db, "_conn", Half(conn))
    with pytest.raises(RuntimeError):
        OD.memory_import(db, "never: a\nnever: b\nnever: c", "boss", now)
    monkeypatch.setattr(db, "_conn", conn)
    assert door.stored() == []


def test_the_other_tool_servers_stand_when_the_door_cannot_be_mounted(tmp_path, monkeypatch):
    from foundry_router.facade.mcp_aggregator import MCPAggregator

    async def boom(self, app, stack, base):
        raise RuntimeError("no session manager")
    monkeypatch.setattr(MCPAggregator, "_mount_owner", boom)
    app = _app(tmp_path)
    peer = Peer(app)
    with TestClient(peer) as c:
        d = Door(c, peer, app).on()
        assert app.state.owner_door_mounted is False
        r = c.post("/mcp/", headers={"Accept": "application/json, text/event-stream",
                                     "Authorization": "Bearer " + TOKEN},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code != 404                              # the base endpoint is there
        s, h = d.login()
        assert s.get("/control/api/chat/owner").json()["mounted"] is False


# ------------------------------------------------------------------ the last review's points

def test_dockers_gateway_address_is_nobodys(door, monkeypatch):
    """Through a published port Docker can show every caller as its bridge gateway."""
    from foundry_router import proxy_trust
    door.on()
    monkeypatch.setattr(proxy_trust, "docker_gateways", lambda: ("172.17.0.1",))
    door.peer.addr = "172.17.0.1"
    r = door.rpc("tools/list")
    assert r.status_code == 403 and "Docker gateway" in r.json()["message"], r.text
    s, _ = door.login()
    assert s.get("/control/api/chat/owner").json()["gateway"] == "172.17.0.1"   # the drawer says so
    door.peer.addr = "172.17.0.2"                                # another container: an address
    assert door.rpc("tools/list").status_code == 200
    s, _ = door.login()
    assert s.get("/control/api/chat/owner").json()["gateway"] == ""


def test_a_refusal_is_in_the_routers_log_once_a_minute_for_an_address(door, caplog):
    import logging
    lines = lambda: [r.getMessage() for r in caplog.records                     # noqa: E731
                     if "foundry-mcp owner: refused" in r.getMessage()]
    with caplog.at_level(logging.WARNING, logger="foundry_router.facade.mcp_aggregator"):
        assert door.rpc("tools/list").status_code == 404         # switched off: nothing to say
        assert lines() == []
        door.on()
        for _ in range(5):
            assert door.rpc("tools/list", key="fnd_not_a_key_at_all_12345").status_code == 401
        assert len(lines()) == 1 and "401" in lines()[0] and HOME in lines()[0]
        assert "fnd_not_a_key" not in lines()[0]                 # never the key that was sent
        assert door.rpc("tools/list", key=OPERATOR).status_code == 403
        assert len(lines()) == 2 and "403" in lines()[1]
        door.peer.addr = "192.168.1.99"
        assert door.rpc("tools/list", key=None).status_code == 401
        assert len(lines()) == 3 and "192.168.1.99" in lines()[2]


def test_the_page_says_so_when_an_entry_is_there_already(door):
    s, h = door.login()
    u = "/control/api/chat/owner/memory"
    a = s.post(u, headers=h, json={"kind": "never", "text": "Never that."}).json()["entry"]
    r = s.post(u, headers=h, json={"kind": "never", "text": "  Never   that. "})
    assert r.status_code == 409 and "already" in r.json()["error"], r.text
    assert s.post(f"{u}/{a['id']}", headers=h, json={"on": False}).status_code == 200
    r = s.post(u, headers=h, json={"kind": "never", "text": "Never that."})
    assert r.status_code == 409 and "switched off" in r.json()["error"]
    b = s.post(u, headers=h, json={"kind": "never", "text": "Other."}).json()["entry"]
    r = s.post(f"{u}/{b['id']}", headers=h, json={"text": "Never that."})
    assert r.status_code == 409 and len(door.stored()) == 2


def test_a_restore_or_an_import_never_opens_or_shuts_the_door(door):
    """An older config version in which the door was on must not switch it on again without
    the drawer's question, and one from before the door must not shut it."""
    svc, hb = door.svc, {"Authorization": "Bearer " + BOSS}
    steps = lambda n: svc.config_store.save(                                    # noqa: E731
        lambda raw: raw["guardrails"].__setitem__("max_steps_per_request", n))
    steps(5)
    v_before = svc.config_history.versions()[0]["id"]            # no owner_tools at all
    door.on(direct_classes=["sprint"])
    steps(7)
    v_on = svc.config_history.versions()[0]["id"]                # on, sprints at once
    svc.config_store.save(lambda raw: raw.__setitem__("owner_tools", {"enabled": False}))
    r = door.c.post(f"/admin/api/config/versions/{v_on}/restore", headers=hb)
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 7     # the rest came back
    assert svc.config_store.raw["owner_tools"] == {"enabled": False}
    assert r.json()["owner_tools_kept"].startswith("owner_tools: kept as it is")
    assert "owner_tools" not in r.json()["sections"]
    assert OD.enabled(svc) is False and door.rpc("tools/list").status_code == 404
    door.on()
    r = door.c.post(f"/admin/api/config/versions/{v_before}/restore", headers=hb)
    assert r.status_code == 200 and "owner_tools_kept" in r.json()
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 5
    assert OD.enabled(svc) is True and door.rpc("tools/list").status_code == 200
    # an import
    bundle = door.c.get("/admin/api/export", headers=hb).json()
    bundle["config"]["owner_tools"] = {"enabled": True, "direct_classes": ["deploy", "sprint"]}
    bundle["config"]["guardrails"]["max_steps_per_request"] = 9
    r = door.c.post("/admin/api/import", headers=hb, json={"bundle": bundle, "sections": ["config"]})
    assert r.status_code == 200 and "owner_tools_kept" in r.json()["config"], r.text
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 9
    assert OD.direct_classes(svc) == []
    # nothing to keep: nothing said
    r = door.c.post(f"/admin/api/config/versions/{svc.config_history.versions()[0]['id']}/restore",
                    headers=hb)
    assert r.status_code == 200 and "owner_tools_kept" not in r.json()


def test_the_page_chat_too_refuses_a_call_that_became_full_admins(door):
    """The same re-check for a card of the chat on the page (no Full admin switched on)."""
    only = {"now": False}
    ran = []

    @door.eng._add("x_later_admin2", "A tool that becomes Full admin's.", "memory",
                   {"text": {"type": "string"}}, admin_only=lambda a: only["now"])
    async def x_later_admin2(ctx, a):
        ran.append(1)
        return {"result": "ran"}
    s, h = door.login()
    t = s.post("/control/api/chat/threads", headers=h, json={}).json()["thread_id"]
    door.eng._model_fn = FakeModel(reply("", [call("x_later_admin2", text="x")]), reply("card"),
                                   reply("ok"))
    out = s.post(f"/control/api/chat/threads/{t}/turns", headers=h, json={"text": "go"}).json()
    card = out["confirm"]["confirm_id"]
    only["now"] = True
    r = s.post(f"/control/api/chat/confirms/{card}", headers=h,
               json={"decision": "confirm", "picked": ["c1"]})
    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert not res["ok"] and "Full admin" in res["error"] and ran == []


# ------------------------------------------------------------------ v0.181.385: who says yes to a card

def test_a_card_is_confirmed_by_a_different_sign_in_than_the_key_that_asked(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="Never that.")["card"]       # asked under BOSS
    same, hs = door.login(BOSS)
    u = f"/control/api/chat/owner/cards/{card}"
    r = same.post(u, headers=hs, json={"decision": "confirm"})
    assert r.status_code == 403 and r.json()["code"] == "same_key", r.text
    assert "'boss'" in r.json()["error"] and "different sign-in" in r.json()["error"]
    assert door.stored() == [] and door.call("owner_card", card_id=card)["result"]["status"] == "pending"
    refused = [a for a in door.audit() if a[0] == "refused"]
    assert len(refused) == 1 and refused[0][1] == "boss" and card in refused[0][2]
    assert "Clients & Keys" in r.json()["error"] and "user sign-in" not in r.json()["error"]   # users are off
    # the drawer says so on the card, for that sign-in only
    [c] = [c for c in same.get("/control/api/chat/owner").json()["cards"] if c["confirm_id"] == card]
    assert c["same_key"] is True and c["asked_by"] == "boss"
    other, ho = door.login(BOSS2)
    [c] = [c for c in other.get("/control/api/chat/owner").json()["cards"] if c["confirm_id"] == card]
    assert c["same_key"] is False
    r = other.post(u, headers=ho, json={"decision": "confirm"})
    assert r.status_code == 200 and r.json()["status"] == "confirmed" and r.json()["decided_by"] == "boss2"
    assert door.stored() == [("never", "Never that.", True)]


def test_the_key_that_asked_may_take_its_own_card_back(door):
    door.on()
    card = door.call("owner_memory_add", kind="never", text="Never that.")["card"]
    same, hs = door.login(BOSS)
    r = same.post(f"/control/api/chat/owner/cards/{card}", headers=hs, json={"decision": "decline"})
    assert r.status_code == 200 and r.json()["status"] == "declined" and door.stored() == []


def test_the_rule_is_about_the_key_not_about_a_name(door):
    """An admin's own user sign-in is a different sign-in, also when the user is called like
    the key; and a card asked under another key is this key's to confirm."""
    OD2 = OD
    assert OD2.same_key({"client_id": "boss", "user_session": False}, "boss") is True
    assert OD2.same_key({"client_id": "user:boss", "user_session": True}, "boss") is False    # a user called boss
    assert OD2.same_key({"client_id": "key:boss", "user_session": True}, "boss") is True      # the key, signed in where users do
    assert OD2.same_key({"client_id": "key:boss2", "user_session": True}, "boss") is False
    assert OD2.same_key({"client_id": "boss2"}, "boss") is False
    assert OD2.same_key({"client_id": ""}, "") is False and OD2.same_key({}, "boss") is False
    door.on()
    card = door.call("owner_memory_add", key=BOSS2, kind="never", text="x")["card"]      # asked under BOSS2
    s, h = door.login(BOSS)
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 200 and r.json()["decided_by"] == "boss"
    assert OD2.asked_by(door.eng, card) == "boss2" and OD2.asked_by(door.eng, "chc-none") == ""


def test_the_drawer_shows_why_run_it_is_not_offered():
    import pathlib
    page = (pathlib.Path(OD.__file__).parent / "ui" / "static" / "automation.html").read_text(encoding="utf-8")
    assert "This page is signed in with the key that asked for this." in page
    assert "const live = $$(\"button\", sec).filter(x => !x.disabled);" in page      # a failed decline enables nothing new
    assert 'data-od-do="confirm" ${admin && !c.same_key ? "" : "disabled"}' in page
    assert 'data-od-do="decline" ${admin ? "" : "disabled"}' in page


def test_with_users_on_the_asking_key_cannot_confirm_through_either_sign_in(door):
    """While users are on a key can also sign in where users do. That is the same key."""
    from foundry_router import users as U
    door.on()
    _people(door)                                                # anna, an admin user
    door.svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    card = door.call("owner_memory_add", kind="never", text="Never that.")["card"]       # asked under BOSS
    u = f"/control/api/chat/owner/cards/{card}"

    def signed_in(body):
        c = TestClient(door.peer, base_url="https://testserver")
        r = c.post("/auth/login", json=body)
        assert r.status_code == 200, r.text
        return c, {"x-foundry-csrf": c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)}
    k, hk = signed_in({"key": BOSS})                             # the key itself, as a pages sign-in
    [c] = [c for c in k.get("/control/api/chat/owner").json()["cards"] if c["confirm_id"] == card]
    assert c["same_key"] is True
    r = k.post(u, headers=hk, json={"decision": "confirm"})
    assert r.status_code == 403 and r.json()["code"] == "same_key", r.text
    assert "your own user sign-in (sign out here first)" in r.json()["error"]            # users are on
    assert door.stored() == []
    refused = [a for a in door.audit() if a[0] == "refused"]
    assert len(refused) == 1 and refused[0][1] == "key:boss" and card in refused[0][2]
    k2, hk2 = signed_in({"key": BOSS2})                          # another key, signed in the same way
    assert [c["same_key"] for c in k2.get("/control/api/chat/owner").json()["cards"]] == [False]
    a, ha = signed_in({"name": "anna", "password": PW})          # an admin's own sign-in
    [c] = [c for c in a.get("/control/api/chat/owner").json()["cards"] if c["confirm_id"] == card]
    assert c["same_key"] is False
    r = a.post(u, headers=ha, json={"decision": "confirm"})
    assert r.status_code == 200 and r.json()["status"] == "confirmed", r.text
    assert r.json()["decided_by"] == "user:anna" and door.stored() == [("never", "Never that.", True)]


def test_a_key_with_no_name_does_not_open_the_door(door):
    """The rule above tells sign-ins apart by the key's name, so a key needs one. (Only a
    config file written by hand can hold a client with an empty name.)"""
    door.on()
    door.svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "", "key_hash": hash_key("fnd_nameless_key_123456"), "scopes": ["admin"]}))
    r = door.rpc("tools/list", key="fnd_nameless_key_123456")
    assert r.status_code == 403 and "has no name" in r.text
    assert door.rpc("tools/list").status_code == 200
