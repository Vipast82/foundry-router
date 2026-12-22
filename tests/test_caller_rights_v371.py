"""v0.181.371: who a request acts as, in the places a first version got wrong: the operator
chat's own requests, session ids in a body, media jobs, embeddings, and settings that decide
where the router sends something."""
import asyncio
from types import SimpleNamespace

import pytest

from foundry_router import agent_guard as AG
from foundry_router import chat_router_tools as T
from foundry_router import client_auth, control_api, media, mixed_rounds, recall, request_context
from foundry_router.db import Database
from tests.test_agent_users_v320 import GROUPS, H, KEY, SONKEY, env  # noqa: F401
from tests.test_caller_split_v371 import ADMIN, NOKEY, OFF, SON, as_
from tests.test_control_center import login

FAR = {**NOKEY, "peer": "192.168.0.10"}


def _users_on(svc, **ua):
    svc.config_store.save(lambda raw: raw.update(agent_leases={
        "enforce": True, "groups": GROUPS, "assignments": [
            {"group": "local", "user": "son", "count": 1}]}))
    svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True, **ua))


def _front(app, path, fn):
    app.add_api_route(path, fn)
    app.router.routes.insert(0, app.router.routes.pop())


def test_the_operator_chat_keeps_its_models_and_its_memory(env):         # noqa: F811
    """A signed-in admin's request is an admin's, not a call without a key."""
    from fastapi import Request
    c, svc, app = env["c"], env["svc"], env["app"]
    h = login(c, KEY)

    async def seen(request: Request):
        control_api._op(request)
        return {"scope": request_context.data_scope(), "closed": sorted(AG.closed_now() or []),
                "may": client_auth.persona_allowed("Foundry-Chat")}
    _front(app, "/control/api/zz-probe", seen)
    assert c.get("/control/api/zz-probe", headers=h).json() == {
        "scope": None, "closed": [], "may": True}                      # users off: as it was
    _users_on(svc)
    assert c.get("/control/api/zz-probe", headers=h).json() == {
        "scope": "", "closed": [], "may": True}


@pytest.mark.parametrize("ok,scope", [(True, ""), (False, None)])
def test_the_shared_mcp_token_is_the_admins(env, ok, scope):             # noqa: F811
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    svc = env["svc"]
    svc.config_store.save(lambda raw: raw.setdefault("mcp_aggregator", {}).update(
        token="mcp-shared-token-1"))
    _users_on(svc)
    agg = MCPAggregator.__new__(MCPAggregator)
    agg.svc = svc
    got = []

    class Manager:
        async def handle_request(self, scope, receive, send):
            got.append(request_context.data_scope())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})
    asgi = agg._guarded(Manager(), svc.config_store.config.mcp_aggregator)
    sent = []

    async def send(m):
        sent.append(m)

    async def run():
        with as_({"client_id": "anonymous", "users_on": True}):
            await asgi({"type": "http", "headers": [
                (b"x-api-key", b"mcp-shared-token-1" if ok else b"wrong")]}, None, send)
    asyncio.run(run())
    assert got == ([scope] if ok else []) and sent[0]["status"] == (200 if ok else 401)


def test_a_body_session_id_without_a_key_names_nobodys_session():
    def under(cur, value="user:son:s1"):
        with as_(cur):
            t = request_context._client_headers.set({})
            try:
                request_context.session_fallback(value)
                return request_context._client_headers.get()["x-session-id"]
            finally:
                request_context._client_headers.reset(t)
    assert under(OFF, "s1") == under(ADMIN, "s1") == "s1"
    assert under(SON, "s1") == "user:son:s1"
    assert under(NOKEY) == "user:?nokey:user:son:s1" and under(NOKEY, "s1") == "user:?nokey:s1"


def test_a_forwarding_header_makes_nobody_another_caller(env):           # noqa: F811
    svc = env["svc"]
    _users_on(svc, keyless_personas=["Foundry-Chat"])

    async def seen():
        return {"key": request_context.caller_key()}
    _front(env["app"], "/v1/models/zz-probe", seen)
    keys = {env["c"].get("/v1/models/zz-probe", headers=x).json()["key"]
            for x in ({}, {"x-forwarded-for": "192.168.0.77"})}
    assert len(keys) == 1


def test_a_media_job_without_a_key_is_its_own_programs(tmp_path):
    db = Database(tmp_path / "m.sqlite")
    m = media.MediaService.__new__(media.MediaService)
    m.db = db
    from foundry_router.tool_media import _owned

    made = []

    def job(cur, jid):
        made.append(jid)                       # one time each: the lists are newest first
        db.execute("INSERT INTO media_jobs (id, created_at, created_ts, op, status, client_id, "
                   "idem_key, caller) VALUES (?,?,?,?,?,?,?,?)", (
                       jid, "t", 1e12 + len(made), "generate", "succeeded", cur["client_id"],
                       "h:1", _c(cur)))

    def _c(cur):
        with as_(cur):
            return request_context.job_caller()

    def sees(cur):
        with as_(cur):
            c = client_auth.current()
            mine = m.list_jobs(20, None if "admin" in (c.get("scopes") or []) else c["client_id"],
                               caller=request_context.job_caller())
            assert [r["id"] for r in mine] == [r["id"] for r in m.list_jobs(20) if _owned(r)]
            dup = m._find_duplicate(c["client_id"], "h:1", 60)
            return sorted(r["id"] for r in mine), (dup or {}).get("id")
    near = {**NOKEY, "peer": "192.168.0.9"}
    anon = {"client_id": "anonymous"}
    job(anon, "before"), job(near, "near"), job(FAR, "far"), job(SON, "sons")
    assert sees(near) == (["near"], "near") and sees(FAR) == (["far"], "far")
    assert sees(SON) == (["sons"], "sons")
    assert sees({**ADMIN, "scopes": ["admin"]})[0] == ["before", "far", "near", "sons"]
    # users off: every call without a key sees them, as it was
    # the repeat check matches only its own caller: another program's job is never handed over
    assert sees(anon) == (["before", "far", "near"], "before")


def test_embeddings_without_a_key_need_the_models_name(env, monkeypatch):  # noqa: F811
    from foundry_router.facade import ollama_api
    c, svc = env["c"], env["svc"]
    monkeypatch.setattr(svc.pool, "backend_info", lambda m: {"name": "strata2", "type": "ollama"}
                        if m == "nomic-embed-text:latest" else None)
    monkeypatch.setattr(svc.pool, "available_models", lambda *a, **k: ["nomic-embed-text:latest"])
    monkeypatch.setattr(ollama_api, "embedding_models", lambda svc: ["nomic-embed-text:latest"])

    async def embed(model, inputs, **kw):
        return {"embeddings": [[0.5]] * len(inputs)}, "strata2"
    monkeypatch.setattr(svc.pool, "embed", embed)
    asks = (("/api/embed", {"input": "x"}), ("/api/embeddings", {"prompt": "x"}),
            ("/v1/embeddings", {"input": "x"}))

    def codes(**headers):
        return [c.post(p, json={**b, "model": "nomic-embed-text"}, headers=headers).status_code
                for p, b in asks]
    assert codes() == [200] * 3                                        # users off
    _users_on(svc, keyless_personas=["Foundry-Chat"])
    assert codes() == [403] * 3
    assert codes(authorization="Bearer " + SONKEY) == [200] * 3
    r = c.post("/admin/api/config/users_auth", headers=H,
               json={"keyless_personas": ["Foundry-Chat", "nomic-embed-text:latest"]})
    assert r.status_code == 200, r.text
    assert codes() == [200] * 3


def test_a_media_program_without_a_key_is_named_too(env):                # noqa: F811
    c, svc = env["c"], env["svc"]
    from foundry_router.client_keys import activity
    activity._keyless.clear()
    c.get("/media/jobs", headers={"user-agent": "speech-app/2"})
    c.get("/media/jobs", headers={"user-agent": "with-a-key/1", "authorization": "Bearer " + KEY})
    seen = c.get("/admin/api/users", headers=H).json()["settings"]["keyless_seen"]
    assert [(x["program"], x["kinds"], x["calls"]) for x in seen] == [("speech-app/2", ["media"], 1)]


def test_a_tool_round_survives_binding_the_session():
    """The session was bound (or let go) between two turns of one conversation."""
    turn = [{"role": "user", "content": "go"}]
    got = set()
    for cur in ({**SON, "session_key": "user:son:ses_1"}, {**SON, "session_id": "ses_1"}):
        with as_(cur):
            got.add(mixed_rounds.scope_for(turn))
    assert len(got) == 1
    with as_({**SON, "session_id": "ses_2"}):
        assert mixed_rounds.scope_for(turn) not in got


@pytest.mark.asyncio
async def test_the_owners_are_filled_in_beside_the_requests(tmp_path, monkeypatch):
    """Many older entries: in slices, on a thread."""
    db = Database(tmp_path / "r.sqlite")
    calls = []
    real = db.executemany
    monkeypatch.setattr(db, "executemany", lambda sql, seq: (calls.append(len(seq)), real(sql, seq)))
    svc = SimpleNamespace(db=db)
    cases = [f"c{i}" for i in range(recall.OWNER_SLICE + 3)]
    recall._set_owners(svc, [("son", "g", c) for c in cases], cases)
    assert calls == [recall.OWNER_SLICE, 3]


# ------------------------------------------------------------------ the chat's admin calls

A = "/admin/api/"


@pytest.mark.parametrize("path,body,full", [
    ("config/research", {"search": {"server": "sandbox", "tool": "run"}}, True),
    ("config/research", {"fetch": {"tool": "mcp-exec"}}, True),
    ("config/research", {"extra_queries": ["new models"]}, False),
    ("ollama/push", {"backend": "o", "model": "a"}, True),
    ("ollama/pull", {"backend": "o", "model": "hf.example/a/b"}, True),
    ("ollama/pull", {"backend": "o", "model": "someone/qwen3:8b"}, False),
    ("ollama/copy", {"backend": "o", "source": "a:8b", "destination": "other.example/x"}, True),
    ("ollama/create", {"model": "x", "modelfile": "FROM other.example/x\nSYSTEM hi"}, True),
    ("ollama/create", {"model": "x", "modelfile": "FROM llama3:8b\nSYSTEM see a.b/c"}, False),
    ("ollama/create", {"model": "x", "from": "llama3:8b", "system": "see http://a.b/c"}, False),
    ("config/media", {"public_base_url": "http://other.example"}, True),
    ("config/media", {"tool_fetch_hosts": ["10.0.0.5"]}, True),
    ("config/media", {"attachments_fetch_hosts": ["10.0.0.5"]}, True),
    ("config/media", {"dedupe_minutes": 3}, False),
    ("config/audio", {"fetch_hosts": ["10.0.0.5"]}, True),
    ("training/capture", {"archive_dir": "//other/share"}, True),
])
def test_where_the_router_sends_things_needs_full_admin(path, body, full):
    assert T.needs_full_admin(A + path, "POST", body) is full


@pytest.mark.parametrize("path,value", [
    ("registry.research.search.tool", "run"), ("registry.research.fetch", {"tool": "x"}),
    ("registry.research", {"enabled": True, "search": {"tool": "x"}}),
    ("media.public_base_url", "http://other.example"), ("media.tool_fetch_hosts", ["x"]),
    ("audio.fetch_hosts", ["x"]), ("training_capture.archive_dir", "//other/share"),
    # where the captured prompts are written, and the share they are copied to
    ("training_capture.store_path", "//other/share/capture.sqlite"),
    ("training_capture.archive_smb_server", "other.example")])
def test_the_same_through_the_config_tool(path, value):
    assert T.config_reason(path, value)


@pytest.mark.asyncio
async def test_the_research_never_runs_a_gateways_admin_tool():
    from foundry_router.registry.research_agent import ResearchAgent
    ran = []

    async def call_tool(*a):
        ran.append(a)
        return "ok"
    r = ResearchAgent.__new__(ResearchAgent)
    ref = SimpleNamespace(server="gw", tool="mcp-exec", query_param="q", url_param="u")
    r.mcp = SimpleNamespace(call_tool=call_tool)
    r.cfg = SimpleNamespace(search=ref, fetch=ref)
    for go in (r._search("x"), r._fetch("http://x")):
        with pytest.raises(RuntimeError, match="gateway admin tool"):
            await go
    assert ran == []
    ref.tool = "searxng_web_search"
    assert await r._search("x") == "ok" and len(ran) == 1
