"""v0.181.372: a client that goes away during a stream leaves exactly one row in the Usage Log,
and it says cancelled. Before: no row, or one that said ok."""

import asyncio

import pytest

from foundry_router import client_auth
from foundry_router.facade import ollama_api as O
from foundry_router.usage import RequestLogger, logged_stream
from tests.test_thinking_context import CapturePool


class HangingPool(CapturePool):
    """One chunk, then nothing more."""

    def __init__(self):
        super().__init__("openai-compatible")
        self.ended = []

    async def chat_stream(self, model, messages, **kw):
        try:
            yield {"content": "first words", "done": False}
            await asyncio.sleep(60)
        finally:
            self.ended.append("stream")

    async def chat(self, model, messages, **kw):
        try:
            await asyncio.sleep(60)
        finally:
            self.ended.append("call")


class Agents:
    def get(self, name):
        from types import SimpleNamespace
        return SimpleNamespace(session_continuity=False)

    def healthy(self, name):
        return True

    async def chat_stream(self, *a, **k):
        yield {"content": "from the agent"}
        await asyncio.sleep(60)


def _setup(svc, path):
    svc.registry.upsert_auto("qwen", source="discovery", context_length=65536)
    cfg = svc.config_store.config.agent_brain
    cfg.heartbeat_seconds = 0.05
    cfg.heartbeat_visible_seconds = 0
    if path == "passthrough":
        return "qwen"
    if path == "agent":
        svc.agents = Agents()
        svc.personas.upsert("Ag", agent_backend="hermes")
        return "Ag"
    if path == "routed":
        svc.personas.upsert("Rt", execution_mode="agent", model_allowlist=["qwen"], pinned_models=[])
        return "Rt"
    cfg.direct_stream = path == "direct"
    svc.personas.upsert("Act", execution_mode="direct", model_allowlist=["qwen"], pinned_models=[])
    return "Act"


async def _drain(resp, got):
    async for raw in resp.body_iterator:
        got.append(raw)


@pytest.mark.parametrize("how", ["cancelled while it waits", "closed between two chunks"])
@pytest.mark.parametrize("path", ["direct", "direct, not streamed inside", "passthrough", "agent",
                                  "routed"])
async def test_one_row_that_says_cancelled(app, monkeypatch, path, how):
    svc = app.state.services
    pool = HangingPool()
    monkeypatch.setattr(svc, "pool", pool)
    model = _setup(svc, path)
    if path == "routed":
        async def events(ctx):
            from foundry_router.brain.agent import AgentEvent
            yield AgentEvent("answer_delta", "routed words")
            await asyncio.sleep(60)
        monkeypatch.setattr(O, "_run_events", lambda svc, ctx: events(ctx))
    tok = client_auth._client.set({"client_id": "kilo", "session_id": "s1"})
    try:
        resp = await O._chat_dispatch(svc, {"model": model, "stream": True, "messages": [
            {"role": "user", "content": "hello"}]})
        got = []
        if how.startswith("cancelled"):
            task = asyncio.create_task(_drain(resp, got))
            for _ in range(200):
                await asyncio.sleep(0.02)
                if got:
                    break
            await asyncio.sleep(0.05)
            assert not svc.db.query("SELECT 1 FROM request_log")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            got.append(await resp.body_iterator.__anext__())
            client_auth._client.reset(tok)          # the server closes it in a task of its own
            tok = None
            await resp.body_iterator.aclose()
        assert got
    finally:
        if tok is not None:
            client_auth._client.reset(tok)
    await asyncio.sleep(0.05)
    rows = svc.db.query("SELECT status, outcome, client_id FROM request_log")
    assert [(r["status"], r["outcome"]) for r in rows] == [("cancelled", "cancelled")]
    assert rows[0]["client_id"] == "kilo"


async def test_a_stream_that_ends_keeps_its_own_outcome(app):
    svc = app.state.services

    async def ends(logger, status):
        try:
            yield b"a"
            if status == "error":
                raise ValueError("backend down")
        except ValueError as e:
            logger.finish("error", str(e))
        finally:
            logger.finish("ok")
    for want in ("ok", "error"):
        logger = RequestLogger(svc.db, "P", "m", "direct", "hi")
        assert [x async for x in logged_stream(logger, ends(logger, want))] == [b"a"]
    assert [r["status"] for r in svc.db.query("SELECT status FROM request_log ORDER BY id")] == [
        "ok", "error"]


async def test_a_helper_call_ends_with_its_client():
    from types import SimpleNamespace

    from foundry_router.brain.agent import AgentRunner
    r = AgentRunner.__new__(AgentRunner)
    r.brain = SimpleNamespace(cfg=SimpleNamespace(heartbeat_seconds=0.02, heartbeat_visible_seconds=0))
    for how in ("cancel", "close"):
        ended = []

        async def call():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise
        task = asyncio.create_task(call())
        events = r._heartbeat_events(task, "helper")
        if how == "close":
            await events.__anext__()
            await events.aclose()
        else:
            async def client():
                async for _ in events:
                    pass
            c = asyncio.create_task(client())
            await asyncio.sleep(0.05)
            c.cancel()
            with pytest.raises(asyncio.CancelledError):
                await c
        await asyncio.sleep(0.02)
        assert ended == ["cancelled"], how
