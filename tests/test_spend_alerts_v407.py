"""v0.181.407: messages about calls paid by the token (spend_alerts.py), prices by the model's own
name (usage.py), and the estimate of what a week used outside Foundry (usage_share.py)."""

import datetime as dt
import json
import types

import pytest

from foundry_router import usage, usage_share
from foundry_router.alerts import AlertService
from foundry_router.config import AlertsConfig, BackendConfig
from foundry_router.control_center import ControlCenter
from foundry_router.db import Database
from foundry_router.spend_alerts import SpendAlerts


class Env:
    def __init__(self, tmp_path, **alerts):
        # the sums are SQLite's own "now": the clock here is the real one, moved by hand
        self.shift = 0.0
        self.base = dt.datetime.now(dt.timezone.utc)
        self.db = Database(tmp_path / "s.sqlite")
        self.cc = ControlCenter(self.db, clock=self.clock)
        self.cfg = types.SimpleNamespace(
            alerts=AlertsConfig(**alerts),
            guardrails=types.SimpleNamespace(daily_spend_cap_usd=None, weekly_spend_cap_usd=None))
        self.al = AlertService(self.cc, lambda: self.cfg.alerts, clock=self.clock,
                               localtime=lambda ts: dt.datetime.fromtimestamp(ts, dt.timezone.utc))
        b = {"api": BackendConfig(name="api", type="anthropic-api", url="https://api.anthropic.com"),
             "or": BackendConfig(name="or", type="openai-compatible", url="https://openrouter.ai/api"),
             "sub": BackendConfig(name="sub", type="anthropic-compatible", url="http://192.0.2.9:3456")}
        self.prices = {"known": {"cost_per_1k_input": 0.001, "cost_per_1k_output": 0.002}}
        self.svc = types.SimpleNamespace(
            db=self.db, control=self.cc, alerts=self.al,
            registry=types.SimpleNamespace(get=self.prices.get),
            pool=types.SimpleNamespace(backends={n: types.SimpleNamespace(config=c) for n, c in b.items()}),
            config_store=types.SimpleNamespace(config=self.cfg))
        self.s = SpendAlerts(self.svc)

    def clock(self):
        return self.base.timestamp() + self.shift

    def call(self, usd, backend="api", model="claude-opus-5-6", persona="P", ago_h=0.0):
        ts = (self.base - dt.timedelta(hours=ago_h)).isoformat(timespec="seconds")
        self.db.execute(
            "INSERT INTO request_log (ts, persona, est_cost_usd, models_used, served_backend) VALUES "
            "(?,?,?,?,?)", (ts, persona, usd, json.dumps([
                {"backend": backend, "model": model, "est_cost_usd": usd}]), backend))

    def told(self):
        return [(a["title"], a["severity"]) for a in reversed(self.cc.alerts([], "open")) if a["kind"] == "money"]


@pytest.fixture()
def env(tmp_path):
    return Env(tmp_path)


FIRST = ("The first call paid per use today", "warning")


def test_a_subscriptions_call_is_no_paid_call(env):
    env.call(0, backend="sub")
    assert env.s.check() == [] and env.told() == []


def test_the_first_paid_call_of_a_day_is_told_once_with_its_connection_and_persona(env):
    env.call(0.02, backend="or", model="known", persona="Research")
    env.call(0.5)
    env.s.check()
    env.call(0.5)
    env.s.check()
    assert env.told() == [FIRST]
    a = env.cc.alerts([], "open")[0]
    assert "Connection or, model known, persona Research: $0.0200" in a["detail"]


def test_a_paid_call_without_a_price_is_told_too(env):
    env.call(0, backend="or", model="new-model")
    env.s.check()
    assert env.told() == [FIRST] and "price is not known" in env.cc.alerts([], "open")[0]["detail"]
    assert env.s.view()["unknown_prices"] == [{"backend": "or", "model": "new-model", "counted": ""}]


def test_shares_of_the_daily_limit_once_each(env):
    env.cfg.guardrails.daily_spend_cap_usd = 10.0
    env.call(4)
    env.s.check()
    assert env.told() == [FIRST]
    env.call(1.5, persona="Heavy")
    env.s.check()
    env.s.check()
    assert env.told()[1:] == [("50% of the daily limit for paid calls is used", "high")]
    env.call(5)
    env.s.check()
    assert env.told()[-1] == ("100% of the daily limit for paid calls is used", "critical")
    assert len(env.told()) == 3                                  # not 80 % as well
    text = next(a["detail"] for a in env.cc.alerts([], "open") if a["title"].startswith("100%"))
    assert "$10.50 in the last 24 hours of $10" in text and "connection api, persona P" in text


def test_a_limit_that_stays_used_is_not_told_again_the_next_day(env):
    env.cfg.guardrails.weekly_spend_cap_usd = 10.0
    env.cfg.alerts.money_steps = []
    env.call(6, ago_h=30)
    env.s.check()
    env.shift = 3 * 86400
    env.s.check()
    assert env.told() == [("50% of the weekly limit for paid calls is used", "high")]


def test_without_a_limit_there_are_dollar_steps(env):
    env.call(21)
    env.s.check()
    assert env.told()[1:] == [("More than $20 paid per use within a day", "high")]
    env.call(40)
    env.s.check()
    assert env.told()[-1] == ("More than $50 paid per use within a day", "critical")
    env.cfg.guardrails.daily_spend_cap_usd = 0.0                 # paid calls are refused anyway
    env.call(100)
    assert env.s.check() == []


def test_a_step_is_told_again_only_after_the_sum_fell_below_it(env):
    env.call(6)
    env.s.check()
    env.db.execute("UPDATE request_log SET ts=?", ((env.base - dt.timedelta(hours=30)).isoformat(),))
    env.s.check()
    env.call(6)
    env.s.check()
    n = len(env.told())
    env.shift = 86400 + 60
    env.s.check()
    assert len([t for t in env.told() if t[0].startswith("More than $5")]) == 2 and n == 2


def test_a_restart_tells_nothing_twice_and_switched_off_tells_nothing(env, tmp_path):
    env.call(6)
    assert len(env.s.tick()) == 2 and env.s.tick() is None        # once a minute
    assert SpendAlerts(env.svc).tick() == []
    env.cfg.alerts.money = False
    env.call(60)
    assert SpendAlerts(env.svc).tick() is None


# ------------------------------------------------------------------------------ prices

@pytest.mark.parametrize("model,price", [
    ("claude-opus-5-6", (4.0, 20.0, 0.20)), ("claude-opus-5-6-20261201", (4.0, 20.0, 0.20)),
    ("claude-opus-5-6@meridian", (4.0, 20.0, 0.20)), ("claude-opus-5-9", None), ("claude-opus-5-60", None),
    ("claude-sonnet-5-6-fast", None), ("claude-haiku-4-5-20251001", (1.0, 5.0, 0.10)), ("gpt-5.5", None), ("", None)])
def test_a_model_has_a_price_only_by_its_own_name(model, price):
    assert usage.anthropic_price(model) == price


def test_an_unknown_model_counts_as_opus_and_haikus_long_prompts_keep_their_price():
    assert usage.anthropic_api_cost("claude-opus-5-9", 0, 0, 1_000_000) == 20.0
    assert usage.anthropic_api_cost("claude-haiku-5-5-20261001", 200_000, 200_000, 0) == pytest.approx(0.01)


def test_an_unpriced_model_on_anthropics_own_address_is_named(env):
    env.call(0.1, model="claude-opus-5-9")
    env.call(0.1, model="claude-opus-5-6")
    assert env.s.view()["unknown_prices"] == [
        {"backend": "api", "model": "claude-opus-5-9", "counted": "claude-opus-5-5"}]


# ------------------------------------------------------------------------------ outside Foundry

def _week(outside_from):
    """Three points an hour through Foundry, and three more elsewhere from that hour on."""
    readings, used = [(0.0, 0.0)], 0.0
    for h in range(16):
        used += 3 + 3 * (h >= outside_from)
        readings.append(((h + 1) * 3600.0, used))
    return readings, {h * 3600.0: 1.0 for h in range(16)}


def test_what_was_used_elsewhere_is_estimated_from_the_quiet_hours():
    assert usage_share.estimate(*_week(99)) == {"through_pct": 100, "outside_pct": 0, "of_pct": 48.0}
    e = usage_share.estimate(*_week(8))
    assert (e["through_pct"], e["outside_pct"]) == (67, 33)


def test_too_little_says_nothing():
    assert usage_share.estimate([], {}) is None
    assert usage_share.estimate([(0, 1), (3600, 2)], {0: 1.0}) is None
    assert usage_share.estimate(_week(0)[0], {}) is None          # nothing went through Foundry


def test_another_limit_is_told_again_when_it_is_used_up_too(env):
    env.cfg.guardrails.daily_spend_cap_usd = 5
    env.call(5.5)
    env.s.check()
    env.cfg.guardrails.daily_spend_cap_usd = 20
    env.s.check()
    n = len(env.told())
    env.call(15)
    env.s.check()
    assert len(env.told()) == n + 1 and env.told()[-1] == (
        "100% of the daily limit for paid calls is used", "critical")


def test_looking_for_the_first_paid_call_reads_only_what_is_new(env):
    env.call(0, backend="sub")
    env.s.check()
    seen, real = [], env.s._rows
    env.s._rows = lambda since, paid, after=0: seen.append(after) or real(since, paid, after)
    env.call(0.5)
    env.s.check()
    assert seen[0] == 1 and FIRST in env.told()
