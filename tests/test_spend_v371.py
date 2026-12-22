"""v0.181.371: the dollar caps and the call budgets see every paid call, each step of a tool loop
too, and no model's price can take money off the total."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from foundry_router import usage
from foundry_router.db import Database
from foundry_router.guardrails import GuardrailEngine, RequestGuardState
from foundry_router.config import GuardrailsConfig, MeridianConfig
from foundry_router.pool.protocols import ChatResult
from foundry_router.registry.models_db import ModelRegistry
from foundry_router.usage import MeridianUsage, is_metered_call, spend_since
from tests.test_main_mode import _make, _run, _tool

API = {"name": "or", "type": "openai-compatible", "flavor": "openrouter",
       "url": "https://openrouter.ai/api/v1"}


def metered(pool, model, info):
    pool.backend_info = lambda m, real=pool.backend_info: (
        {**info, "name": m + "-be"} if m == model else real(m))


def test_every_step_of_a_tool_loop_is_paid_for_and_the_cap_stops_the_next_request(tmp_path):
    steps = [_tool("searxng_web_search", query=q) for q in "abc"] + [ChatResult(content="done")]
    for s in steps:
        s.prompt_tokens, s.completion_tokens = 100_000, 2_000
    runner, ctx, pool, _ = _make(tmp_path, {"main": steps, "small": []})
    runner.model_registry.upsert_auto("main", source="openrouter", cost_per_1k_input=0.003,
                                      cost_per_1k_output=0.015, relative_cost_tier="high")
    metered(pool, "main", API)
    _run(runner.run_main(ctx))
    ctx.logger.finish("ok")
    db = runner.model_registry.db
    assert [m["prompt_tokens"] for m in ctx.logger.models_used if m["model"] == "main"] == [100_000] * 4
    assert spend_since(db, "-1 day") == pytest.approx(4 * (0.3 + 0.03))
    eng = GuardrailEngine(GuardrailsConfig(daily_spend_cap_usd=1.0), db, runner.meridian_usage)
    v = asyncio.run(eng.check_paid_call("main", pool.backend_info("main"),
                                        runner.model_registry.get("main"), RequestGuardState(),
                                        eng.effective(None)))
    assert not v.allowed and "cap" in v.reason


def test_a_subscriptions_steps_count_for_its_call_budget_and_cost_nothing(tmp_path):
    steps = [_tool("searxng_web_search", query="a"), ChatResult(content="done")]
    for s in steps:
        s.prompt_tokens, s.completion_tokens = 1000, 10
    runner, ctx, pool, _ = _make(tmp_path, {"main": steps, "small": []})
    metered(pool, "main", {"type": "openai-compatible", "url": "http://x", "subscription": True})
    _run(runner.run_main(ctx))
    db = runner.model_registry.db
    assert db.query_one("SELECT COUNT(*) AS n FROM claude_usage_log WHERE model='main'")["n"] == 2
    assert ctx.logger.est_cost == 0


@pytest.mark.parametrize("info,meta,want", [
    (API, {}, True),                                              # no price known: not a local model
    (API, {"cost_per_1k_input": -1000.0, "cost_per_1k_output": -1000.0}, True),       # "it varies"
    (API, {"cost_per_1k_input": 0.0, "cost_per_1k_output": 0.0}, False),              # a free variant
    (API, {"cost_per_1k_input": 0.0, "cost_per_1k_output": 0.01}, True),
    ({"type": "anthropic-api"}, None, True),
    ({"type": "anthropic-compatible"}, {"cost_per_1k_input": 3.0}, False),
    ({**API, "subscription": True}, {}, False),
    ({"type": "openai-compatible", "flavor": "llamacpp", "url": "https://gpu.example.com"}, {}, False),
    ({"type": "openai-compatible", "flavor": "openai", "url": "http://192.168.1.5:1234/v1"}, {}, False),
    ({"type": "openai-compatible", "flavor": "openai", "url": "http://nas.lan:1234/v1"}, {}, False),
    ({"type": "openai-compatible", "flavor": "openai", "url": "https://api.openai.com/v1"}, {}, True),
    ({"type": "ollama", "url": "http://x"}, {}, False),
    # Ollama's own server on any name, and a Tailscale name (review of v0.181.371)
    ({"type": "openai-compatible", "flavor": "ollama", "url": "http://llm.example.duckdns.org"}, {},
     False),
    ({"type": "openai-compatible", "url": "http://gpu.tail1234.ts.net:11434/v1"}, {}, False),
    ({"type": "openai-compatible", "url": "http://100.101.2.3:11434/v1"}, {}, False),
    ({"type": "openai-compatible", "url": "http://100.128.2.3:11434/v1"}, {}, True),
    # a public name with no flavor stays billed (the refusing default)
    ({"type": "openai-compatible", "url": "http://llm.example.duckdns.org/v1"}, {}, True)])
def test_what_is_billed_by_the_token(info, meta, want):
    assert is_metered_call(info, meta) is want


def test_a_price_that_varies_is_no_price(tmp_path, monkeypatch):
    from foundry_router.registry import openrouter_ingest as OI
    db = Database(tmp_path / "o.sqlite")
    reg = ModelRegistry(db)

    class Client:
        async def get(self, *a, **k):
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"data": [
                {"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
                {"id": "a/b", "pricing": {"prompt": "0.000003", "completion": "0.000015"}}]})
    import inspect
    args = [p for p in inspect.signature(OI.poll_openrouter).parameters]
    kw = {n: Client() for n in args if n in ("client", "http", "http_client")}
    asyncio.run(OI.poll_openrouter(db, reg, **kw, **({"force": True} if "force" in args else {})))
    auto = reg.get("openrouter/auto")
    assert auto["cost_per_1k_input"] is None and auto["relative_cost_tier"] is None
    assert reg.get("a/b")["cost_per_1k_output"] == pytest.approx(0.015)
    assert usage.estimate_cost_usd({"cost_per_1k_input": -1000.0}, 9000, 10) == 0


def test_stored_negative_costs_are_put_right_once(tmp_path):
    path = tmp_path / "n.sqlite"
    db = Database(path)
    db.execute("INSERT INTO request_log (ts, est_cost_usd) VALUES (?, -9000)", (usage.utcnow(),))
    db.execute("INSERT INTO models (id, cost_per_1k_input, cost_per_1k_output, relative_cost_tier) "
               "VALUES ('openrouter/auto', -1000, -1000, 'low'), ('ok', 1, 2, 'high')")
    db.kv_set("negative_costs_fixed", "")
    db.close()
    db = Database(path)
    assert spend_since(db, "-1 day") == 0
    rows = {r["id"]: r["relative_cost_tier"] for r in db.query("SELECT * FROM models")}
    assert rows["openrouter/auto"] is None and rows["ok"] == "high"
    db.close()


def test_a_judges_call_is_on_the_bill_too(tmp_path):
    db = Database(tmp_path / "j.sqlite")
    reg = ModelRegistry(db)
    reg.upsert_auto("judge", source="openrouter", cost_per_1k_input=0.003, cost_per_1k_output=0.015)
    pool = SimpleNamespace(backend_info=lambda m: API, backend_infos=lambda m: [API])
    res = ChatResult(content="x", prompt_tokens=1000, completion_tokens=1000)
    assert usage.account_alone(db, reg, pool, "judge", "or", res, "judge") == pytest.approx(0.018)
    row = db.query_one("SELECT * FROM request_log")
    assert row["mode"] == "judge" and json.loads(row["models_used"])[0]["model"] == "judge"
    free = SimpleNamespace(backend_info=lambda m: {"type": "ollama"}, backend_infos=lambda m: [])
    reg.upsert_auto("local", source="discovery", cost_per_1k_input=0.0, cost_per_1k_output=0.0)
    usage.account_alone(db, reg, free, "local", "o", res, "judge")
    assert db.query_one("SELECT COUNT(*) AS n FROM request_log")["n"] == 1     # nothing to pay: no row
    # a database that is gone never breaks the call it counts
    db.close()
    assert usage.account_alone(db, reg, pool, "judge", "or", res, "judge") == 0.0


def test_the_backend_that_served_it_sets_the_price(tmp_path):
    db = Database(tmp_path / "s.sqlite")
    reg = ModelRegistry(db)
    reg.upsert_auto("m", source="openrouter", cost_per_1k_input=0.003, cost_per_1k_output=0.015)
    plan = {"name": "plan", "type": "openai-compatible", "subscription": True, "url": "http://p"}
    pool = SimpleNamespace(backend_info=lambda m: API, backend_infos=lambda m: [API, plan])
    res = ChatResult(content="x", prompt_tokens=1000, completion_tokens=0)
    assert usage.account_alone(db, reg, pool, "m", "plan", res, "judge") == 0
    assert usage.account_alone(db, reg, pool, "m", "or", res, "judge") == pytest.approx(0.003)
    assert MeridianUsage(MeridianConfig(), client=None, db=db) is not None
