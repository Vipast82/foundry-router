"""v0.181.331: a user's rows leave training exports only for the time that user owned the
project or key (D43, time-bounded). Before a user had it, and after it moved to an admin or a
ticked user, rows go in; rows from a left-out time stay out for good, rebuilt datasets
included. Nothing is deleted."""

import json
import time

from foundry_router import training_prep as TP
from foundry_training.store import TrainingStore
from tests.test_isolation_v317 import H, env  # noqa: F401
from tests.test_training_usage_v326 import _call
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)


def _row(project="", client="", ts=None):
    return {"project_id": project, "client_id": client, "ts": ts}


def _owner(env, kind, name, owner):
    r = env["c"].post("/admin/api/owners", headers=H, json={"kind": kind, "name": name,
                                                            "owner": owner})
    assert r.status_code == 200, r.text


def _lo(svc):
    # the span rules alone: rows here may sit in the future, past this export's snapshot
    return {**TP.leave_out(svc), "at": time.time() + 10 ** 7}


def _out(svc):
    t = TP.left_out_rows(svc, _lo(svc))
    return (lambda r: False) if t is None else t


def test_a_project_handed_from_a_user_to_an_admin(env):                 # noqa: F811
    svc = env["svc"]
    before = time.time()
    time.sleep(0.01)
    assert _out(svc)(_row("sonsgame", ts=before))                   # the son's: out
    _owner(env, "project", "sonsgame", "victor")
    after = time.time() + TP.CALL_MARGIN_S + 1
    out = _out(svc)
    assert out(_row("sonsgame", ts=before))                         # his time stays out
    assert not out(_row("sonsgame", ts=after))                      # the admin's goes in


def test_a_project_handed_from_an_admin_to_a_user(env):                 # noqa: F811
    svc = env["svc"]
    before = time.time()
    time.sleep(0.01)
    assert not _out(svc)(_row("animaluprising", ts=before))
    _owner(env, "project", "animaluprising", "son")
    after = time.time()
    time.sleep(0.01)
    out = _out(svc)
    assert not out(_row("animaluprising", ts=before))               # the admin's time: in
    assert out(_row("animaluprising", ts=after))                    # the son's: out
    # and back: his time stays out, the admin's after goes in
    _owner(env, "project", "animaluprising", "")
    later = time.time() + TP.CALL_MARGIN_S + 1
    out = _out(svc)
    assert out(_row("animaluprising", ts=after)) and not out(_row("animaluprising", ts=later))


def test_a_key_moved_mid_day(env):                                      # noqa: F811
    svc = env["svc"]
    morning = time.time()                    # his since the fixture gave it to him
    time.sleep(0.01)
    _owner(env, "client", "sons-key", "victor")
    evening = time.time() + 3600
    assert not out_before_he_had_it(svc)
    out = _out(svc)
    assert out(_row("animaluprising", "sons-key", morning))
    assert not out(_row("animaluprising", "sons-key", evening))         # past the margin
    # a key given to the son on another page (a config save) is his from then on
    from foundry_router.client_keys import hash_key
    t0 = time.time() - 0.5
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "sons-2", "key_hash": hash_key("k" * 40), "scopes": ["inference"]}))
    mid = time.time()
    time.sleep(0.01)

    def give(raw):
        for c in raw["clients"]:
            if c["name"] == "sons-2":
                c["owner"] = "son"
    svc.config_store.save(give)
    out = _out(svc)
    assert not out(_row("animaluprising", "sons-2", t0)) and not out(_row("x", "sons-2", mid))
    assert out(_row("animaluprising", "sons-2", time.time() + 1))


def out_before_he_had_it(svc):
    # before the fixture gave him the key, it was nobody's: in
    start = min(r["start_ts"] for r in svc.db.query(
        "SELECT start_ts FROM training_owner_spans WHERE name='sons-key' AND user='son'"))
    return _out(svc)(_row("animaluprising", "sons-key", start - 1))


def test_a_re_export_after_the_move_keeps_the_left_out_time_out(env, tmp_path):  # noqa: F811
    from foundry_router import training_prep_worker as w
    svc = env["svc"]
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    t_before = time.time()
    _call(st, "sonsgame", "A", t_before, "coordinator")           # in the son's time
    time.sleep(0.01)
    _owner(env, "project", "sonsgame", "victor")
    _call(st, "sonsgame", "B", time.time() + TP.CALL_MARGIN_S + 5, "coordinator")  # the admin's
    assert any(s["name"] == "sonsgame" and s["end"] is not None
               for s in TP.leave_out(svc)["spans"])
    for day in ("2026-12-15", "2026-12-16"):                      # built, then rebuilt
        w.write_version(st, tmp_path / day, "all-sessions", 32768, "json", today=day,
                        leave_out=json.loads(json.dumps(_lo(svc))))
        text = (tmp_path / day / day / "train.jsonl").read_text(encoding="utf-8")
        assert "Built B." in text and "Built A." not in text
    # the spans are kept in the router's database: nothing was deleted
    assert svc.db.query("SELECT COUNT(*) AS n FROM training_owner_spans WHERE name='sonsgame'")[0]["n"] >= 2


def test_ticking_unticking_and_a_deleted_user(env):                     # noqa: F811
    svc = env["svc"]
    then = time.time()
    time.sleep(0.01)
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "training_include": True})
    assert not _out(svc)(_row("sonsgame", ts=then))                # ticked: all of it goes in
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "training_include": False})
    assert _out(svc)(_row("sonsgame", ts=then))
    # deleted (once he owns nothing), then made again under the name and ticked
    _owner(env, "project", "sonsgame", "victor")
    _owner(env, "client", "sons-key", "victor")
    r = env["c"].post("/admin/api/users/son/delete", headers=H)
    assert r.status_code == 200, r.text
    assert _out(svc)(_row("sonsgame", ts=then))                    # a deleted user: out
    r = env["c"].post("/admin/api/users", headers=H, json={"name": "son", "role": "user",
                                                           "password": "pw-0123456789abcdef",
                                                           "training_include": True})
    assert r.status_code == 200, r.text
    assert _out(svc)(_row("sonsgame", ts=then))                    # the old time stays out
    assert TP.GONE in TP.leave_out(svc)["users"]


def test_a_session_that_crosses_the_move_stays_out_from_the_users_turn_on(env, tmp_path):  # noqa: F811
    from foundry_router import training_prep_worker as w
    svc = env["svc"]
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    t1 = time.time()
    _call(st, "sonsgame", "S", t1, "coordinator")                   # the son's turn
    time.sleep(0.01)
    _owner(env, "project", "sonsgame", "victor")
    _call(st, "sonsgame", "S", time.time() + 4000, "coordinator")   # repeats his turn
    _call(st, "sonsgame", "T", time.time() + 4000, "coordinator")   # a new session: in
    w.write_version(st, tmp_path / "o", "all-sessions", 32768, "json", today="2026-12-15",
                    leave_out=json.loads(json.dumps(_lo(svc))))
    text = (tmp_path / "o" / "2026-12-15" / "train.jsonl").read_text(encoding="utf-8")
    assert "Built S." not in text and "Built T." in text
    # captured rows: a later row of a session (in that project) whose earlier row was left out
    cs = svc.capture.store
    ids = [cs.insert({"record_uid": f"x{n}", "ts": ts, "kind": "backend_call",
                      "client_id": "coordinator", "session_id": sid, "project_id": pid})
           for n, (ts, sid, pid) in enumerate([(t1, "S", "sonsgame"),
                                               (time.time() + 4000, "S", "sonsgame"),
                                               (time.time() + 4000, "S", "animaluprising"),
                                               (time.time() + 4000, "T", "sonsgame")])]
    rows = [{"id": i, "project_id": p, "client_id": "coordinator", "ts": ts, "session_id": s}
            for i, (p, s, ts) in zip(ids, [("sonsgame", "S", t1),
                                           ("sonsgame", "S", time.time() + 4000),
                                           ("animaluprising", "S", time.time() + 4000),
                                           ("sonsgame", "T", time.time() + 4000)])]
    out = TP.left_out_rows(svc, TP.leave_out(svc))
    assert out(rows[0]) and out(rows[1])                           # his turn, and its repeat
    # v0.181.340 (gap audit): the same key going on with the session in another project too
    assert out(rows[2])
    assert not out(rows[3])                                        # another session
    assert not out({**rows[2], "client_id": "another-key"})        # another key there


def test_a_failed_note_puts_the_owner_change_back(env, monkeypatch):    # noqa: F811
    svc = env["svc"]
    calls = []

    def flaky(svc_, kind, name, owner, ts=None):
        calls.append(owner)
        raise RuntimeError("disk")
    monkeypatch.setattr(TP, "observe", flaky)
    r = env["c"].post("/admin/api/owners", headers=H, json={"kind": "project",
                                                            "name": "sonsgame", "owner": "victor"})
    assert r.status_code == 503 and "nothing changed" in r.text
    from foundry_router import owners as O
    assert O._explicit_projects(svc).get("sonsgame") == "son"


def test_a_call_that_ends_after_the_move_still_counts_as_the_users(env):  # noqa: F811
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "victor")
    moved = time.time()
    out = _out(svc)
    assert out(_row("sonsgame", ts=moved + 60))                    # started in his time
    assert not out(_row("sonsgame", ts=moved + TP.CALL_MARGIN_S + 5))


def test_a_promotion_never_lets_a_users_time_in(env):                  # noqa: F811
    svc = env["svc"]
    then = time.time()
    time.sleep(0.01)
    r = env["c"].post("/admin/api/users", headers=H, json={"name": "son", "role": "admin"})
    assert r.status_code == 200, r.text
    assert _out(svc)(_row("sonsgame", ts=then))                    # his time as a user: out
    assert not _out(svc)(_row("sonsgame", ts=time.time() + TP.CALL_MARGIN_S + 5))
    # demoted again: his rows from then on are a user's
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "role": "user"})
    assert _out(svc)(_row("sonsgame", ts=time.time() + 1))


def test_a_users_own_sign_in_and_rows_after_the_snapshot(env):         # noqa: F811
    svc = env["svc"]
    lo = TP.leave_out(svc)
    names = {x["name"] for x in lo["spans"] if x["kind"] == "account"}
    assert "son" in names and "victor" not in names
    t = TP.span_test(lo)
    assert t("", "user:son", lo["at"]) is True and t("", "user:son:abc", None) is True
    assert not t("", "user:victor", lo["at"]) and not t("", "user:sonny", lo["at"])
    assert t("animaluprising", "coordinator", lo["at"] + 5) == "late"   # the next build
    assert not t("animaluprising", "coordinator", lo["at"] - 5)
    assert not t("animaluprising", "coordinator", lo["at"] + TP.LATE_WINDOW_S + 5)  # a clock error
    assert t("sonsgame", "", 0) and t("sonsgame", "", -3)          # no time: out
    assert TP.span_test(lo, late=False)("animaluprising", "coordinator", lo["at"] + 5) is False
    # a deleted user's own sign-in stays out, also once the name is made again and ticked
    then = time.time()
    time.sleep(0.01)
    _owner(env, "project", "sonsgame", "victor")
    _owner(env, "client", "sons-key", "victor")
    assert env["c"].post("/admin/api/users/son/delete", headers=H).status_code == 200
    env["c"].post("/admin/api/users", headers=H, json={"name": "son", "role": "user",
                                                       "password": "pw-0123456789abcdef",
                                                       "training_include": True})
    out = _out(svc)
    assert out(_row("", "user:son", then))                          # the old son's
    assert not out(_row("", "user:son", time.time() + TP.CALL_MARGIN_S + 5))  # the new son: ticked


def test_a_promoted_users_own_sign_in_stays_out_for_their_user_time(env):  # noqa: F811
    svc = env["svc"]
    then = time.time()
    time.sleep(0.01)
    assert env["c"].post("/admin/api/users", headers=H,
                         json={"name": "son", "role": "admin"}).status_code == 200
    out = _out(svc)
    assert out(_row("", "user:son", then))
    assert not out(_row("", "user:son", time.time() + TP.CALL_MARGIN_S + 5))


def test_disabling_an_admin_makes_their_later_rows_a_users(env):       # noqa: F811
    svc = env["svc"]
    r = env["c"].post("/admin/api/users", headers=H, json={"name": "ann", "role": "admin",
                                                           "password": "pw-0123456789abcdef"})
    assert r.status_code == 200, r.text
    _owner(env, "project", "animaluprising", "ann")
    before = time.time()
    time.sleep(0.01)
    assert not _out(svc)(_row("animaluprising", ts=before))         # an admin's: in
    assert env["c"].post("/admin/api/users", headers=H,
                         json={"name": "ann", "enabled": False}).status_code == 200
    out = _out(svc)
    assert not out(_row("animaluprising", ts=before))
    assert out(_row("animaluprising", ts=time.time() + 1))          # not an admin now: out


def test_the_clock_going_back_never_shortens_a_users_time(env):        # noqa: F811
    svc = env["svc"]
    db = svc.db
    TP.observe_all(svc)
    future = time.time() + 5000                                     # the clock was ahead
    TP.observe(svc, "project", "animaluprising", "son", ts=future)
    TP.observe(svc, "project", "animaluprising", "victor", ts=time.time())   # and went back
    TP.observe(svc, "project", "animaluprising", "son", ts=time.time())
    spans = db.query("SELECT user, start_ts, end_ts FROM training_owner_spans WHERE "
                     "name='animaluprising' AND kind='project' AND user='son'")
    assert [r["start_ts"] <= time.time() for r in spans if r["end_ts"] is None] == [True]
    assert all(r["end_ts"] is None or r["end_ts"] > r["start_ts"] for r in spans)
    assert TP.span_test(TP.leave_out(svc), late=False)("animaluprising", "", time.time())


def test_no_session_reads_without_a_users_span(env, monkeypatch):     # noqa: F811
    svc = env["svc"]

    class NoStore:
        def ro_query(self, *a, **k):
            raise AssertionError("read the captured rows")
    monkeypatch.setattr(type(svc.capture), "store", property(lambda self: NoStore()))
    assert TP._session_sets(svc, {"spans": []}) == {}
    assert TP.span_test({"spans": []}) is None                      # nobody: nothing tested
    # v0.181.340: an open project span is read too (its key going on in another project)
    import pytest
    with pytest.raises(AssertionError, match="read the captured rows"):
        TP._session_sets(svc, {"spans": [{"kind": "project", "name": "p", "start": 0.0,
                                          "end": None}]})


def test_a_change_found_late_keeps_the_users_time_until_now(env):      # noqa: F811
    svc = env["svc"]
    r = env["c"].post("/admin/api/users", headers=H, json={"name": "carol", "role": "user",
                                                           "password": "pw-0123456789abcdef",
                                                           "training_include": True})
    assert r.status_code == 200, r.text
    TP.observe_all(svc)
    t0 = time.time()                                                # the son's key then
    svc.db.execute("UPDATE training_spans_meta SET v=? WHERE k='observed'",
                   (str(t0 - 1000),))
    for c in svc.config_store.config.clients:                       # a hand edit: no hook
        if c.name == "sons-key":
            c.owner = "carol"
    out = _out(svc)
    assert out(_row("animaluprising", "sons-key", t0))             # still the son's
    assert not out(_row("animaluprising", "sons-key", time.time() + TP.CALL_MARGIN_S + 5))


def test_the_cutoff_holds_when_nothing_is_left_out(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    cap = svc.capture
    rows = [{"id": i, "project_id": "animaluprising", "client_id": "coordinator", "ts": 1.0,
             "boundary": 0, "kind": "backend_call"} for i in (1, 2)]
    monkeypatch.setattr(cap, "_store", object())
    monkeypatch.setattr(cap, "records", lambda after, limit, project="", **kw:
                        [r for r in rows if r["id"] > after][:limit])
    monkeypatch.setattr(TP, "left_out_rows", lambda svc, lo=None, top=None: None)
    monkeypatch.setattr(TP, "capture_top", lambda svc: 1)
    r = env["c"].get("/v1/foundry/capture/records", headers=H)
    assert [x["id"] for x in r.json()["records"]] == [1]
    r = env["c"].get("/admin/api/training/capture/download?format=raw", headers=H)
    assert r.status_code == 200 and [json.loads(x)["id"] for x in r.text.splitlines()] == [1]


def test_a_session_another_key_continues_stays_out(env):               # noqa: F811
    svc = env["svc"]
    cs = svc.capture.store
    now = time.time()
    ids = [cs.insert({"record_uid": f"z{n}", "ts": now + n, "kind": "backend_call",
                      "client_id": cid, "session_id": "Z", "project_id": "animaluprising"})
           for n, cid in enumerate(["user:son", "coordinator"])]
    out = TP.left_out_rows(svc, TP.leave_out(svc))
    later = {"id": ids[1], "project_id": "animaluprising", "client_id": "coordinator",
             "ts": now + 1, "session_id": "Z"}
    assert out(later) and not out({**later, "session_id": "Y"})


def test_a_session_read_that_fails_refuses_the_records(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _owner(env, "project", "sonsgame", "victor")                    # a closed span

    class Broken:
        def ro_query(self, *a, **k):
            raise RuntimeError("database is locked")
    monkeypatch.setattr(type(svc.capture), "store", property(lambda self: Broken()))
    monkeypatch.setattr(svc.capture, "_store", object())
    r = env["c"].get("/v1/foundry/capture/records", headers=H)
    assert r.status_code == 503


def test_a_deleted_users_spans_merge_into_gone(env):                   # noqa: F811
    svc = env["svc"]
    db = svc.db
    TP.observe_all(svc)
    for user, end in (("alice", 50.0), ("bob", 90.0)):
        db.execute("INSERT INTO training_owner_spans (kind, name, user, start_ts, end_ts, admin) "
                   "VALUES ('project', 'x', ?, 0.0, ?, 0)", (user, end))
    TP.forget_user(svc, "alice")
    TP.forget_user(svc, "bob")
    rows = db.query("SELECT user, end_ts FROM training_owner_spans WHERE name='x'")
    assert rows == [{"user": TP.GONE, "end_ts": 90.0}]             # the longer one kept


def test_the_records_page_stops_before_a_row_after_the_snapshot(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    cap = svc.capture
    far = time.time() + 10 ** 6                                     # a clock that ran ahead
    rows = [{"id": 1, "project_id": "animaluprising", "client_id": "coordinator", "ts": far,
             "boundary": 0}, {"id": 2, "project_id": "animaluprising",
                              "client_id": "coordinator", "ts": 1.0, "boundary": 0}]
    monkeypatch.setattr(cap, "_store", object())
    monkeypatch.setattr(cap, "records", lambda after, limit, project="", **kw:
                        [r for r in rows if r["id"] > after][:limit])
    monkeypatch.setattr(TP, "capture_top", lambda svc: 1)           # row 2 came in after
    monkeypatch.setattr(TP, "_session_sets", lambda svc, lo, top=None: {})
    r = env["c"].get("/v1/foundry/capture/records", headers=H)
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["records"]] == [1] and r.json()["next_after_id"] == 1
    monkeypatch.setattr(TP, "capture_top", lambda svc: 2)
    r = env["c"].get("/v1/foundry/capture/records?after_id=1", headers=H)
    assert [x["id"] for x in r.json()["records"]] == [2]           # never stalls



def test_rows_with_no_time_and_older_lists():
    t = TP.span_test({"spans": [{"kind": "client", "name": "k", "start": 10.0, "end": 20.0}]})
    assert t("p", "k", 15) and t("p", "k", 25) and not t("p", "k", 5)       # 25: the margin
    assert not t("p", "k", 20 + TP.CALL_MARGIN_S + 1)
    assert t("p", "k", None) and t("p", "k", "x")                  # no time: out
    assert not t("p", "other", None)
    old = TP.span_test({"projects": ["p"], "clients": []})          # names only: all time
    assert old("p", "", 1) and not old("q", "", 1)
    assert TP.span_test({"spans": [], "projects": [], "clients": []}) is None


def test_v326_names_become_spans_once(env):                             # noqa: F811
    svc = env["svc"]
    # a router upgraded from v0.181.326: its names, no spans yet
    svc.db.execute("DELETE FROM training_owner_spans")
    svc.db.execute("DELETE FROM training_spans_meta")
    svc.db.execute("INSERT OR IGNORE INTO training_users_rows (kind, name, user, first_ts) "
                   "VALUES ('project', 'oldgame', 'son', 1.0)")
    svc.db.execute("INSERT OR IGNORE INTO training_users_rows (kind, name, user, first_ts) "
                   "VALUES ('project', 'sonsgame', 'son', 1.0)")      # his still
    svc.db._training_spans_ready = False
    TP.observe_all(svc)
    out = _out(svc)
    assert out(_row("oldgame", ts=5.0)) and out(_row("oldgame", ts=time.time() - 1))
    assert not out(_row("oldgame", ts=time.time() + TP.CALL_MARGIN_S + 5))  # nobody's since
    assert out(_row("sonsgame", ts=5.0))                        # his now: all of his history
    open_ = svc.db.query("SELECT start_ts FROM training_owner_spans WHERE name='sonsgame' AND "
                         "end_ts IS NULL")
    assert [r["start_ts"] for r in open_] == [0.0]              # one span, never a gap
    n = svc.db.query("SELECT COUNT(*) AS n FROM training_owner_spans")[0]["n"]
    svc.db._training_spans_ready = False
    TP.observe_all(svc)                                         # once only
    assert svc.db.query("SELECT COUNT(*) AS n FROM training_owner_spans")[0]["n"] == n
