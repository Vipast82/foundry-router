"""v0.181.371: what Foundry keeps between requests belongs to the caller that made it. Each
store is written as one caller and read as another; users off (or an admin's call) finds what
was kept before."""
import contextlib
import json
from types import SimpleNamespace

import pytest

from foundry_router import agents, client_auth, mixed_rounds, recall, request_context
from foundry_router.brain import prompts
from foundry_router.config import RecallConfig
from foundry_router.db import Database
from foundry_router.facade import openai_api, video_api
from foundry_router.pool import protocols

ADMIN = {"client_id": "ops", "users_on": True, "owner_user": "", "scopes": ["admin"]}
SON = {"client_id": "sons-key", "users_on": True, "owner_user": "son", "scopes": ["inference"]}
SON2 = {"client_id": "sons-second", "users_on": True, "owner_user": "son"}
OTHER = {"client_id": "anns-key", "users_on": True, "owner_user": "ann"}
NOKEY = {"client_id": "anonymous", "users_on": True, "client_addr": "192.168.0.9"}
UNREAD = {"client_id": "odd", "users_on": True, "owner_user": None}
OFF = {"client_id": "kilo"}                       # users off: no user is known


@contextlib.contextmanager
def as_(cur):
    t = client_auth._client.set(cur)
    try:
        yield
    finally:
        client_auth._client.reset(t)


def test_whose_a_request_is():
    got = []
    for c in (OFF, ADMIN, SON, OTHER, NOKEY, UNREAD):
        with as_(c):
            got.append(request_context.data_scope())
    assert got == [None, "", "son", "ann", "?nokey", "?"]
    keys = set()
    for c in (OFF, ADMIN, SON, SON2, OTHER, NOKEY, {**NOKEY, "client_addr": "192.168.0.10"}):
        with as_(c):
            keys.add(request_context.caller_key())
            assert request_context.caller_key() == request_context.caller_key()
    assert len(keys) == 7                         # two keys, or two machines without one: two callers


@pytest.mark.parametrize("key", [
    lambda: agents.conversation_key([{"role": "user", "content": "go"}]),
    lambda: agents.conversation_key([{"role": "user", "content": "go"}], "session-1"),
    lambda: prompts._conversation_fingerprint([{"role": "user", "content": "go"}]),
    lambda: protocols._conversation_key("m", [{"role": "user", "content": "go"}]),
])
def test_a_conversation_key_is_the_users_own(key):
    def under(c):
        with as_(c):
            return key()
    assert under(OFF) == under(ADMIN) == under({"client_id": "anonymous"})      # as it was
    assert len({under(ADMIN), under(SON), under(OTHER), under(NOKEY)}) == 4
    assert under(SON) == under(SON2)              # one user's two programs may go on together
    assert under(UNREAD) != under(UNREAD)         # nobody can tell: shared with nobody


def _save(db, scope, ident="c", result="R"):
    calls = [{"id": ident, "name": "write_to_file", "arguments": {"p": 1}},
             {"id": "o", "name": "web__search", "arguments": {"q": "z"}}]
    mixed_rounds.save(db, "P", calls, {"web__search"},
                      [{"role": "tool", "tool_call_id": "o", "content": result}], calls[:1], scope)


def _hist(first="u", ident="c"):
    return [{"role": "user", "content": first},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": ident, "function": {"name": "write_to_file", "arguments": '{"p": 1}'}}]},
            {"role": "tool", "tool_call_id": ident, "content": "ok"}]


def test_a_saved_tool_round_goes_back_only_to_its_caller_and_conversation(tmp_path):
    db = Database(tmp_path / "m.sqlite")

    def read(c, hist):
        with as_(c):
            return mixed_rounds.restore(db, "P", hist, mixed_rounds.scope_for(hist))
    with as_(SON):
        _save(db, mixed_rounds.scope_for(_hist()))
    assert read(SON, _hist())[1] == 1
    for c in (OTHER, SON2, ADMIN, NOKEY, OFF):
        assert read(c, _hist()) == (_hist(), 0), c
    # the same caller's other conversation, with the same call
    assert read(SON, _hist("something else")) == (_hist("something else"), 0)
    # the client's own session id tells conversations apart when it sends one
    s1, s2 = {**SON, "session_key": "s1"}, {**SON, "session_key": "s2"}
    with as_(s1):
        _save(db, mixed_rounds.scope_for(_hist()), result="S1")
    assert read(s1, _hist())[1] == 1 and read(s2, _hist())[1] == 0
    # ids that differ are another call; a client that drops them still gets its round
    assert read(SON, _hist(ident="other")) == (_hist(ident="other"), 0)
    assert read(SON, _hist(ident=""))[1] == 1


# ------------------------------------------------------------------ the answer cache

@pytest.mark.asyncio
async def test_a_cached_answer_is_for_the_same_user_and_system_prompt(tmp_path):
    from tests.test_semantic_cache import PERSONA, _cache
    cache, db = _cache(tmp_path)
    q = "what is a monad"
    ask = [{"role": "system", "content": "be brief"}, {"role": "user", "content": q}]
    other_sys = [{"role": "system", "content": "answer as a pirate"}, ask[1]]

    async def look(c, messages):
        with as_(c):
            return await cache.lookup(PERSONA, q, cache.scope(messages))
    with as_(ADMIN):
        assert await cache.store(PERSONA, q, "the owner's answer", cache.scope(ask))
    assert (await look(ADMIN, ask))["answer"] == "the owner's answer"
    for c, m in ((SON, ask), (NOKEY, ask), (UNREAD, ask), (ADMIN, other_sys), (ADMIN, ask[1:])):
        assert await look(c, m) is None
    with as_(UNREAD):
        assert await cache.store(PERSONA, q, "x", cache.scope(ask)) is False
    # an entry from before (no scope) is served to nobody
    db.execute("UPDATE semantic_cache SET scope=NULL")
    assert await look(ADMIN, ask) is None and await look(OFF, ask) is None


# ------------------------------------------------------------------ recall

def _recall(tmp_path, users=True):
    from tests.test_recall import _svc
    svc = _svc(tmp_path, RecallConfig(enabled=True, relative_floor=0))
    svc.config_store.config.users_auth = SimpleNamespace(enabled=users)
    return svc


async def _entry(svc, case, owner, project):
    from tests.test_recall import _put
    await _put(svc, case, "the spin script jitters at the arc", f"solution of {case}")
    svc.db.execute("UPDATE recall_entries SET owner=?, project=? WHERE case_id=?",
                   (owner, project, case))


@pytest.mark.asyncio
async def test_recall_gives_a_caller_only_their_own_work(tmp_path):
    svc = _recall(tmp_path)
    for case, owner, project in (("admins", "", "animaluprising"), ("sons", "son", "sonsgame"),
                                 ("sons2", "son", "crash"), ("anns", "ann", "farm"),
                                 ("nobodys", "?", "x"), ("old", None, None)):
        await _entry(svc, case, owner, project)

    async def seen(c, **kw):
        with as_(c):
            return sorted(h["case_id"] for h in await recall.search(
                svc, "spin jitter at the arc", top_k=20, min_similarity=0.1, **kw))
    assert await seen(SON) == ["sons", "sons2"]
    assert await seen({**SON, "projects": ["crash"]}) == ["sons2"]     # a key limited to a game
    assert await seen(OTHER) == ["anns"]
    assert await seen(ADMIN) == ["admins"]
    assert await seen(NOKEY) == [] and await seen(UNREAD) == []
    # an admin looking through the index by hand (the Recall page)
    assert await seen(ADMIN, whose=recall.EVERYONE) == [
        "admins", "anns", "nobodys", "old", "sons", "sons2"]
    # work the router starts itself, with no request: an admin's
    assert await seen({"client_id": "anonymous"}) == ["admins"]
    svc.config_store.config.users_auth.enabled = False
    assert await seen(OFF) == ["admins", "anns", "nobodys", "old", "sons", "sons2"]


@pytest.mark.asyncio
async def test_the_owner_of_older_entries_is_filled_in_once(tmp_path):
    svc = _recall(tmp_path)
    for case in ("a", "b", "gone"):
        await _entry(svc, case, None, None)
    await _entry(svc, "known", "ann", "farm")
    recall._set_owners(svc, [("son", "sonsgame", "a"), ("", "animaluprising", "b"),
                             ("son", "x", "known")], ["a", "b", "gone"])
    rows = {r["case_id"]: (r["owner"], r["project"]) for r in svc.db.query(
        "SELECT case_id, owner, project FROM recall_entries")}
    assert rows == {"a": ("son", "sonsgame"), "b": ("", "animaluprising"), "gone": ("?", ""),
                    "known": ("ann", "farm")}


# ------------------------------------------------------------------ items, polls, videos

def test_an_item_reference_is_found_by_its_own_caller_only(monkeypatch):
    monkeypatch.setattr(openai_api, "_ITEMS", {})
    with as_(SON):
        openai_api._remember_items([{"id": "msg_1", "type": "message", "text": "his words"}])
        assert openai_api._recall_item("msg_1")["text"] == "his words"
    for c in (OTHER, ADMIN, NOKEY):
        with as_(c):
            assert not openai_api._recall_item("msg_1")


def test_one_callers_polls_never_stop_anothers():
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    agg = MCPAggregator.__new__(MCPAggregator)
    keys = []
    for c in (SON, OTHER, NOKEY):
        with as_(c):
            keys.append(agg._poll_key("media_check_job", {"job_id": "1"}))
            assert agg._poll_key("media_check_job", {"job_id": "1"}) == keys[-1]
    assert len(set(keys)) == 3


def test_a_video_is_its_callers_and_an_admins(tmp_path):
    svc = SimpleNamespace(db=Database(tmp_path / "v.sqlite"))
    vid = "video_0123456789ab"

    def sees(c):
        with as_(c):
            return video_api._may_see(svc, vid)
    assert sees(OFF) and not sees(SON) and not sees(NOKEY)     # no record of who asked
    assert sees(ADMIN)
    with as_(SON):
        video_api._note_owner(svc, "0123456789ab")
    assert sees(SON) and sees(ADMIN)
    assert not any(sees(c) for c in (OTHER, SON2, NOKEY, OFF))
    svc.db.kv_set("video_job:0123456789ab", json.dumps("broken"))
    assert not sees(SON)


def test_with_users_off_every_call_without_a_key_sees_the_others_videos(tmp_path):
    """As media jobs (job_caller): the address keeps keyless callers apart only while users are
    on. A key's own video stays its own."""
    svc = SimpleNamespace(db=Database(tmp_path / "v.sqlite"))
    vid = "video_0123456789ab"
    off_a = {"client_id": "anonymous", "client_addr": "192.168.1.20"}
    off_b = {"client_id": "anonymous", "client_addr": "192.168.1.10"}

    def sees(c):
        with as_(c):
            return video_api._may_see(svc, vid)
    with as_(off_a):
        video_api._note_owner(svc, "0123456789ab")
    assert sees(off_a) and sees(off_b) and not sees(OFF)
    on_b = {**off_b, "users_on": True}
    assert not sees(on_b)                                       # users on: its own only
    with as_(OFF):
        video_api._note_owner(svc, "0123456789ab")
    assert sees(OFF) and not sees(off_b)


from tests.test_isolation_v317 import env  # noqa: E402,F401


def test_whose_a_captured_call_was(env):                                 # noqa: F811
    """What recall's index build asks for each piece of work."""
    import time

    from foundry_router import training_prep
    whose = training_prep.user_test(env["svc"])
    now = time.time() + 5
    assert whose("animaluprising", "coordinator", now) == ""
    assert whose("sonsgame", "coordinator", now) == "son"          # his project, any key
    assert whose("", "sons-key", now) == "son"                     # his key
    assert whose("sonsgame", "", 0) == "?"                         # no time to tell by


def test_the_recall_page_shows_an_admin_everyones_work(env, monkeypatch):  # noqa: F811
    from tests.test_isolation_v317 import H
    asked = []

    async def search(svc, query, **kw):
        asked.append(kw.get("whose"))
        return []
    monkeypatch.setattr(recall, "search", search)
    r = env["c"].post("/admin/api/recall/search", headers=H, json={"query": "spin"})
    assert r.status_code == 200, r.text
    assert asked == [recall.EVERYONE]
