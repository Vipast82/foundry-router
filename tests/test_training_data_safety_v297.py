"""v0.181.297: training data safety. Nothing that could be training data is
deleted unless a verified copy is on an initialised archive; the archive is
append-only; dataset versions are dated and never rewritten; the archive and the
dataset worker never run together; git ingest skips commits it already has; the
export loads in the Hugging Face datasets loader with one schema.

Every archive here is a folder under tmp_path (type "folder") or the fake SMB
client from test_training_archive."""

import gzip
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_router import training_archive as ta
from foundry_router import training_lock, training_prep, training_vault
from foundry_router.capture import Capture, CaptureStore
from foundry_router.db import Database

OLD = "2000-01-01 00:00:00"
SECRET = "zq-very-secret-value-7781"


class Control:
    """The control center's alert calls, recorded."""

    def __init__(self):
        self.open, self.resolved = {}, []

    def raise_alert(self, key, kind, severity, title, detail, ref):
        self.open[key] = {"kind": kind, "severity": severity, "title": title, "detail": detail}

    def _resolve(self, key, why):
        if self.open.pop(key, None) is not None:
            self.resolved.append(key)


def _svc(tmp_path, archive="", unsafe=False, init=True, **extra):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = SimpleNamespace(store_path=str(tmp_path / "data" / "training" / "capture.sqlite"), enabled=True,
                          projects=[], exclude_projects=[], include_unbound=False, retention_days=30,
                          backends=[], exclude_backends=[], personas=[], exclude_personas=[],
                          max_body_bytes=8_000_000, archive_type="folder", archive_dir=archive,
                          archive_capture=True, archive_datasets=True, archive_hours=24,
                          archive_prepared=True, archive_prepared_days=7, prep_keep_versions=3,
                          alert_spool_hours=48, blob_sweep_days=7, allowed_email_domains=[])
    for k, v in extra.items():
        setattr(cfg, k, v)
    media = SimpleNamespace(retention_days=1, tool_output_max_total_gb=0)
    conf = SimpleNamespace(training_capture=cfg, media=media,
                           data_retention=SimpleNamespace(prune_without_archive=unsafe, days={}))
    db = Database(tmp_path / "main.sqlite")
    cap = Capture(lambda: cfg, tmp_path / "data", secrets_fn=lambda: {SECRET})
    svc = SimpleNamespace(config_store=SimpleNamespace(config=conf), db=db, capture=cap,
                          control=Control())
    if init and archive and Path(archive).is_dir():
        assert ta.init(svc)["ok"]
    return svc, cfg


def _arc(tmp_path, name="nas"):
    a = tmp_path / name
    a.mkdir(parents=True, exist_ok=True)
    return a


# rows of a gated router table (interventions: training material)
def _old_rows(db, n=5, tag="old", ts=OLD, detail=""):
    for i in range(n):
        db.execute("INSERT INTO interventions (ts, persona, kind, detail) VALUES (?,?,?,?)",
                   (ts, "test", "advisor", detail or f"{tag} {i}"))


def _count(db):
    return db.query_one("SELECT COUNT(*) AS n FROM interventions WHERE persona='test'")["n"]


def _details(db):
    return sorted(r["detail"] for r in db.query("SELECT detail FROM interventions WHERE persona='test'"))


def _segments(arc, kind):
    return sorted((arc / "raw" / kind).rglob("*.jsonl.gz")) if (arc / "raw" / kind).exists() else []


def _lines(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def _prune(svc, gate):
    return gate.table(svc.db, "interventions", "persona='test' AND datetime(ts) < datetime(?)",
                      ("2001-01-01 00:00:00",), ordered=True, kind="router-interventions")


def _cap_rec(st, uid, ts, body="{}"):
    st.insert({"record_uid": uid, "ts": ts, "kind": "backend_call", "project_id": "p", "body": body,
               "bytes": len(body), "truncated": 0, "redaction": "{}", "purpose": "agent_turn"})


DAY = 86400


# -- the archive's identity ----------------------------------------------------------------------

def test_an_uninitialised_archive_holds_and_gets_nothing(tmp_path):
    arc = _arc(tmp_path)                                       # empty: an unmounted mount point
    svc, _ = _svc(tmp_path, str(arc), init=False)
    _old_rows(svc.db)
    g = training_vault.gate(svc)
    assert g.mode == "hold" and "not initialised" in g.reason
    assert _prune(svc, g) == 0 and _count(svc.db) == 5
    g.finish()
    a = svc.control.open[training_vault.HELD_KEY]
    assert "not initialised" in a["title"]
    out = ta.run(svc)                                          # the archive run copies nothing
    assert out["ok"] is False and "not initialised" in out["errors"][0]
    assert list(arc.iterdir()) == []
    st = ta.status(svc)
    assert st["initialised"] is False
    # initialised by the owner: copies and prunes go there from now on
    got = ta.init(svc)
    assert got["ok"] and got["created"] and (arc / ".foundry-archive.json").is_file()
    again = ta.init(svc)
    assert again["ok"] and not again["created"] and again["id"] == got["id"]   # kept, never replaced
    g = training_vault.gate(svc)
    assert g.mode == "archive" and g.archive == got["id"]
    assert _prune(svc, g) == 5
    g.finish()
    assert training_vault.HELD_KEY not in svc.control.open


def test_an_archive_from_before_this_release_is_marked_on_first_use(tmp_path):
    arc = _arc(tmp_path)
    (arc / "ARCHIVE.json").write_text("{}", encoding="utf-8")   # written by every run since .147
    svc, _ = _svc(tmp_path, str(arc), init=False)
    g = training_vault.gate(svc)
    assert g.mode == "archive" and (arc / ".foundry-archive.json").is_file()


def test_after_a_destination_switch_only_the_new_archive_counts(tmp_path):
    a = _arc(tmp_path, "nas-a")
    b = _arc(tmp_path, "nas-b")
    svc, cfg = _svc(tmp_path, str(a))
    jobs = tmp_path / "media"
    (jobs / "j1").mkdir(parents=True)
    (jobs / "j1" / "out.png").write_bytes(b"png")
    media = SimpleNamespace(dir=jobs)
    rows = [{"id": "j1", "op": "image", "status": "succeeded", "created_ts": 1.0}]
    assert training_vault.gate(svc).media(media, rows) == {"j1"}
    assert len(_segments(a, "media")) == 1
    cfg.archive_dir = str(b)
    assert ta.init(svc)["ok"]
    g = training_vault.gate(svc)
    assert g.archive != training_vault.archive_id(ta.Folder(str(a)))
    assert g.vault.covered_keys("media", ["j1"]) == set()     # A's copy does not count for B
    assert g.media(media, rows) == {"j1"} and len(_segments(b, "media")) == 1


# -- the prune gate ------------------------------------------------------------------------------

def test_a_prune_deletes_nothing_without_a_verified_segment(tmp_path):
    svc, _ = _svc(tmp_path)                                    # no archive set
    _old_rows(svc.db)
    g = training_vault.gate(svc)
    assert g.mode == "hold" and "no archive destination" in g.reason
    assert _prune(svc, g) == 0 and _count(svc.db) == 5
    s = g.finish()
    assert s["held"] == ["router-interventions"]
    assert training_vault.HELD_KEY in svc.control.open
    ev = svc.db.query("SELECT message FROM event_log WHERE source='training' ORDER BY id DESC LIMIT 1")
    assert ev and "no verified archive copy" in ev[0]["message"]
    # the datatools path (what the hourly loop and "Prune now" call) keeps them too
    from foundry_router import datatools
    assert datatools.prune(svc.db, {"interventions": 1}, training_vault.gate(svc)) == {}
    assert _count(svc.db) == 5


def test_operational_tables_prune_as_before_without_an_archive(tmp_path):
    from foundry_router import datatools
    svc, _ = _svc(tmp_path)                                    # no archive set
    svc.db.execute("INSERT INTO event_log(ts, level, source, message, detail) VALUES(?,?,?,?,?)",
                   (OLD, "info", "test", "old", ""))
    g = training_vault.gate(svc)
    assert g.mode == "hold"
    assert datatools.prune(svc.db, {"event_log": 1, "interventions": 1}, g) == {"event_log": 1}
    assert g.summary()["ungated"] == {"event_log": 1}
    assert "event_log" in training_vault.UNGATED_TABLES
    assert not {"request_log", "tool_call_log", "interventions", "mcp_call_log"} & \
        training_vault.UNGATED_TABLES


def test_a_prune_deletes_exactly_what_the_segment_covers(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db, 5)
    _old_rows(svc.db, 1, ts="2030-01-01 00:00:00", detail="new")        # not old: stays
    g = training_vault.gate(svc)
    assert g.mode == "archive"
    assert _prune(svc, g) == 5
    assert _details(svc.db) == ["new"]
    seg, = _segments(arc, "router-interventions")
    rows = _lines(seg)
    assert sorted(r["row"]["detail"] for r in rows) == [f"old {i}" for i in range(5)]
    idx = training_vault.index_rows(svc.db, "router-interventions")
    assert len(idx) == 1 and idx[0]["rows"] == 5 and idx[0]["archive_id"] == g.archive
    assert idx[0]["path"] == seg.relative_to(arc).as_posix()
    man = [json.loads(x) for x in (arc / "MANIFEST.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [m["path"] for m in man] == [idx[0]["path"]] and man[0]["sha256"] == idx[0]["sha256"]
    assert man[0]["archive_id"] == g.archive
    assert not list(arc.rglob("*.part"))
    g.finish()
    assert training_vault.HELD_KEY not in svc.control.open
    # a second pass writes nothing new and never touches the first segment
    before = seg.read_bytes()
    assert _prune(svc, training_vault.gate(svc)) == 0 and len(_segments(arc, "router-interventions")) == 1
    assert seg.read_bytes() == before


def test_a_small_remainder_waits_for_more_rows(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db, 3)
    assert _prune(svc, training_vault.gate(svc)) == 3          # the first segment of its kind
    _old_rows(svc.db, 2, tag="later")
    assert _prune(svc, training_vault.gate(svc)) == 0 and _count(svc.db) == 2   # waits (< 500, < a day)
    monkeypatch.setattr(training_vault, "SEG_MIN_AGE", 0)
    assert _prune(svc, training_vault.gate(svc)) == 2
    assert len(_segments(arc, "router-interventions")) == 2


def test_segment_lines_go_through_the_redactor(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db, 1, detail=f"token {SECRET} in a tool call")
    assert _prune(svc, training_vault.gate(svc)) == 1
    seg, = _segments(arc, "router-interventions")
    text = gzip.open(seg, "rt", encoding="utf-8").read()
    assert SECRET not in text and "in a tool call" in text


def test_a_row_changed_after_it_was_archived_is_kept(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db, 3)
    g = training_vault.gate(svc)
    real = g.vault.write_segment

    def write_then_change(kind, lines, **kw):
        out = real(kind, list(lines), **kw)
        svc.db.execute("UPDATE interventions SET intervention='edited' WHERE detail='old 1'")
        return out
    monkeypatch.setattr(g.vault, "write_segment", write_then_change)
    assert _prune(svc, g) == 2
    assert _details(svc.db) == ["old 1"]


def test_an_unreachable_archive_deletes_nothing_and_raises_an_alert(tmp_path):
    svc, cfg = _svc(tmp_path, str(tmp_path / "not-mounted"))
    _old_rows(svc.db)
    _cap_rec(svc.capture.store, "c1", time.time() - 90 * DAY)
    g = training_vault.gate(svc)
    assert g.mode == "hold" and "does not exist or is not mounted" in g.reason
    assert _prune(svc, g) == 0
    assert g.capture(svc.capture.store, 30) == 0
    assert g.sweep(svc.capture.store)["state"] == "held"
    s = g.finish()
    assert set(s["held"]) == {"router-interventions", "capture", "capture-blobs"}
    assert _count(svc.db) == 5
    assert svc.capture.store.ro_query("SELECT COUNT(*) AS n FROM capture_records")[0]["n"] == 1
    a = svc.control.open[training_vault.HELD_KEY]
    assert a["kind"] == "training" and a["severity"] == "high" and "not reachable" in a["title"]
    # once the archive is there (and initialised), the next pass copies, prunes, clears
    (tmp_path / "not-mounted").mkdir()
    assert ta.init(svc)["ok"]
    g = training_vault.gate(svc)
    assert _prune(svc, g) == 5 and g.capture(svc.capture.store, 30) == 1
    g.finish()
    assert training_vault.HELD_KEY not in svc.control.open
    assert training_vault.HELD_KEY in svc.control.resolved


def test_prune_without_archive_is_the_owners_switch_and_its_alerts_resolve(tmp_path):
    svc, _ = _svc(tmp_path)
    _old_rows(svc.db)
    g = training_vault.gate(svc)
    _prune(svc, g)
    g.failed["router-cc_parts"] = "an earlier copy failed"            # an open failure alert too
    g.finish()
    assert training_vault.HELD_KEY in svc.control.open
    assert f"{training_vault.FAIL_KEY}:router-cc_parts" in svc.control.open
    svc.config_store.config.data_retention.prune_without_archive = True
    g = training_vault.gate(svc)
    assert g.mode == "unsafe"
    assert _prune(svc, g) == 5 and _count(svc.db) == 0
    g.finish()
    assert svc.control.open == {}                                    # held and failed both resolved
    ev = svc.db.query("SELECT message FROM event_log WHERE source='training' ORDER BY id DESC LIMIT 1")
    assert "WITHOUT an archive copy" in ev[0]["message"]
    from foundry_router.config import DataRetentionConfig
    assert DataRetentionConfig().prune_without_archive is False       # the default keeps data


def test_a_segment_that_does_not_read_back_the_same_is_not_recorded(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db)
    real = ta.Folder.write_file

    def corrupt(self, local, rel):
        n = real(self, local, rel)
        p = self.root / rel
        b = bytearray(p.read_bytes())
        b[-1] ^= 0xFF                                       # one flipped byte on the archive
        p.write_bytes(bytes(b))
        return n
    monkeypatch.setattr(ta.Folder, "write_file", corrupt)
    g = training_vault.gate(svc)
    assert _prune(svc, g) == 0 and _count(svc.db) == 5
    assert training_vault.index_rows(svc.db) == []
    assert not (arc / "MANIFEST.jsonl").exists()
    assert not _segments(arc, "router-interventions") and not list(arc.rglob("*.part"))
    g.finish()
    a = svc.control.open[f"{training_vault.FAIL_KEY}:router-interventions"]
    assert "differs" in a["detail"]


def test_any_error_keeps_the_rows_and_raises_the_alert(tmp_path, monkeypatch):
    """Not only VaultError: a full local disk while gzipping, a sqlite error."""
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    _old_rows(svc.db)
    _cap_rec(svc.capture.store, "c1", time.time() - 90 * DAY)
    g = training_vault.gate(svc)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(g.vault, "write_segment", boom)
    assert _prune(svc, g) == 0 and _count(svc.db) == 5
    assert g.capture(svc.capture.store, 30) == 0
    jobs = tmp_path / "media"
    jobs.mkdir()
    assert g.media(SimpleNamespace(dir=jobs), [{"id": "j1", "op": "image"}]) == set()
    s = g.finish()
    assert set(s["failed"]) == {"router-interventions", "capture", "media"}
    assert "No space left" in svc.control.open[f"{training_vault.FAIL_KEY}:capture"]["detail"]
    assert svc.capture.store.ro_query("SELECT COUNT(*) AS n FROM capture_records")[0]["n"] == 1
    # the next clean pass clears them
    g2 = training_vault.gate(svc)
    _prune(svc, g2)
    g2.capture(svc.capture.store, 30)
    g2.media(SimpleNamespace(dir=jobs), [{"id": "j1", "op": "image"}])
    g2.finish()
    assert not [k for k in svc.control.open if k.startswith(training_vault.FAIL_KEY)]


def test_one_gate_owns_the_alerts(tmp_path):
    """The control center's pass leaves its result for the retention loop's gate."""
    svc, cfg = _svc(tmp_path)                                  # no archive: hold
    _old_rows(svc.db)
    side = training_vault.gate(svc, owner=False)
    _prune(svc, side)
    side.finish()
    assert svc.control.open == {}                              # the side pass raises nothing
    arc = _arc(tmp_path)
    cfg.archive_dir = str(arc)
    assert ta.init(svc)["ok"]
    owner = training_vault.gate(svc)                           # reachable now, nothing of its own held
    owner.finish()
    assert training_vault.HELD_KEY in svc.control.open         # the side pass still waits
    side = training_vault.gate(svc, owner=False)
    _prune(svc, side)
    side.finish()
    training_vault.gate(svc).finish()
    assert training_vault.HELD_KEY not in svc.control.open


def test_a_segment_is_never_overwritten(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    d = ta.destination(svc)
    v = training_vault.Vault(d, svc.db, tmp_path / "tmp", training_vault.archive_id(d))
    src = tmp_path / "f.bin"
    src.write_bytes(b"one")
    v.put_object(src, "datasets/x/f.bin", "dataset")
    src.write_bytes(b"two")
    with pytest.raises(training_vault.VaultError, match="never overwritten"):
        v.put_object(src, "datasets/x/f.bin", "dataset")
    assert (arc / "datasets" / "x" / "f.bin").read_bytes() == b"one"


def test_rename_never_replaces_a_file(tmp_path, monkeypatch):
    import os
    f = ta.Folder(str(tmp_path))
    (tmp_path / "a.part").write_bytes(b"new")
    (tmp_path / "a").write_bytes(b"old")
    with pytest.raises(FileExistsError):
        f.rename_new("a.part", "a")
    monkeypatch.setattr(os, "link", lambda s, t: (_ for _ in ()).throw(OSError("no hard links")))
    with pytest.raises(FileExistsError):                       # the no-link fallback refuses too
        f.rename_new("a.part", "a")
    assert (tmp_path / "a").read_bytes() == b"old"
    f.rename_new("a.part", "b")
    assert (tmp_path / "b").read_bytes() == b"new" and not (tmp_path / "a.part").exists()
    # SMB: smbclient.rename refuses an existing target, and nothing falls back to replace
    from tests.test_training_archive import FakeSmb
    (tmp_path / "nas" / "share").mkdir(parents=True)
    fake = FakeSmb(tmp_path / "nas")
    s = ta.Smb("srv", "share", "", "u", "p", client=fake)
    (tmp_path / "nas" / "share" / "x").write_bytes(b"old")
    (tmp_path / "nas" / "share" / "x.part").write_bytes(b"new")
    with pytest.raises(FileExistsError):
        s.rename_new("x.part", "x")
    assert (tmp_path / "nas" / "share" / "x").read_bytes() == b"old"


def test_a_manifest_line_cut_short_does_not_swallow_the_next(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    (arc / "MANIFEST.jsonl").write_text('{"path": "raw/x", "sha', encoding="utf-8")   # a failed append
    _old_rows(svc.db, 2)
    assert _prune(svc, training_vault.gate(svc)) == 2
    lines = (arc / "MANIFEST.jsonl").read_text(encoding="utf-8").split("\n")
    assert lines[0] == '{"path": "raw/x", "sha'
    assert json.loads(lines[1])["kind"] == "router-interventions"


# -- capture ---------------------------------------------------------------------------------------

def test_capture_retention_archives_text_in_place_and_zero_keeps_forever(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    st = svc.capture.store
    big = "z" * 9000                                     # stored once, as a blob reference
    body = json.dumps({"request": {"messages": [{"role": "user", "content": big}]}})
    for i in range(3):
        _cap_rec(st, f"o{i}", time.time() - 90 * DAY, body)
    _cap_rec(st, "n1", time.time())
    g = training_vault.gate(svc)
    assert g.capture(st, 0) == 0                         # 0 = keep forever
    assert st.ro_query("SELECT COUNT(*) AS n FROM capture_records")[0]["n"] == 4
    assert g.capture(st, 30) == 3
    assert [r["record_uid"] for r in st.ro_query("SELECT record_uid FROM capture_records")] == ["n1"]
    seg, = _segments(arc, "capture")
    rows = _lines(seg)
    assert len(rows) == 3 and all(r["row"]["body"]["request"]["messages"][0]["content"] == big
                                  for r in rows)          # the text, not a reference
    assert g.vault.covered_keys("capture", ["o0", "o1", "o2", "n1"]) == {"o0", "o1", "o2"}
    from foundry_router.config import TrainingCaptureConfig
    assert TrainingCaptureConfig(retention_days=0).retention_days == 0


def test_a_replaced_capture_store_is_not_taken_as_archived(tmp_path):
    """ids start again in a new store; coverage is by record_uid."""
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    first = CaptureStore(tmp_path / "cap-a.sqlite")
    _cap_rec(first, "uid-a", time.time() - 90 * DAY)
    assert training_vault.gate(svc).capture(first, 30) == 1
    second = CaptureStore(tmp_path / "cap-b.sqlite")           # restored / recreated
    _cap_rec(second, "uid-b", time.time() - 90 * DAY)
    assert second.ro_query("SELECT id FROM capture_records")[0]["id"] == \
        training_vault.index_rows(svc.db, "capture")[0]["id_lo"]          # the same id again
    assert training_vault.gate(svc).capture(second, 30) == 1
    segs = _segments(arc, "capture")
    assert len(segs) == 2
    assert {r["row"]["record_uid"] for s in segs for r in _lines(s)} == {"uid-a", "uid-b"}


def test_blobs_of_a_record_whose_text_could_not_be_read_stay_unmarked(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    st = svc.capture.store
    body = json.dumps({"request": {"messages": [{"role": "user", "content": "q" * 9000}]}})
    _cap_rec(st, "o1", time.time() - 90 * DAY, body)

    def broken(obj):
        raise KeyError("a blob is missing")
    monkeypatch.setattr(st.blobs, "unpack", broken)
    assert training_vault.gate(svc).capture(st, 30) == 1
    row = _lines(_segments(arc, "capture")[0])[0]["row"]
    assert row["body"] is None and "unpack_error" in row and "$blob" in row["body_raw"]
    assert st.query("SELECT COUNT(*) AS n FROM archived_blobs")[0]["n"] == 0


def test_the_blob_sweep_removes_only_archived_text(tmp_path):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    st = svc.capture.store
    for i, ch in enumerate("abc"):
        body = json.dumps({"request": {"messages": [{"role": "user", "content": ch * 9000}]}})
        _cap_rec(st, f"o{i}", time.time() - 90 * DAY, body)
    keep = json.dumps({"request": {"messages": [{"role": "user", "content": "k" * 9000}]}})
    _cap_rec(st, "n1", time.time(), keep)
    n_blobs = st.query("SELECT COUNT(*) AS n FROM blobs")[0]["n"]
    # a direct delete (as before v0.181.297) leaves text no record uses and no copy has
    st.prune(30)
    # 1) the copy fails: nothing is removed, the alert is raised
    g = training_vault.gate(svc)
    g.archive_blobs = lambda pairs: False
    res = st.sweep_blobs(pause=0, only_archived=True, archive_orphans=g.archive_blobs)
    assert res["state"] == "done" and res["removed"] == 0 and res["held"] >= 3
    assert st.query("SELECT COUNT(*) AS n FROM blobs")[0]["n"] == n_blobs
    # 2) the copy works: the unused text is archived, then removed; the used text stays
    g = training_vault.gate(svc)
    res = st.sweep_blobs(pause=0, only_archived=True, archive_orphans=g.archive_blobs)
    assert res["state"] == "done" and res["archived"] >= 3 and res["removed"] >= 3, res
    texts = {r["text"] for s in _segments(arc, "capture-blobs") for r in _lines(s)}
    for ch in "abc":                                          # a blob holds a message's JSON
        assert any(ch * 9000 in t for t in texts), ch
    assert not any("k" * 9000 in t for t in texts)
    assert st.query("SELECT COUNT(*) AS n FROM blobs")[0]["n"] == n_blobs - res["removed"]
    left = st.ro_query("SELECT body FROM capture_records WHERE record_uid='n1'")[0]["body"]
    assert st.blobs.unpack(json.loads(left))["request"]["messages"][0]["content"] == "k" * 9000
    assert g.ok.get("capture-blobs", 0) >= 3                  # the sweep's success is reported
    # with no archive, the clean-up holds
    svc2, _ = _svc(tmp_path / "b")
    assert training_vault.gate(svc2).sweep(svc2.capture.store)["state"] == "held"


def test_a_failed_blob_copy_raises_and_a_later_one_clears_the_alert(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, _ = _svc(tmp_path, str(arc))
    g = training_vault.gate(svc)
    real = g.vault.write_segment
    monkeypatch.setattr(g.vault, "write_segment", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert g.archive_blobs([("s1", "text")]) is False
    assert f"{training_vault.FAIL_KEY}:capture-blobs" in svc.control.open
    monkeypatch.setattr(g.vault, "write_segment", real)
    assert g.archive_blobs([("s1", "text")]) is True
    assert f"{training_vault.FAIL_KEY}:capture-blobs" not in svc.control.open


# -- media --------------------------------------------------------------------------------------

def _media_svc(tmp_path, archive, cap_gb=0.0):
    from foundry_router.media import MediaService
    svc, cfg = _svc(tmp_path, archive)
    svc.config_store.config.media = SimpleNamespace(retention_days=1, tool_output_max_total_gb=cap_gb)
    m = MediaService(svc)
    return svc, m


def _job(svc, m, jid, op="image", age_days=10, nbytes=0):
    svc.db.execute("INSERT INTO media_jobs (id, created_ts, op, status, artifacts) VALUES (?,?,?,?,?)",
                   (jid, time.time() - age_days * DAY, op, "succeeded",
                    json.dumps([{"bytes": nbytes}])))
    (m.dir / jid).mkdir(parents=True, exist_ok=True)
    (m.dir / jid / "out.png").write_bytes(b"png-" + jid.encode())


def test_media_jobs_go_only_with_their_copy(tmp_path):
    svc, m = _media_svc(tmp_path / "held", "")
    _job(svc, m, "j1")
    g = training_vault.gate(svc)
    assert m.prune(g) == 0                                    # held: row and files stay
    assert svc.db.query_one("SELECT id FROM media_jobs WHERE id='j1'") and (m.dir / "j1").is_dir()
    arc = _arc(tmp_path)
    svc, m = _media_svc(tmp_path / "kept", str(arc))
    _job(svc, m, "j1")
    assert m.prune(training_vault.gate(svc)) == 1
    assert not svc.db.query_one("SELECT id FROM media_jobs WHERE id='j1'") and not (m.dir / "j1").exists()
    seg, = _segments(arc, "media")
    files = seg.parent / (seg.name[:-len(".jsonl.gz")] + ".files")
    assert (files / "j1" / "out.png").read_bytes() == b"png-j1"


def test_the_media_size_cap_is_gated_and_alerts_with_the_disk_use(tmp_path):
    svc, m = _media_svc(tmp_path, "", cap_gb=1.0)
    for i in range(3):
        _job(svc, m, f"t{i}", op="tool", age_days=0, nbytes=600 * 1024 ** 2)
    g = training_vault.gate(svc)
    assert m.prune_tool_outputs(g) == 0                       # held: nothing over the cap goes
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM media_jobs")["n"] == 3
    g.finish()
    a = svc.control.open[training_vault.MEDIA_CAP_KEY]
    assert "GB of 1.1 GB" in a["title"] and "1.9 GB" in a["title"]
    svc.config_store.config.data_retention.prune_without_archive = True
    g = training_vault.gate(svc)
    assert m.prune_tool_outputs(g) == 2
    g.finish()
    assert training_vault.MEDIA_CAP_KEY not in svc.control.open


# -- the control center --------------------------------------------------------------------------

def test_control_center_prune_goes_through_the_gate(app, tmp_path):
    svc = app.state.services
    cc = svc.control
    old = cc.clock() - 400 * DAY
    svc.db.execute("INSERT INTO cc_feed (ts, kind, project_id, session_id, entity_id) VALUES (?,?,?,?,?)",
                   (old, "gate-test", "p", "s", "e"))

    def feed():
        return svc.db.query_one("SELECT COUNT(*) AS n FROM cc_feed WHERE kind='gate-test'")["n"]
    hold = training_vault.Gate(svc, dest=None)
    if hold.mode != "hold":                                    # the test config has an archive set
        hold = training_vault.holding(svc, "test: no archive")
    cc.prune(gate=hold)
    assert feed() == 1 and "router-cc_feed" in hold.held
    arc = _arc(tmp_path)
    d = ta.Folder(str(arc))
    training_vault.init_archive(d, tmp_path / "tmp")
    g = training_vault.Gate(svc, dest=d)
    assert g.mode == "archive", g.reason
    cc.prune(gate=g)
    assert feed() == 0
    rows = [r for s in _segments(arc, "router-cc_feed") for r in _lines(s)]
    assert any(r["row"]["kind"] == "gate-test" for r in rows)


# -- settings, routes and page ---------------------------------------------------------------

def test_the_post_handlers_clamp_and_check(app, client):
    r = client.post("/admin/api/training/capture", json={
        "retention_days": 99999, "prep_keep_versions": 0, "archive_prepared_days": 9999,
        "alert_spool_hours": -5})
    assert r.status_code == 200, r.text
    tc = app.state.services.config_store.config.training_capture
    assert (tc.retention_days, tc.prep_keep_versions, tc.archive_prepared_days,
            tc.alert_spool_hours) == (3650, 1, 365, 0)
    assert client.post("/admin/api/training/capture", json={"retention_days": 0}).status_code == 200
    assert app.state.services.config_store.config.training_capture.retention_days == 0
    assert client.post("/admin/api/training/capture", json={"retention_days": "x"}).status_code == 400
    r = client.post("/admin/api/config/data_retention", json={"prune_without_archive": "yes"})
    assert r.status_code == 400
    r = client.post("/admin/api/config/data_retention", json={"prune_without_archive": True})
    assert r.status_code == 200 and r.json()["data_retention"]["prune_without_archive"] is True
    client.post("/admin/api/config/data_retention", json={"prune_without_archive": False})
    t = client.get("/admin/api/training").json()
    assert "archive" in t and "segments" in t["archive"]
    r = client.post("/admin/api/training/archive/init", json={})
    assert r.status_code == 400 or r.json().get("ok")          # 400 when no destination is set


def test_config_clamps_an_old_large_retention_instead_of_failing(caplog):
    from foundry_router.config import CONFIG_VERSION, AppConfig, migrate_raw
    raw, notes = migrate_raw({"config_version": CONFIG_VERSION,
                              "training_capture": {"retention_days": 99999}})
    assert raw["training_capture"]["retention_days"] == 3650
    assert any("3650" in n for n in notes)
    AppConfig.model_validate(raw)                              # loads


def test_settings_routes_and_page():
    import inspect

    from foundry_router import main
    from foundry_router.config import AppConfig, TrainingCaptureConfig
    from foundry_router.ui import routes
    c = TrainingCaptureConfig()
    assert (c.archive_prepared_days, c.prep_keep_versions, c.alert_spool_hours) == (7, 3, 48)
    assert AppConfig().data_retention.prune_without_archive is False
    src = inspect.getsource(routes)
    assert '@router.post("/admin/api/training/archive/init")' in src
    m = inspect.getsource(main)
    assert "training_vault.gate, self" in m and "gate.capture, self.capture.store" in m
    assert "training_alerts.check, self" in m and "training_vault.prune_control, self" in m
    assert 'log.exception("media prune failed")' in m and 'log.exception("capture prune failed")' in m
    html = (Path(routes.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    for fid in ("cap-ret", "arc-pdays", "prep-keep", "prep-spool", "dx-unsafe", "arc-init"):
        assert f'id="{fid}"' in html, fid
    assert 'id="cap-ret" min="0"' in html and 'api("training/archive/init"' in html
    for key in ("archive_prepared_days:", "prep_keep_versions:", "alert_spool_hours:",
                "prune_without_archive: unsafe"):
        assert key in html, key
    assert html.count("Nothing is copied to the training archive first") >= 3    # manual clears say so


def test_training_alert_checks(tmp_path):
    from foundry_router import training_alerts
    svc, cfg = _svc(tmp_path, str(tmp_path / "gone"))
    svc.db.kv_set("training_archive.last", json.dumps({"finished": time.time(), "ok": False,
                                                       "errors": ["boom"]}))
    training_alerts.check(svc)
    a = svc.control.open["training:archive_failed"]
    assert a["kind"] == "training" and "boom" in a["detail"]
    svc.db.kv_set("training_archive.last", json.dumps({"finished": time.time(), "ok": True,
                                                       "errors": []}))
    training_alerts.check(svc)
    assert "training:archive_failed" not in svc.control.open


def test_capture_error_alerts_clear_after_a_clean_hour_and_survive_a_restart(tmp_path, monkeypatch):
    from foundry_router import training_alerts
    svc, _ = _svc(tmp_path)
    now = time.time()
    svc.capture.errors = 2
    training_alerts.check(svc, now=now)
    assert "training:capture_errors" in svc.control.open
    training_alerts.check(svc, now=now + 1800)                 # no new error, not an hour yet
    assert "training:capture_errors" in svc.control.open
    training_alerts.check(svc, now=now + 3700)
    assert "training:capture_errors" not in svc.control.open
    # a restart: the count starts at 0 again, below what the last process stored
    svc.db.kv_set("training_alerts.capture_errors_seen", json.dumps({"n": 9, "boot": "old", "raised": 0}))
    svc.capture.errors = 1
    training_alerts.check(svc, now=now + 4000)
    assert "training:capture_errors" in svc.control.open


# -- dataset versions and the lock ---------------------------------------------------------------

def test_dataset_versions_are_dated_and_never_overwritten(tmp_path):
    from foundry_router import training_prep_worker as w
    from foundry_training.store import TrainingStore
    store = TrainingStore(str(tmp_path / "prepared"), allow_in_repo=True)
    base = tmp_path / "datasets" / "router" / "all-sessions"
    m1 = w.write_version(store, base, "all-sessions", 32768, "json", today="2026-12-01")
    assert m1["version"] == "2026-12-01" and (base / "2026-12-01" / "manifest.json").is_file()
    assert training_prep.latest_dir(base).name == "2026-12-01"
    # the same data again: not kept, LATEST unchanged, no temporary folder left
    m2 = w.write_version(store, base, "all-sessions", 32768, "json", today="2026-12-01")
    assert m2.get("unchanged") and [v.name for v in training_prep.versions(base)] == ["2026-12-01"]
    assert not [p for p in base.iterdir() if p.name.startswith(".")]
    # different data on the same day: a second version beside it, the first untouched
    first = (base / "2026-12-01" / "manifest.json").read_bytes()
    m3 = w.write_version(store, base, "all-sessions", 4096, "object", today="2026-12-01")
    assert m3["version"] == "2026-12-01.2"
    assert (base / "2026-12-01" / "manifest.json").read_bytes() == first
    assert training_prep.latest_dir(base).name == "2026-12-01.2"
    man = json.loads((base / "2026-12-01.2" / "manifest.json").read_text(encoding="utf-8"))
    assert set(man["sha256"]) == {"train.jsonl", "validation.jsonl", "train.text.jsonl",
                                  "validation.text.jsonl"}


def test_the_archive_copies_dataset_versions_and_never_overwrites(tmp_path):
    arc = _arc(tmp_path)
    svc, cfg = _svc(tmp_path, str(arc), archive_capture=False, archive_prepared=False)
    base = tmp_path / "data" / "training" / "datasets" / "router" / "all-sessions"
    (base / "2026-12-01").mkdir(parents=True)
    (base / "2026-12-01" / "train.jsonl").write_text("v1\n", encoding="utf-8")
    (base / ".2026-12-02.tmp-1").mkdir()                       # a build in progress
    (base / ".2026-12-02.tmp-1" / "train.jsonl").write_text("half", encoding="utf-8")
    (base / "LATEST").write_text("2026-12-01", encoding="utf-8")
    out = ta.run(svc)
    assert out["ok"], out["errors"]
    assert out["datasets"]["files"] == 1
    target = arc / "datasets" / "router" / "all-sessions" / "2026-12-01" / "train.jsonl"
    assert target.read_text(encoding="utf-8") == "v1\n"
    assert not (arc / "datasets" / "router" / "all-sessions" / ".2026-12-02.tmp-1").exists()
    assert ta.run(svc)["datasets"]["files"] == 0                # verified once, not sent again
    # a file changed in place (never happens with versions, but older layouts did) is
    # written beside the archived one, which stays as it was
    (base / "2026-12-01" / "train.jsonl").write_text("v1 changed\n", encoding="utf-8")
    assert ta.run(svc)["datasets"]["files"] == 1
    assert target.read_text(encoding="utf-8") == "v1\n"
    beside = [p for p in target.parent.iterdir() if p.name.startswith("train.") and p != target]
    assert len(beside) == 1 and beside[0].read_text(encoding="utf-8") == "v1 changed\n"


def test_old_versions_leave_the_router_only_once_archived(tmp_path):
    arc = _arc(tmp_path)
    svc, cfg = _svc(tmp_path, str(arc), archive_capture=False, archive_prepared=False,
                    prep_keep_versions=1)
    base = tmp_path / "data" / "training" / "datasets" / "router" / "all-sessions"
    for v in ("2026-12-01", "2026-12-02"):
        (base / v).mkdir(parents=True)
        (base / v / "train.jsonl").write_text(v, encoding="utf-8")
    (base / "LATEST").write_text("2026-12-02", encoding="utf-8")
    out = ta.run(svc)
    assert out["ok"], out["errors"]
    assert out["datasets"]["versions_removed_locally"] == ["2026-12-01"]
    assert not (base / "2026-12-01").exists() and (base / "2026-12-02").is_dir()
    assert (arc / "datasets" / "router" / "all-sessions" / "2026-12-01" / "train.jsonl").read_text(
        encoding="utf-8") == "2026-12-01"


def test_the_archive_and_the_dataset_worker_never_run_together(tmp_path, monkeypatch):
    arc = _arc(tmp_path)
    svc, cfg = _svc(tmp_path, str(arc))
    try:
        assert training_lock.acquire("prep", alive=lambda: True)
        out = ta.run(svc)
        assert out["ok"] is False and "dataset worker is running" in out["skipped"]
        assert ta.due(svc) is False
        assert [p.name for p in arc.iterdir()] == [".foundry-archive.json"]   # nothing was copied
    finally:
        training_lock.release("prep")
    # the worker's hold ends with its process
    assert training_lock.acquire("prep", alive=lambda: False)
    assert training_lock.holder() == "" and training_lock.acquire("archive")
    try:
        before = training_prep._proc["p"]
        assert training_prep.due(svc) is False
        st = training_prep.start(svc)
        assert "archive is copying" in st["refused"]
        assert training_prep._proc["p"] is before              # no worker was started
    finally:
        training_lock.release("archive")


def test_the_prepared_snapshot_is_dated_consistent_and_kept(tmp_path):
    import sqlite3
    arc = _arc(tmp_path)
    svc, cfg = _svc(tmp_path, str(arc), archive_capture=False, archive_datasets=False,
                    archive_prepared_days=7)
    from foundry_training.store import TrainingStore
    TrainingStore(str(tmp_path / "data" / "training" / "prepared"), allow_in_repo=True)
    out = ta.run(svc)
    assert out["ok"], out["errors"]
    folder = out["prepared"]["folder"]
    assert folder == "prepared/" + time.strftime("%Y-%m-%d", time.gmtime())
    con = sqlite3.connect((arc / folder / "normalized.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    con.close()
    assert {r["kind"] for r in training_vault.index_rows(svc.db)} == {"prepared"}
    again = ta.run(svc)                                          # within 7 days: not again
    assert again["prepared"]["files"] == 0
    cfg.archive_prepared_days = 0                                # every run: a new folder beside it
    third = ta.run(svc)
    assert third["prepared"]["files"] >= 1 and third["prepared"]["folder"] != folder
    assert (arc / folder / "normalized.sqlite").is_file()


# -- git ingest -----------------------------------------------------------------------------------

def test_git_ingest_skips_commits_it_already_has(tmp_path, monkeypatch):
    from foundry_training.adapters import git as G
    from tests.training.helpers import coordinator, pipeline, profile, workspace
    pid = "fixture-game"
    ws, base, head = workspace(tmp_path)
    prof = profile(tmp_path, pid, ws)
    coordinator(tmp_path, pid, "FX-1", "ses_x", base, head)
    p = pipeline(tmp_path, [prof])
    p.ingest_coordinator(str(tmp_path / "coordinator.sqlite"))
    asked = []
    real = G.commits

    def spy(ws_, pid_, shas):
        asked.append(list(shas))
        return real(ws_, pid_, shas)
    monkeypatch.setattr(G, "commits", spy)
    first = p.ingest_git(pid)
    assert head in asked[0] and first.get("already_ingested") == 0
    assert head in p.ingested_commits(pid)
    second = p.ingest_git(pid)
    assert asked[1] == [] and second["already_ingested"] == len(asked[0])
    # what is recorded is the full sha (evidence may abbreviate; those match by prefix)
    assert p.ingested_commits(pid) and all(len(s) == 40 for s in p.ingested_commits(pid))


def test_frontier_targets_follow_keep_everything():
    from foundry_automation import schema
    assert schema.FIELDS_BY_KEY["training.export.allow_frontier_targets"].default is True
    toml = (Path(__file__).resolve().parent.parent / "foundry_coordinator" / "projects" /
            "animaluprising" / "project.example.toml").read_text(encoding="utf-8")
    assert "allow_frontier_targets = true" in toml


# -- the export --------------------------------------------------------------------------------

def test_the_export_loads_row_uniform_with_json_string_fields(tmp_path):
    from foundry_training import sessions
    chat_a = {"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
              "tools": [{"type": "function", "function": {"name": "read", "parameters": {
                  "type": "object", "properties": {"path": {"type": "string"}}}}}]}
    chat_b = {"messages": [{"role": "user", "content": "c"}, {"role": "assistant", "content": "d"}]}
    meta_a = {"tier": "gold", "models": {"m1": 2}, "tags": ["x"]}
    meta_b = {"tier": "silver", "models": {"other-model": 1, "m2": 3}, "tags": []}
    lines = [sessions.chat_line(chat_a, meta_a, "json"), sessions.chat_line(chat_b, meta_b, "json")]
    assert [set(x) for x in lines] == [{"messages", "tools", "meta"}] * 2
    assert all(isinstance(x["tools"], str) and isinstance(x["meta"], str) for x in lines)
    assert json.loads(lines[1]["tools"]) == [] and json.loads(lines[0]["meta"]) == meta_a
    assert sessions.chat_line(chat_a, meta_a, "object")["tools"] == chat_a["tools"]    # unchanged default
    p = tmp_path / "train.jsonl"
    p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    try:
        import datasets
    except ImportError:
        datasets = None
    if datasets is not None:
        ds = datasets.load_dataset("json", data_files=str(p), split="train",
                                   cache_dir=str(tmp_path / "hf"))
        assert ds.num_rows == 2 and ds.features["tools"].dtype == "string"
    else:                                     # the same check by hand: one type per column
        types = [{k: type(v).__name__ for k, v in x.items()} for x in lines]
        assert types[0] == types[1]


def test_the_export_manifest_has_sha256_and_says_tokens_are_estimates(tmp_path):
    from foundry_training import sessions
    from foundry_training.store import TrainingStore
    store = TrainingStore(str(tmp_path / "prepared"), allow_in_repo=True)
    m = sessions.export(store, [], name="x", out_dir=str(tmp_path / "out"), nested="json",
                        log=lambda s: None)
    import hashlib
    for f, sha in m["sha256"].items():
        assert hashlib.sha256((tmp_path / "out" / f).read_bytes()).hexdigest() == sha
    assert m["tokens_are_estimates"] is True and m["nested_fields"] == "json_strings"
    card = (tmp_path / "out" / "README.md").read_text(encoding="utf-8")
    assert "JSON strings" in card and "estimate" in card
