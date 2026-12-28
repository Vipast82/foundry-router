"""v0.181.290: a model that ran out of usage is held, not scored 0.

GPT Terra's subscription ran out in the middle of a profile. Its backend went
into cooldown, every case after that failed at once with "no backend serves
model", and eighteen suites were scored 0 in three seconds, with no way to send
those cases again short of rerunning every suite. A run now holds the case
while the model or the judge cannot be reached, for up to [bench]
wait_for_model_hours, and stops as interrupted after that (its profile too).
Retry failed calls sends again only the cases whose call failed.
"""
import asyncio
import json
import time
from pathlib import Path

import pytest

from foundry_router import bench, benchprofile as bp
from foundry_router.config import BenchConfig
from tests.test_bench_ladder_v245 import FLASH, _svc

NO_BACKEND = f"AllBackendsFailed: no backend serves model {FLASH!r}"
JUDGE_LIMIT = ("the judge was stopped by a guardrail: ChatGPT plus 5-hour at 100% "
               "(limit 95%), resets in 16m - use another model or wait")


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


@pytest.fixture
def naps(monkeypatch):
    """No real sleeping: every nap is recorded and counted as slept."""
    out: list = []

    async def nap(seconds, st):
        out.append(seconds)
        return seconds
    monkeypatch.setattr(bench, "_nap", nap)
    return out


def _cases(svc, suite, n, answer="ok"):
    d = bench._dir(svc)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{suite}.jsonl").write_text("".join(json.dumps(
        {"id": f"{suite}{i}", "task_id": "t",
         "messages": [{"role": "user", "content": f"q{i}"}],
         "reference": {"content": answer, "must_include": [answer]}}) + "\n"
        for i in range(n)), encoding="utf-8")


def _ask(monkeypatch, sent, down):
    """`down(case_id, call_no)` -> True while the model cannot be reached."""
    async def ask(svc_, model, case, *a, **k):
        sent.append(case["id"])
        if down(case["id"], len(sent)):
            return {"error": NO_BACKEND, "seconds": 0.0}
        return {"content": "ok", "seconds": 1.0, "completion_tokens": 5, "prompt_tokens": 50}
    monkeypatch.setattr(bench, "ask", ask)


def _sync_threads(monkeypatch):
    import foundry_router.loopclient as lc
    monkeypatch.setattr(lc, "run_on_own_loop", lambda svc_, coro: asyncio.run(coro))


def _wait_idle(mod, key, timeout=10.0):
    """Until the run or profile in slot `key` stops running. Pass the slot the
    call returned: a run takes its backend's slot (bench.slot_of: "strata" for
    FLASH here), and the default slot "" may still say "done" or "idle" from
    before while the work runs in its own."""
    assert mod._slot(key).get("state") in ("running", "done"), mod._slot(key)
    t0 = time.time()
    while time.time() - t0 < timeout:
        if mod._slot(key).get("state") != "running":
            return
        time.sleep(0.02)
    raise AssertionError(f"still running in slot {key!r}")


# ---- what counts as "cannot be reached" -------------------------------------------

def test_the_errors_of_the_terra_run_are_waits_and_say_how_long():
    assert bench.unavailable(NO_BACKEND) == bench.WAIT_DEFAULT_S
    assert bench.unavailable(JUDGE_LIMIT) == 16 * 60 + 30
    # never longer than half an hour between looks
    assert bench.unavailable("usage limit reached, resets in 1h 11m") == bench.WAIT_MAX_NAP_S
    assert bench.unavailable("HTTP 429 Too Many Requests") == bench.WAIT_DEFAULT_S
    assert bench.unavailable("budget rule 'codex': 40/40 calls in 60 min; next slot in 2m") == 150
    # the case's own failures are not waits
    for own in ("", "HTTPStatusError: 400 Bad Request: context length exceeded",
                "JSONDecodeError: Expecting value", "no Luau type check is set up"):
        assert bench.unavailable(own) is None, own


# ---- a run holds the case --------------------------------------------------------

def test_a_run_holds_the_case_until_the_model_is_back(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 4)
    sent: list = []
    # the model is out for calls 2-4, which are all case alpha1
    _ask(monkeypatch, sent, lambda cid, n: 2 <= n <= 4)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert out["status"] == "done" and out["score"] == 100.0 and out["errors"] == 0
    assert sent == ["alpha0", "alpha1", "alpha1", "alpha1", "alpha1", "alpha2", "alpha3"]
    assert naps == [bench.WAIT_DEFAULT_S] * 3
    rows = svc.db.query("SELECT case_id, score, error FROM bench_results ORDER BY id")
    assert [(r["case_id"], r["score"], r["error"]) for r in rows] == [
        (f"alpha{i}", 100.0, "") for i in range(4)]
    assert "waiting" not in bench._slot("")


def test_past_the_wait_the_run_stops_interrupted_and_resume_carries_on(tmp_path, monkeypatch,
                                                                         naps):
    svc = _svc(tmp_path, wait_for_model_hours=1)
    _cases(svc, "alpha", 4)
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: cid != "alpha0")
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert out["status"] == "interrupted" and out["gave_up"]["at"] == 1
    assert sum(naps) == pytest.approx(3600)
    run = svc.db.query_one("SELECT * FROM bench_runs WHERE id=?", (out["run_id"],))
    assert run["status"] == "interrupted"
    assert "could not be reached for 1.0 h" in run["note"] and "Resume carries on" in run["note"]
    # nothing scored 0: only the case it answered is stored
    assert [r["case_id"] for r in svc.db.query("SELECT case_id FROM bench_results")] == ["alpha0"]
    # the model is back: Resume sends the rest
    sent.clear()
    _ask(monkeypatch, sent, lambda cid, n: False)
    again = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0, resume=out["run_id"]))
    assert again["status"] == "done" and again["score"] == 100.0
    assert sent == ["alpha1", "alpha2", "alpha3"]


def test_zero_hours_stops_at_once_without_scoring(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path, wait_for_model_hours=0)
    _cases(svc, "alpha", 3)
    _ask(monkeypatch, [], lambda cid, n: True)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert out["status"] == "interrupted" and naps == []
    assert svc.db.query("SELECT * FROM bench_results") == []
    note = svc.db.query_one("SELECT note FROM bench_runs")["note"]
    assert "wait for a model" in note


def test_a_stop_while_waiting_ends_the_run_stopped(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 2)
    _ask(monkeypatch, [], lambda cid, n: True)

    async def nap(seconds, st):
        st["stop"] = True
        return 1.0
    monkeypatch.setattr(bench, "_nap", nap)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert out["status"] == "stopped" and "gave_up" not in out
    assert svc.db.query_one("SELECT status FROM bench_runs")["status"] == "stopped"


def test_a_judge_out_of_usage_holds_the_check_not_the_answer(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 2)
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: False)
    checks: list = []

    async def score_one(svc_, case, got):
        checks.append(case["id"])
        if len(checks) == 1:
            return {"score": None, "tools": 0.0, "code": None, "answer": None,
                    "exact": None, "code_detail": "why=unchecked", "error": JUDGE_LIMIT}
        return {"score": 100.0, "tools": 0.0, "code": None, "answer": None,
                "exact": None, "code_detail": "", "error": ""}
    monkeypatch.setattr(bench, "score_one", score_one)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert out["status"] == "done" and out["score"] == 100.0 and out["unchecked"] == 0
    assert sent == ["alpha0", "alpha1"]            # the model was asked once a case
    assert checks == ["alpha0", "alpha0", "alpha1"]
    assert naps == [16 * 60 + 30]


def test_the_live_state_says_what_it_waits_for(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 1)
    _ask(monkeypatch, [], lambda cid, n: n == 1)
    seen: list = []

    async def nap(seconds, st):
        seen.append(dict(st["waiting"]))
        return seconds
    monkeypatch.setattr(bench, "_nap", nap)
    asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    w = seen[0]
    assert w["case"] == "alpha0" and w["judge"] is False and NO_BACKEND in w["why"]
    assert w["limit_s"] == 6 * 3600 and w["next_try"] > time.time()


# ---- a profile stops with it -------------------------------------------------------

def _profile(svc, names, status="running"):
    return svc.db.execute("INSERT INTO bench_profiles (ts, model, label, suites, repeats, "
                          "status) VALUES (datetime('now'), ?, '', ?, 1, ?)",
                          (FLASH, json.dumps(names), status))


def test_a_profile_stops_at_the_suite_that_gave_up(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path, wait_for_model_hours=1)
    for s in ("alpha", "beta", "gamma"):
        _cases(svc, s, 2)
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: cid.startswith("beta"))
    pid = _profile(svc, ["alpha", "beta", "gamma"])
    asyncio.run(bp._run(svc, pid, FLASH, ["alpha", "beta", "gamma"], "", 1, 0))
    assert not any(c.startswith("gamma") for c in sent)       # nothing after it ran
    p = svc.db.query_one("SELECT status, note FROM bench_profiles WHERE id=?", (pid,))
    assert p["status"] == "interrupted" and p["note"].startswith("beta: ")
    runs = {r["suite"]: r for r in svc.db.query("SELECT * FROM bench_runs")}
    assert runs["alpha"]["profile_id"] == pid and runs["beta"]["profile_id"] is None
    assert bp.missing(svc, pid) == ["beta", "gamma"]
    # Resume carries beta on at its case and runs gamma
    sent.clear()
    _ask(monkeypatch, sent, lambda cid, n: False)
    _sync_threads(monkeypatch)
    out = bp.resume(svc, pid)
    assert out["slot"] == "strata"
    _wait_idle(bp, out["slot"])
    assert sent == ["beta0", "beta1", "gamma0", "gamma1"]
    assert svc.db.query_one("SELECT status FROM bench_profiles WHERE id=?",
                            (pid,))["status"] == "done"


# ---- Retry failed calls -------------------------------------------------------------

def _damaged_run(svc, suite, pid=None, errors=("x1", "x2")):
    """A run like Terra's: some cases answered, some scored 0 for a failed call."""
    rid = svc.db.execute(
        "INSERT INTO bench_runs (ts, suite, model, label, cases, scored, status, score, "
        "suite_hash, profile_id) VALUES (datetime('now'), ?, ?, ?, 3, 3, 'done', 33.3, ?, ?)",
        (suite, FLASH, f"profile {pid}" if pid else "", bench.suite_hash(svc, suite), pid))
    for cid in (f"{suite}0", f"{suite}1", f"{suite}2"):
        bad = cid[-1] != "0"
        svc.db.execute("INSERT INTO bench_results (run_id, case_id, task_id, tags, score, "
                       "error, code_detail) VALUES (?,?,?,?,?,?,?)",
                       (rid, cid, "t", "[]", 0.0 if bad else 100.0,
                        NO_BACKEND if bad else "", ""))
    return rid


def test_failed_rows_are_failed_calls_and_judges_out_of_reach_only(tmp_path):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    rid = _damaged_run(svc, "alpha")
    svc.db.execute("INSERT INTO bench_results (run_id, case_id, score, error, code_detail) "
                   "VALUES (?, 'u1', NULL, 'no Luau type check is set up', 'why=unchecked')",
                   (rid,))
    svc.db.execute("INSERT INTO bench_results (run_id, case_id, score, error, code_detail) "
                   "VALUES (?, 'u2', NULL, ?, 'why=unchecked')", (rid, JUDGE_LIMIT))
    rows = bench.failed_rows(svc.db, [rid])[rid]
    got = {r["case_id"] for r in svc.db.query(
        f"SELECT case_id FROM bench_results WHERE id IN ({','.join('?' * len(rows))})",
        tuple(rows))}
    assert got == {"alpha1", "alpha2", "u2"}
    assert bench.runs(svc.db)[0]["failed_calls"] == 3


def test_retry_failed_calls_on_a_profile_sends_only_those(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    _cases(svc, "beta", 3)
    pid = _profile(svc, ["alpha", "beta"], status="done")
    ra = _damaged_run(svc, "alpha", pid)
    rb = _damaged_run(svc, "beta", pid)
    assert bp.profiles(svc.db)[0]["failed_calls"] == 4
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: False)
    _sync_threads(monkeypatch)
    out = bp.retry_failed(svc, pid)
    assert out["retried"] == 4 and out["retried_suites"] == ["alpha", "beta"]
    _wait_idle(bp, out["slot"])
    assert sorted(sent) == ["alpha1", "alpha2", "beta1", "beta2"]
    for rid in (ra, rb):
        r = svc.db.query_one("SELECT * FROM bench_runs WHERE id=?", (rid,))
        assert r["status"] == "done" and r["score"] == 100.0 and r["profile_id"] == pid
        assert svc.db.query_one("SELECT COUNT(*) AS n FROM bench_results WHERE run_id=?",
                                (rid,))["n"] == 3
    assert svc.db.query_one("SELECT status FROM bench_profiles WHERE id=?",
                            (pid,))["status"] == "done"
    assert bp.profiles(svc.db)[0]["failed_calls"] == 0
    assert bp.retry_failed(svc, pid)["error"] == f"profile {pid} has no failed calls"


def test_retry_refuses_a_changed_suite_and_a_profile_run_alone(tmp_path):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    pid = _profile(svc, ["alpha"], status="done")
    rid = _damaged_run(svc, "alpha", pid)
    out = bench.retry_failed(svc, rid)
    assert out["state"] == "refused" and "Retry failed calls on that profile" in out["error"]
    _cases(svc, "alpha", 4)                                        # rebuilt since
    out = bp.retry_failed(svc, pid)
    assert out["state"] == "refused" and "has changed since run" in out["error"]
    # nothing was taken out of the card
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM bench_results")["n"] == 3


def test_retry_failed_calls_on_a_run_alone(tmp_path, monkeypatch, naps):
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    rid = _damaged_run(svc, "alpha")
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: False)
    _sync_threads(monkeypatch)
    out = bench.retry_failed(svc, rid)
    assert out["retried"] == 2
    _wait_idle(bench, out["slot"])
    assert sent == ["alpha1", "alpha2"]
    r = svc.db.query_one("SELECT * FROM bench_runs WHERE id=?", (rid,))
    assert r["status"] == "done" and r["score"] == 100.0


# ---- the setting ---------------------------------------------------------------------

def test_the_wait_is_a_setting_with_a_control_and_on_the_allow_list(tmp_path):
    assert BenchConfig().wait_for_model_hours == 6.0
    with pytest.raises(ValueError):
        BenchConfig(wait_for_model_hours=-1)
    src = (Path(bench.__file__).parent / "ui" / "routes.py").read_text(encoding="utf-8")
    assert '"reuse_unchanged_cases", "wait_for_model_hours",' in src
    assert '"wait_for_model_hours": float(getattr(cfg, "wait_for_model_hours", 6.0))' in src
    page = (Path(bench.__file__).parent / "ui" / "static" / "index.html").read_text(
        encoding="utf-8")
    assert 'id="rs-wait"' in page and 'wait_for_model_hours: Math.max(0, +$("#rs-wait")' in page
    assert "bench/profile/retry" in page and "retry_failed: +btn.dataset.id" in page
    assert "b.waiting ?" in page


def test_the_routes_retry(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from foundry_router.ui import routes
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    pid = _profile(svc, ["alpha"], status="done")
    _damaged_run(svc, "alpha", pid)
    app = FastAPI()
    app.include_router(routes.router)
    app.state.svc = svc
    monkeypatch.setattr(routes, "_svc", lambda request: svc)
    c = TestClient(app)
    called = []
    monkeypatch.setattr(bp, "retry_failed", lambda s, i: called.append(i) or {"retried": 2})
    assert c.post("/admin/api/bench/profile/retry", json={"id": pid}).json()["retried"] == 2
    monkeypatch.setattr(bench, "retry_failed",
                        lambda s, i: {"state": "refused", "error": "no"})
    r = c.post("/admin/api/bench/run", json={"retry_failed": 5})
    assert r.status_code == 409 and r.json()["error"] == "no"
    assert called == [pid]
