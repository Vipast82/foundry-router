"""v0.181.335: a dataset build that failed tries once more soon, then waits for the usual
time (it waited prep_hours, 24 h, while the alert said it carried on)."""
import json
import time

from foundry_router import training_prep
from tests.test_training_prep import _capture, _svc


class KV(dict):
    def kv_get(self, k):
        return self.get(k)

    def kv_set(self, k, v):
        self[k] = v


def _status(tmp_path, **st):
    (tmp_path / "training").mkdir(exist_ok=True)
    (tmp_path / "training" / "prep-status.json").write_text(json.dumps(st))


def test_one_early_try_per_run_of_failures(tmp_path, monkeypatch):
    st = _capture(tmp_path)
    svc = _svc(tmp_path, st)
    svc.db = KV()
    svc.db.path = str(tmp_path / "foundry.sqlite")
    t0 = time.time()
    _status(tmp_path, state="error", finished=t0, error_ts=t0, error="boom")
    assert training_prep.due(svc, now=t0 + 60) is False                 # not at once
    assert training_prep.due(svc, now=t0 + training_prep.ERROR_RETRY_S + 1) is True
    # the router starts the worker: that uses the early try (a refused start keeps it)
    monkeypatch.setattr(training_prep.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(training_prep, "leave_out", lambda svc: {"at": 0})
    training_prep._start(svc)
    assert svc.db.kv_get(training_prep.ERROR_KEY) == "1"
    # the retry failed too: no more early tries, the usual schedule (finished + prep_hours)
    t1 = t0 + 3600
    _status(tmp_path, state="error", finished=t1, error_ts=t1, error="boom again")
    assert training_prep.due(svc, now=t1 + training_prep.ERROR_RETRY_S + 1) is False
    assert training_prep.due(svc, now=t1 + 25 * 3600) is True
    # a good build clears it: the next failure gets its early try again
    _status(tmp_path, state="done", finished=t1)
    training_prep.due(svc, now=t1 + 60)
    assert not svc.db.kv_get(training_prep.ERROR_KEY)
    _status(tmp_path, state="error", finished=t1 + 100, error_ts=t1 + 100, error="x")
    assert training_prep.due(svc, now=t1 + 100 + training_prep.ERROR_RETRY_S + 1) is True


def test_a_worker_that_fails_stamps_the_error_and_is_retried(tmp_path, monkeypatch):
    from foundry_router import training_prep_worker
    from tests.test_training_prep import _args
    st = _capture(tmp_path)
    svc = _svc(tmp_path, st)
    svc.db = KV()

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(training_prep_worker, "write_version", boom)
    assert training_prep_worker.main(_args(tmp_path, st)) == 1
    run = training_prep.status(svc)["run"]
    assert run["state"] == "error" and "disk full" in run["error"] and run["error_ts"] > 0
    assert training_prep.due(svc, now=run["error_ts"] + training_prep.ERROR_RETRY_S + 1)
