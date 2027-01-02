"""v0.181.434, owner_past.py: a picture stays in the chat with the watching Owner, and what was sent before is sent
again letter by letter, so that the model's cache has it. Everything goes through the router's own addresses; the
model is a stand-in at the pool."""
import base64
import json

import httpx
import pytest

from foundry_router import owner_chat as OC, owner_past as PAST, owner_pics as PIC
from tests.test_owner_chat_v428b import TALK, door, prompt, w  # noqa: F401 (fixtures)
from tests.test_owner_door_v382 import LIMITED
from tests.test_owner_pics_v429f import ONE, TWO, b64, images, png, send
from tests.test_owner_watch_v418 import LOCAL, PAID, SAYS
from tests.test_passthrough_matrix import wired  # noqa: F401 (a fixture)

LOOK = {**TALK, "calls": [{"tool": "get_queue", "args": "{}"}]}


def said(n):
    return {**TALK, "say": f"Answer {n}."}


def whole(call, answer=None):
    """What was sent, letter by letter (and what came back)."""
    return [json.dumps(m, sort_keys=True) for m in call["messages"]] + (
        [json.dumps({"role": "assistant", "content": json.dumps(answer)}, sort_keys=True)] if answer else [])


def turns(w):  # noqa: F811
    return w.db.query(f"SELECT msg, pics, open FROM {PAST.TABLE} ORDER BY msg")


def sent(call):
    return sum(len(i or []) for i in images(call))


# ------------------------------------------------------------------ the prompts of several turns

def test_every_prompt_is_the_one_before_it_with_something_added(w):  # noqa: F811
    """Ten messages, three pictures, looks in between: letter by letter, also in what Claude's connection sends and
    in the name the cache knows the conversation by."""
    from foundry_router.pool.caching import Book
    from foundry_router.pool.protocols import _merge_turns
    w.on(PAID)
    pics, book, names, before = {1: [ONE], 4: [TWO], 5: [png(7, 7)]}, Book(), set(), None
    for n in range(1, 11):
        w.now += 90                                     # (the clock and the state move on: the past does not)
        w.sprint("T-1", "IMPLEMENTING" if n % 2 else "BLOCKED")
        looks = n in (2, 5)
        k = len(w.asked)
        send(w, f"question {n}", *pics.get(n, []), answer=[LOOK, said(n)] if looks else said(n))
        calls = w.asked[k:]
        assert len(calls) == 1 + looks
        for c, back in zip(calls, [LOOK, said(n)] if looks else [said(n)]):
            now = whole(c)
            if before:
                assert now[:len(before)] == before, n
                was, new = _merge_turns(before_raw), _merge_turns(c["messages"])
                assert new[:len(was) - 1] == was[:-1]
            conv = book.begin("m", c["messages"])
            book.end(conv, json.dumps(back), None, True)
            names.add(conv.name)
            before, before_raw = whole(c, back), c["messages"] + [{"role": "assistant", "content": json.dumps(back)}]
    assert len(names) == 1 and [sent(c) for c in w.asked] == [1, 1, 1, 1, 2, 3, 3, 3, 3, 3, 3, 3]
    last = w.asked[-1]["messages"]
    assert last[1]["images"] == [b64(ONE)] and "question 1" in last[1]["content"]
    assert "This is how it stands now:" in last[-1]["content"] and "last messages" not in last[-1]["content"]
    assert w.asked[0]["messages"][1]["content"].count("This is how it stands now:") == 0


def test_the_limit_between_two_cuts_is_one_early_larger_cut(w):  # noqa: F811
    w.on(PAID)
    had, cuts = None, []
    for n in range(1, 16):
        send(w, f"question {n}", png(n, 3), answer=said(n))
        now = whole(w.asked[-1])
        if had and now[:len(had)] != had:
            cuts.append(n)
            assert now[0] == had[0]                     # (the first part stays in the cache)
            assert json.loads(now[1])["images"] == [b64(png(n - 3, 3))]          # the newest ones, oldest first
            digest = json.loads(now[-1])["content"]             # what went stands in words, once
            assert f"question {n - 4} (with 1 picture you do not see any more)" in digest and f"n {n - 3}" not in digest
        elif had:
            assert "last messages in the chat" not in json.loads(now[-1])["content"]
        had = whole(w.asked[-1], said(n))
    assert [sent(c) for c in w.asked] == [1, 2, 3, 4, 5, 6, 7, 8, 4, 5, 6, 7, 8, 4, 5] and cuts == [9, 14]
    assert len(turns(w)) == 5 and len(w.read()["msgs"]) == 30       # on the page every message is still there


def test_the_limit_is_a_setting_and_nought_sends_a_picture_once(w):  # noqa: F811
    w.on(PAID, pictures_sent=0)
    send(w, "look", ONE)
    send(w, "and this?", TWO)
    w.say("well?", TALK)
    assert [sent(c) for c in w.asked] == [1, 1, 0] and [len(c["messages"]) for c in w.asked] == [2, 2, 2]
    assert "look (with 1 picture you do not see any more)" in prompt(w.asked[-1])
    w.on(PAID, pictures_sent=2)
    for p in (ONE, TWO, ONE):
        send(w, "look", p)
    assert [sent(c) for c in w.asked[-3:]] == [1, 2, 1]


@pytest.mark.parametrize("what", ["TURNS", "CHARS"])
def test_a_long_past_is_cut_to_half_and_the_digest_is_back_without_a_picture(w, monkeypatch, what):  # noqa: F811
    w.on(PAID)
    monkeypatch.setattr(PAST, what, {"TURNS": 4, "CHARS": 9000}[what])
    send(w, "look", ONE)
    sizes = []
    while len(w.asked) < 20 and (not sizes or sizes[-1] > 2):
        w.say(f"and {len(sizes)}?", TALK)
        sizes.append(len(w.asked[-1]["messages"]))
    assert sizes[0] == 4 and sizes[-1] == 2 and sizes == sorted(sizes[:-1]) + [2] and len(sizes) > 2
    assert sent(w.asked[-1]) == 0 and turns(w) == [] and "stands above" not in prompt(w.asked[-1])
    w.say("bye", TALK)
    assert turns(w) == [] and len(w.asked[-1]["messages"]) == 2


def test_what_came_between_is_in_the_next_question_and_only_that(w):  # noqa: F811
    w.on(LOCAL)
    w.svc.registry.upsert_auto("qwen-local", "discovery", tags=json.dumps(["vision"]))
    w.say("before", TALK)
    send(w, "look", ONE)
    send(w, "lost", answer=[RuntimeError("down")])
    w.stop()
    w.answers = [SAYS]
    w.step(30)
    w.say("and?", TALK)
    last = w.asked[-1]["messages"]
    assert [m["role"] for m in last] == ["system", "user", "assistant", "user"] and last[1]["images"] == [b64(ONE)]
    assert "before" in last[1]["content"] and "the person wrote: lost" in last[3]["content"]
    assert "you woke and said: " + SAYS["say"] in last[3]["content"]
    assert "before" not in last[3]["content"] and "look" not in last[3]["content"]


# ------------------------------------------------------------------ who gets it

def test_a_model_that_cannot_see_gets_a_sentence_the_same_each_time(w):  # noqa: F811
    w.on(PAID)
    send(w, "What is this?", ONE, TWO, answer=said(1))
    w.on(LOCAL, PAID)
    a = w.say("And now?", said(2))
    first = w.asked[-1]
    assert first["model"] == "qwen-local" and a["note"] == ("qwen-local cannot see pictures, so it answered without "
                                                            "the earlier pictures")
    assert sent(first) == 0 and "2 pictures came with this message. You cannot see pictures" in first["messages"][1]["content"]
    assert "pictures come with" not in prompt(first) and "Answer 1." in first["messages"][2]["content"]
    w.say("Well?", TALK)
    assert whole(w.asked[-1])[:len(whole(first)) + 1] == whole(first, said(2))
    w.on(PAID)                                          # and one that can sees them again
    w.say("You too?", TALK)
    assert sent(w.asked[-1]) == 2 and w.read()["msgs"][-1]["note"] == ""


def test_who_may_not_see_the_figures_gets_no_answer_that_has_them(w):  # noqa: F811
    w.on(PAID)
    send(w, "how much?", ONE, answer={**TALK, "say": "81 % of the week"})
    limited = w.sign_in(LIMITED)
    send(w, "look", TWO, answer=said(2), who=limited)
    assert images(w.asked[-1]) == [None, [b64(TWO)]] and "81 %" not in prompt(w.asked[-1])
    w.say("and?", said(3), who=limited)
    plain = w.asked[-1]
    assert sent(plain) == 1 and "81 %" not in prompt(plain) and plain["messages"][1]["images"] == [b64(TWO)]
    assert "how much? (with 1 picture you do not see any more)" in plain["messages"][1]["content"]
    w.say("all of it", TALK)
    assert sent(w.asked[-1]) == 2 and "81 %" in w.asked[-1]["messages"][2]["content"]
    assert [t["open"] for t in turns(w)] == [0, 1, 1, 0]


# ------------------------------------------------------------------ what is kept, and how long

def test_without_a_picture_nothing_of_it_is_kept(w):  # noqa: F811
    w.on(PAID)
    w.say("hello", TALK)
    send(w, "look", ONE, answer=RuntimeError("down"))           # (no answer: the page asks it again)
    assert turns(w) == [] and [len(c["messages"]) for c in w.asked] == [2, 2]
    w.on(PAID, enabled=False)
    w.on(PAID)
    assert turns(w) == []


def test_a_picture_that_is_gone_is_a_cut_too(w):  # noqa: F811
    w.on(PAID, pictures_keep_mb=0)                              # no cap
    big = [png(n, 2, pad=300 * 1024) for n in (3, 4, 5, 6)]
    for p in big:
        send(w, "look", p)
    assert sent(w.asked[-1]) == w.db.query_one(f"SELECT COUNT(*) AS n FROM {PIC.TABLE}")["n"] == 4
    w.on(PAID, pictures_keep_mb=1)                              # now there is one: the oldest picture goes
    OC.tidy(w.svc, ["proj"], w.now)
    msgs = [m for m in w.read()["msgs"] if m["role"] == "person"]
    assert [(len(m["pics"]), m["pics_gone"]) for m in msgs] == [(0, 1), (1, 0), (1, 0), (1, 0)]
    w.say("and?", TALK)
    assert images(w.asked[-1]) == [None, [b64(big[3])], None, None]


@pytest.mark.parametrize("what", ["the project's cap", "what a provider takes"])
def test_too_many_megabytes_are_one_cut_now_and_then(w, monkeypatch, what):  # noqa: F811
    """Five of these fit. The sixth cuts to half, and not each one after it again."""
    assert PAST.BYTES * 4 // 3 <= 20 * PIC.MB                   # (base64; Claude takes 32 MB a request)
    cap = what == "the project's cap"
    w.on(PAID, pictures_keep_mb=int(cap))
    if not cap:
        monkeypatch.setattr(PAST, "BYTES", PIC.MB)
    had, cuts = None, []
    for n in range(1, 12):
        send(w, f"look {n}", png(n, 2, pad=200 * 1024), answer=said(n))
        if had and whole(w.asked[-1])[:len(had)] != had:
            cuts.append(n)
        had = whole(w.asked[-1], said(n))
    assert cuts == [6, 10] and [sent(c) for c in w.asked] == [1, 2, 3, 4, 5, 2, 3, 4, 5, 2, 3]


# ------------------------------------------------------------------ a provider that refuses it

def refuses(w, monkeypatch, most, why):  # noqa: F811
    """The model answers only when at most `most` pictures come with a call."""
    real = w.chat

    async def chat(model, messages, **kw):
        if sum(len(m.get("images") or []) for m in messages) > most:
            w.answers.insert(0, RuntimeError(why))
        return await real(model, messages, **kw)
    monkeypatch.setattr(w.svc.pool, "chat", chat)


@pytest.mark.parametrize("why", ["plan: anthropic-compat HTTP 413: request_too_large", "plan: HTTP 400: bad request",
                                 "plan: HTTP 500: too many images in this request"])
def test_a_refusal_of_the_earlier_pictures_is_asked_once_more_without_them(w, monkeypatch, why):  # noqa: F811
    w.on(PAID)
    refuses(w, monkeypatch, 3, why)
    got = []
    for n in range(1, 7):
        send(w, f"look {n}", png(n, 2), answer=said(n))
        got.append(w.read()["msgs"][-1])
    assert [m["state"] for m in got] == ["done"] * 6 and [m["text"] for m in got] == [f"Answer {n}." for n in range(1, 7)]
    assert [sent(c) for c in w.asked] == [1, 2, 3, 4, 1, 2, 3]  # the fourth twice, and the next ones in peace
    assert [m["note"] for m in got] == [""] * 3 + [
        "claude-sonnet-5-6 did not take the earlier pictures again, so it answered without"] + [""] * 2
    alone = w.asked[4]["messages"]
    assert len(alone) == 2 and "look 3 (with 1 picture you do not see any more)" in alone[1]["content"]
    assert "stands above" not in alone[1]["content"] and len(turns(w)) == 3


def test_another_failure_or_another_model_keeps_the_past(w, monkeypatch):  # noqa: F811
    w.svc.registry.upsert_auto("qwen-local", "discovery", tags=json.dumps(["vision"]))
    w.on(PAID)
    send(w, "look", ONE)
    send(w, "and?", answer=RuntimeError("down"))                # nobody refused anything: one call
    assert len(w.asked) == 2 and len(turns(w)) == 1
    w.on(PAID, LOCAL)
    send(w, "and?", TWO, answer=[RuntimeError("HTTP 400: no")] * 2 + [said(3)])
    assert [(c["model"], sent(c)) for c in w.asked[2:]] == [("claude-sonnet-5-6", 2), ("claude-sonnet-5-6", 1),
                                                            ("qwen-local", 2)]
    assert len(turns(w)) == 2 and w.read()["msgs"][-1]["note"] == ""


def test_an_answer_goes_again_as_it_was_sent(w):  # noqa: F811
    """Empty lines around it too: the cache knows the prompt letter by letter."""
    w.on(PAID)
    look, end = "\n\n" + json.dumps(LOOK) + "\r\n ", " \n" + json.dumps(said(1)) + "\n"
    send(w, "look", ONE, answer=[look, end])
    was = whole(w.asked[-1]) + [json.dumps({"role": "assistant", "content": end}, sort_keys=True)]
    assert w.asked[-1]["messages"][2]["content"] == look
    w.say("and?", TALK)
    assert whole(w.asked[-1])[:len(was)] == was


def test_it_goes_with_its_messages_and_with_the_project(w):  # noqa: F811
    from foundry_router.new_game import DATA_TABLES
    w.on(PAID, keep_days=7)
    send(w, "look", ONE)
    assert len(turns(w)) == 1 and PAST.TABLE in DATA_TABLES
    w.now += 8 * 86400
    OC.tidy(w.svc, ["proj"], w.now)
    assert turns(w) == []
    w.boss = w.sign_in()
    send(w, "look", ONE)
    OC.project_gone(w.svc, "proj")
    assert turns(w) == []


def test_a_known_key_in_an_answer_is_not_kept(w, monkeypatch):  # noqa: F811
    from foundry_router import configops
    monkeypatch.setattr(configops, "secret_values", lambda svc: {"s3cret-of-the-router"})
    w.on(PAID)
    send(w, "look", ONE, answer={**TALK, "say": "it is s3cret-of-the-router"})
    assert "s3cret-of-the-router" not in json.dumps(w.db.query(f"SELECT * FROM {PAST.TABLE}"))


# ------------------------------------------------------------------ what it counts

def test_kept_pictures_from_the_cache_use_up_no_limit_of_a_key(w, monkeypatch):  # noqa: F811
    from tests import test_owner_watch_v418 as T
    from tests.test_owner_model_v429f import ALL, Out
    from tests.test_owner_pics_v429f import part, turn
    o, real, cached = Out(w), T.ChatResult, [0]
    monkeypatch.setattr(T, "ChatResult", lambda **kw: real(**kw, cached_tokens=cached[0]))
    o.on(PAID)
    o.says(turn("look", part(ONE)))
    assert o.listed(ALL)["used"] == 1000                        # 900 in, 100 out
    cached[0] = 850
    for n in range(3):
        o.says(turn(f"and {n}?"))
        assert sent(w.asked[-1]) == 1
    assert o.listed(ALL)["used"] == 1000 + 3 * 150


def jpeg(w_, h, before=0):
    """The start of a JPEG of this size, with `before` bytes of a camera's own notes in front of it."""
    notes = b"".join(b"\xff\xe1\xff\xff" + b"\0" * 65533 for _ in range(before // 65535))
    return b"\xff\xd8" + notes + b"\xff\xc0\x00\x0b\x08" + h.to_bytes(2, "big") + w_.to_bytes(2, "big") + b"\x01\x01\x11\x00" * 9


@pytest.mark.parametrize("picture, tokens", [
    (b64(png(750, 1000)), 1000), (b64(png(751, 1000)), 1002), (b64(png(3, 2)), 260), (b64(png(8000, 8000)), 5000),
    (b64(jpeg(1500, 1000)), 2000), (b64(jpeg(1500, 1000, 200_000)), 2000), ("data:image/png;base64," + b64(png(1500, 500)), 1000),
    ("A" * 4_000_000, 5000), ("", 5000), ("not one", 5000), (None, 5000)],
    ids=["png-1000", "png-1002", "png-small", "png-largest", "jpeg", "jpeg-long-head", "data-address", "no-picture-long", "empty", "text", "none"])
def test_a_picture_counts_by_its_size_and_one_that_cannot_be_read_as_a_large_one(picture, tokens):
    from foundry_router.context_guard import image_tokens
    assert image_tokens(picture) == tokens


@pytest.mark.parametrize("model, size, tokens", [
    ("claude-sonnet-5-6", (1000, 1000), 1334), ("claude-sonnet-5-6", (1920, 1080), 2765),
    ("claude-opus-4-7", (4000, 3000), 4784), ("anthropic/claude-opus-4.8", (4000, 3000), 4784),
    ("claude-sonnet-5-6", (7728, 300), 344), ("sonnet", (4000, 3000), 4784),
    ("claude-haiku-4-5-20251001", (1000, 1000), 1334), ("claude-haiku-4-5-20251001", (1920, 1080), 1568),
    ("claude-opus-4.6", (4000, 3000), 1568), ("claude-sonnet-4-20250514", (4000, 3000), 1568),
    ("gpt-5.6", (4000, 3000), 5000), ("qwen3-14b-claude-4-distill", (4000, 3000), 5000)])
def test_a_large_picture_counts_no_more_than_the_model_makes_of_it(model, size, tokens):
    """Claude before 4.7: 1,568 pixels and tokens, since then 2,576 and 4,784. Of others nothing is known."""
    from foundry_router import context_guard as CG
    from foundry_router.budget import estimate_tokens
    assert CG.image_tokens(b64(png(*size)), model) == tokens
    words = [{"role": "user", "content": "x"}]
    seen = [{**words[0], "images": [b64(png(*size))]}]
    for count in (lambda m: estimate_tokens(m, model), lambda m: CG.estimate(m, None, model)):
        assert count(seen) - count(words) == tokens


def test_without_a_picture_every_count_is_what_it_was():
    """By the formulas themselves: nothing about pictures may move a chat that has none."""
    from foundry_platform.tokens import family_chars

    from foundry_router import context_guard as CG
    from foundry_router.budget import estimate_tokens
    from foundry_router.pool.caching import Book, context_size
    tools = [{"type": "function", "function": {"name": "read", "parameters": {}}}]
    for model in ("claude-sonnet-5-6", "claude-haiku-4-5", "gpt-5.6", "qwen-local", ""):
        for chars in (0, 1, 4_000, 90_000):
            talk = [{"role": "system", "content": "s"}, {"role": "user", "content": "\u00e9" * chars, "images": []},
                    {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "tool_calls": [{"id": "1"}]},
                    {"role": "tool", "content": "done", "images": None}]
            assert estimate_tokens(talk, model) == int(len(json.dumps(talk)) / (family_chars(model) if model else 4))
            for t in (None, tools):
                CG._ratio.pop(model, None)
                n = sum(CG.message_chars(m) for m in talk) + (len(json.dumps(t, ensure_ascii=False)) if t else 0)
                assert CG.estimate(talk, t, model) == int(n / 3.2)
                for told in (0, 499, 500, 30_000):
                    had = CG._ratio.get(model)
                    CG.learn(model, talk, t, told)
                    r = max(2.0, min(5.0, n / told)) if told else 0
                    want = had if not model or told < 500 else r if had is None else had * 0.7 + r * 0.3
                    assert CG._ratio.get(model) == want, (model, chars, told)
                CG._ratio.pop(model, None)
    assert estimate_tokens("x" * 40) == 10 and estimate_tokens([]) == 0
    book, words = Book(), [{"role": "user", "content": "x" * 400}]
    assert context_size(book, "c", "claude-x", words, None, 1000) == (1000, False)
    more = [*words, {"role": "user", "content": "x" * 388}]         # 400 characters more, at 2.0 a token
    assert context_size(book, "c", "claude-x", more, None, 90_000) == (1000 + 200, True)


def test_a_call_with_a_picture_teaches_how_long_its_words_are(wired, client, monkeypatch):  # noqa: F811
    """Through the router's own address: a long talk that fits is not cut because the last restart was followed by
    calls with pictures only."""
    from foundry_router import context_guard as CG
    from foundry_router.facade.ollama_api import _apply_context_guard
    from tests import test_passthrough_matrix as M
    CG._ratio.pop("llm", None)
    shot, used = b64(png(1280, 720)), [0]

    def answer(req):
        M.SEEN["llama"] = json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": used[0], "completion_tokens": 2}})
    monkeypatch.setattr(M, "_llama", answer)

    def ask(chars, tokens):
        used[0] = tokens
        r = client.post("/api/chat", json={"model": "P-llm", "stream": False, "messages": [
            {"role": "user", "content": "x" * chars, "images": [shot]}]})
        assert r.status_code == 200, r.text
    ask(8_000, 3_229)                                           # more than a tenth is the picture: only an estimate
    assert CG.ratio_for("llm") == CG.DEFAULT_RATIO
    ask(80_000, 20_000 + 1_229)
    assert 3.9 < CG.ratio_for("llm") < 4.1
    wired.personas.upsert("P-llm", context_window=262144, max_output_tokens=32768)
    talk = [{"role": "system", "content": "s"}, {"role": "user", "content": "task", "images": [shot]}] + [
        {"role": "user" if i % 2 else "assistant", "content": "x" * 32_000} for i in range(25)]
    out, note = _apply_context_guard(wired, wired.personas.get("P-llm"), "llm", talk, None, None, None, 32768)
    assert note == "" and out is talk


def test_every_count_of_a_call_has_the_pictures(monkeypatch):
    """The budgets and limits of users, the context guard, and what a local connection or lane takes."""
    from types import SimpleNamespace as NS

    from foundry_router import context_guard as CG
    from foundry_router.budget import estimate_tokens
    from foundry_router.pool.caching import Book, context_size
    from foundry_router.pool.internal import InternalPool
    words = [{"role": "user", "content": "x" * 3200}]
    seen = [{**words[0], "images": [b64(png(1500, 1000)), b64(png(750, 1000))]}]
    for count in (lambda m: estimate_tokens(m, "claude-sonnet-5-6"), lambda m: estimate_tokens(m),
                  lambda m: CG.estimate(m, None, "qwen-local"),
                  lambda m: InternalPool._prompt_size([NS(config=NS(max_prompt_tokens=9000))], m, None, "qwen-local")):
        assert count(seen) - count(words) == 3000
    assert InternalPool._too_long(NS(config=NS(max_prompt_tokens=3500)), CG.estimate(seen, None, ""))
    assert not InternalPool._too_long(NS(config=NS(max_prompt_tokens=3500)), CG.estimate(words, None, ""))
    CG.learn("m-pictures", seen, None, 4000)                    # mostly pictures: that teaches nothing about words
    assert CG.ratio_for("m-pictures") == CG.DEFAULT_RATIO
    book = Book()                                               # a figure that is a sum of inner calls
    context_size(book, "c", "claude-x", words, None, 1000)
    size, aside = context_size(book, "c", "claude-x", seen, None, 90_000)
    assert aside and size == 1000 + 3000


def test_the_context_guard_makes_room_for_a_kept_picture():
    from foundry_router import context_guard as CG
    talk = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    for n in range(12):
        talk += [{"role": "assistant", "content": "a" * 1600}, {"role": "user", "content": f"q{n}" * 300}]
    window = CG.estimate(talk, None, "m") + 1500
    pictured = [*talk[:-1], {**talk[-1], "images": [b64(png(1500, 1500))]}]
    assert CG.estimate(pictured, None, "m") == CG.estimate(talk, None, "m") + 3000 > window
