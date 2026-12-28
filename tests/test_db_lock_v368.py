"""v0.181.368: a second final status for an operator action froze the router. `_set_action` read
the action through the database while its own transaction held the database's lock, so the thread
waited for itself and every request waited behind it."""

import ast
import threading
from pathlib import Path

import pytest

from foundry_router import control_center as CC
from foundry_router.db import Database, OwnedLock
from tests.test_control_center import COORD, cc, login  # noqa: F401
from tests.test_prep_queue_api import _beat, _claim, _post

ROOT = Path(__file__).resolve().parent.parent


def _in_time(fn, seconds=20):
    """fn() on a thread of its own: a hang is a failure, not a stopped test run."""
    out = {}

    def run():
        try:
            out["r"] = fn()
        except BaseException as e:                                # noqa: BLE001
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "it hangs"
    if "e" in out:
        raise out["e"]
    return out["r"]


@pytest.mark.parametrize("first", CC.FINAL_ACTION)
def test_a_second_final_status_answers_and_the_first_one_stays(client, cc, first):  # noqa: F811
    _beat(client)
    for second in ("applied", "rejected", "failed"):           # what a coordinator can report
        r = _post(client, "add", entry_kind="patch", message="m", source=r"C:\p.patch")
        assert r.status_code == 200, r.text
        aid = r.json()["action_id"]
        _claim(client)

        def report(status):
            return _in_time(lambda: client.post(
                f"/v1/foundry/control/actions/{aid}/status", headers=COORD,
                json={"source_id": "coordinator:ws", "status": status, "detail": "d"}))
        if first in ("expired", "cancelled"):                   # these end on the router's side
            assert _in_time(lambda: cc._set_action(aid, first, "router", "d"))["status"] == first
        else:
            assert report(first).status_code == 200
        r = report(second)
        assert r.status_code == 200, r.text
        assert cc.action_view(aid)["status"] == first
    # and everything else still works
    assert _in_time(lambda: client.get("/health")).status_code == 200


def test_a_nested_use_raises_instead_of_waiting_for_itself(tmp_path):
    db = Database(tmp_path / "x.sqlite")
    with pytest.raises(RuntimeError, match="already held by this thread"):
        with db._lock:
            db.query_one("SELECT 1 AS n")
    assert _in_time(lambda: db.query_one("SELECT 1 AS n"))["n"] == 1      # given back
    lk = OwnedLock()
    assert lk.acquire() and lk.locked()
    got = []
    t = threading.Thread(target=lambda: got.append(lk.acquire(timeout=0.05)))
    t.start()
    t.join()
    assert got == [False]                                     # another thread waits as before
    lk.release()
    assert lk.acquire(False)


# calls that read or write through the database's lock themselves
_TAKES = {"query", "query_one", "query_all", "execute", "executemany", "log_event", "action_view",
          "task_view", "session_view", "settings", "alert", "alerts", "actions", "transaction",
          "read_many"}


def _nested(tree) -> list:
    """(line, call) of each call on self.db, or of a method that uses it, inside a
    `with self._tx()` / `with <db>._lock` block."""
    bad = []

    def holds(node) -> bool:
        for it in node.items:
            src = ast.unparse(it.context_expr)
            if src.endswith("._tx()") or src.endswith("db._lock"):
                return True
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)) and holds(node):
            for st in node.body:
                for x in ast.walk(st):
                    if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute):
                        on = ast.unparse(x.func.value)
                        if x.func.attr in _TAKES and (on == "self" or on == "db"
                                                      or on.endswith(".db")):
                            bad.append((x.lineno, ast.unparse(x.func)))
    return bad


def test_no_router_code_uses_the_database_inside_its_own_transaction():
    bad = []
    for p in sorted((ROOT / "foundry_router").rglob("*.py")):
        for line, call in _nested(ast.parse(p.read_text(encoding="utf-8"))):
            bad.append(f"{p.relative_to(ROOT).as_posix()}:{line} {call}")
    assert not bad, bad
    # the check sees the fault it is for
    assert _nested(ast.parse("def f(self):\n  with self._tx() as c:\n    return self.action_view(1)\n"))
    assert _nested(ast.parse("def f(self):\n  with self.db._lock:\n    self.db.query('x')\n"))


def test_the_container_reports_a_router_that_does_not_answer():
    import yaml
    d = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    hc = d["services"]["foundry-router"]["healthcheck"]
    assert "/health" in " ".join(hc["test"]) and hc["retries"] >= 3 and hc["start_period"]
