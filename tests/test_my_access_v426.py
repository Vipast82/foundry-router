"""v0.181.426: My account shows a user what they may use and signs them in to their own Claude account;
the admin's "Try it"; what the chat may do about it. Made-up users: ada (admin), robin, kim."""
import json

from foundry_router.usage_stop import StopError
from tests.test_user_access_v426 import ask, env, give, on, personas, signed_in  # noqa: F401
from tests.test_user_limits_v426 import grant, lim  # noqa: F401


def test_a_user_sees_what_was_given_and_nobody_elses_names(lim):            # noqa: F811
    personas(lim)
    grant(lim, "kim", "box", 2, models=["little"], max_calls_day=3)
    assert ask(lim, "kim.tool", "little")[0] == 200
    c, _ = signed_in(lim, "kim")
    r = c.get("/auth/me/access")
    a = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert a["own"] == [] and a["everything"] is False
    assert a["given"] == [{"kind": "Local models", "models": ["little"], "agents": 2,
                           "used": [{"limit": "max_calls_day", "most": 3, "used": 1}]}]
    assert "Only-Box" in a["personas"] and "Claude" not in a["personas"] and "Pinned-Attic" not in a["personas"]
    for word in ("box", "attic", "plan", "robin", "192.0.2", "second"):
        assert word not in json.dumps({**a, "personas": []}), word
    c, _ = signed_in(lim, "ada")
    assert c.get("/auth/me/access").json() == {"own": [], "everything": True}
    assert lim["c"].get("/auth/me/access").status_code == 401


def test_a_person_signs_in_to_their_own_account_only(env, monkeypatch):     # noqa: F811
    on(env)
    s, done = env["svc"].usage_guard.signin, []

    async def start(name):
        done.append(("start", name))
        return {"id": "one", "connection": name, "url": "https://claude.example.com/x", "until": 9e9, "way": "meridian"}

    async def complete(name, sid, code, who):
        done.append(("complete", name, sid, who))
        if code == "wrong":
            raise StopError("Claude did not take the code", "refused", 409)
        return {"signed_in": True, "twins": ["plan"]}
    monkeypatch.setattr(s, "start", start)
    monkeypatch.setattr(s, "complete", complete)
    c, head = signed_in(env, "robin")
    own = c.get("/auth/me/access").json()["own"]
    assert [o["connection"] for o in own] == ["robins"] and own[0]["can_sign_in"] and own[0]["stopped"] is None
    assert "second" not in json.dumps(own)
    go = lambda step, **b: c.post(f"/auth/me/claude/{step}", headers=head, json=b)                  # noqa: E731
    assert go("start", connection="robins").json() == {"id": "one", "url": "https://claude.example.com/x", "until": 9e9}
    assert go("complete", connection="robins", id="one", code="wrong").status_code == 409
    r = go("complete", connection="robins", id="one", code="abc")
    assert r.json() == {"signed_in": True, "same_account": True} and "plan" not in r.text
    n = len(done)
    # not the admins', not another person's, not without the token of the page, no other step
    assert go("start", connection="plan").status_code == 404 and go("start", connection="box").status_code == 404
    assert go("refresh", connection="robins").status_code == 404
    assert c.post("/auth/me/claude/start", json={"connection": "robins"},
                  headers={"origin": "https://other.example.com"}).status_code == 403
    for who in ("kim", "ada"):
        k, kh = signed_in(env, who)
        assert k.post("/auth/me/claude/start", headers=kh, json={"connection": "robins"}).status_code == 404
    assert len(done) == n


def test_a_stop_is_shown_with_its_reason(env, monkeypatch):                 # noqa: F811
    on(env)
    monkeypatch.setattr(env["svc"].usage_guard, "account_rows", lambda: [
        {"connections": ["robins"], "used": 40.0, "resets_at": 5.0, "stop": {"id": "x", "why": "too much in a day", "since": 7}}])
    c, _ = signed_in(env, "robin")
    own = c.get("/auth/me/access").json()["own"][0]
    assert own["stopped"] == {"since": 7, "why": "too much in a day"} and own["used"] == 40.0


def test_try_it_calls_no_model(lim):                                        # noqa: F811
    personas(lim)
    grant(lim, "kim", "box", max_calls_day=0)
    c, _ = signed_in(lim)
    lim["asked"].clear()
    look = lambda p, u="kim": c.get("/admin/api/user-access/try", params={"user": u, "persona": p})  # noqa: E731
    x = look("Only-Box").json()
    assert not x["answers"] and "limit is reached" in x["routes"][0]["why"]
    grant(lim, "kim", "box", max_calls_day=5)
    x = look("Box-Then-Rest").json()
    assert x["answers"] and [(r["connection"], r["open"]) for r in x["routes"]][0] == ("box", True)
    assert all(r["why"] for r in x["routes"][1:]) and lim["asked"] == []
    assert not look("Claude").json()["answers"]
    assert look("nope").status_code == 404 and look("Any", "ada").status_code == 400
    assert not lim["svc"].db.query("SELECT 1 FROM usage_events WHERE user='kim'")


def test_the_chat_may_read_and_take_away_but_not_give(env):                 # noqa: F811
    from foundry_router.chat_router_tools import _admin_path_problem as no
    from foundry_router.chat_router_tools import needs_full_admin
    p = "/admin/api/config/user_access"
    off = {"user": "kim", "connection": "box", "count": 0}
    assert no("/admin/api/user-access", "GET") == "" and no(p, "POST", body=off) == ""
    assert not needs_full_admin(p, "POST", off)
    for b in ({**off, "count": 1}, {**off, "count": False}, {**off, "models": []}, {"connection": "box", "belongs_to": "kim"}, None):
        assert "count: 0" in no(p, "POST", body=b), b
    on(env)
    give(env, "kim", "box")
    r = env["c"].post(p, headers={"Authorization": "Bearer fnd_ops_key_1234567890"}, json=off)
    assert r.status_code == 200 and not env["svc"].config_store.config.agent_leases.assignments


def test_the_update_page_names_the_personal_connections(env):         # noqa: F811
    from foundry_router.self_update import _personal
    assert _personal(env["svc"]) == ["robins"]
