"""v0.181.403, usage_guard.py: history that is read again on every call, a week used up too fast,
and what an alarm does to new Claude sessions."""
import asyncio
import json
import types

import httpx
import pytest

from foundry_router import perf_advisor, request_context, telemetry, usage_guard as ug
from foundry_router import usage_stop as us
from foundry_router.config import BackendConfig, BackendPoolConfig, ClientConfig, UsageGuardConfig
from foundry_router.control_center import ControlCenter
from foundry_router.db import Database
from foundry_router.pool.internal import InternalPool
from foundry_router.registry import ModelRegistry
from foundry_router.pool.protocols import ChatResult, anthropic_address, make_protocol
from foundry_coordinator.adapters.denial import foundry_denial
from tests.test_budgets import HITS, ledgered  # noqa: F401 (fixture)
from tests.test_orchestration import _bind, _kilo_chat

NOW = 1_800_000_000.0
DAY = 86400
COORD = {"Authorization": "Bearer coord-key"}


def be(**kw):
    return BackendConfig(**{"name": "claude", "type": "anthropic-api",
                            "url": "http://192.0.2.7:3456", "cache_ttl": "1h", **kw})


class Env:
    """A guard on a real database with a clock of its own and backends that are never asked."""

    def __init__(self, path, *backends, trial=False, **cfg):
        self.now = NOW
        self.db = Database(path)
        self.cc = ControlCenter(self.db, clock=lambda: self.now)
        self.svc = types.SimpleNamespace(
            db=self.db, control=self.cc, personas=None,
            pool=types.SimpleNamespace(backends={
                b.name: types.SimpleNamespace(config=b) for b in backends or [be()]}),
            config_store=types.SimpleNamespace(
                config=types.SimpleNamespace(usage_guard=UsageGuardConfig(**cfg))))
        self.g = ug.UsageGuard(self.svc, clock=lambda: self.now)
        self.g.note_settings(trial=trial)

    def call(self, prompt, cached, conv="c1", model="claude-opus-5-6", backend="claude",
             after=60.0, wall=20.0):
        """One finished call that began `after` seconds after the clock stood."""
        self.now += after + wall
        self.db.execute(
            "INSERT INTO perf_samples (ts, model, backend, prompt_tokens, cached_tokens, wall_ms, "
            "conversation) VALUES (?,?,?,?,?,?,?)",
            (ug._iso(self.now), model, backend, prompt, cached, wall * 1000, conv))

    def alerts(self, status="open"):
        return [a["title"] for a in self.cc.alerts(None, status, 50)]


@pytest.fixture()
def env(tmp_path):
    return lambda *b, **kw: Env(tmp_path / "g.sqlite", *b, **kw)


def grow(e, n, cached, start=90_000, step=4_000, **kw):
    """A conversation whose prompt grows call by call; `cached`(previous prompt) = its hit."""
    before = 0
    for i in range(n):
        p = start + i * step
        e.call(p, cached(before), **kw)
        before = p


# ------------------------------------------------------------------ the cache watch

@pytest.mark.parametrize("constant", [25_743, 33_071])
def test_a_constant_cached_part_while_the_prompt_grows_is_one_alarm(env, constant):
    e = env()
    grow(e, 9, lambda before: constant)
    v = e.g.check_cache()["claude"]
    assert v["state"] == "alarm" and v["again"] == v["calls"] == 8 and v["cached"] == [constant]
    [a] = [a for a in e.cc.alerts(None, "open", 50) if a["kind"] == "usage"]
    assert a["title"] == "Claude is stopped: claude: conversations are read again on every call"
    fresh = sum(90_000 + i * 4_000 - constant for i in range(1, 9))
    assert f"{fresh:,} tokens" in a["detail"] and "8 of the last 8 follow-up calls" in a["detail"]
    assert f"stays the same ({constant:,} tokens" in a["detail"]
    assert "'Meridian (Claude subscription)' fits" in a["detail"]
    grow(e, 2, lambda before: constant, start=130_000)
    e.g.check_cache()                                        # told once, not each minute
    assert len(e.alerts()) == 1


def test_a_healthy_conversation_is_no_alarm(env):
    e = env()
    grow(e, 40, lambda before: before)
    v = e.g.check_cache()["claude"]
    assert v["state"] == "" and v["again"] == 0 and v["calls"] >= 20 and e.alerts() == []


@pytest.mark.parametrize("name, calls", [
    ("first calls only", [dict(prompt=200_000, cached=0, conv=f"c{i}") for i in range(12)]),
    ("a compaction each time", [dict(prompt=200_000 - i * 9_000, cached=0) for i in range(12)]),
    ("another model each time", [dict(prompt=200_000, cached=0, model=f"claude-m{i}")
                                 for i in range(12)]),
    ("a pause over the cache lifetime", [dict(prompt=200_000 + i, cached=0, after=3700)
                                         for i in range(12)]),
    ("calls that overlap", [dict(prompt=200_000 + i, cached=0, after=0, wall=300 - 20 * i)
                            for i in range(3)]),
    ("small prompts", [dict(prompt=5_000 + i, cached=0) for i in range(12)]),
])
def test_what_is_no_follow_up_is_never_an_alarm(env, name, calls):
    e = env(cache_window_minutes=240, cache_fresh_tokens=0, cache_min_calls=3)
    if name == "calls that overlap":
        for i, c in enumerate(calls * 4):                    # each began before the last ended
            e.call(**{**c, "after": -100, "wall": 130})
    else:
        for c in calls:
            e.call(**c)
    assert e.g.check_cache()["claude"]["calls"] == 0, name
    assert e.alerts() == []


def test_the_limits_are_settings(env):
    e = env(cache_fresh_tokens=2_000_000)
    grow(e, 9, lambda before: 25_743)
    assert e.g.check_cache()["claude"]["state"] == ""        # not enough tokens yet
    e.svc.config_store.config.usage_guard = UsageGuardConfig(cache_min_calls=9)
    assert e.g.check_cache()["claude"]["state"] == ""        # not enough calls yet
    e.svc.config_store.config.usage_guard = UsageGuardConfig(enabled=False)
    assert e.g.check_cache() == {}
    e.svc.config_store.config.usage_guard = UsageGuardConfig()
    assert e.g.check_cache()["claude"]["state"] == "alarm"


def test_it_survives_a_restart_and_says_once_that_it_is_over(env, tmp_path):
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check_cache()
    e.g = ug.UsageGuard(e.svc, clock=lambda: e.now)          # the router starts again
    e.g.check_cache()
    assert len(e.alerts()) == 1 and len(e.g.alarms()) == 1
    grow(e, 7, lambda before: before, conv="c2")             # the cause is gone
    assert e.g.check_cache()["claude"]["state"] == "ok"
    assert e.alerts()[0] == "claude: conversations come from the cache again"
    assert e.g.alarms() == []
    e.g.check_cache()                                        # the bad calls are still in the window
    assert e.g.alarms() == [] and len(e.alerts()) == 2 and e.g.hold()["hold"]


def test_new_settings_of_the_backend_end_the_alarm_and_start_the_count_over(env):
    e = env()
    grow(e, 9, lambda before: 25_743)
    e.g.check()
    e.svc.pool.backends["claude"].config = be(type="anthropic-compatible", meridian_agent="opencode")
    e.g.check()
    assert e.g.alarms() == [] and e.g.hold()["hold"]         # the stop stays all the same
    assert "claude: its settings were changed" in e.alerts()
    e.now += 1
    assert e.g.check_cache()["claude"]["calls"] == 0


def test_only_backends_that_cost_something_and_say_what_was_cached_are_judged(env):
    local = BackendConfig(name="strata", type="openai-compatible", url="http://127.0.0.1:9",
                          flavor="llamacpp")
    gpt = BackendConfig(name="gpt", type="openai-compatible", url="http://192.0.2.9",
                        flavor="openai")
    e = env(local, gpt)
    grow(e, 12, lambda before: 0, backend="strata", model="qwen")
    grow(e, 12, lambda before: 0, backend="gpt", model="gpt-6.1-sol", after=20)
    out = e.g.check_cache()
    assert set(out) == {"gpt"} and out["gpt"]["calls"] == 0   # it never said: not judged
    e.call(500_000, 400_000, conv="other", backend="gpt", model="gpt-6.1-sol", after=1)
    assert e.g.check_cache()["gpt|gpt"]["state"] == "alarm"
    assert e.g.alarms()[0]["provider"] == "gpt" and not e.g.hold("claude")["hold"]


# ------------------------------------------------------------------ the pace watch

def readings(*points, resets_at=NOW + 3 * DAY):
    """(hours ago, percent)"""
    return [{"ts": NOW - h * 3600, "used": u, "resets_at": resets_at} for h, u in points]


def test_more_than_the_daily_share_is_an_alarm_and_a_quiet_day_is_none():
    cfg = UsageGuardConfig()
    p = ug.judge_pace(readings((30, 4), (24, 5), (12, 20), (0, 55)), NOW, cfg)
    assert p["day"] == 50 and p["daily"] and p["day_known_s"] == DAY
    p = ug.judge_pace(readings((24, 30), (0, 41)), NOW, cfg)
    assert p["day"] == 11 and not p["daily"] and not p["runout"]


def test_a_pace_that_ends_before_the_reset():
    cfg = UsageGuardConfig(daily_share_pct=60)
    p = ug.judge_pace(readings((24, 30), (0, 55)), NOW, cfg)
    assert p["runout"] and p["runs_out_at"] == pytest.approx(NOW + 45 / 25 * DAY)
    # the same pace with the reset tomorrow lasts
    p = ug.judge_pace(readings((24, 30), (0, 55), resets_at=NOW + DAY), NOW, cfg)
    assert not p["runout"]
    # and below the set mark nothing is said
    p = ug.judge_pace(readings((24, 0), (0, 25)), NOW, cfg)
    assert not p["runout"] and p["runs_out_at"] < NOW + 3 * DAY + 1


def test_a_reset_starts_the_count_over():
    old, new = NOW - 6 * 3600, NOW - 6 * 3600 + 7 * DAY
    rs = readings((24, 60), (7, 90), resets_at=old) + readings((5, 1), (0, 9), resets_at=new)
    p = ug.judge_pace(rs, NOW, UsageGuardConfig())
    assert p["day"] == 9 and not p["daily"] and p["day_known_s"] == 6 * 3600
    # the reset time passed and nobody has read the new week yet
    p = ug.judge_pace(readings((8, 90), resets_at=old), NOW, UsageGuardConfig())
    assert p["used"] == 0 and not p["daily"] and not p["runout"]
    # the reset time moves by a minute between two readings: the same week
    a, b = readings((3, 10)), readings((0, 12), resets_at=NOW + 3 * DAY + 60)
    assert ug.judge_pace(a + b, NOW, UsageGuardConfig())["day"] == 2


def test_the_first_reading_of_a_week_that_began_today_counts():
    rs = readings((1, 30), (0, 31), resets_at=NOW - 10 * 3600 + 7 * DAY)
    p = ug.judge_pace(rs, NOW, UsageGuardConfig())
    assert p["day"] == 31 and p["daily"] and p["day_known_s"] == 10 * 3600


def test_a_single_reading_or_a_wrong_one_is_no_pace():
    cfg = UsageGuardConfig()
    for used, left in ((40, 5), (55, 4)):                    # the first one after an update
        p = ug.judge_pace(readings((0, used), resets_at=NOW + left * DAY), NOW, cfg)
        assert not p["runout"] and not p["daily"], used
    for low in (readings((3, 40), (2, 41), (1, 0), (0, 41)), readings((3, 40), (2, 41), (0, 0))):
        p = ug.judge_pace(low, NOW, cfg)
        assert p["used"] == 41 and p["day"] == 1 and not p["daily"]
    p = ug.judge_pace(readings((3, 40), (2, 1), (1, 2), (0, 3)), NOW, cfg)
    assert p["used"] == 3                                    # low twice: it did start over


def test_a_working_day_is_no_pace_and_another_sign_in_is_no_use():
    cfg = UsageGuardConfig()
    for day, h, left in ((10, 12.5, 4.5), (8, 13, 5)):       # known since this morning only
        p = ug.judge_pace(readings((h, 30), (0, 30 + day), resets_at=NOW + left * DAY), NOW, cfg)
        assert not p["runout"] and not p["daily"]
    for a, b in ((30, 55), (60, 25)):                        # its week began two days ago
        p = ug.judge_pace(readings((20, a), (3, a), resets_at=NOW + 3 * DAY)
                          + readings((1, b), (0, b + 1), resets_at=NOW + 5 * DAY), NOW, cfg)
        assert p["used"] == b + 1 and p["day"] == 1 and not p["daily"]
    p = ug.judge_pace(readings((3, 41)) + readings((2, 0), resets_at=None) + readings((0, 41)),
                      NOW, cfg)
    assert p["day"] == 0


def test_two_sign_ins_are_judged_each_by_its_own_week():
    cfg = UsageGuardConfig()
    # changed today to one whose week began 20 hours ago: its own 3%, not the other's 70
    p = ug.judge_pace(readings((10, 70), (3, 70), resets_at=NOW + 2 * DAY)
                      + readings((1, 3), (0, 3), resets_at=NOW + 7 * DAY - 20 * 3600), NOW, cfg)
    assert p["used"] == 3 and p["day"] == 3 and not p["daily"]
    # two low figures in a row and back again, with the same reset time
    p = ug.judge_pace(readings((3, 70), (2, 3), (1, 3), (0, 70)), NOW, cfg)
    assert p["day"] == 0 and not p["daily"]
    p = ug.judge_pace(readings((3, 41)) + readings((2, 0), (1, 0), resets_at=None)
                      + readings((0, 41)), NOW, cfg)
    assert p["day"] == 0 and not p["daily"]
    # they take turns: what each used is not lost between the two
    rs = []
    for i in range(24):
        rs += readings((24 - i, 10 + 2 * i), resets_at=NOW + 3 * DAY)
        rs += readings((23.5 - i, 5), resets_at=NOW + 5 * DAY)
    p = ug.judge_pace(rs + readings((0, 58), resets_at=NOW + 3 * DAY), NOW, cfg)
    assert p["day"] == 48 and p["daily"]


def test_the_pace_alarm_starts_once_and_ends(env):
    e = env()
    week = NOW + 3 * DAY
    for h, u in ((24, 5.0), (0, 55.0)):
        e.g._keep("meridian:claude", NOW - h * 3600, u, week)
    e.g.check()
    e.g.check()
    assert sorted(e.alerts()) == [
        "Claude (meridian): at this pace the week is used up too early",
        "Claude is stopped: Claude (meridian): 50% of the week used within a day"]
    [d] = [a for a in e.g.alarms() if a["id"].startswith("daily:")]
    assert "55% of the weekly window is used, 50% of it in the last 24 hours" in d["detail"]
    assert "your limit for a day is 20%" in d["detail"] and "starts over in 3.0 days" in d["detail"]
    for h in range(1, 27):                                   # a day later, nothing more used
        e.g._keep("meridian:claude", NOW + h * 3600, 55.0, week)
    e.now = NOW + 26 * 3600
    e.g.check()
    assert e.g.alarms() == [] and e.g.hold()["hold"]         # better numbers end no stop


def test_the_weekly_windows_are_read_from_both_kinds_of_subscription(env):
    mer = be(name="meridian", type="anthropic-compatible")
    twin = be(name="meridian-2", type="anthropic-compatible")
    cli = BackendConfig(name="cli", type="openai-compatible", url="http://192.0.2.8:8317",
                        flavor="cliproxyapi", management_key="x")
    e = env(mer, twin, cli)

    async def meridian(url, key, fresh=None):
        return {"buckets": [{"type": "five_hour", "used": .9, "resets_at": None},
                            {"type": "seven_day", "used": .55, "resets_at": ug._iso(NOW + DAY)}]}

    async def cliproxy(info):
        return {"accounts": [{"provider": "codex", "label": "plus", "disabled": False, "windows": [
            {"kind": "session", "used": 80, "resets_in_s": 9, "scope": None},
            {"kind": "weekly", "used": 12.0, "resets_in_s": 3600, "scope": None}]}]}
    e.svc.meridian_usage = types.SimpleNamespace(snapshot=meridian)
    e.svc.cliproxy_usage = types.SimpleNamespace(snapshot=cliproxy, configured=lambda i: True)
    assert asyncio.run(e.g.read_weekly()) == 2               # one account, read once
    rows = e.db.query("SELECT * FROM ug_weekly ORDER BY account")
    assert [(r["account"], r["used"], r["resets_at"]) for r in rows] == [
        ("cli:codex#" + ug.hashlib.sha256(b"plus").hexdigest()[:6], 12.0, NOW + 3600), ("meridian:claude", pytest.approx(55), NOW + DAY)]

    async def broken(url, key, fresh=None):
        raise httpx.ConnectError("down")
    e.svc.meridian_usage.snapshot = broken
    e.now += 600
    assert asyncio.run(e.g.read_weekly()) == 1               # the other one is still read


def test_the_clock_checks_once_a_minute(env, monkeypatch):
    e = env(pace_alarm=False)
    n = []
    monkeypatch.setattr(e.g, "check", lambda: n.append(e.now))
    for _ in range(9):
        asyncio.run(e.g.tick())
        e.now += 15
    assert len(n) == 3


def test_the_alert_says_what_went_through_foundry(env):
    e = env(be(name="m", type="anthropic-compatible"), be(name="paid",
                                                          url="https://api.anthropic.com"))
    assert "None of it went through Foundry" in e.g.through("m", "claude")
    for task, n, prompt in (("T1", 3, 100_000), ("T2", 1, 100_000)):
        for _ in range(n):
            e.call(prompt, 20_000, backend="m")
            e.db.execute("UPDATE perf_samples SET project_id='game', work_task_id=?, "
                         "completion_tokens=1000 WHERE id=(SELECT MAX(id) FROM perf_samples)",
                         (task,))
    e.call(900_000, 0, backend="paid")                       # paid per token: no subscription
    e.call(900_000, 0, model="gpt-6.1-sol", backend="m")
    said = e.g.through("m", "claude")
    assert "4 calls with 324,000 new and 80,000 cached tokens" in said
    assert "game/T1 (75%), game/T2 (25%)" in said and "Claude Code" in said
    e.g._keep("m:claude", e.now - 3600, 5.0, e.now + DAY)
    e.g._keep("m:claude", e.now, 40.0, e.now + DAY)
    e.g.check_pace()
    assert all("Through Foundry in the last 24 hours: 4 calls" in a["detail"]
               for a in e.g.alarms())


def test_gaps_and_resets_without_a_time_are_no_false_alarm():
    cfg = UsageGuardConfig()
    week = NOW + 2 * DAY
    p = ug.judge_pace([{"ts": NOW - 47 * 3600, "used": 10, "resets_at": week},
                       {"ts": NOW, "used": 40, "resets_at": week}], NOW, cfg)
    assert p["day"] == pytest.approx(30 * 24 / 47, abs=.1) and not p["daily"]
    new = NOW + 7 * DAY
    p = ug.judge_pace([{"ts": NOW - 30 * 3600, "used": 28, "resets_at": NOW - 7200},
                       {"ts": NOW - 7300, "used": 29, "resets_at": NOW - 7200},
                       {"ts": NOW - 7100, "used": 0, "resets_at": None},
                       {"ts": NOW, "used": 3, "resets_at": new}], NOW, cfg)
    assert p["day"] == 3 and not p["daily"]


def test_a_server_that_once_named_cached_tokens_is_still_judged_when_it_stops(env):
    e = env(BackendConfig(name="cli", type="openai-compatible", url="http://192.0.2.8:8317",
                          flavor="cliproxyapi"))
    kw = {"model": "gpt-6.1-sol", "backend": "cli"}
    grow(e, 3, lambda before: before, **kw)
    e.g.check()
    e.now += DAY
    grow(e, 9, lambda before: 0, conv="c2", start=200_000, **kw)
    e.g.check()
    assert [a["id"] for a in e.g.alarms()] == ["cache:cli|gpt"]
    assert e.g.stop("gpt") and not e.g.stop("claude")


# ------------------------------------------------------------------ what a call says

def _proto(url, seen, stream=False):
    usage = {"input_tokens": 7, "cache_read_input_tokens": 25_743,
             "cache_creation_input_tokens": 90_000, "output_tokens": 3}

    def handler(req):
        seen.append(dict(req.headers))
        if not stream:
            return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}],
                                             "stop_reason": "end_turn", "usage": usage})
        evs = [{"type": "message_start", "message": {"usage": {**usage, "output_tokens": 0}}},
               {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
               {"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "ok"}},
               {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 3}}, {"type": "message_stop"}]
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in evs))
    return make_protocol("anthropic-api", url, "k",
                         httpx.AsyncClient(transport=httpx.MockTransport(handler)))


MSGS = [{"role": "system", "content": "rules"}, {"role": "user", "content": "build it"}]


def test_every_call_to_an_address_that_is_not_anthropics_names_its_conversation():
    seen = []
    p = _proto("http://192.0.2.7:3456", seen)
    more = MSGS + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"}]
    for m in (MSGS, more, [{"role": "user", "content": "another"}], [], []):
        asyncio.run(p.chat("claude-opus-5-6", m))
    ids = [h.get("x-session-affinity") for h in seen]
    assert all(ids) and ids[0] == ids[1] and len(set(ids)) == 4   # an empty one is its own
    assert not any(k.startswith("x-meridian") or k == "authorization" for h in seen for k in h)
    seen.clear()
    request_context.capture({"x-opencode-session": "ses_1"})
    try:
        asyncio.run(p.chat("claude-opus-5-6", MSGS))
        asyncio.run(_proto("https://api.anthropic.com", seen).chat("claude-opus-5-6", MSGS))
    finally:
        request_context.capture({})
    assert seen[0]["x-session-affinity"].startswith("ses_1-")       # the client's own comes first
    assert "x-session-affinity" not in seen[1]                    # Anthropic's own: as before


def test_which_addresses_are_anthropics_own():
    for u in ("https://api.anthropic.com", "https://API.anthropic.com./", "https://anthropic.com"):
        assert anthropic_address(u)
    for u in ("http://192.0.2.7:3456", "https://anthropic.com.example.com", "", None,
              "https://notanthropic.com", "http://[broken"):
        assert not anthropic_address(u)


@pytest.mark.parametrize("stream", [False, True])
def test_cache_writes_are_their_own_number_all_the_way_into_the_history(tmp_path, stream):
    db = Database(tmp_path / "h.sqlite")
    pool = InternalPool([be()], BackendPoolConfig(), client=None, db=db)
    s = pool.backends["claude"]
    s.protocol, s.healthy, s.models = _proto(s.config.url, [], stream), True, {"claude-opus-5-6"}

    async def one():
        if not stream:
            return await pool.chat("claude-opus-5-6", MSGS)
        async for c in pool.chat_stream("claude-opus-5-6", MSGS):
            if c.get("done"):
                return ChatResult.from_done_frame(c) if not isinstance(c, ChatResult) else c
    r = asyncio.run(one())
    r = r[0] if isinstance(r, tuple) else r
    assert (r.prompt_tokens, r.cached_tokens, r.cache_write_tokens) == (115_750, 25_743, 90_000)
    assert len(r.conversation) == 24
    telemetry.record_call(db, ModelRegistry(db), model="claude-opus-5-6", backend="claude", result=r, wall_ms=900)
    row = db.query("SELECT * FROM perf_samples")[0]
    assert row["cache_write_tokens"] == 90_000 and row["conversation"] == r.conversation


# ------------------------------------------------------------------ the kind that fits

def _health(answer):
    asked = []

    async def health(url, key=None):
        asked.append(url)
        return answer
    return types.SimpleNamespace(health=health), asked


def test_an_address_where_meridian_answers_says_which_kind_fits():
    ug._PROBED.clear()
    mer, asked = _health({"reachable": True, "mode": "internal", "logged_in": True})
    svc = types.SimpleNamespace(meridian_usage=mer)
    assert "'Meridian (Claude subscription)'" in asyncio.run(ug.wrong_kind(svc, be()))
    assert asyncio.run(ug.wrong_kind(svc, be(type="anthropic-compatible"))) == ""
    assert asyncio.run(ug.wrong_kind(svc, be(url="https://api.anthropic.com"))) == ""
    assert asyncio.run(ug.wrong_kind(svc, None)) == "" and asked == [be().url]
    svc.pool = types.SimpleNamespace(backends={"claude": types.SimpleNamespace(config=be())})
    [f] = asyncio.run(perf_advisor._wrong_kind_rules(svc))
    assert f["severity"] == "warning" and "claude is set to the wrong kind" in f["title"]
    ug._PROBED.clear()
    svc.meridian_usage, _ = _health({"reachable": True})          # some other proxy
    assert asyncio.run(ug.wrong_kind(svc, be())) == ""
    ug._PROBED.clear()


# ------------------------------------------------------------------ over HTTP

@pytest.fixture()
def held(app, client):
    svc = app.state.services
    svc.config_store.config.clients.extend([
        ClientConfig(name="victor", key="op-key-1234567890", scopes=["operator"]),
        ClientConfig(name="coordinator", key="coord-key", scopes=["inference", "orchestration"])])
    svc.usage_guard._start("cache:claude", "claude: conversations are read again on every call",
                           "detail", "claude")
    svc.config_store.config.helper_policy.optional_enabled = True
    return svc


def test_a_coordinator_is_told_to_wait_only_for_a_claude_persona(held, client, monkeypatch):
    routes = {"first": [("claude", "claude-opus-5-6")], "second": [("gpt", "gpt-6.1-sol"),
                                                                   ("claude", "claude-opus-5-6")]}
    monkeypatch.setattr("foundry_router.quota_gate.persona_routes",
                        lambda svc, p: routes[p["name"]])
    monkeypatch.setattr(held.personas, "get",
                        lambda n: {"name": n, "enabled": 1, "routing": "strict",
                                   "model_allowlist": [m for _, m in routes[n]]} if n in routes else None)

    def ask(p):
        return client.get("/v1/foundry/usage-hold", params={"persona": p}, headers=COORD).json()
    a = ask("first")
    assert a["hold"] and a["reason"].startswith("Claude is stopped: conversations are read again")
    assert not ask("second")["hold"] and not ask("unknown")["hold"]
    adm = client.get("/v1/foundry/helpers/admission", params={"persona": "first"},
                     headers=COORD).json()
    assert adm["admit"] is False and adm["usage_hold"] and adm["state"] == "defer"
    assert adm["pinned"] is False and adm["reason"].startswith("Claude is stopped")
    adm = client.get("/v1/foundry/helpers/admission", params={"persona": "second"},
                     headers=COORD).json()
    assert "usage_hold" not in adm


def test_a_running_session_is_refused_between_two_calls_and_nobody_else(ledgered, client):  # noqa: F811
    svc, claude = ledgered, "claude-opus-5-6"
    svc.config_store.config.clients.append(
        ClientConfig(name="coordinator", key="coord-key", scopes=["orchestration"]))
    svc.config_store.config.usage_guard = UsageGuardConfig(when_stopped="wait")
    svc.pool.backends["cliproxy"].models.append(claude)
    other = next(m for m in svc.pool.backends["cliproxy"].models if m != claude)
    for name, models in (("Claude-First", [claude, other]), ("Other-First", [other, claude])):
        svc.personas.upsert(name, execution_mode="direct", routing="strict",
                            model_allowlist=models, pinned_models=[])
    svc.personas.upsert("Claude-Loose", execution_mode="direct", model_allowlist=[claude, other],
                        pinned_models=[])
    assert _bind(client, "ses_G", "game", "T1", "r1").status_code == 200
    assert _kilo_chat(client, "Claude-First", "ses_G").status_code == 200
    svc.usage_guard._start("daily:m:claude", "Claude (m): too fast", "detail", "claude")
    n = len(HITS)
    for persona in ("Claude-First", "Claude-Loose"):
        r = _kilo_chat(client, persona, "ses_G")
        err = r.json()["error"]
        assert r.status_code == 429 and r.headers["Retry-After"], persona
        assert err["code"] == "usage_hold" and err["foundry_category"] == "budget"
        # a client that records only the message still names the code
        assert foundry_denial(err["message"])["code"] == "usage_hold"
    assert len(HITS) == n                                     # and no other model was asked
    assert _kilo_chat(client, "Other-First", "ses_G").status_code == 200
    assert _kilo_chat(client, "Claude-First", "ses_mine").status_code == 200   # no sprint's
    svc.usage_guard._drop("stop:claude")
    svc.usage_guard._put("alarm:daily:m:claude", {})
    assert _kilo_chat(client, "Claude-First", "ses_G").status_code == 200
    # the last gate stands also where no route was looked at before
    svc.usage_guard._start("daily:m:claude", "t", "d", "claude")
    ctx = types.SimpleNamespace(model=claude, project_id="game", backend="cliproxy")
    d = svc.ledger.check(ctx, slots=False)
    assert d.code == "usage_hold" and d.reset_s


@pytest.mark.parametrize("stream", [False, True])
def test_an_alarm_that_starts_during_a_call_moves_it_to_no_other_model(ledgered, client,  # noqa: F811
                                                                       monkeypatch, stream):
    """The route was chosen before the alarm: only the ledger refuses, and nothing is tried after."""
    from foundry_router.budget import BudgetDenied
    svc, claude = ledgered, "claude-opus-5-6"
    svc.pool.backends["cliproxy"].models.append(claude)
    other = next(m for m in svc.pool.backends["cliproxy"].models if m != claude)
    svc.personas.upsert("Claude-First", execution_mode="direct", routing="strict",
                        model_allowlist=[claude, other], pinned_models=[])
    svc.config_store.config.agent_brain.direct_stream = True
    real, tried = svc.ledger.reserve, []

    def reserve(ctx, *a, **kw):
        tried.append(ctx.model)
        if ctx.model == claude:
            raise BudgetDenied(us.held("a reason"), "usage_hold", "usage_hold", 120)
        return real(ctx, *a, **kw)
    monkeypatch.setattr(svc.ledger, "reserve", reserve)
    n = len(HITS)
    r = client.post("/v1/chat/completions", headers={"Authorization": "Bearer kk"}, json={
        "model": "Claude-First", "stream": stream, "messages": [{"role": "user", "content": "hi"}]})
    assert len(HITS) == n and set(tried) == {claude}
    assert foundry_denial(r.text)["code"] == "usage_hold"
    if not stream:
        assert r.status_code == 429 and r.headers["Retry-After"] == "120"


def test_a_question_to_the_launch_assistant_is_not_stopped(env):
    e = env()
    e.g._start("daily:m:claude", "t", "d", "claude")
    ctx = types.SimpleNamespace(model="claude-opus-5-6", project_id="game", work_task_id="T1",
                                request_id="r")
    assert e.g.holds_call(ctx)
    ctx.work_task_id = "_assistant"
    assert not e.g.holds_call(ctx)


