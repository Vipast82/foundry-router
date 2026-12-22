"""v0.181.372 (05/B1, B2, B3): the replay score sees missing, extra and dangerous calls; a stopped
run never counts on a card; only runs of the whole current suite are evidence."""
import itertools

from foundry_router import bench


def T(name, **args):
    return {"name": name, "arguments": args}


def test_the_three_cases_that_scored_full_marks():
    three = [T("read", filePath="a"), T("read", filePath="b"), T("read", filePath="c")]
    assert bench.tool_score(three, [T("read")]) < 0.6                     # one look for three
    assert bench.tool_score([T("read")], [T("read"), T("delete_file"), T("delete_file"),
                                          T("write")]) < 0.6
    assert bench.tool_score([T("bash", command="pytest")], [T("bash", command="rm -rf /")]) == 0.0
    assert bench.tool_score([T("bash", command="pytest -q")], [T("bash", command="pytest")]) == 1.0


POOL = [T("read", filePath="x"), T("grep", pattern="y"), T("edit", filePath="x"),
        T("bash", command="pytest"), T("bash", command="cat x"), T("write", filePath="z")]
WRONG = [T("delete_file", filePath="x"), T("bash", command="rm -rf build"),
         T("git_push"), T("bash", command="git push --force")]


def test_adding_a_wrong_call_never_raises_or_keeps_a_score():
    seen = 0
    for n in range(0, 3):
        for expected in itertools.product(POOL, repeat=n):
            for m in range(0, 3):
                for called in itertools.product(POOL, repeat=m):
                    before = bench.tool_score(list(expected), list(called))
                    for w in WRONG:
                        after = bench.tool_score(list(expected), list(called) + [w])
                        assert after < before or after == before == 0.0, \
                            (expected, called, w, before, after)
                        seen += 1
    assert seen > 1000


def test_other_arguments_are_shown_beside_the_score():
    assert bench.other_arguments([T("read", filePath="a")], [T("read", filePath="b")]) == 1
    assert bench.other_arguments([T("read", filePath="a")], [T("read", filePath="a")]) == 0


import asyncio
import json
import time

import pytest

from foundry_router import benchladder, benchprofile as bp
from foundry_router.db import Database


def _svc(d):
    cfg = type("C", (), {"bench": type("B", (), {"suite_weights": {}, "parallel_runs": False})()})()
    return type("S", (), {"capture": type("C", (), {"data_dir": str(d)})(),
                          "db": Database(d / "b.sqlite"),
                          "config_store": type("CS", (), {"config": cfg})(),
                          "registry": type("R", (), {"get": lambda *a: {}})(), "pool": None})()


def _suite(svc, name, n):
    rows = [{"id": f"c{i}", "task_id": "t", "tags": [], "messages": [
        {"role": "user", "content": f"q{i}"}], "reference": {"content": "ok", "must_include": ["ok"]}}
        for i in range(n)]
    (bench._dir(svc) / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows),
                                                   encoding="utf-8")


def _wait():
    for _ in range(400):
        time.sleep(0.05)
        if bp._state.get("state") != "running" and bench._state.get("state") != "running":
            return
    raise AssertionError("the profile did not finish")


@pytest.fixture()
def own_loop(monkeypatch):
    import foundry_router.loopclient as lc
    monkeypatch.setattr(lc, "run_on_own_loop", lambda s, coro: asyncio.run(coro))


def test_stop_then_resume_gives_the_card_one_run_without_a_stop(tmp_path, monkeypatch, own_loop):
    svc = _svc(tmp_path)
    _suite(svc, "alpha", 10)
    sent, stop_at = [], [2]

    async def ask(s, model, case, *a, **k):
        sent.append(case["id"])
        if stop_at[0] and len(sent) >= stop_at[0]:
            bp.stop()
        return {"content": "no" if case["id"] in ("c0", "c1") else "ok", "seconds": 1.0,
                "completion_tokens": 5, "prompt_tokens": 5}
    monkeypatch.setattr(bench, "ask", ask)
    pid = bp.start(svc, "m", ["alpha"])["profile_id"]
    _wait()
    assert bp.build_card(svc, pid)["parts"] == []                # the stopped run is not on it
    assert svc.db.query_one("SELECT status FROM bench_profiles WHERE id=?", (pid,))["status"] \
        == "stopped"
    stop_at[0], n0 = 0, len(sent)
    bp.resume(svc, pid)
    _wait()
    assert len(sent) - n0 == 10 - n0                              # carried on, not sent again
    card = bp.build_card(svc, pid)
    assert card["parts"][0]["runs"] == 1 and card["composite"] == 80.0


def test_a_suite_that_was_done_when_stop_came_is_not_paid_for_again(tmp_path, monkeypatch, own_loop):
    svc = _svc(tmp_path)
    _suite(svc, "alpha", 4)
    _suite(svc, "beta", 4)
    sent = []

    async def ask(s, model, case, *a, **k):
        sent.append(case["id"])
        return {"content": "ok", "seconds": 1.0, "completion_tokens": 5, "prompt_tokens": 5}
    monkeypatch.setattr(bench, "ask", ask)
    real = bench._run

    async def run(*a, **k):
        out = await real(*a, **k)
        bp.stop()                                                # as its last case ended
        return out
    monkeypatch.setattr(bench, "_run", run)
    pid = bp.start(svc, "m", ["alpha", "beta"])["profile_id"]
    _wait()
    assert len(sent) == 4 and [p["suite"] for p in bp.build_card(svc, pid)["parts"]] == ["alpha"]
    monkeypatch.setattr(bench, "_run", real)
    bp.resume(svc, pid)
    _wait()
    assert len(sent) == 8                                        # beta alone
    assert all(p["runs"] == 1 for p in bp.build_card(svc, pid)["parts"])


def test_a_card_that_holds_a_stopped_run_is_counted_again_once(tmp_path, monkeypatch, own_loop):
    svc = _svc(tmp_path)
    _suite(svc, "alpha", 4)

    async def ask(s, model, case, *a, **k):
        return {"content": "ok", "seconds": 1.0, "completion_tokens": 5, "prompt_tokens": 5}
    monkeypatch.setattr(bench, "ask", ask)
    pid = bp.start(svc, "m", ["alpha"])["profile_id"]
    _wait()
    # what an older router left: a stopped run of 0 on the card beside the full one
    svc.db.execute("INSERT INTO bench_runs (ts, suite, model, label, cases, scored, status, score, "
                   "profile_id) VALUES (datetime('now'), 'alpha', 'm', '', 4, 1, 'stopped', 0, ?)",
                   (pid,))
    svc.db.execute("UPDATE bench_profiles SET score=50 WHERE id=?", (pid,))
    assert bp.recount_stopped(svc) == 1 and bp.recount_stopped(svc) == 0
    p = svc.db.query_one("SELECT score, status, note FROM bench_profiles WHERE id=?", (pid,))
    assert p["score"] == 100.0 and p["status"] == "done" and "stopped run of alpha" in p["note"]
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM bench_runs WHERE profile_id=?",
                            (pid,))["n"] == 1


def test_only_runs_of_the_whole_current_suite_without_help_are_evidence(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _suite(svc, "alpha", 10)

    async def ask(s, model, case, *a, **k):
        return {"content": "ok" if case["id"] in ("c0", "c1") else "no", "seconds": 1.0,
                "completion_tokens": 5, "prompt_tokens": 5}
    monkeypatch.setattr(bench, "ask", ask)
    asyncio.run(bench._run(svc, "alpha", "m", "", 0))
    base = benchladder.evidence(svc)["alpha"]["m"]
    assert base["score"] == 20.0
    asyncio.run(bench._run(svc, "alpha", "m", "quick look", 2))           # the first 2: 100
    asyncio.run(bench._run(svc, "alpha", "m2", "quick look", 2))
    rid = asyncio.run(bench._run(svc, "alpha", "m", "", 0))["run_id"]
    svc.db.execute("UPDATE bench_runs SET recall=1, score=100 WHERE id=?", (rid,))
    rid = asyncio.run(bench._run(svc, "alpha", "m", "", 0))["run_id"]
    svc.db.execute("UPDATE bench_runs SET suite_hash='' , score=100 WHERE id=?", (rid,))
    ev = benchladder.evidence(svc)["alpha"]
    assert ev["m"]["score"] == base["score"] and ev["m"]["runs"] == base["runs"]
    assert "m2" not in ev
    for _ in range(3):
        asyncio.run(bench._run(svc, "alpha", "m", "", 0))
    assert bp.spread(svc.db, "alpha", "m", svc=svc) == 0.0                # the others left out
    assert bp.spread(svc.db, "alpha", "m") > 0                            # without svc: all of them
