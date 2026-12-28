"""v0.181.282: disk space. Pruned pages go back to the disk (storage.py), the Data
page shows what takes the space, a low disk is warned about, and the control center
no longer keeps re-sent history past its retention."""

import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_router import storage


@pytest.fixture(autouse=True)
def _idle():
    storage._state.clear()
    storage._state["state"] = "idle"
    storage._stop.clear()
    storage._full_at.clear()
    storage._warned["at"] = 0.0
    yield
    t = storage._thread
    if t is not None:
        t.join(30)


def _fill(path: Path, mode: str = "none", rows: int = 3000, keep: int = 100) -> None:
    """A WAL database with `rows` rows of 4 KB, all but `keep` of them deleted."""
    c = sqlite3.connect(str(path), isolation_level=None)
    c.execute(f"PRAGMA auto_vacuum={mode.upper()}")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    c.execute("BEGIN")
    c.executemany("INSERT INTO t (body) VALUES (?)", [("x" * 4000,)] * rows)
    c.execute("COMMIT")
    c.execute("DELETE FROM t WHERE id > ?", (keep,))
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()


class _Store:
    def __init__(self, raw: dict | None = None):
        self.raw = {}
        self.config = SimpleNamespace(data_retention=_cfg(**(raw or {})),
                                      training_capture=SimpleNamespace(prep_hours=24,
                                                                       archive_hours=24))


def _cfg(**kw):
    from foundry_router.config import DataRetentionConfig
    return DataRetentionConfig(**kw)


class _DB:
    """Enough of Database for storage.py: kv and the event log."""
    def __init__(self):
        self.path = ":memory:"
        self.kv: dict = {}
        self.events: list = []

    def kv_get(self, k):
        return self.kv.get(k)

    def kv_set(self, k, v):
        self.kv[k] = v

    def log_event(self, level, source, message, detail=""):
        self.events.append((level, source, message))


def _svc(tmp_path, db=None, **cfg):
    data = tmp_path / "data"
    (data / "training").mkdir(parents=True, exist_ok=True)
    cap = SimpleNamespace(cfg=SimpleNamespace(store_path="", prep_hours=24),
                          data_dir=str(data), _store=None)
    return SimpleNamespace(db=db or _DB(), capture=cap, config_store=_Store(cfg))


def _wait():
    t = storage._thread
    if t is not None:
        t.join(60)
    return dict(storage._state)


def _rows(path):
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        c.close()


def test_inspect_shows_the_free_space_inside_a_database(tmp_path):
    p = tmp_path / "a.sqlite"
    _fill(p)
    info = storage.inspect(p)
    assert info["exists"] and info["auto_vacuum"] == "none"
    assert info["reclaimable"] > 0.9 * info["bytes"]          # almost all of it was deleted
    assert info["live_bytes"] < info["bytes"]
    assert storage.inspect(tmp_path / "missing.sqlite") == {"path": str(tmp_path / "missing.sqlite"),
                                                            "exists": False}


def test_a_full_rewrite_gives_the_space_back_and_switches_to_steps(tmp_path):
    svc = _svc(tmp_path)
    p = tmp_path / "data" / "training" / "prepared" / "normalized.sqlite"
    p.parent.mkdir(parents=True)
    _fill(p)
    before = p.stat().st_size
    st = storage.start(svc, "prepared/normalized.sqlite", full=True)
    assert st["state"] == "running", st
    st = _wait()
    assert st["state"] == "done", st
    info = storage.inspect(p)
    assert info["auto_vacuum"] == "incremental"
    assert p.stat().st_size < before / 5
    assert info.get("wal_bytes", 0) == 0                       # the WAL went back too
    assert _rows(p) == 100                                     # nothing that was kept is lost
    assert st["freed"] > 0 and storage.history(svc)[0]["key"] == "prepared/normalized.sqlite"
    assert any("given back" in e[2] for e in svc.db.events)


def test_steps_give_free_pages_back_in_an_incremental_database(tmp_path):
    svc = _svc(tmp_path)
    p = tmp_path / "data" / "training" / "prepared" / "blobs.sqlite"
    p.parent.mkdir(parents=True)
    _fill(p, mode="incremental")
    before = p.stat().st_size
    assert storage.inspect(p)["free_pages"] > storage.STEP_PAGES / 2
    storage.start(svc, "prepared/blobs.sqlite")
    st = _wait()
    assert st["state"] == "done" and st["mode"] == "incremental", st
    assert storage.inspect(p)["free_pages"] == 0
    assert p.stat().st_size < before / 5 and _rows(p) == 100


def test_refusals(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    p = tmp_path / "data" / "training" / "prepared" / "curated.sqlite"
    p.parent.mkdir(parents=True)
    _fill(p)
    r = storage.start(svc, "prepared/curated.sqlite")               # steps on a mode-none file
    assert r["state"] == "refused" and "one full shrink" in r["refused"]
    assert storage.start(svc, "nope")["state"] == "refused"
    assert "does not exist" in storage.start(svc, "prepared/raw/raw.sqlite")["refused"]
    monkeypatch.setattr(storage, "disk", lambda svc: {"where": "x", "free": 10, "total": 100,
                                                      "used": 90, "used_pct": 90.0})
    r = storage.start(svc, "prepared/curated.sqlite", full=True)
    assert r["state"] == "refused" and "needs" in r["refused"]
    from foundry_router import training_prep
    monkeypatch.setattr(training_prep, "running", lambda: True)
    monkeypatch.setattr(storage, "disk", lambda svc: {"where": "x", "free": 1 << 50})
    r = storage.start(svc, "prepared/curated.sqlite", full=True)
    assert r["state"] == "refused" and "preparation" in r["refused"]
    assert not storage.running()


def test_the_hourly_pass_steps_any_time_and_rewrites_only_in_the_quiet_hour(tmp_path, monkeypatch):
    svc = _svc(tmp_path, shrink_min_mb=1, shrink_min_pct=10, shrink_full_hour=4)
    root = tmp_path / "data" / "training" / "prepared"
    root.mkdir(parents=True)
    _fill(root / "normalized.sqlite")                       # mode none: needs its rewrite
    noon = time.mktime((2026, 12, 7, 12, 0, 0, 0, 0, -1))
    four = time.mktime((2026, 12, 7, 4, 30, 0, 0, 0, -1))
    assert storage.auto(svc, now=noon) is None              # not in the quiet hour
    st = storage.auto(svc, now=four)
    assert st and st["mode"] == "full" and st["why"].startswith("automatic")
    _wait()
    assert storage.inspect(root / "normalized.sqlite")["auto_vacuum"] == "incremental"
    _fill(root / "blobs.sqlite", mode="incremental")        # in steps: any time
    st = storage.auto(svc, now=noon)
    assert st and st["key"] == "prepared/blobs.sqlite" and st["mode"] == "incremental"
    _wait()
    assert storage.auto(svc, now=noon) is None              # nothing left worth it
    svc.config_store.config.data_retention.auto_shrink = False
    _fill(root / "curated.sqlite", mode="incremental")
    assert storage.auto(svc, now=noon) is None


def test_the_routers_own_database_is_rewritten_only_when_allowed(tmp_path):
    from foundry_router.db import Database
    p = tmp_path / "data" / "foundry.sqlite"
    p.parent.mkdir(parents=True)
    _fill(p)                                                # made before v0.181.282: mode none
    db = Database(p)
    try:
        svc = _svc(tmp_path, db=db, shrink_min_mb=1, shrink_full_hour=4)
        four = time.mktime((2026, 12, 7, 4, 30, 0, 0, 0, -1))
        assert storage.auto(svc, now=four) is None          # main: not automatically
        svc.config_store.config.data_retention.shrink_full_main = True
        st = storage.auto(svc, now=four)
        assert st and st["key"] == "main"
        st = _wait()
        assert st["state"] == "done", st
        assert storage.inspect(p)["auto_vacuum"] == "incremental"
        db.execute("INSERT INTO kv(key, value) VALUES ('after', 'shrink')")   # still works
        assert db.kv_get("after") == "shrink"
    finally:
        db.close()


def test_new_databases_start_in_incremental_mode(tmp_path):
    from foundry_router.capture import CaptureStore
    from foundry_router.db import Database
    db = Database(tmp_path / "f.sqlite")
    db.close()
    assert storage.inspect(tmp_path / "f.sqlite")["auto_vacuum"] == "incremental"
    cs = CaptureStore(tmp_path / "cap" / "capture.sqlite")
    cs.conn.close()
    assert storage.inspect(tmp_path / "cap" / "capture.sqlite")["auto_vacuum"] == "incremental"


def test_low_disk_is_warned_about_once_in_a_while(tmp_path, monkeypatch):
    svc = _svc(tmp_path, warn_free_gb=20, warn_used_pct=90)
    monkeypatch.setattr(storage, "disk", lambda svc: {"where": "/data", "free": int(5e9),
                                                      "total": int(1e12), "used": int(995e9),
                                                      "used_pct": 99.5})
    assert "5.0 GB free" in storage.warn(svc, now=1000.0)
    storage.warn(svc, now=2000.0)
    assert [e[0] for e in svc.db.events] == ["warning"]      # once, not every hour
    storage.warn(svc, now=1000.0 + storage.WARN_EVERY)
    assert len(svc.db.events) == 2
    ok = {"where": "/data", "free": int(500e9), "total": int(1e12), "used": int(500e9), "used_pct": 50.0}
    assert storage.low(svc.config_store.config.data_retention, ok) == ""
    assert "% used" in storage.low(_cfg(warn_free_gb=0, warn_used_pct=40), ok)


def test_training_jobs_wait_while_a_training_store_is_shrunk(tmp_path, monkeypatch):
    from foundry_router import training_archive, training_prep
    svc = _svc(tmp_path)
    storage._state.update(state="running", kind="prepared", label="Prepared store")
    assert storage.touches_training()
    assert training_prep.due(svc) is False
    monkeypatch.setattr(training_archive, "destination", lambda svc: object())
    monkeypatch.setattr(training_archive, "_cfg", lambda svc: SimpleNamespace(archive_hours=24))
    assert training_archive.due(svc) is False
    storage._state.update(kind="main")
    assert not storage.touches_training()
    storage._state.update(state="idle")


def test_the_storage_page_routes(app, client):
    r = client.get("/admin/api/storage?refresh=1")
    assert r.status_code == 200
    s = r.json()
    assert s["disk"]["free"] > 0 and s["settings"]["auto_shrink"] is True
    main = next(d for d in s["databases"] if d["key"] == "main")
    assert main["exists"] and main["auto_vacuum"] == "incremental"
    r = client.post("/admin/api/storage/shrink", json={"key": "main"})
    assert r.status_code == 200 and r.json()["shrink"]["key"] == "main"
    _wait()
    assert storage._state["state"] == "done"
    r = client.post("/admin/api/storage/shrink", json={"key": "capture"})
    assert r.status_code == 409 and "does not exist" in r.json()["error"]
    r = client.post("/admin/api/config/data_retention", json={
        "auto_shrink": False, "shrink_min_mb": 64, "shrink_min_pct": 5, "shrink_full_hour": -1,
        "shrink_full_main": True, "warn_free_gb": 50, "warn_used_pct": 80})
    assert r.status_code == 200
    c = app.state.services.config_store.config.data_retention
    assert (c.auto_shrink, c.shrink_min_mb, c.shrink_min_pct, c.shrink_full_hour,
            c.shrink_full_main, c.warn_free_gb, c.warn_used_pct) == (False, 64, 5, -1, True, 50, 80)
    assert client.post("/admin/api/config/data_retention",
                       json={"shrink_full_hour": 30}).status_code == 400
    page = client.get("/ui").text
    assert "function storageCard" in page and "storage/shrink" in page


def test_training_buttons_wait_for_a_shrink(app, client):
    storage._state.update(state="running", kind="capture", label="Training capture store")
    try:
        r = client.post("/admin/api/training/prep", json={})
        assert r.status_code == 409 and "being shrunk" in r.json()["error"]
        r = client.post("/admin/api/training/capture/compact", json={})
        assert r.status_code in (400, 409)            # 400 when capture is not set up
    finally:
        storage._state.update(state="idle")


# -- control center: re-sent history ---------------------------------------------

def test_re_sent_history_past_retention_is_not_kept(app):
    from foundry_router.control_center import _past_retention
    st = {"retention_days": 14}
    now = 1_800_000_000.0
    assert _past_retention(st, now, now - 15 * 86400)
    assert not _past_retention(st, now, now - 13 * 86400)
    assert not _past_retention(st, now, None) and not _past_retention(st, now, 0)
    assert not _past_retention({"retention_days": 0}, now, 1.0)
    cc = app.state.services.control
    db = app.state.services.db
    t = cc.clock()
    db.execute("INSERT INTO cc_parts (part_id, message_id, session_id, project_id, kind, ts, text, "
               "data, seq, received_ts) VALUES ('old', 'm', 's', 'p', 'text', ?, 'x', '{}', 1, ?)",
               (t - 50 * 86400, t))
    db.execute("INSERT INTO cc_parts (part_id, message_id, session_id, project_id, kind, ts, text, "
               "data, seq, received_ts) VALUES ('new', 'm', 's', 'p', 'text', ?, 'x', '{}', 2, ?)",
               (t - 86400, t))
    db.execute("INSERT INTO cc_coord_events (event_id, project_id, task_id, kind, ts, detail, "
               "received_ts) VALUES ('e-old', 'p', 'T', 'error', ?, '{}', ?)", (t - 40 * 86400, t))
    cc.prune()
    left = {r["part_id"] for r in db.query("SELECT part_id FROM cc_parts")}
    assert "old" not in left and "new" in left
    assert not db.query("SELECT 1 FROM cc_coord_events WHERE event_id='e-old'")
