"""v0.181.372: held-out examples stay out of training data; rejected calls say so; one unreadable
record no longer stops the dataset build (05/T1, T2, T3, T7)."""
import json
import time

from foundry_training import blobs
from foundry_training.export import export, label_strength
from foundry_training.validate import validate_dataset

import tests.training.test_capture_everything as T
from tests.training.helpers import capture_rows, kilo_export, pipeline, profile, workspace

EXTRA = '[training.export]\ncalls_quality = "ok"\n'


def _world(tmp, name, eval_fraction, exclude=True):
    ws, _base, _head = workspace(tmp / ("ws-" + name))
    d = tmp / name
    path = profile(d, T.PID, ws, extra=EXTRA, eval_fraction=eval_fraction, exclude=exclude)
    a = capture_rows(kilo_export())
    b = capture_rows(kilo_export(), session="ses_otherattempt000000000000002")
    for r in b:
        r["record_uid"] = "b-" + r["record_uid"]
    b = [T._with(b, i, content="", tool_calls=[{"id": "x1", "function": {
        "name": "bash", "arguments": {"command": "rm -rf build"}}}]) if i == 1 else r
         for i, r in enumerate(b)]
    good = next(r["request_id"] for r in a if r["kind"] == "backend_call")
    bad = next(r["request_id"] for r in b if r["kind"] == "backend_call")

    def q(x):
        if x["request_id"] == good:
            return T._q(positive=["review_approved"])
        return T._q(negative=["review_changes"]) if x["request_id"] == bad else T._q()
    p = pipeline(d, [path])
    T._ingest_rows(p, a + b, q)
    p.curate(T.PID)
    return p, bad


def test_everything_held_out_means_every_export_kind_is_empty(tmp_path):
    p, _ = _world(tmp_path, "all", 1.0)
    cfg = {T.PID: p._cfg(T.PID)}
    pairs = p.store.cur.q("SELECT COUNT(*) AS n FROM preferences")[0]["n"]
    assert pairs, "the world must hold a preference pair, else this proves nothing"
    for kind, target in (("sft", "chatml-tools"), ("calls", "chatml-tools"),
                         ("preference", "dpo")):
        m = export(p.store, [T.PID], kind, target, cfg)
        assert m["examples"] == 0, (kind, m)
    m = export(p.store, [T.PID], "preference", "dpo", cfg)
    assert m["skipped"].get("pair_held_out") == pairs


def test_a_pair_line_names_its_groups_and_the_validator_checks_them(tmp_path):
    p, _ = _world(tmp_path, "none", 0.0)
    cfg = {T.PID: p._cfg(T.PID)}
    m = export(p.store, [T.PID], "preference", "dpo", cfg)
    assert m["examples"] >= 1 and m["validation"]["ok"], m
    lines = T._lines(m, p)
    groups = lines[0]["group_ids"]
    assert groups and all(g.startswith(T.PID + ":") for g in groups)
    f = tmp_path / "x.jsonl"
    f.write_text(json.dumps(lines[0]) + "\n", encoding="utf-8")
    assert validate_dataset(str(f), "dpo", store=p.store)["ok"]
    v = validate_dataset(str(f), "dpo", eval_hashes=frozenset({groups[0]}), store=p.store)
    assert not v["ok"] and any("leakage" in e for e in v["errors"])
    f.write_text(json.dumps({k: v for k, v in lines[0].items() if k != "group_ids"}) + "\n",
                 encoding="utf-8")
    assert any("missing group_ids" in e for e in validate_dataset(str(f), "dpo")["errors"])


def test_a_rejected_call_is_exported_as_rejected(tmp_path):
    p, bad = _world(tmp_path, "rej", 0.0, exclude=False)
    m = export(p.store, [T.PID], "calls", "chatml-tools", {T.PID: p._cfg(T.PID)})
    got = {ln["meta"]["request_id"]: ln["meta"]["label_strength"] for ln in T._lines(m, p)}
    assert got[bad] == "router_rejected" and m["validation"]["ok"]
    assert "router_verified" in got.values()


def test_each_label_combination_gets_its_strength():
    from foundry_training.labels import quality_state
    ok = {"outcome": "ok"}
    cases = [((None, []), "router_ok"), ((ok, []), "router_ok"),
             ((ok, ["review_approved"]), "router_verified"),
             ((ok, ["review_changes"]), "router_rejected"),
             (({"outcome": "error"}, []), "router_rejected"),
             (({"outcome": "ok", "feedback": -1}, []), "router_rejected"),
             ((ok, ["review_approved", "review_changes"]), "mixed"),
             (({"outcome": "error"}, ["review_approved"]), "mixed")]
    for (q, names), want in cases:
        st = quality_state(q, [{"label": n} for n in names])
        assert label_strength(st) == want, (q, names)


class _DB:
    def __init__(self):
        import sqlite3
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(blobs.SCHEMA)

    def q(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, tuple(args))]

    def many(self, sql, rows):
        n = self.c.total_changes
        self.c.executemany(sql, rows)
        return self.c.total_changes - n


def test_a_literal_blob_or_span_object_reads_back_as_itself():
    st = blobs.BlobStore(_DB())
    body = {"request": {"messages": [{"role": "user", "content": [{"$blob": "x"}]},
                                     {"role": "user", "content": [{"$span": "y" * 64}]},
                                     {"role": "user", "content": "z" * 5000}]},
            "args": {"$blob": "not a sha"}}
    packed = st.pack(body)
    assert st.unpack(json.loads(json.dumps(packed))) == body
    assert blobs.is_ref({"$blob": "0" * 64}) and not blobs.is_ref({"$blob": "x"})


def test_one_unreadable_record_leaves_the_others_in_the_build(tmp_path):
    from foundry_router import training_prep_worker as W
    from foundry_router.capture import CaptureStore
    cs = CaptureStore(tmp_path / "cap.sqlite")
    cols = [r[1] for r in cs.conn.execute("PRAGMA table_info(capture_records)")]
    base = {k: v for k, v in capture_rows(kilo_export())[-1].items() if k in cols and k != "id"}
    for i, content in enumerate(["first", [{"$blob": "a" * 64}], "after", [{"$blob": "x"}]]):
        r = dict(base, record_uid=f"u{i}", ts=time.time())
        r["body"] = json.dumps({"request": {"messages": [{"role": "user", "content": content}]}})
        cs.insert(r)
    bad: list = []
    got = [d["body"]["request"]["messages"][0]["content"]
           for d in W.capture_rows(str(tmp_path / "cap.sqlite"), 0, 0, lambda: False, bad)]
    assert got == ["first", "after", [{"$blob": "x"}]]
    assert len(bad) == 1 and "MissingBlob" in bad[0]["error"]
    from foundry_training.adapters import foundry
    bad2: list = []
    assert len(list(foundry.from_db(str(tmp_path / "cap.sqlite"), 0, bad2))) == 3 and len(bad2) == 1


def test_a_damaged_blob_is_one_record_not_the_end_of_the_build(tmp_path):
    from foundry_router import training_prep_worker as W
    from foundry_router.capture import CaptureStore
    from foundry_training.adapters import foundry
    cs = CaptureStore(tmp_path / "cap.sqlite")
    cols = [r[1] for r in cs.conn.execute("PRAGMA table_info(capture_records)")]
    base = {k: v for k, v in capture_rows(kilo_export())[-1].items() if k in cols and k != "id"}
    db = _DB()
    db.c = cs.conn
    cs.conn.executescript(blobs.SCHEMA)
    big = blobs.BlobStore(db).pack({"request": {"messages": [{"role": "user", "content": "z" * 9000}]}})
    for i, body in enumerate([big, {"request": {"messages": [{"role": "user", "content": "after"}]}}]):
        cs.insert({**base, "record_uid": f"u{i}", "ts": time.time(), "body": json.dumps(body)})
    cs.conn.execute("UPDATE blobs SET z = x'00010203'")
    cs.conn.commit()
    for read in (lambda bad: W.capture_rows(str(tmp_path / "cap.sqlite"), 0, 0, lambda: False, bad),
                 lambda bad: foundry.from_db(str(tmp_path / "cap.sqlite"), 0, bad)):
        bad: list = []
        got = [d["body"]["request"]["messages"][0]["content"] for d in read(bad)]
        assert got == ["after"] and len(bad) == 1, bad


def _session_lines(out):
    from pathlib import Path
    got = {}
    for sp in ("train", "validation"):
        for x in (Path(out["path"]) / f"{sp}.jsonl").read_text(encoding="utf-8").splitlines():
            m = json.loads(x)["meta"]
            got.setdefault(sp, []).append(m if isinstance(m, dict) else json.loads(m))
    return got


def test_the_keep_everything_export_marks_held_out_and_bench_rows(tmp_path):
    from foundry_router.training_prep_worker import bench_sources
    from foundry_training import sessions
    p, _ = _world(tmp_path, "all", 1.0)
    out = sessions.export(p.store, [T.PID], name="x", out_dir=str(tmp_path / "s1"),
                          validation_fraction=0.0, log=lambda s: None)
    got = _session_lines(out)
    assert not got.get("train") and got["validation"]                 # kept, never in train
    assert all(m["heldout"] for m in got["validation"]) and out["heldout_groups"]
    # nothing held out: a bench case's conversation still goes to validation, marked
    q, _ = _world(tmp_path, "none", 0.0)
    plain = _session_lines(sessions.export(q.store, [T.PID], name="y", validation_fraction=0.0,
                                           out_dir=str(tmp_path / "s2"), log=lambda s: None))
    assert plain["train"] and not plain.get("validation")
    one = plain["train"][0]["conversation_id"]
    suites = tmp_path / "bench"
    suites.mkdir()
    (suites / "s.jsonl").write_text(json.dumps({"id": "c1", "conversation_id": one}) + "\n"
                                    + json.dumps({"id": "old", "task_id": "no-such-task"}) + "\n",
                                    encoding="utf-8")
    src = bench_sources(str(suites))
    assert src == {"conversations": [one], "tasks": ["no-such-task"]}
    out = sessions.export(q.store, [T.PID], name="z", validation_fraction=0.0, bench=src,
                          out_dir=str(tmp_path / "s3"), log=lambda s: None)
    marked = _session_lines(out)
    assert {m["conversation_id"] for m in marked["validation"]} == {one}
    assert all(m["in_bench"] for m in marked["validation"])
    assert not any(m["in_bench"] or m["conversation_id"] == one for m in marked.get("train", []))
    assert len(marked["validation"]) + len(marked.get("train", [])) == len(plain["train"])
    assert out["bench_conversations"] == [one]


def test_a_bench_case_names_the_conversation_it_was_cut_from():
    from foundry_router import bench
    ex = {"messages": [{"role": "user", "content": "go"},
                       {"role": "assistant", "content": "", "tool_calls": [
                           {"id": "1", "function": {"name": "read", "arguments": "{}"}}]}],
          "meta": {"task_id": "T-1", "conversation_id": "ev-9", "tier": "verified"}}
    cases = bench.cases_from(ex)
    assert cases and cases[0]["conversation_id"] == "ev-9"
