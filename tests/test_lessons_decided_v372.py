"""v0.181.372 (05/L1): a decided lesson stays decided when newer findings of its kind arrive,
and a stopped pass writes nothing. From the review's reproduction (r5_lessons.py)."""
import asyncio
import types

import pytest

from foundry_router import lessons as L
from foundry_router.db import Database

BASE = "keyboard copy is shown at touch sizes on the settings screen number "


def _f(i, task=None):
    return {"id": f"f{i}", "text": BASE + str(i), "source": "review", "severity": "",
            "task_id": task or f"VQ-{i}", "ts": float(i)}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    rows = [_f(i) for i in range(1, 5)]

    class Emb:
        n, stop_at = 0, None

        async def embed(self, t):
            self.n += 1
            if self.stop_at and self.n >= self.stop_at:
                L.stop()
            return [1.0, 0.0]
    db = Database(tmp_path / "l.sqlite")
    cfg = types.SimpleNamespace(enabled=True, min_seen=3, min_tasks=2, cluster_similarity=0.8,
                                max_findings=100)
    emb = Emb()
    svc = types.SimpleNamespace(db=db, semcache=emb, config_store=types.SimpleNamespace(
        config=types.SimpleNamespace(lessons=cfg)))
    monkeypatch.setattr(L, "MAX_CLUSTER_SHARE", 1.0)
    monkeypatch.setattr(L, "collect", lambda svc, lim, log=None: sorted(
        [dict(r) for r in rows], key=lambda r: -r["ts"]))
    yield svc, rows, emb


def _lessons(svc):
    return svc.db.query("SELECT id, anchor, state, seen FROM lessons ORDER BY id")


@pytest.mark.parametrize("decision", ["rejected", "active"])
def test_a_newer_finding_of_a_decided_kind_is_not_offered_again(world, decision):
    svc, rows, _ = world
    asyncio.run(L.mine(svc))
    (first,) = _lessons(svc)
    assert first["state"] == "proposed" and first["seen"] == 4
    L.decide(svc, first["id"], decision, rule="Use touch copy on touch sizes.")
    rows.append(_f(9))                                   # newer: the cluster's new anchor
    out = asyncio.run(L.mine(svc))
    assert out["new"] == 0
    (again,) = _lessons(svc)
    assert again["id"] == first["id"] and again["state"] == decision and again["seen"] == 5


def test_a_cluster_whose_anchor_is_gone_is_matched_by_closeness(world):
    svc, rows, _ = world
    asyncio.run(L.mine(svc))
    (first,) = _lessons(svc)
    L.decide(svc, first["id"], "rejected")
    rows[:] = [_f(i, f"VQ-{i}") for i in range(10, 14)]   # none of the old findings
    asyncio.run(L.mine(svc))
    assert [(r["id"], r["state"]) for r in _lessons(svc)] == [(first["id"], "rejected")]


def test_one_decided_lesson_takes_one_cluster_of_a_pass():
    """Two mistakes close to one rejected lesson: the second is offered."""
    known = [{"id": 1, "anchor": "old", "state": "rejected", "vec": [1.0, 0.0]}]
    a = {"anchor": "a", "anchor_vec": [1.0, 0.0], "members": [{"id": "a"}]}
    b = {"anchor": "b", "anchor_vec": [1.0, 0.0], "members": [{"id": "b"}]}
    first = L._match(a, known, 0.8)
    assert first["id"] == 1
    first["taken"] = True
    assert L._match(b, known, 0.8) is None


def test_a_stopped_pass_writes_and_drops_nothing(world):
    svc, rows, emb = world
    asyncio.run(L.mine(svc))
    before = _lessons(svc)
    svc.db.execute("DELETE FROM lesson_findings")       # every finding has to be read again
    emb.n, emb.stop_at = 0, 1
    out = asyncio.run(L.mine(svc))
    assert out["state"] == "stopped" and out["gone"] == 0 and out["new"] == 0
    assert _lessons(svc) == before                       # the waiting candidate is still there
