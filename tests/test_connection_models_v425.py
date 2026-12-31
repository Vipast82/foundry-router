"""v0.181.425: what one connection does not get: models the owner keeps off it, a model its plan does not
have, and a prompt longer than it takes. The other connections and models go on."""
import pytest

from foundry_router.config import AppConfig, BackendConfig, BackendPoolConfig
from foundry_router.db import Database
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import InternalPool, not_in_plan, not_this_long, refused_request
from foundry_router.request_context import pin_backend
from tests.test_budgets import ledgered  # noqa: F401 (fixture)
from tests.test_claude_accounts_v425 import pair  # noqa: F401 (fixture)
from tests.test_pool_refusal_v291 import MSG, Backend
from tests.test_usage_next_v419 import CLAUDE, r  # noqa: F401 (fixture)

BIG, SMALL = "claude-fable-5-2", "claude-sonnet-5-6"
CREDITS = ('anthropic-compat HTTP 500: {"type":"error","error":{"type":"api_error","message":"Claude Code returned '
           'an error result: this model requires usage credits"}}')

LONG = 'anthropic-compat HTTP 429: {"error":{"message":"Extra usage is required for long context requests."}}'


@pytest.fixture()
def make(tmp_path):
    def of(**second):
        p = InternalPool([BackendConfig(name="one", type="ollama", url="http://192.0.2.7", priority=80),
                          BackendConfig(name="two", type="ollama", url="http://192.0.2.8", priority=90, **second)],
                         BackendPoolConfig(failure_threshold=2, cooldown_seconds=60), client=None,
                         db=Database(tmp_path / "p.sqlite"))
        for n in p.backends:
            p.backends[n].protocol = Backend(n, [BIG, SMALL])
        return p
    return of


async def said(pool, model):
    return "".join([c.get("content") or "" async for c in pool.chat_stream(model, MSG)])


async def test_a_model_that_is_kept_off_a_connection_never_goes_there(make):
    p = make(skip_models=["Claude-Fable*"])
    await p.check_all()
    assert p.backends["two"].models == [SMALL] and p.available_models()[BIG] == ["one"]
    assert [s.config.name for s in p._candidates(BIG)] == ["one"]
    assert (await p.chat(BIG, MSG))[1] == "one" and (await p.chat(SMALL, MSG))[1] == "two"
    pin_backend("two")                                       # a persona that names this connection
    try:
        assert p._candidates(BIG) == [] and p._candidates(SMALL)
    finally:
        pin_backend(None)


async def test_it_also_counts_for_the_list_that_is_typed_in(make):
    p = make(skip_models=["claude-fable*"], models=[BIG, SMALL])
    p.backends["two"].protocol.models = []
    await p.check_all()
    assert p.backends["two"].models == [SMALL] and [s.config.name for s in p._candidates(BIG)] == ["one"]


def test_no_entry_changes_nothing():
    b = BackendConfig(name="x", type="ollama", url="http://192.0.2.7")
    assert b.served([BIG]) == [BIG] and not b.skips(BIG)
    assert AppConfig(backend_pool={"internal": {"backends": [{**b.model_dump(), "skip_models": [" ", "a*"]}]}})


@pytest.mark.parametrize("stream", [False, True])
async def test_a_model_the_plan_does_not_have_is_out_there_and_the_connection_stays(make, stream):
    p = make()
    await p.check_all()
    p.backends["two"].protocol.error = CREDITS
    for _ in range(4):
        assert await said(p, BIG) == "hi" if stream else (await p.chat(BIG, MSG))[1] == "one"
    two = p.backends["two"]
    assert two.protocol.calls == 1 and two.healthy and two.live_failures == 0
    assert [s.config.name for s in p._candidates(SMALL)] == ["two", "one"]
    row = next(x for x in p.backend_status() if x["name"] == "two")
    assert "usage credits" in row["refused"][BIG] and "refused" not in p.backend_status()[0]
    two.protocol.error, two.refused[BIG] = "", (0.0, "")     # the hour is over
    assert (await p.chat(BIG, MSG))[1] == "two"


@pytest.mark.parametrize("stream", [False, True])
async def test_a_refusal_for_the_length_is_that_calls_only(make, stream):
    p = make()
    await p.check_all()
    two = p.backends["two"]
    two.protocol.error = LONG
    assert await said(p, BIG) == "hi" if stream else (await p.chat(BIG, MSG))[1] == "one"
    two.protocol.error = ""
    assert two.healthy and two.live_failures == 0 and not two.refused
    assert (await p.chat(BIG, MSG))[1] == "two"              # a shorter one goes there as before
    for s in p.backends.values():
        s.protocol.error, s.protocol.calls = LONG, 0
    with pytest.raises(AllBackendsFailed) as e:
        await (said(p, BIG) if stream else p.chat(BIG, MSG))
    assert "long context" in str(e.value) and [s.protocol.calls for s in p.backends.values()] == [1, 1]


async def test_when_nobody_has_it_the_reason_is_said(make):
    p = make()
    await p.check_all()
    for s in p.backends.values():
        s.protocol.error = CREDITS
    for _ in range(2):
        with pytest.raises(AllBackendsFailed) as e:
            await said(p, BIG)
        assert "usage credits" in str(e.value)
    assert all(s.healthy and s.protocol.calls == 1 for s in p.backends.values())


def test_what_a_missing_plan_looks_like():
    assert not_in_plan(CREDITS) and refused_request(CREDITS)
    for long in (LONG, 'HTTP 400: {"error":{"message":"The long context beta is not yet available for this subscription."}}',
                 'HTTP 402: {"error":{"type":"billing_error","message":"Claude returned an Extra Usage refusal"}}'):
        assert not_this_long(long) and refused_request(long) and not not_in_plan(long)
    assert not not_this_long(CREDITS)
    for other in ("HTTP 503: overloaded_error", "HTTP 400: your credit balance is too low", "HTTP 429: usage limit reached", ""):
        assert not not_in_plan(other)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_longer_prompt_goes_to_a_connection_that_takes_it(make, stream):
    p = make(max_prompt_tokens=1000)
    await p.check_all()
    long = [{"role": "user", "content": "word " * 5000}]

    async def ask(m):
        if stream:
            async for _ in p.chat_stream(SMALL, m):
                pass
            return "two" if p.backends["two"].protocol.calls else "one"
        return (await p.chat(SMALL, m))[1]
    assert await ask(long) == "one" and p.backends["two"].protocol.calls == 0
    assert await ask(MSG) == "two"
    p.backends["one"].healthy, p.backends["one"].cooldown_until = False, float("inf")
    with pytest.raises(AllBackendsFailed) as e:
        await ask(long)
    assert "prompt is too long" in str(e.value) and p.backends["two"].healthy


async def test_the_tools_count_for_the_longest_prompt(make):
    p = make(max_prompt_tokens=1000)
    await p.check_all()
    tools = [{"type": "function", "function": {"name": "t", "description": "word " * 3000, "parameters": {}}}]
    assert (await p.chat(SMALL, MSG, tools=tools))[1] == "one" and (await p.chat(SMALL, MSG))[1] == "two"


def test_a_long_session_does_not_move_to_an_account_that_cannot_take_it(pair):  # noqa: F811
    second, persona = pair.svc.pool.backends["second"], pair.svc.personas.get("All")
    second.config = second.config.model_copy(update={"max_prompt_tokens": 1000})
    assert pair.g.holds(persona, CLAUDE) == 0                # the first account still takes any
    pair.halt("meridian")
    assert pair.g.holds(persona, CLAUDE) == 1000
