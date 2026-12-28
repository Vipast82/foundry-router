"""v0.181.412: ChatGPT's own limits for how fast a week may be used up. Claude's stay as they are."""
import copy
import json

import pytest

from foundry_router import update_copy as uc
from foundry_router import usage_guard as ug
from foundry_router import usage_stop as us
from foundry_router.config import AppConfig, UsageGuardConfig
from tests.test_update_copy_v404 import dirs, rows, state, stop, w  # noqa: F401 (fixture)
from tests.test_usage_guard_v403 import DAY, NOW, be, env  # noqa: F401 (fixture)

GPT, CLAUDE = "proxy:codex#aa", "meridian:claude"
OWN = {"gpt_daily_share_pct": 50, "gpt_runout_from_pct": 80}


def guard(env, **cfg):  # noqa: F811
    return env(be(name="meridian", type="anthropic-compatible"), be(name="proxy", type="openai-compatible"), **cfg)


def day(e, account, used, before=0.0, hours=0.0, left=6 * DAY):
    """`used` percent of the week are used now, `before` of them already a day ago."""
    now = e.now + hours * 3600
    e.g._keep(account, now - DAY, before, NOW + left)
    e.g._keep(account, now, used, NOW + left)
    e.now = now
    e.g.check()


def on(e):
    return sorted(a["id"] for a in e.g.alarms())


def settings(**guard):
    return AppConfig.model_validate({"usage_guard": guard})


# ------------------------------------------------------------------ what each provider is held to

def test_chatgpt_may_use_what_its_own_limits_allow(env):  # noqa: F811
    e = guard(env, **OWN)
    day(e, GPT, 45.0)
    assert e.g.pace()[GPT]["runs_out_at"] < NOW + 2 * DAY     # too fast for the week, and allowed
    assert on(e) == [] and not e.g.stops() and e.alerts() == []


def test_claude_is_stopped_as_before(env):  # noqa: F811
    e = guard(env, **OWN)
    day(e, CLAUDE, 21.0)
    assert on(e) == [f"daily:{CLAUDE}"] and e.g.stop("claude") and not e.g.stop("gpt")
    assert "your limit for a day is 20%" in e.g.stop("claude")["detail"]


def test_claude_is_stopped_at_a_pace_that_empties_the_week_as_before(env):  # noqa: F811
    e = guard(env, **OWN)
    day(e, CLAUDE, 45.0, before=26.0)                        # 19 in a day: only the pace is wrong
    assert on(e) == [f"runout:{CLAUDE}"] and e.g.stop("claude")


def test_chatgpt_above_its_own_limit_is_stopped_and_claude_goes_on(env):  # noqa: F811
    e = guard(env, **OWN)
    day(e, CLAUDE, 10.0)
    day(e, GPT, 51.0)
    assert on(e) == [f"daily:{GPT}"] and not e.g.stop("claude")
    assert "your limit for a day is 50%" in e.g.stop("gpt")["detail"]


def test_with_only_the_days_limit_a_fast_day_still_raises_the_second_alarm(env):  # noqa: F811
    e = guard(env, gpt_daily_share_pct=50)
    day(e, GPT, 45.0)
    assert on(e) == [f"runout:{GPT}"] and e.g.stop("gpt")


def test_not_set_is_the_same_as_claudes(env):  # noqa: F811
    e = guard(env)
    day(e, GPT, 21.0)
    assert on(e) == [f"daily:{GPT}"] and "your limit for a day is 20%" in e.g.stop("gpt")["detail"]
    assert UsageGuardConfig(daily_share_pct=35).pace_limits("gpt") == (35, 30)
    assert UsageGuardConfig(**OWN).pace_limits("claude") == UsageGuardConfig(**OWN).pace_limits("") == (20, 30)
    assert UsageGuardConfig(gpt_runout_from_pct=0).pace_limits("gpt") == (20, 0)      # (0 is a limit)


def test_each_of_several_accounts_is_judged_and_one_stops_chatgpt(env):  # noqa: F811
    e = guard(env, **OWN)
    day(e, GPT, 30.0)
    day(e, "proxy:codex#bb", 45.0)
    assert on(e) == [] and not e.g.stops()
    day(e, "proxy:codex#cc", 52.0)
    assert on(e) == ["daily:proxy:codex#cc"] and e.g.stop("gpt")


# ------------------------------------------------------------------ when an alarm is over

@pytest.mark.parametrize("account, new", [(GPT, OWN), (CLAUDE, {"daily_share_pct": 50, "runout_from_pct": 80})])
def test_a_raised_limit_ends_the_alarm_at_the_next_look_and_never_the_stop(env, account, new):  # noqa: F811
    e = guard(env)
    p = us.account_provider(account)
    day(e, account, 45.0)
    assert on(e) == [f"daily:{account}", f"runout:{account}"] and e.g.stop(p)
    for k, v in new.items():
        setattr(e.g.cfg, k, v)
    e.g.check()
    assert on(e) == [] and e.g.stop(p)["state"] == "stopped"
    assert any("within your new limit for a day (50%)" in t for t in e.alerts())
    e.g.check()
    assert on(e) == []


def test_a_day_above_the_new_limit_too_stays_an_alarm_until_well_below_it(env):  # noqa: F811
    e = guard(env, gpt_runout_from_pct=100)
    day(e, GPT, 60.0)
    e.g.cfg.gpt_daily_share_pct = 50
    e.g.check()
    assert on(e) == [f"daily:{GPT}"]
    e.db.execute("DELETE FROM ug_weekly")
    day(e, GPT, 60.0, before=15.0)                           # 45: within it, and not raised again
    assert on(e) == [f"daily:{GPT}"]
    e.db.execute("DELETE FROM ug_weekly")
    day(e, GPT, 60.0, before=21.0)                           # 39: under 80% of 50
    assert on(e) == []


def test_without_a_new_limit_an_alarm_ends_as_before(env):  # noqa: F811
    e = guard(env)
    day(e, CLAUDE, 21.0)
    for before, still in ((3.0, True), (4.5, True), (5.5, False)):
        e.db.execute("DELETE FROM ug_weekly")
        day(e, CLAUDE, 21.0, before=before)
        assert bool(on(e)) is still, before


def test_an_alarm_from_before_the_update_ends_with_a_raised_limit_too(env):  # noqa: F811
    e = guard(env)
    day(e, GPT, 45.0)
    a = e.g._get(f"alarm:daily:{GPT}")
    e.g._put(f"alarm:daily:{GPT}", {k: v for k, v in a.items() if k != "limit"})
    e.g.check()                                              # the first look of the new version
    assert f"daily:{GPT}" in on(e)
    e.g.cfg.gpt_daily_share_pct = 50
    e.g.check()
    assert f"daily:{GPT}" not in on(e)


def test_a_limit_saved_in_the_middle_of_a_look_counts_at_the_next(env, monkeypatch):  # noqa: F811
    e = guard(env)
    day(e, GPT, 45.0)
    real, store = e.g.pace, e.svc.config_store

    def pace(cfg=None):
        out = real(cfg)
        store.config = type(store.config)(usage_guard=UsageGuardConfig(**OWN))
        return out
    monkeypatch.setattr(e.g, "pace", pace)
    e.g.check_pace()
    assert f"daily:{GPT}" in on(e) and e.g.cfg.pace_limits("gpt") == (50, 80)
    e.g.check_pace()
    assert on(e) == []


# ------------------------------------------------------------------ who may change it

@pytest.mark.parametrize("old, new, what", [
    ({}, {"gpt_daily_share_pct": 50}, "gpt_daily_share_pct"),
    ({}, {"gpt_runout_from_pct": 80}, "gpt_runout_from_pct"),
    ({}, {"daily_share_pct": 30}, "daily_share_pct"),
    ({"gpt_daily_share_pct": 10}, {}, "gpt_daily_share_pct"),
    ({"gpt_daily_share_pct": 10, "daily_share_pct": 40}, {"daily_share_pct": 40}, "gpt_daily_share_pct"),
    ({"gpt_daily_share_pct": 50}, {"gpt_daily_share_pct": 60}, "gpt_daily_share_pct"),
    ({"gpt_daily_share_pct": 5}, {"daily_share_pct": 10}, "gpt_daily_share_pct"),
    ({"gpt_runout_from_pct": 0}, {}, "gpt_runout_from_pct"),
    (OWN, {}, ""),
    ({}, {"gpt_daily_share_pct": 20, "gpt_runout_from_pct": 30}, ""),
    ({"gpt_daily_share_pct": 20}, {}, ""),
    ({}, {"gpt_daily_share_pct": 10}, ""),
    ({}, {"daily_share_pct": 10}, ""),
    ({}, {"daily_share_pct": 10, "gpt_daily_share_pct": 20}, ""),
])
def test_looser_is_judged_by_what_holds(old, new, what):
    assert us.loosens(settings(**old), settings(**new)) == (what and f"usage_guard.{what}")


@pytest.mark.parametrize("a, b, day_, gpt", [
    ({}, {}, 20, None),
    ({}, {"gpt_daily_share_pct": 50}, 20, None),
    ({"gpt_daily_share_pct": 50}, {}, 20, None),
    ({"gpt_daily_share_pct": 50}, {"gpt_daily_share_pct": 50}, 20, 50),
    ({"gpt_daily_share_pct": 40}, {"gpt_daily_share_pct": 50}, 20, 40),
    ({"gpt_daily_share_pct": 10}, {}, 20, 10),
    ({"daily_share_pct": 40}, {"daily_share_pct": 30, "gpt_daily_share_pct": 35}, 30, 35),
    ({"daily_share_pct": 10, "gpt_daily_share_pct": 50}, {}, 10, 20),
    ({"daily_share_pct": 10}, {"gpt_daily_share_pct": 50}, 10, None),
])
@pytest.mark.parametrize("old_version", [False, True])
def test_the_stricter_of_two(a, b, day_, gpt, old_version):
    x, y = UsageGuardConfig(**a).model_dump(), UsageGuardConfig(**b).model_dump()
    if old_version and "gpt_daily_share_pct" not in a:       # it does not know them at all
        x = {k: v for k, v in x.items() if k not in us.GPT_LIMITS}
    was = copy.deepcopy((x, y))
    for p, q in ((x, y), (y, x)):
        out = us.stricter(p, q)
        assert out["daily_share_pct"] == day_
        assert us.gpt_limit(out, "gpt_daily_share_pct") == (day_ if gpt is None else gpt)
        assert out.get("gpt_daily_share_pct") == gpt
        assert out["runout_from_pct"] == us.gpt_limit(out, "gpt_runout_from_pct") == 30
    assert (x, y) == was


# ------------------------------------------------------------------ over an update and a going back

def conf(w, **guard):  # noqa: F811
    (w / "config" / "config.yaml").write_text("usage_guard: " + json.dumps(guard) + "\n", encoding="utf-8")


def started(w):  # noqa: F811
    from foundry_router.config import ConfigStore
    from foundry_router.db import Database
    store = ConfigStore(w / "config" / "config.yaml")
    store.load()
    base = Database(w / "data" / "foundry.sqlite")
    try:
        return us.keep_limits(store, base, w / "data"), store.config.usage_guard, store.raw.get("usage_guard")
    finally:
        base.close()


def test_an_update_keeps_chatgpts_own_limits(w):  # noqa: F811
    conf(w, **OWN)
    state(w / "data" / "foundry.sqlite")
    uc.save(*dirs(w), "0.181.412")
    done, g, raw = started(w)
    assert done == [] and raw == OWN and g.pace_limits("gpt") == (50, 80) and g.pace_limits("claude") == (20, 30)


def test_an_update_from_a_version_with_one_limit_loosens_and_writes_nothing(w):  # noqa: F811
    conf(w, daily_share_pct=25)
    state(w / "data" / "foundry.sqlite")
    uc.save(*dirs(w), "0.181.410")
    done, g, raw = started(w)
    assert done == [] and raw == {"daily_share_pct": 25} and g.pace_limits("gpt") == (25, 30)


def test_what_the_version_before_did_not_know_was_not_in_force(w):  # noqa: F811
    """Set here, back to the version before, and here again: the owner says it once more."""
    conf(w, **OWN)
    state(w / "data" / "foundry.sqlite")
    uc.save(*dirs(w), "0.181.410")
    done, g, raw = started(w)
    assert g.pace_limits("gpt") == g.pace_limits("claude") == (20, 30) and not raw
    assert done == ["usage_guard.gpt_daily_share_pct: the same as Claude's and not 50.0",
                    "usage_guard.gpt_runout_from_pct: the same as Claude's and not 80.0"]


@pytest.mark.parametrize("here, there", [
    ({"gpt_daily_share_pct": 10}, 10),                       # stricter here: it has one limit for both
    (OWN, 20),                                               # looser here: Claude's is not touched
    ({}, 20),
])
def test_going_back_to_a_version_with_one_limit_loosens_neither(w, here, there):  # noqa: F811
    d, c, k = dirs(w)
    conf(w)
    state(d / "foundry.sqlite")
    uc.save(d, c, k, "0.181.410")
    conf(w, **here)
    uc.restore(d, c, k, "0.181.410")
    g = uc.read_limits(d)["usage_guard"]
    assert g["daily_share_pct"] == there and g["runout_from_pct"] == 30 and not set(g) & set(us.GPT_LIMITS)


def test_going_back_to_a_version_that_knows_both(w):  # noqa: F811
    d, c, k = dirs(w)
    conf(w, **OWN)
    state(d / "foundry.sqlite", stop_gpt=stop("gpt"))
    uc.save(d, c, k, "0.181.412")
    conf(w, gpt_daily_share_pct=10, daily_share_pct=60)      # (the version that failed)
    uc.restore(d, c, k, "0.181.412")
    _, g, _ = started(w)
    assert g.pace_limits("claude") == (20, 30) and g.pace_limits("gpt") == (10, 30)
    assert set(rows(d / "foundry.sqlite")) == {"stop:gpt"}


@pytest.mark.parametrize("args, gpt", [(["limits"], (20, 30)), (["limits", "0.181.411"], (20, 30)),
                                       (["limits", "0.181.412"], (50, 80))])
def test_an_update_without_a_copy(w, args, gpt):  # noqa: F811
    d, c, k = dirs(w)
    conf(w, **OWN)
    state(d / "foundry.sqlite")
    assert uc.main(args, str(d), str(c), str(k)) == 0
    assert started(w)[1].pace_limits("gpt") == gpt


def test_the_helper_names_the_version_that_ran():
    from pathlib import Path
    sh = (Path(ug.__file__).parents[1] / "install/router-update.sh").read_text(encoding="utf-8")
    assert 'limits "$FROM"' in sh and 'save "$FROM"' in sh and 'restore "$FROM"' in sh


# ------------------------------------------------------------------ the page

def test_the_page_saves_both_and_an_empty_field(app, client, monkeypatch):
    svc = app.state.services
    assert client.put("/admin/api/usage-guard", json=OWN).status_code == 403          # not the owner
    monkeypatch.setattr(us, "the_owner", lambda: "o")
    r = client.put("/admin/api/usage-guard", json=OWN)
    assert r.status_code == 200 and {k: r.json()["settings"][k] for k in OWN} == OWN
    assert svc.config_store.raw["usage_guard"] == OWN and svc.usage_guard.cfg.pace_limits("gpt") == (50, 80)
    r = client.put("/admin/api/usage-guard", json=dict.fromkeys(OWN))
    assert r.json()["settings"]["gpt_daily_share_pct"] is None and "usage_guard" not in svc.config_store.raw
    for bad in (0, 101, "x"):
        assert client.put("/admin/api/usage-guard", json={"gpt_daily_share_pct": bad}).status_code == 400
    assert client.put("/admin/api/usage-guard", json={"gpt_runout_from_pct": -1}).status_code == 400


def test_the_page_has_a_line_for_each():
    from pathlib import Path
    page = (Path(ug.__file__).parent / "ui/static/index.html").read_text(encoding="utf-8")
    assert '["daily_share_pct", "<b>Claude:</b> more than"' in page
    assert '["gpt_daily_share_pct", "<b>ChatGPT:</b> more than"' in page
    for k in OWN:
        assert next(x for x in page.splitlines() if f'["{k}"' in x).endswith('"same as Claude"],')
    assert '"ugEmpty" in i.dataset ? null : +i.value' in page
