"""v0.181.425, claude_accounts.py: every Claude subscription has its own figures, stop and permission to go
on, and the next one takes over before the next model of a persona's list."""
import asyncio
import json
import time
import types

import httpx
import pytest

from foundry_coordinator.engine import claude_used_pct
from foundry_router import claude_accounts as ca, usage_guard as ug, usage_stop as us, update_copy as uc
from foundry_router.config import AppConfig, BackendConfig
from foundry_router.usage import MeridianUsage
from foundry_router.usage_guard import _iso
from tests.test_budgets import HITS, ledgered  # noqa: F401 (fixture)
from tests.test_usage_guard_v403 import DAY, NOW, Env
from tests.test_usage_next_v419 import CLAUDE, GPT, r  # noqa: F401 (fixture)
from tests.test_usage_stop_v403 import call

ONE = "http://192.0.2.7:3456"
WEEK = NOW + 5 * DAY


def con(name, profile=None, url=ONE, **kw):
    return BackendConfig(name=name, type="anthropic-compatible", url=url, meridian_profile=profile, **kw)


class Meridian:
    """Answers the usage address: `weeks` = {(host, profile): (percent, resets at) or an error status}. One
    that does not know the profile answers 400, or, `deaf`, with the figures of its active one ("")."""

    def __init__(self, deaf=False, version="1.60.0"):
        self.weeks, self.deaf, self.version, self.asked, self.five = {}, deaf, version, [], {}

    def __call__(self, req):
        host, profile = req.url.host, req.url.params.get("profile", "")
        if req.url.path == "/health":
            return httpx.Response(200, json={"version": self.version, "auth": {"loggedIn": True}})
        assert req.method == "GET" and req.url.path == "/v1/usage/quota", req.url      # never a model call
        self.asked.append((host, profile))
        got = self.weeks.get((host, "" if self.deaf else profile))
        if got is None or isinstance(got, int):
            return httpx.Response(got or 400, json={"error": "unknown_profile"})
        five = self.five.get(profile)
        return httpx.Response(200, json={"sources": {"oauth": {}}, "buckets": ([
            {"type": "five_hour", "utilization": five[0] / 100, "resetsAt": five[1] and _iso(five[1])}] if five else []) + [
            {"type": "seven_day", "utilization": got[0] / 100, "resetsAt": got[1] and _iso(got[1])}]})


class Acc(Env):
    def __init__(self, path, *backends, mer=None, **cfg):
        super().__init__(path, *backends, **cfg)
        self.mer = mer or Meridian()
        self.conf(*backends)
        self.svc.meridian_usage = mu = MeridianUsage(self.svc.config_store.config.meridian, httpx.AsyncClient(
            transport=httpx.MockTransport(self.mer)), self.db)
        mu.who = self.g.reading_of

    def conf(self, *backends):
        was = self.svc.config_store.config.usage_guard
        self.svc.config_store.config = AppConfig(usage_guard=was.model_dump(), backend_pool={
            "mode": "internal", "internal": {"backends": [b.model_dump() for b in backends]}})
        self.svc.pool.backends = {b.name: types.SimpleNamespace(config=b, models=[CLAUDE], healthy=True)
                                  for b in backends}

    def week(self, **used):
        """What each profile has used; all start over at the same time but those given as (used, when)."""
        for k, v in used.items():
            self.mer.weeks[("192.0.2.7", k)] = v if isinstance(v, tuple) or v is None else (v, WEEK)

    def read(self, minutes=10):
        self.now += minutes * 60
        self.svc.meridian_usage._cache.clear()
        self.svc.meridian_usage._limited_until.clear()
        return asyncio.run(self.g.read_weekly())

    def held(self, name):
        return self.g.holds_call(call(backend=name))

    def stop(self, name, kind="daily"):
        aid = f"cache:{name}" if kind == "cache" else f"{kind}:{name}:claude"
        self.g._start(aid, f"{name}: too much", "d", "claude")
        return self.g.stop("claude", self.g.account_of(name))


@pytest.fixture()
def acc(tmp_path):
    return lambda *b, **kw: Acc(tmp_path / "g.sqlite", *(b or (con("one", "a", priority=900), con("two", "b"))), **kw)


@pytest.fixture()
def two(acc):
    """Two accounts at one address, shown to be two."""
    e = acc()
    e.week(a=(30, WEEK), b=(10, WEEK + DAY))
    e.read()
    assert len(e.g.accounts()) == 2 and not e.held("one") and not e.held("two")
    return e


def weekly(e):
    return {x["account"]: x["used"] for x in e.db.query("SELECT account, used FROM ug_weekly ORDER BY ts")}


# ------------------------------------------------------------------ whose figures

def test_two_profiles_at_one_address_have_their_own_figures(two):
    assert weekly(two) == {"one:claude": 30, "two:claude": 10}
    rows = {x["name"]: x for x in two.g.account_rows()}
    assert (rows["one"]["used"], rows["two"]["used"]) == (30, 10)
    assert rows["one"]["resets_at"] == WEEK and rows["two"]["resets_at"] == WEEK + DAY
    assert [x["name"] for x in two.g.account_rows()] == ["one", "two"]        # the priority


def test_two_addresses_are_two_accounts(acc):
    e = acc(con("one"), con("two", url="http://192.0.2.8:3456/v1"))
    e.mer.weeks = {("192.0.2.7", ""): (30, WEEK), ("192.0.2.8", ""): (10, WEEK + DAY)}
    e.read()
    assert weekly(e) == {"one:claude": 30, "two:claude": 10}
    s = e.stop("one")
    assert e.held("one") and not e.held("two") and s["account"] == "one:claude"


def test_one_account_is_read_as_before(acc):
    e = acc(con("one", "a"), con("again", "a"))
    e.mer.weeks = {("192.0.2.7", ""): (30, WEEK)}
    e.read()
    assert weekly(e) == {"one:claude": 30} and set(e.mer.asked) == {("192.0.2.7", "")}
    assert e.g.stop() == {} and e.stop("one")["title"] and e.held("again")
    assert e.g.stops()[0]["name"] == "Claude"                # no account is named while there is one


def test_a_connections_own_field_says_whose_usage_is_read(acc):
    e = acc(con("one", "a", usage_profile="x"), con("two", "b"))
    e.week(x=(44, WEEK), b=(10, WEEK + DAY))
    e.read()
    assert weekly(e) == {"one:claude": 44, "two:claude": 10}
    assert e.g.reading_of(e.svc.pool.backends["two"].config) == {"profile": "b", "companion": False}


@pytest.mark.parametrize("deaf, version", [(True, "1.40.0"), (False, "1.60.0")])
def test_figures_that_could_be_another_accounts_guard_nobody(acc, deaf, version):
    e = acc(mer=Meridian(deaf, version))
    e.week(a=(30, WEEK), b=(30, WEEK))
    e.mer.weeks[("192.0.2.7", "")] = (30, WEEK)
    e.read()
    fake = [p for _, p in e.mer.asked if p.startswith("no-such-profile-")]
    assert len(fake) == 1
    if not deaf:                                             # both answer the same: one subscription
        assert not e.held("one") and len(e.g.accounts()) == 1
        return
    assert weekly(e) == {} and "does not answer for the profile 'a'" in e.g.unguarded("one")
    assert e.held("one") and e.held("two")                   # nothing that runs by itself
    e.read()
    assert len([p for _, p in e.mer.asked if p.startswith("no-such")]) == 1        # asked once ...
    e.mer.deaf, e.mer.version = False, "1.60.0"
    e.week(a=(30, WEEK), b=(10, WEEK + DAY))
    e.read()
    assert weekly(e) == {"one:claude": 30, "two:claude": 10} and not e.held("one")


def test_an_answer_for_a_made_up_name_is_asked_again_with_another_version(acc):
    e = acc(mer=Meridian(True, "1.40.0"))
    e.week(a=1)
    e.mer.weeks[("192.0.2.7", "")] = (30, WEEK)
    e.read()
    e.mer.version = "1.41.0"
    e.read()
    assert len([p for _, p in e.mer.asked if p.startswith("no-such")]) == 2 and e.held("two")


# ------------------------------------------------------------------ a stop is one account's

def test_a_over_its_day_stops_a_only(two):
    two.week(a=(62, WEEK), b=(11, WEEK + DAY))
    two.read(minutes=120)
    two.g.check()
    [s] = two.g.stops()
    assert (s["account"], s["name"], s["kind"]) == ("one:claude", "Claude (one)", "daily")
    assert two.held("one").startswith("Claude is stopped: ") and "on one" in two.held("one")
    assert not two.held("two") and two.alerts()[0].startswith("Claude (one) is stopped: ")
    text = two.cc.alerts(None, "open", 5)[0]["detail"]
    assert "The work goes on with Claude (two)" in text


def test_the_unlock_of_a_leaves_b(two):
    a, b = two.stop("one"), two.stop("two")
    assert a["id"] != b["id"] and two.held("one") and two.held("two")
    with pytest.raises(us.StopError) as x:                   # which one has to be said
        two.g.quick("anna", 5, a["id"])
    assert x.value.code == "which_account" and two.held("one")
    with pytest.raises(us.StopError) as x:                   # b's stop under a's name
        two.g.quick("anna", 5, b["id"], acct=a["account"])
    assert x.value.code == "changed" and two.held("one") and two.held("two")
    went = two.g.quick("anna", 5, a["id"], acct=a["account"])
    assert went["until"] == 35 and went["name"] == "Claude (one)"
    assert not two.held("one") and two.held("two")
    assert two.g._get("allow:claude") == {}                  # what an older version would take for all
    two.g.quick("anna", 10, b["id"])                         # the only one now
    assert not two.held("two") and two.g._get("allow:claude")["by"].keys() == {"one:claude", "two:claude"}
    two.week(a=(35, WEEK), b=(11, WEEK + DAY))
    two.read()
    two.g.judge_stop()
    assert two.held("one") and not two.held("two")           # its own five percent


def test_the_long_way_is_one_accounts_too(two):
    a, b = two.stop("one", "cache"), two.stop("two")
    two.g.set_cause("anna", "the profile was changed by hand", "", "claude", a["account"])
    assert [s["state"] for s in two.g.stops()] == ["cause", "stopped"]
    with pytest.raises(us.StopError):
        two.g.override("anna", us.confirm_text("claude"))
    two.g.override("anna", us.confirm_text("claude"), "claude", a["account"])
    assert not two.held("one") and two.held("two") and two.g.past()[0]["name"] == "Claude (one)"
    assert two.g.stops()[0]["id"] == b["id"]


def test_a_cache_alarm_on_b_does_not_touch_a(two):
    s = two.stop("two", "cache")
    assert s["account"] == "two:claude" and two.held("two") and not two.held("one")
    assert two.g.long_way(two.stop("one")) == ""             # a's own stop keeps the short way
    assert two.g.long_way(s)


def test_an_alarm_of_no_account_stops_them_all(two):
    two.g._start("daily:gone:claude", "too fast", "d", "claude")
    assert two.held("one") and two.held("two") and len(two.g.stops()) == 1
    two.g.judge_stop()
    assert len(two.g.stops()) == 1
    two.g.quick("anna", 5, two.g.stops()[0]["id"])
    two.g.judge_stop()
    assert not two.held("one") and not two.held("two")


def test_chatgpt_keeps_one_stop(two):
    two.g._start("daily:cpa:codex", "too fast", "d", "gpt")
    [s] = two.g.stops()
    assert (s["account"], s["name"]) == ("", "ChatGPT") and "by" not in two.g._get("stop:gpt")
    assert two.held("one") == two.held("two") == ""


# ------------------------------------------------------------------ the update, and the way back

def test_an_old_stop_holds_every_account_after_the_update(two):
    old = {"id": 7, "provider": "claude", "state": "stopped", "since": NOW, "kind": "daily", "why": "too fast",
           "alarm": "daily:one:claude", "title": "t", "detail": "d", "also": [], "beside": [], "alerts": []}
    two.g._put("stop:claude", old)
    assert two.held("one") and two.held("two")               # before the first look too
    two.g.check()
    row = two.g._get("stop:claude")
    assert set(row["by"]) == {"one:claude", "two:claude"} and row["title"] == "t"
    assert len({s["id"] for s in two.g.stops()}) == 2
    s = two.g.stops()[0]
    two.g.quick("anna", 5, s["id"], acct=s["account"])
    assert not two.held("one") and two.held("two")
    assert two.g._get("stop:claude")["title"] == "t"         # an older version reads: all of Claude is stopped


def test_an_old_permission_is_every_accounts_of_that_time(two):
    two.g._put("allow:claude", {"how": "quick", "pct": 5, "ts": two.now, "by": "anna",
                                "used": {"one:claude": 30, "two:claude": 10}})
    two.g.check()
    two.week(a=(35, WEEK), b=(11, WEEK + DAY))
    two.read()
    two.g.judge_stop()
    assert two.held("one") and not two.held("two")


@pytest.mark.parametrize("other", [{}, {"by": {"two:claude": {"id": 2, "kind": "daily"}}}, None])
def test_two_copies_of_a_stop_keep_every_account_of_either(other):
    mine = {"id": 1, "kind": "cache", "by": {"one:claude": {"id": 1, "kind": "cache"}}}
    theirs = json.dumps({"id": 2, "kind": "daily", **other}) if other is not None else ""
    for x, y in ((json.dumps(mine), theirs), (theirs, json.dumps(mine))):
        row = json.loads(ca.join_rows("stop:claude", x, y))
        assert us.by_cache(row)
        assert set(row.get("by") or {}) == ({"one:claude", "two:claude"} if other else set() if other == {} else
                                            {"one:claude"})
    rows = {k: v for k, v in uc.merge({"rows": [["stop:claude", json.dumps(mine)]]}, {"rows": [
        ["stop:claude", theirs], ["allow_by:claude", "{}"]] if theirs else []}).get("rows")}
    assert "allow_by:claude" not in rows and rows["stop:claude"]


def test_a_restored_backup_brings_no_permission_and_no_other_account(two, tmp_path):
    two.stop("one")
    kept = us.read_kept(tmp_path / "g.sqlite")
    assert {k.partition(":")[0] for k, _ in kept} >= {"stop", "acct", "pair"}
    two.g._drop("stop:claude")
    two.g._put("allow_by:claude", {"one:claude": {"how": "quick"}})
    us.put_back(two.db, kept)
    assert two.held("one") and not two.held("two") and two.g._get("allow_by:claude") == {}


# ------------------------------------------------------------------ names, and one or two

@pytest.mark.parametrize("change", ["renamed", "gone and back"])
def test_a_connection_that_is_renamed_or_made_again_keeps_its_stop(two, change):
    two.stop("one")
    if change == "gone and back":
        two.conf(con("two", "b"))
        assert not two.held("two") and two.g.stops()[0]["name"] == "Claude (one)"
    two.conf(con("new", "a"), con("two", "b"))
    assert two.held("new") and not two.held("two") and two.g.account_of("new") == "one:claude"
    assert two.g.stops()[0]["name"] == "Claude (new)"


def test_a_changed_profile_ends_no_stop(two):
    two.stop("one")
    two.conf(con("one", "c", priority=900), con("two", "b"))   # a name the router has not seen
    assert two.held("one") and not two.held("two")
    two.week(c=(31, WEEK))                                   # ... and the same subscription, as its figures say
    two.read()
    assert two.held("one") and two.g.account_of("one") == "one:claude"
    assert weekly(two)["one:claude"] == 31


def test_a_new_account_is_held_until_its_figures_show_that_it_is_another(two):
    two.stop("one")
    two.conf(con("one", "a", priority=900), con("two", "b"), con("three", "c"))
    assert two.held("three")
    two.week(c=503)                                          # an answer that is missing frees nobody
    two.read()
    assert two.held("three")
    two.week(c=(0, None))                                    # no reset time: neither
    two.read()
    assert "on one" in two.held("three")
    two.week(c=(0, WEEK + 2 * DAY))
    two.read()
    assert not two.held("three") and two.held("one")


def test_new_accounts_without_a_reset_time_are_usable_while_nothing_is_stopped(acc):
    e = acc()
    e.week(a=(0, None), b=(0, None))
    e.read()
    assert len(e.g.accounts()) == 2 and not e.held("one") and not e.held("two")
    e.stop("one")
    assert e.held("two")


def test_two_names_of_one_subscription_do_not_flap(acc):
    e = acc()
    e.week(a=(30, WEEK), b=(31, WEEK + 300))
    e.read()
    assert [x["connections"] for x in e.g.accounts().values()] == [["one", "two"]]
    e.stop("two")
    assert e.held("one") and e.held("two")
    for a, b in (((40, WEEK), 503), ((40, WEEK), (50, None)), ((40, WEEK), (50, WEEK)), (503, (60, WEEK)),
                 ((40, WEEK), (50, WEEK))):
        e.week(a=a if isinstance(a, tuple) else (0, None), b=b)
        if a == 503:
            e.mer.weeks[("192.0.2.7", "a")] = 503
        else:
            e.week(a=a)
        e.mer.weeks[("192.0.2.7", "b")] = b
        e.read()
        assert len(e.g.accounts()) == 1 and e.held("one") and e.held("two"), (a, b)
    e.week(a=(40, WEEK), b=(50, WEEK))                       # the second time in a row
    e.read()
    assert len(e.g.accounts()) == 2 and e.held("one") and e.held("two")     # whose stop it was, nobody can say
    assert len({s["id"] for s in e.g.stops()}) == 2
    for s in e.g.stops():
        e.g.quick("anna", 5, s["id"], acct=s["account"])
    assert not e.held("one") and not e.held("two")


@pytest.mark.parametrize("stopped", [("one", "two"), ("two",), ("one",)])
def test_counted_as_one_and_parted_again_ends_no_stop(two, stopped):
    for n in stopped:
        two.stop(n)
    two.week(a=(30, WEEK), b=(30, WEEK + 60))                # once, by chance, the same figures
    two.read()
    assert len(two.g.accounts()) == 1 and two.held("one") and two.held("two")
    two.week(a=(31, WEEK), b=(10, WEEK + DAY))
    two.read()
    assert len(two.g.accounts()) == 2 and two.held("one") and two.held("two")
    assert {30.0, 10.0} <= {x["used"] for x in two.db.query("SELECT used FROM ug_weekly WHERE account='two:claude'")}


def test_a_permission_does_not_go_along_when_two_part(two):
    two.week(a=(30, WEEK), b=(30, WEEK))
    two.read()
    two.g.quick("anna", 10, two.stop("one")["id"])
    two.week(a=(31, WEEK), b=(10, WEEK + DAY))
    two.read()
    assert two.g._allow("claude", "one:claude") and not two.g._allow("claude", "two:claude")


def test_a_reset_that_is_past_parts_nobody(acc):
    e = acc()
    e.week(a=(30, WEEK), b=(30, WEEK))
    e.read()
    e.stop("one")
    e.now = WEEK + 60
    e.week(a=(1, WEEK + 7 * DAY + 7200), b=(30, WEEK))       # one of them still shows the week that is over
    e.read(0)
    assert len(e.g.accounts()) == 1 and e.held("one") and e.held("two")


def test_what_runs_by_itself_never_falls_back_to_a_closed_account(two):
    a, b = two.svc.pool.backends.values()
    of = lambda **k: [s.config.name for s in two.g.order(CLAUDE, [a, b], **k)]     # noqa: E731
    two.stop("two")
    assert of() == ["one", "two"] and of(open_only=True) == ["one"]
    two.stop("one")
    assert of(open_only=True) == ["one", "two"]              # none is open: the answer says that they are stopped


def test_an_unlock_says_when_another_stop_still_holds_it(acc):
    e = acc()
    e.week(a=(30, None), b=(10, None))                       # (nothing shows that they are two)
    e.read()
    s = e.stop("one")
    e.stop("two")
    assert e.g.quick("anna", 5, s["id"], acct="one:claude")["held_by"] == "two" and e.held("one")


def test_a_failing_reading_keeps_none_of_the_checks_from_its_work(two, monkeypatch):
    async def bad(*a):
        raise ValueError("x")
    seen = []
    monkeypatch.setattr(two.g, "compare", lambda *a: 1 / 0)
    monkeypatch.setattr(two.g.signin, "read", bad)
    monkeypatch.setattr(two.g, "check", lambda: seen.append(1))
    for _ in range(ug.FAILS):
        two.g._read, two.g._checked = 0.0, 0.0
        two.now += 700
        two.svc.meridian_usage._cache.clear()
        asyncio.run(two.g.tick())
    assert len(seen) == ug.FAILS and [a for a in two.alerts() if a == "A usage safeguard does not work"]


# ------------------------------------------------------------------ an account's own limits under another name

def _cfg(*b, **guard):
    return AppConfig(usage_guard=guard, backend_pool={"mode": "internal", "internal": {"backends": [x.model_dump() for x in b]}})


@pytest.mark.parametrize("old, new, what", [
    ([con("one", "a", daily_share_pct=5)], [con("uno", "a")], "daily_share_pct"),
    ([con("one", "a", daily_share_pct=5)], [con("uno", "a", daily_share_pct=5)], ""),
    ([con("one", "a", daily_share_pct=5)], [con("one", "a", daily_share_pct=5), con("again", "a")], ""),
    ([con("one", "a")], [con("uno", "a", usage_profile="b")], "whose usage is read"),
    ([con("one", "a")], [con("one", "a"), con("again", "a", usage_profile="b")], "whose usage is read"),
    ([con("one", "a", usage_profile="x")], [con("one", "b", usage_profile="x")], "whose usage is read"),
    ([con("one", "a", usage_profile="x")], [con("uno", "a", usage_profile="x")], ""),
    ([con("one", "a", usage_profile="x")], [con("uno", "a")], "whose usage is read"),
    ([con("one", "a")], [con("one", "a"), con("two", "b")], "")])
def test_another_name_loosens_nothing(old, new, what):
    got = us.loosens(_cfg(*old), _cfg(*new))
    assert what in got if what else got == ""


def test_a_connection_that_comes_back_has_its_limits(acc, monkeypatch):
    who = ["anna"]
    monkeypatch.setattr(us, "the_owner", lambda: who[0])
    e = acc(con("one", "a", daily_share_pct=5), con("two", "b"))

    def save(*b):
        e.svc.config_store.before_save = e.svc.config_store.config
        e.conf(*b)
        e.g.saved()
    e.g.note_own_limits()
    who[0] = ""
    save(con("two", "b"))
    old = e.svc.config_store.config
    assert "daily_share_pct" in us.loosens(old, _cfg(con("two", "b"), con("uno", "a")), own=e.g.own_limits())
    assert us.loosens(old, _cfg(con("two", "b"), con("uno", "a", daily_share_pct=4)), own=e.g.own_limits()) == ""
    save(con("one", "a"), con("two", "b"))                   # an older version came between and lost the setting
    assert e.g.pace_limits("claude", e.g.account_of("one"))[0] == 5
    who[0] = "anna"
    save(con("one", "a", daily_share_pct=60), con("two", "b"))
    assert e.g.pace_limits("claude", e.g.account_of("one"))[0] == 60
    save(con("one", "a"), con("two", "b"))
    assert e.g.pace_limits("claude", e.g.account_of("one"))[0] == e.g.cfg.daily_share_pct


def test_the_update_keeps_the_tighter_own_limit():
    from foundry_router.update_copy import merge
    row = lambda d, t=None: ["lim:k", json.dumps({"now": {}, "ok": {"daily_share_pct": d, **({"runout_from_pct": t} if t else {})}})]  # noqa: E731
    got = dict(merge({"rows": [row(5)]}, {"rows": [row(9, 40)]})["rows"])
    assert json.loads(got["lim:k"])["ok"] == {"daily_share_pct": 5, "runout_from_pct": 40}
    assert "lim:" in us.KEPT_KEYS


# ------------------------------------------------------------------ a Meridian that reads the name past

def test_figures_that_moved_between_two_answers_prove_nothing(acc):
    e, n = acc(mer=Meridian(True, "1.40.0")), []

    class Moving(dict):
        def get(self, k, d=None):
            n.append(k)
            return (30 + len(n), WEEK)
    e.mer.weeks = Moving()
    e.read()
    assert all("does not answer for the profile" in e.g.unguarded(x) for x in ("one", "two")) and weekly(e) == {}


def test_an_empty_answer_for_the_made_up_name_is_asked_again(acc):
    e, empty = acc(), [True]

    def answer(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"version": "1.101.0", "auth": {"loggedIn": True}})
        real = req.url.params.get("profile") in ("a", "b") or not empty[0]
        return httpx.Response(200, json={"sources": {"oauth": {}}, "buckets": [
            {"type": "seven_day", "utilization": 0.2, "resetsAt": _iso(WEEK)}] if real else []})
    e.svc.meridian_usage.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    e.read()
    assert not e.g.unguarded("one")
    empty[0] = False                                         # it was a passing one: this server ignores the name
    e.read()
    assert "does not answer for the profile" in e.g.unguarded("one")


def test_a_resets_that_differ_part_them_at_once(acc):
    e = acc()
    e.week(a=(30, WEEK), b=(30, WEEK))
    e.read()
    assert len(e.g.accounts()) == 1
    e.week(b=(0, WEEK + 7 * DAY))                            # its week started over a moment before the other's
    e.read()
    assert len(e.g.accounts()) == 1
    e.week(b=(30, WEEK + DAY))
    e.read()
    assert len(e.g.accounts()) == 2


def test_a_stop_holds_who_names_no_profile_at_its_address(acc):
    e = acc(con("one", "a"), con("two", "b"), con("open"))
    e.week(a=(30, WEEK), b=(10, WEEK + DAY))
    e.mer.weeks[("192.0.2.7", "")] = (20, WEEK + 2 * DAY)
    e.read()
    e.stop("two")
    assert e.held("two") and e.held("open") and not e.held("one")
    assert e.g.unnamed() == ["open"] and e.g.check_named() == ["open"] and e.g.check_named() == ["open"]
    assert [a for a in e.alerts() if "names no Claude account" in a] == ["open names no Claude account"]
    e.conf(con("one", "a"), con("two", "b"))
    e.g.check_named()
    assert not [a for a in e.alerts() if "names no Claude account" in a]


def test_whose_usage_is_read_is_the_owners_to_change():
    old = AppConfig(backend_pool={"internal": {"backends": [con("one", "a").model_dump()]}})
    new = AppConfig(backend_pool={"internal": {"backends": [con("one", "a", usage_profile="x").model_dump()]}})
    assert us.loosens(old, new) and us.loosens(new, old) and not us.loosens(new, new)


# ------------------------------------------------------------------ the next account

@pytest.fixture()
def pair(r):  # noqa: F811
    """The router of usage_next's tests, with a second Claude connection."""
    pool = r.svc.pool
    first = pool.backends["meridian"]
    second = type(first)(first.config.model_copy(update={"name": "second", "meridian_profile": "b", "priority": 80}),
                         first.protocol)
    second.healthy = second.ever_checked = True
    second.models = list(first.models)
    pool.backends["second"] = second
    pool.account_order = r.g.order
    r.g._acct_changed()
    a, b = r.g.account_of("meridian"), r.g.account_of("second")
    keys = {v["id"]: k for k, v in r.g._acct_rows().items()}
    r.g._put(r.g._pair(keys[a], keys[b]), {"different": True})
    for k in keys.values():
        r.g._put(f"acct:{k}", {**r.g._get(f"acct:{k}"), "named": True})
    r.halt = lambda name: r.g._start(f"daily:{name}:claude", "too fast", "d", "claude")
    yield r
    for t in ("usage_seats", "ug_state"):
        r.svc.db.execute(f"DELETE FROM {t}")
    r.g._acct_changed()


def seats(svc):
    return {x["session"]: x["backend"] for x in svc.db.query("SELECT session, backend FROM usage_seats")}


def test_the_next_account_comes_before_the_next_model_and_the_session_stays(pair):
    pair.bind("s1")
    assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc) == {"s1": "meridian"}
    pair.halt("meridian")
    assert pair.hold("All")["hold"] is False
    assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc) == {"s1": "second"}
    assert [m for _, m in HITS] == [CLAUDE, CLAUDE] and pair.svc.db.query("SELECT * FROM usage_moves") == []
    s = pair.g.stops()[0]
    pair.g._finish(s, "anna", "override", {})
    assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc)["s1"] == "second"      # its cache is there
    pair.bind("s2", "T2")
    assert pair.ask("All", "s2").status_code == 200 and seats(pair.svc)["s2"] == "meridian"    # a new one: your order
    pair.halt("meridian")                                    # (let go on by the owner: it goes on)
    assert not pair.g.stops()
    pair.g._set_allow("claude", "meridian:claude", None)
    pair.halt("meridian")
    pair.halt("second")
    assert pair.ask("All", "s1").status_code == 200 and [m for _, m in HITS][-1] == GPT
    assert pair.hold("Only")["hold"] is True


def test_a_full_5_hour_window_counts_until_it_starts_over(two):
    two.mer.five = {"a": (97, two.now + 3 * 3600), "b": (40, two.now + 3600)}
    two.read()
    assert two.g.window_full("one")["used"] == 97 and not two.g.window_full("two")
    assert two.g.used_up("one") and not two.g.used_up("two") and not two.held("one")     # (nothing is stopped)
    assert two.g.free_account() == two.g.account_of("two")
    rows = two.g.account_rows()
    assert rows[0]["window_full"]["resets_at"] > two.now and rows[1]["window_full"] is None
    two.now += 3 * 3600
    assert not two.g.used_up("one")
    two.mer.five = {"a": (99, None)}                         # it does not say when: until the next readings
    two.read()
    assert two.g.used_up("one")
    two.now += 1801
    assert not two.g.used_up("one")
    two.mer.weeks[("192.0.2.7", "a")] = 503                  # a look that failed keeps the last one
    two.mer.five = {}
    two.week(b=(10, WEEK + DAY))
    two.read()
    two.week(a=(31, WEEK))
    two.read()
    assert not two.g._get("reading:claude:one").get("five")  # an answer without that window ends it


def test_the_newer_reading_of_a_paid_call_counts(pair):
    from foundry_router.usage import usage_key
    mu, c = pair.svc.meridian_usage, pair.svc.pool.backends["meridian"].config
    key, now = usage_key(mu, c), time.time()
    snap = {"available": True, "note": "", "worst_used": 0.99, "buckets": [
        {"type": "five_hour", "used": 0.99, "resets_at": _iso(now + 3600), "fable_scoped": False, "label": "5-hour"}]}
    mu._cache[key], mu._read_ts[key] = (time.monotonic(), snap), now
    pair.g._put("reading:claude:meridian", {"ts": now - 300, "used": 20, "tried": now, "five": {
        "used": 50, "resets_at": now + 3600, "ts": now - 300}})
    try:
        assert pair.g.used_up("meridian") and not pair.g.used_up("second")
        assert [s.config.name for s in pair.svc.pool._candidates(CLAUDE)][0] == "second"
        pair.bind("s1")
        assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc) == {"s1": "second"}
        mu._cache.clear(), pair.g._drop("reading:claude:meridian")
        assert not pair.g.used_up("meridian")
        assert pair.ask("All", "s1").status_code == 200 and seats(pair.svc) == {"s1": "second"}     # it stays
    finally:
        mu._cache.clear(), mu._read_ts.pop(key, None)
        pair.g._drop("reading:claude:meridian")


def test_a_pinned_persona_waits_and_is_named_with_the_owners_way_out(pair, monkeypatch):
    pair.svc.personas.upsert("Fixed", execution_mode="direct", routing="strict", backend="meridian",
                             model_allowlist=[CLAUDE], pinned_models=[CLAUDE])
    pair.bind("s1")
    pair.halt("meridian")
    a = pair.ask("Fixed", "s1")
    assert a.status_code == 429 and "Claude is stopped" in a.text and HITS == []
    row = next(x for x in pair.g.account_rows() if x["name"] == "meridian")
    assert {"persona": "Fixed", "connection": "meridian"} in row["only"]
    assert pair.svc.personas.get("Fixed")["backend"] == "meridian"       # nothing changes by itself
    monkeypatch.setattr(us, "the_owner", lambda: "")
    url = "/admin/api/usage-guard/every-account"
    assert pair.client.post(url, json={"persona": "Fixed"}).status_code == 403
    monkeypatch.setattr(us, "the_owner", lambda: "anna")
    assert pair.client.post(url, json={"persona": "All"}).status_code == 409
    assert pair.client.post(url, json={"persona": "Fixed"}).status_code == 200
    assert pair.ask("Fixed", "s1").status_code == 200 and seats(pair.svc) == {"s1": "second"}


def test_the_coordinators_figure_is_the_account_of_the_next_sprint(pair):
    from tests.test_usage_next_v419 import COORD
    pair.halt("meridian")
    ans = pair.client.get("/v1/foundry/helpers/admission", headers=COORD, params={"persona": "All"}).json()
    assert ans["backend"] == "second" and set(ans["claude_connections"]) >= {"meridian", "second"}
    routes = [{"backend": "second", "accounts": [{"windows": [{"used": 12}]}]},
              {"backend": "meridian", "accounts": [{"windows": [{"used": 90}]}]}]
    assert claude_used_pct({"routes": routes, "claude_connections": ["meridian", "second"]}, "meridian") == 12
    assert claude_used_pct({"routes": routes}, "meridian") == 90         # a router with one account


def test_a_stop_after_the_very_first_reading_leaves_another_subscription(acc):
    """The first round of readings after the update compares the accounts already."""
    e = acc(con("one", "a", priority=900), con("two", "b"), con("three", "c"))
    e.week(a=(30, WEEK), b=(10, WEEK + DAY), c=(12, WEEK + 2 * DAY))
    e.read()
    e.stop("one")
    assert e.held("one") and not e.held("two") and not e.held("three")


def test_the_alert_about_no_profile_ends_with_its_connection(acc):
    e = acc(con("one", "a"), con("two", "b"), con("open"))
    e.week(a=(30, WEEK), b=(10, WEEK + DAY))
    e.mer.weeks[("192.0.2.7", "")] = (20, WEEK + 2 * DAY)
    e.read()
    e.g.check_named()
    assert [a for a in e.alerts() if a.startswith("open names no Claude account")]
    e.conf(con("one", "a"), con("two", "b"))
    e.g.check_named()
    assert not [a for a in e.alerts() if a.startswith("open names no Claude account")]


def test_the_box_names_each_account_and_takes_its_own_password(two):
    a, b = two.stop("one"), two.stop("two")
    boxes = two.g.boxes()
    assert [(x["name"], x["account"], x["id"], x["used"]) for x in boxes] == [
        ("Claude (one)", "one:claude", a["id"], 30), ("Claude (two)", "two:claude", b["id"], 10)]


def test_the_command_on_the_router_asks_for_each(two):
    from foundry_router import usage_go_on
    two.stop("one"), two.stop("two")
    said, answers = [], iter(["the agents were too many", "two agents instead of five", us.confirm_text("claude"), ""])
    guard = ug.UsageGuard(types.SimpleNamespace(**{**vars(two.svc), "pool": None}), clock=lambda: two.now)
    assert usage_go_on.run(guard, "", lambda q: next(answers), said.append) == 0
    assert any("Claude (one) goes on" in x for x in said) and "Claude (two) stays stopped." in said
    assert not two.held("one") and two.held("two")


# ------------------------------------------------------------------ one connection becomes one of several

def test_naming_the_profile_later_keeps_the_stop_the_history_and_the_permission(acc):
    e = acc(con("one"))
    e.mer.weeks = {("192.0.2.7", ""): (30, WEEK), ("192.0.2.7", "a"): (30, WEEK), ("192.0.2.7", "b"): (2, WEEK + DAY)}
    e.read()
    s = e.stop("one")
    e.conf(con("one", "a", priority=900), con("two", "b"))
    assert e.held("one") and e.held("two")                   # nothing is known yet
    e.read()
    assert e.held("one") and not e.held("two")
    assert e.g.account_of("one") == "one:claude" and e.g.stops()[0]["id"] == s["id"]
    rows = [x["used"] for x in e.db.query("SELECT used FROM ug_weekly WHERE account='one:claude' ORDER BY ts")]
    assert rows == [30, 30]
    e.g.quick("anna", 5, s["id"])
    e.conf(con("one", "a", priority=900, usage_profile="a"), con("two", "b"))
    e.read()
    assert not e.held("one") and e.g._allow("claude", "one:claude")["pct"] == 5
    assert e.g._allow("claude", "one:claude")["used"]["one:claude"] == 30


def test_naming_the_profile_later_gives_no_new_allowance(acc):
    e = acc(con("one"))
    e.mer.weeks = {("192.0.2.7", ""): (30, WEEK)}
    e.read()
    e.g.quick("anna", 5, e.stop("one")["id"])
    e.conf(con("one", "a"))
    e.mer.weeks = {("192.0.2.7", ""): (36, WEEK)}            # (one account is read as before)
    e.read()
    e.g.judge_stop()
    assert e.held("one")                                     # 36 is over the 35 that were allowed


def test_empty_figures_for_a_made_up_name_mean_that_the_profile_is_obeyed(acc):
    """(the answer of Meridian 1.101: HTTP 200 without a bucket)"""
    e = acc()

    def answer(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"version": "1.101.0", "auth": {"loggedIn": True}})
        assert "x-meridian-profile" not in req.headers       # it reads only the query
        known = req.url.params.get("profile") in ("a", "b")
        return httpx.Response(200, json={"buckets": [{"type": "seven_day", "utilization": 0.2, "resetsAt": _iso(WEEK)}]
                                         if known else [], "sources": {"oauth": {} if known else None}})
    e.svc.meridian_usage.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    assert asyncio.run(e.svc.meridian_usage.obeys_profile(ONE, None, ["a", "b"])) is True


# ------------------------------------------------------------------ a smaller plan's own limits

def test_an_account_has_its_own_limits_for_its_pace(acc):
    e = acc(con("one", "a", priority=900), con("two", "b", daily_share_pct=60, runout_from_pct=90))
    e.week(a=(1, WEEK), b=(1, WEEK + DAY))
    e.read()
    e.week(a=(2, WEEK), b=(40, WEEK + DAY))
    e.read(600)
    e.g.check_pace()
    assert not e.held("two")                                 # 39 % in a day are within its 60
    rows = {x["name"]: (x["day_limit"], x["runout_from"]) for x in e.g.account_rows()}
    assert rows["two"] == (60, 90) and rows["one"] == e.g.cfg.pace_limits("claude")
    e.conf(con("one", "a", priority=900), con("two", "b"))
    e.g.check_pace()
    assert e.held("two") and not e.held("one")


@pytest.mark.parametrize("was, now, looser", [({}, {"daily_share_pct": 60}, True), ({}, {"daily_share_pct": 5}, False),
                                              ({"runout_from_pct": 40}, {"runout_from_pct": 95}, True),
                                              ({"daily_share_pct": 5}, {}, True), ({"daily_share_pct": 60}, {}, False)])
def test_raising_an_accounts_own_limit_is_the_owners(was, now, looser):
    conf = lambda kw: AppConfig(backend_pool={"internal": {"backends": [con("one", "a", **kw).model_dump()]}})  # noqa: E731
    assert bool(us.loosens(conf(was), conf(now))) is looser
