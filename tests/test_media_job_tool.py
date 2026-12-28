"""Item 5 of the 5.29 router prompt, and round 18's R18.2 (a fresh chat checked another
chat's job, and the reply was that check's raw report).

* persona switch media_job_tool: Media_Gen's media_check_job / media_list_jobs become
  check_media_job, whose job_id is an enum of the jobs this conversation got;
* main-model mode: an identical repeated tool call no longer ends the turn with the raw
  tool result; the model is asked for its answer from what it has."""
import asyncio
import json
from types import SimpleNamespace

from foundry_router import media_job_tool, request_context
from foundry_router.pool.protocols import ChatResult
from foundry_router.tools.mcp_client import ToolResult
from foundry_router.tools.sync import ToolDef
from tests.test_worker_tools import _make, _tool

JID = "0123456789ab"
OTHER = "fedcba987654"


def _td(name, server="Media_Gen", props=None):
    return ToolDef(name=name, kind="mcp", description="", server=server, mcp_tool=name,
                   parameters={"type": "object", "properties": props or {}})


class _DB:
    """Just enough of Database for the conversation-jobs table."""

    def __init__(self, tmp_path):
        from foundry_router.db import Database
        self.db = Database(tmp_path / "j.sqlite")


def _in(conv, fn, *a, **kw):
    tok = request_context.set_conversation(conv)
    try:
        return fn(*a, **kw)
    finally:
        request_context._conversation.reset(tok)


def _rich(text):
    return ToolResult([{"type": "text", "text": text}])


def test_the_job_tools_are_swapped_and_the_enum_holds_only_this_chats_jobs(tmp_path):
    svc = _DB(tmp_path)
    tools = [_td("create_comic"), _td("media_check_job"), _td("media_list_jobs"),
             _td("search", server="searxng")]
    persona = {"media_job_tool": 1}
    # a fresh chat: no job of its own, so no check tool at all
    got = _in("f-fresh", media_job_tool.apply, svc, persona, tools)
    assert [t.name for t in got] == ["create_comic", "search"]
    # this chat queued a comic; a listing and a check of another job are not its jobs
    _in("f-chat-a", media_job_tool.record, svc, "Media_Gen", "create_comic",
        _rich(f"job_id: {JID}\nSTATUS: queued"))
    _in("f-chat-a", media_job_tool.record, svc, "Media_Gen", "media_list_jobs",
        ToolResult([{"type": "text", "text": "list"}], {"jobs": [{"job_id": OTHER, "status": "running"}]}))
    _in("f-chat-a", media_job_tool.record, svc, "Media_Gen", "media_check_job",
        _rich(f"job_id: {OTHER}\nSTATUS: running"))
    got = _in("f-chat-a", media_job_tool.apply, svc, persona, tools)
    assert [t.name for t in got] == ["create_comic", "search", "check_media_job"]
    assert got[-1].parameters["properties"]["job_id"]["enum"] == [JID]
    assert got[-1].server == media_job_tool.SERVER
    # another chat still sees nothing; the switch off leaves the list alone
    assert "check_media_job" not in [t.name for t in _in("f-chat-b", media_job_tool.apply,
                                                         svc, persona, tools)]
    assert _in("f-chat-a", media_job_tool.apply, svc, {"media_job_tool": 0}, tools) == tools


def test_an_invented_id_is_refused_and_a_real_one_is_checked_once(tmp_path, monkeypatch):
    from foundry_router import tool_media
    calls = []

    async def fake_run_tool(svc, mcp, server, tool, args, *, sink, persona=None, progress=None):
        calls.append((server, tool, args))
        return _rich(f"job_id: {JID}\nSTATUS: done")
    monkeypatch.setattr(tool_media, "run_tool", fake_run_tool)
    monkeypatch.setattr(tool_media, "_check_waits", lambda s, server, t: True)
    svc = SimpleNamespace(db=_DB(tmp_path).db, config_store=SimpleNamespace(
        config=SimpleNamespace(media=SimpleNamespace(job_check_tool="media_check_job"))))
    _in("f-chat-a", media_job_tool.record, svc, "Media_Gen", "create_comic",
        _rich(f"job_id: {JID}\nSTATUS: queued"))

    def go(conv, jid):
        tok = request_context.set_conversation(conv)
        try:
            return asyncio.run(media_job_tool.run(svc, None, {"job_id": jid}, sink=[]))
        finally:
            request_context._conversation.reset(tok)
    bad = go("f-chat-a", OTHER)
    assert "is not a job from this conversation" in bad.text and JID in bad.text
    assert "is not a job from this conversation" in go("f-chat-b", JID).text   # another chat
    assert calls == []
    ok = go("f-chat-a", JID)
    assert "STATUS: done" in ok.text
    assert calls == [("Media_Gen", "media_check_job", {"job_id": JID, "wait_seconds": 10})]


def test_the_registry_offers_it_for_a_persona_with_the_switch(tmp_path):
    from foundry_router.db import Database
    from foundry_router.registry.models_db import ModelRegistry
    from foundry_router.tools.sync import ToolRegistry
    db = Database(tmp_path / "r.sqlite")
    reg = ToolRegistry(db, ModelRegistry(db), SimpleNamespace(servers={}))
    for n in ("create_comic", "media_check_job", "media_list_jobs"):
        reg.tools[f"Media_Gen_{n}"] = ToolDef(name=f"Media_Gen_{n}", kind="mcp", description="",
                                              parameters={"type": "object", "properties": {}},
                                              server="Media_Gen", mcp_tool=n)
    _in("f-chat-a", media_job_tool.record, SimpleNamespace(db=db), "Media_Gen", "create_comic",
        _rich(f"job_id: {JID}\nSTATUS: queued"))
    persona = {"preferred_mcp_tools": json.dumps(["Media_Gen"]), "media_job_tool": 1}
    names = [t.name for t in _in("f-chat-a", reg.mcp_tools_for_persona, persona)]
    assert names == ["Media_Gen_create_comic", "check_media_job"]
    assert reg.get("check_media_job").server == media_job_tool.SERVER
    persona["media_job_tool"] = 0
    assert len(_in("f-chat-a", reg.mcp_tools_for_persona, persona)) == 3


async def test_main_mode_repeated_call_asks_the_model_for_its_answer(tmp_path):
    """R18.2: the repeated check's raw report was the whole reply."""
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        _tool("searxng_web_search", query="x"),               # identical: not run again
        ChatResult(content="The search says Foundry Router is an LLM router."),
    ])
    failed = []
    tools = [runner.tool_registry.get("searxng_web_search")]
    effective = runner.guardrails.effective(ctx.persona)
    events = [ev async for ev in runner._worker_tool_loop(ctx, "worker", tools, effective,
                                                         on_fail=failed.append)]
    answers = [ev.text for ev in events if ev.kind == "answer"]
    assert len(mcp.calls) == 1 and not failed
    assert answers == ["The search says Foundry Router is an LLM router."]
    assert pool.tool_passes[-1] is False                       # the last call offered no tools


async def test_main_mode_repeated_call_with_no_answer_says_what_the_text_is(tmp_path):
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        _tool("searxng_web_search", query="x"),
        ChatResult(content=""),
    ])
    tools = [runner.tool_registry.get("searxng_web_search")]
    effective = runner.guardrails.effective(ctx.persona)
    events = [ev async for ev in runner._worker_tool_loop(ctx, "worker", tools, effective,
                                                         on_fail=[].append)]
    answer = [ev.text for ev in events if ev.kind == "answer"][0]
    assert answer.startswith("I stopped checking because the same check came back twice")
    assert "search result: foundry router" in answer


def test_the_persona_switch_is_a_setting(client):
    def chat():
        return next(p for p in client.get("/admin/api/personas").json()["personas"]
                    if p["virtual_name"] == "Foundry-Chat")
    r = client.post("/admin/api/personas", json={"virtual_name": "Foundry-Chat", "media_job_tool": 1})
    assert r.status_code == 200, r.text
    assert chat()["media_job_tool"] == 1
    r = client.post("/admin/api/personas", json={"virtual_name": "Foundry-Chat", "media_job_tool": "yes"})
    assert r.status_code == 400 or chat()["media_job_tool"] in (0, 1)
    client.post("/admin/api/personas", json={"virtual_name": "Foundry-Chat", "media_job_tool": 0})
    assert chat()["media_job_tool"] == 0


# -- item 6: Media_Gen core tools up front for a small model -----------------------------

def test_core_mode_cuts_only_media_gens_tools(tmp_path):
    from foundry_router import tool_finder
    from foundry_router.db import Database
    from foundry_router.registry.models_db import ModelRegistry
    from foundry_router.tools.sync import ToolRegistry
    db = Database(tmp_path / "c.sqlite")
    reg = ToolRegistry(db, ModelRegistry(db), SimpleNamespace(servers={}))
    mg = ["media_status", "generate_image", "create_comic", "build_vehicle", "media_list_jobs",
          "media_check_job", "create_private_image"]
    for n in mg:
        reg.tools[f"Media_Gen_{n}"] = ToolDef(name=f"Media_Gen_{n}", kind="mcp", description="",
                                              parameters={"type": "object", "properties": {}},
                                              server="Media_Gen", mcp_tool=n)
    reg.tools["searxng_search"] = ToolDef(name="searxng_search", kind="mcp", description="",
                                          parameters={"type": "object", "properties": {}},
                                          server="searxng", mcp_tool="search")
    persona = {"preferred_mcp_tools": json.dumps(["*"]), "mcp_tool_mode": "core"}
    names = [t.mcp_tool for t in reg.mcp_tools_for_persona(persona)]
    assert names == ["media_status", "generate_image", "build_vehicle", "media_check_job", "search"]
    reg.core_source = lambda: ["generate_image"]
    assert [t.mcp_tool for t in reg.mcp_tools_for_persona(persona)] == ["generate_image", "search"]
    assert len(tool_finder.CORE_TOOLS) <= 15 and "build_vehicle" in tool_finder.CORE_TOOLS
    persona["mcp_tool_mode"] = None
    assert len(reg.mcp_tools_for_persona(persona)) == len(mg) + 1


def test_core_mode_and_the_core_list_are_settings(client):
    r = client.post("/admin/api/personas", json={"virtual_name": "Foundry-Chat", "mcp_tool_mode": "core"})
    assert r.status_code == 200, r.text
    got = next(p for p in client.get("/admin/api/personas").json()["personas"]
               if p["virtual_name"] == "Foundry-Chat")
    assert got["mcp_tool_mode"] == "core"
    client.post("/admin/api/personas", json={"virtual_name": "Foundry-Chat", "mcp_tool_mode": None})
    r = client.post("/admin/api/config/media", json={"core_tools": "generate_image, build_vehicle"})
    assert r.json()["media"]["core_tools"] == ["generate_image", "build_vehicle"]
    many = ", ".join(f"t{i}" for i in range(16))
    assert client.post("/admin/api/config/media", json={"core_tools": many}).status_code == 400


def test_a_new_database_always_gets_its_table(tmp_path):
    """v0.181.312: _ensure keyed by id(db) skipped a new database that reused a collected one's
    id (the gate failed one of these tests at random)."""
    from foundry_router.db import Database
    for i in range(3):
        db = Database(tmp_path / f"r{i}.sqlite")
        media_job_tool._ensure(db)
        assert db.query("SELECT name FROM sqlite_master WHERE name='mg_conv_jobs'")
        del db
