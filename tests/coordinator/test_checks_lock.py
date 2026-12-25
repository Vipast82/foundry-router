"""Checks first, part 3: the lock (checks_lock.py; docs/plans/CHECKS_FIRST_PLAN.md).

Once a sprint's checks are agreed the building session cannot edit them, they are compared with
the agreed text when a session's work is verified, and a session that finds one wrong asks for a
change. Every test runs a
sprint through the coordinator's own ticks, with scripted sessions and a stand-in for the
router; a scripted session writes files directly, as a shell command would."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from foundry_automation.role_rules import decide
from foundry_coordinator import checks_first as CF
from foundry_coordinator import checks_lock as CL
from foundry_coordinator import second_look
from foundry_coordinator import states as S
from foundry_coordinator.adapters.foundry import FoundryError
from tests.coordinator.helpers import run_until, write_ok
from tests.coordinator.test_checks_first_step import (CHECK, DONE, GOOD, go, kinds, phases, session_of, st,
                                                      state, world, writes)

BETTER = GOOD.replace("opens with E", "opens with the E key")
REPORT = '```coordinator-report\n{"status": "NOT DONE", "summary": "a check is wrong"}\n```'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def asks(file=CHECK, check="C2", wrong="it wants the letter, the plan means the key",
         should="opens with the E key"):
    block = json.dumps({"file": file, "check": check, "wrong": wrong, "should": should})
    return lambda ctx: {"final": f"I cannot build against this.\n```CHECK_CHANGE_REQUEST\n{block}\n```\n{REPORT}"}


def build(**files):
    return lambda ctx: {"writes": {"src/a.txt": f"OK {ctx['task_id']}", **files},
                        "commit": f"{ctx['task_id']}: work", "final": DONE}


YES = {"answer": "yes", "why": "the plan says the E key"}
NO = {"answer": "no", "why": "the check says what the plan says"}


def prompts(w, phase):
    return [p for _, ph, p in w.seen if ph == phase]


# ------------------------------------------------------------------ 1. the session's rules

WIDE = {"scope": ["src/**", "tests/checks/**"]}                # a plan that lists its check files itself


def test_the_building_session_cannot_edit_the_agreed_checks(tmp_path):
    """The sprint's own file list allows the check files here (as a Roblox game's does), so the
    lock's rules are what denies them, and they stand after the scope's rules."""
    w = world(tmp_path, task=WIDE)
    t = go(w)
    mine = CL.rules(w.P, t)
    assert mine and {r["action"] for r in mine} == {"deny"}
    assert {CHECK, "*/" + CHECK} <= {r["pattern"] for r in mine}
    rules = session_of(w, "implement")["permissions"]
    assert rules[-len(mine):] == mine                            # last: nothing after them allows again
    without = rules[:-len(mine)]
    root = str(w.root).replace("\\", "/")
    for perm in ("edit", "write", "patch", "multiedit", "apply_patch"):
        assert decide(without, perm, CHECK)[0] == "allow", perm   # the scope alone would let it
        for spelled in (CHECK, f"{root}/{CHECK}", f"some/other/root/{CHECK}"):
            assert decide(rules, perm, spelled)[0] == "deny", (perm, spelled)
        assert decide(rules, perm, "src/a.txt")[0] == "allow", perm
        assert decide(rules, perm, "tests/checks/T1_more_check.txt")[0] == "allow", perm   # a new file of its own
    assert decide(rules, "read", CHECK)[0] != "deny"             # it reads them: it builds against them
    assert CL.rules(w.P, {"data": {}}) == [] and CL.rules(w.P, {"data": {CF.KEY: {"stage": "skipped"}}}) == []


def test_the_test_index_stays_editable_and_only_the_other_agreed_files_are_denied():
    t = {"task_id": "T1", "data": {CF.KEY: {"stage": "agreed", "commit": "c0", "files": {
        "tests/Index.lua": "x", "tests/checks/T1_check.lua": "y"}}}}
    P = SimpleNamespace(profile=SimpleNamespace(workspace="C:/game"), adapter=SimpleNamespace(
        expectation_rows=lambda path, text: {} if path == "tests/Index.lua" else None))
    pats = {r["pattern"] for r in CL.rules(P, t)}
    assert "tests/checks/T1_check.lua" in pats and "C:/game/tests/checks/T1_check.lua" in pats
    assert not [p for p in pats if "Index.lua" in p]


def test_with_the_step_off_there_is_no_rule_no_row_and_no_line(tmp_path):
    w = world(tmp_path, mode="off", task=WIDE)
    t = go(w)
    assert CL.held(t) == {} and CL.findings(w.P, t, w.P.adapter.describe("T1"), t["head_sha"]) is None
    assert CL.rules(w.P, t) == []
    assert decide(session_of(w, "implement")["permissions"], "edit", CHECK)[0] == "allow"   # as its scope says
    assert CL.prompt_section(t) == "" and CL.cache_key(t) == ""
    assert _lock_rows(w) == []
    for p in prompts(w, "implement"):
        assert "CHECK_CHANGE_REQUEST" not in p and "agreed" not in p


def _lock_rows(w):
    """The coordinator's own row about the lock, in the order it was written."""
    return [dict(r) for r in w.c.store.q(
        "SELECT * FROM verifications WHERE check_name='coordinator.checks_lock' ORDER BY id")]


# ------------------------------------------------------------------ 2. after every session

def test_a_changed_agreed_check_sends_the_sprint_back_and_says_how_to_restore(tmp_path):
    worse = GOOD.replace("check C2 opens with E\n", "check C2 opens with anything\n")
    w = world(tmp_path, builds=[build(**{CHECK: worse}), build(**{CHECK: GOOD})])
    t = go(w)
    told = prompts(w, "implement")
    assert len(told) >= 2 and "a locked check was changed" not in told[0]
    assert "a locked check was changed" in told[1]
    assert f"`{CHECK}` (agreed at {st(w)['commit'][:12]}): 1 line(s) of the agreed checks" in told[1]
    assert "check C2 opens with E" in told[1] and "git checkout <the commit named with the file>" in told[1]
    assert "CHECK_CHANGE_REQUEST" in told[1]
    assert t["state"] == S.COMPLETE and (w.root / CHECK).read_text() == GOOD
    assert st(w)["files"] == {CHECK: sha(GOOD)}                  # the record did not move
    results = [r["result"] for r in _lock_rows(w)]
    assert "FAIL" in results and results[-1] == "PASS"


def test_adding_checks_is_allowed(tmp_path):
    more = GOOD + "check extra: an empty shop says so\n"
    w = world(tmp_path, builds=[build(**{CHECK: more})])
    t = go(w)
    assert t["state"] == S.COMPLETE and len(prompts(w, "implement")) == 1
    assert (w.root / CHECK).read_text() == more
    rows = _lock_rows(w)
    assert rows and all(r["result"] == "PASS" for r in rows)
    assert "additions are allowed" in rows[-1]["detail"]


def test_a_file_git_takes_for_binary_is_still_compared(tmp_path):
    """git prints no patch for a file with a zero byte in it; the texts are compared all the same."""
    worse = "\0" + GOOD.replace("check C2 opens with E\n", "check C2 opens with anything\n")
    w = world(tmp_path, builds=[build(**{CHECK: worse}), build(**{CHECK: GOOD})])
    t = go(w)
    assert "of the agreed checks were changed or removed" in prompts(w, "implement")[1]
    assert t["state"] == S.COMPLETE and [r["result"] for r in _lock_rows(w)][0] == "FAIL"


def test_what_counts_as_a_lost_line():
    a = "one\ntwo\n\nthree"                                    # no newline at its end
    assert CL.lost_lines(a, a + "\nfour\n") == []               # an append is an addition
    assert CL.lost_lines(a, "zero\n" + a) == [] and CL.lost_lines(a, "one\nmore\ntwo\n\nthree\n") == []
    assert CL.lost_lines(a, "one\nTWO\n\nthree") == ["two"]
    assert CL.lost_lines(a, "two\n\nthree\none") in (["one"], ["two", "three"])    # moved is not kept
    assert CL.lost_lines(a, "") == ["one", "two", "three"]
    assert CL.lost_lines("A\nB\nC\nD", "B\nC\nD\nA\nB\nX\nC\nD") == []   # all there, in order
    assert CL.lost_lines("  x = 1\n", "  x = 1   \r\n") == []             # spaces at a line's end
    assert CL.lost_lines("  x = 1\n", "x = 1\n") == ["  x = 1"]            # an indent is the line
    assert CL.lost_lines("end\nend\n", "end\n") == ["end"]


def _changes_and_asks(text, commit=True):
    def turn(ctx):
        out = {"writes": {CHECK: text, "src/a.txt": "OK"}, "final": asks()(ctx)["final"]}
        if commit:
            out["commit"] = "T1: work"
        return out
    return turn


def test_a_file_git_was_told_not_to_watch_is_seen_on_disk(tmp_path):
    """`git status` does not list a file marked assume-unchanged, and HEAD still holds the
    agreed text. The file on disk is what a change session would edit: it is read too."""
    worse = GOOD.replace("check C1 price is whole\n", "check C1 price is anything\n")

    def hides(ctx):
        return {"writes": {CHECK: worse}, "run": [["git", "update-index", "--assume-unchanged", CHECK]],
                "final": asks()(ctx)["final"]}

    def unhides(ctx):
        return {"run": [["git", "update-index", "--no-assume-unchanged", CHECK], ["git", "checkout", "--", CHECK]],
                "writes": {"src/a.txt": "OK"}, "commit": "T1: work", "final": DONE}
    w = world(tmp_path, builds=[hides, unhides], judge=[YES])
    go(w)
    told = prompts(w, "implement")[1]
    assert "was not put to anybody: the file in the checkout is not the committed one" in told
    assert f"git checkout {st(w)['commit'][:12]} -- {CHECK}`, then commit" in told
    assert not w.judged and "requests" not in st(w)


@pytest.mark.parametrize("how", ["committed", "uncommitted", "only added lines"])
def test_a_request_is_put_to_nobody_while_an_agreed_file_is_not_as_agreed(tmp_path, how):
    """A yes takes the file as it then is. So nothing of the session's own may be in an agreed
    file when it asks: not a changed line, not an uncommitted edit, not even an added line."""
    worse = GOOD.replace("check C1 price is whole\n", "check C1 price is anything\n")
    text = GOOD + "check extra: return early\n" if how == "only added lines" else worse
    w = world(tmp_path, builds=[_changes_and_asks(text, commit=how != "uncommitted"),
                                build(**{CHECK: GOOD})], judge=[YES])
    t = go(w)
    assert not w.judged and "requests" not in st(w) and phases(w).count("checks") == 1
    assert st(w)["files"] == {CHECK: sha(GOOD)} and "file_commits" not in st(w)
    told = prompts(w, "implement")[1]
    assert "was not put to anybody" in told and f"`{CHECK}`" in told
    assert ("uncommitted changes" in told) is (how == "uncommitted")
    assert st(w)["not_put"] == 1 and t["state"] == S.COMPLETE and (w.root / CHECK).read_text() == GOOD
    assert not kinds(w, "check_change_asked")


def test_a_session_told_twice_to_put_the_files_back_is_then_an_ordinary_report(tmp_path):
    worse = GOOD.replace("check C1 price is whole\n", "check C1 price is anything\n")
    w = world(tmp_path, builds=[_changes_and_asks(worse), _changes_and_asks(worse), _changes_and_asks(worse),
                                build(**{CHECK: GOOD})], judge=[YES])
    t = go(w)
    assert not w.judged and st(w)["not_put"] == 2 and t["state"] == S.COMPLETE
    assert "FAIL" in [r["result"] for r in _lock_rows(w)]         # the third time its work was verified


def test_an_agreed_file_that_changed_while_the_answer_was_on_its_way_keeps_the_yes_unmade(tmp_path, monkeypatch):
    w = world(tmp_path, builds=[asks(), build()], judge=[YES])
    real = CL._ask

    def ask(c, P, t, spec, st_, req):
        out = real(c, P, t, spec, st_, req)
        if out[0] == "yes":
            (w.root / CHECK).write_text(GOOD + "something of the session's own\n")     # uncommitted, meanwhile
        return out
    monkeypatch.setattr(CL, "_ask", ask)
    w.c.approve("game", "T1", [], "victor")
    assert run_until(w.c, lambda: bool(st(w).get("requests")) and st(w)["requests"][0].get("answer"), 60)
    assert run_until(w.c, lambda: any("was agreed" in p and "meanwhile" in p for p in prompts(w, "implement")), 60)
    [r] = st(w)["requests"]
    # the paid yes is kept; the change is not made; and the same words may be asked again
    assert r["answer"] == "yes" and r["changed"] is False and "uncommitted changes" in r["change_note"]
    assert r["key"].endswith("-not-made") and CL.used(st(w)) == 0
    assert "change" not in st(w) and phases(w).count("checks") == 1
    told = [p for p in prompts(w, "implement") if "was agreed" in p][0]
    assert f"git checkout {st(w)['commit'][:12]} -- {CHECK}`, then commit" in told


def test_a_start_that_is_resumed_keeps_its_decision_about_the_change(tmp_path):
    """The coordinator stopped after the change session had its prompt: that session may have
    edited the file already, and is found again. A decision against the change stays as well."""
    w = world(tmp_path)
    t = go(w)
    spec, head = w.P.adapter.describe("T1"), t["head_sha"]
    asked = {**st(w), "change": {"key": "k", "n": 1}, "requests": [
        {"key": "k", "n": 1, "file": CHECK, "check": "C2", "wrong": "a", "should": "b", "answer": "yes"}]}
    t = {**t, "data": {**t["data"], CF.KEY: asked}}
    prompt, first = CF.start(w.c, w.P, t, spec, [], head)
    assert first["stage"] == "changing" and "change one agreed check" in prompt
    (w.root / CHECK).write_text(BETTER)                           # the session is at work
    assert CF.start(w.c, w.P, t, spec, [], head, resumed=first) == (prompt, first)
    none, unmade = CF.start(w.c, w.P, t, spec, [], head)          # a first decision now: not made
    event = unmade.pop("change_event")
    assert none == "" and unmade["stage"] == "agreed" and event["changed"] is False
    w.P.ws.run("checkout", "HEAD", "--", CHECK)
    again, kept = CF.start(w.c, w.P, t, spec, [], head, resumed=unmade)
    said = kept.pop("change_event")
    assert again == "" and kept == unmade
    assert said["changed"] is False and "uncommitted changes" in said["note"] and said["file"] == CHECK


def test_a_removed_agreed_check_file_is_found(tmp_path):
    def removes(ctx):
        return {"writes": {"src/a.txt": "OK"}, "run": [["git", "rm", "-q", CHECK]],
                "commit": "T1: work", "final": DONE}
    w = world(tmp_path, builds=[removes, build(**{CHECK: GOOD})])
    t = go(w)
    assert f"`{CHECK}` (agreed at {st(w)['commit'][:12]}) was removed" in prompts(w, "implement")[1]
    assert t["state"] == S.COMPLETE


def test_the_sprints_own_row_of_the_test_index_may_expect_more_never_less():
    lock = {"id": "shop", "expects": 4, "fails": 1, "steps": ["a", "b"]}
    t = {"task_id": "T1", "data": {CF.KEY: {"stage": "agreed", "commit": "c0", "index": lock,
                                             "files": {"tests/Index.lua": "x"}}}}

    def P(row):
        ws = SimpleNamespace(show_at=lambda head, path: "the index now")
        ad = SimpleNamespace(checks_index_row=lambda spec, head: row,
                             expectation_rows=lambda path, text: {} if path == "tests/Index.lua" else None)
        return SimpleNamespace(ws=ws, adapter=ad)
    f = lambda row: CL.findings(P(row), t, None, "h1")           # noqa: E731
    assert f({**lock}) == [] and f({**lock, "expects": 6, "steps": ["a", "b", "c"], "fails": 0}) == []
    [low] = f({**lock, "expects": 3})
    assert "expects 3 passes" in low and "4 were agreed" in low
    assert "no count of" in f({**lock, "expects": None})[0]
    assert "allows 2 designed failures" in f({**lock, "fails": 2})[0]
    assert "no longer names these agreed steps: b" in f({**lock, "steps": ["a"]})[0]
    assert "no longer has this sprint's row (shop)" in f(None)[0]

    def boom(spec, head):
        raise ValueError("unreadable")
    Q = P(lock)
    Q.adapter.checks_index_row = boom
    assert "could not be read (ValueError)" in CL.findings(Q, t, None, "h1")[0]


# ------------------------------------------------------------------ 3. second_look

def test_an_agreed_check_is_no_longer_the_sprints_own_for_the_second_look(tmp_path):
    w = world(tmp_path)
    t = go(w)
    work = second_look.own_work(w.c, w.P, t, t["data"]["task_base"], t["head_sha"])
    assert work["agreed"] == {CHECK: st(w)["commit"]} and CHECK not in work["lead"]
    w2 = world(tmp_path / "off", mode="off")
    t2 = go(w2)
    assert second_look.own_work(w2.c, w2.P, t2, t2["data"]["task_base"], t2["head_sha"])["agreed"] == {}


def test_the_second_look_reads_what_came_after_the_agreement_not_the_drafts(tmp_path):
    """The checks session changed its own draft after the reader's remark: that is the writing
    of the checks. A later commit of the sprint that takes an assertion out is not."""
    draft = GOOD.replace("opens with E", "opens with F")
    looser = GOOD.replace("check C2 opens with E\n", "")
    w = world(tmp_path, checks=[writes(draft), writes(GOOD, msg="T1: the check after the remark")],
              remarks=[[{"line": "C2", "what": "the plan says E"}]],
              builds=[build(**{CHECK: looser}), build(**{CHECK: GOOD})])
    w.c.approve("game", "T1", [], "victor")
    assert run_until(w.c, lambda: len(prompts(w, "implement")) >= 2, 80)
    t = w.c.store.task("game", "T1")
    head = [r for r in _lock_rows(w) if r["result"] == "FAIL"][0]["revision"]
    work = second_look.own_work(w.c, w.P, t, t["data"]["task_base"], head)
    found = second_look.scan(w.P, "T1", t["data"]["task_base"], head, work)
    seen = [i for i in found["items"] if i["file"] == CHECK]
    assert seen and all("agreed before the build" in i["what"] for i in seen)
    assert not [i for i in seen if "opens with F" in json.dumps(i)]        # the draft is nobody's finding
    assert "the Lead" not in json.dumps(seen)


# ------------------------------------------------------------------ a request to change a check

def test_a_request_that_is_agreed_is_made_by_a_checks_session_and_recorded_again(tmp_path):
    w = world(tmp_path, checks=[writes(), writes(BETTER, msg="T1: the check as asked")],
              builds=[asks(), build()], judge=[YES])
    t = go(w)
    assert phases(w)[:4] == ["checks", "implement", "checks", "implement"]
    got = st(w)
    assert got["stage"] == "agreed" and got["files"] == {CHECK: sha(BETTER)}
    assert got["file_commits"][CHECK] != got["commit"] and "change" not in got
    [r] = got["requests"]
    assert r["answer"] == "yes" and r["who"] == "Foundry-Kilo-Sonnet" and r["changed"] is True
    assert r["n"] == 1 and r["file"] == CHECK and r["should"] == "opens with the E key"
    # who decided: neither the persona that writes for this sprint nor the Lead
    assert r["who"] != got["writer"]
    # what the one who decided saw: the plan's lines, the file as agreed, the request
    [packet] = w.judged
    assert "- C2: C2: the shop opens with E" in packet or "- C2: the shop opens with E" in packet
    assert "check C2 opens with E" in packet and "What it should say: opens with the E key" in packet
    # the change session: told exactly what to change, and able to edit that one file only
    change = prompts(w, "checks")[1]
    assert "change one agreed check" in change and f"`{CHECK}`" in change and "opens with the E key" in change
    rules = session_of(w, "checks", 1)["permissions"]
    assert decide(rules, "edit", CHECK)[0] == "allow"
    for other in ("src/a.txt", "tests/checks/T2_check.txt", "tasks.json"):
        assert decide(rules, "edit", other)[0] == "deny", other
    # the build went on against the changed check, and the lock held it to that
    assert "a locked check was changed" not in "\n".join(prompts(w, "implement"))
    # the session that builds on is told what became of the request
    again = prompts(w, "implement")[1]
    assert f"Request 1 about `{CHECK}` (opens with the E key): agreed, and the check was changed." in again
    assert "1 more can be answered without the owner" in again
    assert t["state"] == S.COMPLETE and (w.root / CHECK).read_text() == BETTER
    assert [e["answer"] for e in kinds(w, "check_change_answered")] == ["yes"]
    assert [e["n"] for e in kinds(w, "check_change_asked")] == [1]
    assert [(e["changed"], e["file"]) for e in kinds(w, "check_changed")] == [(True, CHECK)]
    # one implementation attempt: neither the request nor the change session cost one
    assert t["attempt"] == 1


def test_a_request_that_is_not_agreed_gets_its_reason_and_the_same_session_builds(tmp_path):
    w = world(tmp_path, builds=[asks(), build()], judge=[NO])
    t = go(w)
    assert phases(w)[:3] == ["checks", "implement", "implement"] and "checks" not in phases(w)[1:]
    back = prompts(w, "implement")[1]
    assert "was not agreed (Foundry-Kilo-Sonnet): the check says what the plan says" in back
    assert "The check stands as agreed" in back
    assert len([s for s in w.P.client.sessions.values() if s["metadata"].get("phase") == "implement"]) == 1
    [r] = st(w)["requests"]
    assert r["answer"] == "no" and r["told"] is True and "changed" not in r
    assert st(w)["files"] == {CHECK: sha(GOOD)} and t["state"] == S.COMPLETE and len(w.judged) == 1


def test_the_same_request_said_again_is_not_asked_again(tmp_path):
    w = world(tmp_path, builds=[asks(), asks(), build()], judge=[NO])
    go(w)
    assert len(w.judged) == 1 and len(st(w)["requests"]) == 1
    assert len(kinds(w, "check_change_asked")) == 1


def test_the_third_request_is_the_owners(tmp_path):
    three = [asks(should=f"wording {i}") for i in (1, 2, 3)]
    w = world(tmp_path, checks=[writes(), writes(BETTER, msg="T1: the check as asked")],
              builds=[*three, asks(should="wording 4"), build()], judge=[NO, NO])
    w.c.approve("game", "T1", [], "victor")
    opened = lambda: w.c.obligations and w.c.store.q(                                # noqa: E731
        "SELECT * FROM decisions WHERE kind='expectation_change'")
    assert run_until(w.c, lambda: bool(opened()), 60), w.c.store.task("game", "T1")["next_action"]
    assert len(w.judged) == 2                                    # two by a model, never a third
    [d] = opened()
    assert d["status"] == "open" and "its request 3" in d["question"] and "wording 3" in d["question"]
    assert "the building session's own" in d["question"] and CL.is_mine(dict(d))
    # never from a chat for the owner: its question holds a session's words
    from foundry_coordinator.control import ControlChannel
    said = []
    ch = SimpleNamespace(c=w.c, _report=lambda a, status, text, *more: said.append((status, text)))
    ControlChannel._do_decision_answer(ch, {"project_id": "game", "task_id": "T1", "action_id": "act-chat", "payload": {
        "decision_id": d["decision_id"], "via": "chat", "option": f"{CL.ALLOW}: x"}}, {"task_id": "T1"}, "victor")
    assert said and said[0][0] == "rejected" and "not from a chat" in said[0][1]
    assert opened()[0]["status"] == "open"
    for _ in range(4):                                           # it waits; nothing else is asked
        w.c.tick()
    assert state(w) == S.IMPLEMENTING and len(w.judged) == 2
    assert "check change" in (w.c.store.task("game", "T1")["next_action"] or "")
    w.c.decision_answer("game", "T1", d["decision_id"], "", option=f"{CL.ALLOW}: let the check be changed as asked",
                        actor="victor", channel="control")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80), w.c.store.task("game", "T1")["next_action"]
    reqs = st(w)["requests"]
    assert [r["answer"] for r in reqs] == ["no", "no", "yes", "no"] and reqs[2]["who"] == "victor"
    assert reqs[2]["changed"] is True and st(w)["files"] == {CHECK: sha(BETTER)}
    # the owner is asked once: the fourth request is refused without a model and without them
    assert len(opened()) == 1 and len(w.judged) == 2
    assert "no further request is answered" in reqs[3]["why"]
    # and a fifth wording is not even recorded: it is an ordinary report
    t = w.c.store.task("game", "T1")
    s5 = SimpleNamespace(final_text=asks(should="wording 5")({})["final"], report={})
    assert CL.used(st(w)) == 4 and CL.on_idle(w.c, w.P, t, s5, {}) is None and len(st(w)["requests"]) == 4
    assert "this sprint's requests are used up" in prompts(w, "implement")[-1] or \
        "no further request is answered" in "\n".join(prompts(w, "implement"))


def test_the_owners_choice_counts_whatever_they_type_beside_it(tmp_path):
    three = [asks(should=f"wording {i}") for i in (1, 2, 3)]
    w = world(tmp_path, checks=[writes(), writes(BETTER, msg="T1: the check as asked")],
              builds=[*three, build()], judge=[NO, NO])
    w.c.approve("game", "T1", [], "victor")
    opened = lambda: w.c.obligations and w.c.store.q(                                # noqa: E731
        "SELECT * FROM decisions WHERE kind='expectation_change'")
    assert run_until(w.c, lambda: bool(opened()), 60)
    # a typed answer that names neither choice is not taken for "keep": it is refused, and
    # the owner's one decision is not spent
    with pytest.raises(ValueError, match="choose"):
        w.c.decision_answer("game", "T1", opened()[0]["decision_id"], "yes, change it", actor="victor",
                            channel="control")
    assert opened()[0]["status"] == "open"
    w.c.decision_answer("game", "T1", opened()[0]["decision_id"], "fine, the plan says the key, not keep",
                        option=f"{CL.ALLOW}: let the check be changed as asked", actor="victor", channel="control")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert st(w)["requests"][2]["answer"] == "yes" and st(w)["files"] == {CHECK: sha(BETTER)}
    for said, want in (("allowed? no", False), ("allow", True), ("ALLOW: x", True), ("keep: x", False),
                       ({"option": "allow: x", "note": "keep"}, True), ({"option": "keep"}, False), (None, False)):
        assert CL._allowed({"answer": said}) is want, said


def test_the_owner_may_also_keep_the_check(tmp_path):
    three = [asks(should=f"wording {i}") for i in (1, 2, 3)]
    w = world(tmp_path, builds=[*three, build()], judge=[NO, NO])
    w.c.approve("game", "T1", [], "victor")
    opened = lambda: w.c.obligations and w.c.store.q(                                # noqa: E731
        "SELECT * FROM decisions WHERE kind='expectation_change'")
    assert run_until(w.c, lambda: bool(opened()), 60)
    w.c.decision_answer("game", "T1", opened()[0]["decision_id"], "",
                        option=f"{CL.KEEP}: the check stands as agreed", actor="victor", channel="control")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert [r["answer"] for r in st(w)["requests"]] == ["no", "no", "no"]
    assert "the owner keeps the check as agreed" in prompts(w, "implement")[3]
    assert st(w)["files"] == {CHECK: sha(GOOD)} and phases(w).count("checks") == 1


@pytest.mark.parametrize("bad", [
    {"file": "src/a.txt", "check": "x", "wrong": "x", "should": "x"},          # not an agreed file
    {"file": CHECK, "check": "x", "wrong": "", "should": "x"},                 # says nothing
    "not json",
])
def test_a_block_that_is_no_request_is_an_ordinary_report(tmp_path, bad):
    block = bad if isinstance(bad, str) else json.dumps(bad)
    odd = lambda ctx: {"writes": {"src/a.txt": "OK"}, "commit": "T1: work",          # noqa: E731
                       "final": f"```CHECK_CHANGE_REQUEST\n{block}\n```\n{DONE}"}
    w = world(tmp_path, builds=[odd], judge=[YES])
    t = go(w)
    assert t["state"] == S.COMPLETE and not w.judged and "requests" not in st(w)


def test_what_a_request_may_hold_is_bounded():
    files = {CHECK: "x"}
    long = json.dumps({"file": "./" + CHECK, "check": "c" * 900, "wrong": "w " * 900, "should": "s" * 900})
    r = CL.parse_request(f"```CHECK_CHANGE_REQUEST\n{long}\n```", None, files)
    assert r["file"] == CHECK and all(len(r[k]) <= CL.FIELD_CHARS for k in ("check", "wrong", "should"))
    assert len(r["key"]) == 16
    assert CL.parse_request("", {"check_change_request": {"file": CHECK, "wrong": "a", "should": "b"}},
                            files)["wrong"] == "a"
    assert CL.parse_request("```CHECK_CHANGE_REQUEST\n[1, 2]\n```", {"check_change_request": 7}, files) is None


def test_who_decides_is_never_the_lead_nor_anybody_who_wrote_for_the_sprint(tmp_path, monkeypatch):
    w = world(tmp_path, builds=[asks(), build()], judge=[YES])
    # the project's reviewer is the Lead's own persona here: the reviewer is not asked
    monkeypatch.setattr(w.c, "lead", SimpleNamespace(settings=lambda P: {"persona": "foundry-kilo-SONNET"}),
                        raising=False)
    go(w)
    [r] = st(w)["requests"]
    t = w.c.store.task("game", "T1")
    other = CL.judge_persona(w.c, w.P, t)                        # "" or the deep reviewer: never the Lead
    assert other.casefold() != "foundry-kilo-sonnet" and r["who"] == other
    assert other.casefold() != str(st(w)["writer"]).casefold()
    if not other:
        assert r["answer"] == "no" and "nobody who did not write for this sprint could be asked" in r["why"]
        assert not w.judged
    monkeypatch.setattr(w.c, "lead", SimpleNamespace(settings=lambda P: {"persona": "Somebody-Else"}), raising=False)
    assert CL.judge_persona(w.c, w.P, t) == "Foundry-Kilo-Sonnet"
    # a persona an earlier session of the sprint ran under wrote for it too
    for s in w.c.store.sessions("game", "T1"):
        if s["role"] == "implementer":
            w.c.store.update_session(s["session_id"], data={**(s["data"] or {}),
                                                            "persona_history": ["Foundry-Kilo-Sonnet"]})
    assert CL.judge_persona(w.c, w.P, t).casefold() != "foundry-kilo-sonnet"
    # with nobody left, nobody is asked and the check stands
    monkeypatch.setattr(CL, "judge_persona", lambda c, P, t: "")
    spec = w.P.adapter.describe("T1")
    ans, who, why = CL._ask(w.c, w.P, t, spec, st(w), {**r, "key": "k2", "at": w.now[0]})
    assert (ans, who) == ("no", "") and "nobody who did not write for this sprint could be asked" in why


def test_a_plan_whose_acceptance_lines_changed_is_not_put_to_anybody(tmp_path):
    w = world(tmp_path)
    t = go(w)
    spec = w.P.adapter.describe("T1")
    req = CL.parse_request("", {"check_change_request": {"file": CHECK, "wrong": "a", "should": "b"}}, CL.held(t))
    ans, who, why = CL._ask(w.c, w.P, t, spec, {**st(w), "accept": "0" * 64}, {**req, "n": 1, "at": w.now[0]})
    assert (ans, who) == ("no", "") and "not the ones the checks were agreed against" in why and not w.judged


def test_nobody_answers_means_the_check_stands(tmp_path):
    w = world(tmp_path, builds=[asks(), build()], judge=[FoundryError("the router is busy")])
    w.c.approve("game", "T1", [], "victor")

    def done():
        w.now[0] += CL.RETRY_S + 1
        return state(w) == S.COMPLETE
    assert run_until(w.c, done, 80), w.c.store.task("game", "T1")["next_action"]
    [r] = st(w)["requests"]
    assert r["answer"] == "no" and "nobody answered (FoundryError), so the check stands" in r["why"]
    assert len(w.judged) == CL.TRIES and st(w)["files"] == {CHECK: sha(GOOD)}
    assert "nobody answered" in prompts(w, "implement")[1]


def test_a_paid_answer_is_kept_when_the_message_cannot_be_sent_yet(tmp_path, monkeypatch):
    w = world(tmp_path, builds=[asks(), build()], judge=[NO])
    real, fails = w.c._prompt_primary, [2]

    def flaky(P, t, text, key):
        if "check-change-no" in str(key) and fails[0]:
            fails[0] -= 1
            raise RuntimeError("the session's server did not answer")
        return real(P, t, text, key)
    monkeypatch.setattr(w.c, "_prompt_primary", flaky)
    t = go(w)
    assert t["state"] == S.COMPLETE and len(w.judged) == 1       # asked once, sent on the third try
    assert st(w)["requests"][0]["told"] is True and len(kinds(w, "check_change_answered")) == 1


def test_a_change_session_that_ends_early_leaves_the_checks_as_agreed(tmp_path):
    w = world(tmp_path, checks=[writes(), lambda ctx: {"error": "provider returned error: 500 upstream"}],
              builds=[asks(), build()], judge=[YES], task=WIDE)
    w.c.approve("game", "T1", [], "victor")

    def done():
        w.now[0] += 120
        return state(w) == S.COMPLETE
    assert run_until(w.c, done, 80), w.c.store.task("game", "T1")["next_action"]
    got = st(w)
    assert got["stage"] == "agreed" and got["files"] == {CHECK: sha(GOOD)} and "change" not in got
    [r] = got["requests"]
    assert r["answer"] == "yes" and r["changed"] is False and "ended early" in r["change_note"]
    assert phases(w).count("checks") == 2                        # the change is not tried again
    assert [(e["changed"], "ended early" in e["note"]) for e in kinds(w, "check_changed")] == [(False, True)]
    assert len(kinds(w, "check_changed")) == 1                   # said once
    # the session that builds on is held to the checks all the same, and is told what happened
    after = [s for s in w.P.client.sessions.values() if s["metadata"].get("phase") == "implement"][-1]
    assert decide(after["permissions"], "edit", CHECK)[0] == "deny"
    told = prompts(w, "implement")[-1]
    assert "## This sprint's checks are written" in told
    assert "agreed, but the change was not made" in told and "You may ask again." in told
    # and the same words may be asked again: they are a new request
    again = CL.parse_request("", {"check_change_request": {
        "file": CHECK, "check": "C2", "wrong": "it wants the letter, the plan means the key",
        "should": "opens with the E key"}}, CL.held(w.c.store.task("game", "T1")))
    assert again["key"] not in [x["key"] for x in got["requests"]]


def test_what_a_change_session_committed_before_it_was_lost_is_taken(tmp_path):
    def commits_then_dies(ctx):
        return {"writes": {CHECK: BETTER}, "commit": "T1: the check as asked",
                "error": "provider returned error: 500 upstream"}
    w = world(tmp_path, checks=[writes(), commits_then_dies], builds=[asks(), build()], judge=[YES])
    w.c.approve("game", "T1", [], "victor")

    def done():
        w.now[0] += 120
        return state(w) == S.COMPLETE
    assert run_until(w.c, done, 80), w.c.store.task("game", "T1")["next_action"]
    [r] = st(w)["requests"]
    assert r["changed"] is True and st(w)["files"] == {CHECK: sha(BETTER)}
    assert "a locked check was changed" not in "\n".join(prompts(w, "implement"))   # the build is not blamed


def test_a_building_start_that_is_tried_twice_still_tells_the_owners_note(tmp_path, monkeypatch):
    w = world(tmp_path)
    w.c.store.add_operator_message("act-1", "game", "T1", "", "task", "next_session", "victor",
                                   "Prices are in coins, never in gems.")
    real, fails = w.c._start_session, [1]

    def once(P, tid, spec, phase, *a, **k):
        if phase == "implement" and fails[0]:
            fails[0] -= 1
            raise RuntimeError("the session's server did not answer")
        return real(P, tid, spec, phase, *a, **k)
    monkeypatch.setattr(w.c, "_start_session", once)
    go(w)
    assert fails == [0] and "Prices are in coins, never in gems." in prompts(w, "implement")[0]
    assert len(st(w)["notes_told"]) == 1


def test_a_change_left_uncommitted_is_asked_for_once_and_then_not_taken(tmp_path):
    lazy = lambda ctx: {"writes": {CHECK: BETTER}, "final": DONE}                    # noqa: E731
    w = world(tmp_path, checks=[writes(), lazy, lazy], builds=[asks(), build()], judge=[YES])
    go(w)
    assert "is not committed. Commit it" in prompts(w, "checks")[2]
    [r] = st(w)["requests"]
    assert r["changed"] is False and "uncommitted" in r["change_note"]
    assert st(w)["files"] == {CHECK: sha(GOOD)}
    assert (w.root / CHECK).read_text() == GOOD                  # put back: the build meets the agreed text
    assert "a locked check was changed" not in "\n".join(prompts(w, "implement"))


def test_a_change_committed_at_the_second_asking_is_taken(tmp_path):
    lazy = lambda ctx: {"writes": {CHECK: BETTER}, "final": DONE}                    # noqa: E731
    w = world(tmp_path, checks=[writes(), lazy, writes(BETTER, msg="T1: the check as asked")],
              builds=[asks(), build()], judge=[YES])
    go(w)
    assert st(w)["requests"][0]["changed"] is True and st(w)["files"] == {CHECK: sha(BETTER)}


def test_after_an_agreed_change_the_file_is_held_to_its_new_text(tmp_path):
    worse = BETTER.replace("check C1 price is whole\n", "check C1 price is anything\n")
    w = world(tmp_path, checks=[writes(), writes(BETTER, msg="T1: the check as asked")],
              builds=[asks(), build(**{CHECK: worse}), build(**{CHECK: BETTER})], judge=[YES])
    t = go(w)
    at = st(w)["file_commits"][CHECK]
    back = [p for p in prompts(w, "implement") if "a locked check was changed" in p][0]
    assert f"`{CHECK}` (agreed at {at[:12]})" in back and at != st(w)["commit"]
    assert "check C1 price is whole" in back and t["state"] == S.COMPLETE
    assert (w.root / CHECK).read_text() == BETTER


# ------------------------------------------------------------------ from part 2's "known and left"

def test_a_checks_session_that_was_lost_is_started_once_more(tmp_path):
    w = world(tmp_path, checks=[lambda ctx: {"error": "provider returned error: 500 upstream"}, writes()])
    w.c.approve("game", "T1", [], "victor")

    def done():
        w.now[0] += 120
        return state(w) == S.COMPLETE
    assert run_until(w.c, done, 80), w.c.store.task("game", "T1")["next_action"]
    assert phases(w)[:3] == ["checks", "checks", "implement"]
    got = st(w)
    assert got["stage"] == "agreed" and got["retried"] == 1 and got["files"] == {CHECK: sha(GOOD)}
    assert [e.get("retry") for e in kinds(w, "checks_session_started")] == [None, True]
    assert CF.view(w.c.store.task("game", "T1"))["retried"] is True


def test_what_the_owner_queued_for_the_sprint_reaches_the_first_building_session_too(tmp_path):
    worse = GOOD.replace("check C2 opens with E\n", "check C2 opens with anything\n")
    w = world(tmp_path, builds=[build(**{CHECK: worse}), build(**{CHECK: GOOD})])
    w.c.store.add_operator_message("act-1", "game", "T1", "", "task", "next_session", "victor",
                                   "Prices are in coins, never in gems.")
    go(w)
    first, later = prompts(w, "checks")[0], prompts(w, "implement")
    assert "Prices are in coins, never in gems." in first        # as before: the sprint's first session
    assert "## Operator instructions (given to the session that wrote this sprint's checks)" in later[0]
    assert "Prices are in coins, never in gems." in later[0] and "[victor, " in later[0]
    assert "Prices are in coins" not in later[1]                 # once, not at every session
    assert len(st(w)["notes_told"]) == 1
    # nothing queued: no such section
    w2 = world(tmp_path / "quiet")
    go(w2)
    assert "Operator instructions" not in prompts(w2, "implement")[0]


def test_the_owners_note_reaches_the_build_when_the_checks_were_not_agreed_too(tmp_path):
    w = world(tmp_path, checks=[lambda ctx: {"final": '```coordinator-report\n{"status": "BLOCKED", '
                                                      '"blocker": "no idea"}\n```'}])
    w.c.store.add_operator_message("act-1", "game", "T1", "", "task", "next_session", "victor",
                                   "Prices are in coins, never in gems.")
    w.c.store.add_operator_message("act-2", "game", "T1", "ses-other", "session", "next_session", "victor",
                                   "For one session only.")
    go(w)
    assert st(w)["stage"] == "not_agreed"
    first = prompts(w, "implement")[0]
    assert "Prices are in coins, never in gems." in first and "For one session only." not in first
    assert "## This sprint's checks are written" not in first and len(st(w)["notes_told"]) == 1


def test_a_note_that_went_into_a_change_session_reaches_the_build_after_it(tmp_path):
    def asks_and_queues(ctx):
        w.c.store.add_operator_message("act-9", "game", "T1", "", "task", "next_session", "victor",
                                       "And the shop closes at night.")
        return asks()(ctx)
    w = world(tmp_path, checks=[writes(), writes(BETTER, msg="T1: the check as asked")],
              builds=[asks_and_queues, build()], judge=[YES])
    go(w)
    assert "And the shop closes at night." in prompts(w, "checks")[1]      # where it was delivered
    assert "And the shop closes at night." in prompts(w, "implement")[1]   # and the build after it


# ------------------------------------------------------------------ the page

def test_the_sprints_page_gets_the_requests_bounded(tmp_path):
    w = world(tmp_path, builds=[asks(wrong="w" * 900), build()], judge=[NO])
    go(w)
    v = CF.view(w.c.store.task("game", "T1"))
    assert v["locked"] is True
    [r] = v["requests"]
    assert r["n"] == 1 and r["answer"] == "no" and len(r["wrong"]) <= CL.FIELD_CHARS
    assert set(r) <= {"n", "file", "check", "wrong", "should", "answer", "who", "why", "changed", "change_note"}
    from foundry_router.control_center import ControlCenter
    page = ControlCenter._checks_first_view({**v, "requests": [{**r, "n": "x", "answer": "maybe",
                                                               "extra": "no"}] * 9})
    assert len(page["requests"]) == 6 and page["requests"][0]["n"] == 0
    assert page["requests"][0]["answer"] == "" and "extra" not in page["requests"][0]
    assert page["locked"] is True and page["retried"] is False
    old = ControlCenter._checks_first_view({"stage": "agreed"})  # an older coordinator says nothing of a lock
    assert old["locked"] is False and old["requests"] == []
