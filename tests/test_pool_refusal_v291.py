"""v0.181.291: a backend refusing a request is not a backend that is down.

2026-12-11: Meridian was marked down after six failures in a row, every one of
them Opus 5.5's safeguards flagging a message, which Meridian returns as an
HTTP 500. Meridian was up and answering; the refusals took it, and every Claude
model with it, out of the pool. A refusal still moves the call on to the next
backend, but it no longer counts toward taking the backend out.
"""
import pytest

from foundry_router.config import BackendConfig, BackendPoolConfig
from foundry_router.db import Database
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import InternalPool, refused_request
from foundry_router.pool.protocols import ChatResult, ProtocolError

SAFEGUARD = ('anthropic-compat http://192.168.0.112:3456 HTTP 500: {"type":"error","error":'
             '{"type":"api_error","message":"Claude Code returned an error result: API Error: '
             "Opus 5.5's safeguards flagged this message (https://www.anthropic.com/legal/aup). "
             'This sometimes happens with safe, normal conversations."}}')
DOWN = "anthropic-compat HTTP 503: overloaded_error: Session bookkeeping is unavailable"


class Backend:
    def __init__(self, name, models, error=""):
        self.name, self.models, self.error = name, models, error
        self.calls = 0

    async def list_models(self):
        return self.models

    async def chat(self, model, messages, **kw):
        self.calls += 1
        if self.error:
            raise ProtocolError(self.error)
        return ChatResult(content=f"hi from {self.name}", prompt_tokens=1, completion_tokens=2)

    async def chat_stream(self, model, messages, **kw):
        self.calls += 1
        if self.error:
            raise ProtocolError(self.error)
        yield {"content": "hi", "done": False}
        yield {"content": "", "done": True, "prompt_tokens": 1, "completion_tokens": 1}


@pytest.fixture()
def pool(tmp_path):
    db = Database(tmp_path / "pool.sqlite")
    p = InternalPool([
        BackendConfig(name="meridian", type="ollama", url="http://m", priority=90),
        BackendConfig(name="cliproxyapi", type="ollama", url="http://c", priority=80),
    ], BackendPoolConfig(failure_threshold=3, cooldown_seconds=60), client=None, db=db)
    p.backends["meridian"].protocol = Backend("meridian", ["claude-opus-5-5", "shared"])
    p.backends["cliproxyapi"].protocol = Backend("cliproxyapi", ["gpt-6", "shared"])
    return p


MSG = [{"role": "user", "content": "x"}]


def test_what_counts_as_a_refusal():
    assert refused_request(SAFEGUARD)
    for e in ("openai-compat HTTP 400: invalid_request_error: messages: bad role",
              "HTTP 413: request entity too large",
              "HTTP 422: unprocessable", "prompt is too long: 250000 tokens > 200000",
              "HTTP 400: content_filter triggered", "ResponsibleAIPolicyViolation"):
        assert refused_request(e), e
    for e in (DOWN, "HTTP 500: internal server error", "HTTP 401: invalid api key",
              "HTTP 403: forbidden", "HTTP 404: model not found", "HTTP 429: rate limited",
              "ConnectError: connection refused", "ReadTimeout: ", ""):
        assert not refused_request(e), e


async def test_six_safeguard_refusals_leave_meridian_in_the_pool(pool):
    await pool.check_all()
    pool.backends["meridian"].protocol.error = SAFEGUARD
    for _ in range(6):
        with pytest.raises(AllBackendsFailed) as e:
            await pool.chat("claude-opus-5-5", MSG)
        assert "safeguards flagged" in str(e.value)
    s = pool.backends["meridian"]
    assert s.healthy and not s.failing_live and s.live_failures == 0
    # the next message goes to it and is answered
    pool.backends["meridian"].protocol.error = ""
    _r, backend = await pool.chat("claude-opus-5-5", MSG)
    assert backend == "meridian"
    ev = pool.db.query("SELECT message FROM event_log WHERE message LIKE '%refused a call%'")
    assert len(ev) == 6 and "not counted as a backend failure" in ev[0]["message"]


async def test_a_refused_call_still_moves_on_to_the_next_backend(pool):
    await pool.check_all()
    pool.backends["meridian"].protocol.error = SAFEGUARD
    _r, backend = await pool.chat("shared", MSG)
    assert backend == "cliproxyapi"
    assert pool.backends["meridian"].live_failures == 0


async def test_a_real_outage_still_takes_it_out(pool):
    await pool.check_all()
    pool.backends["meridian"].protocol.error = DOWN
    for _ in range(3):
        with pytest.raises(AllBackendsFailed):
            await pool.chat("claude-opus-5-5", MSG)
    s = pool.backends["meridian"]
    assert s.failing_live and not s.healthy


async def test_a_refused_stream_is_not_a_failure_either(pool):
    await pool.check_all()
    pool.backends["meridian"].protocol.error = SAFEGUARD
    for _ in range(4):
        with pytest.raises(AllBackendsFailed):
            async for _c in pool.chat_stream("claude-opus-5-5", MSG):
                pass
    s = pool.backends["meridian"]
    assert s.healthy and s.live_failures == 0
    pool.backends["meridian"].protocol.error = DOWN
    for _ in range(3):
        with pytest.raises(AllBackendsFailed):
            async for _c in pool.chat_stream("claude-opus-5-5", MSG):
                pass
    assert not pool.backends["meridian"].healthy
