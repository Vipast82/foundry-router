"""v0.181.403, usage_stop.py: Claude is stopped after a usage alarm and stays stopped until an
admin who signed in lets it go on; the cutoff for every Claude backend; a changed one on trial."""
import asyncio
import json
import time
import types
from pathlib import Path

import httpx
import pytest

from foundry_router import client_auth, request_context, usage_guard as ug, usage_stop as us
from foundry_router.config import AppConfig, BackendConfig, ClientConfig, UsageGuardConfig
from foundry_router.pool.protocols import ChatResult
from tests.test_budgets import HITS, ledgered  # noqa: F401 (fixture)
from tests.test_orchestration import _bind, _kilo_chat
from tests.test_usage_guard_v403 import DAY, NOW, be, env, grow  # noqa: F401 (fixture)
from tests.test_users_v315 import KEY, H, _admin, _csrf, _login, _on, env as users_env  # noqa: F401

CLAUDE, GPT = "claude-opus-5-6", "gpt-6.1-sol"
CONFIRM = us.confirm_text("claude")


def call(model=CLAUDE, project="game", backend="claude", task="T1", request="r1", paid=True):
    return types.SimpleNamespace(model=model, project_id=project, work_task_id=task,
                                 backend=backend, request_id=request, paid=paid)


def stopped(e, kind="cache"):
    if kind == "cache":
        e.g._start("cache:claude", "claude: conversations are read again on every call", "d", "claude")
    else:
        e.g._start("daily:claude:claude", "Claude (claude): 25% of the week used within a day", "d",
                   "claude")
    assert e.g.stop()["state"] == "stopped"


def waits(svc, monkeypatch):
    """The owner's choice that nothing goes on with another model (v0.181.419)."""
    monkeypatch.setattr(svc.config_store.config.usage_guard, "when_stopped", "wait")


def sprint(svc, client, sid):
    svc.config_store.config.clients.append(
        ClientConfig(name="coordinator", key="coord-key", scopes=["orchestration"]))
    assert _bind(client, sid, "game", "T1", "r1").status_code == 200


class Pool:
    """Answers the check: `cached`(prompt of the call before) of each prompt from the cache."""

    def __init__(self, cached, served="claude", fail=None):
        self.cached, self.served, self.fail, self.asked = cached, served, fail, []

    async def chat(self, model, messages, tools=None, max_tokens=0, **kw):
        assert us._CHECKING.get() and request_context.backend_pin() == "claude"
        if self.fail and len(self.asked) == self.fail:
            raise RuntimeError("down")
        before = self.asked[-1] if self.asked else 0
        self.asked.append(sum(len(json.dumps(m)) for m in messages) // 4)
        return ChatResult(tool_calls=[{"id": f"c{len(self.asked)}", "name": "read_part",
                                       "arguments": {"part": 1}}],
                          prompt_tokens=self.asked[-1], cached_tokens=self.cached(before)), self.served


def checks(e, pool):
    """Let the guard's own pool answer the check."""
    st = e.svc.pool.backends["claude"]
    st.models = [CLAUDE]
    e.svc.pool = types.SimpleNamespace(backends={"claude": st}, chat=pool.chat)


# ------------------------------------------------------------------ what happened that night

@pytest.mark.parametrize("trial, most", [(True, 600_000), (False, 1_000_000)])
def test_that_night_from_the_first_call_to_the_stop(env, trial, most):  # noqa: F811
    """Five sprints side by side on a backend that never names the conversation: 25,743 tokens
    (tools and instructions) come from the cache, all the rest is paid for again."""
    e, sent, tokens = env(trial=trial), 0, 0
    for step in range(12):
        for sprint in range(5):
            if e.g.holds_call(call(task=f"T{sprint}")):
                break
            prompt = 60_000 + 5_000 * step
            e.call(prompt, 25_743, conv=f"s{sprint}", after=-8, wall=20)     # 12 s apart
            sent, tokens = sent + 1, tokens + prompt - 25_743
        else:
            e.now += 20
            if not trial:                                    # the clock looks once a minute
                e.g.check()
            continue
        break
    print(f"trial={trial}: {sent} calls, {tokens:,} tokens until the stop")
    assert e.g.stop()["kind"] == "cache" and tokens < most
    if trial:
        assert sent <= 10                                    # five of them were first calls
    assert "stays the same (25,743 tokens" in e.g.stop()["detail"]
    [a] = e.alerts()
    assert a == "Claude is stopped: claude: conversations are read again on every call"


def test_nothing_ends_a_stop_by_itself(env, tmp_path):  # noqa: F811
    e = env()
    e.g._keep("claude:claude", NOW - 3600, 5.0, NOW + DAY)
    e.g._keep("claude:claude", NOW, 40.0, NOW + DAY)
    e.g.check()
    assert e.g.stop()["kind"] == "daily"
    for hours in (1, 30, 200):                               # quiet, a new week, a restart each time
        e.now = NOW + hours * 3600
        e.g._keep("claude:claude", e.now, 1.0, e.now + 6 * DAY)
        e.g = ug.UsageGuard(e.svc, clock=lambda: e.now)
        e.g.check()
        assert e.g.hold()["hold"] and e.g.holds_call(call()).startswith("Claude is stopped: ")
    assert e.g.alarms() == []                                # the numbers are good again
    assert "too much of the week was used within a day" in e.g.holds_call(call())


def test_what_runs_by_itself_is_stopped_and_a_person_is_not(env, monkeypatch):  # noqa: F811
    e = env()
    stopped(e)
    assert e.g.holds_call(call()) and e.g.holds_call(call(task="T1", request=""))
    assert not e.g.holds_call(call("gpt-6.1-sol"))
    assert not e.g.holds_call(call(task="_assistant"))       # a person's question about a launch
    own = call(project="", task="")
    assert not e.g.holds_call(own)                           # a chat
    assert e.g.holds_call(call(project="", task="", request=""))     # the router's timed work
    who = {"client_id": "coordinator", "scopes": ["inference", "orchestration"]}
    monkeypatch.setattr(client_auth, "current", lambda: who)
    assert e.g.holds_call(own)                               # the coordinator, bound or not
    who = {"client_id": "foundry:health", "scopes": ["inference"]}
    assert not e.g.holds_call(own)
    local = call()
    local.paid = False
    assert not e.g.holds_call(local)                         # a local model by such a name


def test_a_subagent_that_is_not_bound_yet_is_its_sessions(ledgered, client):  # noqa: F811
    svc = ledgered
    svc.pool.backends["cliproxy"].models.append(CLAUDE)
    svc.personas.upsert("Claude-First", execution_mode="direct", routing="strict",
                        model_allowlist=[CLAUDE], pinned_models=[])
    sprint(svc, client, "ses_P")
    svc.usage_guard._start("daily:m:claude", "Claude (m): too fast", "d", "claude")
    ask = {"model": "Claude-First", "stream": False,
           "messages": [{"role": "user", "content": "hi"}]}
    kid = {"Authorization": "Bearer kk", "x-opencode-session-id": "ses_kid", "x-session-id": "ses_P"}
    r = client.post("/v1/chat/completions", json=ask, headers=kid)
    assert r.status_code == 429 and r.json()["error"]["code"] == "usage_hold"
    kid["x-session-id"] = "ses_kid"
    assert client.post("/v1/chat/completions", json=ask, headers=kid).status_code == 200


# ------------------------------------------------------------------ letting it go on

def test_the_way_out_cause_check_resume(env):  # noqa: F811
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check()
    pool = Pool(lambda before: 900)
    checks(e, pool)
    for early in (lambda: e.g.resume("victor"), lambda: asyncio.run(e.g.run_check("victor")),
                  lambda: e.g.set_cause("victor", "short")):
        with pytest.raises(us.StopError):
            early()
    e.g.set_cause("victor", "the backend named no conversation")
    s = asyncio.run(e.g.run_check("victor"))                 # nothing was repaired
    assert s["state"] == "cause" and not s["check"]["ok"]
    assert "the history is still read again" in s["check"]["why"] and len(pool.asked) == 2
    with pytest.raises(us.StopError):
        e.g.resume("victor")
    pool = Pool(lambda before: before)
    checks(e, pool)
    s = asyncio.run(e.g.run_check("victor"))
    assert s["state"] == "checked" and s["check"]["ok"] and len(s["check"]["calls"]) == 4
    assert 25_000 < s["check"]["tokens"] < 70_000            # what the page says it costs
    e.g = ug.UsageGuard(e.svc, clock=lambda: e.now)          # a restart keeps the state
    assert e.g.resume("victor")["stops"] == [] and not e.g.holds_call(call())
    assert e.g.alarms() == [] and not any("stopped" in t for t in e.alerts())
    assert [x["what"] for x in e.g.log()][:2] == ["Claude goes on after a passed check",
                                                  "the Claude check passed"]


@pytest.mark.parametrize("pool, why", [
    (Pool(lambda b: b, served="other"), "answered by other"),
    (Pool(lambda b: b, fail=2), "call 3 failed")])
def test_a_check_that_could_not_be_made_is_not_passed(env, pool, why):  # noqa: F811
    e = env()
    stopped(e)
    checks(e, pool)
    e.g.set_cause("victor", "a cause that is long enough")
    s = asyncio.run(e.g.run_check("victor"))
    assert s["state"] == "cause" and why in s["check"]["why"]


def test_the_check_asks_the_model_that_is_used_and_never_the_dearest(env):  # noqa: F811
    e = env()
    st = types.SimpleNamespace(models=["claude-fable-5-2", "claude-sonnet-5-6", CLAUDE, "gpt-6"])
    assert e.g._check_model("claude", st) == CLAUDE
    e.call(9000, 0, model="claude-sonnet-5-6")
    for _ in range(3):
        e.call(9000, 0, model="claude-fable-5-2")
    assert e.g._check_model("claude", st) == "claude-sonnet-5-6"


def test_a_pace_needs_a_change_and_a_check_is_for_the_settings_it_saw(env):  # noqa: F811
    e = env()
    stopped(e, "daily")
    checks(e, Pool(lambda before: before))
    with pytest.raises(us.StopError, match="what you changed"):
        e.g.set_cause("victor", "five sprints at once")
    e.g.set_cause("victor", "five sprints at once", "two sprints from now on")
    asyncio.run(e.g.run_check("victor"))
    e.svc.pool.backends["claude"].config = be(meridian_agent="opencode")
    with pytest.raises(us.StopError, match="changed since the check"):
        e.g.resume("victor")
    assert e.g.stop()["state"] == "cause"
    asyncio.run(e.g.run_check("victor"))
    e.now += 25 * 3600
    with pytest.raises(us.StopError, match="older"):
        e.g.resume("victor")


def resumed(e):
    checks(e, Pool(lambda before: before))
    e.g.set_cause("victor", "five sprints at once", "two sprints from now on")
    asyncio.run(e.g.run_check("victor"))
    e.g.resume("victor")
    assert not e.g.hold()["hold"]


def test_the_first_hour_has_tighter_limits(env):  # noqa: F811
    e = env()

    def read(used, minutes=10):
        e.now += minutes * 60
        e.g._keep("claude:claude", e.now, used, NOW + 5 * DAY)
        e.g.check()
        return e.g.hold()["hold"]
    e.g._keep("claude:claude", NOW, 5.0, NOW + 5 * DAY)
    assert read(30.0)
    resumed(e)
    assert not read(31.0) and read(32.0)                     # 2% more within the hour
    assert e.g.stop()["kind"] == "watch"
    resumed(e)
    assert not read(33.5, 50) and not read(36.0, 30)         # the hour is over: 5% more
    assert read(37.5)
    resumed(e)                                               # and tokens that are read again
    grow(e, 3, lambda before: 25_743, conv="c9", start=80_000)
    assert e.g.holds_call(call()) and e.g.stop()["kind"] == "cache"


def test_an_override_is_typed_logged_and_good_for_a_further_share(env):  # noqa: F811
    e = env()

    def read(used):
        e.now += 600
        e.g._keep("claude:claude", e.now, used, NOW + 5 * DAY)
        e.g.check()
        return e.g.hold()["hold"]
    e.g._keep("claude:claude", NOW, 5.0, NOW + 5 * DAY)
    assert read(30.0)
    for typed in ("", "yes", CONFIRM.upper()):
        with pytest.raises(us.StopError):
            e.g.override("victor", typed)
    e.g.override("victor", CONFIRM)
    assert e.g.log()[0]["what"] == "Claude goes on WITHOUT a check"
    assert e.g.log()[0]["actor"] == "victor"
    assert not read(32.0) and not read(34.9)
    e.g._start("cache:claude", "again", "d", "claude")           # new trouble meanwhile only tells
    assert not e.g.hold()["hold"]
    assert read(35.0)
    assert "a further 5% of the week was used" in e.g.stop()["detail"]


def test_an_override_without_weekly_figures_goes_by_the_tokens(env):  # noqa: F811
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check()
    e.g.override("victor", CONFIRM)
    grow(e, 4, lambda before: 25_743, conv="c2")             # about 215,000
    e.g.check()
    assert not e.g.hold()["hold"]
    grow(e, 5, lambda before: 25_743, conv="c3")             # now more than 500,000
    e.g.check()
    assert e.g.hold()["hold"]


# ------------------------------------------------------------------ who may

POSTS = {"cause": {"cause": "a cause that is long enough", "change": "fewer agents at once"},
         "check": {}, "resume": {}, "override": {"confirm": CONFIRM}}


def _tries(c, svc, **kw):
    """Every address that lets Claude go on or changes the guard: [status]."""
    out = [c.post(f"/admin/api/usage-guard/{k}", json=b, **kw).status_code
           for k, b in POSTS.items()]
    out.append(c.put("/admin/api/usage-guard", json={"enabled": False}, **kw).status_code)
    out.append(c.put("/admin/api/usage-guard", json={"daily_share_pct": 90}, **kw).status_code)
    assert svc.usage_guard.hold()["hold"] and svc.config_store.config.usage_guard.enabled
    return out


def proof(key):
    return {us.PROOF_HEADER: key}


def test_without_users_the_admin_key_typed_again_is_the_proof(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    svc.usage_guard._start("daily:m:claude", "Claude (m): too fast", "d", "claude")
    ca = svc.config_store.config.client_auth
    ca.protect_admin = False
    assert set(_tries(c, svc, headers={**H, **proof(KEY)})) == {403}     # the page is open to all
    v = c.get("/admin/api/usage-guard", headers=H).json()
    assert not v["may"] and v["code"] == "protect_first" and "protect the page first" in v["need"]
    ca.protect_admin = True
    svc.config_store.config.clients.append(
        ClientConfig(name="tool", key="tool-key-1234567890", scopes=["inference"]))
    v = c.get("/admin/api/usage-guard", headers=H).json()
    assert v["may"] and v["code"] == "admin_key_needed"
    assert set(_tries(c, svc, headers=H)) == {403}           # a key that is only sent along
    assert set(_tries(c, svc, headers={**H, **proof("wrong")})) == {403}
    assert set(_tries(c, svc, headers={**H, **proof("tool-key-1234567890")})) == {403}
    r = c.post("/admin/api/usage-guard/cause", json=POSTS["cause"], headers={**H, **proof("no")})
    assert "not an admin key" in r.json()["error"]
    chat = {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN, **proof(KEY)}
    assert set(_tries(c, svc, headers=chat)) == {403}
    assert set(_tries(c, svc, headers={
        **chat, client_auth.INTERNAL_ACTOR_HEADER: "user:victor"})) == {403}
    ok = {**H, **proof(KEY)}
    assert c.post("/admin/api/usage-guard/cause", json=POSTS["cause"],
                  headers=ok).json()["stops"][0]["state"] == "cause"
    r = c.post("/admin/api/usage-guard/override", json=POSTS["override"], headers=ok)
    assert r.json()["stops"] == [] and r.json()["log"][0]["actor"].startswith("the admin key '")
    assert KEY not in json.dumps(r.json())
    assert c.put("/admin/api/usage-guard", json={"daily_share_pct": 25},
                 headers=ok).status_code == 200
    assert c.put("/admin/api/usage-guard", json={"daily_share_pct": 30},
                 headers=H).status_code == 403               # good for that one request only


def test_only_an_admins_own_sign_in_lets_claude_go_on(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    _on(users_env, allow_http_login=True)
    svc.usage_guard._put("alarm:daily:m:claude", {})
    svc.usage_guard._start("daily:m:claude", "Claude (m): too fast", "d", "claude")
    assert set(_tries(c, svc)) == {401}
    assert set(_tries(c, svc, headers=H)) == {403}
    for kind in ({client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN},
                 {client_auth.INTERNAL_ADMIN_HEADER: client_auth.INTERNAL_ADMIN_TOKEN,
                  client_auth.INTERNAL_ACTOR_HEADER: "user:victor"}):
        assert set(_tries(c, svc, headers=kind)) == {403}    # the chat, and Full admin
    assert c.post("/auth/login", json={"key": KEY}).status_code == 200     # a key on the page
    assert set(_tries(c, svc, headers=_csrf(c))) == {403}
    c.cookies.clear()
    # no key makes itself an admin's sign-in meanwhile
    for body in ({"name": "mallory", "role": "admin", "password": "long enough 123"},
                 {"name": "victor", "password": "long enough 123"}):
        r = c.post("/admin/api/users", json=body, headers=H)
        assert r.status_code == 403 and "stopped" in r.text
    assert c.post("/admin/api/users/victor/delete", json={}, headers=H).status_code == 403
    r = c.post("/admin/api/config/users_auth", json={"enabled": False}, headers=H)
    assert r.status_code == 403 and "by the sign-in" in r.text
    assert set(_tries(c, svc, headers={**H, **proof(KEY)})) == {403}     # with users on: no proof
    assert _login(c).status_code == 200
    h = _csrf(c)
    v = c.get("/admin/api/usage-guard").json()
    assert v["may"] and v["stops"][0]["state"] == "stopped" and v["stops"][0]["confirm"] == CONFIRM
    assert c.post("/admin/api/usage-guard/cause", json=POSTS["cause"]).status_code == 403   # no token
    assert c.post("/admin/api/usage-guard/resume", json={}, headers=h).status_code == 409
    r = c.post("/admin/api/usage-guard/cause", json=POSTS["cause"], headers=h)
    assert r.status_code == 200 and r.json()["stops"][0]["state"] == "cause"
    assert c.post("/admin/api/usage-guard/override", json={"confirm": "ok"},
                  headers=h).status_code == 400
    r = c.post("/admin/api/usage-guard/override", json=POSTS["override"], headers=h)
    assert r.status_code == 200 and r.json()["stops"] == [] and r.json()["log"][0]["actor"] == "victor"


def test_the_control_center_and_the_chat_have_no_way(app, client):
    from foundry_router.chat_router_tools import FULL_ADMIN_KEEP, WRITE_DENY
    assert client.post("/control/api/usage/lift", json={}).status_code in (404, 405)
    for k in POSTS:
        path = f"/admin/api/usage-guard/{k}"
        assert FULL_ADMIN_KEEP.match(path) and any(rx.match(path) for rx, _ in WRITE_DENY)
    page = (Path(ug.__file__).parent / "ui/static/control.html").read_text(encoding="utf-8")
    assert "usage/lift" not in page and "/ui#Alerts%20%26%20digest" in page


# ------------------------------------------------------------------ limits in the configuration

def _conf(guard=None, meridian=None, *backends):
    return AppConfig.model_validate({
        "usage_guard": guard or {}, "meridian": meridian or {},
        "backend_pool": {"internal": {"backends": list(backends) or [
            {"name": "m", "type": "anthropic-compatible", "url": "http://192.0.2.7:3456",
             "usage_limit_pct": 80}]}}})


def _b(name="m", **kw):
    return {"name": name, "type": "anthropic-compatible", "url": "http://192.0.2.7:3456", **kw}


def test_every_setting_of_the_guard_has_a_loose_side():
    fields = {k: f for k, f in UsageGuardConfig.model_fields.items() if k != "when_stopped"}
    assert us._GUARD_UP | us._GUARD_DOWN | set(us.GPT_LIMITS) == set(fields)
    wait, on = _conf({"when_stopped": "wait"}), _conf()      # (its loose side is the default)
    assert us.loosens(wait, on) == "usage_guard.when_stopped" and us.loosens(on, wait) == ""
    assert us.stricter({"when_stopped": "wait"}, {"when_stopped": "next"})["when_stopped"] == "wait"
    for k, f in fields.items():
        v = f.default
        loose = 99 if k in us.GPT_LIMITS else False if v is True else v * 2 if k in us._GUARD_UP and k != "cache_share_pct" \
            else 90 if k == "cache_share_pct" else 10
        assert us.loosens(_conf(), _conf({k: loose})) == f"usage_guard.{k}", k
        assert us.loosens(_conf({k: loose}), _conf()) == "", k


@pytest.mark.parametrize("new, what", [
    (_conf(None, None, _b(usage_limit_pct=81)), "the cutoff of m"),
    (_conf(None, None, _b()), "the cutoff of m"),     # taken off: the default is higher
    (_conf(None, None, _b("other", usage_limit_pct=100)), "the cutoff of other"),
    (_conf(None, None, _b(type="anthropic-api", usage_limit_pct=95)), "the cutoff of m"),
    (_conf(None, {"usage_credits": "last_resort"}), "meridian.usage_credits"),
    (_conf(None, {"min_window_fraction": 0.0}), "meridian.min_window_fraction"),
    (_conf(None, None, _b(usage_limit_pct=60)), ""),
    (_conf(None, None, _b(usage_limit_pct=80), _b("two", usage_limit_pct=80)), "")])
def test_what_makes_a_claude_limit_looser(new, what):
    assert us.loosens(_conf(), new) == what


def test_no_way_of_saving_makes_a_limit_looser_without_a_sign_in(app, client, monkeypatch):
    from foundry_router import cutoffs
    svc = app.state.services

    def add(raw):
        raw["backend_pool"]["internal"]["backends"].append(_b("mer", usage_limit_pct=80))
    svc.config_store.save(add)
    before = json.dumps(svc.config_store.raw, sort_keys=True)
    r = client.post("/admin/api/config/cutoffs", json={"claude": 95})
    assert r.status_code == 403 and "protect the page first" in r.text
    assert r.json()["code"] == "protect_first"
    with pytest.raises(cutoffs.CutoffError):
        cutoffs.apply(svc, {"backends": {"mer": None}})
    for mutate in (lambda raw: raw.update(usage_guard={"enabled": False}),
                   lambda raw: raw.setdefault("meridian", {}).update(usage_credits="last_resort")):
        with pytest.raises(us.UsageLimitRefused):
            svc.config_store.save(mutate)
    assert json.dumps(svc.config_store.raw, sort_keys=True) == before
    assert client.post("/admin/api/config/cutoffs", json={"claude": 60}).status_code == 200   # lower
    monkeypatch.setattr(client_auth, "current", lambda: {
        "client_id": "user:victor", "user": "victor", "role": "admin", "via_cookie": True})
    cutoffs.apply(svc, {"claude": 90})
    assert svc.config_store.config.backend_pool.internal.backends[-1].usage_limit_pct == 90


def test_a_chats_tool_is_no_click_of_the_admin_who_confirmed_it(app, client, monkeypatch):
    svc = app.state.services
    svc.config_store.save(lambda raw: raw["backend_pool"]["internal"]["backends"].append(
        _b("mer", usage_limit_pct=80)))
    monkeypatch.setattr(client_auth, "current", lambda: {
        "client_id": "user:victor", "user": "victor", "role": "admin", "via_cookie": True})
    assert us.the_owner() == "victor"
    ctx = types.SimpleNamespace(thread_id="t", turn_id="u", actor="victor", scopes=["admin"],
                                projects=["*"], call_id="")
    r = asyncio.run(svc.chat._execute({"id": "c1", "tool": "set_cutoffs", "class": "cutoffs",
                                       "summary": "", "args": {"claude": 95}}, ctx, "1"))
    assert r["ok"] is False and "protect the page" in r["error"]
    assert svc.config_store.config.backend_pool.internal.backends[-1].usage_limit_pct == 80
    assert us.the_owner() == "victor"


def test_the_page_saves_every_setting_for_an_admin_and_has_its_control(app, client, monkeypatch):
    svc = app.state.services
    v = client.get("/admin/api/usage-guard").json()
    assert v["may"] is False and v["alarms"] == [] and v["stops"] == []
    monkeypatch.setattr(us, "the_owner", lambda: "victor")
    new = {"enabled": True, "local_fresh_tokens": 700000, "cache_window_minutes": 45, "cache_min_calls": 8,
           "cache_share_pct": 60, "cache_fresh_tokens": 900000, "pace_alarm": True,
           "daily_share_pct": 25, "runout_from_pct": 40, "gpt_daily_share_pct": 50, "gpt_runout_from_pct": 80, "again_after_pct": 2.5, "trial_calls": 5,
           "watch_minutes": 90, "watch_pct": 1.5, "watch_tokens": 50000, "reading_gap_minutes": 30,
           "when_stopped": "wait"}
    assert set(new) == set(UsageGuardConfig.model_fields)     # every setting can be saved
    r = client.put("/admin/api/usage-guard", json=new)
    assert r.status_code == 200 and r.json()["settings"] == new
    assert svc.config_store.config.usage_guard.model_dump() == new
    page = (Path(ug.__file__).parent / "ui/static/index.html").read_text(encoding="utf-8")
    for k in new:                                             # and has its control
        assert f'["{k}"' in page or f'box("{k}"' in page or f'data-ug="{k}"' in page, k
    for bad in ({"action": "alert"}, {"daily_share_pct": 0}, {"nope": 1}, []):
        assert client.put("/admin/api/usage-guard", json=bad).status_code == 400
    client.put("/admin/api/usage-guard", json=UsageGuardConfig().model_dump())
    assert "usage_guard" not in svc.config_store.raw


# ------------------------------------------------------------------ the cutoff, whatever the type

KINDS = [dict(type="anthropic-compatible"), dict(type="anthropic-api"),
         dict(type="openai-compatible", subscription=True, url="http://192.0.2.7:3456/v1")]


@pytest.mark.parametrize("kind", KINDS, ids=lambda k: k["type"])
def test_the_cutoff_holds_for_a_claude_backend_of_each_type(app, client, kind):
    from foundry_router import cutoffs
    from foundry_router.guardrails import RequestGuardState
    svc = app.state.services
    b = BackendConfig(**{"name": "mer", "url": "http://192.0.2.7:3456", "usage_limit_pct": 60,
                         **kind})
    svc.config_store.config.backend_pool.internal.backends.append(b)
    svc.pool.backends["mer"] = types.SimpleNamespace(config=b, models=[CLAUDE], healthy=True)
    asked = []

    async def snapshot(url, key=None, fresh=None):
        asked.append(url)
        return {"available": True, "buckets": [{"type": "seven_day", "used": .65}],
                "worst_used": .65, "fable_used": None, "note": ""}
    svc.meridian_usage.snapshot = snapshot
    [row] = [r for r in cutoffs.rows(svc) if r["name"] == "mer"]
    assert row["kind"] == "claude" and row["cutoff_pct"] == 60
    assert cutoffs.plan(svc, {"claude": 50})[0]["mer"] == 50
    q = client.get("/admin/api/quota").json()
    assert "mer" in [x["backend"] for x in q["backends"]]
    info = {"name": "mer", "type": b.type, "url": b.url, "usage_limit_pct": 60,
            "subscription": b.is_subscription, "flavor": b.effective_flavor}
    v = asyncio.run(svc.guardrails.check_paid_call(CLAUDE, info, {}, RequestGuardState(),
                                                   {"max_paid_calls_per_request": 9}))
    assert not v.allowed and "cutoff 60%" in v.reason
    assert set(asked) == {"http://192.0.2.7:3456"}


def test_a_claude_backend_without_figures_is_unguarded_and_gets_no_work(env):  # noqa: F811
    e = env()
    state = {"used": .30}

    async def snapshot(url, key=None, fresh=None):
        if state["used"] is None:
            return {"fetch_error": "HTTP 502", "buckets": []}
        return {"buckets": [{"type": "seven_day", "used": state["used"], "resets_at": None}]}
    e.svc.meridian_usage = types.SimpleNamespace(snapshot=snapshot)

    def read(minutes):
        e.now += minutes * 60
        asyncio.run(e.g.read_weekly())
        e.g.check()
        return e.g.holds_call(call())
    assert not read(0)
    state["used"] = None
    assert not read(30) and not read(30)                     # the last figure counts for an hour
    said = read(1)
    assert said.startswith("Claude is stopped: this backend's usage cannot be read")
    assert e.alerts() == ["claude: Claude without a usage guard"] and not e.g.stop()
    assert not e.g.holds_call(call(project="", task=""))     # a person's chat goes on
    e.g = ug.UsageGuard(e.svc, clock=lambda: e.now)          # a restart changes nothing
    assert read(1)
    state["used"] = .31
    assert not read(10) and e.alerts() == []                 # it needs no click: nothing was wrong


def test_a_backend_paid_by_the_token_has_no_plan_to_read(env):  # noqa: F811
    e = env(be(url="https://api.anthropic.com"))
    asyncio.run(e.g.read_weekly())
    e.g.check()
    assert not e.g.holds_call(call()) and e.alerts() == []
    stopped(e)
    assert e.g.holds_call(call())                            # a stop holds for it too


# ------------------------------------------------------------------ on trial

def test_new_settings_put_a_backend_on_trial_at_once(app):
    svc = app.state.services
    g = svc.usage_guard
    svc.config_store.save(lambda raw: raw["backend_pool"]["internal"]["backends"].append(_b("mer")))
    assert g._get("seen:mer")["trial"]["why"] == "a new backend"
    g._put("seen:mer", {k: v for k, v in g._get("seen:mer").items() if k != "trial"})
    svc.config_store.save(lambda raw: raw["backend_pool"]["internal"]["backends"][-1].update(
        priority=7))
    assert "trial" not in g._get("seen:mer")                 # nothing about the cache changed

    def other(raw):
        raw["backend_pool"]["internal"]["backends"][-1]["meridian_agent"] = "opencode"
    svc.config_store.save(other)
    assert g._get("seen:mer")["trial"]["why"] == "new settings"


def test_a_changed_route_puts_its_backend_on_trial_and_good_calls_end_it(env, monkeypatch):  # noqa: F811
    e = env()
    rows = [{"virtual_name": "P", "enabled": 1, "reasoning_effort": "low"}]
    e.svc.personas = types.SimpleNamespace(list=lambda: rows)
    monkeypatch.setattr("foundry_router.quota_gate.persona_routes",
                        lambda svc, p: [("claude", CLAUDE)])
    e.g.check()
    assert e.g.view()["trials"] == {}
    rows[0] = {**rows[0], "reasoning_effort": "high"}
    e.now += 60
    e.g.check()
    assert e.g.view()["trials"]["claude"]["why"] == "the route of P was changed"
    grow(e, 9, lambda before: before)
    assert not e.g.holds_call(call()) and e.g.view()["trials"] == {}
    rows[0] = {**rows[0], "reasoning_effort": "off"}
    e.g.check()
    grow(e, 5, lambda before: 25_743, conv="c2")
    assert e.g.holds_call(call()) and "on trial: the route of P" in e.g.stop()["detail"]


# ------------------------------------------------------------------ what the router finds out

def test_the_evidence_names_the_cause(env):  # noqa: F811
    e = env()
    logs = json.dumps([{"message": "lineage=new diverged=independent-request:headerless-tool-result"
                        }] * 3 + [{"message": "lineage=continuation"}])

    def handler(req):
        assert req.url.path == "/telemetry/logs"
        return httpx.Response(200, text=logs)
    e.svc.meridian_usage = types.SimpleNamespace(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    e.db.execute("INSERT INTO config_versions (ts, source, sections, yaml) VALUES (?,?,?,?)",
                 (ug._iso(NOW - 3600), "save", '["backend_pool"]', ""))
    e.db.execute("INSERT INTO config_versions (ts, source, sections, yaml) VALUES (?,?,?,?)",
                 (ug._iso(NOW - 3 * DAY), "save", '["alerts"]', ""))
    grow(e, 9, lambda before: 25_743)
    e.db.execute("UPDATE perf_samples SET persona='My-Chat', client_id='desk'")
    e.g.check()
    asyncio.run(e.g.tick())
    ev = e.g.stop()["evidence"]
    assert ev["backend"]["type"] == "anthropic-api" and ev["backend"]["address"] == "not Anthropic's own"
    assert ev["cache"]["again"] == 8 and 20 < ev["cache"]["cached_pct"] < 30
    assert ev["users"][0]["sessions"] == 1 and ev["users"][0]["own"] and ev["users"][0]["persona"] == "My-Chat"
    assert [c["what"] for c in ev["changes"]] == ["backend_pool"]
    assert ev["meridian"]["reasons"] == {
        "new (independent-request:headerless-tool-result)": 3, "continuation": 1}
    assert "My-Chat (100%)" in e.g.stop()["detail"]          # his own chat is named in the alert


def test_a_stopped_call_reaches_no_other_model_and_no_backend_is_blamed(ledgered, client, monkeypatch):  # noqa: F811
    svc = ledgered
    waits(svc, monkeypatch)
    svc.pool.backends["cliproxy"].models.append(CLAUDE)
    other = next(m for m in svc.pool.backends["cliproxy"].models if m != CLAUDE)
    svc.personas.upsert("Claude-First", execution_mode="direct", routing="strict",
                        model_allowlist=[CLAUDE, other], pinned_models=[])
    sprint(svc, client, "ses_G")
    svc.usage_guard._start("cache:cliproxy", "read again", "d", "claude")
    n = len(HITS)
    r = _kilo_chat(client, "Claude-First", "ses_G")
    err = r.json()["error"]
    assert r.status_code == 429 and err["code"] == "usage_hold" and len(HITS) == n
    assert err["message"].startswith("Claude is stopped: conversations are read again")
    st = svc.pool.backends["cliproxy"]
    assert st.healthy and not getattr(st, "failing_live", False)


# ------------------------------------------------------------------ one stop per provider

def test_whose_model_it_is():
    for m in ("claude-opus-5-6", "anthropic/claude-sonnet-5-6", "claude-haiku-5-5"):
        assert us.provider(m) == "claude", m
    for m in (GPT, "openai/gpt-5", "chatgpt-latest", "codex-mini", "o3", "o4-mini"):
        assert us.provider(m) == "gpt", m
    for m in ("gpt-oss-120b", "openai/gpt-oss-20b", "gemini-3-pro", "qwen3.6-27b", "olmo-3", "", None):
        assert us.provider(m) == "", m
    assert [us.account_provider(a) for a in ("m:claude", "c:codex#1a", "c:gemini#1a")] == [
        "claude", "gpt", ""]


def cli(**kw):
    return BackendConfig(name="cli", type="openai-compatible", url="http://192.0.2.8:8317",
                         flavor="cliproxyapi", **kw)


def test_a_stop_of_one_leaves_the_other_open(env):  # noqa: F811
    e = env(be(), cli(), BackendConfig(name="paid", type="openai-compatible",
                                       url="https://api.example.com", flavor="openai"))
    e.g._keep("cli:codex#1a", NOW - 3600, 5.0, NOW + DAY)
    e.g._keep("cli:codex#1a", NOW, 40.0, NOW + DAY)
    e.g._keep("cli:gemini#1a", NOW - 3600, 5.0, NOW + DAY)
    e.g._keep("cli:gemini#1a", NOW, 40.0, NOW + DAY)         # another one is told, never stopped
    e.g.check()
    assert e.g.stop("gpt")["kind"] == "daily" and not e.g.stop("claude")
    assert "gemini (cli): 35% of the week used within a day" in e.alerts()
    said = e.g.holds_call(call(GPT, backend="cli"))
    assert said.startswith("ChatGPT is stopped: ") and "lets ChatGPT go on" in said
    assert e.g.holds_call(call(GPT, backend="paid"))         # on every backend, the paid API too
    assert not e.g.holds_call(call()) and not e.g.holds_call(call("gemini-3-pro", backend="cli"))
    stopped(e)                                               # now Claude too
    assert e.g.holds_call(call()) and len(e.g.stops()) == 2
    assert "Claude is stopped" in e.g.hold()["reason"] and "ChatGPT is stopped" in e.g.hold()["reason"]
    with pytest.raises(us.StopError):
        e.g.override("victor", CONFIRM, "gpt")               # the other one's sentence
    v = e.g.override("victor", us.confirm_text("gpt"), "gpt")
    assert [s["provider"] for s in v["stops"]] == ["claude"] and list(v["allow"]) == ["gpt"]
    assert not e.g.holds_call(call(GPT, backend="cli")) and e.g.holds_call(call())
    with pytest.raises(us.StopError, match="provider must be"):
        e.g.override("victor", CONFIRM, "qwen")


def test_a_backend_that_serves_both_is_judged_by_provider(env):  # noqa: F811
    e = env(cli())
    grow(e, 9, lambda before: before, backend="cli", conv="a")
    grow(e, 9, lambda before: 25_743, backend="cli", model=GPT, conv="b", after=1)
    e.g.check()
    assert [a["id"] for a in e.g.alarms()] == ["cache:cli|gpt"]
    assert e.g.stop("gpt")["backend"] == "cli" and not e.g.stop("claude")
    asyncio.run(e.g.collect_all())
    assert e.g.stop("gpt")["evidence"]["cache"]["calls"] == 8


def test_a_chatgpt_sprint_is_stopped_and_its_call_goes_to_no_other_model(ledgered, client, monkeypatch):  # noqa: F811
    svc = ledgered
    waits(svc, monkeypatch)
    st = svc.pool.backends["cliproxy"]
    other = next(m for m in st.models if us.provider(m) == "gpt")
    st.models.append(CLAUDE)
    for name, extra in (("Gpt-Strict", dict(routing="strict", model_allowlist=[other, CLAUDE])),
                        ("Gpt-Pinned", dict(model_allowlist=[], pinned_models=[other],
                                            prefer_paid=1))):
        svc.personas.upsert(name, execution_mode="direct", **{"pinned_models": [], **extra})
    sprint(svc, client, "ses_G")
    svc.usage_guard._start("daily:cliproxy:codex#1a", "ChatGPT: too fast", "d", "gpt")
    n = len(HITS)
    for persona in ("Gpt-Strict", "Gpt-Pinned"):
        r = _kilo_chat(client, persona, "ses_G")
        assert r.status_code == 429 and r.json()["error"]["code"] == "usage_hold", persona
        assert r.json()["error"]["message"].startswith("ChatGPT is stopped: "), persona
    assert len(HITS) == n
    r = _kilo_chat(client, "Gpt-Strict", "ses_mine")         # a person's own chat
    assert r.status_code == 200


def test_the_check_of_chatgpt_forgives_one_miss(env):  # noqa: F811
    e = env(cli())
    st = e.svc.pool.backends["cli"]
    st.models = [GPT, CLAUDE]

    class One(Pool):
        def __init__(self, misses):
            super().__init__(lambda b: b, served="cli")
            self.misses = misses

        async def chat(self, model, messages, **kw):
            assert model == GPT and request_context.backend_pin() == "cli"
            before = self.asked[-1] if self.asked else 0
            self.asked.append(sum(len(json.dumps(m)) for m in messages) // 4)
            hit = 0 if len(self.asked) in self.misses else before
            return ChatResult(content="ok", prompt_tokens=self.asked[-1], cached_tokens=hit), "cli"
    e.g._start("daily:cli:codex#1a", "ChatGPT: too fast", "d", "gpt")
    e.g.set_cause("victor", "six sprints at once", "two of them", "gpt")
    for misses, ok in (((2,), True), ((2, 3), False)):
        e.svc.pool = types.SimpleNamespace(backends={"cli": st}, chat=One(misses).chat)
        assert asyncio.run(e.g.run_check("victor", "gpt"))["check"]["ok"] is ok
    assert "cannot" in e.g.stop("gpt")["check"]["why"]       # it never named cached tokens


def test_a_chatgpt_plan_without_figures_is_unguarded_too(env):  # noqa: F811
    e = env(cli())
    e.svc.pool.backends["cli"].models = [GPT]
    e.svc.cliproxy_usage = types.SimpleNamespace(configured=lambda i: False)
    asyncio.run(e.g.read_weekly())
    e.g.check()
    assert e.alerts() == ["cli: ChatGPT without a usage guard"]      # and none about Claude
    [r] = e.g.view()["readings"]
    assert r["provider"] == "gpt" and r["unguarded"] == "it has no management key"
    assert e.g.holds_call(call(GPT, backend="cli")) and e.g.hold_any()["hold"]
    assert not e.g.holds_call(call(GPT, backend="cli", project="", task=""))


# ------------------------------------------------------------------ what stays

def test_the_evidence_of_a_stop_that_is_over_stays_readable(env):  # noqa: F811
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check()
    asyncio.run(e.g.collect_all())
    checks(e, Pool(lambda before: before))
    e.g.set_cause("victor", "the backend named no conversation", "another kind of backend")
    asyncio.run(e.g.run_check("victor"))
    [p] = e.g.resume("victor")["past"]
    assert p["how"] == "resumed" and p["by"] == "victor" and p["ended"] == e.now
    assert p["evidence"]["cache"]["again"] == 8 and p["check"]["ok"]
    assert p["cause"]["text"] == "the backend named no conversation"
    e.g._drop("allow:claude")
    for _ in range(3):
        stopped(e, "daily")
        e.g.override("victor", CONFIRM)
        e.g._put("alarm:daily:claude:claude", {})
        e.g._drop("allow:claude")
    assert [x["how"] for x in e.g.past()] == ["override"] * 3 + ["resumed"]


def test_an_override_holds_its_share_when_the_alarm_is_over(env):  # noqa: F811
    e = env()

    def read(used, hours=.2):
        e.now += hours * 3600
        e.g._keep("claude:claude", e.now, used, NOW + 5 * DAY)
        e.g.check()
        return e.g.hold()["hold"]
    read(5.0)
    stopped(e)
    e.g.override("victor", CONFIRM)
    e.g._end("cache:claude", "over", "good calls")
    assert not read(9.0) and read(10.0)                      # 5% more, with no alarm on
    assert e.g.stop()["kind"] == "watch"
    e.g.override("victor", CONFIRM)
    assert not read(11.0, 25)                                # a day later the normal limits hold
    assert e.g._get("allow:claude") == {}


def test_the_command_on_the_routers_machine(env, monkeypatch, capsys):  # noqa: F811
    from foundry_router import usage_go_on as go
    e, said = env(), []
    assert go.run(e.g, say=said.append) == 0 and said == ["Nothing is stopped."]
    stopped(e)
    assert go.run(e.g, ask=lambda q: "", say=said.append) == 0 and e.g.stop()
    answers = iter(["the backend named no conversation", "yes"])
    assert go.run(e.g, ask=lambda q: next(answers), say=said.append) == 1 and e.g.stop()
    answers = iter(["the backend named no conversation", CONFIRM])
    assert go.run(e.g, "claude", ask=lambda q: next(answers), say=said.append) == 0
    assert not e.g.stop() and e.g.log()[0]["actor"] == go.ACTOR and e.g.past()[0]["by"] == go.ACTOR
    assert go.main([]) == 2                                  # nobody at a terminal
    assert "terminal" in capsys.readouterr().err
    page = (Path(ug.__file__).parent / "ui/static/index.html").read_text(encoding="utf-8")
    assert "u.command" in page and "foundry_router.usage_go_on" in us.COMMAND


def test_the_command_opens_the_routers_own_files(tmp_path):
    from foundry_router import usage_go_on as go
    from foundry_router.db import Database
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    Database(tmp_path / "foundry.sqlite")
    g = go._guard(tmp_path / "foundry.sqlite", tmp_path / "config.yaml")
    g._start("daily:m:claude", "too fast", "d", "claude")
    answers = iter(["five sprints at the same time", "two sprints from now on", CONFIRM])
    assert go.run(g, ask=lambda q: next(answers), say=lambda t: None) == 0
    assert not go._guard(tmp_path / "foundry.sqlite", tmp_path / "config.yaml").stop()


# ------------------------------------------------------------------ what a key could still loosen

@pytest.mark.parametrize("change, what", [
    (dict(type="openai-compatible", flavor="vllm"), "the kind of m"),
    (dict(type="openai-compatible", flavor="openai"), "the kind of m"),
    (dict(name="twin", type="openai-compatible", flavor="llamacpp",
          url="http://192.0.2.7:3456/v1"), "the kind of twin"),
    (dict(name="other", type="openai-compatible", flavor="llamacpp",
          url="http://192.0.2.99:8080"), "")])
def test_a_backend_cannot_be_renamed_out_of_its_guard(change, what):
    new = {**_b(usage_limit_pct=80), **change}
    both = [new] if new["name"] == "m" else [_b(usage_limit_pct=80), new]
    assert us.loosens(_conf(), _conf(None, None, *both)) == what


def test_a_cutoff_is_remembered_when_its_backend_is_taken_out(app, client, monkeypatch):
    svc = app.state.services
    backs = lambda raw: raw["backend_pool"]["internal"]["backends"]     # noqa: E731
    svc.config_store.save(lambda raw: backs(raw).append(_b("mer", usage_limit_pct=70)))
    svc.config_store.save(lambda raw: backs(raw).pop())
    with pytest.raises(us.UsageLimitRefused):
        svc.config_store.save(lambda raw: backs(raw).append(_b("mer", usage_limit_pct=100)))
    svc.config_store.save(lambda raw: backs(raw).append(_b("mer", usage_limit_pct=70)))
    monkeypatch.setattr(us, "the_owner", lambda: "victor")
    svc.config_store.save(lambda raw: backs(raw)[-1].update(usage_limit_pct=90))
    assert svc.usage_guard.owner_cutoff("mer") == 90


def test_a_restore_ends_no_stop(tmp_path):
    from foundry_router.db import Database
    old, now = Database(tmp_path / "old.sqlite"), Database(tmp_path / "now.sqlite")
    for db in (old, now):
        db.execute("CREATE TABLE ug_state (key TEXT PRIMARY KEY, value TEXT)")
    old.execute("INSERT INTO ug_state VALUES ('allow:claude','{\"how\": \"override\"}')")
    old.execute("INSERT INTO ug_state VALUES ('noted','{}')")
    now.execute("INSERT INTO ug_state VALUES ('stop:claude','{\"state\": \"stopped\"}')")
    kept = us.read_kept(tmp_path / "now.sqlite")
    us.put_back(old, kept)
    assert {r["key"] for r in old.query("SELECT key FROM ug_state")} == {"noted", "stop:claude"}
    assert us.read_kept(tmp_path / "none.sqlite") == []


def test_one_broken_step_keeps_no_other_from_stopping(env, monkeypatch):  # noqa: F811
    e = env()
    monkeypatch.setattr(e.g, "note_settings", lambda: 1 / 0)
    monkeypatch.setattr(e.g, "_through", lambda *a: 1 / 0)
    grow(e, 9, lambda before: 25_743)
    for _ in range(3):
        e.g.check()
    assert e.g.stop()["kind"] == "cache"
    assert "A usage safeguard does not work" in e.alerts()
    monkeypatch.setattr(e.g, "note_settings", lambda: None)
    e.g.check()
    assert "A usage safeguard does not work" not in e.alerts()


def test_an_eval_run_and_a_coordinators_other_key_run_by_themselves(env, monkeypatch):  # noqa: F811
    e = env()
    stopped(e)
    own = call(project="", task="")
    assert not e.g.holds_call(own)
    tok = us.UNATTENDED.set(True)
    try:
        assert e.g.holds_call(own)
    finally:
        us.UNATTENDED.reset(tok)
    reg = types.SimpleNamespace(lookup=lambda sid: {"project_id": "g"} if sid == "ses_P" else None,
                                binds=lambda c: c == "boss")
    monkeypatch.setattr("foundry_router.orchestration.get_registry", lambda: reg)
    monkeypatch.setattr(client_auth, "current", lambda: {"client_id": "boss", "scopes": ["admin"]})
    assert e.g.holds_call(own)
    monkeypatch.setattr(client_auth, "current", lambda: {"client_id": "desk", "scopes": []})
    assert not e.g.holds_call(own)
    for heads in ({"x-parent-session-id": "ses_P"}, {"x-session-id": "user:ann:ses_P"}):
        monkeypatch.setattr(request_context, "client_headers", lambda h=heads: h)
        assert e.g.holds_call(own), heads


# ------------------------------------------------------------------ more ways round it

def test_a_plan_behind_a_backend_that_is_set_up_as_free_is_held_all_the_same(env):  # noqa: F811
    free = BackendConfig(name="local", type="openai-compatible", flavor="vllm",
                         url="http://meridian.example.com:3456/v1")
    e = env(be(), free)
    st = e.svc.pool.backends["local"]
    st.models = ["qwen3.6-27b", "claude-distill-8b", "gpt-neox-20b", "gpt-oss-120b"]
    ask = lambda m: e.g.holds_call(call(m, backend="local", paid=False))    # noqa: E731
    assert not any(ask(m) for m in st.models) and not e.g.unguarded("local")
    stopped(e)
    assert not any(ask(m) for m in st.models)                # models of their own names go on
    e.g.override("victor", CONFIRM)
    st.models.append(CLAUDE)
    assert "how they are paid" in e.g.unguarded("local") and ask(CLAUDE)
    e.g.check()
    assert "local: Claude without a usage guard" in e.alerts()
    e.g._drop("allow:claude")
    e.g._put("alarm:cache:claude", {})
    stopped(e)
    assert ask(CLAUDE).startswith("Claude is stopped: conversations")


@pytest.mark.parametrize("old, new, what", [
    ({}, {"backend_pool": {"mode": "litellm", "litellm": {"url": "http://192.0.2.7:3456"}}},
     "backend_pool.mode"),
    ({"users_auth": {"enabled": True}}, {}, "the sign-in of users"),
    ({}, {"users_auth": {"enabled": True}}, "")])
def test_a_whole_configuration_brings_nothing_looser_in(old, new, what):
    def conf(more):
        raw = _conf().model_dump()
        for k, v in more.items():
            raw[k] = {**raw[k], **v}
        return AppConfig.model_validate(raw)
    assert us.loosens(conf(old), conf(new)) == what


def test_an_import_switches_no_sign_in_off_for_a_key(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    _admin(users_env)
    _on(users_env, allow_http_login=True)
    r = c.post("/admin/api/config/users_auth", json={"enabled": False}, headers=H)
    assert r.status_code == 403                              # also while nothing is stopped
    with pytest.raises(us.UsageLimitRefused):
        svc.config_store.save(lambda raw: raw["users_auth"].update(enabled=False))
    assert svc.config_store.config.users_auth.enabled


def test_a_coordinators_key_is_no_proof(users_env, monkeypatch):  # noqa: F811
    svc = users_env["svc"]
    cfg = svc.config_store.config
    cfg.client_auth.protect_admin = True
    cfg.clients.append(ClientConfig(name="boss", key="boss-key-1234567890",
                                    scopes=["orchestration", "admin"]))
    assert us.owner_proof(cfg, proof("boss-key-1234567890")) == {"owner_proof_wrong": True}
    assert "owner_proof" in us.owner_proof(cfg, proof(KEY))
    monkeypatch.setattr("foundry_router.orchestration.get_registry",
                        lambda: types.SimpleNamespace(binds=lambda c: True))
    assert us.owner_proof(cfg, proof(KEY)) == {"owner_proof_wrong": True}


def test_protecting_the_page_during_a_stop_is_told(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(
        protect_admin=False))
    svc.usage_guard._start("daily:m:claude", "Claude (m): too fast", "d", "claude")
    r = c.post("/admin/api/setup/client_auth", json={"protect_admin": True}, headers=H)
    assert r.status_code == 200, r.text
    assert "The page was protected while Claude or ChatGPT is stopped" in [
        a["title"] for a in svc.control.alerts(None, "open", 50)]


def test_a_backup_is_restored_by_the_owner_only_when_there_is_a_plan(app, client):
    svc = app.state.services
    assert client.post("/admin/api/backup/restore", json={}).status_code != 403
    svc.pool.backends["mer"] = types.SimpleNamespace(config=BackendConfig(**_b("mer")), models=[],
                                                     healthy=True)
    r = client.post("/admin/api/backup/restore", json={})
    assert r.status_code == 403 and r.json()["code"] == "protect_first"


def test_no_helper_and_no_second_model_answers_for_a_stopped_one(app, monkeypatch):
    from foundry_router import frontier_assist
    from foundry_router.guardrails import Verdict
    svc, asked = app.state.services, []
    waits(svc, monkeypatch)

    async def check(m, *a, **kw):
        asked.append(m)
        return Verdict(False, us.held("a reason"), 120, code="usage_hold") if m == CLAUDE \
            else Verdict(True)

    async def chat(*a, **kw):
        pytest.fail("another model was asked")
    monkeypatch.setattr(svc.guardrails, "check_paid_call", check)
    monkeypatch.setattr(svc.agent.guardrails, "check_paid_call", check)
    monkeypatch.setattr(svc.pool, "chat", chat)
    monkeypatch.setattr(svc.pool, "available_models", lambda: [CLAUDE, GPT])
    monkeypatch.setattr(svc.pool, "backend_info", lambda m: {"name": "x", "type": "openai-compatible"})
    got, why = asyncio.run(frontier_assist.call_frontier(
        svc, {"frontier_models": [CLAUDE, GPT]}, {}, "c", "s", "u"))
    assert got is None and "Claude is stopped" in why and asked == [CLAUDE]
    asked.clear()
    ctx = types.SimpleNamespace(guard=None, messages=[], persona={}, logger=types.SimpleNamespace(
        record_guardrail=lambda *a: None))
    m, skipped = asyncio.run(svc.agent._helper_model(ctx, {"models": [CLAUDE, GPT]}, "w", {}))
    assert m is None and asked == [CLAUDE] and "Claude is stopped" in skipped[-1]
    asked.clear()
    monkeypatch.setattr(svc.agent.model_registry, "ranked_for_category",
                        lambda *a, **kw: [{"id": CLAUDE}, {"id": GPT}])
    w, held, _ = asyncio.run(svc.agent._select_tool_worker(ctx, {}, {}))
    assert w is None and held["held"].startswith("Claude is stopped") and asked == [CLAUDE]


def test_a_single_eval_run_is_automated(app, monkeypatch):
    h, seen = app.state.services.evals, []

    async def run(*a, **kw):
        seen.append(us.UNATTENDED.get())
    monkeypatch.setattr(h, "run", run)

    async def go():
        await h.start(next(iter(app.state.services.personas.list()))["virtual_name"])
        return us.UNATTENDED.get()
    assert asyncio.run(go()) is False and seen == [True]


# ------------------------------------------------------------------ ordinary use

def test_an_override_on_trial_raises_no_alert_per_call(env):  # noqa: F811
    e = env(trial=True)
    grow(e, 9, lambda before: 25_743)
    assert e.g.holds_call(call()) and e.g.stop()
    e.g.override("victor", CONFIRM)
    n = e.db.query_one("SELECT COUNT(*) AS n FROM ug_log")["n"]
    grow(e, 2, lambda before: 25_743, conv="c2")
    for _ in range(6):
        e.g.holds_call(call())
        e.call(94_000, 25_743, conv="c2")
    assert len([t for t in e.alerts() if "read again" in t]) <= 1
    assert e.db.query_one("SELECT COUNT(*) AS n FROM ug_log")["n"] <= n + 1


def test_a_cache_problem_paid_by_the_token_stops_again_after_an_override(env):  # noqa: F811
    e = env(be(name="paid", url="https://api.anthropic.com"), be(name="mer", type="anthropic-compatible"))
    e.g._keep("mer:claude", NOW, 10.0, NOW + 5 * DAY)
    grow(e, 9, lambda before: 25_743, backend="paid")
    e.g.check()
    assert e.g.stop()["backend"] == "paid"
    e.g.override("victor", CONFIRM)
    grow(e, 9, lambda before: 25_743, backend="paid", conv="c2")
    e.g._keep("mer:claude", e.now, 10.0, NOW + 5 * DAY)
    e.g.check()
    assert e.g.stop()["kind"] == "cache" and "as much history" in e.g.stop()["detail"]


def test_plans_nobody_can_read_and_keys_that_are_no_plan(env):  # noqa: F811
    sub = dict(type="openai-compatible", url="http://192.0.2.5:9000/v1", subscription=True)
    e = env(BackendConfig(name="plus", **sub), BackendConfig(name="capped", call_budget_daily=200,
                                                             **sub), cli(management_key="k"))
    for s in e.svc.pool.backends.values():
        s.models = [GPT]
    e.svc.pool.backends["cli"].models = [GPT, CLAUDE]
    state = {"ok": True, "accounts": [{"provider": "codex", "label": "a", "disabled": False,
                                       "windows": [{"kind": "weekly", "used": 9.0,
                                                    "resets_in_s": 9e5, "scope": None}]}]}

    async def snap(info):
        return state
    e.svc.cliproxy_usage = types.SimpleNamespace(configured=lambda i: True, snapshot=snap)
    asyncio.run(e.g.read_weekly())
    assert "call budget" in e.g.unguarded("plus", "gpt") and not e.g.unguarded("capped", "gpt")
    assert not e.g.unguarded("cli", "gpt") and not e.g.unguarded("cli", "claude")   # by API key
    state.update(ok=False, error="HTTP 502", accounts=[])
    e.now += 2 * 3600
    asyncio.run(e.g.read_weekly())
    assert e.g.unguarded("cli", "gpt") == "HTTP 502"


def test_a_backend_that_starts_later_is_asked_again_within_a_minute(env):  # noqa: F811
    e, up = env(be(type="anthropic-compatible")), [False]

    async def snap(url, key=None, fresh=None):
        return {"buckets": [{"type": "seven_day", "used": .1, "resets_at": None}]} if up[0] \
            else {"fetch_error": "down", "buckets": []}
    e.svc.meridian_usage = types.SimpleNamespace(snapshot=snap)
    asyncio.run(e.g.tick())
    assert e.g.unguarded("claude")
    up[0] = True
    e.now += 61
    asyncio.run(e.g.tick())
    assert not e.g.unguarded("claude")


def test_the_backends_page_can_ask_for_the_key(users_env):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    svc.config_store.save(lambda raw: raw.setdefault("backend_pool", {}).setdefault(
        "internal", {}).setdefault("backends", []).append(_b("mer", usage_limit_pct=70)))
    svc.config_store.config.client_auth.protect_admin = True
    backs = [b.model_dump() for b in svc.config_store.config.backend_pool.internal.backends]
    backs[-1]["usage_limit_pct"] = 95
    r = c.post("/admin/api/config/backends", json=backs, headers=H)
    assert r.status_code == 403 and r.json()["code"] == "admin_key_needed", r.text
    # and so can every other page with a limit on it
    for path, body in (("meridian", {"usage_credits": "last_resort"}),
                       ("pool_mode", {"mode": "litellm", "url": "http://192.0.2.7:3456"})):
        r = c.post("/admin/api/config/" + path, json=body, headers=H)
        assert r.status_code == 403 and r.json()["code"] == "admin_key_needed", (path, r.text)
    bundle = {"config": {**svc.config_store.raw, "usage_guard": {"enabled": False}}}
    r = c.post("/admin/api/import", json={"bundle": bundle, "sections": ["config"]}, headers=H)
    assert svc.config_store.config.usage_guard.enabled, r.text


def test_a_resume_does_not_say_that_it_stays_stopped(env):  # noqa: F811
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check()
    checks(e, Pool(lambda before: before))
    e.g.set_cause("victor", "the backend named no conversation")
    asyncio.run(e.g.run_check("victor"))
    e.g.resume("victor")
    said = [a for a in e.cc.alerts(None, "", 50) if "checked and let go on" in a["title"]]
    assert not any("stays stopped" in json.dumps(a) for a in said)


# ------------------------------------------------------------------ servers of no known kind

def test_whose_own_model_it_is_and_how_it_is_paid():
    b = lambda url="http://192.0.2.9:8000/v1", flavor="openai", **kw: BackendConfig(    # noqa: E731
        name="x", type="openai-compatible", flavor=flavor, url=url, **kw)
    for m in ("gpt-2", "gpt-4all-j", "codex-7b", "o1-distill", "qwen3.6-27b", "gpt-4-x-alpaca", "o1-open", "opus-mt-en-de", "gpt-oss-120b",
              "claude-3.7-sonnet-reasoning-gemma3-12b"):
        assert not us.disguised(m, b(flavor="vllm")), m
    for m in (CLAUDE, "sonnet", "opus", "claude-mythos-5", "anthropic.claude-sonnet-5-6",
              "us.anthropic.claude-opus-5-6", "claude-3-7-sonnet"):
        assert us.disguised(m, b(flavor="vllm")) == us.disguised(m, b()) == "claude", m
    for m in (GPT, "gpt-4o", "o3-mini", "codex-mini"):
        assert us.disguised(m, b()) == "gpt", m
    for url in ("https://openrouter.ai/api/v1", "https://api.openai.com/v1",
                "https://api.anthropic.com/v1", "https://a.openai.azure.com/v1",
                "https://a.services.ai.azure.com/v1", "https://ai-gateway.vercel.sh/v1",
                "https://models.github.ai/inference"):
        assert not us.disguised(CLAUDE, b(url)) and not us.disguised(GPT, b(url)), url
    assert us.disguised(CLAUDE, b("https://api.openai.com.example.com/v1")) == "claude"
    assert not us.disguised("gpt-4o", b(flavor="vllm", no_plan=True))


def test_a_server_of_no_known_kind_waits_for_the_owners_word(env):  # noqa: F811
    e = env(BackendConfig(name="gw", type="openai-compatible", flavor="openai",
                          url="http://192.0.2.9:4000/v1"))
    s = e.svc.pool.backends["gw"]
    s.models = [CLAUDE]
    assert "no subscription behind it" in e.g.unguarded("gw")
    assert e.g.holds_call(call(backend="gw"))
    s.config.no_plan = True
    assert not e.g.unguarded("gw") and not e.g.holds_call(call(backend="gw"))
    stopped(e)
    assert e.g.holds_call(call(backend="gw"))                # a stop is for every way to Claude


def test_only_the_owner_says_that_no_subscription_is_behind_it():
    def conf(mode="internal", *backs):
        raw = _conf().model_dump()
        raw["backend_pool"]["mode"] = mode
        raw["backend_pool"]["internal"]["backends"] = list(backs)
        return AppConfig.model_validate(raw)
    gw = dict(name="gw", type="openai-compatible", flavor="openai", url="http://192.0.2.9:4000/v1")
    ok = {**gw, "no_plan": True}
    assert "no subscription" in us.loosens(conf("internal", gw), conf("internal", ok))
    assert "no subscription" in us.loosens(conf(), conf("internal", ok))
    assert us.loosens(conf("internal", ok), conf("internal", ok)) == ""
    assert "no subscription" in us.loosens(conf("internal", ok), conf(
        "internal", {**ok, "url": "http://192.0.2.7:3456/v1"}))
    # another pool once the plan's backend is gone
    assert us.loosens(conf(), conf("litellm"), {"mer": 85}) == "backend_pool.mode"
    sub = {**gw, "subscription": True, "call_budget_daily": 40}
    for more in ({"call_budget_daily": 100_000}, {"call_budget_daily": None}):
        assert "call budget" in us.loosens(conf("internal", sub), conf("internal", {**sub, **more}))
    assert us.loosens(conf("internal", sub), conf("internal", {**sub, "call_budget_daily": 30})) == ""
    assert us.loosens(conf("internal", sub), conf("internal", {**sub, "call_budget_5h": 9})) == ""
    assert us.loosens(conf("internal", sub), conf()) == ""
    assert "call budget" in us.loosens(conf(), conf("internal", sub))     # and added again


def test_a_second_backend_before_the_same_chatgpt_proxy_has_its_figures(env):  # noqa: F811
    e = env(cli(management_key="k"), BackendConfig(
        name="cp2", type="openai-compatible", subscription=True,
        url=cli().url))
    for s in e.svc.pool.backends.values():
        s.models = [GPT]
    e.g._tried = True
    e.g._keep_reading("cli", "gpt", e.now, 9.0, "")
    assert not e.g.unguarded("cp2", "gpt")


def test_a_key_behind_the_proxy_is_no_plan_through_a_short_gap(env):  # noqa: F811
    e = env(cli(management_key="k"))
    e.svc.pool.backends["cli"].models = [GPT]
    state = {"ok": True, "accounts": [{"provider": "codex", "label": "old", "disabled": True}]}

    async def snap(info):
        return state
    e.svc.cliproxy_usage = types.SimpleNamespace(configured=lambda i: True, snapshot=snap)
    asyncio.run(e.g.read_weekly())
    assert not e.g.unguarded("cli", "gpt")
    state.update(ok=False, error="HTTP 502", accounts=[])
    e.now += 600
    asyncio.run(e.g.read_weekly())
    assert not e.g.unguarded("cli", "gpt")
    e.now += 3600
    asyncio.run(e.g.read_weekly())
    assert e.g.unguarded("cli", "gpt") == "HTTP 502"


@pytest.mark.parametrize("who, held_back", [
    ({"client_id": "boss", "scopes": ["orchestration", "admin"]}, True),
    ({"client_id": "chat", "scopes": ["admin"], "full_admin_chat": True}, True),
    ({"client_id": "me", "scopes": ["admin"]}, False), ({}, False)])
def test_a_program_makes_no_key_that_passes_as_the_owner(monkeypatch, who, held_back):
    from foundry_router import client_auth
    monkeypatch.setattr(client_auth, "current", lambda: who)
    monkeypatch.setattr("foundry_router.orchestration.get_registry", lambda: None)
    old = _conf()
    old.client_auth.protect_admin = True
    old.clients = [ClientConfig(name="boss", key="k1", scopes=["orchestration", "admin"]),
                   ClientConfig(name="me", key="k2", scopes=["admin"])]
    for change in (lambda c: c.clients.append(ClientConfig(name="n", key="k3", scopes=["admin"])),
                   lambda c: setattr(c.clients[1], "key", "k4"),
                   lambda c: setattr(c.clients[0], "scopes", ["admin"]),
                   lambda c: setattr(c.users_auth, "enabled", True),
                   lambda c: setattr(c.client_auth, "protect_admin", False)):
        new = old.model_copy(deep=True)
        change(new)
        if held_back:
            with pytest.raises(us.UsageLimitRefused, match="--new-key"):
                us.guard_save(old, new)
            us.guard_save(old, new, keys_open=True)          # the command on the machine
        else:
            us.guard_save(old, new)
    new = old.model_copy(deep=True)
    new.clients.append(ClientConfig(name="tool", key="k5", scopes=["inference"]))
    us.guard_save(old, new)                                  # any other key as before


def test_the_list_after_a_failure_ends_at_a_stopped_model(app, monkeypatch):
    from foundry_router.facade import ollama_api as oa
    from foundry_router.guardrails import Verdict
    svc = app.state.services
    waits(svc, monkeypatch)

    async def check(m, *a, **kw):
        return Verdict(True)
    monkeypatch.setattr(svc.guardrails, "check_paid_call", check)
    monkeypatch.setattr(svc.usage_guard, "holds_call",
                        lambda ctx: us.held("a reason") if ctx.model == CLAUDE else "")
    monkeypatch.setattr(svc.pool, "backend_info", lambda m: {"name": "x", "type": "anthropic-api"})
    monkeypatch.setattr(oa, "is_strict", lambda p: True)
    monkeypatch.setattr(oa, "strict_candidates", lambda s, p: ["local", CLAUDE, GPT])
    assert asyncio.run(oa._failover_list(svc, {}, "local", "u", {})) == ["local"]


def test_an_awaited_eval_is_automated_too(app, monkeypatch):
    h, seen = app.state.services.evals, []

    async def run(*a, **kw):
        seen.append(us.UNATTENDED.get())
    monkeypatch.setattr(h, "run", run)
    name = next(iter(app.state.services.personas.list()))["virtual_name"]

    async def go():
        await h.start(name, wait=True)
    asyncio.run(go())
    assert seen == [True]


def test_an_older_version_of_the_settings_asks_for_the_key(users_env, monkeypatch):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]

    async def restore(vid):
        raise us.UsageLimitRefused("needs the owner", "admin_key_needed")
    monkeypatch.setattr(svc.config_history, "restore", restore)
    r = c.post("/admin/api/config/versions/1/restore", headers=H)
    assert r.status_code == 403 and r.json()["code"] == "admin_key_needed"


def test_the_command_opens_the_page_for_a_new_key_for_ten_minutes(users_env, monkeypatch):  # noqa: F811
    c, svc = users_env["c"], users_env["svc"]
    boss = {"Authorization": "Bearer boss-key-1234567890"}
    svc.config_store.save(lambda raw: (
        raw.setdefault("client_auth", {}).update(protect_admin=True), raw["clients"].append(
            {"name": "boss", "key": "boss-key-1234567890", "scopes": ["orchestration", "admin"]})))
    ask = lambda: c.post("/admin/api/setup/clients", headers=boss, json={     # noqa: E731
        "name": "mine", "scopes": ["admin"]})
    r = ask()
    assert r.status_code == 403 and "--new-key" in r.text and r.json()["code"] == "own_key_needed"
    r = c.post("/admin/api/users", headers=boss, json={"name": "me", "role": "admin",
                                                       "password": "a long pass word 1"})
    assert r.status_code == 403 and "--new-key" in r.text
    svc.usage_guard.open_keys("the command")
    assert ask().status_code == 200
    now = time.time()
    monkeypatch.setattr(svc.usage_guard, "clock", lambda: now + us.KEYS_OPEN_S + 1)
    assert not svc.usage_guard.keys_open()
    assert any("may be made" in a["title"] for a in svc.control.alerts(None, "open", 50))


def _codex(e, **more):
    """A ChatGPT sign-in behind CLIProxyAPI, as its snapshot tells it."""
    e.svc.pool.backends["cli"].models = [GPT]
    a = {"provider": "codex", "label": "a", "disabled": False, "observed_at": None, "windows": [],
         **more}

    async def snap(info):
        return {"ok": True, "accounts": [a]}
    e.svc.cliproxy_usage = types.SimpleNamespace(configured=lambda i: True, snapshot=snap)
    return a


def test_a_new_sign_in_gets_the_calls_that_bring_its_first_figures(env):  # noqa: F811
    e = env(cli(management_key="k"))
    _codex(e)
    asyncio.run(e.g.read_weekly())
    assert not e.g.unguarded("cli", "gpt")
    for i in range(us.WAITS_CALLS):
        assert not e.g.unguarded("cli", "gpt"), i
        for m in (CLAUDE, CLAUDE, GPT):                      # (Claude's calls bring none)
            e.db.execute("INSERT INTO usage_events (ts, backend, model, status) VALUES (?,?,?,?)",
                         (e.now + i, "cli", m, "settled"))
    assert e.g.unguarded("cli", "gpt")                       # ten answers and still none


def test_an_old_figure_is_not_todays(env):  # noqa: F811
    from datetime import datetime, timezone
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()     # noqa: E731
    e = env(cli(management_key="k"))
    w = {"kind": "weekly", "used": 10.0, "resets_in_s": 5 * DAY, "scope": None}
    a = _codex(e, observed_at=iso(e.now), windows=[w])
    asyncio.run(e.g.read_weekly())
    for _ in range(4):                                       # 40 hours, and nothing through here
        e.now += 10 * 3600
        w["resets_in_s"] -= 10 * 3600
        asyncio.run(e.g.read_weekly())
    assert e.db.query_one("SELECT COUNT(*) AS n FROM ug_weekly")["n"] == 1
    a["observed_at"], w["used"] = iso(e.now), 35.0           # 25% in 40 hours
    asyncio.run(e.g.read_weekly())
    p = next(iter(e.g.pace().values()))
    assert p["used"] == 35 and p["day"] == pytest.approx(15, abs=.2) and not p["daily"]
    w.update(used=0.0, resets_in_s=0, rolled_over=True)      # its week ended: no reading of 0%
    e.now += 6 * 3600
    asyncio.run(e.g.read_weekly())
    assert e.db.query_one("SELECT MIN(used) AS u FROM ug_weekly")["u"] == 10


def test_a_session_left_open_makes_no_key_a_coordinators(app):
    reg = app.state.services.work
    reg.bind({"session_id": "ses_1", "project_id": "game", "role": "implementer"}, "shared")
    assert reg.binds("shared")
    reg.bind({"session_id": "ses_1", "project_id": "game", "role": "implementer"}, "own")
    assert reg.binds("own") and not reg.binds("shared")
    reg._cache["ses_1"]["updated_ts"] -= 4 * DAY
    assert reg.binds("own")                                  # everything waits: still its key
    reg.bind({"session_id": "ses_2", "project_id": "game", "role": "implementer"}, "new")
    assert reg.binds("new") and not reg.binds("own")
