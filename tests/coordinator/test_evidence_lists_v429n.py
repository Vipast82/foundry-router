"""The evidence records name the list of files they depend on; the list itself is stored once per
project (ev_file_lists). Every answer is the one the whole text in the record gives."""
import json

import pytest

from foundry_coordinator import evidence as E
from foundry_coordinator.evidence import EvidenceLedger
from foundry_coordinator.store import Store
from foundry_coordinator.telemetry import CoordReader

from .fixtures_evidence import FakeAdapter, add_sessions, commit, git, make_P, make_ws, msg, spec, \
    suite_output, tool

CHECKS = ("CORE", "UI_01", "S47_1")
FILES = {f"src/core/part{i:03}.lua": str(i) for i in range(40)}


@pytest.fixture()
def led(tmp_path):
    return EvidenceLedger(Store(str(tmp_path / "s.sqlite")), str(tmp_path / "state"))


def _task(led, tmp_path, pid="p", name="ws", runs=2):
    """`runs` sessions, each with the three checks over the same files at the first commit."""
    ws, r1 = make_ws(tmp_path, {**FILES, "docs/x.md": "x"}, name)
    sids = [f"{pid}-s{i}" for i in range(runs)]
    add_sessions(led.store, pid, "T1", sids, head=r1)
    tr = {s: [msg(f"{s}-m", [tool(f"{s}-{c}", "run", suite_output(c, 3, extra={"n": s}))
                             for c in CHECKS])] for s in sids}
    P = make_P(pid, ws, tr, FakeAdapter(
        required=[{"check_id": c, "chain_id": "", "seq": None, "prereqs": [], "runtime": False}
                  for c in CHECKS], deps={c: ["src/core/**"] for c in CHECKS}))
    led.recover(P, {"task_id": "T1"})
    return P, ws, r1


def _judge(led, P, rev):
    """What the reviews, the gate and the next prompt get at this revision."""
    return ({r["record_id"]: led.freshness(P, r, rev, spec()) for r in led.records(P.id, "T1")},
            led.missing(P, spec(), rev), sorted(led.current(P, spec(), rev)),
            led.prompt_block(P, spec(), rev))


def _stored(led):
    return led.store.q("SELECT record_id, deps, deps_fp FROM ev_records ORDER BY rowid")


def _whole(led, P, rev):
    """Each record with its whole text in the row, as rows that are stored already have it."""
    for r in led.store.q("SELECT record_id FROM ev_records WHERE project_id=?", (P.id,)):
        files = led._manifest(P, ["src/core/**"], rev)
        led.store.x("UPDATE ev_records SET deps=?, deps_fp=? WHERE record_id=?",
                    (E._j({"globs": ["src/core/**"], "rev": rev, "files": files}),
                     led._fp(files), r["record_id"]))


def test_a_list_is_stored_once_and_the_records_name_it(led, tmp_path):
    P, ws, r1 = _task(led, tmp_path)
    _judge(led, P, r1)
    rows, lists = _stored(led), led.store.q("SELECT * FROM ev_file_lists")
    assert len(rows) == 6 and len(lists) == 1
    assert json.loads(lists[0]["files"]) == led._manifest(P, ["src/core/**"], r1)
    for r in rows:
        assert json.loads(r["deps"]) == {"globs": ["src/core/**"], "rev": r1, "list": lists[0]["fp"]}
        assert r["deps_fp"] == lists[0]["fp"]
        # a whole record reads as it always did
        assert led.get(r["record_id"])["deps"] == E._j(
            {"globs": ["src/core/**"], "rev": r1, "files": json.loads(lists[0]["files"])})
    r2 = commit(ws, {"src/core/part001.lua": "new"})
    _judge(led, P, r2)
    assert len(led.store.q("SELECT 1 FROM ev_file_lists")) == 1       # no record was made at r2


def test_the_answers_are_those_of_a_record_with_the_whole_text(led, tmp_path):
    P, ws, r1 = _task(led, tmp_path)
    revs = [r1, commit(ws, {"docs/x.md": "y"}), commit(ws, {"src/core/part001.lua": "new"}),
            commit(ws, {"src/core/part001.lua": "1", "src/core/part002.lua": None}), "f" * 40]
    short = [_judge(led, P, r) for r in revs]
    assert {a[0] for j in short for a in j[0].values()} == {"fresh", "stale", "unknown"}
    _whole(led, P, r1)
    before = _stored(led)
    again = EvidenceLedger(led.store, led.state_dir)
    assert [_judge(again, P, r) for r in revs] == short
    assert _stored(led) == before                       # what is stored already is not written again
    assert all("files" in json.loads(r["deps"]) for r in before)


def test_a_commit_that_is_gone_is_answered_from_the_list(led, tmp_path):
    P, ws, r1 = _task(led, tmp_path)
    r2 = commit(ws, {"docs/x.md": "y"})
    want = _judge(led, P, r2)
    assert want[1] == []
    git(ws.path, "checkout", "-q", "--orphan", "other")
    git(ws.path, "commit", "-q", "-m", "one commit with the same files")
    r3 = git(ws.path, "rev-parse", "HEAD")
    git(ws.path, "branch", "-q", "-D", "main")
    git(ws.path, "reflog", "expire", "--expire=now", "--all")
    git(ws.path, "gc", "-q", "--prune=now")
    again = EvidenceLedger(led.store, led.state_dir)
    assert again._manifest(P, ["src/core/**"], r1) is None
    assert _judge(again, P, r3)[1] == []


@pytest.mark.parametrize("damage", ["DELETE FROM ev_file_lists",
                                    "UPDATE ev_file_lists SET files='{\"src/a\": \"1\"}'",
                                    "UPDATE ev_file_lists SET files='no json'"])
def test_a_list_that_is_missing_or_changed_is_made_again_from_git(led, tmp_path, damage):
    P, ws, r1 = _task(led, tmp_path)
    want = _judge(led, P, r1)
    good = led.store.q("SELECT project_id, fp, files FROM ev_file_lists")
    led.store.x(damage)
    again = EvidenceLedger(led.store, led.state_dir)
    rid = _stored(led)[0]["record_id"]
    assert "files" not in json.loads(again.get(rid)["deps"])      # never a wrong list
    assert _judge(again, P, r1) == want
    assert led.store.q("SELECT project_id, fp, files FROM ev_file_lists") == good


def test_each_project_has_its_own_lists(led, tmp_path):
    P, _, r1 = _task(led, tmp_path)
    Q, _, q1 = _task(led, tmp_path, "q", "ws2")
    _judge(led, P, r1), _judge(led, Q, q1)
    rows = led.store.q("SELECT project_id, fp FROM ev_file_lists ORDER BY project_id")
    assert [r["project_id"] for r in rows] == ["p", "q"] and rows[0]["fp"] == rows[1]["fp"]


def test_a_version_that_does_not_know_the_lists_asks_git(led, tmp_path):
    """It takes a text without "files" as none: it reads the commit's files and stores them whole."""
    P, _, r1 = _task(led, tmp_path)
    want = _judge(led, P, r1)
    for r in _stored(led):
        d = json.loads(r["deps"])
        assert isinstance(d, dict) and "files" not in d
    _whole(led, P, r1)                                  # what it stores
    assert _judge(EvidenceLedger(led.store, led.state_dir), P, r1) == want


def test_the_pages_get_the_rows_they_got(led, tmp_path):
    P, _, r1 = _task(led, tmp_path)
    _judge(led, P, r1)
    rows = CoordReader(led.store.path).task_rows("ev_records", "p", "T1")
    assert len(rows) == 6 and "deps" not in rows[0] and {r["freshness"] for r in rows} == {"fresh"}
