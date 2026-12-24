"""v0.181.389: the smaller points of a persona's fixed model list on the router model's path.

For a persona with a model list that the router model is not on:
- an answer asked for with the last result forwards the LAST result, also a tool's that came
  after a model spoke;
- a question of the router model's own is not sent, and what the persona's model said is the
  answer; the router model is not offered the question tool at all;
and on the direct path a handover to the next own model is counted as a call in flight.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from foundry_router.brain import agent as A
from foundry_router.pool.protocols import ChatResult
from tests.test_fixed_list_v387 import _brain_world

EYE = {"virtual_name": "Foundry-Eye", "benchmark_category": "general_chat",
       "model_allowlist": json.dumps(["llava:13b"])}


def _with_a_tool(runner, monkeypatch, text="LINK-TO-THE-PICTURE"):
    from tests.test_multimodal import ToolDef
    runner.tool_registry.tools["make_picture"] = ToolDef(
        name="make_picture", kind="mcp", description="", server="media", mcp_tool="make_picture",
        parameters={"type": "object", "properties": {}})
    monkeypatch.setattr(runner.tool_registry.mcp, "executes_code", lambda server: False,
                        raising=False)

    async def call(mcp, server, tool, args, **kw):
        return SimpleNamespace(text=text)
    monkeypatch.setattr(A, "call_tool_rich", call)


async def test_the_last_result_is_forwarded_also_when_it_is_a_tools(tmp_path, monkeypatch):
    runner, ctx, brain, pool = _brain_world(tmp_path, EYE, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "make_picture", "arguments": {}}]),
        ChatResult(tool_calls=[{"id": "3", "name": "return_to_user",
                                "arguments": {"use_last_result": True}}])])
    _with_a_tool(runner, monkeypatch)
    evs = [e async for e in runner.run(ctx)]
    assert [e.text for e in evs if e.kind == "answer"] == ["LINK-TO-THE-PICTURE"]
    assert any("Forwarding the worker's full output verbatim" in e.text for e in evs if e.kind == "think")


async def test_its_own_text_after_a_tool_gives_what_the_model_said(tmp_path, monkeypatch):
    """Not asked to forward: the router model's own text is replaced by the persona's model's
    words, which come before a tool's output."""
    runner, ctx, brain, pool = _brain_world(tmp_path, EYE, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "make_picture", "arguments": {}}]),
        ChatResult(tool_calls=[{"id": "3", "name": "return_to_user",
                                "arguments": {"answer": "My own summary."}}])])
    _with_a_tool(runner, monkeypatch)
    evs = [e async for e in runner.run(ctx)]
    assert [e.text for e in evs if e.kind == "answer"] == ["It is a cat."]


async def test_a_question_after_a_model_answered_sends_the_models_answer(tmp_path):
    runner, ctx, brain, pool = _brain_world(tmp_path, EYE, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "ask_user",
                                "arguments": {"question": "Which one do you mean?"}}])])
    evs = [e async for e in runner.run(ctx)]
    assert [(e.kind, e.text) for e in evs if e.kind in ("answer", "error", "ask_user")] == [
        ("answer", "It is a cat.")]
    assert any("asked a question of its own" in e.text for e in evs if e.kind == "think")


async def test_the_router_model_is_not_offered_the_question_tool(tmp_path):
    runner, ctx, brain, pool = _brain_world(tmp_path, EYE, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "return_to_user",
                                "arguments": {"use_last_result": True}}])])
    offered = []
    real = brain.chat

    async def chat(messages, tools=None, **kw):
        offered.append([(t.get("function") or t).get("name") for t in tools or []])
        return await real(messages, tools=tools, **kw)
    brain.chat = chat
    [e async for e in runner.run(ctx)]
    assert offered and all("ask_user" not in names and "return_to_user" in names for names in offered)
    # a persona without a list is offered it, as before
    (tmp_path / "open").mkdir()
    runner, ctx, brain, pool = _brain_world(tmp_path / "open", {
        "virtual_name": "Foundry-Chat", "benchmark_category": "general_chat"}, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_user", "arguments": {"question": "Which?"}}])])
    offered.clear()
    real = brain.chat
    brain.chat = chat
    evs = [e async for e in runner.run(ctx)]
    assert offered and "ask_user" in offered[0]
    assert [e.text for e in evs if e.kind == "ask_user"] == ["Which?"]


async def test_a_handover_to_the_next_own_model_is_counted_as_in_flight(monkeypatch):
    from foundry_router.facade import ollama_api as OA
    counted = []
    svc = SimpleNamespace(
        cliproxy_usage=SimpleNamespace(count_call=lambda mid, info: counted.append((mid, info))),
        pool=SimpleNamespace(backend_info=lambda mid: {"name": "cliproxy", "type": "openai-compatible"}))

    async def rest(svc, persona, first, user_text, eff, limit=6):
        return [first, "gpt-own", "third"]
    monkeypatch.setattr(OA, "_failover_list", rest)
    assert await OA._own_next(svc, EYE, "sonnet-own", "hi", None) == "gpt-own"
    assert counted == [("gpt-own", {"name": "cliproxy", "type": "openai-compatible"})]

    async def none(svc, persona, first, user_text, eff, limit=6):
        return [first]
    monkeypatch.setattr(OA, "_failover_list", none)
    counted.clear()
    assert await OA._own_next(svc, EYE, "sonnet-own", "hi", None) is None and counted == []

    async def boom(svc, persona, first, user_text, eff, limit=6):
        raise RuntimeError("no registry")
    monkeypatch.setattr(OA, "_failover_list", boom)
    assert await OA._own_next(svc, EYE, "sonnet-own", "hi", None) is None and counted == []
