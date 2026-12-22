"""Worker-side tool calling (opt-out default): the selected worker owns its own
MCP tool loop instead of the brain running it; a tool-attached persona routes
here unless it sets brain_handles_tools; any tool failure hands the request to
the brain-mediated path; tool calls log through the same request_log mechanism."""

import json
import types

from foundry_router.brain.agent import AgentRunner, RequestContext
from foundry_router.config import (AgentBrainConfig, GuardrailsConfig, MeridianConfig)
from foundry_router.db import Database
from foundry_router.facade.ollama_api import _run_events
from foundry_router.guardrails import GuardrailEngine, RequestGuardState
from foundry_router.pool.protocols import ChatResult
from foundry_router.registry.models_db import ModelRegistry
from foundry_router.tools.sync import ToolDef, ToolRegistry
from foundry_router.usage import MeridianUsage, RequestLogger


# -- routing: opt-out default -----------------------------------------------------

def _ctx(preferred, brain_handles=0, mode="agent"):
    return types.SimpleNamespace(
        persona={"preferred_mcp_tools": json.dumps(preferred),
                 "brain_handles_tools": brain_handles},
        logger=types.SimpleNamespace(mode=mode))


class _FakeAgent:
    def run(self, ctx): return "brain"
    def run_pipeline(self, ctx): return "pipeline"
    def run_worker_tools(self, ctx): return "worker"


def test_routing_tool_persona_defaults_to_worker():
    svc = types.SimpleNamespace(agent=_FakeAgent())
    assert _run_events(svc, _ctx(["searxng"])) == "worker"


def test_routing_opt_out_to_brain():
    svc = types.SimpleNamespace(agent=_FakeAgent())
    assert _run_events(svc, _ctx(["searxng"], brain_handles=1)) == "brain"


def test_routing_toolless_persona_stays_on_brain():
    svc = types.SimpleNamespace(agent=_FakeAgent())
    assert _run_events(svc, _ctx([])) == "brain"


def test_routing_pipeline_untouched():
    svc = types.SimpleNamespace(agent=_FakeAgent())
    assert _run_events(svc, _ctx(["searxng"], mode="pipeline")) == "pipeline"


# -- the loop itself --------------------------------------------------------------

class FakeMCP:
    servers = {"searxng": None}

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def executes_code(self, server):
        return False

    async def call_tool(self, server, tool, args):
        self.calls.append((server, tool, args))
        if self.fail:
            raise RuntimeError("searxng BrokenResourceError")
        return "search result: foundry router is an LLM router"

    async def list_all(self):
        return {}


class WorkerPool:
    def __init__(self, script):
        self.script = list(script)
        self.tool_passes = []

    def available_models(self):
        return {"worker": ["b"]}

    def backend_info(self, m):
        return {"name": "b", "type": "ollama", "url": "http://x", "api_key": None} \
            if m == "worker" else None

    async def chat(self, model, messages, tools=None, options=None, max_tokens=4096, think=None, fmt=None):
        self.tool_passes.append(tools is not None)     # worker gets tool schemas
        return self.script.pop(0), "b"


class ScriptedBrain:
    def __init__(self, script):
        self.script = list(script)
        self.cfg = AgentBrainConfig()

    async def chat(self, messages, tools=None, **kwargs):
        return self.script.pop(0)

    async def complete(self, prompt):
        return ""


def _tool(name, **args):
    return ChatResult(tool_calls=[{"id": "1", "name": name, "arguments": args}])


def _make(tmp_path, worker_script, mcp_fail=False, brain_script=None):
    db = Database(tmp_path / "w.sqlite")
    registry = ModelRegistry(db)
    registry.upsert_auto("worker", source="discovery", relative_cost_tier="free")
    registry.upsert_benchmark("worker", "general_chat", 70, "measured",
                              "independent", confidence=0.9)
    mcp = FakeMCP(fail=mcp_fail)
    tool_registry = ToolRegistry(db, registry, mcp)
    tool_registry.tools["searxng_web_search"] = ToolDef(
        name="searxng_web_search", kind="mcp", description="[MCP:searxng] search",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        server="searxng", mcp_tool="search")
    pool = WorkerPool(worker_script)
    meridian = MeridianUsage(MeridianConfig(), client=None, db=db)
    runner = AgentRunner(ScriptedBrain(brain_script or []), pool, tool_registry,
                         registry, GuardrailEngine(GuardrailsConfig(), db, meridian),
                         meridian)
    ctx = RequestContext(
        persona={"virtual_name": "Foundry-Chat", "benchmark_category": "general_chat",
                 "preferred_mcp_tools": json.dumps(["searxng"])},
        messages=[{"role": "user", "content": "what is foundry router"}],
        guard=RequestGuardState(),
        logger=RequestLogger(db, "Foundry-Chat", "Foundry-Chat", "agent", "q"))
    return runner, ctx, pool, mcp


class StreamWorkerPool(WorkerPool):
    """chat_stream yields native thinking, then content, then done (no tools) —
    for the stream_worker_reasoning path in the worker tool loop."""
    async def chat_stream(self, model, messages, tools=None, options=None, keep_alive=None, think=None, fmt=None,
                          max_tokens=None):
        self.tool_passes.append(tools is not None)
        for th in ("reasoning A ", "reasoning B "):
            yield {"thinking": th, "done": False}
        yield {"content": "Final answer.", "done": False}
        yield {"done": True, "prompt_tokens": 3, "completion_tokens": 2}


async def test_worker_tool_loop_streams_reasoning_live(tmp_path):
    runner, ctx, _pool, _mcp = _make(tmp_path, worker_script=[])
    runner.pool = StreamWorkerPool([])          # streaming backend
    runner.brain.cfg.stream_worker_reasoning = True
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    thinks = "".join(ev.text for ev in events if ev.kind in ("think", "think_raw"))
    assert "reasoning A" in thinks and "reasoning B" in thinks   # reasoning streamed LIVE
    answers = [ev for ev in events if ev.kind == "answer"]
    assert answers and answers[0].text == "Final answer."       # buffered answer forwarded


async def test_worker_owns_the_tool_loop(tmp_path):
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="foundry router"),
        ChatResult(content="Foundry Router is an LLM routing middleware."),
    ])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    answers = [ev for ev in events if ev.kind == "answer"]
    assert answers[0].text == "Foundry Router is an LLM routing middleware."
    assert len(mcp.calls) == 1 and mcp.calls[0][0] == "searxng"   # worker ran the tool
    assert all(passed for passed in pool.tool_passes)             # worker got schemas
    # logged through the same request_log.tool_calls mechanism
    assert ctx.logger.tool_calls[0]["server"] == "searxng"
    assert ctx.logger.tool_calls[0]["ok"] is True


async def test_worker_answers_without_tools_when_not_needed(tmp_path):
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        ChatResult(content="No search needed — here's the answer."),
    ])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    assert [ev for ev in events if ev.kind == "answer"][0].text \
        == "No search needed — here's the answer."
    assert mcp.calls == []                                        # no tool call made


async def test_a_failed_tool_call_is_a_result_the_worker_reads(tmp_path):
    """v0.181.134: one page answering 404 ended the worker's loop and handed the whole
    request to the brain, which then gave no answer ("The routing agent produced no
    answer"). The worker now reads the error and goes on."""
    runner, ctx, pool, mcp = _make(
        tmp_path,
        worker_script=[_tool("searxng_web_search", query="x"),
                       ChatResult(content="I could not open that page; here is what I know.")],
        mcp_fail=True, brain_script=[])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    answers = [ev for ev in events if ev.kind == "answer"]
    assert answers[0].text == "I could not open that page; here is what I know."
    assert ctx.logger.tool_calls[0]["ok"] is False               # the failure is logged
    thinks = " | ".join(ev.text for ev in events if ev.kind == "think")
    assert "failed (" in thinks and "can try another source" in thinks and "brain" not in thinks.lower()
    assert pool.tool_passes == [True, True]                      # it kept its tools after one failure


async def test_after_three_failed_calls_the_worker_answers_without_tools(tmp_path):
    calls = [_tool("searxng_web_search", query=f"q{i}") for i in range(3)]
    runner, ctx, pool, mcp = _make(
        tmp_path, worker_script=calls + [ChatResult(content="Nothing could be read; sorry.")],
        mcp_fail=True, brain_script=[])
    seen = []
    real = pool.chat

    async def chat(model, messages, **kw):
        seen.append([m for m in messages if m.get("role") == "tool"])
        return await real(model, messages, **kw)
    pool.chat = chat
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    assert [ev for ev in events if ev.kind == "answer"][0].text == "Nothing could be read; sorry."
    assert len(mcp.calls) == 3 and pool.tool_passes == [True, True, True, False]   # tools withdrawn
    results = [m["content"] for m in seen[-1]]
    assert all(r.startswith("ERROR: this call failed: ") for r in results)
    assert "Try a different page" in results[0] and "Do not call more tools" in results[2]
    from foundry_router.brain import agent
    assert agent.WORKER_TOOL_FAILURES == 3


async def test_the_brain_first_reply_is_used_when_it_says_nothing_after_the_nudge(tmp_path):
    """The fallback loop: prose, then silence. The prose is the answer, flagged."""
    runner, ctx, pool, mcp = _make(
        tmp_path, worker_script=[],
        brain_script=[ChatResult(content="It is a LoRA; I could not find a download."),
                      ChatResult(content="")])
    events = [ev async for ev in runner.run(ctx)]
    assert [ev for ev in events if ev.kind == "answer"][0].text == "It is a LoRA; I could not find a download."
    thinks = " | ".join(ev.text for ev in events if ev.kind == "think")
    assert "forwarding its first one" in thinks and "NOT produced or verified" in thinks


async def test_unknown_tool_hands_off_to_brain(tmp_path):
    runner, ctx, pool, mcp = _make(
        tmp_path,
        worker_script=[_tool("nonexistent_tool", foo="bar")],
        brain_script=[_tool("return_to_user", answer="brain fallback")])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    assert [ev for ev in events if ev.kind == "answer"][0].text == "brain fallback"


# -- poll guard + tool trail (async-job continuity) -------------------------------

async def test_poll_guard_stops_identical_recall(tmp_path):
    # Worker calls the SAME tool with identical args twice (a tight status poll).
    # The 2nd call must NOT execute — the guard returns the current result and
    # stops, so the loop never hits the cap / hands to the brain.
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        _tool("searxng_web_search", query="x"),      # identical re-poll
        ChatResult(content="should never be reached"),
    ])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    answers = [ev for ev in events if ev.kind == "answer"]
    assert len(mcp.calls) == 1                                    # executed once, not twice
    assert "search result" in answers[0].text                    # current result returned
    thinks = " ".join(ev.text for ev in events if ev.kind == "think").lower()
    assert "stopping the in-loop poll" in thinks
    assert "to the brain" not in thinks                          # did NOT fall to the brain


async def test_distinct_args_not_guarded(tmp_path):
    # Same tool, DIFFERENT args → both run (not a redundant poll).
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        _tool("searxng_web_search", query="y"),
        ChatResult(content="done"),
    ])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    assert len(mcp.calls) == 2
    assert [ev for ev in events if ev.kind == "answer"][0].text == "done"


async def test_tool_trail_appended_when_enabled(tmp_path):
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        ChatResult(content="Here is the answer."),
    ])
    ctx.persona["expose_tool_trail"] = 1
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    ans = [ev for ev in events if ev.kind == "answer"][0].text
    assert ans.startswith("Here is the answer.")
    assert "Tool activity" in ans
    assert "search result" in ans                                # the job id / result excerpt


async def test_no_trail_when_disabled(tmp_path):
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=[
        _tool("searxng_web_search", query="x"),
        ChatResult(content="Clean answer."),
    ])
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    ans = [ev for ev in events if ev.kind == "answer"][0].text
    assert ans == "Clean answer."                                # no footer by default


async def test_find_turns_do_not_use_up_the_worker_step_cap(tmp_path):
    """v0.181.111: a find-on-demand worker that looks each tool up before calling it
    (find, call, find, call, ...) is not handed to the brain after 3 tools."""
    import types as _t
    from foundry_router import tool_finder as TF
    script = []
    for i in range(4):
        script += [_tool(TF.FIND_TOOL, query="web search"),
                   ChatResult(tool_calls=[{"id": "1", "name": TF.CALL_TOOL, "arguments": {
                       "name": "searxng_web_search", "arguments": {"query": f"q{i}"}}}])]
    script.append(ChatResult(content="done after four searches"))
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=script)
    ctx.persona = {**ctx.persona, "mcp_tool_mode": "finder"}
    mcp.foundry_svc = _t.SimpleNamespace(
        personas=_t.SimpleNamespace(get=lambda n: ctx.persona),
        tool_registry=runner.tool_registry)
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    answers = [ev.text for ev in events if ev.kind == "answer"]
    assert answers == ["done after four searches"]               # 9 turns, cap 6: not handed off
    assert [c[2]["query"] for c in mcp.calls] == ["q0", "q1", "q2", "q3"]


async def test_a_persona_tool_step_limit_overrides_the_global_one(tmp_path):
    """v0.181.112: max_tool_steps on the persona sets that persona's tool rounds."""
    script = [_tool("searxng_web_search", query=f"q{i}") for i in range(3)]
    runner, ctx, pool, mcp = _make(tmp_path, worker_script=script,
                                   brain_script=[_tool("return_to_user", answer="brain")])
    ctx.persona = {**ctx.persona, "max_tool_steps": 2}
    events = [ev async for ev in runner.run_worker_tools(ctx)]
    thinks = " | ".join(ev.text for ev in events if ev.kind == "think")
    assert "2-step tool cap" in thinks and len(mcp.calls) == 2


def test_tool_step_defaults_and_the_migration():
    from foundry_router.config import AgentBrainConfig, GuardrailsConfig, migrate_raw
    from foundry_router.guardrails import tool_steps
    assert AgentBrainConfig().worker_tool_max_steps == 25
    assert GuardrailsConfig().max_steps_per_request == 30
    raw, notes = migrate_raw({"config_version": 4,
                              "agent_brain": {"worker_tool_max_steps": 6},
                              "guardrails": {"max_steps_per_request": 12}})
    assert raw["agent_brain"]["worker_tool_max_steps"] == 25
    assert raw["guardrails"]["max_steps_per_request"] == 30 and raw["config_version"] >= 5
    edited, _ = migrate_raw({"config_version": 4, "agent_brain": {"worker_tool_max_steps": 9}})
    assert edited["agent_brain"]["worker_tool_max_steps"] == 9          # an edit stays
    assert tool_steps({"max_tool_steps": 40}, 25) == 40
    assert tool_steps({"max_tool_steps": None}, 25) == 25
    assert tool_steps({"max_tool_steps": 999}, 25) == 200
