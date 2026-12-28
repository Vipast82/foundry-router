"""v0.181.380: an acceptance heading with a note in brackets after it is read, and all of its section.

The kit's tools/guard/plan_new.py writes "## Acceptance lines (each = one PASS:/FAIL: line in
tests/checks/<id>_check.lua)", and the adapter read the heading only when nothing followed it: such a
sprint had no acceptance lines in its prompt and no duty per line. A sprint that an earlier version
started keeps the reading it started with (plan_reading.py)."""
import json
import re
from types import SimpleNamespace

import pytest

from foundry_coordinator import plan_reading
from foundry_coordinator.obligations import Obligations
from foundry_coordinator.projects.roblox import adapter as RA
from foundry_coordinator.store import Store
from foundry_coordinator import states as S
from tests.coordinator.helpers import coordinator, make_repo, run_until, write_profile
from tests.coordinator.test_au_review_evidence import PLAN, PLAN_REL, T, _write, repo  # noqa: F401

# the acceptance headings of AnimalUprising's plans (2026-12-22): 470 plans have one of these
ACCEPT = ("## Acceptance",
          "## Acceptance lines",
          "## Acceptance (each line = one `PASS:` line in the evidence log, or a gate row)",
          "## Acceptance lines (each = one `PASS:`/`FAIL:` line in the evidence log; Tier C has no tests/ check)",
          "## Acceptance lines (each = one PASS:/FAIL: line in tests/checks/X-1_check.lua)",
          "## Acceptance criteria (as agreed).", "## Acceptance (as agreed):")
STEPS = ("## Steps",
         "## Steps (tick `[x]` + commit sha / evidence line as each finishes - after compaction this list IS your memory)")
NOTED = ACCEPT[2]
T2, T3 = "UX-02", "UX-03"


def plan(heading, body="- C1 the kit opens\n- C2 the kit closes\n", eol="\n"):
    return f"# X-1\n\n## Goal\nA kit.\n\n{heading}\n{body}\n## Notes\nlater\n".replace("\n", eol)


@pytest.mark.parametrize("heading", ACCEPT)
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_each_acceptance_heading_is_read(heading, eol):
    got = RA._accept_section(plan(heading, eol=eol))
    assert [x.strip() for x in got.splitlines()] == ["- C1 the kit opens", "- C2 the kit closes"]


@pytest.mark.parametrize("heading", STEPS)
def test_each_steps_heading_is_read(heading):
    text = f"## Goal\nA kit.\n\n{heading}\n- [ ] 1 build\n- [ ] 2 close\n\n## Notes\nlater\n"
    assert RA._section(text, "Steps") == "- [ ] 1 build\n- [ ] 2 close"
    assert RA.unticked_build_steps(text) == ["1 build"]


@pytest.mark.parametrize("heading", ["## Acceptance tests of the old gate", "## Acceptance notes (from review)",
                                     "## Acceptance: C1 to C4", "## Acceptances", "### Acceptance (each line)",
                                     "## Not the Acceptance (lines)", "Acceptance (each line)",
                                     "## Acceptance (old) see below", "## Acceptance (each line"])
def test_a_heading_that_only_starts_with_the_word_is_another_section(heading):
    assert RA._accept_section(plan(heading)) == ""
    assert RA._section(plan(heading).replace("Acceptance", "Steps"), "Steps") == ""


def test_the_first_acceptance_section_counts_and_ends_at_the_next_heading():
    text = plan(NOTED) + "\n## Acceptance lines\n- C9 another\n"
    assert RA._accept_section(text) == "- C1 the kit opens\n- C2 the kit closes"


def old_section(text):
    """The function as it was in v0.181.379, word for word."""
    m = re.search(r"^##[ \t]+acceptance(?:[ \t]+(?:lines|criteria))?[ \t]*$(.*?)(?=^## |\Z)",
                  text or "", re.M | re.S | re.I)
    return m.group(1).strip()[:3000] if m else ""


def old_goal(text):
    """`_section(text, "Goal")` of v0.181.379, word for word."""
    m = re.search(r"^## %s\s*$(.*?)(?=^## |\Z)" % re.escape("Goal"), text, re.M | re.S)
    return m.group(1).strip()[:3000] if m else ""


LONG = [f"- C{i}" + " the kit shows its row" * 6 for i in range(1, 56)]       # 7,500 characters


@pytest.mark.parametrize("heading", [*ACCEPT, "## ACCEPTANCE LINES", "## acceptance criteria  ", "## Acceptance tests"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("body", ["- C1 the kit opens\n- C2 the kit closes\n", "\n".join(LONG) + "\n", ""])
def test_read_as_before_it_is_what_the_earlier_version_read(heading, eol, body):
    text = plan(heading, body, eol)
    assert RA._accept_section(text, True) == old_section(text)
    assert RA._accept_section(None, True) == old_section(None) == ""
    for goal in (text, text.replace("## Goal", "## Goal (the short one)"), text.replace("## Goal", "## Goal  ")):
        assert RA._section(goal, "Goal", True) == old_goal(goal)
    assert RA._section(text.replace("## Goal", "## Goal (the short one)"), "Goal").strip() == "A kit."


def test_every_line_of_a_long_section_is_read_up_to_a_whole_line():
    text = plan(NOTED, "\n".join(LONG) + "\n")                    # all of it
    assert RA._accept_section(text).splitlines() == LONG and len(RA._accept_section(text)) > 2 * 3000
    huge = [f"- C{i}" + " the kit shows its row" * 6 for i in range(1, 400)]
    got = RA._accept_section(plan(NOTED, "\n".join(huge) + "\n"))
    assert RA.ACCEPT_MOST - 200 < len(got) <= RA.ACCEPT_MOST and got.splitlines() == huge[:len(got.splitlines())]
    assert RA.ACCEPT_MOST + 3500 < 12_000                          # the review packet shows so much of a sprint's text


# -- through the adapter: the prompt, the tags, the captures and the duties ------------------------

def noted(text=PLAN, tid=T, more=()):
    """The plan with a noted heading. Another sprint's plan lists no pictures: only its acceptance
    lines say that it ends at a visual review. `more`: lines before its own acceptance lines."""
    if tid != T:
        text = "\n".join(l for l in text.splitlines() if "gallery_" not in l) + "\n"
    return text.replace("## Acceptance lines\n", NOTED + "\n" + "".join(l + "\n" for l in more)).replace(T, tid)


def test_a_sprint_with_a_noted_heading_gets_its_lines_its_tag_and_its_duties(repo):
    a, ws = repo["a"], repo["ws"]
    _write(ws, PLAN_REL, noted())
    spec = a.describe(T)
    assert "## Acceptance lines\nGate PASS; captures" in spec.spec          # what the session is told
    assert "visual" in spec.tags                                           # its lines end at visual review
    req = a._plan_requirements(spec)
    assert f"docs/evidence/{T}/size_1366x768.png" in req["captures"]
    ids = [o["obligation_id"] for o in a.obligations(spec)]
    assert [i for i in ids if i.startswith("build.accept.")] and f"build.capture.docs/evidence/{T}/size_1366x768.png" in ids
    # the same reading as the heading alone gives
    _write(ws, PLAN_REL, PLAN)
    plain = a.describe(T)
    assert (plain.spec, plain.tags, plain.scope) == (spec.spec, spec.tags, spec.scope)
    assert [o["obligation_id"] for o in a.obligations(plain)] == ids


def test_what_stands_late_in_a_long_section_is_told_and_owed(repo):
    """The review marker, a picture and the lines themselves, after the first 3,000 characters."""
    a, ws = repo["a"], repo["ws"]
    first = [f"- B{i}:" + " the kit shows its row" * 6 for i in range(1, 40)]
    _write(ws, PLAN_REL.replace(T, T2), noted(tid=T2, more=first))
    spec = a.describe(T2)
    told = spec.spec.split("## Acceptance lines\n")[1].split("\n## Checklist")[0].splitlines()
    assert told[:39] == first and "COMPLETE-PENDING-VISUAL-REVIEW" in told[-1] and "visual" in spec.tags
    req = a._plan_requirements(spec)
    assert req["acceptance"].splitlines() == told                  # the duties are read from what the session is told
    assert f"docs/evidence/{T2}/size_1366x768.png" in req["captures"] == a._required_captures(spec, a.plan_text(T2))
    ids = [o["obligation_id"] for o in a.obligations(spec)]
    assert {"build.accept.B1", "build.accept.B39", f"build.capture.docs/evidence/{T2}/size_1366x768.png"} <= set(ids)
    assert len([i for i in ids if i.startswith("build.accept.")]) == len(RA._acceptance_items(req["acceptance"])) == 39


def test_a_section_past_the_limit_says_so_in_the_prompt_and_owes_no_line_after_it(repo):
    a, ws = repo["a"], repo["ws"]
    first = [f"- B{i}:" + " the kit shows its row" * 6 for i in range(1, 120)]
    _write(ws, PLAN_REL.replace(T, T2), noted(tid=T2, more=first))
    spec = a.describe(T2)
    told = spec.spec.split("## Acceptance lines\n")[1].split("\n## Checklist")[0].splitlines()
    assert told[-1] == RA.ACCEPT_CUT and told[:-1] == first[:len(told) - 1] and 50 < len(told) < 70
    assert "visual" not in spec.tags                               # its marker stands after the limit
    req = a._plan_requirements(spec)
    assert RA.ACCEPT_CUT not in req["acceptance"] and req["captures"] == []
    accept = [o["obligation_id"] for o in a.obligations(spec) if o["obligation_id"].startswith("build.accept.")]
    assert len(accept) == len(told) - 1 and "build.accept.B119" not in accept


def started(repo, tmp_path, more=()):
    """An earlier version started T3 (its duties are in the ledger); T2 has not started."""
    a, ws = repo["a"], repo["ws"]
    for tid in (T2, T3):
        _write(ws, PLAN_REL.replace(T, tid), noted(tid=tid, more=more))
    store = Store(str(tmp_path / "state" / "c.sqlite"))
    ob = Obligations(store)
    store.x("INSERT INTO obligations (obligation_id, project_id, task_id, phase, status) VALUES (?,?,?,?,?)",
            ("build.gate", a.p.id, T3, "BUILD", "open"))
    assert plan_reading.freeze(store, a.state_dir)
    return a, ob, SimpleNamespace(id=a.p.id, adapter=a)


def lists(state_dir):
    with open(f"{state_dir}/{plan_reading.FILE}", encoding="utf-8") as f:
        d = json.load(f)
    return d["sprints"], d["new"]


def test_a_sprint_that_had_started_keeps_its_prompt_its_tags_and_its_duties(repo, tmp_path):
    a, ob, P = started(repo, tmp_path)
    old = a.describe(T3)
    assert "## Acceptance lines\n## Checklist" in old.spec and "visual" not in old.tags      # the part is empty
    req = a._plan_requirements(old)
    assert req["acceptance"] == "" and req["captures"] == []
    added = ob.seed(P, old)
    assert added and not [i for i in added if i.startswith(("build.accept.", "approval.", "build.capture."))]
    # the plan as committed is read the same way (the review reads that one)
    w = repo["w"]
    from tests.coordinator.test_au_review_evidence import _commit
    rev = _commit(repo["ws"], "plans")
    assert "visual" not in a.describe_at(T3, rev, w).tags
    asked = lambda tid: a._capture_evidence(a.describe_at(tid, rev, w), rev, w, a.plan_text(tid), 9)[0]["note"]  # noqa: E731
    assert ", 0 required by the plan" in asked(T3) and ", 1 required by the plan" in asked(T2)   # no picture is asked of it
    # a sprint that starts now is read the new way
    plan_reading.starts(ob.store, a.state_dir, a.p.id, T2)                  # the engine, right before its start is written
    new = a.describe(T2)
    assert "## Acceptance lines\nGate PASS" in new.spec and "visual" in new.tags
    added = ob.seed(P, new)
    assert [i for i in added if i.startswith("build.accept.")] and "approval.visual" in added
    assert f"build.capture.docs/evidence/{T2}/size_1366x768.png" in added


def test_a_started_sprint_with_the_heading_alone_keeps_its_first_3000_characters(repo, tmp_path):
    a, ob, P = started(repo, tmp_path)
    first = [f"- B{i}:" + " the kit shows its row" * 6 for i in range(1, 40)]
    body = PLAN.replace("## Acceptance lines\n", "## Acceptance lines\n" + "".join(l + "\n" for l in first))
    for tid in (T2, T3):
        _write(repo["ws"], PLAN_REL.replace(T, tid), "\n".join(
            l for l in body.splitlines() if "gallery_" not in l).replace(T, tid) + "\n")
    old, new = a.describe(T3), a.describe(T2)
    assert a._plan_requirements(old)["acceptance"] == old_section(a.plan_text(T3)) and len(old_section(a.plan_text(T3))) == 3000
    assert "visual" not in old.tags and "visual" in new.tags and "- B39:" not in old.spec and "- B39:" in new.spec
    assert len(a._plan_requirements(new)["acceptance"]) > 5000


NOTHING = SimpleNamespace(q=lambda sql, args=(): [])              # a store in which no sprint has started


def start(ob, pid, tid, col="started_ts"):
    """What the engine writes when a sprint's first session starts."""
    ob.store.x(f"INSERT INTO tasks (project_id, task_id, state, {col}) VALUES (?,?,'implementing',1)", (pid, tid))


def test_a_sprint_goes_on_one_list_and_stays_there(repo, tmp_path):
    a, ob, P = started(repo, tmp_path)
    pid = a.p.id
    assert lists(a.state_dir) == ({pid: [T3]}, {})
    plan_reading.starts(ob.store, a.state_dir, pid, T2)                     # the engine, right before T2's start is written
    plan_reading.starts(ob.store, a.state_dir, pid, T2)
    plan_reading.starts(ob.store, a.state_dir, pid, T3)                     # a session of a sprint read as before
    ob.seed(P, a.describe(T2))
    plan_reading.settle(ob.store, a.state_dir, pid, T2)           # after the step: it wrote something
    assert not plan_reading.freeze(ob.store, a.state_dir)         # the next start of a coordinator
    assert lists(a.state_dir) == ({pid: [T3]}, {pid: [T2]})
    assert not plan_reading.before(a.state_dir, pid, T2) and plan_reading.before(a.state_dir, pid, T3)
    assert not plan_reading.before(a.state_dir, "another-game", T3)
    plan_reading.starts(ob.store, "", pid, "T9")                            # no state folder: nothing to keep
    plan_reading.known(ob.store, "", pid, "T9")
    plan_reading.settle(ob.store, "", pid, "T9")
    assert not plan_reading.freeze(ob.store, "")


def test_a_sprint_that_an_earlier_version_started_later_is_read_as_before_too(repo, tmp_path):
    """The list is there, the coordinator went back to an earlier version, and that one started sprints."""
    a, ob, P = started(repo, tmp_path)
    pid = a.p.id
    plan_reading.starts(ob.store, a.state_dir, pid, T2)
    start(ob, pid, T2)
    for col, tid in (("started_ts", "S1"), ("attempt", "S2"), ("sessions", "S3")):
        start(ob, pid, tid, col)
    ob.store.x("INSERT INTO tasks (project_id, task_id, state, attempt, sessions) VALUES (?,'S4','queued',0,0)", (pid,))
    ob.store.x("INSERT INTO obligations (obligation_id, project_id, task_id, phase, status) VALUES "
               "('build.gate',?,'S5','BUILD','open')", (pid,))
    assert plan_reading.freeze(ob.store, a.state_dir)
    assert lists(a.state_dir) == ({pid: ["S1", "S2", "S3", "S5", T3]}, {pid: [T2]})
    assert plan_reading.before(a.state_dir, pid, "S2") and not plan_reading.before(a.state_dir, pid, "S4")
    assert not plan_reading.freeze(ob.store, a.state_dir)


def test_a_start_that_wrote_nothing_leaves_the_sprint_for_whoever_starts_it(repo, tmp_path):
    """This version came to the start step of T2 and wrote nothing (a bind that failed). Then the
    coordinator went back to an earlier version, which started T2 with the reading of before."""
    a, ob, P = started(repo, tmp_path)
    pid = a.p.id
    plan_reading.starts(ob.store, a.state_dir, pid, T2)
    plan_reading.settle(ob.store, a.state_dir, pid, T2)           # nothing says it started: off the list
    assert lists(a.state_dir) == ({pid: [T3]}, {})
    start(ob, pid, T2)                                            # the earlier version
    plan_reading.known(ob.store, a.state_dir, pid, T2)            # this version again, before T2's next step
    assert lists(a.state_dir) == ({pid: [T2, T3]}, {}) and plan_reading.before(a.state_dir, pid, T2)
    # a coordinator that starts (a command beside the service) takes nothing off a list: the service
    # may be in the middle of that sprint's start
    plan_reading.starts(ob.store, a.state_dir, pid, "S7")
    assert not plan_reading.freeze(ob.store, a.state_dir) and lists(a.state_dir) == ({pid: [T2, T3]}, {pid: ["S7"]})
    start(ob, pid, "S7")                                          # the service goes on and writes the start
    plan_reading.known(ob.store, a.state_dir, pid, "S7")
    assert lists(a.state_dir) == ({pid: [T2, T3]}, {pid: ["S7"]})


def test_a_start_that_failed_after_its_session_was_made_counts_as_started(repo, tmp_path):
    """Nothing else is written then when the duties are not kept: the session's row says it."""
    a, ob, P = started(repo, tmp_path)
    pid = a.p.id
    plan_reading.starts(ob.store, a.state_dir, pid, T2)
    ob.store.x("INSERT INTO sessions (session_id, project_id, task_id, role) VALUES ('s1',?,?,'implementer')", (pid, T2))
    ob.store.x("INSERT INTO sessions (session_id, project_id, task_id, role) VALUES ('s2',?,'S8','reviewer')", (pid,))
    plan_reading.settle(ob.store, a.state_dir, pid, T2)
    assert lists(a.state_dir) == ({pid: [T3]}, {pid: [T2]})
    plan_reading.known(ob.store, a.state_dir, pid, "S8")          # a reviewer's session is no start
    assert lists(a.state_dir) == ({pid: [T3]}, {pid: [T2]})


def test_a_started_sprint_on_no_list_is_one_of_before_at_its_next_step(repo, tmp_path):
    """The file was deleted while the coordinator ran."""
    a, ob, P = started(repo, tmp_path)
    pid = a.p.id
    import os
    os.unlink(f"{a.state_dir}/{plan_reading.FILE}")
    assert not plan_reading.before(a.state_dir, pid, T3)
    plan_reading.known(ob.store, a.state_dir, pid, T2)            # T2 has not started: nothing to say yet
    assert not os.path.exists(f"{a.state_dir}/{plan_reading.FILE}")
    plan_reading.known(ob.store, a.state_dir, pid, T3)
    assert lists(a.state_dir) == ({pid: [T3]}, {}) and plan_reading.before(a.state_dir, pid, T3)
    plan_reading.starts(ob.store, a.state_dir, pid, T3)                     # and no later step moves it
    plan_reading.settle(ob.store, a.state_dir, pid, T3)
    assert lists(a.state_dir) == ({pid: [T3]}, {})


def test_a_store_that_cannot_be_read_gives_no_list_with_holes(tmp_path):
    class Broken:
        def q(self, sql, args=()):
            raise RuntimeError("database is locked")
    with pytest.raises(RuntimeError):
        plan_reading.freeze(Broken(), str(tmp_path))
    assert not (tmp_path / plan_reading.FILE).exists()             # the next start tries again
    assert not plan_reading.before(str(tmp_path), "game", T)


def test_a_damaged_list_is_said_and_nothing_is_guessed(tmp_path):
    path = tmp_path / plan_reading.FILE
    path.write_text("{not json", encoding="utf-8")
    store = Store(str(tmp_path / "c.sqlite"))
    store.x("INSERT INTO tasks (project_id, task_id, state, started_ts) VALUES ('game', ?, 'implementing', 5.0)", (T,))
    for ask in (lambda: plan_reading.before(str(tmp_path), "game", T), lambda: plan_reading.starts(store, str(tmp_path), "game", T),
                lambda: plan_reading.known(store, str(tmp_path), "game", T),
                lambda: plan_reading.settle(store, str(tmp_path), "game", T),
                lambda: plan_reading.freeze(store, str(tmp_path))):
        with pytest.raises(plan_reading.Unreadable, match="cannot be read"):
            ask()
    assert path.read_text(encoding="utf-8") == "{not json"         # and it is left as it was found
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("plans_read")) == [
        plan_reading.FILE, plan_reading.FILE + ".lock"]
    path.write_text(json.dumps({"sprints": {"game": [T]}}) + " " * 40, encoding="utf-8")
    assert plan_reading.before(str(tmp_path), "game", T)           # a changed file is read again


def test_a_coordinator_does_not_start_on_a_damaged_list(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / plan_reading.FILE).write_text("", encoding="utf-8")
    with pytest.raises(plan_reading.Unreadable, match="Stop the coordinator and put the file back"):
        coordinator(tmp_path, [world(tmp_path)], {"game": []})


def test_the_lock_is_free_again_after_an_error_inside_and_a_lock_that_cannot_be_opened_is_said(tmp_path):
    path = str(tmp_path / plan_reading.FILE)
    with pytest.raises(ZeroDivisionError):
        with plan_reading._one_writer(path):
            1 / 0
    plan_reading.starts(NOTHING, str(tmp_path), "game", T)         # nobody holds it
    assert lists(tmp_path) == ({}, {"game": [T]})
    # a folder stands where the lock file should be
    other = tmp_path / "other"
    (other / (plan_reading.FILE + ".lock")).mkdir(parents=True)
    with pytest.raises(plan_reading.Unreadable, match="cannot be opened"):
        plan_reading.starts(NOTHING, str(other), "game", T)


def test_a_file_that_cannot_be_opened_just_now_is_read_at_the_next_try(tmp_path, monkeypatch):
    path = tmp_path / plan_reading.FILE
    path.write_text(json.dumps({"sprints": {"game": [T]}}), encoding="utf-8")
    real, fails = open, [3]

    def busy(file, *a, **kw):
        if str(file) == str(path) and fails[0] > 0:
            fails[0] -= 1
            raise PermissionError(13, "in use")
        return real(file, *a, **kw)
    monkeypatch.setattr("builtins.open", busy)
    assert plan_reading.before(str(tmp_path), "game", T) and fails[0] == 0
    fails[0] = 99                                                  # and one that stays closed is said
    path.write_text(json.dumps({"sprints": {"game": []}}), encoding="utf-8")
    with pytest.raises(plan_reading.Unreadable, match="cannot be opened"):
        plan_reading.before(str(tmp_path), "game", T)
    fails[0] = 0
    assert not plan_reading.before(str(tmp_path), "game", T)       # nothing wrong was remembered


def test_a_reader_of_another_process_does_not_lose_the_write(tmp_path, monkeypatch):
    import os
    real, fails = os.replace, [2]

    def held(src, dst):
        if fails[0] > 0:
            fails[0] -= 1
            raise PermissionError(5, "Access is denied")
        return real(src, dst)
    monkeypatch.setattr(plan_reading.os, "replace", held)
    plan_reading.starts(NOTHING, str(tmp_path), "game", T)
    assert lists(str(tmp_path)) == ({}, {"game": [T]}) and fails[0] == 0
    fails[0] = 99
    with pytest.raises(PermissionError):
        plan_reading.starts(NOTHING, str(tmp_path), "game", T2)
    assert sorted(p.name for p in tmp_path.iterdir()) == [plan_reading.FILE, plan_reading.FILE + ".lock"]   # no half file


def test_two_processes_lose_no_sprint(tmp_path):
    import subprocess
    import sys
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from foundry_coordinator import plan_reading as R\n"
            "class S:\n    def q(self, sql, args=()): return []\n"
            "for i in range(60): R.starts(S(), sys.argv[2], 'game', sys.argv[3] + str(i))\n")
    root = str(__import__("pathlib").Path(RA.__file__).parents[3])
    ps = [subprocess.Popen([sys.executable, "-c", code, root, str(tmp_path), who]) for who in ("A", "B", "C")]
    assert [p.wait(120) for p in ps] == [0, 0, 0]
    assert sorted(lists(tmp_path)[1]["game"]) == sorted(w + str(i) for w in "ABC" for i in range(60))
    assert sorted(p.name for p in tmp_path.iterdir()) == [plan_reading.FILE, plan_reading.FILE + ".lock"]


def test_a_writer_waits_for_the_other_and_a_lock_file_left_behind_is_nothing(tmp_path, monkeypatch):
    import os
    lock = tmp_path / (plan_reading.FILE + ".lock")
    lock.write_text("", encoding="utf-8")                         # left by a process that died: only a file
    plan_reading.starts(NOTHING, str(tmp_path), "game", T)
    assert lists(tmp_path) == ({}, {"game": [T]})
    fd = os.open(str(lock), os.O_RDWR)                            # another writer is inside
    assert plan_reading._plat._try_lock(fd)
    monkeypatch.setattr(plan_reading, "LOCK_WAIT_S", 0.2)
    try:
        with pytest.raises(plan_reading.Unreadable, match="another process holds it"):
            plan_reading.starts(NOTHING, str(tmp_path), "game", T2)
        assert lists(tmp_path) == ({}, {"game": [T]})
    finally:
        os.close(fd)
    plan_reading.starts(NOTHING, str(tmp_path), "game", T2)
    assert lists(tmp_path) == ({}, {"game": [T, T2]})


# -- the entry point: the coordinator's own start, and its first session of a sprint ----------------

def world(tmp_path):
    root, _ = make_repo(tmp_path, "game", [{"id": "T1", "title": "One", "spec": "x", "scope": ["src/**"]},
                                           {"id": "T2", "title": "Two", "spec": "x", "scope": ["src/**"]}])
    return write_profile(tmp_path, "game", root)


def test_the_coordinators_start_lists_the_sprints_that_have_started(tmp_path):
    pf = world(tmp_path)
    store = Store(str(tmp_path / "state" / "c.sqlite"))
    store.x("INSERT INTO tasks (project_id, task_id, state, started_ts) VALUES ('game', 'T1', 'implementing', 5.0)")
    store.x("INSERT INTO tasks (project_id, task_id, state) VALUES ('game', 'T2', 'queued')")
    coordinator(tmp_path, [pf], {"game": []})
    assert lists(tmp_path / "state") == ({"game": ["T1"]}, {})


def test_a_new_install_starts_with_empty_lists(tmp_path):
    coordinator(tmp_path, [world(tmp_path)], {"game": []})
    assert lists(tmp_path / "state") == ({}, {})


def script(ctx):
    return {"writes": {"src/a.txt": "OK\n"}, "commit": f"{ctx['task_id']}: work",
            "final": '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}


def test_the_engine_lists_a_sprint_as_new_right_before_it_writes_its_start(tmp_path, monkeypatch):
    pf = world(tmp_path)
    c = coordinator(tmp_path, [pf], {"game": script})
    seen = []
    real = c.store.update_task

    def spy(pid, tid, **kw):
        if "attempt" in kw or "started_ts" in kw:                 # the first thing that says it has started
            seen.append((tid, lists(tmp_path / "state")[1].get("game"), c.store.task(pid, tid).get("started_ts")))
        return real(pid, tid, **kw)
    monkeypatch.setattr(c.store, "update_task", spy)
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 120)
    assert seen[0] == ("T1", ["T1"], None)                        # on the list, and nothing written yet
    assert lists(tmp_path / "state") == ({}, {"game": ["T1"]})
    # the coordinator starts again: the finished sprint is not taken for one of before
    c2 = coordinator(tmp_path, [pf], {"game": script})
    assert lists(tmp_path / "state") == ({}, {"game": ["T1"]}) and c2.state_dir == c.state_dir
    assert not plan_reading.before(c.state_dir, "game", "T1")


def test_a_sprint_that_waits_at_the_start_step_is_on_no_list(tmp_path, monkeypatch):
    pf = world(tmp_path)
    c = coordinator(tmp_path, [pf], {"game": script})
    c.approve("game", "T2", [], "victor")
    c.store.update_task("game", "T2", state=S.READY)
    P = c.projects["game"]
    # the start step runs and gives up before it writes anything: it waits for another sprint
    was, real = [], plan_reading.starts

    def spy(store, state_dir, pid, tid):
        real(store, state_dir, pid, tid)
        was.append(lists(state_dir)[1])
    monkeypatch.setattr(plan_reading, "starts", spy)
    monkeypatch.setattr(c, "_unmet_start_deps", lambda P, t: "it waits for T1")
    c._step(P, c.store.task("game", "T2"))
    assert was == [] and lists(tmp_path / "state") == ({}, {})    # a sprint that waits was never on the list
    assert not c.store.task("game", "T2").get("started_ts")
    # and one that came as far as the list and then wrote nothing comes off it again
    monkeypatch.setattr(c, "_unmet_start_deps", lambda P, t: "")
    monkeypatch.setattr(c, "_start_session", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no agent answers")))
    try:
        c._step(P, c.store.task("game", "T2"))
    except RuntimeError:
        pass
    t = c.store.task("game", "T2")
    assert was == [{"game": ["T2"]}]                              # it was on the list while the step ran
    assert not t.get("started_ts") and not int(t.get("attempt") or 0) and lists(tmp_path / "state") == ({}, {})


def test_the_duties_made_at_review_time_are_read_as_the_sprint_started(tmp_path, monkeypatch):
    """A sprint without duties comes to its review (the ledger was off when it started)."""
    c = coordinator(tmp_path, [world(tmp_path)], {"game": script})
    P, seen = c.projects["game"], []

    class Stop(Exception):
        pass

    def seed(P, spec):
        seen.append(lists(tmp_path / "state"))
        raise Stop
    monkeypatch.setattr(c, "_lc", lambda P, part=None: True)
    monkeypatch.setattr(c, "_lc_recover", lambda *a, **kw: None)
    monkeypatch.setattr(c, "_lc_safe", lambda *a, **kw: None)
    monkeypatch.setattr(c.obligations, "seed", seed)
    c.approve("game", "T1", [], "victor")
    c.approve("game", "T2", [], "victor")
    c.store.update_task("game", "T2", attempt=1)                  # an earlier version started T2
    for tid in ("T1", "T2"):
        with pytest.raises(Stop):
            c._lc_submission_gate(P, c.store.task("game", tid), None, "0" * 40, "v1", [])
    assert seen == [({}, {"game": ["T1"]}), ({"game": ["T2"]}, {"game": ["T1"]})]


def test_the_start_gives_its_locks_back_when_the_list_cannot_be_written(tmp_path, monkeypatch):
    c = coordinator(tmp_path, [world(tmp_path)], {"game": script})
    c.approve("game", "T1", [], "victor")
    c.store.update_task("game", "T1", state=S.READY)
    held = []

    def starts(store, state_dir, pid, tid):
        held.append(len(c.store.q("SELECT 1 FROM locks WHERE task_id='T1'")))
        raise plan_reading.Unreadable("the lock is held by another process")
    monkeypatch.setattr(plan_reading, "starts", starts)
    with pytest.raises(plan_reading.Unreadable):
        c._step(c.projects["game"], c.store.task("game", "T1"))
    assert held and held[0] > 0 and not c.store.q("SELECT 1 FROM locks WHERE task_id='T1'")
    assert not c.store.task("game", "T1").get("started_ts")


def test_the_engine_takes_a_started_sprint_on_no_list_for_one_of_before(tmp_path):
    """A sprint in work whose entry is gone (the file was deleted while the coordinator ran)."""
    pf = world(tmp_path)
    c = coordinator(tmp_path, [pf], {"game": script})
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "T1").get("started_ts"), 60)
    import os
    os.unlink(tmp_path / "state" / plan_reading.FILE)
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 120)
    assert lists(tmp_path / "state") == ({"game": ["T1"]}, {})


# -- a sprint with many duties ------------------------------------------------------------------------

def test_the_lead_sees_the_gate_and_the_close_before_the_lines_of_the_plan():
    from foundry_coordinator.lead import shown_duties
    row = lambda i: {"obligation_id": i, "phase": "BUILD", "status": "open", "ready": True, "title": i}    # noqa: E731
    ids = lambda rows: [r["obligation_id"] for r in rows]          # noqa: E731
    few = [row("build.suite"), *[row(f"build.accept.C{i}") for i in range(33)], row("build.gate"), row("close.docs")]
    # the list is cut by size too (33 open lines are more than it holds): the lines stand last
    assert ids(shown_duties(few)) == ["build.suite", "build.gate", "close.docs", *[f"build.accept.C{i}" for i in range(33)]]
    plain = [row("build.suite"), row("build.gate"), row("close.docs")]
    assert shown_duties(plain) == plain
    many = [row(f"build.accept.C{i}") for i in range(76)] + [row("build.gate"), row("close.docs"), row("approval.visual")]
    got = shown_duties(many)
    assert ids(got)[:4] == ["build.gate", "close.docs", "approval.visual", "more"]
    assert got[3]["title"] == "39 acceptance lines of the plan" and got[3]["status"] == "not shown"
    assert ids(got)[4:] == [f"build.accept.C{i}" for i in range(37)] and len(got) == 41
    # many pictures: they stand behind the gate too, and before the plan's lines
    crowd = [row(f"build.capture.{i}") for i in range(45)] + [row("build.accept.C1"), row("build.gate"), row("close.docs"),
                                                              row("approval.visual")]
    got = shown_duties(crowd)
    assert ids(got)[:4] == ["build.gate", "close.docs", "approval.visual", "more"] and len(got) == 41
    assert got[3]["title"] == "8 required pictures and 1 acceptance lines of the plan"
    assert ids(got)[4:] == [f"build.capture.{i}" for i in range(37)]
    some = [row("build.capture.a"), row("build.accept.C1"), row("build.gate")]
    assert ids(shown_duties(some)) == ["build.gate", "build.capture.a", "build.accept.C1"]
    wide = [row(f"build.suite.{i}") for i in range(45)]
    assert shown_duties(wide)[-1]["title"] == "5 other duties" and len(shown_duties(wide)) == 41


def test_the_leads_packet_keeps_the_gate_of_a_sprint_with_many_open_lines():
    """Through the text the Lead gets: its duty section holds 5,000 characters."""
    import inspect
    from foundry_coordinator import lead
    src = inspect.getsource(lead)
    assert "rows = shown_duties(O.checklist(P, tid))" in src and 'add("Plan state and BUILD obligations", 5000' in src
    row = lambda i: {"obligation_id": i, "phase": "BUILD", "status": "open", "ready": False, "title": "t" * 160,   # noqa: E731
                     "blocking_reason": "no machine evidence declared " * 12}
    rows = lead.shown_duties([*[row(f"build.accept.C{i}") for i in range(33)], row("build.gate"), row("close.docs")])
    text = "\n".join(f"- [{r['phase']}] {r['obligation_id']} {r['status']}: {r['title'][:160]} | blocking: "
                     f"{r['blocking_reason'][:300]}" for r in rows)
    assert len(text) > 5000 and "build.gate" in text[:5000] and "close.docs" in text[:5000]


def test_a_sprint_with_the_ledger_on_is_listed_before_its_duties_are_made(tmp_path, monkeypatch):
    from tests.coordinator.test_lifecycle_e2e import green_t1
    from tests.coordinator.test_lifecycle_engine import _game
    c, _client, _ff, _root, _prof = _game(tmp_path, green_t1)
    seen, real = [], c.obligations.seed

    def seed(P, spec):
        seen.append((lists(tmp_path / "state"), len(c.store.q("SELECT 1 FROM obligations"))))
        return real(P, spec)
    monkeypatch.setattr(c.obligations, "seed", seed)
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.q("SELECT 1 FROM obligations WHERE task_id='T1'"), 60)
    assert seen[0] == (({}, {"game": ["T1"]}), 0)                  # on the list, and no duty yet
    for _ in range(3):
        c.tick()                                                  # later steps leave it where it is
    assert lists(tmp_path / "state") == ({}, {"game": ["T1"]})
    c2 = coordinator(tmp_path, [_prof], {"game": _client}, foundry={"game": _ff})
    assert lists(tmp_path / "state") == ({}, {"game": ["T1"]}) and c2 is not c


def test_a_damaged_list_stops_each_sprint_in_work_with_its_error_and_is_left_alone(tmp_path):
    pf = world(tmp_path)
    c = coordinator(tmp_path, [pf], {"game": script})
    c.approve("game", "T1", [], "victor")
    c.store.update_task("game", "T1", state=S.READY)
    path = tmp_path / "state" / plan_reading.FILE
    path.write_text("{not json", encoding="utf-8")
    plan_reading._seen.clear()
    c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.READY and str(t["next_action"]).startswith("error: Unreadable:") and not t.get("started_ts")
    assert path.read_text(encoding="utf-8") == "{not json"
    path.unlink()                                                 # what the message says to do
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 120)
    assert lists(tmp_path / "state") == ({}, {"game": ["T1"]})


def test_a_command_says_a_damaged_list_in_one_line(tmp_path, capsys):
    from foundry_coordinator import cli
    from tests.coordinator.test_lifecycle_e2e import green_t1
    from tests.coordinator.test_lifecycle_engine import _game
    c, client, ff, _root, prof = _game(tmp_path, green_t1, store_path=tmp_path / "state" / "coordinator.sqlite")
    argv = ["--state", str(tmp_path / "state"), "--profiles", str(prof), "status"]
    kw = {"clients": {"game": client}, "foundry": {"game": ff}}
    assert cli.main(argv, **kw) == 0
    capsys.readouterr()
    (tmp_path / "state" / plan_reading.FILE).write_text("{not json", encoding="utf-8")
    plan_reading._seen.clear()
    assert cli.main(argv, **kw) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "cannot be read" in err and "Traceback" not in err and len(err.splitlines()) == 1
