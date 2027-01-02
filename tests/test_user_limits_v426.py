"""v0.181.426, user_limits.py: what a user may use of a connection is held before a call is sent, also
beside each other, with the budgets and `agent_leases.enforce` off. Made-up users: ada (admin), robin, kim."""
import asyncio
import json
import time

import pytest

from foundry_router import agent_guard as AG
from foundry_router import user_access as UA
from foundry_router import user_limits as UL
from foundry_router.client_auth import _client
from foundry_router.pool.protocols import ChatResult, ProtocolError
from tests.test_user_access_v426 import (MSG, SERVES, ask, bind, env, give, h, on, personas,  # noqa: F401
                                         put, raw_save)


@pytest.fixture()
def lim(env):                                                               # noqa: F811
    on(env)
    raw_save(env, lambda raw: raw.update(budgets={"enabled": False}))
    # a dollar for a thousand answer tokens, a tenth of it for a thousand of the prompt's
    env["svc"].registry.db.execute("INSERT OR REPLACE INTO models (id, display_name, cost_per_1k_input, "
                                   "cost_per_1k_output) VALUES ('dear', 'dear', 0.1, 1.0)")
    UL._SAID.clear()
    asked = env["asked"]

    class P:
        name, seen, fail, use, gap = "cloud", [], None, (100, 50), 0

        async def chat(self, model, messages, tools=None, options=None, max_tokens=None, **kw):
            asked.append(self.name)
            self.seen.append(max_tokens)
            if self.gap:
                await asyncio.sleep(self.gap)
            if self.fail:
                raise self.fail
            return ChatResult(content="done", prompt_tokens=self.use[0], completion_tokens=self.use[1])

        async def chat_stream(self, model, messages, tools=None, options=None, max_tokens=None, **kw):
            asked.append(self.name)
            self.seen.append(max_tokens)
            yield {"content": "do"}
            if self.fail:
                raise self.fail
            yield {"content": "ne", "done": True, "prompt_tokens": self.use[0], "completion_tokens": self.use[1]}
    P.seen = []

    def wire():
        env["models"]()
        for n in ("cloud", "box"):
            p = P()
            p.name = n
            env["svc"].pool.backends[n].protocol = p
        return P
    env["wire"], env["P"] = wire, P
    return env


def grant(env, user, name, count=1, **kw):                                 # noqa: F811
    give(env, user, name, count, **kw)
    return env["wire"]()


def rows(env):                                                              # noqa: F811
    return env["svc"].db.query("SELECT * FROM usage_events WHERE user IS NOT NULL ORDER BY id")


def as_user(name, **more):
    return _client.set({"client_id": f"{name}.tool", "users_on": True, "owner_user": name, **more})


def together(env, n, model, who="kim", session=None, **kw):                                # noqa: F811
    """n calls beside each other, straight at the pool: (how many went through, the refusals)."""
    async def one(i):
        tok = as_user(who, session_id=f"s{i}" if session is None else session)
        try:
            return await env["svc"].pool.chat(model, MSG, **kw)
        finally:
            _client.reset(tok)

    async def run():
        return await asyncio.gather(*(one(i) for i in range(n)), return_exceptions=True)
    got = env["c"].portal.call(run)
    bad = [str(g) for g in got if isinstance(g, BaseException)]
    return n - len(bad), bad


def test_calls_of_a_day(lim):
    personas(lim)
    grant(lim, "kim", "box", max_calls_day=2)
    assert not lim["svc"].config_store.config.budgets.enabled and not lim["svc"].config_store.config.agent_leases.enforce
    assert [ask(lim, "kim.tool", "little")[0] for _ in range(2)] == [200, 200]
    code, text, asked = ask(lim, "kim.tool", "little")
    assert code >= 400 and asked == [] and "2 of 2 calls" in text and "23h" in text and "box" not in text
    # the next model of the persona's list that was given
    raw = lim["svc"].config_store.config.agent_leases.assignments[0].model_dump()
    grant(lim, "kim", "attic")
    assert ask(lim, "kim.tool", "Box-Then-Rest")[2] == ["attic"]
    # a second key, a renamed connection, somebody else's calls: counted by the person and the account
    SERVES["crate"] = SERVES["box"]
    try:
        raw_save(lim, lambda r: r["backend_pool"]["internal"]["backends"][0].update(name="crate"))
        assert ask(lim, "kim.tool", "little")[2] == []
    finally:
        SERVES.pop("crate")
    assert raw["max_calls_day"] == 2
    assert {(r["user"], r["status"]) for r in rows(lim)} == {("kim", "settled"), ("kim", "denied")}


def test_twenty_calls_beside_each_other_at_the_last_cent(lim):
    P = grant(lim, "kim", "cloud", count=64, max_usd_day=1.0)
    P.gap = 0.05
    # each may cost 300 answer tokens = $0.30 and a little for its prompt: three fit into a dollar
    ok, bad = together(lim, 20, "dear", max_tokens=300)
    assert ok == 3 and len(bad) == 17 and "$" in bad[0]
    done = [r for r in rows(lim) if r["status"] == "settled"]
    assert all(r["usd"] == pytest.approx(0.1 * 0.1 + 0.05) and r["est_usd"] >= 0.3 for r in done)
    assert UL.used(lim["svc"].db, "kim", {done[0]["conn"]}, "max_usd_day", UL.DAY) == pytest.approx(0.18)
    ok, bad = together(lim, 20, "dear", max_tokens=300)                     # the rest of the dollar
    assert ok == 2
    # another user's money is their own
    grant(lim, "robin", "cloud", max_usd_day=1.0)
    assert together(lim, 1, "dear", who="robin", max_tokens=300)[0] == 1


def test_the_answer_is_as_long_as_the_money_left(lim):
    P = grant(lim, "kim", "cloud", max_usd_day=2.0)
    assert together(lim, 1, "dear")[0] == 1                                  # $2 left, an answer of 4096 = $4
    assert 1900 <= P.seen[-1] <= 2000
    P.use = (100, 1700)
    assert together(lim, 1, "dear")[0] == 1 and 1800 <= P.seen[-1] < 2000
    ok, bad = together(lim, 1, "dear")                                       # less than the shortest answer is left
    assert ok == 0 and "is possible in" in bad[0]
    # without a token or a dollar limit nothing is cut
    grant(lim, "kim", "box")
    assert together(lim, 1, "little", max_tokens=777)[0] == 1 and P.seen[-1] == 777


def test_a_call_that_broke_off_keeps_its_reservation(lim):
    P = grant(lim, "kim", "box", max_tokens_day=60_000)
    P.fail = ProtocolError("500 broke off")
    ask(lim, "kim.tool", "little", "/api/chat (stream)")
    tried = [r for r in rows(lim) if r["status"] != "denied"]                # (a second try is a call too)
    assert tried and all(r["status"] == "error" and r["max_out"] > 1000 for r in tried)
    kept, conn = sum(r["est_tokens"] + r["max_out"] for r in tried), tried[0]["conn"]
    assert UL.used(lim["svc"].db, "kim", {conn}, "max_tokens_day", UL.DAY) == kept
    P.fail, P.use = None, (0, 0)                                             # no figures: the reservation stands
    lim["svc"].pool.reset_breaker("box")
    assert together(lim, 1, "little", max_tokens=500) == (1, [])
    r2 = rows(lim)[-1]
    assert UL.used(lim["svc"].db, "kim", {conn}, "max_tokens_day", UL.DAY) == \
        kept + r2["est_tokens"] + r2["max_out"] and r2["max_out"] == 500


def test_a_price_that_goes_closes_the_model(lim):
    grant(lim, "kim", "cloud", max_usd_month=50)
    assert ask(lim, "kim.tool", "dear")[2] == ["cloud"]
    for cin, cout in ((None, None), (0, 0), (-1, -1), (0.1, None)):
        lim["svc"].registry.db.execute("UPDATE models SET cost_per_1k_input=?, cost_per_1k_output=? "
                                       "WHERE id='dear'", (cin, cout))
        assert ask(lim, "kim.tool", "dear")[2] == [], (cin, cout)
    assert ask(lim, "coord", "dear")[2] == ["cloud"]                         # the admins' own


def test_a_month_is_thirty_days_and_stays_on_the_ledger(lim):
    grant(lim, "kim", "cloud", max_usd_month=1.0)
    conn = UA.key_of(next(b for b in lim["svc"].config_store.config.backend_pool.internal.backends if b.name == "cloud"))
    db, now = lim["svc"].db, time.time()
    for days, usd in ((31, 9.0), (20, 0.9)):
        db.execute("INSERT INTO usage_events (ts, client_id, backend, model, status, user, conn, usd) "
                   "VALUES (?,?,?,?,?,?,?,?)", (now - days * 86400, "x", "cloud", "dear", "settled", "kim", conn, usd))
    db.execute("INSERT INTO usage_events (ts, client_id, backend, model, status) VALUES (?,?,?,?,?)",
               (now - 20 * 86400, "x", "cloud", "dear", "settled"))
    ok, bad = together(lim, 1, "dear", max_tokens=200)
    assert ok == 0 and "239h" in bad[0].replace("240h", "239h")              # in ten days
    raw_save(lim, lambda r: r.setdefault("budgets", {}).update(retention_days=7, enabled=True))
    lim["svc"].ledger.prune()                                                # v0.181.428: not before the history file has them
    assert db.query_one("SELECT COUNT(*) AS n FROM usage_events WHERE ts < ?", (now - 86400,))["n"] == 3
    assert lim["svc"].history.catch_up() == ""
    lim["svc"].ledger.prune()
    left = db.query("SELECT user, ts FROM usage_events WHERE ts < ?", (now - 86400,))
    assert [r["user"] for r in left] == ["kim", "kim"]


def test_agents_at_once_without_enforce(lim, monkeypatch):
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 0.1)
    P = grant(lim, "kim", "box", count=2)
    P.gap = 1.5
    ok, bad = together(lim, 6, "little")
    assert ok == 2 and "at once" in bad[0]
    P.gap = 0
    assert together(lim, 1, "little")[0] == 1                                # a chat keeps no place
    # a group made by hand beside it: the lower number holds
    raw_save(lim, lambda r: r["agent_leases"].update(groups=[{"name": "local", "backends": ["box", "attic"]}],
                                                     assignments=[*r["agent_leases"]["assignments"],
                                                                  {"user": "kim", "group": "local", "count": 1}]))
    lim["wire"]()
    conn = rows(lim)[-1]["conn"]
    assert UL.agents_of(lim["svc"], "kim", conn) == {"count": 1, "group": "local"}
    P.gap = 1.5
    assert together(lim, 2, "little")[0] == 1


def test_calls_of_one_program_are_as_many_agents_as_run(lim, monkeypatch):
    """Without a session, or all with the same one: the name a caller writes gives no place."""
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 0.1)
    P = grant(lim, "kim", "box")
    P.gap = 1.5
    for same in ("", "mine"):
        ok, bad = together(lim, 10, "little", session=same)
        assert ok == 1 and all("1 agent at once" in b for b in bad)
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 20)                             # a short side call gets through
    P.gap = 0.3
    assert together(lim, 3, "little", session="")[0] == 3


def bound(env, session, role="implementer", task="", project="garden"):      # noqa: F811
    r = env["c"].post("/v1/foundry/work/sessions", headers=h("coord"), json={
        "session_id": session, "project_id": project, "task_id": task, "run_id": "r", "role": role})
    assert r.status_code == 200, r.text


def test_a_sprint_is_one_place_whatever_works_in_it(lim, monkeypatch):
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 0.1)
    grant(lim, "robin", "box")
    bound(lim, "one", task="t1")
    bound(lim, "one-review", "reviewer", "t1")
    bound(lim, "one-help", "helper", "t1")
    bound(lim, "two-review", "reviewer", "t2")

    def go(session):
        return ask(lim, "coord", "little", **{"x-foundry-session": session})[2]
    assert [go(x) for x in ("one", "one-review", "one-help", "one")] == [["box"]] * 4
    assert go("two-review") == []                                           # another sprint's review is an agent
    for x in ("one", "one-review"):
        assert lim["c"].post(f"/v1/foundry/work/sessions/{x}/end", headers=h("coord"), json={}).status_code == 200
    assert go("two-review") == []                                           # its helper still holds the place
    assert lim["c"].post("/v1/foundry/work/sessions/one-help/end", headers=h("coord"), json={}).status_code == 200
    bound(lim, "one-again", task="t1")
    assert go("two-review") == ["box"] and go("one-again") == []


def test_five_sprints_in_review_are_five(lim, monkeypatch):
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 0.1)
    grant(lim, "robin", "box", count=4)
    got = []
    for i in range(5):
        bound(lim, f"r{i}", "reviewer", f"t{i}")
        got.append(ask(lim, "coord", "little", **{"x-foundry-session": f"r{i}"})[2])
    assert got == [["box"]] * 4 + [[]]


def test_a_refused_review_is_told_to_come_back(lim, monkeypatch):
    """The coordinator's own reader makes a wait of it, never a failed attempt."""
    monkeypatch.setattr(UL, "AGENT_WAIT_S", 2)
    grant(lim, "robin", "box")
    bound(lim, "one", task="t1")
    bound(lim, "two-review", "reviewer", "t2")
    assert ask(lim, "coord", "little", **{"x-foundry-session": "one"})[2] == ["box"]
    put(lim, "Work", ["little"])
    r = lim["c"].post("/v1/chat/completions", headers={**h("coord"), "x-foundry-session": "two-review"},
                      json={"model": "Work", "messages": MSG})
    e = r.json()["error"]
    assert r.status_code in (429, 503) and e["foundry_category"] in ("budget", "route"), r.text


@pytest.mark.parametrize("enforce", [False, True])
def test_a_sprint_starts_when_the_person_has_a_place(lim, enforce):
    svc = lim["svc"]
    put(lim, "Work", ["little"])
    raw_save(lim, lambda r: r.setdefault("agent_leases", {}).update(enforce=enforce))
    grant(lim, "robin", "box")

    def lease(session, project="garden"):
        r = lim["c"].post("/v1/foundry/agents/lease", headers=h("coord"), json={
            "project": project, "persona": "Work", "session": session})
        assert r.status_code == 200, r.text
        return r.json()
    one = lease("t1:a1")
    two = lease("t2:a1")
    assert one["granted"] and not two["granted"] and two["wait"]
    # it is in review: no lease any more, but the sprint is still at work
    svc.db.execute("DELETE FROM agent_leases")
    bound(lim, "one-review", "reviewer", "t1")
    assert ask(lim, "coord", "little", **{"x-foundry-session": "one-review"})[2] == ["box"]
    two = lease("t2:a1")
    assert not two["granted"] and two["wait"] and "at work" in two["reason"]
    assert lease("t1:a2")["granted"]                                        # its own fix round goes on
    svc.db.execute("DELETE FROM agent_leases")
    assert lim["c"].post("/v1/foundry/work/sessions/one-review/end", headers=h("coord"), json={}).status_code == 200
    assert lease("t2:a1")["granted"]
    if not enforce:
        assert lease("t9:a1", project="castle")["granted"]                  # the admin's: as ever


def test_one_row_is_enough_for_a_sprint_with_enforce_on(lim):
    """Access → Users says "one agent for this person" and nothing else is needed."""
    svc = lim["svc"]
    put(lim, "Work", ["little"])
    put(lim, "Mine", ["claude-sonnet-5-6"])
    raw_save(lim, lambda r: r.setdefault("agent_leases", {}).update(enforce=True))
    grant(lim, "robin", "box")

    def lease(session, project="garden", persona="Work"):
        r = lim["c"].post("/v1/foundry/agents/lease", headers=h("coord"), json={
            "project": project, "persona": persona, "session": session})
        assert r.status_code == 200, r.text
        return r.json()
    one = lease("a")
    assert one["granted"] and one["group"].startswith(UA.CONN)
    two = lease("b")
    assert not two["granted"] and two["wait"]
    assert lease("c", persona="Mine")["granted"]                             # the person's own connection
    assert not lease("d", project="castle")["granted"]                      # the admin's has no row
    # with a row in a group made by hand too the lower number holds
    svc.db.execute("DELETE FROM agent_leases")
    raw_save(lim, lambda r: r["agent_leases"].update(
        groups=[{"name": "local", "backends": ["box", "attic"]}],
        assignments=[{**a, "count": 3} for a in r["agent_leases"]["assignments"]] + [
            {"user": "robin", "group": "local", "count": 1}]))
    assert lease("e")["granted"] and not lease("f")["granted"]
    from foundry_router import agent_leases as AL
    assert AL.zero_free(svc, svc.config_store.config.agent_leases, ["garden", "castle"]) == ["garden"]


def test_embeddings_and_pictures_are_counted(lim):
    grant(lim, "kim", "attic", max_calls_day=1)
    for want in (["attic"], []):
        assert ask(lim, "kim.tool", "embed-small", "/api/embed")[2] == want
    assert rows(lim)[0]["model"] == "embed-small" and rows(lim)[0]["status"] == "settled"


def test_a_picture_is_counted_before_it_is_sent(lim):                        # noqa: F811
    from foundry_router.media import MediaError
    grant(lim, "kim", "attic", max_calls_day=1)
    svc = lim["svc"]
    conf = {b.name: b for b in svc.config_store.config.backend_pool.internal.backends}
    jobs, tok = svc.media, as_user("kim")
    try:
        first = jobs._reserve_user("big", conf["attic"])
        assert first and rows(lim)[-1]["status"] == "reserved"
        with pytest.raises(MediaError) as e:
            jobs._reserve_user("big", conf["attic"])
        assert "attic" not in str(e.value)
        svc.ledger.settle(first, "settled")
        assert [r["status"] for r in rows(lim)] == ["settled", "denied"]
        # paid per call: its price is one of words, and a picture has none
        grant(lim, "kim", "cloud", max_usd_day=5.0)
        with pytest.raises(MediaError):
            jobs._reserve_user("picture-maker", conf["cloud"])
    finally:
        _client.reset(tok)


def test_an_admin_and_users_off_write_nothing_new(lim):
    ask(lim, "coord", "little")
    assert not rows(lim)
    raw_save(lim, lambda r: r.update(users_auth={"enabled": False}))
    grant(lim, "kim", "box", max_calls_day=0)
    assert ask(lim, "kim.tool", "little")[2] == ["box"] or ask(lim, "old.tool", "little")[2] == ["box"]
    assert not rows(lim)


def test_the_admin_is_told_once(lim):
    grant(lim, "kim", "box", max_calls_day=5)
    for _ in range(7):
        ask(lim, "kim.tool", "little")
    got = [a["title"] for a in lim["svc"].db.query("SELECT title FROM cc_alerts") if "limit on" in a["title"]]
    assert sorted(got) == ["kim has used 80 % of a limit on box", "kim has used up a limit on box"]


def test_what_cannot_be_read_is_not_sent(lim, monkeypatch):
    grant(lim, "kim", "box", max_calls_day=5)
    monkeypatch.setattr(UL, "used", lambda *a, **k: 1 / 0)
    code, text, asked = ask(lim, "kim.tool", "little")
    assert asked == [] and "could not be read" in text


@pytest.mark.parametrize("limit,sent", [({"max_usd_day": 5}, False), ({"max_tokens_day": 10 ** 6}, False), ({"max_calls_day": 3}, True)])
def test_a_paid_picture_goes_only_where_it_can_be_counted(lim, limit, sent):    # noqa: F811
    from foundry_router.media import MediaError
    svc = lim["svc"]
    grant(lim, "kim", "cloud", 1, **limit)
    jobs = svc.media
    conf = next(b for b in svc.config_store.config.backend_pool.internal.backends if b.name == "cloud")
    tok = as_user("kim")
    try:
        if sent:
            assert jobs._reserve_user("dear", conf)
        else:                                                       # it has a price for tokens, none for a picture
            with pytest.raises(MediaError) as e:
                jobs._reserve_user("dear", conf)
            assert e.value.status == 429
    finally:
        _client.reset(tok)


def test_the_routers_own_model_is_closed_where_a_limit_holds(lim):              # noqa: F811
    svc = lim["svc"]
    box = next(b for b in svc.config_store.config.backend_pool.internal.backends if b.name == "box")
    cfg = svc.config_store.config.agent_brain.model_copy(update={"endpoint": box.url, "model": "little"})
    tok = as_user("kim")
    try:
        for kw, closed in (({}, False), ({"max_calls_day": 5}, True)):
            grant(lim, "kim", "box", 1, **kw)
            assert bool(UA.brain_shut(svc, cfg)) is closed
    finally:
        _client.reset(tok)
