"""The cache watch and clients that send no session id: a conversation whose instructions or first
message change with every call is known again by this router's own answers in it
(pool/caching.py Book.followed)."""
import pytest

from foundry_router.pool import caching
from tests.test_caching_v406 import CLAUDE, Read, headers, watch  # noqa: F401

LONG = "The gate is built in three steps, and this is what each of them does to the wall. " * 3


def reply(k, short=False):
    return f"a{k}" if short else f"Answer {k}. {LONG}"


@pytest.fixture()
def answers(monkeypatch):
    """The stand-in server answers with reply(k); how long, the test says."""
    kind = {"short": False}
    real = Read.chat

    async def chat(self, model, messages, **kw):
        r = await real(self, model, messages, **kw)
        r.content = reply(self.n - 1, kind["short"])
        return r
    monkeypatch.setattr(Read, "chat", chat)
    return kind


def talk(i, system="You write code.", first="Build the gate.", short=False):
    out = [{"role": "system", "content": system}, {"role": "user", "content": first}]
    for k in range(i):
        out += [{"role": "assistant", "content": reply(k, short)}, {"role": "user", "content": f"q{k}"}]
    return out


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("make", [
    lambda i: talk(i, system=f"You write code. It is 12:{i:02d}."),
    lambda i: talk(i, first=f"Build the gate. (the oldest {i} turns were cut)")], ids=["system", "first"])
def test_a_beginning_that_changes_every_time_is_seen_without_an_id(watch, answers, make, stream):
    v, stop = watch(make, stream=stream)
    assert (v["state"], v["calls"], v["again"]) == ("alarm", 9, 9) and stop["kind"] == "cache"


def test_many_conversations_of_one_question_each_are_none(watch, answers):
    v, stop = watch(lambda i: talk(0, system=f"Look at file {i}."))
    assert v["calls"] == 0 and not stop


def test_short_answers_tie_nothing_together(watch, answers):
    """"Done." is an answer in many conversations."""
    answers["short"] = True
    v, stop = watch(lambda i: talk(i, system=f"It is 12:{i:02d}.", short=True))
    assert v["calls"] == 0 and not stop


def test_a_conversation_that_reads_its_cache_is_no_stop(watch, answers):
    v, stop = watch(lambda i: talk(i), cached=lambda before: before)
    assert (v["state"], v["calls"], v["again"]) == ("", 9, 0) and not stop


def call(book, messages, answer=""):
    c = caching.Call(book, CLAUDE, messages)
    c.end(answer, None, done=bool(answer))
    return c


def test_what_is_sent_does_not_depend_on_it(headers):  # noqa: F811
    """Two beginnings, one conversation for the watch, two names for the server."""
    headers()
    book = caching.Book()
    a = call(book, talk(0, system="It is 12:00."), reply(0))
    b = call(book, talk(1, system="It is 12:01."))
    assert a.watched == b.watched and a.name != b.name


def test_another_person_never_shares_a_conversation(headers, monkeypatch):  # noqa: F811
    from foundry_router import request_context
    headers()
    book, who = caching.Book(), {"now": "one"}
    monkeypatch.setattr(request_context, "data_scope", lambda: who["now"])
    a = call(book, talk(0, system="It is 12:00."), reply(0))
    who["now"] = "two"
    assert call(book, talk(1, system="It is 12:01.")).watched != a.watched


def test_ids_and_one_time_questions_stay_as_they_were(headers):  # noqa: F811
    headers(x_session_id="ses_1")
    book = caching.Book()
    call(book, talk(0), reply(0))
    assert not book._told and not book._begun
    headers(x_foundry_one_time="1")
    call(book, talk(0), reply(0))
    assert not book._told and not book._begun


def test_it_keeps_so_many_and_no_more(headers, monkeypatch):  # noqa: F811
    headers()
    monkeypatch.setattr(caching, "_KEEP", 5)
    book = caching.Book()
    for i in range(40):
        call(book, talk(0, first=f"Question {i}."), reply(i))
    assert len(book._told) == 10 and len(book._begun) == 10


def test_several_reviewers_of_one_history_are_no_conversation(headers):  # noqa: F811
    """Each has instructions of its own and the same history: they stand beside each other."""
    headers()
    book = caching.Book()
    main = call(book, talk(0), reply(0))
    names = [call(book, talk(1, system=f"You are reviewer {i}."), reply(100 + i)).watched for i in range(12)]
    assert len(set(names)) == 12 and names.count(main.watched) <= 1
    assert call(book, talk(1)).watched == main.watched                 # it goes on as before
