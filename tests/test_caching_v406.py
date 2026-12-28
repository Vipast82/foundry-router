"""v0.181.406: prompt caching is always on, for every kind of server; the size of a conversation is
not the sum of a server's inner calls; a paid connection stays out; a changed connection is told."""
import asyncio
import json
import types
from pathlib import Path

import httpx
import pytest

from foundry_platform import tokens
from foundry_router import connections, request_context, usage
from foundry_router import usage_stop as us
from foundry_router.config import AppConfig, BackendConfig, BackendPoolConfig
from foundry_router.db import Database
from foundry_router.facade.translate import result_stats
from foundry_router.pool import caching
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import InternalPool
from foundry_router.pool.protocols import ChatResult, conversation_id
from foundry_router.usage_guard import judge_calls
from tests.test_usage_guard_v403 import Env, grow

CLAUDE, GPT = "claude-opus-5-6", "gpt-5.6"
# every kind of server: how it is set up, a model of it, and what a call to it must carry
KINDS = {
    "meridian": (dict(type="anthropic-compatible", url="http://192.0.2.7:3456"), CLAUDE),
    "anthropic": (dict(type="anthropic-api", url="https://api.anthropic.com"), CLAUDE),
    "cliproxyapi": (dict(type="openai-compatible", flavor="cliproxyapi",
                         url="http://192.0.2.8:8317/v1"), GPT),
    "openrouter": (dict(type="openai-compatible", url="https://openrouter.ai/api/v1"),
                   "anthropic/claude-opus-5.6"),
    "openai": (dict(type="openai-compatible", url="https://api.openai.com/v1"), GPT),
    "llamacpp": (dict(type="openai-compatible", flavor="llamacpp", url="http://192.0.2.9:8080/v1"),
                 "qwen"),
    "unsloth": (dict(type="openai-compatible", flavor="unsloth", url="http://192.0.2.9:8001/v1"),
                "qwen"),
    "vllm": (dict(type="openai-compatible", flavor="vllm", url="http://192.0.2.9:8002/v1"), "qwen"),
    "ollama": (dict(type="ollama", url="http://192.0.2.9:11434"), "qwen"),
}
ASK = [{"role": "system", "content": "You build a game."}, {"role": "user", "content": "Start."}]


def answer_of(request, text, prompt=1000):
    path = request.url.path
    if path.endswith("/messages"):
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": prompt, "output_tokens": 3}})
    if path.startswith("/api/") and "/v1/" not in path:
        return httpx.Response(200, json={"message": {"role": "assistant", "content": text},
                                         "done": True, "prompt_eval_count": prompt, "eval_count": 3})
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": 3}})


class Net:
    """A pool whose servers are answered here; `sent` = every request."""

    def __init__(self, path, *backends, answer=None, **pc):
        self.sent, self.answer = [], answer or (lambda r, n: answer_of(r, f"answer {n}"))
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._take))
        self.db = Database(path)
        self.pool = InternalPool([b for b, _ in backends], BackendPoolConfig(**pc), client, self.db)
        for b, models in backends:
            if b.name in self.pool.backends:
                s = self.pool.backends[b.name]
                s.models, s.healthy, s.ever_checked = list(models), True, True
                self.pool.plan_models.note(b, list(models))

    def _take(self, request):
        self.sent.append(request)
        return self.answer(request, len(self.sent))

    @property
    def body(self):
        return json.loads(self.sent[-1].content)


@pytest.fixture()
def headers():
    def use(**h):
        request_context.capture({k.replace("_", "-"): v for k, v in h.items()})
    yield use
    request_context.capture({})


@pytest.fixture()
def net(tmp_path, headers):
    headers()
    return lambda *b, **kw: Net(tmp_path / "n.sqlite", *b, **kw)


def one(kind, **kw):
    setup, model = KINDS[kind]
    return BackendConfig(name="b", **{**setup, **kw}), [model]


def name_in(kind, request):
    """The conversation's name in a request, or "" (and what else the kind needs is there)."""
    body, h = json.loads(request.content), request.headers
    if kind == "meridian":
        return h.get("x-session-affinity", "")
    if kind == "anthropic":
        assert '"cache_control"' in request.content.decode()
        return ""
    if kind == "cliproxyapi":
        assert h.get("x-session-id") == body.get("prompt_cache_key")
        return body.get("prompt_cache_key") or ""
    if kind == "openai":
        return body.get("prompt_cache_key") or ""
    if kind == "openrouter":
        marks = [b for m in body["messages"] if isinstance(m["content"], list) for b in m["content"]
                 if b.get("cache_control") == {"type": "ephemeral"}]
        assert len(marks) == min(2, len(body["messages"]))
        return body.get("session_id") or ""
    if kind == "llamacpp":
        assert body["cache_prompt"] is True
    return ""


NAMED = ("meridian", "cliproxyapi", "openrouter", "openai")


def test_every_kind_of_server_has_a_line():
    flavors = {BackendConfig(name="b", **setup).effective_flavor for setup, _ in KINDS.values()}
    from typing import get_args
    known = set()
    for a in get_args(BackendConfig.model_fields["flavor"].annotation):
        known |= set(get_args(a)) or ({a} if isinstance(a, str) else set())
    assert flavors | known == set(caching.WAYS) == set(KINDS)
    with pytest.raises(KeyError):
        caching.way("a-new-kind")


@pytest.mark.parametrize("own", ["", "client-7"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_follow_up_call_carries_what_the_cache_needs(net, headers, kind, own):
    n = net(one(kind))
    if own:
        headers(x_session_id=own)
    model = KINDS[kind][1]
    r, _ = await n.pool.chat(model, ASK)
    more = ASK + [{"role": "assistant", "content": r.content}, {"role": "user", "content": "Go on."}]
    # neither a persona's option nor a client's field takes it away
    await n.pool.chat(model, more, options={"cache_prompt": False, "prompt_cache_key": "",
                                            "session_id": "", "cache_control": None})
    a, b = (name_in(kind, x) for x in n.sent)
    assert a == b and bool(a) == (kind in NAMED)
    if own and kind != "meridian":
        assert own not in "".join(x.content.decode() for x in n.sent)    # a hash goes out
    await n.pool.chat(model, [{"role": "user", "content": "Something else."}])
    if kind in NAMED and not own:
        assert name_in(kind, n.sent[-1]) != a


async def test_an_unknown_server_gets_no_field_it_may_not_know(net):
    n = net((BackendConfig(name="b", type="openai-compatible", url="http://192.0.2.9:9/v1"), ["m"]))
    await n.pool.chat("m", ASK)
    assert not {"prompt_cache_key", "session_id", "cache_prompt"} & set(n.body)
    assert "x-session-id" not in n.sent[-1].headers


async def test_a_stream_is_named_and_marked_like_an_answer_in_one_piece(net):
    def sse(request, k):
        return httpx.Response(200, text="".join(f"data: {json.dumps(x)}\n\n" for x in (
            {"choices": [{"delta": {"content": f"answer {k}"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 2}})) + "data: [DONE]\n\n")
    n = net(one("cliproxyapi"), answer=sse)
    out = [c async for c in n.pool.chat_stream(GPT, ASK)]
    assert out[-1]["streamed"] is True and out[-1]["conversation"]
    more = ASK + [{"role": "assistant", "content": "answer 1"}, {"role": "user", "content": "On."}]
    [_ async for _ in n.pool.chat_stream(GPT, more, options={"prompt_cache_key": "x"})]
    a, b = (name_in("cliproxyapi", x) for x in n.sent)
    assert a and a == b
    n.answer = lambda r, k: answer_of(r, "x")
    r, _ = await n.pool.chat(GPT, ASK)
    assert r.streamed is False


async def test_two_conversations_that_begin_the_same_get_two_names(net):
    n = net(one("meridian"), answer=lambda r, k: answer_of(r, "OK." if k > 2 else f"answer {k}"))
    r1, _ = await n.pool.chat(CLAUDE, ASK)
    r2, _ = await n.pool.chat(CLAUDE, ASK)
    names = [x.headers["x-session-affinity"] for x in n.sent]
    assert names[0] != names[1]
    for r, name in ((r1, names[0]), (r2, names[1])):
        await n.pool.chat(CLAUDE, ASK + [{"role": "assistant", "content": r.content},
                                         {"role": "user", "content": "Go on."}])
        if r is r2 or name == names[0]:
            assert n.sent[-1].headers["x-session-affinity"] == name


def test_the_book_follows_tools_edits_and_repeats():
    book = caching.Book()
    def call(ms, said="", calls=None, done=True):
        c = book.begin("m", ms)
        book.end(c, said, calls, done=done)
        return c.name
    tool = [{"id": "1", "function": {"name": "read", "arguments": '{"p": 1}'}}]
    a = call(ASK, "", tool)
    turn = ASK + [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "other", "function": {"name": "read", "arguments": {"p": 1}}}]},
        {"role": "tool", "content": "text"}]
    assert call(turn, done=False) == a                      # its ids are made up anew
    assert call(turn, "done") == a                          # the same call again: that one failed
    cut = turn[:-1] + [{"role": "tool", "content": "cut"}, {"role": "assistant", "content": "done"},
                       {"role": "user", "content": "On."}]
    assert call(cut, "yes") == a                            # an old result was shortened
    other = cut[:-2] + [{"role": "assistant", "content": "never said"}, cut[-1]]
    assert call(other, "yes") != a
    first = book.begin("m", ASK)                            # this one is still running
    second = book.begin("m", ASK)
    assert len({a, first.name, second.name}) == 3
    assert book.begin("m", [{"role": "system", "content": "x"}]) is None


def test_questions_after_the_same_examples_and_a_branch_have_names_of_their_own():
    book, names = caching.Book(), []
    shots = ASK + [{"role": "assistant", "content": "yes"}]
    for q in ("one", "two", "three", "three"):
        c = book.begin("m", shots + [{"role": "user", "content": q}])
        book.end(c, f"answer {q}", done=True)
        names.append(c.name)
    assert len(set(names)) == 4
    # after a restart nobody gets the name that another conversation had
    assert caching.Book().begin("m", ASK).name != caching.Book().begin("m", ASK).name


def test_one_id_of_a_client_for_several_conversations(headers):
    headers(x_session_id="s-1")
    name = lambda system, first="Go.": caching.Call(caching.Book(), "m", [  # noqa: E731
        {"role": "system", "content": system}, {"role": "user", "content": first},
        {"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}]).name
    bill = "x-anthropic-billing-header: cc_version=2; cch={};\nYou build."
    assert name("You build.") == name("You build.") != name("Find a title.")
    assert name("You build.") != name("You build.", "Look at the tests.")
    assert name(bill.format("a1")) == name(bill.format("b2")) == name("You build.")
    assert name("x").startswith("s-1-")


async def test_a_call_that_fails_or_is_left_gives_its_name_free(net):
    n = net(one("meridian"), answer=lambda r, k: httpx.Response(500, text="no") if k == 2
            else answer_of(r, f"answer {k}"))
    r, _ = await n.pool.chat(CLAUDE, ASK)
    more = ASK + [{"role": "assistant", "content": r.content}, {"role": "user", "content": "On."}]
    with pytest.raises(AllBackendsFailed):
        await n.pool.chat(CLAUDE, more)
    n.pool.backends["b"].cooldown_until = 0
    n.pool.backends["b"].healthy = True
    await n.pool.chat(CLAUDE, more)
    assert len({x.headers["x-session-affinity"] for x in n.sent}) == 1
    book = n.pool.book
    left = n.pool.chat_stream(CLAUDE, ASK)
    try:
        await anext(left)
    except (AllBackendsFailed, StopAsyncIteration):
        pass
    await left.aclose()
    assert not any(c.busy for cs in book._by.values() for c in cs)


async def test_a_call_that_moves_to_another_server_keeps_its_name(net):
    a, b = one("meridian")[0], one("meridian")[0].model_copy(update={
        "name": "c", "url": "http://192.0.2.8:3456", "priority": 1})
    n = net((a, [CLAUDE]), (b, [CLAUDE]), answer=lambda r, k: httpx.Response(500, text="no")
            if k == 1 else answer_of(r, "x"))
    assert (await n.pool.chat(CLAUDE, ASK))[1] in ("b", "c")
    assert len(n.sent) == 2 and len({x.url.host for x in n.sent}) == 2
    assert len({x.headers["x-session-affinity"] for x in n.sent}) == 1


async def test_a_question_that_cannot_be_read_leaves_nothing_taken(net, monkeypatch):
    n = net(one("meridian"))

    def bad(*a):
        raise ValueError("x")
    with monkeypatch.context() as m:
        m.setattr(caching, "Call", bad)
        with pytest.raises(ValueError):
            await n.pool.chat(CLAUDE, ASK)
        with pytest.raises(ValueError):
            await anext(n.pool.chat_stream(CLAUDE, ASK))
    assert n.pool.backends["b"].busy == 0 and not n.pool._calls


def test_the_book_stays_small():
    book = caching.Book()
    for i in range(caching._KEEP + 50):
        book.end(book.begin("m", [{"role": "user", "content": f"q{i}"}]), "a", done=True)
    for _ in range(caching._PER_START + 9):
        book.end(book.begin("m", ASK), "a", done=True)
    assert len(book._by) <= caching._KEEP
    assert max(len(v) for v in book._by.values()) <= caching._PER_START


# ------------------------------------------------------------------ one-time calls

async def test_a_one_time_call_is_cached_for_five_minutes(net, headers):
    n = net(one("meridian"))
    headers(x_session_id="review-1", x_foundry_one_time="1")
    await n.pool.chat(CLAUDE, ASK)
    await n.pool.chat(CLAUDE, ASK)
    await n.pool.chat(CLAUDE, [{"role": "user", "content": "Another review."}])
    # its own steps with a tool stay together
    await n.pool.chat(CLAUDE, ASK + [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "1", "function": {"name": "read", "arguments": {}}}]},
        {"role": "tool", "content": "text", "tool_call_id": "1"}])
    names = [x.headers["x-session-affinity"] for x in n.sent]
    assert names[0] == names[1] == names[3] != names[2]
    assert all(x.headers["x-meridian-cache-ttl"] == "5m" for x in n.sent)
    five = usage.estimate_cost_usd(None, 1_000_000, 0, binfo={"type": "anthropic-api"}, model=CLAUDE)
    headers(x_session_id="work-1")
    await n.pool.chat(CLAUDE, ASK)
    assert "x-meridian-cache-ttl" not in n.sent[-1].headers
    hour = usage.estimate_cost_usd(None, 1_000_000, 0, binfo={"type": "anthropic-api"}, model=CLAUDE)
    assert (five, hour) == (5.0, 8.0)


async def test_a_one_time_call_on_anthropics_api(net, headers):
    n = net(one("anthropic"))
    n.pool.backends["b"].protocol.cache_ttl = "1h"
    await n.pool.chat(CLAUDE, ASK)
    assert '"ttl": "1h"' in json.dumps(n.body)
    headers(x_foundry_one_time="1")
    await n.pool.chat(CLAUDE, ASK)
    assert '"1h"' not in json.dumps(n.body) and '"cache_control"' in json.dumps(n.body)


@pytest.mark.parametrize("model, tokens_, dollars", [
    ("claude-fable-5-2", 100_000, 1.6), ("claude-opus-5-6", 100_000, 0.8),
    ("claude-sonnet-5-6", 100_000, 0.4), ("claude-haiku-5-5", 100_000, 0.02),
    ("claude-haiku-5-5", 200_000, 0.2)])
def test_prices(model, tokens_, dollars):
    assert usage.anthropic_api_cost(model, tokens_, 0, 0) == pytest.approx(dollars)


# ------------------------------------------------------------------ the size of a conversation

LONG = [{"role": "user", "content": "word " * 60_000}]       # 300,000 characters, 150k tokens


def inner(*calls):
    use = lambda a, r, w: {"input_tokens": a, "cache_read_input_tokens": r,  # noqa: E731
                           "cache_creation_input_tokens": w, "output_tokens": 5}
    total = use(*(sum(c[i] for c in calls) for i in range(3)))
    return {**total, "iterations": [{"type": "message", **use(*c)} for c in calls]}


async def test_the_last_inner_call_is_the_size_and_the_sum_is_what_was_used(net):
    n = net(one("meridian"), answer=lambda r, k: httpx.Response(200, json={
        "content": [{"type": "text", "text": "x"}], "usage": inner((10, 24_000, 153_000),
                                                                   (10, 177_000, 900))}))
    r, _ = await n.pool.chat(CLAUDE, LONG)
    assert r.prompt_tokens == 354_920 and r.context_tokens == 177_910
    told = result_stats(r, 1)                                # the client's own overflow count
    assert told["prompt_tokens"] == 177_910 >= told["cached_tokens"]


async def test_a_sum_without_a_word_about_it_is_set_aside_and_real_growth_is_not(net):
    sizes = iter([150_000, 310_000, 155_000, 400_000])
    n = net(one("meridian"), answer=lambda r, k: answer_of(r, f"a{k}", next(sizes)))
    talk = list(LONG)

    async def turn(add=""):
        nonlocal talk
        r, _ = await n.pool.chat(CLAUDE, talk)
        talk = talk + [{"role": "assistant", "content": r.content},
                       {"role": "user", "content": "on " + add}]
        return r
    assert (await turn()).context_tokens == 0
    r = await turn()
    assert r.prompt_tokens == 310_000 and 150_000 <= r.context_tokens < 160_000
    assert (await turn("word " * 100_000)).context_tokens == 0
    assert (await turn()).context_tokens == 0                # as big as what was sent


@pytest.mark.parametrize("text", ["0,7,", "\u6f22", "word "])
def test_growth_is_never_hidden_whatever_the_text_is(text):
    book = caching.Book()
    size = lambda chars, used, out=0, **kw: caching.context_size(  # noqa: E731
        book, "n", CLAUDE, [{"role": "user", "content": (text * chars)[:chars]}], None, used, 0,
        out, **kw)
    assert size(20_000, 20_100, 40_000) == (20_100, False)
    assert size(20_100, 60_000) == (60_000, False)           # its own long answer is in it now
    assert size(208_000, 248_000) == (248_000, False)        # a token for every character
    got, aside = size(208_100, 500_000)                      # nothing came, twice as much counted
    assert aside and 248_000 <= got < 249_000
    assert size(208_200, 500_000)[1]                         # and once more
    assert size(208_300, 500_000, inner=False) == (500_000, False)
    assert caching.way("ollama").inner is caching.way("llamacpp").inner is False


def test_a_frame_carries_the_size_and_the_way_it_came():
    r = ChatResult(content="x", prompt_tokens=10, context_tokens=6, streamed=True)
    again = ChatResult.from_done_frame({**r.done_frame(), "done": True})
    assert (again.context_tokens, again.streamed) == (6, True)


def test_a_doubled_reading_is_judged_by_what_was_read_again():
    row = lambda ts, p, c, size=None: {  # noqa: E731
        "ts": f"2026-12-26T10:{ts:02d}:00+00:00", "model": CLAUDE, "conversation": "c",
        "prompt_tokens": p, "cached_tokens": c, "context_tokens": size, "wall_ms": 1000}
    [a, b, c] = judge_calls([row(0, 170_000, 0), row(1, 355_000, 202_000, 178_000),
                             row(2, 360_000, 350_000, 180_000), row(3, 182_000, 180_000)], 300)
    assert (a["again"], a["fresh"]) == (True, 153_000)
    assert not b["again"] and not c["again"]


@pytest.mark.parametrize("model, fam, chars", [
    ("claude-opus-5-6", "claude", 2.0), ("anthropic/claude-haiku-5.5", "claude", 2.0),
    ("gpt-5.6-codex", "gpt", 3.0), ("openai/gpt-oss-120b", "", 2.5), ("qwen3", "", 2.5), ("", "", 2.5)])
def test_characters_a_token(model, fam, chars):
    assert tokens.family(model) == fam and tokens.family_chars(model) == chars


# ------------------------------------------------------------------ paid connections stay out

SUB = BackendConfig(name="plan", type="anthropic-compatible", url="http://192.0.2.7:3456", priority=50)
PAID = BackendConfig(name="api", type="anthropic-api", url="https://api.anthropic.com", priority=100)


async def test_a_paid_connection_does_not_take_over(net, tmp_path):
    n = net((SUB, [CLAUDE]), (PAID, [CLAUDE, "claude-only-here"]))      # not of the plan, and Claude's
    assert (await n.pool.chat(CLAUDE, ASK))[1] == "plan"
    assert n.pool.available_models()[CLAUDE] == ["plan"]
    assert [b["name"] for b in n.pool.backend_infos(CLAUDE)] == ["plan"]
    with pytest.raises(AllBackendsFailed, match="is blocked: it is a Claude model"):
        await n.pool.chat("claude-only-here", ASK)
    s = n.pool.backends["plan"]
    s.healthy, s.models, s.cooldown_until = False, [], float("inf")      # it is down
    for call in (n.pool.chat(CLAUDE, ASK),
                 anext(n.pool.chat_stream(CLAUDE, ASK))):
        with pytest.raises(AllBackendsFailed, match="paid per use: it does not take over"):
            await call
    assert CLAUDE not in n.pool.available_models()
    assert all("anthropic.com" not in str(x.url) for x in n.sent)
    # a restart while it is down, or switched off by hand, changes nothing
    again = Net(tmp_path / "n.sqlite", (SUB.model_copy(update={"enabled": False}), []),
                (PAID, [CLAUDE]))
    with pytest.raises(AllBackendsFailed, match="subscription plan"):
        await again.pool.chat(CLAUDE, ASK)
    # nor does taking it out of the settings: only the owner's switch does
    alone = Net(tmp_path / "n.sqlite", (PAID, [CLAUDE]))
    with pytest.raises(AllBackendsFailed, match="You had the Claude subscription plan"):
        await alone.pool.chat(CLAUDE, ASK)
    may = net((SUB, [CLAUDE]), (PAID, [CLAUDE]), paid_may_take_over=True)
    assert (await may.pool.chat(CLAUDE, ASK))[1] == "api"


async def test_no_way_around_it_and_the_names_it_goes_by(net):
    n = net((SUB, ["claude-haiku-4-5", CLAUDE]),
            (PAID, ["claude-haiku-4-5-20251001", CLAUDE]))
    s = n.pool.backends["plan"]
    s.healthy, s.cooldown_until = False, float("inf")
    for pin in (None, "api", "*first"):
        request_context.pin_backend(pin)
        try:
            for m in (CLAUDE, "claude-haiku-4-5-20251001"):
                with pytest.raises(AllBackendsFailed, match="does not take over"):
                    await n.pool.chat(m, ASK)
        finally:
            request_context.pin_backend(None)
    with pytest.raises(AllBackendsFailed, match="does not take over"):
        await n.pool.embed(CLAUDE, ["x"])
    assert n.sent == [] and n.pool.available_models() == {}


def test_the_list_of_models_looks_at_the_subscriptions_once(net, monkeypatch):
    api = BackendConfig(name="api", type="openai-compatible", url="https://api.openai.com/v1")
    n = net((SUB, [f"m{i}" for i in range(300)]), (api, [f"m{i}" for i in range(400)]))
    seen, plans = [], InternalPool._plans
    with monkeypatch.context() as m:
        m.setattr(InternalPool, "_plans", lambda self: seen.append(1) or plans(self))
        got = n.pool.available_models()
    assert len(seen) == 1 and got["m299"] == ["plan"] and got["m300"] == ["api"]


def conf(*backends, **pool):
    return AppConfig.model_validate({"backend_pool": {**pool, "internal": {
        "backends": [b.model_dump() for b in backends]}}})


def test_only_the_owner_lets_a_paid_connection_take_over():
    off, on = conf(SUB, PAID), conf(SUB, PAID, paid_may_take_over=True)
    assert us.loosens(off, on) == "backend_pool.paid_may_take_over"
    assert us.loosens(on, off) == "" == us.loosens(on, on)


def test_what_a_save_tells():
    pool = types.SimpleNamespace(backends={n: types.SimpleNamespace(models=[CLAUDE])
                                           for n in ("plan", "api")})
    [note] = connections.notes(conf(SUB), conf(SUB, PAID), pool)
    assert "stays out" in note and CLAUDE in note
    [note] = connections.notes(conf(SUB, PAID), conf(SUB, PAID, paid_may_take_over=True), pool)
    assert "comes before plan" in note
    twin = SUB.model_copy(update={"name": "old", "url": "http://192.0.2.7:3456/"})
    [note] = connections.notes(conf(SUB), conf(SUB, twin), pool)
    assert "same address" in note
    assert connections.notes(conf(SUB, twin, PAID), conf(SUB, twin, PAID), pool) == []


def raw(*backends):
    return {"backend_pool": {"internal": {"backends": list(backends)}}}


def test_a_changed_connection_is_told_without_a_key(tmp_path):
    e = Env(tmp_path / "g.sqlite")
    a = {"name": "x", "type": "anthropic-api", "url": "https://api.anthropic.com", "api_key": "sk-1"}
    b = {**a, "api_key": "sk-2", "priority": 7}
    assert connections.tell(e.svc, raw(), raw(a), "by the owner") == 1
    assert connections.tell(e.svc, raw(a), raw(b), "by the owner") == 1
    assert connections.tell(e.svc, raw(b), raw(), "by the owner") == 1
    assert connections.tell(e.svc, raw(b), raw(b)) == 0
    assert connections.tell(e.svc, raw(a), raw({**a, "meridian_session_affinity": False})) == 0
    told = e.cc.alerts(None, "open", 50)
    assert {t["title"] for t in told} == {"Connection x added", "Connection x changed",
                                          "Connection x removed"}
    text = json.dumps(told, default=str)
    assert "sk-" not in text and "api_key (another key), priority" in text
    assert "Its calls count as paid per use" in text and "by the owner" in text


def test_a_proxys_key_and_the_file_itself(tmp_path):
    from foundry_router.configops import ConfigHistory
    e = Env(tmp_path / "g.sqlite")
    lite = lambda key: {"backend_pool": {"mode": "litellm", "litellm": {  # noqa: E731
        "url": "http://192.0.2.5:4000", "api_key": key}}}
    assert connections.tell(e.svc, lite("sk-1"), lite("sk-2")) == 1
    text = json.dumps(e.cc.alerts(None, "open", 50), default=str)
    assert "api_key (another key)" in text and "sk-" not in text and "by the router itself" in text
    h = ConfigHistory.__new__(ConfigHistory)
    h.svc, h._found = e.svc, (raw(), raw({"name": "y", "type": "ollama", "url": "http://192.0.2.6:1"}))
    h.tell_connections()
    h.tell_connections()                                     # once
    told = [a for a in e.cc.alerts(None, "open", 50) if a["title"] == "Connection y added"]
    assert len(told) == 1 and "in the config file" in json.dumps(told, default=str)


def test_a_save_on_the_page_tells_it_and_drops_the_old_switches(app, client):
    svc = app.state.services
    store = svc.config_store
    store.raw["usage_guard"] = {"cache_alarm": False}
    old = {**SUB.model_dump(exclude_none=True), "meridian_session_affinity": False}
    r = client.post("/admin/api/config/backends", json=[old])
    assert r.status_code == 200, r.text
    assert "meridian_session_affinity" not in json.dumps(store.raw) and "usage_guard" not in store.raw
    assert store.config.usage_guard.enabled
    [told] = [a for a in svc.control.alerts(None, "open", 99) if a["title"] == "Connection plan added"]
    assert "on a page without a sign-in" in told["detail"]
    r = client.post("/admin/api/config/pool", json={"paid_may_take_over": True})
    assert r.status_code == 403 and not store.config.backend_pool.paid_may_take_over
    assert client.post("/admin/api/config/pool", json={"paid_may_take_over": "yes"}).status_code == 400
    assert client.post("/admin/api/config/pool", json={"paid_may_take_over": False}).status_code == 200
    got = client.get("/admin/api/backends/cache").json()["backends"]
    assert got["plan"]["state"] == "none" and "names its conversation" in got["plan"]["keeps"]
    page = (Path(us.__file__).parent / "ui/static/index.html").read_text(encoding="utf-8")
    assert 'id="pool-paid"' in page and "paid_may_take_over:" in page
    assert "cache_alarm" not in page and "meridian_session_affinity" not in page


# ------------------------------------------------------------------ watching

LOCAL = BackendConfig(name="local", type="openai-compatible", flavor="llamacpp",
                      url="http://192.0.2.9:8080/v1")


def test_a_local_model_that_reads_again_is_a_warning_and_no_stop(tmp_path):
    e = Env(tmp_path / "g.sqlite", LOCAL)
    grow(e, 9, lambda before: 1_000, model="qwen", backend="local")
    e.g.check()
    [a] = e.cc.alerts(None, "open", 50)
    assert a["severity"] == "warning" and "reads conversations again" in a["title"]
    assert not e.g.hold()["hold"] and e.g.stops() == []
    e.g.check()
    assert len(e.alerts()) == 1
    grow(e, 9, lambda before: before, model="qwen", backend="local", conv="c2")
    e.g.check()
    assert e.g.alarms() == []


def test_the_share_of_the_cache_for_the_page_and_one_word_a_day(tmp_path):
    quiet = LOCAL.model_copy(update={"name": "quiet"})
    idle = LOCAL.model_copy(update={"name": "idle"})
    e = Env(tmp_path / "g.sqlite", LOCAL, quiet, idle, local_fresh_tokens=900_000_000)
    grow(e, 8, lambda before: 30_000, model="qwen", backend="local")
    grow(e, 3, lambda before: 0, model="qwen", backend="quiet")
    got = e.g.cache_shares()
    assert got["local"]["state"] == "bad" and 25 < got["local"]["pct"] < 35
    assert got["local"]["calls"] == got["local"]["again"] == 7
    assert (got["quiet"]["state"], got["idle"]["state"]) == ("untold", "none")
    assert e.g.check_shares() == ["local"] and e.g.check_shares() == []
    e.now += 400
    assert e.g.check_shares() == []
    [a] = e.cc.alerts(None, "open", 50)
    assert a["title"] == "local: the prompt cache is hardly used" and a["severity"] == "warning"


def test_the_page_waits_for_the_watch_that_is_running(tmp_path):
    import threading
    e = Env(tmp_path / "g.sqlite", LOCAL)
    got = []
    t = threading.Thread(target=lambda: got.append(e.g.cache_shares()))
    with e.g._lock:
        t.start()
        t.join(0.3)
        assert not got
    t.join(10)
    assert got and "local" in got[0]


def test_a_budget_counts_a_request_as_its_model_does():
    from foundry_router.budget import estimate_tokens
    size = {m: estimate_tokens(LONG, m) for m in (CLAUDE, GPT, "qwen3", "")}
    assert size[CLAUDE] > size["qwen3"] > size[GPT] > size[""] >= 75_000


def test_the_sample_keeps_the_size_and_how_the_answer_came(tmp_path):
    from foundry_router import perf_history
    db = Database(tmp_path / "p.sqlite")
    perf_history.record_sample(db, model="m", backend="b", prompt_tokens=355_000, context_tokens=178_000,
                               streamed=False)
    r = db.query_one("SELECT prompt_tokens, context_tokens, streamed FROM perf_samples")
    assert tuple(r.values()) == (355_000, 178_000, 0)


def test_the_name_is_stored_as_a_hash(headers):
    headers(x_session_id="somebody@example.com")
    assert "somebody" not in conversation_id(CLAUDE, ASK)


# ------------------------------------------------------------------ what the watch gets to see

def talk(i, system="You write code.", first="Build the gate.", note=""):
    """Call number `i` of a conversation: the history grows by one turn each time."""
    out = [{"role": "system", "content": system}, {"role": "user", "content": first}]
    out += [{"role": "assistant", "content": "a"}, {"role": "user", "content": note}] if note else []
    for k in range(i):
        out += [{"role": "assistant", "content": f"a{k}"}, {"role": "user", "content": f"q{k}"}]
    return out


class Read:
    """A server whose calls read what they are told from the cache."""

    def __init__(self):
        self.prompt = self.cached = self.n = 0

    async def chat(self, model, messages, **kw):
        self.n += 1
        return ChatResult(content=f"a{self.n - 1}", prompt_tokens=self.prompt,
                          completion_tokens=20, cached_tokens=self.cached)

    async def chat_stream(self, model, messages, **kw):
        r = await self.chat(model, messages)
        yield {"content": r.content, "done": False}
        yield {"content": "", "done": True, "prompt_tokens": r.prompt_tokens,
               "completion_tokens": 20, "cached_tokens": r.cached_tokens}


@pytest.fixture()
def watch(tmp_path, headers):
    """run(make, cached, stream=, after=): ten calls through the pool, their samples as the router
    stores them, and what the watch says. `make(i)` = the messages of call i."""
    from foundry_router import telemetry
    from foundry_router.registry import ModelRegistry
    from foundry_router.usage_guard import _iso
    e = Env(tmp_path / "w.sqlite")
    [b] = [s.config for s in e.svc.pool.backends.values()]
    pool = InternalPool([b], BackendPoolConfig(), client=None, db=e.db)
    s, server, known = pool.backends[b.name], Read(), ModelRegistry(e.db)
    s.protocol, s.healthy, s.models = server, True, {CLAUDE}
    e.svc.pool = pool

    async def answer(messages, stream):
        if not stream:
            r = await pool.chat(CLAUDE, messages)
            return r[0] if isinstance(r, tuple) else r
        async for c in pool.chat_stream(CLAUDE, messages):
            if isinstance(c, ChatResult):
                return c
            if c.get("done"):
                return ChatResult.from_done_frame(c)

    def run(make, cached=lambda before: 0, stream=False, after=60.0, step=2_000):
        before = 0
        for i in range(10):
            server.prompt = 100_000 + step * i
            server.cached, before = cached(before), server.prompt
            r = asyncio.run(answer(make(i), stream))
            telemetry.record_call(e.db, known, model=CLAUDE, backend=b.name, result=r, wall_ms=5000)
            e.now += after
            e.db.execute("UPDATE perf_samples SET ts=? WHERE rowid=(SELECT MAX(rowid) FROM "
                         "perf_samples)", (_iso(e.now),))
        return e.g.check_cache()[b.name], e.g.stop("claude")
    return run


CHANGES = {
    "nothing": lambda i: talk(i),
    "system": lambda i: talk(i, system=f"You write code. It is 12:{i:02d}."),
    "first": lambda i: talk(i, first=f"Build the gate. (the oldest {i} turns were cut)"),
    "middle": lambda i: talk(i, note=f"It is 12:{i:02d}."),
}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("own, what", [
    ("ses_1", "nothing"), ("ses_1", "system"), ("ses_1", "first"), ("ses_1", "middle"),
    ("", "nothing"), ("", "middle")])
def test_history_read_again_is_seen_whatever_changes_in_the_prompt(watch, headers, own, what, stream):
    headers(**({"x_session_id": own} if own else {}))
    v, stop = watch(CHANGES[what], stream=stream)
    assert (v["state"], v["calls"], v["again"]) == ("alarm", 9, 9)
    assert stop["state"] == "stopped" and stop["kind"] == "cache"


@pytest.mark.parametrize("own", ["ses_1", ""])
def test_a_conversation_from_the_cache_is_no_stop(watch, headers, own):
    headers(**({"x_session_id": own} if own else {}))
    v, stop = watch(CHANGES["nothing"], cached=lambda before: before)
    assert (v["state"], v["calls"], v["again"]) == ("", 9, 0) and not stop


def picture(i):
    return [{"role": "system", "content": "You judge pictures."},
            {"role": "user", "content": "Is it good?", "images": [f"picture{i}"]}]


@pytest.mark.parametrize("own, make", [
    ("run-1", lambda i: talk(0, first=f"Review change {i}.")), ("run-1", picture), ("", picture)],
    ids=["one-id", "one-id-pictures", "pictures"])
def test_one_time_questions_are_no_conversation(watch, headers, own, make):
    headers(x_foundry_one_time="1", **({"x_session_id": own} if own else {}))
    v, stop = watch(make)
    assert v["calls"] == 0 and not stop


def test_a_one_time_question_again_after_its_five_minutes(watch, headers):
    """Its prompt is kept for five minutes, also where the connection keeps others for an hour."""
    headers(x_foundry_one_time="1")
    v, stop = watch(lambda i: talk(0), after=400.0, step=0)
    assert v["calls"] == 0 and not stop


def test_the_steps_of_a_one_time_question_are_watched(watch, headers):
    headers(x_foundry_one_time="1", x_session_id="run-1")
    v, stop = watch(CHANGES["system"])
    assert (v["state"], v["again"]) == ("alarm", 9) and stop


def test_the_name_that_is_sent_and_the_one_that_is_stored(headers):
    """Sent: one per conversation, also under one id. Stored: one per id."""
    headers(x_session_id="ses_1")
    a, b = talk(1), talk(1, system="You find a title.")
    assert caching.name_of(CLAUDE, a) != caching.name_of(CLAUDE, b)
    assert conversation_id(CLAUDE, a) == conversation_id(CLAUDE, b) and len(conversation_id(CLAUDE, a)) == 24
