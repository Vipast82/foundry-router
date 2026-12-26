"""v0.181.288: OpenRouter as a backend, and its catalog in Foundry.

An OpenRouter backend serves only the models picked for it out of the ~475
OpenRouter lists; the catalog keeps OpenRouter's public list (free and paid,
prices per million tokens, what is new, repriced or gone); the account box reads
the key's spend and free requests left; the key is never handed back.
"""
import asyncio
import json
from pathlib import Path

import yaml

import foundry_router
from foundry_router import openrouter as orr
from foundry_router.config import BackendConfig, ConfigStore
from foundry_router.db import Database


def _entry(mid, pin="0.000001", pout="0.000004", **kw):
    e = {"id": mid, "name": kw.pop("name", mid), "created": 1796000000,
         "description": "a model", "context_length": 131072,
         "architecture": {"input_modalities": kw.pop("ins", ["text"]),
                          "output_modalities": kw.pop("outs", ["text"])},
         "pricing": {"prompt": pin, "completion": pout, **kw.pop("pricing", {})},
         "top_provider": {"context_length": 131072, "max_completion_tokens": 32768},
         "supported_parameters": kw.pop("params", ["tools", "max_tokens"]),
         "is_open_weight": kw.pop("open", False)}
    e.update(kw)
    return e


LIST = [
    _entry("openai/gpt-6-luna", "0.0000002", "0.0000012",
           pricing={"input_cache_read": "0.00000005",
                    "overrides": [{"min_prompt_tokens": 272000, "prompt": "0.0000004",
                                   "completion": "0.0000024"}]},
           params=["tools", "reasoning", "structured_outputs"],
           benchmarks={"artificial_analysis": {"intelligence_index": 61, "coding_index": 55,
                                               "agentic_index": None}}),
    _entry("google/gemma-4-31b-it:free", "0", "0", ins=["text", "image"], open=True),
    _entry("google/lyria-3-pro-preview", "0", "0", outs=["audio"], params=[]),
    _entry("openrouter/auto", "-1", "-1"),
    _entry("~recursive/flint-latest:free", "0", "0",
           alias_target={"slug": "recursive/flint-v1.1", "name": "Flint"}),
]


def test_a_backend_at_openrouter_is_an_openrouter_backend():
    b = BackendConfig(name="x", type="openai-compatible", url="https://openrouter.ai/api/v1")
    assert orr.is_openrouter(b) and b.effective_flavor == "openrouter"
    assert orr.is_openrouter({"name": "y", "type": "openai-compatible",
                              "url": "http://anywhere/v1", "flavor": "openrouter"})
    # another flavor named at that host, or another host: not
    assert not orr.is_openrouter(BackendConfig(name="z", type="openai-compatible",
                                               url="https://openrouter.ai/api/v1",
                                               flavor="cliproxyapi"))
    assert not orr.is_openrouter(BackendConfig(name="w", type="openai-compatible",
                                               url="http://notopenrouter.ai.evil/v1"))
    assert BackendConfig(name="s", type="openai-compatible", url="http://h:1/v1",
                         flavor="llamacpp").effective_flavor == "llamacpp"


def test_it_serves_only_the_picked_models_openrouter_still_lists():
    cfg = {"models": ["b", "gone", "a", "b"]}
    assert orr.visible(cfg, ["a", "b", "c"]) == ["b", "a"]
    assert orr.visible({"models": []}, ["a", "b"]) == []


def test_the_pool_serves_the_picks_not_the_whole_list(tmp_path):
    from foundry_router.pool.internal import BackendState, InternalPool

    class Proto:
        async def list_models(self):
            return [f"m{i}" for i in range(475)]
    s = BackendState(config=BackendConfig(name="openrouter", type="openai-compatible",
                                          url="https://openrouter.ai/api/v1",
                                          models=["m3", "m9", "retired"]),
                     protocol=Proto())
    from foundry_router.connections import Models
    db = Database(tmp_path / "d.sqlite")
    pool = type("P", (), {"db": db, "plan_models": Models(db)})()
    asyncio.run(InternalPool._check_backend(pool, s))
    assert s.models == ["m3", "m9"] and s.healthy
    s.config.models = []
    asyncio.run(InternalPool._check_backend(pool, s))
    assert s.models == []                        # nothing picked serves nothing


def test_one_entry_gives_the_facts_a_person_picks_by():
    r = orr.row(LIST[0])
    assert (r["in"], r["out"], r["cache_read"]) == (0.2, 1.2, 0.05)
    assert r["long"] == {"above": 272000, "in": 0.4, "out": 2.4}
    assert r["tools"] and r["reasoning"] and r["structured"] and not r["vision"]
    assert (r["intelligence"], r["coding"], r["agentic"]) == (61, 55, None)
    assert r["author"] == "openai" and r["context"] == 131072 and r["max_out"] == 32768
    free = orr.row(LIST[1])
    assert free["free"] and free["free_variant"] and free["vision"] and free["open_weight"]
    preview = orr.row(LIST[2])
    assert preview["free"] and not preview["free_variant"] and not preview["chat"]
    batch = orr.row(_entry("openai/gpt-6-sol:batch", endpoints=["/api/v1/batches"]))
    assert not batch["chat"]                  # batch API only: nothing a chat can call
    assert orr.row(_entry("a/b", endpoints=["/api/v1/chat/completions"]))["chat"]
    auto = orr.row(LIST[3])
    assert auto["in"] is None and not auto["free"]      # -1: the price depends on the pick
    assert orr.row(LIST[4])["alias_of"] == "recursive/flint-v1.1"


def test_the_catalog_keeps_what_is_new_repriced_and_gone(tmp_path):
    db = Database(tmp_path / "d.sqlite")
    first = orr.store(db, LIST)
    assert first["new"] == [] and first["total"] == 5   # the first fill flags nothing
    second = list(LIST[1:]) + [_entry("openai/gpt-6-luna", "0.0000001", "0.000001"),
                               _entry("x-ai/grok-7", "0.000003", "0.000015")]
    second = [e for e in second if e["id"] != "openrouter/auto"]
    out = orr.store(db, second)
    assert out["new"] == ["x-ai/grok-7"] and out["repriced"] == ["openai/gpt-6-luna"]
    assert out["gone"] == ["openrouter/auto"]
    svc = type("S", (), {"db": db, "pool": None, "config_store": type("C", (), {
        "config": type("A", (), {"backend_pool": type("B", (), {"internal": type("I", (), {
            "backends": []})()})()})()})()})()
    cat = orr.catalog(svc)
    by = {m["id"]: m for m in cat["models"]}
    assert by["x-ai/grok-7"]["new"] and not by["google/gemma-4-31b-it:free"]["new"]
    assert (by["openai/gpt-6-luna"]["prev_in"], by["openai/gpt-6-luna"]["prev_out"]) == (0.2, 1.2)
    assert by["openrouter/auto"]["gone_at"]
    # counted: what a chat can use (lyria answers in audio)
    assert cat["counts"] == {"total": 4, "free": 2, "paid": 2, "tools": 4}
    assert "20 requests a minute" in cat["free_limits"]
    # a short answer is a partial one: nothing is marked gone
    assert orr.store(db, LIST[:1])["gone"] == []


def _store(tmp_path, monkeypatch, backends):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-not-real")
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({"server": {"host": "127.0.0.1", "port": 1},
                                 "backend_pool": {"internal": {"backends": backends}}}),
                 encoding="utf-8")
    store = ConfigStore(p)
    store.load()
    rebuilt = []

    async def rebuild():
        rebuilt.append(1)
    return p, type("S", (), {"config_store": store, "rebuild_pool": staticmethod(rebuild),
                             "pool": None, "db": Database(tmp_path / "d.sqlite")})(), rebuilt


def test_adding_the_backend_and_picking_models(tmp_path, monkeypatch):
    p, svc, rebuilt = _store(tmp_path, monkeypatch, [])
    asyncio.run(orr.add_backend(svc))
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    b = raw["backend_pool"]["internal"]["backends"][0]
    assert b["api_key"] == "${OPENROUTER_API_KEY}"           # a reference, never the key
    assert b["flavor"] == "openrouter" and b["url"] == orr.API and b["models"] == []
    assert svc.config_store.config.backend_pool.internal.backends[0].api_key == "sk-or-test-not-real"
    out = asyncio.run(orr.pick(svc, "openrouter", ["a/x", "b/y", "a/x"], []))
    assert out["picked"] == ["a/x", "b/y"]
    out = asyncio.run(orr.pick(svc, "", ["c/z"], ["a/x"]))
    assert out["picked"] == ["b/y", "c/z"] and len(rebuilt) == 3
    assert "sk-or-test" not in p.read_text(encoding="utf-8")
    try:
        asyncio.run(orr.add_backend(svc))
        raise AssertionError("a second one with the same name")
    except ValueError as e:
        assert "already exists" in str(e)


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._b = code, body

    def json(self):
        return self._b


def test_the_account_box_never_hands_back_the_key_or_its_label(tmp_path, monkeypatch):
    _, svc, _ = _store(tmp_path, monkeypatch, [
        {"name": "openrouter", "type": "openai-compatible", "url": orr.API,
         "api_key": "${OPENROUTER_API_KEY}", "flavor": "openrouter"}])
    seen = {}

    class Http:
        def __init__(self, resp):
            self.resp = resp

        async def get(self, url, headers=None, timeout=None):
            seen.update(url=url, auth=headers["Authorization"])
            return self.resp
    svc.http = Http(_Resp(200, {"data": {
        "label": "sk-or-v1-abc...xyz", "usage": 3.2, "usage_daily": 0.41, "usage_weekly": 1.5,
        "usage_monthly": 3.2, "limit": None, "limit_remaining": None, "is_free_tier": False,
        "free_model_daily_requests": {"used": 7, "limit": 1000, "remaining": 993}}}))
    a = asyncio.run(orr.account(svc))
    assert a["ok"] and a["usage_daily"] == 0.41 and a["free_model_daily_requests"]["remaining"] == 993
    assert "label" not in a and "sk-or" not in json.dumps(a)
    assert seen == {"url": f"{orr.API}/key", "auth": "Bearer sk-or-test-not-real"}
    svc.http = Http(_Resp(401, {}))
    assert "refused the key" in asyncio.run(orr.account(svc))["error"]
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    svc.config_store.reexpand()
    assert "no key" in asyncio.run(orr.account(svc))["error"]


def test_no_backend_yet_says_so(tmp_path, monkeypatch):
    _, svc, _ = _store(tmp_path, monkeypatch, [])
    assert asyncio.run(orr.account(svc))["error"] == "no OpenRouter backend yet"
    try:
        asyncio.run(orr.pick(svc, "", ["a"], []))
        raise AssertionError("picked with no backend")
    except ValueError as e:
        assert "no OpenRouter backend" in str(e)


def test_the_daily_poll_fills_the_catalog(tmp_path):
    from foundry_router.registry.openrouter_ingest import poll_openrouter
    from foundry_router.registry.models_db import ModelRegistry
    db = Database(tmp_path / "d.sqlite")

    class Client:
        async def get(self, url, timeout=None):
            r = _Resp(200, {"data": LIST})
            r.raise_for_status = lambda: None
            return r
    n = asyncio.run(poll_openrouter(db, ModelRegistry(db), Client(), force=True))
    assert n == 5
    assert db.query_one("SELECT COUNT(*) AS n FROM openrouter_models")["n"] == 5


def test_the_routes_and_the_page():
    from foundry_router.ui import routes
    paths = {r.path for r in routes.router.routes}
    assert {"/admin/api/openrouter/catalog", "/admin/api/openrouter/refresh",
            "/admin/api/openrouter/account", "/admin/api/openrouter/pick",
            "/admin/api/openrouter/backend"} <= paths
    src = Path(routes.__file__).read_text(encoding="utf-8")
    assert "if openrouter.is_openrouter(getattr(state, \"config\", None)):" in src   # Test checks the key
    static = Path(foundry_router.__file__).parent / "ui" / "static"
    page = (static / "index.html").read_text(encoding="utf-8")
    assert '"OpenRouter":     tabOpenRouter' in page
    assert '["Backends",    ["Pool", "OpenRouter", "Model Registry", "Host Admin"]]' in page
    tab = page[page.index("async function tabOpenRouter("):page.index("function orWirePicks(")]
    for k in ('api("openrouter/catalog")', 'api("openrouter/refresh"', 'api("openrouter/backend"',
              'api("openrouter/account")', "provider-keys/${d.key_name}", 'type="password"'):
        assert k in tab, k
    assert 'api("openrouter/pick"' in page[page.index("function orWirePicks("):]
    assert '{id: "openrouter", label: "OpenRouter' in page
    setup = (static / "setup.html").read_text(encoding="utf-8")
    assert 'openrouter: {label: "OpenRouter' in setup and 'flavor: "openrouter"' in setup


def test_an_empty_catalog_is_filled_without_waiting_out_the_day(tmp_path):
    """v0.181.289: after the .288 deploy the price poll had run within the day, so
    it skipped and the new catalog stayed empty until the next day."""
    from foundry_router.registry.openrouter_ingest import KV_LAST_POLL, poll_openrouter
    from foundry_router.registry.models_db import ModelRegistry
    from foundry_router.db import utcnow
    db = Database(tmp_path / "d.sqlite")
    db.kv_set(KV_LAST_POLL, utcnow())          # polled minutes ago
    calls = []

    class Client:
        async def get(self, url, timeout=None):
            calls.append(url)
            r = _Resp(200, {"data": LIST})
            r.raise_for_status = lambda: None
            return r
    assert asyncio.run(poll_openrouter(db, ModelRegistry(db), Client())) == 5
    # filled now, so the day's wait applies again
    assert asyncio.run(poll_openrouter(db, ModelRegistry(db), Client())) == 0
    assert len(calls) == 1
