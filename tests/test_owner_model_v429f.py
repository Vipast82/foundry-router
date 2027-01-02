"""v0.181.434, owner_model.py: a project's chat with its watching Owner as the model Foundry-Owner-<project>,
for a key that opens nothing else. Everything goes through the router's own addresses; the model is a
stand-in at the pool (test_owner_chat_v428b)."""
import asyncio
import json
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import owner_chat as OC, owner_keys as OK, owner_model as OM, owner_watch as OW
from tests.test_keys_v398 import _started, cfg  # noqa: F401 (fixture)
from tests.test_owner_chat_v428b import TALK, door, garden, prompt, users, w  # noqa: F401 (fixtures)
from tests.test_owner_door_v382 import BOSS2, KILO, LIMITED
from tests.test_owner_watch_v418 import LOCAL, PAID, draws

ASK = "/v1/chat/completions"
MODEL = "Foundry-Owner-proj"
PAGE = "/control/api/owner-watch"
ALL, ONE = "phone", "guest"           # by their names; KEYS has what was shown when they were made
KEYS: dict = {}
TITLE = ('### Task:\nGenerate a concise title.\n### Output:\nJSON format: { "title": "your title" }\n'
         '### Chat History:\n<chat_history>\nUSER: the "tags" of T-1\n</chat_history>')


def user(text):
    return {"role": "user", "content": text}


def answer(text):
    return {"role": "assistant", "content": text}


def bearer(k):
    return {"Authorization": f"Bearer {KEYS.get(k, k)}"} if k else {}


class Out:
    """The program outside, and the chat as the page reads it."""

    def __init__(self, w):  # noqa: F811
        self.w, self.c, self.db = w, w.c, w.db
        KEYS.clear()
        self.make(ALL)
        self.make(ONE, projects=["proj"])

    def make(self, name, **more):
        r = self.keys("post", json={"name": name, **more})
        assert r.status_code == 200, r.text
        KEYS[name] = r.json()["key"]
        return KEYS[name]

    def keys(self, method="get", name="", **kw):
        return getattr(self.c, method)(OK.A + name, headers=bearer(BOSS2), **kw)

    def listed(self, name):
        return next(k for k in self.keys().json()["keys"] if k["name"] == name)

    def on(self, *routes, **more):
        self.w.on(*(routes or (LOCAL,)), outside=True, **more)
        return self

    def models(self, k=ALL):
        r = self.c.get("/v1/models", headers=bearer(k))
        assert r.status_code == 200, r.text
        return [m["id"] for m in r.json()["data"]]

    def ask(self, *messages, k=ALL, model=MODEL, **more):
        return self.c.post(ASK, headers=bearer(k), json={"model": model, "messages": list(messages), **more})

    def says(self, *messages, **more):
        r = self.ask(*messages, **more)
        assert r.status_code == 200, r.text
        return r.json()["choices"][0]["message"]["content"]

    def rows(self):
        if not OC._there(self.db, OC.TABLES[0]):
            return []
        return [(r["role"], r["text"]) for r in self.db.query("SELECT role, text FROM owner_chat_msgs ORDER BY id")]


@pytest.fixture()
def o(w):  # noqa: F811
    return Out(w)


@pytest.fixture(autouse=True)
def _cached(monkeypatch):
    """What the stand-in says came from a cache (CACHED)."""
    from tests import test_owner_watch_v418 as T
    real = T.ChatResult
    monkeypatch.setattr(T, "ChatResult", lambda **kw: real(**kw, cached_tokens=CACHED[0]))
    CACHED[0] = 0


CACHED = [0]


def events(r):
    """The JSON lines of a stream; its end mark must be there."""
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream"), r.text
    lines = [x[6:] for x in r.text.split("\n") if x.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    return [json.loads(x) for x in lines[:-1]]


# ------------------------------------------------------------------ off as delivered

def test_off_as_delivered_the_name_does_not_exist_for_anybody(o):
    o.w.on(LOCAL)                                                 # watched, but not for other programs
    assert OW.setting(o.w.svc, "proj").outside is False
    made_up = o.ask(user("hello"), model="Foundry-Owner-nope")
    for k in (ALL, ONE):
        assert o.models(k) == []
        r = o.ask(user("hello"), k=k)
        assert r.status_code == 404 and r.json() == json.loads(made_up.text.replace("-nope", "-proj"))
    assert o.rows() == [] and o.w.asked == []


def test_an_ordinary_key_sees_and_reaches_nothing_new_also_when_it_is_on(o):
    before = {k: o.c.get("/v1/models", headers=bearer(k)).json()["data"] for k in (KILO, None)}
    o.on()
    for k, was in before.items():
        now = o.c.get("/v1/models", headers=bearer(k)).json()["data"]
        assert [m["id"] for m in now] == [m["id"] for m in was] and "Foundry-Owner-" not in json.dumps(now)
        for model in (MODEL, "Foundry-Owner-nope"):
            there = o.ask(user("hello"), k=k, model=model)
            assert there.status_code >= 400 and o.c.get("/v1/models/" + model, headers=bearer(k)).status_code == 404
            assert there.text.replace(model, "X") == o.ask(user("hello"), k=k, model="made-up").text.replace("made-up", "X")
    assert o.ask(user("hello"), k="fnd_a_wrong_key_1234567890").status_code == 401
    assert o.c.get("/v1/models", headers=bearer("fnd_a_wrong_key_1234567890")).status_code == 401
    assert o.rows() == [] and o.w.asked == []


def test_the_page_says_what_it_said_with_it_on(o):
    """A message of the page's own asks the model the very same, whether other programs may join or not."""
    o.w.on(LOCAL)
    o.w.say("hello", TALK)
    o.on()
    o.db.execute("DELETE FROM owner_chat_msgs")
    o.w.say("hello", TALK)
    one, two = o.w.asked
    at = "This time you were not woken"
    assert one["messages"][0] == two["messages"][0] and "on this page." in one["messages"][1]["content"]
    assert one["messages"][1]["content"].split(at)[1] == two["messages"][1]["content"].split(at)[1]


# ------------------------------------------------------------------ one conversation

def test_a_question_from_outside_is_in_the_one_conversation(o):
    o.on()
    assert o.models() == o.models(ONE) == [MODEL]
    assert o.c.get("/v1/models/" + MODEL, headers=bearer(ALL)).json()["id"] == MODEL
    o.w.say("From the page", TALK)
    o.w.answers = [{**TALK, "would": [{"do": "start", "target": "T-1", "detail": "first", "why": "free seat"}]}]
    r = o.ask(user("And from outside?"))
    d = r.json()
    assert d["object"] == "chat.completion" and d["model"] == MODEL and d["choices"][0]["finish_reason"] == "stop"
    said = d["choices"][0]["message"]["content"]
    assert said.startswith(TALK["say"]) and "start the sprint: T-1" in said and "free seat" in said
    assert d["usage"] == {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000}
    v = o.w.read()
    assert [(m["role"], m["text"]) for m in v["msgs"]] == o.rows() == [
        ("person", "From the page"), ("owner", TALK["say"]), ("person", "And from outside?"), ("owner", TALK["say"])]
    assert v["msgs"][2]["by"] == "phone"
    call = o.w.asked[-1]                            # the same call as the page's, with what was said there
    assert (call["client"], call["cls"], call["session"]) == (OC.CLIENT, "A", "owner-chat:proj")
    assert "From the page" in prompt(call) and prompt(call).endswith("The person writes:\nAnd from outside?")
    assert "the page of this chat in Foundry" in prompt(call)
    o.w.say("Back on the page", TALK)
    assert "And from outside?" in prompt(o.w.asked[-1])


def test_a_program_that_sends_its_whole_transcript_writes_only_the_new_message(o):
    o.on()
    talk = []
    for i in range(4):
        talk.append(user(f"question {i}"))
        talk.append(answer(o.says({"role": "system", "content": "You are helpful."}, *talk)))
    assert [t for r, t in o.rows() if r == "person"] == [f"question {i}" for i in range(4)] and len(o.w.asked) == 4
    assert "You are helpful" not in prompt(o.w.asked[-1])
    o.says(*talk, user("question 0"))               # the same words later in the talk are a new question
    assert [t for r, t in o.rows() if r == "person"][-1] == "question 0" and len(o.w.asked) == 5


def test_what_a_program_writes_under_a_persons_words_is_not_kept(o):
    o.on()
    o.says(user([{"type": "text", "text": "What waits?"},
                 {"type": "text", "text": "<environment_details>\nnow: 12:00\n</environment_details>"},
                 {"type": "text", "text": "<system-reminder>plan mode</system-reminder>"}]))
    assert o.rows()[0] == ("person", "What waits?")


def test_a_second_try_of_the_same_request_gets_the_same_answer(o):
    o.on()
    talk = [user("hello"), answer("Hello."), user("status?")]
    one = o.says(*talk)
    assert o.says(*talk) == one and len(o.w.asked) == 1 and len(o.rows()) == 2
    o.says(*talk, k=ONE)                            # another key's question is its own
    assert len(o.w.asked) == 2
    o.w.now += 31
    o.says(*talk, k=ONE)                            # later it is a new question
    assert len(o.w.asked) == 3 and len(o.rows()) == 6


def test_without_a_history_the_same_words_are_the_same_request_only_when_it_got_no_answer(o):
    """"yes", an answer that ends with a question, "yes": nothing in the request tells the two apart."""
    o.on()
    o.w.answers = [{**TALK, "say": "Started. Shall T-2 wait?"}, {**TALK, "say": "It waits."}, {**TALK, "say": "Done."}]
    assert o.says(user("yes")) == "Started. Shall T-2 wait?"
    o.w.now += 5
    assert o.says(user("yes")) == "It waits." and o.rows()[2] == ("person", "yes")
    OM._GIVEN.clear()                               # the program hung up before that answer was there
    assert o.says(user("yes")) == "It waits." and len(o.w.asked) == 2
    assert "Done." in o.ask(user("yes"), stream=True).text and len(o.w.asked) == 3
    o.ask(user("yes"), stream=True)                 # (a stream that was read to its end is given too)
    assert len(o.w.asked) == 4


def test_the_same_words_after_something_else_are_a_new_question(o):
    """A program that sends no history has the same request for every "yes"."""
    o.on()
    o.w.answers = [{**TALK, "say": "First."}, {**TALK, "say": "Shall T-2 wait?"}, {**TALK, "say": "Then it waits."},
                   {**TALK, "say": "It failed."}]
    assert o.says(user("yes")) == "First."
    assert o.says(user("And T-2?")) == "Shall T-2 wait?"
    assert o.says(user("yes")) == "Then it waits."
    o.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text, wake) "
                 "VALUES ('proj', ?, 'wake', 'T-1 failed', 7)", (o.w.now,))
    assert o.says(user("yes")) == "It failed." and len(o.w.asked) == 4


def test_a_running_answer_with_the_figures_is_not_joined_by_a_key_that_lost_them(o):
    o.on()
    gate = asyncio.Event()
    o.w.wait = gate.wait
    got = []
    t = threading.Thread(target=lambda: got.append(o.ask(user("status?"))))
    t.start()
    for _ in range(200):
        if o.w.asked:
            break
        time.sleep(.05)
    o.db.execute("UPDATE owner_chat_keys SET projects='[\"proj\"]' WHERE name=?", (ALL,))
    r = o.ask(user("status?"))
    o.c.portal.call(gate.set)
    t.join(30)
    assert r.status_code == 409 and r.json()["error"]["code"] == "running" and got[0].status_code == 200


def test_the_same_request_twice_at_once_is_one_message_and_another_one_waits(o):
    o.on()
    gate = asyncio.Event()
    o.w.wait = gate.wait
    got = []
    ts = [threading.Thread(target=lambda: got.append(o.ask(user("status?")))) for _ in range(3)]
    for t in ts:
        t.start()
    for _ in range(200):
        if o.w.asked:
            break
        time.sleep(.05)
    other = o.ask(user("something else"))
    assert other.status_code == 409 and other.json()["error"]["code"] == "running"
    o.c.portal.call(gate.set)
    for t in ts:
        t.join(30)
    assert [r.status_code for r in got] == [200] * 3 and len({r.json()["choices"][0]["message"]["content"] for r in got}) == 1
    assert len(o.w.asked) == 1 and [r for r, _t in o.rows()] == ["person", "owner"]


def test_without_an_answer_the_reason_is_said_and_the_next_try_takes_its_place(o):
    o.on(PAID)
    o.w.stopped()
    r = o.ask(user("status?"))
    e = r.json()["error"]
    assert r.status_code == 422 and e["code"] == "no_answer" and "Claude is stopped" in e["message"] and o.w.asked == []
    OW.save(o.w.svc, "proj", {"routes": [LOCAL]}, "boss2")
    o.w.answers = [TALK]
    assert o.says(user("status?")) == TALK["say"]
    assert [r for r, _t in o.rows()] == ["person", "owner"]


def test_a_table_of_the_version_before_gets_its_column(o):
    for sql in OC.SCHEMA[:-1]:
        o.db.execute(sql.replace(", asked TEXT", ""))
    assert "asked" not in {c["name"] for c in o.db.query("PRAGMA table_info(owner_chat_msgs)")}
    o.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text) VALUES ('proj', ?, 'person', 'old')", (o.w.now,))
    o.on()
    o.says(user("new"))
    assert [t for r, t in o.rows() if r == "person"] == ["old", "new"]


# ------------------------------------------------------------------ what a program asks for itself

@pytest.mark.parametrize("messages, want", [
    ([user(TITLE)], {"title": "Owner of proj"}),
    ([user('### Task:\nGenerate tags\n{ "tags": ["a"] }\n<chat_history>x</chat_history>')], {"tags": []}),
    ([user('### Task:\nSuggest\n{ "follow_ups": ["a"] }\n<chat_history>x</chat_history>')], {"follow_ups": []}),
    ([{"role": "system", "content": "You are a title generator. Output only a title."}, user("hello")], None),
    ([user("hello"), answer("hi"), user("Provide a detailed prompt for continuing our conversation above.")], None),
    ([user("hello"), answer("hi"), user("Continue if you have next steps, or stop and ask for clarification if you "
                                        "are unsure how to proceed.")], None),
])
@pytest.mark.parametrize("stream", [False, True])
def test_a_programs_own_request_is_answered_without_a_model_and_not_kept(o, messages, want, stream):
    o.on()
    if stream:
        said = "".join(e["choices"][0]["delta"].get("content", "") for e in events(o.ask(*messages, stream=True)))
    else:
        said = o.says(*messages)
    assert (json.loads(said) if want else said) == (want or "Owner of proj")
    assert o.w.asked == [] and o.rows() == []


@pytest.mark.parametrize("words", [
    "What did we do so far?", "What did we do so far? And what is left for the shop?",
    "Generate a title for this conversation: it goes into my notes", "### Task: look at T-1",
    "Provide a concise title for the plan", "Continue if you have next steps",
    "Provide a detailed prompt for continuing our conversation above"])
def test_what_a_person_may_have_written_is_a_message(o, words):
    o.on()
    o.w.answers = [TALK]
    assert o.says(user(words)) == TALK["say"] and o.rows()[0] == ("person", words)


def test_two_questions_of_such_a_form_are_two(o):
    o.on()
    o.says(user("What did we do so far?"))
    o.says(user("What did we do so far? And what is left?"))
    assert len(o.w.asked) == 2 and len(o.rows()) == 4


@pytest.mark.parametrize("messages, says", [
    ([], "the last message must be yours"), ([user("a"), answer("b")], "the last message must be yours"),
    ([user("  ")], "say something"), ([user("x" * 4001)], "at most 4,000"),
    ([user([{"type": "text", "text": "see"}, {"type": "file", "file": {"file_data": "data:,x"}}])], "without the file"),
    ([user([{"type": "text", "text": "see"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}])],
     "not a PNG")])
def test_what_cannot_be_a_message_is_refused_and_not_kept(o, messages, says):
    o.on()
    r = o.ask(*messages)
    assert r.status_code == 400 and says in r.json()["error"]["message"]
    assert o.rows() == [] and o.w.asked == []
    assert o.ask(user("a"), n=2).status_code == 400
    assert o.c.post(ASK, headers=bearer(ALL), content=b"[1]").status_code == 400


# ------------------------------------------------------------------ streaming

def test_a_stream_says_what_it_waits_for_and_then_the_answer(o):
    o.on()
    o.w.held("ses_T-1")                               # a sprint uses the local model
    gate = asyncio.Event()
    o.w.wait = gate.wait
    got = []
    t = threading.Thread(target=lambda: got.append(o.ask(user("status?"), stream=True,
                                                         stream_options={"include_usage": True})))
    t.start()
    for _ in range(200):
        if o.w.asked:
            break
        time.sleep(.05)
    time.sleep(2.5)
    o.w.answers = [TALK]
    o.c.portal.call(gate.set)
    t.join(30)
    ev = events(got[0])
    assert ev[0]["choices"][0]["delta"] == {"role": "assistant"} and {e["model"] for e in ev} == {MODEL}
    thought = "".join(c["delta"].get("reasoning_content", "") for e in ev for c in e["choices"])
    assert "A sprint uses the local model" in thought
    assert "".join(c["delta"].get("content", "") for e in ev for c in e["choices"]) == TALK["say"]
    assert ev[-2]["choices"][0]["finish_reason"] == "stop" and ev[-1]["choices"] == []
    assert ev[-1]["usage"]["total_tokens"] == 1000


def test_a_stream_without_an_answer_ends_with_the_reason(o):
    o.on()
    o.w.answers = [RuntimeError("down")]
    ev = events(o.ask(user("status?"), stream=True))
    assert ev[-1]["error"]["code"] == "no_answer" and o.rows()[0] == ("person", "status?")


# ------------------------------------------------------------------ the key

def test_the_key_opens_the_chat_and_nothing_else(o):
    o.on()
    for k in (ALL, ONE):
        for method, path in (("post", "/api/chat"), ("post", "/api/generate"), ("get", "/api/tags"),
                             ("post", "/v1/messages"), ("post", "/v1/responses"), ("post", "/v1/completions"),
                             ("post", "/v1/embeddings"), ("post", "/v1/images/generations"), ("get", "/media/x"),
                             ("get", "/admin/api/setup/clients"), ("get", "/v1/foundry/control/overview"),
                             ("post", "/v1/foundry/telemetry/heartbeat"), ("get", "/v1/foundry/secrets/bundle")):
            kw = {} if method == "get" else {"json": {"model": MODEL, "messages": [user("x")]}}
            r = getattr(o.c, method)(path, headers=bearer(k), **kw)
            assert r.status_code == 403 and "nothing else" in r.text, (path, r.status_code, r.text)
        assert o.c.get("/v1/foundry/release-source", headers=bearer(k)).json() == \
            o.c.get("/v1/foundry/release-source").json()
        assert o.c.post("/control/api/login", json={"key": k}).status_code == 401
        assert o.c.get("/control/api/owner-watch?project=proj", headers=bearer(k)).status_code in (401, 403)
        for path in ("/mcp/", "/mcp/owner/"):
            r = o.c.post(path, headers={**bearer(k), "Accept": "application/json, text/event-stream"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code in (401, 403, 404), (path, r.text)
        assert o.models(k) == [MODEL]
    assert o.rows() == []


def test_a_key_for_one_project_learns_nothing_of_another(o):
    o.on()
    o.w.second(LOCAL)
    OW.save(o.w.svc, "secret", {"outside": True}, "boss2")
    assert o.models() == [MODEL, "Foundry-Owner-secret"] and o.models(ONE) == [MODEL]
    for stream in (False, True):
        for model in ("Foundry-Owner-secret", "Foundry-Owner-nope"):
            r = o.ask(user("hello"), k=ONE, model=model, stream=stream)
            assert r.status_code == 404
            assert r.json() == {"error": {"message": f"model '{model}' not found", "type": "invalid_request_error",
                                          "code": "model_not_found"}}
            assert o.c.get("/v1/models/" + model, headers=bearer(ONE)).json() == r.json()
    assert o.rows() == []
    assert o.keys("patch", "/guest", json={"enabled": False}).status_code == 200
    assert o.ask(user("hello"), k=ONE).status_code == 401
    assert o.c.get("/v1/models", headers=bearer(ONE)).status_code == 401
    assert o.keys("patch", "/guest", json={"enabled": True}).status_code == 200 and o.models(ONE) == [MODEL]
    assert o.keys("delete", "/guest").status_code == 200 and o.keys("delete", "/guest").status_code == 404
    assert o.ask(user("hello"), k=ONE).status_code == 401 and [k["name"] for k in o.keys().json()["keys"]] == [ALL]


def test_a_key_limited_to_projects_has_the_pages_limited_view(o):
    o.on()
    o.says(user("how much is left?"), k=ONE)
    o.says(user("how much is left?"))
    assert [r["limited"] for r in o.db.query("SELECT limited FROM owner_chat_msgs WHERE role='person'")] == [1, 0]
    limited = o.w.read(who=o.w.sign_in(LIMITED))["msgs"]
    assert limited[1]["text"] and limited[3]["hidden"]              # the admin's answer is not for such a sign-in


def test_a_key_is_made_by_an_admin_shown_once_and_kept_as_a_hash(o):
    o.on()
    for k in (KILO, LIMITED, ONE):
        r = o.c.post(OK.A, headers=bearer(k), json={"name": "x"})
        assert r.status_code == 403, (k, r.text)
    key_ = o.make("tablet", projects=["proj"], note="in the kitchen")
    assert o.models("tablet") == [MODEL] and key_.startswith(OK.PREFIX)
    k = o.listed("tablet")
    assert (k["projects"], k["enabled"], k["tokens_day"], k["note"]) == (["proj"], True, 200_000, "in the kitchen")
    assert key_ not in o.keys().text and key_ not in json.dumps(o.db.query("SELECT * FROM owner_chat_keys"))
    for bad, code in (({"name": "tablet"}, 409), ({"name": "a/b"}, 400), ({"name": "b", "projects": "proj"}, 400),
                      ({"name": "b", "tokens_day": -1}, 400), ({"name": "b", "tokens_day": True}, 400)):
        r = o.keys("post", json=bad)
        assert r.status_code == code and r.json()["error"], (bad, r.text)
    for bad in ({}, {"projects": []}, {"enabled": 1}, {"tokens_day": "9"}):
        assert o.keys("patch", "/tablet", json=bad).status_code == 400, bad
    assert o.models("tablet") == [MODEL]


@pytest.fixture()
def walked(garden):  # noqa: F811
    """A router with users, a picture in the chat of "garden", and everybody who may come: {who: (client, headers)}."""
    from tests.test_user_access_v426 import h, raw_save, signed_in
    svc, app, who = garden["svc"], garden["app"], {}
    more = {"limited": {"scopes": ["admin"], "projects": ["castle"]}, "kilo": {"scopes": ["inference"]},
            "one-persona": {"scopes": ["admin"], "personas": ["Chat"]}, "operator": {"scopes": ["operator"]},
            "off": {"scopes": ["admin"], "enabled": False}}
    raw_save(garden, lambda raw: raw["clients"].extend(
        {"name": n, "key_hash": OK.client_keys.hash_key(h(n)["Authorization"][7:]), **v} for n, v in more.items()))
    OC.ensure(svc.db)
    mid = svc.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text, open, pics) VALUES "
                         "('garden', 1, 'person', 'x', 1, 1)")
    svc.db.execute("INSERT INTO owner_chat_pics (project, msg, mime, data) VALUES ('garden', ?, 'image/png', x'00')",
                   (mid,))
    OK.make(svc, "there", [], "ada", by="ada")

    def fresh():
        return TestClient(app, base_url="https://testserver")
    who["no key"] = fresh(), {}
    for n in ("ops", "coord", "robin.tool", *more):
        who["key " + n] = fresh(), h(n)
    for n in ("ada", "robin", "kim"):
        who["user " + n] = signed_in(garden, n)
    for way, names in (("/auth/login", ("ops", "limited", "one-persona")),       # the admin page's session of a key,
                       ("/control/api/login", ("ops", "limited", "one-persona", "operator"))):      # and the other's
        for n in names:
            c = fresh()
            assert c.post(way, json={"key": h(n)["Authorization"][7:]}).status_code == 200, (way, n)
            who[f"{way[1:5]} {n}"] = c, {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}
    for n, u in (("chat", "ada"), ("chat-off", "ada"), ("robins-chat", "robin")):
        who["chat " + n] = fresh(), bearer(OK.make(svc, n, [], u, by="ada"))
    OK.change(svc, "chat-off", {"enabled": False})
    return svc, who


def test_every_new_address_with_every_kind_of_key_and_sign_in(walked):
    """The keys are a full admin's, by the one rule of the Owner's other settings. The picture is for who sees the
    project on its page."""
    svc, who = walked
    got = {}
    for name, (c, h) in who.items():
        n = len(OK.rows(svc.db))
        codes = [c.get(OK.A, headers=h).status_code,
                 c.post(OK.A, headers=h, json={"name": "new", "owner": "ada"}).status_code,
                 c.patch(OK.A + "/there", headers=h, json={"tokens_day": 7}).status_code,
                 c.delete(OK.A + "/new", headers=h).status_code]
        assert len(OK.rows(svc.db)) == n, name
        used = next(r["tokens_day"] for r in OK.rows(svc.db) if r["name"] == "there")
        assert used == (7 if codes[2] == 200 else OK.TOKENS_DAY), name
        svc.db.execute("UPDATE owner_chat_keys SET tokens_day=? WHERE name='there'", (OK.TOKENS_DAY,))
        got[name] = (codes, c.get(PAGE + "/chat/picture", headers=h, params={"project": "garden", "id": 1}).status_code)
    full = {"key ops", "user ada", "auth ops"}
    assert {n for n, (codes, _p) in got.items() if codes == [200] * 4} == full
    assert all(set(codes) <= {401, 403} for n, (codes, _p) in got.items() if n not in full)
    sees = {"user ada", "user robin", "auth ops", "auth one-persona", "cont ops", "cont one-persona", "cont operator"}
    assert {n for n, (_c, p) in got.items() if p == 200} == sees
    assert {p for n, (_c, p) in got.items() if n not in sees} <= {401, 403, 404}


def test_the_owners_settings_and_look_now_are_a_full_admins(walked, monkeypatch):
    """Every sign-in that sees the project, at both addresses. Who is refused changes nothing and starts no look, and
    its page shows neither."""
    svc, who = walked
    begun = []

    async def start(_svc, pid, by):
        begun.append((pid, by))
    monkeypatch.setattr(OW, "start", start)
    full = {"user ada", "auth ops", "cont ops"}
    for name in (*sorted(full), "auth one-persona", "cont one-persona", "cont operator", "user robin"):
        c, h = who[name]
        v = c.get(PAGE, params={"project": "garden"}).json()
        assert (v["admin"], "settings" in v) == (name in full,) * 2, name
        keep = 40 + len(name)
        r = c.put(PAGE + "/settings", headers=h, json={"project": "garden", "keep_days": keep, "outside": True})
        look = c.post(PAGE + "/look", headers=h, json={"project": "garden"})
        now = OW.setting(svc, "garden")
        if name in full:
            assert r.status_code == look.status_code == 200 and now.keep_days == keep and now.outside, (name, r.text)
            assert len(begun) == 1, name
        else:
            assert (r.status_code, look.status_code) == (403, 403) and now.keep_days != keep, (name, r.text)
            assert r.json()["code"] == "admin_only" and begun == [], name
        begun.clear()


def test_without_users_the_settings_are_closed_to_a_key_limited_to_personas(o):
    from tests.test_owner_door_v382 import PERSONAS
    o.on()
    for key, code in ((PERSONAS, 403), (LIMITED, 403), (BOSS2, 200)):
        s, h = o.w.sign_in(key)
        assert s.put(PAGE + "/settings", headers=h, json={"project": "proj", "keep_days": 33}).status_code == code, key
        assert (OW.setting(o.w.svc, "proj").keep_days == 33) is (code == 200)
        if code == 403:
            assert s.post(PAGE + "/look", headers=h, json={"project": "proj"}).status_code == 403
    assert o.w.asked == []


def test_without_users_a_limited_key_and_no_key_manage_none_either(o):
    from tests.test_owner_door_v382 import OPERATOR, PERSONAS
    o.on()
    for k, code in ((BOSS2, 200), (LIMITED, 403), (PERSONAS, 403), (OPERATOR, 403), (KILO, 403), (ONE, 403), ("", 403)):
        h = bearer(k)
        for r in (o.c.get(OK.A, headers=h), o.c.post(OK.A, headers=h, json={"name": "n"}),
                  o.c.patch(OK.A + "/" + ONE, headers=h, json={"tokens_day": 9}), o.c.delete(OK.A + "/n", headers=h)):
            assert r.status_code == code, (k, r.request.method, r.text)
    assert [r["name"] for r in OK.rows(o.db)] == [ONE, ALL]


def test_nothing_of_such_a_key_is_in_the_configuration(o):
    """An older version reads the configuration and refuses what it does not know; it does not look at the table."""
    from foundry_router.config import ClientConfig
    o.on()
    text = json.dumps(o.w.svc.config_store.raw, default=str)
    assert "owner_chat" not in text and KEYS[ALL] not in text and OK.client_keys.hash_key(KEYS[ALL]) not in text
    assert "owner_chat" not in str(ClientConfig.model_fields["scopes"].annotation)
    assert "owner_chat" not in o.c.get("/admin/api/setup/clients", headers=bearer(BOSS2)).json()["scopes"]
    r = o.c.post("/admin/api/setup/clients", headers=bearer(BOSS2), json={"name": "x", "scopes": ["owner_chat"]})
    assert r.status_code == 400


def test_a_key_is_never_taken_for_no_key_at_all(o):
    o.on()
    save = o.w.svc.config_store.save
    save(lambda raw: raw.setdefault("client_auth", {}).update(unknown_keys="anonymous"))
    r = o.keys("post", json={"name": "x"})                        # an older version would let it in as no key
    assert r.status_code == 409 and "unknown keys" in r.json()["error"]
    o.keys("patch", "/guest", json={"enabled": False})
    assert o.c.get("/v1/models", headers=bearer(ONE)).status_code == 401
    assert o.c.get("/v1/models", headers=bearer("fnd_some_other_key_123456")).status_code == 200


def test_a_removed_project_takes_its_keys_along(o):
    o.on()
    o.make("two", projects=["proj", "other"])
    OC.project_gone(o.w.svc, "proj")
    assert {k["name"]: k["projects"] for k in o.keys().json()["keys"]} == {ALL: [], "two": ["other"]}
    assert o.c.get("/v1/models", headers=bearer(ONE)).status_code == 401 and o.models("two") == []


def test_a_request_that_is_too_large_is_refused_before_it_is_read(o, monkeypatch):
    o.on(pictures=1, picture_mb=1)
    monkeypatch.setattr(OM, "BODY", 3_000_000)
    for body in (b"x" * 3_000_001, (b"x" * 1_000_000 for _ in range(4))):           # with its length, and without
        r = o.c.post(ASK, headers=bearer(ALL), content=body)
        assert r.status_code == 413 and "larger than 2 MB" in r.json()["error"]["message"], r.text
    assert o.c.post(ASK, headers=bearer(ALL), content=b"[1]").status_code == 400 and o.rows() == []
    s, h = o.w.boss                                 # the page takes one message's pictures and no more
    r = s.post(PAGE + "/chat", headers=h, content=b"x" * 2_600_000)
    assert r.status_code == 413 and r.json()["code"] == "too_large"


# ------------------------------------------------------------------ the limit of a key

def test_a_key_has_a_daily_limit_of_new_tokens_of_paid_models(o):
    o.on(PAID)
    o.keys("patch", "/phone", json={"tokens_day": 1000})
    CACHED[0] = 400
    o.says(user("one"))                                           # 900 in, 400 of them cached, 100 out
    assert o.listed(ALL)["used"] == 600
    o.says(user("two"))                                           # below the limit when it began
    assert o.listed(ALL)["used"] == 1200
    n = len(o.w.asked)
    for stream in (False, True):
        words = f"three {stream}"
        if stream:
            said = "".join(c["delta"].get("content", "") for e in events(o.ask(user(words), stream=True))
                           for c in e["choices"])
        else:
            said = o.says(user(words))
        assert said.startswith(OK.LIMIT) and "1,000" in said and "24 h 0 min" in said and "Clients & Keys" in said
        assert o.rows()[-2] == ("person", words)                  # the message is kept
    assert len(o.w.asked) == n
    o.says(user("mine"), k=ONE)                                   # another key has its own
    a = o.w.say("from the page", TALK)                            # and the page has none
    assert a["state"] == "done" and len(o.w.asked) == n + 2 and o.listed(ALL)["used"] == 1200
    o.keys("patch", "/phone", json={"tokens_day": 0})
    o.w.answers = [TALK]
    assert o.says(user("four")) == TALK["say"]
    o.w.now += 86401
    o.w.beat()
    assert o.listed(ALL)["used"] == 0


def test_a_call_that_failed_uses_up_nothing(o):
    o.on(PAID)
    o.w.answers = [RuntimeError("connection refused"), {**TALK, "calls": [{"tool": "get_queue", "args": "{}"}]},
                   RuntimeError("busy")]
    assert o.ask(user("status?")).status_code == 422 and o.listed(ALL)["used"] == 0
    assert o.ask(user("status?")).status_code == 422 and o.listed(ALL)["used"] == 1000     # what was reported counts


def test_a_local_model_counts_nothing_and_answers_at_the_limit(o):
    o.on(PAID, LOCAL)
    o.keys("patch", "/phone", json={"tokens_day": 1})
    o.says(user("one"))
    used = o.listed(ALL)["used"]
    o.w.answers = [TALK]
    assert o.says(user("two")) == TALK["say"] and o.w.asked[-1]["model"] == "qwen-local"
    assert o.w.asked[0]["model"] != "qwen-local" and o.listed(ALL)["used"] == used == 1000


# ------------------------------------------------------------------ users

def test_a_users_key_joins_the_own_projects_chat_with_what_was_given(garden):  # noqa: F811
    svc, c = garden["svc"], garden["c"]
    OW.save(svc, "garden", {"outside": True}, "ada")
    OW.save(svc, "castle", {"enabled": True, "outside": True, "routes": [{"backend": "attic", "model": "big"}]}, "ada")
    KEYS.clear()
    for n, u, p in (("robin-phone", "robin", []), ("kim-phone", "kim", ["garden"]), ("ada-phone", "ada", [])):
        KEYS[n] = OK.make(svc, n, p, u, by="ada")
    with pytest.raises(OK.KeyProblem, match="whose key"):
        OK.make(svc, "nobody", [])

    def ask(who, project="garden"):
        return c.post(ASK, headers=bearer(who), json={"model": "Foundry-Owner-" + project, "messages": [user("hello")]})
    names = {w: [m["id"] for m in c.get("/v1/models", headers=bearer(w)).json()["data"]]
             for w in ("robin-phone", "kim-phone", "ada-phone")}
    assert names == {"robin-phone": ["Foundry-Owner-garden"], "kim-phone": [],
                     "ada-phone": ["Foundry-Owner-castle", "Foundry-Owner-garden"]}
    r = ask("robin-phone")
    assert r.status_code == 200, r.text
    assert garden["calls"] == [("box", "little", OC.CLIENT, ("user", "robin"))]         # not the first on the list
    [row] = svc.db.query("SELECT by_who, limited FROM owner_chat_msgs WHERE role='person'")
    assert (row["by_who"], row["limited"]) == ("user:robin", 1)
    for who, project in (("kim-phone", "garden"), ("robin-phone", "castle")):           # as one that does not exist
        r = ask(who, project)
        assert r.status_code == 404 and r.text == ask(who, "nope").text.replace("nope", project)
    assert ask("ada-phone").status_code == 200 and garden["calls"][-1][0] == "attic"
    row = svc.db.query("SELECT limited, by_who FROM owner_chat_msgs WHERE role='person'")[-1]
    assert (row["limited"], row["by_who"]) == (0, "user:ada")       # an admin's own key writes in their name too
    svc.db.execute("UPDATE users SET enabled=0 WHERE name='robin'")
    assert ask("robin-phone").status_code == 403
    svc.db.execute("UPDATE users SET enabled=1, created_ts=created_ts+5 WHERE name='robin'")     # another robin
    assert ask("robin-phone").status_code == 403
    OC.user_gone(svc.db, "robin")
    assert ask("robin-phone").status_code == 401 and [k["name"] for k in OK.rows(svc.db)] == ["ada-phone", "kim-phone"]


# ------------------------------------------------------------------ the page, and Kilo and OpenCode

def test_the_settings_show_the_switch_and_what_another_program_needs(o):
    s, h = o.w.door.login()
    r = s.put(PAGE + "/settings", headers=h, json={"project": "proj", "enabled": True, "outside": True})
    assert r.status_code == 200 and r.json()["settings"]["outside"] is True
    v = s.get(PAGE + "?project=proj").json()
    how = v["outside"]
    assert how["model"] == MODEL and how["address"].endswith("/v1") and how["key_env"] == "FOUNDRY_OWNER_KEY_CHAT"
    d = json.loads(how["paste"])
    prov, agent = d["provider"]["foundry-owner-proj"], d["agent"]["owner-proj"]
    assert prov["options"] == {"baseURL": how["address"], "apiKey": "{env:FOUNDRY_OWNER_KEY_CHAT}"}
    assert list(prov["models"]) == [MODEL] and prov["models"][MODEL]["tool_call"] is False
    assert prov["models"][MODEL]["attachment"] is True and "image" in prov["models"][MODEL]["modalities"]["input"]
    assert agent["model"] == "foundry-owner-proj/" + MODEL and agent["permission"] == {"*": "deny"}
    assert "fnd_" not in how["paste"]
    html, off = draws(f"const v = {json.dumps(v)}; say([W.settingsHtml(v), W.outsideHtml(false, null)]);")
    assert re.search(r'id="ow-outside" checked', html) and MODEL in html and "foundry-owner-proj" in html
    assert 'id="ow-outside" >' in off and "checked" not in off
    limited = o.w.door.login(LIMITED)[0].get(PAGE + "?project=proj").json()
    assert "outside" in v and "settings" in v and limited["admin"] is False and "outside" not in limited


def test_the_page_lists_makes_and_changes_these_keys(o):
    """The card on Clients & Keys, drawn and clicked with a stand-in for the page."""
    text = (Path(OW.__file__).parent / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert '["Keys for the chat with the Owner", /^Keys for the chat with the Owner/]' in text      # a section of the page of its own
    code = re.search(r"^function _ownerKeysHtml.*?(?=^async function tabClients)", text, re.S | re.M).group(0)
    o.make("tablet", projects=["proj"], note="<img src=x>")
    got = draws(code + """
      const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";"), _tsText = String;
      const sent = [], els = {}, api = async (p, o) => { sent.push([p, o.method, o.body]); return {key: "k"}; };
      const toast = () => 0, confirm = () => true, $ = q => els[q];
      const row = {okTurn: "a b", okTokens: "a b", okDel: "a b", on: "1"};
      const btn = {}; global.document = {querySelectorAll: q => [btn[q] = {dataset: row, value: "9"}]};
      for (const [k, v] of Object.entries({make: "", name: " pad ", note: "n", projects: "proj, other", tokens: "0"}))
        els["#ok-" + k] = {value: v};
      const html = _ownerKeysHtml(""" + json.dumps(o.keys().json()) + """, null, "http://192.0.2.1/v1");
      _ownerKeysWire(() => 0, () => 0);
      els["#ok-make"].onclick(); for (const b of Object.values(btn)) (b.onclick || b.onchange)();
      say([html, sent]);""")
    assert "tablet" in got[0] and "<img" not in got[0] and 'value="200000"' in got[0] and "Switch off" in got[0]
    url = "setup/owner-chat-keys"
    assert got[1] == [
        [url, "POST", {"name": "pad", "note": "n", "projects": ["proj", "other"], "tokens_day": 0}],
        [url + "/a%20b", "PATCH", {"enabled": False}], [url + "/a%20b", "PATCH", {"tokens_day": 9}],
        [url + "/a%20b", "DELETE", None]]
    for _, method, body in got[1][:3]:                            # and the server takes what the page sends
        r = o.keys(method.lower(), "" if method == "POST" else "/tablet", json=body)
        assert r.status_code == 200, r.text
    assert (o.listed("pad")["tokens_day"], o.listed("tablet")["tokens_day"]) == (0, 9)


def test_the_foundry_client_hands_the_chats_key_to_no_program_of_its_own(cfg, monkeypatch, tmp_path):  # noqa: F811
    from foundry_automation import owner_agent as OA
    from foundry_client import config as CF
    monkeypatch.setenv(OA.CHAT_KEY_ENV, "v-chat")
    own = json.dumps(OA.chat_entries("http://192.0.2.1:11435", "game"))
    assert OA.CHAT_KEY_ENV in own and OA.CHAT_KEY_ENV in CF.OWNER_KEYS and OA.KEY_ENV in CF.OWNER_KEYS
    env = _started(cfg, "kilo", monkeypatch, tmp_path, own=own)
    assert OA.CHAT_KEY_ENV not in env and "v-chat" not in env.values()
    cfg["components"]["kilo"]["secrets"] = [OA.CHAT_KEY_ENV]
    assert any(OA.CHAT_KEY_ENV in e for e in CF.validate(cfg))
