"""v0.181.388: the client's safe point counts a lead or repair call as "in flight" only while
it can still be a session: its case is open, and the session it names, when it names one, is
there and not over. Read from a database with the coordinator's own table shapes."""

from __future__ import annotations

import json
import sqlite3

import pytest

from foundry_client.components import safe_point


def db(tmp_path, actions, cases=(), sessions=(), detail_column=True, cases_table=True):
    d = tmp_path / "state"
    d.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "coordinator.sqlite")
    c.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, "
              "status TEXT, ended_ts REAL)")
    c.execute("CREATE TABLE tasks (project_id, task_id, state, data)")
    c.execute("INSERT INTO tasks VALUES ('p','T1','BLOCKED','{}')")
    if detail_column:
        c.execute("CREATE TABLE recovery_actions (action_id TEXT PRIMARY KEY, case_id TEXT, "
                  "kind TEXT, detail TEXT, status TEXT)")
    else:
        c.execute("CREATE TABLE recovery_actions (action_id TEXT PRIMARY KEY, case_id TEXT, "
                  "kind TEXT, status TEXT)")
    if cases_table:
        c.execute("CREATE TABLE recovery_cases (case_id TEXT PRIMARY KEY, state TEXT)")
        for cid, state in cases:
            c.execute("INSERT INTO recovery_cases VALUES (?,?)", (cid, state))
    for i, (cid, kind, status, detail) in enumerate(actions):
        if detail_column:
            c.execute("INSERT INTO recovery_actions VALUES (?,?,?,?,?)",
                      (f"a{i}", cid, kind, detail if isinstance(detail, str) else json.dumps(detail),
                       status))
        else:
            c.execute("INSERT INTO recovery_actions VALUES (?,?,?,?)", (f"a{i}", cid, kind, status))
    for sid, status, ended in sessions:
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (sid, "p", "T1", status, ended))
    c.commit()
    c.close()
    return str(d)


CALL = ("c1", "lead_call", "started", {"phase": "created"})


@pytest.mark.parametrize("state", ["CANCELLED", "RESOLVED"])
def test_a_call_left_started_by_a_closed_case_is_not_in_flight(tmp_path, state):
    """The case that was hit: a row in phase "created" whose case was cancelled weeks before
    counted as one lead session in flight at every restart."""
    assert safe_point(db(tmp_path, [CALL], cases=[("c1", state)])) == (True, "safe")


def test_a_call_whose_case_is_gone_is_not_in_flight(tmp_path):
    assert safe_point(db(tmp_path, [CALL], cases=[("other", "DIAGNOSING")]))[0] is True


@pytest.mark.parametrize("state", ["DIAGNOSING", "REPAIRING", "UPGRADING", "RESUMING",
                                   "NEEDS_VICTOR", "DEFERRED"])
def test_a_call_of_an_open_case_that_names_no_session_yet_is_in_flight(tmp_path, state):
    ok, why = safe_point(db(tmp_path, [CALL], cases=[("c1", state)]))
    assert ok is False and why == "1 lead session(s) in flight"


def test_a_call_whose_session_works_is_in_flight(tmp_path):
    row = ("c1", "repair_session", "started", {"session_id": "s1"})
    ok, why = safe_point(db(tmp_path, [row], cases=[("c1", "REPAIRING")],
                            sessions=[("s1", "busy", None)]))
    assert ok is False and "1 lead session(s) in flight" in why


@pytest.mark.parametrize("session", [("s1", "ended", 5.0), ("s1", "aborted", None),
                                     ("s1", "idle", 9.0)])
def test_a_call_whose_session_is_over_is_not_in_flight(tmp_path, session):
    row = ("c1", "lead_call", "started", {"session_id": "s1"})
    got = safe_point(db(tmp_path, [row], cases=[("c1", "DIAGNOSING")], sessions=[session]))
    assert got == (True, "safe")


def test_a_call_whose_session_has_no_record_still_counts(tmp_path):
    """A session taken up again after a restart can work without a record of its own, and
    the coordinator never removes one: no record is not "over"."""
    row = ("c1", "lead_call", "started", {"session_id": "s1"})
    ok, why = safe_point(db(tmp_path, [row], cases=[("c1", "DIAGNOSING")]))
    assert ok is False and why == "1 lead session(s) in flight"
    ok, why = safe_point(db(tmp_path / "b", [row], cases=[("c1", "DIAGNOSING")],
                            sessions=[("s1", "created", None)]))           # a Lead's own state
    assert ok is False


def test_only_the_calls_that_can_still_run_are_counted(tmp_path):
    rows = [("old", "lead_call", "started", {"phase": "created"}),            # its case: cancelled
            ("c1", "lead_call", "started", {"session_id": "s1"}),             # at work
            ("c1", "repair_session", "started", {"session_id": "s2"}),        # over
            ("c1", "lead_call", "done", {"session_id": "s3"}),                # not started
            ("c1", "track_repair", "started", {})]                            # not a kind it counts
    ok, why = safe_point(db(tmp_path, rows, cases=[("old", "CANCELLED"), ("c1", "REPAIRING")],
                            sessions=[("s1", "busy", None), ("s2", "ended", 3.0),
                                      ("s3", "busy", None)]))
    assert ok is False and why == "1 lead session(s) in flight"


def test_what_cannot_be_read_still_counts(tmp_path):
    """Nothing is waved through on a guess: detail that is not JSON, a table from before the
    detail column, a database with no cases table."""
    bad = ("c1", "lead_call", "started", "{not json")
    assert safe_point(db(tmp_path / "a", [bad], cases=[("c1", "DIAGNOSING")]))[0] is False
    assert safe_point(db(tmp_path / "b", [CALL], detail_column=False,
                         cases=[("c1", "DIAGNOSING")]))[0] is False
    assert safe_point(db(tmp_path / "c", [CALL], cases_table=False))[0] is False
    # and a closed case is still read from a table without the detail column
    assert safe_point(db(tmp_path / "d", [CALL], detail_column=False,
                         cases=[("c1", "CANCELLED")]))[0] is True
