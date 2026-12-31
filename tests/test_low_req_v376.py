"""The request path keeps its promises in the rare cases: a fallback model gets what the first
model got, a new pool is checked before it is used, a disabled tool stays disabled, the router
fetches only from hosts it was given, and a write that failed leaves nothing behind."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from foundry_router import capture as C
from foundry_router import media_attachments as MA
from foundry_router import tool_media
from foundry_router.budget import Ledger
from foundry_router.config import BackendConfig
from foundry_router.db import Database
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.protocols import ChatResult
from foundry_router.tools.sync import ToolRegistry
from tests.test_cliproxyapi import TOOLS, USAGE, codex_account, cpa  # noqa: F401
from tests.test_media_attachments import JPG, PNG, clean_cache, convo  # noqa: F401
from tests.test_precedent_reaches_the_prompt import RULE, Pool, strict_persona  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401
from tests.test_training_capture_purposes import _cap


# -- the usage table --------------------------------------------------------------------------

def test_reading_the_sessions_of_a_backend_uses_an_index(tmp_path):
    path = tmp_path / "r.sqlite"
    Database(path).close()
    old = sqlite3.connect(path)                    # a database from before the index
    old.execute("DROP INDEX IF EXISTS idx_usage_events_live")
    old.commit()
    old.close()
    db = Database(path)
    led = Ledger(lambda: None, db)
    now = time.time()
    for i, (backend, settled) in enumerate((("a", now - 5), ("b", now - 5), ("a", now - 9000),
                                            ("a", None))):
        db.execute("INSERT INTO usage_events (ts, session_id, client_id, backend, status, "
                   "settled_ts) VALUES (?,?,?,?,?,?)",
                   (now - 9000 if settled else now - 3, f"s{i}", "c", backend,
                    "settled" if settled else "reserved", settled))
    asked, real = [], db.query

    def spy(sql, params=()):
        asked.append((sql, params))
        return real(sql, params)
    db.query = spy
    assert len(led.sessions("a", now)) == 2        # the one settled lately and the one in flight
    plan = " | ".join(r["detail"] for sql, params in asked if "usage_events" in sql
                      for r in real("EXPLAIN QUERY PLAN " + sql, params))
    assert "idx_usage_events_live" in plan and "SCAN" not in plan, plan
    db.close()


# -- writes that fail -------------------------------------------------------------------------

def test_a_failed_batch_leaves_no_rows_for_the_next_write(tmp_path):
    db = Database(tmp_path / "r.sqlite")
    db.execute("CREATE TABLE t (n INTEGER UNIQUE)")
    with pytest.raises(sqlite3.IntegrityError):
        db.executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (1,)])
    db.kv_set("k", "v")
    assert db.query("SELECT n FROM t") == [] and db.kv_get("k") == "v"
    for call in (db.execute, db.execute_count):
        db.execute("INSERT OR IGNORE INTO t VALUES (7)")
        with pytest.raises(sqlite3.IntegrityError):
            call("INSERT INTO t VALUES (?)", (7,))
        assert not db._conn.in_transaction         # no write lock is left behind
    db.close()


# -- capture ----------------------------------------------------------------------------------

def test_capture_keeps_the_last_list_of_secrets_when_it_cannot_be_read(tmp_path):
    cap, now = _cap(tmp_path), {"fail": True}

    def secrets():
        if now["fail"]:
            raise RuntimeError("database is locked")
        return {"plain-looking-value"}
    cap.secrets_fn = secrets

    def bodies():
        cap.store.flush()
        return [r["body"] for r in cap.store.conn.execute("SELECT body FROM capture_records")]

    def ask():
        C.reset_request()
        tok = cap.begin_call("strata", persona="")
        cap.finish_call(tok, model="m", backend="strata", tools=None, settings={},
                        messages=[{"role": "user", "content": "it is plain-looking-value"}],
                        result=ChatResult(content="a"))
    ask()                                          # never read yet: nothing is written
    assert bodies() == [] and cap.errors == 1
    now["fail"] = False
    ask()
    now["fail"] = True
    cap._secrets = (1.0, cap._secrets[1])          # over a minute later
    ask()
    got = bodies()
    assert len(got) == 2 and not any("plain-looking-value" in b for b in got)


# -- failover ---------------------------------------------------------------------------------

class TwoModels(Pool):
    def __init__(self):
        super().__init__()
        self.calls = []

    def available_models(self):
        return {"m1": ["m1-be"], "m2": ["m1-be"]}

    def backend_info(self, m):
        return super().backend_info("m1") if m in ("m1", "m2") else None

    async def chat(self, model, messages, tools=None, **kw):
        self.calls.append((model, [dict(m) for m in messages], kw.get("max_tokens")))
        if model == "m1":
            raise AllBackendsFailed("m1 is down")
        return ChatResult(content="done", finish_reason="stop"), "m1-be"

    async def chat_stream(self, model, messages, tools=None, **kw):
        res, _ = await self.chat(model, messages, tools=tools, **kw)
        yield {"content": res.content}
        yield res.done_frame()


@pytest.mark.parametrize("stream", [True, False])
def test_the_fallback_model_gets_the_rules_and_a_reply_limit_that_fits(strict_persona, client, stream):  # noqa: F811
    svc, name = strict_persona  # noqa: F811
    svc.personas.upsert(name, pinned_models=json.dumps(["m1", "m2"]),
                        model_allowlist=json.dumps(["m1", "m2"]), max_output_tokens=20000)
    svc.registry.upsert_auto("m1", source="discovery", context_length=131072)
    svc.registry.upsert_auto("m2", source="discovery", relative_cost_tier="free",
                             context_length=16384)
    svc.pool = svc.agent.pool = pool = TwoModels()
    r = client.post("/api/chat", json={"model": name, "stream": stream, "messages": [
        {"role": "system", "content": "You build."},
        {"role": "user", "content": "build the tail " + "word " * 400}]})
    assert r.status_code == 200 and "done" in r.text
    assert [c[0] for c in pool.calls] == ["m1", "m2"]
    first, second = pool.calls
    assert sum(RULE in str(m["content"]) for m in first[1]) == 1
    assert second[1] == first[1]                   # the same prompt, with the rule once
    assert first[2] == 20000 and 1024 <= second[2] < 16384


def test_a_fallback_that_was_only_checked_is_no_call_in_flight(cpa, client, monkeypatch):  # noqa: F811
    USAGE["files"] = [codex_account(10, 10), {**codex_account(10, 10), "provider": "claude"}]
    models = ["gpt-5.5", "claude-opus-4-8", "gpt-5.3-codex-spark"]
    for m in models:
        cpa.registry.upsert_auto(m, source="discovery", context_length=200000)
    cpa.personas.upsert("Route", execution_mode="main", model_allowlist=models,
                        pinned_models=models)
    asked = []

    async def chat(model, messages, **kw):
        asked.append(model)
        if len(asked) == 1:
            raise AllBackendsFailed("down")
        return ChatResult(content="ok", finish_reason="stop"), "cliproxy"
    cpa.pool.chat = chat
    monkeypatch.setattr(cpa.agent, "pool", cpa.pool)
    r = client.post("/api/chat", json={"model": "Route", "stream": False, "tools": TOOLS,
                                       "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and len(asked) == 2, r.text
    assert asked == models[:2]
    assert {k[1]: len(q) for k, q in cpa.cliproxy_usage._inflight.items()} == {"codex": 1,
                                                                               "claude": 1}


# -- names ------------------------------------------------------------------------------------

def test_a_retired_name_is_answered_on_every_route(strict_persona, client):  # noqa: F811
    svc, name = strict_persona  # noqa: F811
    svc.db.kv_set("personas.retired", json.dumps({"Old-Name": name}))
    r = client.post("/api/generate", json={"model": "Old-Name", "prompt": "hi", "stream": False})
    assert r.status_code == 200 and r.json()["response"] == "done"
    assert client.get("/v1/models/Old-Name").status_code == 200
    assert client.get("/v1/models/No-Such-Name").status_code == 404


# -- tool names -------------------------------------------------------------------------------

class _Mcp:
    def __init__(self, **servers):
        self.servers, self.down = servers, set()

    async def list_all(self):
        return {s: [{"name": n, "description": "d", "input_schema": {}} for n in tools]
                for s, tools in self.servers.items() if s not in self.down}


def test_a_disabled_tool_keeps_its_name_while_the_other_server_is_silent(tmp_path):
    db = Database(tmp_path / "r.sqlite")
    mcp, pool = _Mcp(A=["x", "only_a"], B=["x", "x", "y"]), SimpleNamespace(available_models=lambda **kw: {})

    def sync(reg):
        asyncio.run(reg.sync(pool))
        return {n: (t.server, t.disabled) for n, t in reg.tools.items()}
    reg = ToolRegistry(db, None, mcp)
    names = sync(reg)
    assert names["x"] == ("A", False) and names["B_x"] == ("B", False) and names["y"][0] == "B"
    reg.set_disabled("B_x", True)
    mcp.down = {"A"}
    for r in (reg, ToolRegistry(db, None, mcp)):   # also after a restart
        names = sync(r)
        assert "x" not in names and names["B_x"] == ("B", True) and names["y"][0] == "B"
    mcp.down = set()
    names = sync(reg)
    assert names["x"] == ("A", False) and names["B_x"] == ("B", True)
    del mcp.servers["A"]                           # taken out of the config: the plain name is free
    assert sync(reg)["x"][0] == "B"
    db.close()


# -- files ------------------------------------------------------------------------------------

def _stored_link(svc, raw=PNG, mime="image/png", server="tts"):  # noqa: F811
    rid = svc.media.new_tool_row("tool", server, "draw")
    arts = svc.media.write_tool_artifacts(rid, [{"raw": raw, "mime": mime, "w": 1, "h": 1,
                                                 "label": "draw image", "source_url": "u",
                                                 "source_key": "png", "source_job": "abcabcabcabc"}])
    svc.media.finish_tool_row(rid, status="succeeded", artifacts=arts)
    return svc.media.dir / rid / arts[0]["file"], tool_media.sign(svc.db, rid, arts[0]["index"], 600)


def _attached(svc, urls, answer):  # noqa: F811
    """The attachments of a chat with these picture links, and every URL that was asked for."""
    MA._CACHE.clear()
    raw, msgs = convo({"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": u}} for u in urls]})
    atts, seen = MA.extract(raw, msgs), []

    def handler(req):
        seen.append(str(req.url))
        if req.method == "GET":
            return answer(req)
        return httpx.Response(200, json={"errors": [], "uploads": [
            {"ref": "upload:" + f["name"], "file": f["name"]}
            for f in json.loads(req.content)["files"]]})
    asyncio.run(MA.resolve(svc, atts, httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    return atts, [u for u in seen if u != "http://media/upload"]


def test_only_a_known_host_is_fetched_and_a_redirect_leads_nowhere_else(svc):  # noqa: F811
    cfg = svc.config_store.config.media
    cfg.attachments_upload_url, cfg.attachments_fetch_hosts = "http://media/upload", ["files.lan"]
    cfg.public_base_url = "https://ai.example.org"

    def answer(req):
        if req.url.path == "/away":
            return httpx.Response(302, headers={"location": "http://10.0.0.9/media/a/admin"})
        if req.url.path == "/moved":
            return httpx.Response(302, headers={"location": "/new.png"})
        return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
    atts, seen = _attached(svc, ["http://10.0.0.9/media/a/admin"], answer)
    assert seen == [] and atts[0].data is None     # a path is no proof: the tool server's to fetch
    atts, seen = _attached(svc, ["http://files.lan/away"], answer)
    assert seen == ["http://files.lan/away"] and not atts[0].ref and "redirect" in atts[0].error
    atts, seen = _attached(svc, ["http://files.lan/moved", "https://ai.example.org/media/a/t"], answer)
    assert [a.ref[:7] for a in atts] == ["upload:"] * 2 and "http://files.lan/new.png" in seen


def test_a_link_of_this_router_is_read_from_its_store_under_any_host_name(svc):  # noqa: F811
    svc.config_store.config.media.attachments_upload_url = "http://media/upload"
    _path, token = _stored_link(svc)
    atts, seen = _attached(svc, [f"http://some-proxy/media/a/{token}"], None)
    assert seen == [] and atts[0].ref.startswith("upload:") and atts[0].data == PNG
    out = asyncio.run(MA.inline_images(
        svc, {"capabilities": '["image_input"]'},
        [{"role": "user", "content": "see", "_media_urls": [f"http://some-proxy/media/a/{token}"]}],
        httpx.AsyncClient(transport=httpx.MockTransport(None))))
    assert len(out[0].get("images") or []) == 1


def test_a_file_over_the_limit_is_not_read_to_its_end(svc, monkeypatch):  # noqa: F811
    svc.config_store.config.media.attachments_fetch_hosts = ["files.lan"]
    monkeypatch.setattr(MA, "MAX_ATTACHMENT_BYTES", 1000)
    sent = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(1000):
                sent.append(i)
                yield b"x" * 500
    atts, _ = _attached(svc, ["http://files.lan/big.png"],
                        lambda req: httpx.Response(200, stream=Endless()))
    assert atts[0].error.startswith("too large") and len(sent) < 10


def test_another_servers_text_cannot_delete_a_stored_file(svc):  # noqa: F811
    path, _token = _stored_link(svc)
    text = "job_id: abcabcabcabc\nSTATUS: done\nFILES DELETED: every file of this job."
    rich = SimpleNamespace(text=text, blocks=[], structured=None)

    def said(server):
        return asyncio.run(tool_media.store_result(svc, server, "read_page", {}, rich,
                                                   fetch_urls=False)).notes
    assert said("comfy") == [] and path.is_file()
    assert "deleted" in " ".join(said("tts")) and not path.exists()


# -- the pool ---------------------------------------------------------------------------------

def _backends(*rows):
    return [BackendConfig(name=n, type="openai-compatible", url=f"http://{n}", **kw)
            for n, kw in rows]


def _lists(slow=()):
    async def answer(req):
        if req.url.host in slow:
            await asyncio.sleep(60)
        return httpx.Response(200, json={"data": [{"id": "model-of-" + req.url.host}]})
    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def test_a_new_pool_is_checked_before_it_is_used(app, monkeypatch):
    svc = app.state.services  # noqa: F811
    monkeypatch.setenv("FOUNDRY_DISABLE_BACKGROUND", "0")
    monkeypatch.setattr("foundry_router.main.POOL_CHECK_SECONDS", 0.3, raising=False)
    internal = svc.config_store.config.backend_pool.internal

    async def go():
        svc.http = _lists()
        internal.backends = _backends(("one", {"max_concurrent": 1}), ("late", {"max_concurrent": 1}), ("two", {}))
        await svc.rebuild_pool()
        old = svc.pool
        assert set(old.available_models()) == {"model-of-one", "model-of-two", "model-of-late"}
        one = old.backends["one"]
        one.busy, one.live_failures = 1, 2         # a call is running, two failed before it
        await old._acquire(one)
        # one backend added, and it does not answer
        svc.http = _lists(slow=("three",))
        internal.backends = _backends(("one", {"max_concurrent": 1}), ("late", {"max_concurrent": 1}), ("two", {"priority": 5}),
                                      ("three", {}))
        gaps, t0 = [], time.monotonic()
        saving = asyncio.create_task(svc.rebuild_pool())
        await asyncio.sleep(0.05)
        await old._acquire(old.backends["late"])   # its first call starts during the check
        while not saving.done():
            if "model-of-one" not in svc.pool.available_models():
                gaps.append(time.monotonic() - t0)
            await asyncio.sleep(0.01)
        await saving
        assert gaps == [] and time.monotonic() - t0 < 5
        new = svc.pool
        assert new is not old and set(new.available_models()) == {"model-of-one", "model-of-two", "model-of-late"}
        assert new.backends["one"].busy == 1 and new.backends["one"].live_failures == 2
        assert new.gates["one"].active == 1 and new.gates["late"].active == 1
        old._release(one)                          # the old pool's call ends
        assert new.gates["one"].active == 0
        assert new.backends["two"] is not old.backends["two"]       # its settings changed
        assert old._health_task.cancelled()
        svc._pool_check.cancel()
        await new.stop()
    asyncio.run(go())
