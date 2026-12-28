"""v0.181.368: a paid backend taken out after three failed generations came back only when someone
reset it: every route asked for healthy backends, so the trial call after the cooldown never
reached the pool, and paid backends get no automatic probe. A rate limit (HTTP 429) counted as a
failure too."""

import time

import pytest

from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.protocols import ProtocolError
from tests.test_persona_profiles import HITS, STATE, _chat, fleet  # noqa: F401
from tests.test_pool_generations_failing import MSG, _fail_between_listings, pool  # noqa: F401


async def test_after_the_cooldown_it_is_offered_again_and_its_call_puts_it_back(pool):  # noqa: F811
    await pool.check_all()
    s = pool.backends["meridian"]
    s.protocol.broken = True
    await _fail_between_listings(pool, 3)
    assert "claude-sonnet-5-5" not in pool.available_models()          # inside the cooldown
    s.cooldown_until = time.monotonic() - 1
    models = pool.available_models()
    assert "claude-sonnet-5-5" in models, "nobody would ever make the trial call"
    # a model another backend serves goes there first
    assert models["shared"][0] == "cliproxyapi" and "meridian" in models["shared"]
    s.protocol.broken = False
    _r, backend = await pool.chat("claude-sonnet-5-5", MSG)
    assert backend == "meridian" and s.healthy and not s.failing_live


async def test_one_trial_at_a_time(pool):  # noqa: F811
    await pool.check_all()
    s = pool.backends["meridian"]
    s.protocol.broken = True
    await _fail_between_listings(pool, 3)
    s.cooldown_until = time.monotonic() - 1
    seen = []
    real = s.protocol.chat

    async def chat(model, messages, **kw):
        seen.append("claude-sonnet-5-5" in pool.available_models())    # while the trial runs
        return await real(model, messages, **kw)
    s.protocol.chat = chat
    with pytest.raises(AllBackendsFailed):
        await pool.chat("claude-sonnet-5-5", MSG)
    assert seen == [False], "a second call may not pile onto a trial"
    assert "claude-sonnet-5-5" not in pool.available_models()


@pytest.mark.parametrize("stream", [False, True])
async def test_two_calls_at_the_same_moment_make_one_trial(pool, monkeypatch, stream):  # noqa: F811
    """Both saw the cooldown over before either was let in."""
    import asyncio
    await pool.check_all()
    s = pool.backends["meridian"]
    s.protocol.broken = True
    await _fail_between_listings(pool, 3)
    s.cooldown_until = time.monotonic() - 1
    called = []
    real, first = s.protocol.chat, asyncio.Event()

    async def chat(model, messages, **kw):
        called.append(model)
        first.set()
        return await real(model, messages, **kw)

    async def chat_stream(model, messages, *a, **kw):
        called.append(model)
        first.set()
        raise ProtocolError("anthropic-compat HTTP 500: broken")
        yield {}
    monkeypatch.setattr(s.protocol, "chat", chat)
    monkeypatch.setattr(s.protocol, "chat_stream", chat_stream, raising=False)
    waiting = []

    async def acquire(state):                       # both are past the choice of a backend
        waiting.append(1)
        if len(waiting) == 1:
            await first.wait()
    monkeypatch.setattr(pool, "_acquire", acquire)

    async def one():
        if stream:
            async for _ in pool.chat_stream("claude-sonnet-5-5", MSG):
                pass
        else:
            await pool.chat("claude-sonnet-5-5", MSG)
    out = await asyncio.gather(one(), one(), return_exceptions=True)
    assert all(isinstance(x, AllBackendsFailed) for x in out), out
    assert called == ["claude-sonnet-5-5"] and "trial call is running" in str(out[0])
    assert s.busy == 0


async def test_a_rate_limit_never_takes_a_backend_out(pool):  # noqa: F811
    await pool.check_all()
    s = pool.backends["meridian"]

    async def limited(model, messages, **kw):
        raise ProtocolError("anthropic-compat HTTP 429: rate_limit_error: try again later")
    s.protocol.chat = limited
    for _ in range(5):
        with pytest.raises(AllBackendsFailed):
            await pool.chat("claude-sonnet-5-5", MSG)
    assert s.healthy and not s.failing_live and s.live_failures == 0
    # it fails over like any other failure
    _r, backend = await pool.chat("shared", MSG)
    assert backend == "cliproxyapi"


@pytest.mark.parametrize("backend", ["meridian", ""])
def test_a_strict_persona_reaches_its_backend_again_through_the_chat_route(
        fleet, client, backend):  # noqa: F811
    """Both kinds of strict persona: pinned to a backend, and by model only."""
    name = "Only-Claude"
    fleet.personas.upsert(name, routing="strict", enabled=1, backend=backend,
                          pinned_models=["claude-sonnet-5-5"],
                          model_allowlist=["claude-sonnet-5-5"])
    s = fleet.pool.backends["meridian"]
    fleet.pool.backends["cliproxy"].models.remove("claude-sonnet-5-5")       # nobody else has it
    STATE["fail"] = ("meridian",)
    for _ in range(12):
        if s.failing_live:
            break
        assert _chat(client, name).status_code >= 400
    assert s.failing_live and not s.healthy
    STATE["fail"] = ()                                  # the provider is well again
    HITS.clear()
    r = _chat(client, name)                             # inside the cooldown: not called
    assert "route_unavailable" in r.text and not HITS, r.text
    s.cooldown_until = time.monotonic() - 1
    r = _chat(client, name)
    assert r.status_code == 200, r.text
    assert HITS == [("meridian", "claude-sonnet-5-5")]
    assert s.healthy and not s.failing_live


async def test_a_rate_limit_in_a_stream_does_not_count_either(pool):  # noqa: F811
    await pool.check_all()
    s = pool.backends["meridian"]

    async def limited(model, messages, *a, **kw):
        raise ProtocolError("anthropic-compat HTTP 429: rate_limit_error: try again later")
        yield {}
    s.protocol.chat_stream = limited
    for _ in range(5):
        with pytest.raises(AllBackendsFailed):
            async for _x in pool.chat_stream("claude-sonnet-5-5", MSG):
                pass
    assert s.healthy and not s.failing_live and s.live_failures == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_one_marked_down_by_its_listing_only_is_still_called(pool, stream):  # noqa: F811
    """A failed health check is not a failed generation: with nobody else to serve the model the
    call goes there, as before. Only a backend its own generations took out waits for a trial."""
    await pool.check_all()
    s = pool.backends["meridian"]
    s.healthy = False
    assert not s.failing_live
    called = []

    async def chat_stream(model, messages, *a, **kw):
        called.append(model)
        yield {"message": {"content": "hi"}, "done": True}
    real = s.protocol.chat

    async def chat(model, messages, **kw):
        called.append(model)
        return await real(model, messages, **kw)
    s.protocol.chat, s.protocol.chat_stream = chat, chat_stream
    if stream:
        async for _ in pool.chat_stream("claude-sonnet-5-5", MSG):
            pass
    else:
        await pool.chat("claude-sonnet-5-5", MSG)
    assert called == ["claude-sonnet-5-5"]
