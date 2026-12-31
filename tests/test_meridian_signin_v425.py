"""v0.181.425, meridian_signin.py: each Claude account's sign-in at Meridian, by its own profile. No test
talks to a real Meridian; codes, links and addresses are made up."""
import asyncio
import importlib.util
import json
import os
import types
from pathlib import Path

import httpx
import pytest

from foundry_router import meridian_auth, usage_stop as us
from tests.test_budgets import HITS, ledgered  # noqa: F401 (fixture)
from tests.test_claude_accounts_v425 import acc, con, pair, seats, two  # noqa: F401 (fixtures)
from tests.test_usage_guard_v403 import DAY, NOW
from tests.test_usage_next_v419 import CLAUDE, r  # noqa: F401 (fixture)

LINK = "https://claude.example/authorize?state=made-up"
CODE = "made-up-code#made-up-state"
SECRETS = (LINK, CODE, "made-up-login", "anna@example.com", "Example Org")


def prof(name, on=True, days=30, **kw):
    return {"id": name, "email": "anna@example.com", "organizationName": "Example Org", "loggedIn": on,
            "authProvenance": "live", "lastCheckedAt": NOW * 1000, "duplicateOf": [],
            "refreshTokenExpiresAt": (NOW + days * DAY) * 1000 if days is not None else None, **kw}


class Server:
    """Meridian's profile addresses, and the companion's at 192.0.2.9."""

    def __init__(self, *profiles, old=False):
        self.profiles, self.old, self.calls, self.fail = {p["id"]: p for p in profiles}, old, [], None
        self.companion = {"ok": True, "version": 2}

    def __call__(self, req):
        path, body = req.url.path, json.loads(req.content or b"{}")
        self.calls.append((req.method, req.url.host, path, body, req.headers.get("x-meridian-profile")))
        if req.url.host == "192.0.2.9":
            if path == "/health":
                return httpx.Response(200, json=self.companion)
            if path == "/login/start":
                return httpx.Response(200, json={"ok": True, "session_id": "made-up-login", "url": LINK, "output": LINK})
            assert path in ("/login/complete", "/refresh"), path
            return httpx.Response(200, json={"ok": True, "output": "anna@example.com"})
        if self.old:
            return httpx.Response(404, text="404 Not Found")
        if self.fail and path != "/profiles/list":
            return httpx.Response(self.fail[0], json=self.fail[1])
        if path == "/profiles/list":
            return httpx.Response(200, json={"profiles": list(self.profiles.values()), "activeProfile": "a"})
        if path == "/profiles/login/start":
            if body["profile"] not in self.profiles:
                return httpx.Response(404, json={"error": "x", "code": "unknown_profile"})
            return httpx.Response(200, json={"loginId": "made-up-login", "mode": "paste", "authorizeUrl": "https://no.example",
                                             "pasteAuthorizeUrl": LINK, "profile": body["profile"]})
        if path == "/profiles/login/complete":
            assert body == {"loginId": "made-up-login", "code": CODE}
            self.profiles["b"] = prof("b")
            return httpx.Response(200, json={"success": True, "profile": "b"})
        assert path == "/auth/refresh", path                 # never a model call
        return httpx.Response(200, json={"success": True, "message": "ok", "profile": req.headers.get("x-meridian-profile")})

    def paths(self):
        return [(m, p) for m, _, p, _, _ in self.calls if p != "/profiles/list"]


@pytest.fixture()
def on(two):
    def of(*profiles, **kw):
        two.srv = Server(*(profiles or (prof("a"), prof("b", on=False))), **kw)
        two.svc.meridian_usage.client = two.svc.http = httpx.AsyncClient(transport=httpx.MockTransport(two.srv))
        two.now, two.s = NOW, two.g.signin
        return two
    return of


def run(x):
    return asyncio.run(x)


def looks(e, n=2):
    """So many looks, a minute apart (one that says "signed out" for the first time holds nobody)."""
    done = 0
    for _ in range(n):
        e.now += 60
        done = run(e.s.read())
    return done


def everything(db):
    out = []
    for t in db.query("SELECT name FROM sqlite_master WHERE type='table'"):
        try:
            out += [json.dumps(dict(x), default=str) for x in db.query(f'SELECT * FROM "{t["name"]}"')]
        except Exception:                                    # noqa: BLE001 (a virtual table's own)
            continue
    return "\n".join(out)


# ------------------------------------------------------------------ the state

def test_every_account_shows_its_own_sign_in(on):
    e = on(prof("a", days=3), prof("b", on=False, duplicateOf=["a", "zz"]))
    assert run(e.s.read()) == 2
    calls = [c[:3] for c in e.srv.calls]
    looks(e, 1)
    one, second = e.s.view()["rows"]
    assert (one["connection"], one["signed_in"], one["until"]) == ("one", True, NOW + 3 * DAY)
    assert (second["connection"], second["signed_in"]) == ("two", False)
    assert second["twins"] == ["one", "another profile"]
    assert calls == [("GET", "192.0.2.7", "/profiles/list")]       # one question for both
    kept = everything(e.db)
    assert "anna@example.com" not in kept and "Example Org" not in kept


def test_what_meridian_has_not_looked_at_is_not_called_signed_out(on):
    e = on(prof("a"), prof("b", on=False, authProvenance="never", refreshTokenExpiresAt=None, daysUntilRenewal=None))
    run(e.s.read())
    assert e.s.view()["rows"][1]["signed_in"] is None and not e.s.signed_out("two") and not e.held("two")


def test_a_list_that_does_not_say_it_signs_nobody_out(on):
    a = prof("a")
    del a["loggedIn"], a["authProvenance"]
    e = on(a, prof("b"))
    looks(e, 3)
    assert e.s.view()["rows"][0]["signed_in"] is None and not e.s.signed_out("one") and e.alerts() == []


def test_a_failed_look_changes_nothing_and_an_old_one_holds_nobody(on):
    e = on()
    looks(e)
    assert e.s.signed_out("two") and not e.s.signed_out("one")
    e.srv.old = True
    run(e.s.read())
    assert e.s.signed_out("two") and e.s.view()["rows"][1]["error"] == "old"
    e.now += 2 * 3600
    assert not e.s.signed_out("two")


def test_a_connection_without_a_profile_is_never_guessed(on):
    e = on()
    e.conf(con("one"), con("two", "b"))
    run(e.s.read())
    row = e.s.view()["rows"][0]
    assert row["error"] == "unnamed" and row["profile"] == "" and row["signed_in"] is None
    for act in (e.s.start("one"), e.s.refresh("one", "anna")):
        with pytest.raises(us.StopError) as x:
            run(act)
        assert x.value.code == "no_profile"
    assert e.srv.paths() == []
    e.conf(con("one"))                                       # the only one there is
    e.srv.profiles = {"a": prof("a")}
    run(e.s.read())
    assert e.s.view()["rows"][0]["profile"] == "a" and run(e.s.start("one"))["url"] == LINK


# ------------------------------------------------------------------ signing in again

def test_signing_in_again_is_for_the_rows_own_profile(on):
    e = on()
    looks(e)
    assert "signed out" in e.g.unguarded("two") and e.held("two") and not e.held("one")
    o = run(e.s.start("two"))
    assert o["url"] == LINK and "made-up-login" not in json.dumps(o)
    assert e.srv.calls[-1][2:4] == ("/profiles/login/start", {"profile": "b"})
    x = run(e.s.complete("two", o["id"], f"  {CODE}\n", "anna"))
    assert x["signed_in"] is True and not e.s.signed_out("two") and not e.held("two")
    assert ("POST", "/v1/messages") not in e.srv.paths()
    assert e.g.log()[0]["what"] == "two: signed in again" and e.g.log()[0]["actor"] == "anna"
    kept = everything(e.db)
    assert not [w for w in SECRETS if w in kept]
    with pytest.raises(us.StopError) as again:               # once
        run(e.s.complete("two", o["id"], CODE, "anna"))
    assert again.value.code == "expired"


def test_a_sign_in_belongs_to_one_connection_and_ends(on):
    e = on()
    o = run(e.s.start("two"))
    with pytest.raises(us.StopError):
        run(e.s.complete("one", o["id"], CODE, "anna"))
    o = run(e.s.start("two"))
    e.now += 601
    with pytest.raises(us.StopError) as x:
        run(e.s.complete("two", o["id"], CODE, "anna"))
    assert x.value.code == "expired"
    o = run(e.s.start("two"))
    e.conf(con("one", "a", priority=9), con("two", "c"))     # it names another profile now
    with pytest.raises(us.StopError):
        run(e.s.complete("two", o["id"], CODE, "anna"))
    assert ("POST", "/profiles/login/complete") not in e.srv.paths()


@pytest.mark.parametrize("answer, says, open_still", [
    ((400, {"error": "anna@example.com", "code": "no_code", "retryable": True}), "whole code", True),
    ((502, {"error": "x", "code": "exchange_failed"}), "did not take the code", False),
    ((410, {"error": "x", "code": "expired_login"}), "no longer open", False),
    ((418, {"error": "anna@example.com"}), "HTTP 418", False)])
def test_a_refused_code_is_said_in_plain_words(on, answer, says, open_still):
    e = on()
    o = run(e.s.start("two"))
    e.srv.fail = answer
    with pytest.raises(us.StopError) as x:
        run(e.s.complete("two", o["id"], CODE, "anna"))
    assert says in str(x.value) and "example.com" not in str(x.value) and (o["id"] in e.s.open) is open_still
    with pytest.raises(us.StopError):
        run(e.s.complete("two", o["id"], "not a code", "anna"))


def test_a_link_that_is_none_is_not_given_out(on):
    e = on()
    e.srv.fail = (200, {"loginId": "x", "authorizeUrl": "javascript:alert(1)"})
    with pytest.raises(us.StopError) as x:
        run(e.s.start("two"))
    assert x.value.code == "no_link" and e.s.open == {}


# ------------------------------------------------------------------ renewing the token

def test_the_token_is_renewed_for_the_rows_profile(on):
    e = on()
    run(e.s.refresh("two", "anna"))
    assert ("/auth/refresh", "b") in [(c[2], c[4]) for c in e.srv.calls]
    e.srv.fail = (200, {"success": True, "profile": "a"})
    with pytest.raises(us.StopError) as x:                   # it took the active one
        run(e.s.refresh("two", "anna"))
    assert x.value.code == "other_profile"
    e.srv.fail = (500, {"success": False, "message": "Token refresh failed."})
    with pytest.raises(us.StopError) as x:
        run(e.s.refresh("two", "anna"))
    assert "sign in again" in str(x.value)


# ------------------------------------------------------------------ an older Meridian

def test_an_older_meridian_needs_the_companion(on):
    e = on(old=True)
    with pytest.raises(us.StopError) as x:
        run(e.s.start("two"))
    assert x.value.code == "too_old" and e.s.view()["companion"] == {"set": False, "old": False}
    meridian_auth.set_auth_settings(e.db, "http://192.0.2.9:8898", "made-up-token")
    o = run(e.s.start("two"))
    assert o["way"] == "companion" and ("/login/start", {"profile": "b"}) in [c[2:4] for c in e.srv.calls]
    run(e.s.complete("two", o["id"], CODE, "anna"))
    run(e.s.refresh("two", "anna"))
    assert ("/refresh", {"profile": "b"}) in [c[2:4] for c in e.srv.calls]
    assert e.s.view()["companion"]["old"] is False
    e.srv.companion = {"ok": True}                           # one from before this version
    run(e.s.read())
    assert e.s.view()["companion"]["old"] is True and not [w for w in SECRETS if w in everything(e.db)]


def _companion():
    path = Path(__file__).parents[1] / "contrib/meridian-auth-service/meridian_auth_service.py"
    spec = importlib.util.spec_from_file_location("meridian_auth_service", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _changed(m, monkeypatch, top):
    """What would get another owner, by the file that is open."""
    given = []
    monkeypatch.setattr(m.os, "fchown", lambda fd, u, g: given.append(
        (os.path.relpath(os.readlink(f"/proc/self/fd/{fd}"), top), u, g)))
    return given


posix = pytest.mark.skipif(not hasattr(os, "fwalk") or not os.path.isdir("/proc/self/fd"), reason="Linux only")


@posix
def test_the_companion_gives_the_files_back(tmp_path, monkeypatch):
    m = _companion()
    given = _changed(m, monkeypatch, tmp_path)
    monkeypatch.setattr(m, "PROFILES_DIR", str(tmp_path))
    (tmp_path / "b" / "deep").mkdir(parents=True)
    (tmp_path / "b" / "deep" / ".credentials.json").write_text("{}")
    (tmp_path / "other").mkdir()
    here = m._owner("b")
    assert here == (os.lstat(tmp_path / "b").st_uid, os.lstat(tmp_path / "b").st_gid)
    m._give_back("b", here)
    assert given == []                                       # they are its owner's already
    m._give_back("b", (here[0] + 1, here[1] + 1))
    assert {p for p, _, _ in given} == {"b", "b/deep", "b/deep/.credentials.json"}
    assert {x[1:] for x in given} == {(here[0] + 1, here[1] + 1)}
    assert m._owner("new") == m._owner("") and m.VERSION == 2


@posix
def test_the_companion_follows_no_link(tmp_path, monkeypatch):
    m = _companion()
    given = _changed(m, monkeypatch, tmp_path / "p")
    monkeypatch.setattr(m, "PROFILES_DIR", str(tmp_path / "p"))
    (tmp_path / "p" / "b").mkdir(parents=True)
    (tmp_path / "away").mkdir()
    (tmp_path / "away" / "f").write_text("x")
    (tmp_path / "p" / "b" / "l").symlink_to(tmp_path / "away")
    (tmp_path / "p" / "b" / "to-a-file").symlink_to(tmp_path / "away" / "f")
    os.link(tmp_path / "away" / "f", tmp_path / "p" / "b" / "second-name")
    (tmp_path / "p" / "b" / "own").write_text("x")
    (tmp_path / "p" / "c").symlink_to(tmp_path / "away")
    m._give_back("b", (1, 1)), m._give_back("c", (1, 1))
    assert sorted(x[0] for x in given) == ["b", "b/own"]


@pytest.mark.parametrize("name, good", [("b", True), ("a.b-c_1", True), ("..x", True), (".", False), ("..", False), ("a/b", False), ("", False)])
def test_a_profile_name_never_leaves_its_folder(name, good):
    assert bool(_companion()._SAFE_PROFILE.match(name)) is good


def test_the_companion_gives_them_back_after_a_sign_in_and_a_new_token(tmp_path, monkeypatch):
    m, given = _companion(), []
    monkeypatch.setattr(m, "_owner", lambda p: (7, 7))
    monkeypatch.setattr(m, "_give_back", lambda p, o: given.append((p, o)))
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert m._refresh("b")["ok"] and given == [("b", (7, 7))]
    out = types.SimpleNamespace(readline=iter([f"open {LINK}\n", ""]).__next__, close=lambda: None)
    s = {"proc": types.SimpleNamespace(stdout=out, wait=lambda: 0), "buf": [], "url": None, "done": False,
         "profile": "b", "owner": (7, 7)}
    m._reader(s)
    assert s["done"] and s["url"] == LINK and given == [("b", (7, 7))] * 2


# ------------------------------------------------------------------ in time

def test_the_warnings_come_once_each_and_end(on, monkeypatch):
    e = on(prof("a", days=8), prof("b", days=None))
    rows, over = [], []
    monkeypatch.setattr(e.svc.control, "raise_alert", lambda key, kind, sev, title, detail, ref: rows.append((key, kind, sev, title, detail)))
    monkeypatch.setattr(e.svc.control, "_resolve", lambda key, why: over.append((key, why)))
    run(e.s.read())
    assert rows == []
    for days, n in ((1.5, 1), (1, 1), (6.2, 2)):             # the clock moves on: 6.5, 5.5 days, then less than one
        e.now += days * DAY
        run(e.s.read())
        assert len(rows) == n
    assert [x[2] for x in rows] == ["warning", "warning"] and "within 7 days" in rows[0][3] and "within a day" in rows[1][3]
    e.srv.profiles["a"]["loggedIn"] = False
    looks(e, 1)
    assert len(rows) == 2
    looks(e)
    assert len(rows) == 3 and rows[2][2] == "critical" and rows[2][3] == "one: signed out of Claude"
    assert [k for k, _ in over] == [rows[0][0], rows[1][0]]
    e.srv.profiles["a"] = prof("a", days=60)
    run(e.s.read())
    assert over[-1] == (rows[2][0], "it is signed in again") and len(rows) == 3
    assert not [w for w in SECRETS if w in json.dumps(rows)]


def test_one_look_that_says_signed_out_holds_nobody(on):
    e = on(prof("a", on=False), prof("b"))
    run(e.s.read()), run(e.s.read())                         # (pressed twice at once: one look)
    assert not e.s.signed_out("one") and not e.held("one") and not e.g.unguarded("one") and e.alerts() == []
    row = e.s.view()["rows"][0]
    assert (row["signed_in"], row["doubt"]) == (None, True) and e.s.in_doubt()       # asked again in a minute
    e.srv.profiles["a"] = prof("a")
    looks(e, 1)
    assert e.s.view()["rows"][0]["signed_in"] is True and not e.s.in_doubt()
    e.srv.profiles["a"] = prof("a", on=False)
    looks(e, 1)
    assert not e.s.signed_out("one")                         # a new first time
    looks(e, 1)
    assert e.s.signed_out("one") and e.held("one") and not e.s.in_doubt()
    assert e.alerts() == ["one: signed out of Claude"]


@pytest.mark.parametrize("backend, model, status, ends", [
    ("one", "claude-opus-5-6", "settled", True), ("one", "claude-opus-5-6", "error", False),
    ("two", "claude-opus-5-6", "settled", False), ("one", "gpt-6.1-sol", "settled", False)])
def test_a_call_that_worked_ends_it(on, backend, model, status, ends):
    e = on(prof("a", on=False), prof("b"))
    looks(e)
    assert e.s.signed_out("one")
    e.now += 5
    e.db.execute("INSERT INTO usage_events (ts, backend, model, status) VALUES (?,?,?,?)", (e.now, backend, model, status))
    assert e.s.signed_out("one") is not ends and e.s.view()["rows"][0]["signed_in"] is ends
    looks(e, 1)                                              # Meridian says it again: that is one look since the call
    assert e.s.signed_out("one") is not ends


def test_it_is_asked_again_after_a_minute(on, monkeypatch):
    e, seen = on(prof("a", on=False), prof("b")), []

    async def nothing():
        return 0
    monkeypatch.setattr(e.g, "read_weekly", nothing)
    monkeypatch.setattr(e.g, "collect_all", nothing)
    monkeypatch.setattr(e.g, "plans", lambda: [])
    monkeypatch.setattr(e.g, "check", lambda: seen.append(e.s.signed_out("one")))
    e.g._read = 0.0
    for _ in range(3):
        run(e.g.tick())
        e.now += 61
    assert seen == [False, True, True] and len(e.srv.calls) == 2         # then every ten minutes again


def test_a_signed_out_account_is_gone_and_the_next_one_goes_on(pair):  # noqa: F811
    pair.bind("s1")
    from foundry_router.claude_accounts import key_of
    first = pair.svc.pool.backends["meridian"].config
    s = pair.g.signin
    pair.g._put(f"signin:{key_of(first)}", {"ts": s.clock(), "in": False, "n": 2, "until": None, "error": ""})
    assert s.signed_out("meridian") and not s.signed_out("second")
    assert pair.g.free_account() == pair.g.account_of("second")
    assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc) == {"s1": "second"}
    assert [m for _, m in HITS] == [CLAUDE] and pair.g.stops() == []
    pair.g.check_readings()                                  # its own alert says it, not a second one
    assert not pair.g._get("told:claude:meridian")


# ------------------------------------------------------------------ only the owner

def test_only_the_owner_signs_in(pair, monkeypatch):  # noqa: F811
    from foundry_router.chat_router_tools import GET_DENY, WRITE_DENY
    monkeypatch.setattr(us, "the_owner", lambda: "")
    url = "/admin/api/meridian/signin"
    for step in ("look", "start", "complete", "refresh"):
        assert pair.client.post(f"{url}/{step}", json={"connection": "meridian"}).status_code == 403
        assert any(rx.search(f"{url}/{step}") for rx, _ in WRITE_DENY)
    assert any(rx.search(url) for rx, _ in GET_DENY)
    assert {x["connection"] for x in pair.client.get(url).json()["rows"]} == {"meridian", "second"}
    monkeypatch.setattr(us, "the_owner", lambda: "anna")
    assert pair.client.post(f"{url}/other", json={}).status_code == 404
    a = pair.client.post(f"{url}/start", json={"connection": "nobody"})
    assert a.status_code == 404 and a.json()["code"] == "unknown"
    a = pair.client.post(f"{url}/complete", json={"connection": "second", "id": "x", "code": CODE})
    assert a.status_code == 410 and a.json()["code"] == "expired"
