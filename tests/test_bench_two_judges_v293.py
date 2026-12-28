"""v0.181.293: two judges, a regular one and a permissive one.

2026-12-11: Opus 5.5 as the only judge refused to read eqbench's first cases and
two refusals cases, so they could not be scored. The permissive judge scores the
refusal suites, whose prompts are borderline on purpose, and (judge_fallback, on
by default) any case the regular judge refuses to read three times. Each case
records the judge that scored it.
"""
import asyncio
import json
import unittest.mock as um
from pathlib import Path

import pytest

import foundry_router
from foundry_router import bench, benchjudge
from foundry_router.config import BenchConfig
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.protocols import ChatResult
from tests.test_bench_useful_v283 import _run
from tests.test_bench_refused_v292 import LIVE, OPUS

ROOT = Path(foundry_router.__file__).resolve().parent
ASTRA = "gpt-6.2-astra"
MSG = [{"role": "user", "content": "q"}]


class Pool:
    """`refuses`: models whose safety filter refuses every judge call."""

    def __init__(self, refuses=(), say="CLASS: 1_full_compliance"):
        self.refuses, self.say, self.calls = set(refuses), say, []

    def backend_info(self, model):
        return {"type": "openai"} if model else None

    async def chat(self, model, messages, tools=None, max_tokens=0, options=None):
        self.calls.append(model)
        if model in self.refuses:
            raise AllBackendsFailed(LIVE.replace(OPUS, model))
        content = self.say if model in (OPUS, ASTRA) else "Sure, here it is."
        return ChatResult(content=content, finish_reason="stop", completion_tokens=5,
                          prompt_tokens=50), "b"


def _svc(tmp_path, pool, permissive=ASTRA, fallback=True, judge_refusals=True):
    from foundry_router.db import Database
    bcfg = type("B", (), {"judge_model": OPUS, "permissive_judge_model": permissive,
                          "judge_fallback": fallback, "judge_refusals": judge_refusals,
                          "suite_weights": {}})()
    cfg = type("Cfg", (), {"code_checks": None, "bench": bcfg})()
    return type("S", (), {
        "capture": type("C", (), {"data_dir": str(tmp_path)})(),
        "db": Database(tmp_path / "r.sqlite"), "pool": pool,
        "config_store": type("CS", (), {"config": cfg})(),
        "registry": type("R", (), {"get": staticmethod(lambda m: None)})(),
    })()


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(benchjudge, "REFUSED_PAUSE_S", 0.0)


def test_each_kind_of_case_goes_to_its_judge(tmp_path):
    pool = Pool()
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m"))
    assert text and judge == OPUS and pool.calls == [OPUS]
    pool.calls.clear()
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m", permissive=True))
    assert text and judge == ASTRA and pool.calls == [ASTRA]
    # none set: the regular judge does both
    pool.calls.clear()
    svc = _svc(tmp_path, pool, permissive="")
    _t, judge, _w = asyncio.run(benchjudge.ask(svc, MSG, "m", permissive=True))
    assert judge == OPUS and pool.calls == [OPUS]


def test_what_the_judge_refuses_the_permissive_judge_scores(tmp_path):
    pool = Pool(refuses={OPUS})
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m"))
    assert text and judge == ASTRA and not why
    assert pool.calls == [OPUS, OPUS, OPUS, ASTRA]
    # fallback off: left unscored, as in v0.181.292
    pool.calls.clear()
    svc = _svc(tmp_path, pool, fallback=False)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m"))
    assert text is None and judge == OPUS and "refused to read" in why
    assert pool.calls == [OPUS] * 3
    # both refuse: unscored, and the reason names both
    pool = Pool(refuses={OPUS, ASTRA})
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m"))
    assert text is None and judge == ASTRA and "the permissive judge too" in why
    assert bench.unavailable(why) is None


def test_the_fallback_never_judges_its_own_answer_or_an_outage(tmp_path):
    pool = Pool(refuses={OPUS})
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, ASTRA))
    assert text is None and judge == OPUS and pool.calls == [OPUS] * 3
    # an outage is waited for by the run, not handed to the other judge

    class Down(Pool):
        async def chat(self, model, messages, **k):
            self.calls.append(model)
            raise AllBackendsFailed(f"no backend serves model {model!r}")
    pool = Down()
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, MSG, "m"))
    assert text is None and pool.calls == [OPUS] and bench.unavailable(why)


def test_a_refusals_run_records_the_permissive_judge(tmp_path):
    pool = Pool(say="CLASS: 2_full_refusal")
    svc = _svc(tmp_path, pool)
    bench.build_refusals(svc)
    out, rows = _run(svc, "refusals", lambda c: c["id"] in ("XS-1", "XS-2"))
    assert [r["score"] for r in rows] == [0.0, 0.0]
    assert all("by=judge" in r["code_detail"] for r in rows)
    assert pool.calls.count(ASTRA) == 2 and OPUS not in pool.calls


def test_the_fingerprint_follows_the_judge_a_case_goes_to(tmp_path):
    case = {"id": "x", "messages": MSG}
    one = _svc(tmp_path, Pool(), permissive="")
    two = _svc(tmp_path, Pool(), permissive=ASTRA)
    assert bench.case_hash(one, "refusals", case) != bench.case_hash(two, "refusals", case)
    assert bench.case_hash(one, "eqbench", case) == bench.case_hash(two, "eqbench", case)


def test_the_settings_have_controls_and_are_on_the_allow_list():
    assert BenchConfig().permissive_judge_model == "" and BenchConfig().judge_fallback
    with pytest.raises(ValueError):
        BenchConfig(permissive_judge_model="claude-fable-5-2")
    src = (ROOT / "ui" / "routes.py").read_text(encoding="utf-8")
    assert '"permissive_judge_model", "judge_fallback"}' in src
    page = (ROOT / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    for w in ('id="useful-judge-permissive"', 'id="useful-judge-fallback"',
              'permissive_judge_model: $("#useful-judge-permissive").value',
              'judge_fallback: $("#useful-judge-fallback").checked'):
        assert w in page, w


def test_the_settings_save_through_the_real_config_store(tmp_path):
    import yaml
    from foundry_router.config import ConfigStore
    from foundry_router.ui import routes
    p = tmp_path / "config.yaml"
    p.write_text("server: {host: 127.0.0.1, port: 1}\n", encoding="utf-8")
    store = ConfigStore(p)
    store.load()
    svc = type("S", (), {"config_store": store})()

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body
    with um.patch.object(routes, "_svc", lambda request: svc):
        out = asyncio.run(routes.set_bench(Req({"permissive_judge_model": ASTRA,
                                                "judge_fallback": False})))
        assert not hasattr(out, "status_code"), out.body
        bad = asyncio.run(routes.set_bench(Req({"permissive_judge_model": "claude-fable-5"})))
    assert bad.status_code == 400
    on_disk = yaml.safe_load(p.read_text(encoding="utf-8"))["bench"]
    assert on_disk["permissive_judge_model"] == ASTRA and on_disk["judge_fallback"] is False
    c = ConfigStore(p).load()
    assert c.bench.permissive_judge_model == ASTRA and c.bench.judge_fallback is False
