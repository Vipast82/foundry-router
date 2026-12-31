"""v0.181.426, user_access.py: while users are on, a user reaches only the connections and models an admin
gave them, on every way a call can take. Made-up users: ada (admin), robin and kim."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from foundry_router import agent_guard as AG
from foundry_router import client_auth
from foundry_router import owners as O
from foundry_router import user_access as UA
from foundry_router.config import AppConfig, BackendConfig
from foundry_router.pool.protocols import ChatResult
from foundry_router.usage_stop import UsageLimitRefused, guard_save

PW = "correct horse battery"
KEYS = {"ops": ["admin", "inference"], "coord": ["inference", "orchestration"], "robin.tool": ["inference"],
        "kim.tool": ["inference"], "old.tool": ["inference"]}
CLAUDE = "claude-sonnet-5-6"
MER = "http://192.0.2.7:3456"
BACKENDS = [
    {"name": "box", "type": "openai-compatible", "url": "http://192.0.2.1", "flavor": "llamacpp", "priority": 50},
    {"name": "attic", "type": "openai-compatible", "url": "http://192.0.2.2", "flavor": "llamacpp", "priority": 40},
    {"name": "cloud", "type": "openai-compatible", "url": "https://api.example.com/v1", "priority": 30},
    {"name": "plan", "type": "anthropic-compatible", "url": MER, "priority": 90},
    {"name": "robins", "type": "anthropic-compatible", "url": MER, "meridian_profile": "second",
     "priority": 95, "belongs_to": "robin"}]
SERVES = {"box": ["little", "both"], "attic": ["big", "both", "embed-small"], "cloud": ["dear"],
          "plan": [CLAUDE], "robins": [CLAUDE]}


def h(name, **more):
    return {"Authorization": f"Bearer fnd_{name}_key_1234567890", **more}


class Proto:
    """Notes who was asked; answers with the connection's name."""

    def __init__(self, name, asked):
        self.name, self.asked = name, asked

    async def chat(self, model, messages, tools=None, options=None, **kw):
        self.asked.append(self.name)
        return ChatResult(content="done")

    async def chat_stream(self, model, messages, tools=None, options=None, **kw):
        self.asked.append(self.name)
        yield {"content": "done"}

    async def embed(self, model, inputs, *a, **kw):
        self.asked.append(self.name)
        return {"embeddings": [[0.1]] * len(inputs), "prompt_eval_count": 1}


def put(env, name, allow, **kw):
    env["svc"].personas.upsert(name, enabled=1, routing="strict", execution_mode="direct",
                               model_allowlist=json.dumps(allow), **kw)


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import machines
    from foundry_router.client_keys import hash_key
    monkeypatch.setattr(machines, "_project_ids", lambda svc: ["garden", "castle"])
    svc = app.state.services

    def fill(raw):
        raw["clients"] = [{"name": n, "key_hash": hash_key(f"fnd_{n}_key_1234567890"), "scopes": s}
                          for n, s in KEYS.items()]
        raw["backend_pool"]["internal"]["backends"] = [dict(b) for b in BACKENDS if b["name"] != "robins"]
    svc.config_store.save(fill)
    asked: list = []
    O.clear_cache()
    UA.clear_cache()
    with TestClient(app, base_url="https://testserver") as c:
        for name, role in (("ada", "admin"), ("robin", "user"), ("kim", "user")):
            assert c.post("/admin/api/users", headers=h("ops"), json={
                "name": name, "role": role, "password": PW}).status_code == 200
        for kind, name, owner in (("client", "robin.tool", "robin"), ("client", "kim.tool", "kim"),
                                  ("project", "garden", "robin")):
            assert c.post("/admin/api/owners", headers=h("ops"), json={
                "kind": kind, "name": name, "owner": owner}).status_code == 200
        e = {"c": c, "svc": svc, "app": app, "asked": asked}

        def models():
            from foundry_router.pool.internal import InternalPool
            assert isinstance(svc.pool, InternalPool)
            for n, st in svc.pool.backends.items():
                st.models, st.healthy, st.ever_checked = list(SERVES[n]), True, True
                st.protocol = Proto(n, asked)
        e["models"] = models
        raw_save(e, lambda raw: raw["backend_pool"]["internal"].update(backends=[dict(b) for b in BACKENDS]))
        yield e
    O.clear_cache()
    UA.clear_cache()


def raw_save(env, mutate):
    """What the owner saved: the guard of the settings is not what is tested here."""
    from foundry_router import usage_stop
    keep, usage_stop.guard_save = usage_stop.guard_save, lambda *a, **k: None
    try:
        env["svc"].config_store.save(mutate)
    finally:
        usage_stop.guard_save = keep
    env["c"].portal.call(env["svc"].rebuild_pool)
    env["models"]()


def on(env):
    raw_save(env, lambda raw: raw.update(users_auth={"enabled": True, "allowlist_enabled": False}))


def give(env, user, name, count=1, **kw):
    svc = env["svc"]
    b = next(b for b in svc.config_store.config.backend_pool.internal.backends if b.name == name)

    def mutate(raw):
        al = raw.setdefault("agent_leases", {})
        al["assignments"] = [a for a in al.get("assignments") or [] if (a.get("user"), a.get("connection"))
                             != (user, name)] + ([{"user": user, "group": UA.group_of(b), "connection": name,
                                                   "count": count, **kw}] if count else [])
    raw_save(env, mutate)



MSG = [{"role": "user", "content": "hello there"}]
# every address that asks a model, with a body for one model name
WAYS = {
    "/api/chat": lambda m: {"model": m, "messages": MSG, "stream": False},
    "/api/chat (stream)": lambda m: {"model": m, "messages": MSG, "stream": True},
    "/api/generate": lambda m: {"model": m, "prompt": "hello", "stream": False},
    "/v1/chat/completions": lambda m: {"model": m, "messages": MSG},
    "/v1/chat/completions (stream)": lambda m: {"model": m, "messages": MSG, "stream": True},
    "/v1/completions": lambda m: {"model": m, "prompt": "hello"},
    "/v1/responses": lambda m: {"model": m, "input": "hello"},
    "/v1/messages": lambda m: {"model": m, "messages": MSG, "max_tokens": 50},
    "/api/embed": lambda m: {"model": m, "input": "hello"},
    "/api/embeddings": lambda m: {"model": m, "prompt": "hello"},
    "/v1/embeddings": lambda m: {"model": m, "input": "hello"},
}
# addresses for programs that ask no model
NO_MODEL = {"/v1/messages/count_tokens", "/v1/feedback", "/api/show", "/api/pull", "/api/push", "/api/create",
            "/api/copy", "/api/blobs/{digest}", "/v1/a2a", "/v1/a2a/{persona}"}


def ask(env, key, model, way="/api/chat", **headers):
    """(status, body, the connections that were asked)."""
    env["asked"].clear()
    r = env["c"].post(way.split(" ")[0], headers=h(key, **headers) if key else headers, json=WAYS[way](model))
    return r.status_code, r.text, list(env["asked"])


def personas(env):
    put(env, "Only-Box", ["little"])
    put(env, "Box-Then-Rest", ["little", "big", "dear", CLAUDE])
    put(env, "Attic-Then-Box", ["big", "little"])
    put(env, "Both", ["both"])
    put(env, "Pinned-Attic", ["both"], backend="attic")
    put(env, "Claude", [CLAUDE])
    put(env, "Dear", ["dear"])
    env["svc"].personas.upsert("Any", enabled=1, execution_mode="direct")
    env["svc"].personas.upsert("Loop", enabled=1, execution_mode="agent")
    return ["Only-Box", "Box-Then-Rest", "Attic-Then-Box", "Both", "Pinned-Attic", "Claude", "Dear", "Any", "Loop"]


def bind(env, session, project):
    r = env["c"].post("/v1/foundry/work/sessions", headers=h("coord"), json={
        "session_id": session, "project_id": project, "task_id": "t", "run_id": session, "role": "implementer"})
    assert r.status_code == 200, r.text


def signed_in(env, name="ada"):
    c = TestClient(env["app"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
    return c, {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}


def test_every_address_that_asks_a_model_is_walked(env):
    """A new one must be added to WAYS (and so be held to the same check), or be one that asks no model."""
    found = {r.path for r in env["app"].routes if "POST" in (getattr(r, "methods", None) or ())
             and client_auth.scope_for(r.path) == "inference"}
    assert found == {w.split(" ")[0] for w in WAYS} | NO_MODEL


@pytest.mark.parametrize("who", ["key", "session"])
def test_a_user_reaches_only_what_was_given_on_every_way(env, who):
    on(env)
    give(env, "robin", "box")
    names = [*personas(env), "little", "both", "big", "dear", CLAUDE, "embed-small"]
    if who == "key":
        key, more = "robin.tool", {}
    else:                                            # a coordinator's own key, a session of robin's project
        bind(env, "s-garden", "garden")
        key, more = "coord", {"x-foundry-session": "s-garden"}
    seen = {}
    for way in WAYS:
        for m in names:
            code, text, asked = ask(env, key, m, way, **more)
            assert set(asked) <= {"box", "robins"}, (way, m, code, asked)
            for word in ("attic", "192.0.2", "api.example.com"):
                assert word not in text or m == "Pinned-Attic" and "Pinned-Attic" in text and "'attic'" not in text, (
                    way, m, text[:400])
            seen[way, m] = code, asked
    assert seen["/api/chat", "Only-Box"] == (200, ["box"]) == seen["/v1/chat/completions", "Attic-Then-Box"]
    assert seen["/api/chat", "Both"][1] == ["box"] and seen["/api/chat", "Pinned-Attic"][1] == []
    assert seen["/api/chat", "Claude"][1] == ["robins"]          # their own, not the admins'
    for m in ("Dear", "dear", "big", "embed-small"):
        assert not seen["/v1/chat/completions", m][1] and seen["/v1/chat/completions", m][0] >= 400
    # what is listed is what can answer
    head = h(key, **more)
    ids = {x["id"] for x in env["c"].get("/v1/models", headers=head).json()["data"]}
    assert {"Only-Box", "Claude", "Any"} <= ids and not ids & {"Dear", "Pinned-Attic", "embed-small"}
    tags = {x["name"].split(":")[0] for x in env["c"].get("/api/tags", headers=head).json()["models"]}
    assert "Only-Box" in tags and not tags & {"Dear", "embed-small"}
    assert env["c"].get("/v1/models/Dear", headers=head).status_code == 404
    assert env["c"].post("/api/show", headers=head, json={"model": "Dear"}).status_code == 403


def test_with_users_off_nothing_changes(env):
    raw_save(env, lambda raw: raw["backend_pool"]["internal"].update(
        backends=[dict(b) for b in BACKENDS if b["name"] != "robins"]))
    env["svc"].db.execute("DELETE FROM account_owners")
    UA.clear_cache()
    names = personas(env)
    give(env, "kim", "box")                          # a row for later says nothing yet
    for key in ("ops", "coord", None):
        tok = client_auth._client.set({"client_id": key or "anonymous"})
        try:
            assert UA.gate() is None and AG.closed_now("dear") == set() and not UA.held()
        finally:
            client_auth._client.reset(tok)
    assert ask(env, "coord", "Claude")[2] == ["plan"] and ask(env, "coord", "Pinned-Attic")[2] == ["attic"]
    assert ask(env, None, "Only-Box")[2] == ["box"]
    ids = {x["id"] for x in env["c"].get("/v1/models", headers=h("coord")).json()["data"]}
    assert set(names) | {"embed-small"} <= ids


def test_a_personal_connection_is_closed_to_everybody_else(env):
    on(env)
    personas(env)
    give(env, "kim", "robins")                       # a row that should not be there gives nothing
    for key in ("ops", "coord", "old.tool"):
        assert ask(env, key, "Claude")[2] == ["plan"], key
        assert ask(env, key, CLAUDE)[2] == ["plan"], key
    assert ask(env, "robin.tool", "Claude")[2] == ["robins"]
    assert ask(env, "kim.tool", "Claude")[2] == []
    # the admins' subscription is out: theirs is not used instead, and robin's never takes admins' work
    env["svc"].pool.backends["plan"].models = []
    code, text, asked = ask(env, "coord", "Claude")
    assert asked == [] and code >= 400
    env["models"]()
    # the router's own work has no request
    assert UA.gate() is not None and "robins" in UA.gate().shut() and "plan" not in UA.gate().shut()
    # with users off it stays closed too
    raw_save(env, lambda raw: raw.update(users_auth={}))
    assert ask(env, "coord", "Claude")[2] == ["plan"]


def test_ownership_is_kept_by_account(env):
    on(env)
    personas(env)
    svc = env["svc"]

    def conns():
        return {b.name: b for b in svc.config_store.config.backend_pool.internal.backends}

    def change(f):
        raw_save(env, lambda raw: [f(b, raw["backend_pool"]["internal"]["backends"])
                                   for b in list(raw["backend_pool"]["internal"]["backends"])])
    # a new name, and an older copy of the settings that does not know whose it is
    SERVES["renamed"] = SERVES["again"] = SERVES["other"] = [CLAUDE]
    change(lambda b, _all: b["name"] == "robins" and (b.update(name="renamed"), b.pop("belongs_to")))
    assert UA.belongs(svc, conns()["renamed"]) == "robin" and ask(env, "coord", "Claude")[2] == ["plan"]
    # the same account saved a second time
    change(lambda b, all_: b["name"] == "renamed" and all_.append({**b, "name": "again", "priority": 99}))
    assert UA.belongs(svc, conns()["again"]) == "robin" and ask(env, "coord", "Claude")[2] == ["plan"]
    # and under another profile the usage readings found to be the same account
    from foundry_router.claude_accounts import key_of
    change(lambda b, all_: b["name"] == "renamed" and all_.append(
        {**b, "name": "other", "meridian_profile": "copy", "priority": 99}))
    g = svc.usage_guard
    g.accounts()
    row = g._acct_rows()
    first = row[key_of(conns()["renamed"])]["id"]
    g._put(f"acct:{key_of(conns()['other'])}", {**row[key_of(conns()["other"])], "same": first})
    UA.clear_cache()
    assert UA.belongs(svc, conns()["other"]) == "robin" and ask(env, "coord", "Claude")[2] == ["plan"]
    assert UA.belongs(svc, conns()["plan"]) == ""
    # two that do not agree: nobody
    change(lambda b, _all: b["name"] == "again" and b.update(belongs_to="kim"))
    assert UA.belongs(svc, conns()["again"]) == UA.GONE


def test_a_deleted_user_leaves_their_connection_closed(env):
    on(env)
    personas(env)
    svc = env["svc"]
    b = next(b for b in svc.config_store.config.backend_pool.internal.backends if b.name == "robins")
    from foundry_router import users as U
    U.store_svc(svc).delete("robin", True)
    U.store_svc(svc).save({"name": "robin", "role": "user", "password": PW}, True)      # a new person
    assert UA.belongs(svc, b) == UA.GONE
    assert ask(env, "coord", "Claude")[2] == ["plan"]
    tok = client_auth._client.set({"client_id": "robin.tool", "users_on": True, "owner_user": "robin"})
    try:
        assert "robins" in UA.gate().shut()
    finally:
        client_auth._client.reset(tok)
    c, x = signed_in(env)
    r = c.post("/admin/api/config/user_access", headers=x, json={"connection": "robins", "belongs_to": ""})
    assert r.status_code == 200, r.text
    assert UA.belongs(svc, next(b for b in svc.config_store.config.backend_pool.internal.backends
                                if b.name == "robins")) == ""


def test_a_project_that_changes_hands_counts_from_the_next_call(env):
    on(env)
    personas(env)
    give(env, "robin", "box")
    give(env, "kim", "attic")
    bind(env, "s-castle", "castle")                  # the admin's until now
    more = {"x-foundry-session": "s-castle"}

    c, x = signed_in(env)

    def owner(name):
        assert c.post("/admin/api/owners", headers=x, json={
            "kind": "project", "name": "castle", "owner": name}).status_code == 200
    assert ask(env, "coord", "Attic-Then-Box", **more)[2] == ["attic"]
    assert ask(env, "coord", "Claude", **more)[2] == ["plan"]
    owner("robin")
    assert ask(env, "coord", "Attic-Then-Box", **more)[2] == ["box"]
    assert ask(env, "coord", "Claude", **more)[2] == ["robins"]
    owner("kim")
    assert ask(env, "coord", "Attic-Then-Box", **more)[2] == ["attic"]
    assert ask(env, "coord", "Claude", **more)[2] == []
    owner("")
    assert ask(env, "coord", "Claude", **more)[2] == ["plan"]


def test_somebody_elses_session_or_project_in_the_headers_gives_nothing(env):
    on(env)
    personas(env)
    give(env, "kim", "attic")
    bind(env, "s-garden", "garden")
    for more in ({"x-foundry-session": "s-garden"}, {"x-session-id": "s-garden"},
                 {"x-foundry-project": "garden"}, {"x-foundry-project": "castle"}):
        assert ask(env, "kim.tool", "Claude", **more)[2] == [], more
        assert ask(env, "kim.tool", "Only-Box", **more)[2] == [], more
        assert ask(env, "kim.tool", "Attic-Then-Box", **more)[2] == ["attic"], more


def test_an_owner_who_cannot_be_read_closes_everything(env, monkeypatch):
    on(env)
    personas(env)
    give(env, "robin", "box")
    bind(env, "s-garden", "garden")

    def fails(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as mp:
        mp.setattr(O, "owner_of", fails)
        code, text, asked = ask(env, "coord", "Only-Box", **{"x-foundry-session": "s-garden"})
        assert asked == [] and code >= 400 and "could not be read" in text
        assert ask(env, "coord", "Only-Box")[2] == ["box"]           # no project: the admin's own
    with monkeypatch.context() as mp:
        mp.setattr(O, "key_owner_user", fails)
        assert ask(env, "robin.tool", "Only-Box")[2] == []
    # whose connections there are was never read: no subscription goes out
    with monkeypatch.context() as mp:
        mp.setattr(UA, "_ensure", fails)
        UA._OWN.update(svc=None, rows=None)
        assert ask(env, "coord", "Claude")[2] == [] and ask(env, "coord", "Only-Box")[2] == ["box"]


def test_a_call_without_a_key_uses_local_models_only(env):
    raw_save(env, lambda raw: raw.update(users_auth={"enabled": True, "allowlist_enabled": False, "keyless_personas": [
        "Only-Box", "Claude", "Dear", "Box-Then-Rest"]}))
    personas(env)
    assert ask(env, None, "Only-Box")[2] == ["box"] == ask(env, None, "Box-Then-Rest")[2]
    for m in ("Claude", "Dear", "Attic-Then-Box", "little"):
        assert ask(env, None, m)[2] == [], m
    # a connection of a group made by hand is for the ones the owner named there
    raw_save(env, lambda raw: raw.update(agent_leases={"groups": [{"name": "mine", "backends": ["box"]}]}))
    assert ask(env, None, "Only-Box")[2] == []


def test_models_and_money(env):
    on(env)
    personas(env)
    give(env, "kim", "box", models=["little"])
    assert ask(env, "kim.tool", "Only-Box")[2] == ["box"] and ask(env, "kim.tool", "Both")[2] == []
    ids = {x["id"] for x in env["c"].get("/v1/models", headers=h("kim.tool")).json()["data"]}
    assert "Both" not in ids and "Only-Box" in ids
    give(env, "kim", "cloud")                         # no dollar limit: closed
    assert ask(env, "kim.tool", "Dear")[2] == []
    give(env, "kim", "cloud", max_usd_day=2.0)
    assert ask(env, "kim.tool", "Dear")[2] == []      # no price is known: closed
    env["svc"].registry.db.execute("INSERT OR REPLACE INTO models (id, display_name, cost_per_1k_input, "
                                   "cost_per_1k_output) VALUES ('dear', 'dear', 0.001, 0.002)")
    assert ask(env, "kim.tool", "Dear")[2] == ["cloud"]
    give(env, "kim", "plan")
    assert ask(env, "kim.tool", "Claude")[2] == []


def test_a_grant_stays_with_its_connection(env):
    on(env)
    personas(env)
    give(env, "kim", "box")
    SERVES["cellar"] = SERVES["store"] = ["little"]

    def swap(raw):
        for b in raw["backend_pool"]["internal"]["backends"]:
            if b["name"] == "box":
                b["name"] = "cellar"
    raw_save(env, swap)
    assert ask(env, "kim.tool", "Only-Box")[2] == ["cellar"]          # renamed: the same one
    raw_save(env, lambda raw: raw["backend_pool"]["internal"]["backends"].append(
        {**BACKENDS[0], "name": "store", "priority": 99}))
    assert ask(env, "kim.tool", "Only-Box")[2] == ["cellar"]          # another one at the address: not given
    raw_save(env, lambda raw: raw["backend_pool"]["internal"].update(backends=[
        b for b in raw["backend_pool"]["internal"]["backends"] if b["name"] != "cellar"]))
    assert ask(env, "kim.tool", "Only-Box")[2] == []                  # gone: its twin was never given
    raw_save(env, lambda raw: raw["backend_pool"]["internal"]["backends"].append({**BACKENDS[0], "name": "cellar"}))
    assert ask(env, "kim.tool", "Only-Box")[2] == ["cellar"]

    def moved(raw):
        bs = raw["backend_pool"]["internal"]["backends"]
        bs[:] = [b for b in bs if b["name"] != "store"]
        next(b for b in bs if b["name"] == "cellar").update(name="box", url="http://192.0.2.99")
    raw_save(env, moved)
    assert ask(env, "kim.tool", "Only-Box")[2] == []                  # another server under the old name


def test_giving_needs_an_admin_who_signed_in_and_taking_does_not(env):
    on(env)
    c, x = signed_in(env)
    url, svc = "/admin/api/config/user_access", env["svc"]

    def post(body, by=None):
        r = (c.post(url, headers=x, json=body) if by is None else env["c"].post(url, headers=h(by), json=body))
        return r.status_code, r.json()
    assert post({"user": "kim", "connection": "box"}, by="ops")[0] == 403
    assert not svc.config_store.config.agent_leases.assignments
    code, got = post({"user": "kim", "connection": "box", "count": 1, "models": ["little"]})
    assert code == 200, got
    row = next(r for u in got["users"] if u["user"] == "kim" for r in u["connections"] if r["connection"] == "box")
    assert row["open"] and row["row"]["models"] == ["little"] and row["kind"] == "local"
    assert ask(env, "kim.tool", "little")[2] == ["box"]
    # more of it: signed in again; less: anybody with the admin key
    assert post({"user": "kim", "connection": "box", "count": 1}, by="ops")[0] == 403
    assert post({"user": "kim", "connection": "box", "count": 0}, by="ops")[0] == 200
    assert ask(env, "kim.tool", "little")[2] == []
    for body, code_ in (({"user": "kim", "connection": "plan"}, "subscription"),
                        ({"user": "kim", "connection": "robins"}, "belongs"),
                        ({"user": "robin", "connection": "robins"}, "own"),
                        ({"user": "kim", "connection": "cloud"}, "needs_limit"),
                        ({"user": "ada", "connection": "box"}, "unknown_user"),
                        ({"user": "nobody", "connection": "box"}, "unknown_user"),
                        ({"user": "kim", "connection": "nowhere"}, "unknown_connection"),
                        ({"user": "kim", "connection": "box", "group": "x"}, "unknown_field"),
                        ({"user": "kim", "connection": "box", "count": True}, "bad_type"),
                        ({"user": "kim", "connection": "box", "max_usd_day": -1}, "invalid")):
        got = post(body)
        assert got[0] >= 400 and got[1]["code"] == code_, (body, got)
    assert UA.SUBSCRIPTION == post({"user": "kim", "connection": "plan"})[1]["error"]
    # whose connection it is: never by a key
    assert post({"connection": "plan", "belongs_to": "kim"}, by="ops")[0] == 403
    assert post({"connection": "plan", "belongs_to": "kim"})[0] == 200
    env["c"].portal.call(svc.rebuild_pool)
    env["models"]()
    assert ask(env, "kim.tool", CLAUDE)[2] == ["plan"] and ask(env, "coord", CLAUDE)[2] == []
    assert post({"connection": "plan", "belongs_to": ""})[0] == 200
    assert ask(env, "kim.tool", CLAUDE)[2] == [] and ask(env, "coord", CLAUDE)[2] == ["plan"]


def test_a_raise_by_any_other_save_is_refused(env):
    on(env)
    raw_save(env, lambda raw: raw.update(agent_leases={"groups": [{"name": "local", "backends": ["box"]}],
                                                       "assignments": [{"user": "kim", "group": "local", "count": 1}]}))
    old = env["svc"].config_store.config

    def new(**al):
        d = old.model_dump()
        d["agent_leases"].update(al)
        return AppConfig.model_validate(d)
    guard_save(old, new(assignments=[]))                              # less is always fine
    for al in ({"assignments": [{"user": "kim", "group": "local", "count": 2}]},
               {"groups": [{"name": "local", "backends": ["box", "attic"]}]},
               {"assignments": [*old.model_dump()["agent_leases"]["assignments"],
                                {"user": "robin", "group": "local", "count": 1}]},
               {"assignments": [*old.model_dump()["agent_leases"]["assignments"],
                                {"project": "garden", "group": "local", "count": 1}]}):
        with pytest.raises(UsageLimitRefused):
            guard_save(old, new(**al))
    guard_save(old, new(assignments=[*old.model_dump()["agent_leases"]["assignments"],
                                     {"project": "castle", "group": "local", "count": 3}]))    # the admin's own
    d = old.model_dump()
    d["backend_pool"]["internal"]["backends"][3]["belongs_to"] = "kim"
    with pytest.raises(UsageLimitRefused):
        guard_save(old, AppConfig.model_validate(d))


def test_the_agent_assignments_page_keeps_what_was_given_elsewhere(env):
    give(env, "kim", "box")
    url = "/admin/api/config/agent_leases"
    v = env["c"].get("/admin/api/agent-assignments", headers=h("ops")).json()
    assert v["assignments"] == [] and not [w for w in v["warnings"] if "conn." in w]
    r = env["c"].post(url, headers=h("ops"), json={
        "rev": v["rev"], "groups": [{"name": "local", "backends": ["box"]}], "assignments": [
            {"project": "castle", "group": "local", "count": 1},
            {"user": "kim", "group": UA.CONN + "x" * 16, "connection": "attic", "count": 4}]})
    assert r.status_code == 200, r.text
    rows = env["svc"].config_store.config.agent_leases.assignments
    assert [(a.project, a.user, a.connection) for a in rows] == [("castle", "", ""), ("", "kim", "box")]
    assert env["c"].post(url, headers=h("ops"), json={"groups": [
        {"name": "conn.mine", "backends": []}]}).status_code == 400


def test_a_new_key_belongs_to_somebody_while_users_are_on(env):
    url = "/admin/api/setup/clients"
    assert env["c"].post(url, headers=h("ops"), json={"name": "early"}).status_code == 200
    on(env)
    r = env["c"].post(url, headers=h("ops"), json={"name": "late"})
    assert r.status_code == 400 and "whose key" in r.text
    assert env["c"].post(url, headers=h("ops"), json={"name": "late", "owner": "nobody"}).status_code == 400
    assert env["c"].post(url, headers=h("ops"), json={
        "name": "late", "owner": "kim", "scopes": ["admin"]}).status_code == 400
    assert env["c"].post(url, headers=h("ops"), json={"name": "late", "owner": "kim"}).status_code == 200
    v = env["c"].get("/admin/api/user-access", headers=h("ops")).json()
    assert {"early", "coord", "old.tool"} <= set(v["ownerless"]) and "late" not in v["ownerless"]


def test_what_closes_is_said_before_and_once_after_the_update(env):
    svc = env["svc"]
    give(env, "robin", "box")
    before = env["c"].get("/admin/api/user-access/before", headers=h("ops")).json()
    lost = {x["user"]: [c["connection"] for c in x["closed"]] for x in before["users"]}
    assert lost == {"robin": ["attic", "cloud", "plan"], "kim": ["box", "attic", "cloud", "plan", "robins"]}
    assert "old.tool" in before["ownerless"]
    assert not UA.note_update(svc)                                    # users are off
    on(env)
    # what was said before is what closes
    for user, names in lost.items():
        tok = client_auth._client.set({"client_id": f"{user}.tool", "users_on": True, "owner_user": user})
        try:
            assert UA.gate().shut() == set(names)
        finally:
            client_auth._client.reset(tok)
    assert UA.note_update(svc) and not UA.note_update(svc)
    rows = [a for a in svc.db.query("SELECT title, detail FROM cc_alerts") if "since this version" in a["title"]]
    assert len(rows) == 1 and "kim no longer reaches: box" in rows[0]["detail"]


def test_an_agent_answers_no_user(env):
    on(env)
    env["svc"].personas.upsert("Outside", enabled=1, agent_backend="helper-agent")
    give(env, "kim", "box")
    from foundry_router.facade.ollama_api import _agent_backend_refusal
    tok = client_auth._client.set({"client_id": "kim.tool", "users_on": True, "owner_user": "kim"})
    try:
        assert "not given" in _agent_backend_refusal(env["svc"], "helper-agent")
    finally:
        client_auth._client.reset(tok)


def test_the_routers_own_model_has_the_same_rule(env):
    on(env)
    svc = env["svc"]
    cfg = svc.config_store.config.agent_brain
    for who, closed in (("kim", True), ("", False)):
        tok = client_auth._client.set({"client_id": "x", "users_on": True, "owner_user": who})
        try:
            assert bool(UA.brain_shut(svc, cfg)) is closed
        finally:
            client_auth._client.reset(tok)


def test_a_raise_is_what_the_row_gives_before_and_after(env):
    """A money limit that opens a connection, the low rule, a price rule: each compared, not listed."""
    from foundry_router.config import AgentAssignment
    on(env)
    old = env["svc"].config_store.config
    cloud = UA.group_of(next(b for b in old.backend_pool.internal.backends if b.name == "cloud"))

    def cfg(*rows):
        d = old.model_dump()
        d["agent_leases"] = {"groups": [{"name": "local", "backends": ["box"]}, {"name": "paid", "backends": ["cloud"]}],
                             "assignments": [AgentAssignment(**r).model_dump() for r in rows]}
        return AppConfig.model_validate(d)

    def kim(**kw):
        return cfg({"user": "kim", "group": "local", "count": 1} | kw)
    paid = {"group": cloud, "connection": "cloud"}
    low = {"count": 6, "low_count": 0, "low_over_pct": 50}
    more = [(kim(**paid), kim(**paid, max_usd_day=5)),                     # no limit = closed; with one it opens
            (kim(group="paid"), kim(group="paid", max_usd_month=5)),
            (cfg({"project": "garden", "group": "local", "count": 6, "low_count": 0, "low_over_pct": 50}),
             cfg({"project": "garden", "group": "local", "count": 6})),
            (kim(**low), kim(**{**low, "low_count": 5})), (kim(**low), kim(count=6)),
            (kim(**low), kim(**{**low, "low_over_pct": 80})),
            (kim(models=["little"]), kim()), (kim(max_calls_day=5), kim(max_calls_day=6)),
            (kim(max_usd_day=5, **paid), kim(max_usd_day=5, max_usd_month=9, count=2, **paid))]
    for a, b in more:
        assert UA.raised(a, b), (a.agent_leases, b.agent_leases)
        with pytest.raises(UsageLimitRefused):
            guard_save(a, b)
        if b.agent_leases.assignments[0].connection != "cloud" and b.agent_leases.assignments[0].group != "paid":
            guard_save(b, a)                                               # and back is no raise
    guard_save(kim(**low), kim(**{**low, "low_over_pct": 40}))
    guard_save(kim(count=6), kim(**low))
    guard_save(kim(**paid, max_usd_day=5), kim(**paid, max_usd_day=5, max_usd_month=9))


def test_what_a_user_has_goes_to_the_admins_only_by_one_who_signed_in(env):
    own = "/admin/api/owners"
    pat = "/admin/api/setup/clients/kim.tool"
    cases = [("post", own, {"kind": "client", "name": "kim.tool", "owner": ""}),
             ("post", own, {"kind": "client", "name": "kim.tool", "owner": "ada"}),
             ("patch", pat, {"owner": ""}),
             ("post", own, {"kind": "project", "name": "garden", "owner": ""}),
             ("post", own, {"kind": "project", "name": "garden", "owner": "ada"}),
             ("post", "/admin/api/users", {"name": "kim", "role": "admin"}),
             ("post", "/admin/api/users", {"name": "lee", "role": "admin", "password": PW})]
    on(env)
    c, x = signed_in(env)
    for how, url, body in cases:
        r = getattr(env["c"], how)(url, headers=h("ops"), json=body)
        assert r.status_code == 403 and "sign" in r.text, (url, body, r.text)
    assert O.owner_of(env["svc"], "garden") == "robin" and ask(env, "kim.tool", "little")[2] == []
    # from one user to another, and to a user: as before
    for body in ({"kind": "client", "name": "kim.tool", "owner": "robin"}, {"kind": "client", "name": "old.tool", "owner": "kim"},
                 {"kind": "project", "name": "garden", "owner": "kim"}):
        assert env["c"].post(own, headers=h("ops"), json=body).status_code == 200, body
    assert env["c"].post("/admin/api/users", headers=h("ops"), json={"name": "kim", "personas": None}).status_code == 200
    # an admin who signed in may
    assert c.post(own, headers=x, json={"kind": "project", "name": "garden", "owner": ""}).status_code == 200
    assert c.patch(pat, headers=x, json={"owner": ""}).status_code == 200
    assert c.post("/admin/api/users", headers=x, json={"name": "kim", "role": "admin"}).status_code == 200


def test_the_answer_for_a_helper_is_about_the_projects_owner(env):
    personas(env)
    on(env)
    url = "/v1/foundry/helpers/admission"

    def ask_(project, persona):
        q = {"persona": persona} | ({"project": project} if project else {})
        r = env["c"].get(url, headers=h("coord"), params=q)
        assert r.status_code == 200, r.text
        return r.json()
    assert not ask_("garden", "Only-Box")["admit"] and not [
        r for r in ask_("garden", "Box-Then-Rest").get("routes") or [] if r.get("backend") in ("box", "attic", "plan")]
    assert "box" in json.dumps(ask_("castle", "Only-Box"))
    give(env, "robin", "attic")
    got = ask_("garden", "Attic-Then-Box")
    assert "attic" in json.dumps(got) and "box" not in {r.get("backend") for r in got.get("routes") or []}


def test_the_model_tools_name_only_what_was_given(env):
    on(env)
    give(env, "kim", "box", models=["little"])
    svc, reg = env["svc"], env["svc"].tool_registry
    env["c"].portal.call(reg.sync, svc.pool)

    def specs(who):
        tok = client_auth._client.set({"client_id": "x", "users_on": True, "owner_user": who})
        try:
            return json.dumps([s for s in reg.specs_for_persona(None) if "Send a prompt" in json.dumps(s)])
        finally:
            client_auth._client.reset(tok)
    text = specs("kim")
    assert "'little'" in text and "served by" not in text
    assert not [m for m in ("'big'", "'dear'", CLAUDE, "'both'") if m in text]
    assert not [n for n in SERVES if f"{n}," in text or f"{n})" in text]
    assert "served by: box" in specs("") and "'dear'" in specs("")


def test_only_a_subscription_belongs_to_one_user(env):
    """An address with an API key is no account: the other keys there stay as they are."""
    on(env)
    svc = env["svc"]
    two = {**BACKENDS[2], "name": "cloud-two", "api_key": "made-up"}
    SERVES["cloud-two"] = ["dear"]
    raw_save(env, lambda raw: raw["backend_pool"]["internal"]["backends"].append(dict(two)))

    def mark(raw):
        next(b for b in raw["backend_pool"]["internal"]["backends"] if b["name"] == "cloud-two")["belongs_to"] = "kim"
    with pytest.raises(ValueError, match="only a subscription"):
        svc.config_store.save(mark)
    assert not any(b.belongs_to for b in svc.config_store.config.backend_pool.internal.backends if b.name == "cloud-two")
    from foundry_router.user_access_api import AccessError, assign
    from tests.test_user_limits_v426 import as_user  # noqa: F401
    import foundry_router.usage_stop as US
    keep, US.the_owner = US.the_owner, lambda *a: "ada"
    try:
        with pytest.raises(AccessError, match="no subscription"):
            assign(svc, {"connection": "cloud-two", "belongs_to": "kim"}, "ada")
    except UsageLimitRefused:
        pytest.fail("asked for a sign-in before it said why")
    finally:
        US.the_owner = keep
    # also from a file somebody wrote by hand
    cfg = svc.config_store.config.model_copy(deep=True)
    next(b for b in cfg.backend_pool.internal.backends if b.name == "cloud-two").belongs_to = "kim"
    UA.note_owners(svc, cfg)
    one = next(b for b in cfg.backend_pool.internal.backends if b.name == "cloud")
    assert UA.belongs(svc, one) == ""
