"""v0.181.294: fixes from the production-readiness review (docs/review/SUMMARY.md).

One test (or a few) per finding, named after its id in the review."""

import json
import pathlib
import re

import httpx
import pytest

from foundry_router.pool.protocols import OllamaProtocol, OpenAIProtocol, ProtocolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _drain(agen):
    return [c async for c in agen]


# -- S1: the operator API is not open to other web pages ------------------------------

EVIL = "https://evil.example"


def test_s1_admin_answers_carry_no_cors_headers(client):
    pre = client.options("/admin/api/config", headers={
        "Origin": EVIL, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert "access-control-allow-origin" not in pre.headers
    g = client.get("/admin/api/config", headers={"Origin": EVIL})
    assert "access-control-allow-origin" not in g.headers


def test_s1_cross_site_writes_to_the_operator_api_are_refused(client, monkeypatch):
    import asyncio
    started = []

    async def no_exec(*a, **k):
        started.append(a)
        raise AssertionError("a process was started")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_exec)
    body = {"test": {"kind": "command", "command": "echo hi", "code": "x"}}
    r = client.post("/admin/api/code-checks", json=body,
                    headers={"Sec-Fetch-Site": "cross-site", "Origin": EVIL})
    assert r.status_code == 403 and r.json()["error"]["code"] == "cross_site"
    r = client.post("/admin/api/code-checks", json=body, headers={"Origin": EVIL})
    assert r.status_code == 403
    r = client.post("/admin/api/automation/prep/actions", json={"action": "add"},
                    headers={"Origin": "null", "X-Foundry-Automation": "1"})
    assert r.status_code == 403
    assert started == []


def test_s1_same_origin_and_script_requests_still_work(client):
    # the UI on the router's own address, and a script with no Origin at all
    host = "testserver"
    r = client.post("/admin/api/config/research", json={},
                    headers={"Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code != 403
    r = client.post("/admin/api/config/research", json={})
    assert r.status_code != 403


def test_s1_the_inference_api_keeps_its_cors(client):
    r = client.options("/v1/chat/completions", headers={
        "Origin": EVIL, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert r.headers.get("access-control-allow-origin") in ("*", EVIL)
    g = client.get("/v1/models", headers={"Origin": EVIL})
    assert g.headers.get("access-control-allow-origin") in ("*", EVIL)


def test_s1_cross_site_rule():
    from foundry_router.admin_origin import cross_site, protected
    assert protected("/admin/api/x") and protected("/ui") and protected("/v1/foundry/secrets")
    assert not protected("/v1/chat/completions") and not protected("/uix")
    assert cross_site("GET", {"sec-fetch-site": "cross-site"}) == ""
    assert cross_site("POST", {"host": "r:11435", "origin": "http://r:11435"}) == ""
    assert cross_site("POST", {"host": "r:11435", "origin": "http://r:3001"})
    assert cross_site("POST", {"host": "10.0.0.2:11435", "x-forwarded-host": "foundry.lan",
                               "origin": "https://foundry.lan"}) == ""
    assert cross_site("POST", {}) == ""


# -- S2 / S5: no stored XSS through a request id or a backend's names ------------------

def test_s2_a_quoting_request_id_is_replaced(client):
    bad = "x' onmouseover='alert(1)' y='"
    r = client.get("/v1/models", headers={"X-Request-Id": bad})
    rid = r.headers["x-request-id"]
    assert rid != bad and re.fullmatch(r"[0-9a-f]{32}", rid)
    ok = client.get("/v1/models", headers={"X-Request-Id": "req-1.a:b_c"})
    assert ok.headers["x-request-id"] == "req-1.a:b_c"


def test_s2_capture_keeps_only_plain_request_ids():
    from foundry_router import request_context as rc
    rc.capture({"x-request-id": "<script>"})
    assert rc._request_id.get() != "<script>" and len(rc._request_id.get()) == 32
    rc.capture({"x-request-id": "abc-123"})
    assert rc._request_id.get() == "abc-123"
    assert rc.clean_request_id("a" * 101) == ""


def test_s2_inline_handlers_escape_their_values():
    assert not re.search(r"on[a-z]+='[^']*\$\{JSON\.stringify\(", INDEX)
    assert "const jsq = v => esc(JSON.stringify(v));" in INDEX
    esc_line = next(l for l in INDEX.splitlines() if l.startswith("const esc = "))
    assert "&#39;" in esc_line
    assert "onclick='showTrace(${jsq(q.request_id)})'" in INDEX


# -- RC-1: an error frame inside a stream is a failure, not an empty success ----------

async def test_rc1_openai_stream_error_frame_raises():
    body = ('data: {"choices":[{"delta":{"content":"par"}}]}\n\n'
            'data: {"error":{"message":"KV cache full"}}\n\n'
            'data: [DONE]\n\n')
    proto = OpenAIProtocol("http://o", None, _client(lambda r: httpx.Response(200, text=body)))
    with pytest.raises(ProtocolError, match="KV cache full"):
        await _drain(proto.chat_stream("m", [{"role": "user", "content": "hi"}]))


async def test_rc1_llamacpp_error_line_and_finish_error_raise():
    body = 'data: {"choices":[{"delta":{"content":"a"}}]}\n\nerror: {"code":500,"message":"slot crashed"}\n\n'
    proto = OpenAIProtocol("http://o", None, _client(lambda r: httpx.Response(200, text=body)))
    with pytest.raises(ProtocolError, match="slot crashed"):
        await _drain(proto.chat_stream("m", [{"role": "user", "content": "hi"}]))
    body = 'data: {"choices":[{"delta":{"content":"a"},"finish_reason":"error"}]}\n\ndata: [DONE]\n\n'
    proto = OpenAIProtocol("http://o", None, _client(lambda r: httpx.Response(200, text=body)))
    with pytest.raises(ProtocolError, match="finish_reason error"):
        await _drain(proto.chat_stream("m", [{"role": "user", "content": "hi"}]))


async def test_rc1_openai_normal_stream_still_works():
    body = ('data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n')
    proto = OpenAIProtocol("http://o", None, _client(lambda r: httpx.Response(200, text=body)))
    out = await _drain(proto.chat_stream("m", [{"role": "user", "content": "hi"}]))
    assert "".join(c.get("content") or "" for c in out) == "hello"
    assert out[-1]["done"] is True


async def test_rc1_ollama_stream_error_line_raises():
    body = (json.dumps({"message": {"content": "a"}, "done": False}) + "\n"
            + json.dumps({"error": "model runner has unexpectedly stopped"}) + "\n")
    proto = OllamaProtocol("http://ol", None, _client(lambda r: httpx.Response(200, text=body)))
    with pytest.raises(ProtocolError, match="unexpectedly stopped"):
        await _drain(proto.chat_stream("m", [{"role": "user", "content": "hi"}]))


# -- F2 / RC-11: a save that fails part-way leaves nothing behind ----------------------

def test_f2_a_mutate_that_raises_is_rolled_back(app):
    store = app.state.services.config_store
    before = json.loads(json.dumps(store.raw))

    def bad(raw):
        raw.setdefault("research", {})["model"] = "half-written"
        raise ValueError("ten is not a number")
    with pytest.raises(ValueError):
        store.save(bad)
    assert store.raw == before
    store.save(lambda raw: None)                      # the next, unrelated save
    assert (store.raw.get("research") or {}).get("model") != "half-written"
    text = store.path.read_text(encoding="utf-8")
    assert "half-written" not in text


def test_f2_a_failed_write_is_rolled_back(app, monkeypatch):
    store = app.state.services.config_store
    before = json.loads(json.dumps(store.raw))

    def boom(*_):
        raise PermissionError("held by another process")
    monkeypatch.setattr(store, "_write_raw", boom)
    with pytest.raises(PermissionError):
        store.save(lambda raw: raw.setdefault("research", {}).update(model="unsaved"))
    assert store.raw == before


def test_f2_research_post_with_a_bad_number_changes_nothing(client, app):
    store = app.state.services.config_store
    before = json.loads(json.dumps(store.raw))
    r = client.post("/admin/api/config/research",
                    json={"enabled": False, "model": "x", "max_pages_per_model": "ten"})
    assert r.status_code >= 400
    assert store.raw == before


# -- F3 / MCP-08: editing an MCP server keeps what the form does not show --------------

def test_f3_mcp_edit_keeps_headers_and_persistent_session(client, app, monkeypatch):
    store = app.state.services.config_store

    async def no_sync(*a, **k):
        return {}
    monkeypatch.setattr(app.state.services.tool_registry, "sync", no_sync)
    store.save(lambda raw: raw.__setitem__("mcp_servers", [{
        "name": "mg", "url": "http://127.0.0.1:9/mcp", "headers": {"X-Api-Key": "${MG_KEY}"},
        "persistent_session": False}]))
    # the UI's body: no headers, no persistent_session
    r = client.post("/admin/api/mcp_servers", json={
        "name": "mg", "url": "http://127.0.0.1:9/mcp", "timeout_seconds": 600})
    assert r.status_code == 200
    ent = store.raw["mcp_servers"][0]
    assert ent["headers"] == {"X-Api-Key": "${MG_KEY}"}
    assert ent["persistent_session"] is False and ent["timeout_seconds"] == 600
    # the new checkbox sets it
    client.post("/admin/api/mcp_servers", json={
        "name": "mg", "url": "http://127.0.0.1:9/mcp", "persistent_session": True})
    assert store.raw["mcp_servers"][0]["persistent_session"] is True
    assert 'id="mcp-persist"' in INDEX and "persistent_session: $(\"#mcp-persist\").checked" in INDEX


# -- F7: secrets are masked in the config views ---------------------------------------

def test_f7_config_and_mcp_list_mask_secrets(client, app, monkeypatch):
    store = app.state.services.config_store
    monkeypatch.setenv("HERMES_KEY_T", "hermes-secret-value")
    store.save(lambda raw: raw.update({
        "agents": [{"name": "h", "kind": "hermes", "url": "http://127.0.0.1:9",
                    "api_key": "${HERMES_KEY_T}", "caller_token": "caller-secret-1"}],
        "alerts": {"webhook_token": "webhook-secret-1"},
        "mcp_servers": [{"name": "mg", "url": "http://127.0.0.1:9/mcp",
                         "headers": {"Authorization": "Bearer header-secret-1"}}]}))
    text = client.get("/admin/api/config").text
    for secret in ("hermes-secret-value", "caller-secret-1", "webhook-secret-1",
                   "header-secret-1"):
        assert secret not in text
    lst = client.get("/admin/api/mcp_servers").json()["servers"][0]
    assert "header-secret-1" not in json.dumps(lst) and "Authorization" in lst["headers"]


# -- F4: a blank secret keeps the ${VAR} reference, not its value ---------------------

def test_f4_agent_save_keeps_the_raw_reference(client, app, monkeypatch):
    store = app.state.services.config_store
    monkeypatch.setenv("HERMES_KEY_T", "hermes-secret-value")
    store.save(lambda raw: raw.update({"agents": [{
        "name": "h", "kind": "hermes", "url": "http://127.0.0.1:9", "api_key": "${HERMES_KEY_T}"}]}))

    async def no_probe(*a, **k):
        return {}
    monkeypatch.setattr(app.state.services.agents, "probe", no_probe)
    client.post("/admin/api/agents", json={"name": "h", "url": "http://127.0.0.1:9", "api_key": ""})
    assert store.raw["agents"][0]["api_key"] == "${HERMES_KEY_T}"
    assert "hermes-secret-value" not in store.path.read_text(encoding="utf-8")


def test_f4_a2a_masked_echo_keeps_the_raw_reference(client, app, monkeypatch):
    store = app.state.services.config_store
    monkeypatch.setenv("PEER_TOKEN_T", "peer-secret-value")
    store.save(lambda raw: raw.update({"a2a": {"agents": [
        {"name": "peer", "url": "http://127.0.0.1:9", "token": "${PEER_TOKEN_T}"}]}}))
    r = client.post("/admin/api/a2a", json={"serve": True, "agents": [
        {"name": "peer", "url": "http://127.0.0.1:9", "token": "pe***"}]})
    assert r.status_code == 200, r.text
    assert store.raw["a2a"]["agents"][0]["token"] == "${PEER_TOKEN_T}"
    assert "peer-secret-value" not in store.path.read_text(encoding="utf-8")


# -- F1: the capture shrink and the blob clean-up never run together -------------------

def test_f1_shrink_and_sweep_exclude_each_other(tmp_path):
    from foundry_router.capture import CaptureStore
    st = CaptureStore(tmp_path / "capture.sqlite")
    # a sweep is running: the shrink is refused, and so is a second sweep
    st._maint.acquire()
    try:
        st.sweep = {"state": "running"}
        assert st.compact_start()["state"] == "skipped"
        assert st._compactor is None                       # no thread was started
        st.sweep = {"state": "idle"}
        assert st.compact()["state"] == "skipped"          # held by the other job
        assert st.sweep_blobs()["state"] == "skipped"
    finally:
        st._maint.release()
    # free again: both run
    assert st.sweep_blobs()["state"] != "skipped"
    assert st.compact()["state"] != "skipped"


# -- MCP-01: gateway admin tools are neither listed nor callable on the aggregator ----

async def test_mcp01_gateway_admin_tools_cannot_be_called_by_name():
    from tests.test_mcp_aggregator import _agg, _tool
    tools = [_tool("mcp-add", "gw", "mcp-add"), _tool("mcp-exec", "gw", "mcp-exec"),
             _tool("gw2_mcp-add", "gw2", "mcp-add"), _tool("search", "gw", "search")]
    agg, svc = _agg(tools)
    assert {t.name for t in agg._visible_tools(None)} == {"search"}
    for name in ("mcp-add", "mcp-exec", "gw2_mcp-add"):
        with pytest.raises(ValueError, match="unknown MCP tool"):
            await agg._dispatch_rich(name, {"ref": "x"}, None)
        with pytest.raises(ValueError):
            await agg._dispatch_rich(name, {}, {"gw", "gw2"})
    assert svc.mcp.calls == []


# -- MCP-02: a JSON-RPC error or another server's save keeps the shared session -------

def test_mcp02_error_replies_are_told_apart_from_a_dead_connection():
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    from foundry_router.tools.mcp_client import _is_error_reply
    assert _is_error_reply(McpError(ErrorData(code=-32602, message="bad arguments")))
    assert not _is_error_reply(McpError(ErrorData(code=-32000, message="Connection closed")))
    assert not _is_error_reply(McpError(ErrorData(code=408, message="timed out")))
    assert not _is_error_reply(ConnectionError("refused"))


async def test_mcp02_saving_one_server_keeps_the_others_sessions():
    from foundry_router.config import MCPServerConfig
    from foundry_router.tools.mcp_client import MCPManager
    resets = []

    class H:
        def __init__(self, n):
            self.n = n

        def retire(self):
            resets.append(self.n)
    a = MCPServerConfig(name="a", url="http://127.0.0.1:9/a")
    b = MCPServerConfig(name="b", url="http://127.0.0.1:9/b")
    m = object.__new__(MCPManager)
    m.servers = {"a": a, "b": b}
    loop = __import__("asyncio").get_running_loop()
    m._holders = {("a", loop): H("a"), ("b", loop): H("b")}
    b2 = MCPServerConfig(name="b", url="http://127.0.0.1:9/b", timeout_seconds=900)
    m.set_servers([a, b2])
    await __import__("asyncio").sleep(0)
    assert resets == ["b"] and list(m._holders) == [("a", loop)]
    m.set_servers([b2])                                    # a removed: its session goes
    await __import__("asyncio").sleep(0)
    assert resets == ["b", "a"] and m._holders == {}


# -- UIUX-01 / UIUX-05: a blank or bad number never means "everything" -----------------

def test_uiux01_data_clear_refuses_a_negative_or_bad_cutoff(client):
    for bad in (-30, "3o"):
        r = client.post("/admin/api/data/clear", json={"table": "event_log", "older_than_days": bad})
        assert r.status_code == 400, bad
    assert "+ans || 0" not in INDEX
    assert "Delete ALL rows of ${b.dataset.t}? This cannot be undone." in INDEX


def test_uiux05_subscription_limit_must_be_1_to_100(client, app):
    for bad in (0, "", 101, "x"):
        r = client.post("/admin/api/config/subscription_usage", json={"limit_pct": bad})
        assert r.status_code == 400, bad
    r = client.post("/admin/api/config/subscription_usage", json={"limit_pct": 80})
    assert r.status_code == 200
    assert app.state.services.config_store.config.subscription_usage.limit_pct == 80
    assert "limit_pct: +$(\"#su-limit\").value" not in INDEX


# -- UIUX-02 / 04 / 06 / 03 / 15: deletes confirm, failures show, toasts are heard ------

def test_uiux02_hard_deletes_ask_first():
    for call in ('api("personas/delete"', 'api("mcp_servers/delete"',
                 'api("eval/prompts/delete"', 'api("devlog/clear"',
                 'api("models/named_benchmark/delete"'):
        i = INDEX.index(call)
        assert "confirm(" in INDEX[max(0, i - 400):i], call
    assert '"Persona deleted")' in INDEX and "const run = (p, msg = \"Saved\")" in INDEX


def test_uiux04_06_unhandled_failures_and_toasts_are_announced():
    assert 'window.addEventListener("unhandledrejection"' in INDEX
    assert '<div id="toast" role="status" aria-live="polite"></div>' in INDEX
    assert 't.setAttribute("role", isErr ? "alert" : "status")' in INDEX


def test_uiux03_group_controls_ties_labels_to_fields():
    i = INDEX.index("function groupControls")
    body = INDEX[i:i + 3500]
    assert "lab.htmlFor = field.id" in body
    assert "var(--mono)" not in INDEX and "var(--border, #333)" not in INDEX


# -- RC-3: a call cancelled during the optional re-check gives its slot back ----------

async def test_rc3_cancel_during_recheck_releases_the_slot():
    import asyncio
    from types import SimpleNamespace
    from foundry_router.pool.internal import InternalPool
    from foundry_router.pool.caching import Book
    pool = InternalPool.__new__(InternalPool)
    pool.ledger, pool.book = None, Book()
    s = SimpleNamespace(config=SimpleNamespace(name="b"), busy=0, failing_live=False)
    released, settled = [], []
    pool._candidates = lambda model: [s]
    pool._inflight_enter = lambda *a: 1
    pool._inflight_exit = lambda *a, **k: None

    async def reserve(*a):
        return 7
    async def acquire(st):
        return None
    async def slow_recheck(st, eid):
        await asyncio.sleep(10)
    pool._reserve = reserve
    pool._acquire = acquire
    pool._recheck_optional = slow_recheck
    pool._release = lambda st: released.append(st)
    pool._settle = lambda eid, status, *a, **k: settled.append((eid, status))
    task = asyncio.create_task(pool.chat("m", [{"role": "user", "content": "hi"}]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released == [s] and settled == [(7, "released")] and s.busy == 0


# -- S3: the operator chat cannot reach key scopes, commands, secrets or backups ------

def test_s3_chat_admin_calls_refuse_privilege_paths():
    from foundry_router.chat_router_tools import _admin_path_problem
    for method, path in (("PATCH", "/admin/api/setup/clients/coord"),
                         ("DELETE", "/admin/api/setup/clients/coord"),
                         ("POST", "/admin/api/setup/client_auth"),
                         ("POST", "/admin/api/code-checks"),
                         ("POST", "/admin/api/secrets"),
                         ("POST", "/admin/api/backup"),
                         ("POST", "/admin/api/backup/restore/upload"),
                         ("POST", "/admin/api/mcp_servers"),
                         ("POST", "/admin/api/gateway/add"),
                         # v0.181.335: users, sign-in, the allow-list, whole-config restores
                         ("POST", "/admin/api/users/pins/remove"),
                         ("POST", "/admin/api/users"),
                         ("POST", "/admin/api/users/victor/delete"),
                         ("POST", "/admin/api/config/users_auth"),
                         ("POST", "/admin/api/config/versions/12/restore")):
        assert "not available from the chat" in _admin_path_problem(path, method), path
    from foundry_router.chat_router_tools import ChatError, plan_config
    from types import SimpleNamespace
    svc = SimpleNamespace(config_store=SimpleNamespace(raw={}))
    for p in ("users_auth.allowlist", "users_auth.enabled", "git_servers.mirror_hosts"):
        with pytest.raises(ChatError, match="never through the chat"):
            plan_config(svc, {p: []})
    # what the chat is for still works
    for method, path in (("POST", "/admin/api/setup/limits"),
                         ("POST", "/admin/api/mcp_servers/toggle"),
                         ("POST", "/admin/api/config/subscription_usage")):
        assert _admin_path_problem(path, method) == "", path


# -- CR-4: the same adapter error tick after tick blocks the task ----------------------

def test_cr4_repeated_adapter_error_blocks_and_releases():
    from types import SimpleNamespace
    from foundry_coordinator import states as S
    from foundry_coordinator.adapters.project import AdapterError
    from foundry_coordinator.engine import Coordinator
    c = object.__new__(Coordinator)
    row = {"task_id": "T1", "state": S.VERIFYING, "verification_id": None}
    released, stopped, blocked = [], [], []
    c.store = SimpleNamespace(task=lambda pid, tid: row,
                              release=lambda pid, tid, *a: released.append(tid))
    c._stop = lambda P, t, to, ev, cls="", **f: stopped.append((to, ev))
    c._block = lambda P, t, why: blocked.append(why)
    P = SimpleNamespace(id="game")
    err = AdapterError("no plan for T1")
    for _ in range(Coordinator.ADAPTER_ERROR_TICKS - 1):
        c._repeated_adapter_error(P, row, err)
    assert not stopped
    c._repeated_adapter_error(P, row, ValueError("other"))     # a different error resets
    for _ in range(Coordinator.ADAPTER_ERROR_TICKS - 1):
        c._repeated_adapter_error(P, row, err)
    assert not stopped
    c._repeated_adapter_error(P, row, err)
    assert released == ["T1"] and stopped[0][0] == S.BLOCKED
    assert stopped[0][1]["verification_id"] and "no plan for T1" in stopped[0][1]["blocker"]
    # CLOSING blocks through _block; READY and others are left to their own handling
    row["state"] = S.CLOSING
    for _ in range(Coordinator.ADAPTER_ERROR_TICKS):
        c._repeated_adapter_error(P, row, err)
    assert len(blocked) == 1
    row["state"] = S.APPROVED
    for _ in range(Coordinator.ADAPTER_ERROR_TICKS + 2):
        c._repeated_adapter_error(P, row, err)
    assert len(blocked) == 1 and len(stopped) == 1
    S.check(S.VERIFYING, S.BLOCKED, stopped[0][1])           # the evidence is accepted


# -- TD-1: the AU Studio-MCP preflight reads kilo.jsonc like every other reader -------

def test_td1_kilo_mcp_studio_reads_a_bom_and_keeps_strings(tmp_path):
    from foundry_coordinator.projects.animaluprising.adapter import _kilo_mcp_studio
    p = tmp_path / "kilo.jsonc"
    # v0.181.298: both Studio servers are required (official + robloxstudio-mcp)
    p.write_text('\ufeff{ // PowerShell 5.1 writes a BOM\n "mcp": {"roblox-studio": '
                 '{"command": ["x,}"], }, "robloxstudio-mcp": {},},}', encoding="utf-8")
    ok, detail = _kilo_mcp_studio(str(p))
    assert ok and detail == "configured: roblox-studio, robloxstudio-mcp"
