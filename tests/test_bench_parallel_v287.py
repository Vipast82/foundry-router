"""v0.181.287: runs on different backends at once, carried-over cases, and
Update everything.

One run held the whole benchmark because the first suites all shared one GPU.
A Strata model, a cloud model and the brain lane share nothing, so each backend
is now a slot of its own ([bench] run_groups puts backends that share hardware
in one). Bringing a card up to date carries over the cases a rebuild did not
change ([bench] reuse_unchanged_cases), and Update everything queues every
model's latest card that is not the whole benchmark at today's suites.
"""
import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

import foundry_router
from foundry_router import bench, benchcard, benchprofile as bp
from foundry_router.config import BenchConfig
from tests.test_bench_ladder_v245 import BRAIN, FLASH, SONNET, _svc


@pytest.fixture(autouse=True)
def _clean():
    def reset():
        for mod in (bench, bp):
            for k in list(mod._slots):
                if k:
                    del mod._slots[k]
                    mod._locks.pop(k, None)
            mod._state.clear()
            mod._state.update({"state": "idle"})
        bp._queue.clear()
    reset()
    yield
    reset()


def _cases(svc, suite, ids, answer="ok"):
    """A suite whose cases want `answer`; ids: [(id, prompt)]."""
    (bench._dir(svc) / f"{suite}.jsonl").write_text("".join(json.dumps(
        {"id": cid, "task_id": "t", "messages": [{"role": "user", "content": prompt}],
         "reference": {"content": answer, "must_include": [answer]}}) + "\n"
        for cid, prompt in ids), encoding="utf-8")


def _fake_ask(monkeypatch, sent, wrong=(), delay=0.0):
    async def ask(svc_, model, case, *a, **k):
        if delay:
            await asyncio.sleep(delay)
        sent.append((model, case["id"]))
        return {"content": "no" if case["id"] in wrong else "ok", "seconds": 1.0,
                "completion_tokens": 5, "prompt_tokens": 50}
    monkeypatch.setattr(bench, "ask", ask)


# ---- slots ---------------------------------------------------------------------

def test_each_backend_is_its_own_slot(tmp_path):
    svc = _svc(tmp_path)
    assert bench.slot_of(svc, FLASH) == "strata"
    assert bench.slot_of(svc, BRAIN) == "lane"
    assert bench.slot_of(svc, SONNET) == "meridian"
    # a model no backend serves runs where every run used to: the old slot
    assert bench.slot_of(svc, "nobody-serves-me") == ""


def test_backends_on_one_gpu_share_a_slot_and_off_means_one_slot(tmp_path):
    svc = _svc(tmp_path, run_groups={"truenas": ["strata", "lane"]})
    assert bench.slot_of(svc, FLASH) == bench.slot_of(svc, BRAIN) == "group:truenas"
    assert bench.slot_of(svc, SONNET) == "meridian"
    assert bench.slot_label("group:truenas") == "truenas (shared)"
    svc = _svc(tmp_path, parallel_runs=False)
    assert {bench.slot_of(svc, m) for m in (FLASH, BRAIN, SONNET)} == {""}


def test_run_groups_take_a_list_or_commas():
    assert BenchConfig(run_groups={"gpu": "strata, lane"}).run_groups == {"gpu": ["strata", "lane"]}
    assert BenchConfig().parallel_runs is True and BenchConfig().reuse_unchanged_cases is True


def test_a_busy_backend_refuses_and_says_what_runs_there(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    bench._slot("strata").update({"state": "running", "model": BRAIN, "suite": "guard"})
    out = bench.start(svc, "guard", FLASH)
    assert out["busy"] and out["slot"] == "strata"
    assert "strata is running" in out["error"] and "one run per backend" in out["error"]
    # ... while another backend starts
    started = []

    async def fake_run(svc_, suite, model, label, limit, *a, slot="", **k):
        started.append((model, slot))
        return {}
    monkeypatch.setattr(bench, "_run", fake_run)
    import foundry_router.loopclient as lc
    monkeypatch.setattr(lc, "run_on_own_loop", lambda svc_, coro: asyncio.run(coro))
    out = bench.start(svc, "guard", SONNET)
    assert not out.get("busy") and out["slot"] == "meridian"
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    assert started == [(SONNET, "meridian")]


def test_a_profile_on_a_busy_backend_is_refused_too(tmp_path):
    svc = _svc(tmp_path)
    bp._slot("meridian").update({"state": "running", "model": SONNET, "profile_id": 4})
    out = bp.start(svc, SONNET, ["guard"])
    assert out["busy"] and "a profile of claude-sonnet-5-5" in out["error"]
    assert 4 in bp.running_profile_ids()


def test_two_runs_on_two_backends_at_once_keep_their_own_rows(tmp_path, monkeypatch):
    """With runs side by side, the row id comes from the insert, never MAX(id)."""
    svc = _svc(tmp_path)
    _cases(svc, "alpha", [(f"c{i}", f"q{i}") for i in range(4)])
    sent: list = []
    _fake_ask(monkeypatch, sent, delay=0.01)
    outs: dict = {}

    def go(model, slot):
        outs[model] = asyncio.run(bench._run(svc, "alpha", model, "", 0, slot=slot))
    ts = [threading.Thread(target=go, args=(FLASH, "strata")),
          threading.Thread(target=go, args=(SONNET, "meridian"))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    a, b = outs[FLASH]["run_id"], outs[SONNET]["run_id"]
    assert a != b
    for model, rid in ((FLASH, a), (SONNET, b)):
        row = svc.db.query_one("SELECT model, status FROM bench_runs WHERE id=?", (rid,))
        assert row["model"] == model and row["status"] == "done"
        n = svc.db.query_one("SELECT COUNT(*) AS n FROM bench_results WHERE run_id=?", (rid,))
        assert n["n"] == 4
    assert bench.state("strata")["model"] == FLASH and bench.state("meridian")["model"] == SONNET


def test_stop_one_backend_and_the_other_carries_on(tmp_path):
    bench._slot("strata").update({"state": "running"})
    bench._slot("meridian").update({"state": "running"})
    bench.stop("strata")
    assert bench._slot("strata").get("stop") and not bench._slot("meridian").get("stop")
    bench.stop()
    assert bench._slot("meridian").get("stop")


def test_a_run_live_on_any_backend_is_not_deleted(tmp_path):
    svc = _svc(tmp_path)
    rid = svc.db.execute("INSERT INTO bench_runs (ts, suite, model, status) "
                         "VALUES (datetime('now'), 'a', ?, 'running')", (SONNET,))
    bench._slot("meridian").update({"state": "running", "run_id": rid})
    assert bench.delete_runs(svc, [rid])["refused"] == [rid]


def test_the_live_strip_has_a_lane_per_busy_backend(tmp_path):
    svc = _svc(tmp_path)
    now = time.time()
    bench._slot("strata").update({"state": "running", "model": FLASH, "suite": "guard",
                                  "cases": 10, "done": 2, "started": now - 20})
    bench._slot("meridian").update({"state": "running", "model": SONNET, "suite": "tally",
                                    "cases": 15, "done": 5, "started": now - 50})
    d = benchcard.live(svc, now)
    assert [x["slot"] for x in d["lanes"]] == ["meridian", "strata"]
    assert {x["bench"]["model"] for x in d["lanes"]} == {FLASH, SONNET}
    # the top level is the first lane: a reader of one run still reads one
    assert d["bench"]["model"] == d["lanes"][0]["bench"]["model"]
    assert d["lanes"][1]["run"]["done"] == 2


# ---- carried-over cases ----------------------------------------------------------

def test_updating_carries_over_unchanged_cases_and_sends_the_rest(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", [("c0", "q0"), ("c1", "q1"), ("c2", "q2")])
    sent: list = []
    _fake_ask(monkeypatch, sent, wrong={"c1"})
    first = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert sent == [(FLASH, "c0"), (FLASH, "c1"), (FLASH, "c2")]
    # rebuilt: c0 and c1 unchanged, c2's question changed, c3 new
    _cases(svc, "alpha", [("c0", "q0"), ("c1", "q1"), ("c2", "q2 changed"), ("c3", "q3")])
    sent.clear()
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0, reuse=True))
    assert sent == [(FLASH, "c2"), (FLASH, "c3")]
    assert out["reused"] == 2 and out["scored"] == 4
    rows = {r["case_id"]: r for r in svc.db.query(
        "SELECT * FROM bench_results WHERE run_id=?", (out["run_id"],))}
    assert rows["c0"]["code_detail"].startswith(f"reused_from={first['run_id']}")
    assert rows["c1"]["score"] < 100            # carried over as it was, a miss
    assert rows["c3"]["case_hash"] and "reused_from" not in (rows["c3"]["code_detail"] or "")
    note = svc.db.query_one("SELECT note FROM bench_runs WHERE id=?", (out["run_id"],))["note"]
    assert f"2 of 4 case(s) unchanged since run(s) {first['run_id']} carried over" in note


def test_a_run_meant_to_measure_sends_every_case(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", [("c0", "q0"), ("c1", "q1")])
    sent: list = []
    _fake_ask(monkeypatch, sent)
    asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    sent.clear()
    asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))            # a rerun
    assert len(sent) == 2
    sent.clear()
    # another model never borrows this one's answers
    asyncio.run(bench._run(svc, "alpha", SONNET, "", 0, reuse=True))
    assert len(sent) == 2


def test_a_failed_call_or_a_judge_change_is_never_carried_over(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", [("c0", "q0"), ("c1", "q1")])
    sent: list = []
    _fake_ask(monkeypatch, sent)
    rid = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))["run_id"]
    svc.db.execute("UPDATE bench_results SET error='timeout' WHERE run_id=? AND case_id='c1'",
                   (rid,))
    sent.clear()
    asyncio.run(bench._run(svc, "alpha", FLASH, "", 0, reuse=True))
    assert sent == [(FLASH, "c1")]
    # a judged suite's fingerprint includes the judge
    c = {"id": "x", "messages": []}
    a = bench.case_hash(svc, "writing", c)
    svc.config_store.config.bench = BenchConfig(judge_model="gpt-6-luna")
    assert bench.case_hash(svc, "writing", c) != a
    (tmp_path / "o").mkdir()
    assert bench.case_hash(svc, "guard", c) == bench.case_hash(
        _svc(tmp_path / "o"), "guard", c)


def test_a_rebuild_fingerprints_the_results_of_the_version_it_replaces(tmp_path):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", [("c0", "q0"), ("c1", "q1")])
    h = bench.suite_hash(svc, "alpha")
    rid = svc.db.execute("INSERT INTO bench_runs (ts, suite, model, status, suite_hash) "
                         "VALUES (datetime('now'), 'alpha', ?, 'done', ?)", (FLASH, h))
    old = svc.db.execute("INSERT INTO bench_runs (ts, suite, model, status, suite_hash) "
                         "VALUES (datetime('now'), 'alpha', ?, 'done', 'elsewhere')", (FLASH,))
    for r in (rid, old):
        for cid in ("c0", "c1"):
            svc.db.execute("INSERT INTO bench_results (run_id, case_id, score) VALUES (?,?,100)",
                           (r, cid))
    assert bench.stamp_cases(svc, "alpha") == 2
    got = {(r["run_id"], r["case_id"]): r["case_hash"] for r in svc.db.query(
        "SELECT run_id, case_id, case_hash FROM bench_results")}
    c0 = bench.cases(svc, "alpha")[0]
    assert got[(rid, "c0")] == bench.case_hash(svc, "alpha", c0)
    assert not got[(old, "c0")]                 # another version: not vouched for
    src = (Path(bench.__file__)).read_text(encoding="utf-8")
    # every build writes through a stamp first
    assert src.count("    stamp_cases(svc, name)\n    with f.open(\"w\"") == src.count(
        'f = _dir(svc) / f"{name}.jsonl"\n    stamp_cases')


# ---- Update everything -------------------------------------------------------------

def _card(svc, model, suites):
    pid = svc.db.execute("INSERT INTO bench_profiles (ts, model, label, suites, repeats, status) "
                         "VALUES (datetime('now'), ?, '', ?, 1, 'done')",
                         (model, json.dumps(suites)))
    for s in suites:
        svc.db.execute("INSERT INTO bench_runs (ts, suite, model, status, profile_id, "
                       "suite_hash, score) VALUES (datetime('now'), ?, ?, 'done', ?, ?, 80)",
                       (s, model, pid, bench.suite_hash(svc, s)))
    return pid


def test_update_everything_queues_each_models_latest_incomplete_card(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    for s in ("guard", "tally"):
        _cases(svc, s, [("c0", "q")])
    _card(svc, FLASH, ["guard"])                # an older card of flash: history
    fl = _card(svc, FLASH, ["guard"])           # lacks tally
    so = _card(svc, SONNET, ["guard", "tally"]) # whole
    calls = []
    monkeypatch.setattr(bp, "start", lambda svc_, model, suites, **k: calls.append(
        (model, list(suites), k)) or {"state": "running"})
    out = bp.update_all(svc)
    assert [x["profile_id"] for x in out["queued"]] == [fl]
    assert out["queued"][0]["suites"] == ["tally"] and out["queued"][0]["slot"] == "strata"
    assert [x["profile_id"] for x in out["up_to_date"]] == [so]
    assert calls == [(FLASH, ["tally"], {"into": fl, "reuse": True})]
    assert bp.queue_state() == []                # started, so no longer waiting


def test_a_queued_card_waits_for_its_backend_and_stop_drops_it(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "guard", [("c0", "q")])
    _cases(svc, "tally", [("c0", "q")])
    fl = _card(svc, FLASH, ["guard"])
    br = _card(svc, BRAIN, ["guard"])
    calls = []

    def fake_start(svc_, model, suites, **k):
        # as the real one: the backend is busy with that card from now on
        calls.append(model)
        bp._slot(bench.slot_of(svc_, model)).update(
            {"state": "running", "model": model, "profile_id": k["into"]})
        return {"state": "running"}
    monkeypatch.setattr(bp, "start", fake_start)
    bench._slot("strata").update({"state": "running", "model": "x", "suite": "y"})
    out = bp.update_all(svc)
    assert {x["profile_id"] for x in out["queued"]} == {fl, br}
    assert calls == [BRAIN]                      # lane is free, strata is not
    assert [j["profile_id"] for j in bp.queue_state()] == [fl]
    again = {x["profile_id"]: x["why"] for x in bp.update_all(svc)["skipped"]}
    assert again == {br: "running", fl: "already queued"}
    bench._slot("strata")["state"] = "done"
    bp._pump(svc)
    assert calls == [BRAIN, FLASH] and bp.queue_state() == []
    # stopping a backend drops what was queued for it, and only that
    bp._queue.extend([{"pid": 1, "model": FLASH, "suites": ["a"], "slot": "strata", "reuse": True},
                      {"pid": 2, "model": SONNET, "suites": ["a"], "slot": "meridian", "reuse": True}])
    bp.stop("strata")
    assert [j["profile_id"] for j in bp.queue_state()] == [2]
    assert bp.clear_queue() == 1


def test_reuse_follows_the_setting(tmp_path, monkeypatch):
    svc = _svc(tmp_path, reuse_unchanged_cases=False)
    _cases(svc, "guard", [("c0", "q")])
    _cases(svc, "tally", [("c0", "q")])
    _card(svc, FLASH, ["guard"])
    calls = []
    monkeypatch.setattr(bp, "start", lambda svc_, model, suites, **k: calls.append(k)
                        or {"state": "running"})
    bp.update_all(svc)
    assert calls[0]["reuse"] is False


# ---- routes and page -----------------------------------------------------------------

def test_the_routes_and_the_page():
    from foundry_router.ui import routes
    paths = {r.path for r in routes.router.routes}
    assert {"/admin/api/bench/profile/update-all",
            "/admin/api/bench/profile/queue/clear"} <= paths
    src = Path(routes.__file__).read_text(encoding="utf-8")
    assert '"parallel_runs", "run_groups",\n               "reuse_unchanged_cases"}' in src
    assert 'if out.get("busy"):' in src and "status_code=409" in src
    page = (Path(foundry_router.__file__).parent / "ui" / "static" / "index.html"
            ).read_text(encoding="utf-8")
    live = page[page.index("async function pfLive("):page.index("function pfPoll(")]
    assert "d.lanes" in live and ".bl-stop" in live and "slot: x.dataset.slot" in live
    assert 'api("bench/profile/queue/clear"' in live
    rs = page[page.index("function pfRunSettings("):page.index("async function pfRender(")]
    for k in ("parallel_runs:", "reuse_unchanged_cases:", "run_groups}", 'api("bench/profile/update-all"'):
        assert k in rs, k
    wire = page[page.index("function pfWireCards("):page.index("function pfCompare(")]
    assert "suites, reuse: true}" in wire
    tab = page[page.index("async function tabBench("):]
    assert 'id="pf-update-all"' in tab and 'id="pf-run-settings"' in tab
    assert 'id="pf-go" ${running' not in tab and 'id="br-go" ${running' not in tab
