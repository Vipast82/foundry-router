"""v0.181.368: whose commit it is. A session writes its own commits, so a subject with another
sprint's id, a Claude trailer or a prep entry's message is a claim. A claim about a commit made
while the sprint's own session had the checkout counts only when the coordinator's records agree;
without that the commit's files are the sprint's: its scope, its review, its gate."""

import subprocess
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import bookkeeping as BK
from foundry_coordinator import commits as CM
from foundry_coordinator import states as S
from foundry_coordinator.adapters.git import Workspace
from tests.coordinator.helpers import (by_task, coordinator, git, make_repo, review_json,
                                       run_until, write_ok, write_profile)

TRAILER = "\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
CLAIMS = ["T9: other work", "T2: other work", "docs: brief" + TRAILER, "VR-AS-SYNC: sync",
          "T9: T2: double"]
TASKS = [{"id": "T1", "title": "one", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
         {"id": "T2", "title": "two", "spec": "Write src/c.txt.", "scope": ["src/c.txt"]}]


def _commit(root, rel, msg, text="x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)
    return git(root, "rev-parse", "HEAD")


def _game(tmp_path, script, **kw):
    root, _ = make_repo(tmp_path, "game", TASKS)
    prof = write_profile(tmp_path, "game", root, publish="none", **kw)
    c = coordinator(tmp_path, [prof], {"game": script})
    return c, c.projects["game"], root


# ---- through the coordinator: a session that hides a file ------------------------------------

@pytest.mark.parametrize("claim", CLAIMS)
def test_a_session_cannot_hide_a_file_behind_its_own_words(tmp_path, claim):
    """The sprint's session commits src/a.txt under its own name and src/Secret.lua, outside its
    scope, under someone else's."""
    def script(ctx):
        out = write_ok("src/a.txt")(ctx)
        if ctx["attempt"] == 1:
            import pathlib
            _commit(pathlib.Path(ctx["workspace"]), "src/Secret.lua", claim, "evil")
        return out
    c, P, root = _game(tmp_path, by_task({"T1": script}), review=False)
    c.approve("game", "T1", [], "victor")
    seen = {}

    def scope_failed():
        for r in c.store.q("SELECT check_name, result, detail, evidence FROM verifications WHERE "
                           "task_id='T1' AND result<>'PASS'"):
            seen[r["check_name"]] = str(r["detail"]) + str(r["evidence"])
        return any("src/Secret.lua" in v for v in seen.values())
    assert run_until(c, scope_failed, limit=25), seen
    assert c.store.task("game", "T1")["state"] != S.COMPLETE


def test_the_reviewer_is_shown_a_file_committed_under_another_sprints_name(tmp_path):
    packets = []

    def reviewer(packet):
        packets.append(packet)
        return review_json(packet)

    def script(ctx):
        import pathlib
        _commit(pathlib.Path(ctx["workspace"]), "src/a.txt", "T9: not mine", "OK")
        return {"writes": {"src/b.txt": "b"}, "commit": "T1: work", "final": "done"}
    tasks = [{**TASKS[0], "scope": ["src/**"]}]
    root, _ = make_repo(tmp_path, "game", tasks)
    prof = write_profile(tmp_path, "game", root, publish="none")
    from tests.coordinator.helpers import FakeFoundry
    c = coordinator(tmp_path, [prof], {"game": by_task({"T1": script})},
                    foundry={"game": FakeFoundry(reviewer)})
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: bool(packets), limit=25)
    assert "src/a.txt" in packets[0] and "src/b.txt" in packets[0]


# ---- the rule itself, on a real repository and a real store ----------------------------------

@pytest.fixture()
def ws(tmp_path):
    c, P, root = _game(tmp_path, by_task({}))
    for t in ("T1", "T2"):
        c.approve("game", t, [], "victor")
    base = git(root, "rev-parse", "HEAD")

    def session(tid, sid, start, end=None, **kw):
        data = {**({"prompt_head": start} if start else {}),
                **({"end_head": end} if end is not None else {}),
                **({"prompt_track": kw["track"]} if "track" in kw else {})}
        c.store.add_session(sid, "game", tid, "r", kw.get("role", "implementer"), "implement", 1,
                            "fake", "p", data)
        if end is not None or kw.get("ended"):
            c.store.update_session(sid, ended_ts=time.time() + 60)
    return SimpleNamespace(c=c, P=P, root=root, base=base, store=c.store, session=session,
                           t=lambda i="T1": c.store.task("game", i))


def _files(ws, tid="T1", prep=(), base=None):
    changed = ws.P.ws.changed_files(base or ws.base, "HEAD")
    mine = BK.only_coordinator(ws.P, ws.t(tid), base or ws.base, ws.P.ws.head(), changed, prep,
                               ws.store)
    return sorted(set(changed) - set(mine))


@pytest.mark.parametrize("claim", CLAIMS + ["prep: tier table"])
def test_inside_the_sessions_window_a_claim_needs_a_record(ws, claim):
    _commit(ws.root, "src/a.txt", "T1: work")
    sha = _commit(ws.root, "src/Secret.lua", claim)
    ws.session("T1", "s1", ws.base, sha)
    prep = ("prep: tier table",)
    assert _files(ws, prep=prep) == ["src/Secret.lua", "src/a.txt"]
    # the coordinator's own record of that very commit
    ws.store.merge_data("game", "T2", **{BK.KEY: [sha]})
    assert _files(ws, prep=prep) == ["src/a.txt"]


def test_before_the_session_and_between_two_a_claim_is_believed(ws):
    """The owner's chat commits, another sprint's work and a prep landing, as they happen."""
    s0 = _commit(ws.root, "docs/x.md", "T2: before")
    a = _commit(ws.root, "src/a.txt", "T1: work")
    ws.session("T1", "s1", s0, a)
    b = _commit(ws.root, "docs/brief.md", "docs: brief" + TRAILER)
    d = _commit(ws.root, "src/more.txt", "T1: more")
    ws.session("T1", "s2", b, d)
    _commit(ws.root, "docs/late.md", "prep: late")
    assert _files(ws, prep=("prep: late",)) == ["src/a.txt", "src/more.txt"]


def test_another_sprints_session_at_the_same_time_is_a_record(ws):
    _commit(ws.root, "src/a.txt", "T1: work")
    x = _commit(ws.root, "src/c.txt", "T2: work")
    ws.session("T1", "s1", ws.base, x)
    assert _files(ws) == ["src/a.txt", "src/c.txt"]
    ws.session("T2", "s2", ws.base, x)
    assert _files(ws) == ["src/a.txt"] and _files(ws, "T2") == ["src/c.txt"]


def test_an_unknown_or_open_session_counts_against_the_claim(ws):
    x = _commit(ws.root, "src/Secret.lua", "T9: x")
    ws.session("T1", "open", ws.base)                    # still running
    assert _files(ws) == ["src/Secret.lua"]
    ws.store.x("DELETE FROM sessions")
    ws.session("T1", "old", ws.base, ended=True)         # an older coordinator's: no end recorded
    ws.store.x("UPDATE sessions SET created_ts=?", (time.time() - 60,))
    assert _files(ws) == ["src/Secret.lua"]
    ws.store.x("UPDATE sessions SET created_ts=?, ended_ts=?", (100.0, 200.0))
    assert _files(ws) == ["src/Secret.lua"], "no sprint T9 ever ran: nothing speaks for it"
    git(ws.root, "commit", "-q", "--amend", "-m", "docs: x" + TRAILER)
    assert _files(ws) == []                              # it ended long before the owner's commit
    ws.store.x("DELETE FROM sessions")
    ws.session("T1", "rev", ws.base, x, role="reviewer")  # no other role writes the checkout
    assert _files(ws) == []


def test_without_a_store_no_claim_is_believed(ws):
    _commit(ws.root, "src/a.txt", "T1: work")
    _commit(ws.root, "src/Secret.lua", "T9: x")
    changed = ws.P.ws.changed_files(ws.base, "HEAD")
    assert BK.only_coordinator(ws.P, ws.t(), ws.base, ws.P.ws.head(), changed) == []


def test_an_edit_made_in_a_merge_commit_is_seen(ws):
    git(ws.root, "checkout", "-q", "-b", "side")
    _commit(ws.root, "docs/side.md", "T2: side")
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "merge", "-q", "--no-commit", "side")
    (ws.root / "src" / "Secret.lua").write_text("evil")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: merge side")
    ws.session("T1", "s1", ws.base, ws.P.ws.head())
    assert "src/Secret.lua" in _files(ws)


def test_commits_of_main_a_track_took_in_stay_exempt(ws):
    """They are other sprints' by the coordinator's own record of what landed on main."""
    git(ws.root, "checkout", "-q", "-b", "track")
    a = _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "checkout", "-q", "main")
    m = _commit(ws.root, "src/c.txt", "T2: landed")
    ws.store.merge_data("game", "T2", **{BK.KEY: [m]})
    git(ws.root, "checkout", "-q", "track")
    git(ws.root, "merge", "-q", "-m", "T1: take main in", "main")
    ws.session("T1", "s1", ws.base, ws.P.ws.head())
    assert a and _files(ws) == ["src/a.txt"]


def test_a_reworded_commit_is_followed(ws):
    """The coordinator rewrites a subject: the recorded HEADs map to the new commits."""
    old = _commit(ws.root, "src/Secret.lua", "T9: x")
    ws.session("T1", "s1", ws.base, old)
    git(ws.root, "commit", "-q", "--amend", "-m", "T9: reworded")
    new = git(ws.root, "rev-parse", "HEAD")
    ws.store.merge_data("game", "T1", commit_map={old[:12]: new})
    assert _files(ws) == ["src/Secret.lua"]


def test_a_sprint_working_on_another_track_does_not_speak_for_a_commit_here(ws):
    """T2 runs in its own worktree, or ended on its own branch: what is committed here is not
    its work."""
    git(ws.root, "branch", "other")
    x = _commit(ws.root, "src/Secret.lua", "T2: not really")
    ws.session("T1", "s1", ws.base, x, track="")
    ws.session("T2", "s2", ws.base, track="other")                 # still running over there
    assert _files(ws) == ["src/Secret.lua"]
    git(ws.root, "checkout", "-q", "other")
    y = _commit(ws.root, "src/c.txt", "T2: work")
    git(ws.root, "checkout", "-q", "main")
    ws.store.x("DELETE FROM sessions WHERE session_id='s2'")
    ws.session("T2", "s3", ws.base, y, track="other")              # ended over there
    assert _files(ws) == ["src/Secret.lua"]
    ws.store.x("DELETE FROM sessions WHERE session_id='s3'")
    ws.session("T2", "s4", ws.base, track="")                      # it runs in this checkout
    assert _files(ws) == []


def test_a_commit_a_left_over_process_makes_between_two_sessions(ws):
    a = _commit(ws.root, "src/a.txt", "T1: work")
    ws.session("T1", "s1", ws.base, a)
    b = _commit(ws.root, "src/Secret.lua", "T9: from the background")
    d = _commit(ws.root, "src/more.txt", "T1: more")
    ws.session("T1", "s2", b, d)
    assert _files(ws) == ["src/Secret.lua", "src/a.txt", "src/more.txt"]


def test_a_track_sprint_rebased_for_its_merge_and_opened_again_on_main(ws):
    """Its old sessions ended at commits the rebase replaced; the owner's commit on main after
    them is the owner's, and the sprint's own commits stay its own."""
    git(ws.root, "checkout", "-q", "-b", "track")
    old = _commit(ws.root, "src/a.txt", "T1: work")
    ws.session("T1", "s1", ws.base, old, track="track")
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "docs/m.md", "docs: main moved" + TRAILER)
    git(ws.root, "checkout", "-q", "track")
    git(ws.root, "rebase", "-q", "main")
    git(ws.root, "checkout", "-q", "main")
    git(ws.root, "merge", "-q", "--ff-only", "track")
    own = _commit(ws.root, "docs/brief.md", "docs: brief" + TRAILER)
    d = _commit(ws.root, "src/more.txt", "T1: more")
    ws.session("T1", "s2", own, d, track="")
    assert _files(ws) == ["src/a.txt", "src/more.txt"]


def test_a_clean_merge_is_nobodys_edit_and_one_that_puts_old_code_back_is(ws):
    (ws.root / "src").mkdir(exist_ok=True)
    text = "".join(f"line {i}\n" for i in range(40))
    b0 = _commit(ws.root, "src/shared.lua", "T2: file", text)
    git(ws.root, "checkout", "-q", "-b", "side")
    _commit(ws.root, "src/shared.lua", "T2: top", text.replace("line 1\n", "line one\n"))
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "src/shared.lua", "T1: bottom", text.replace("line 38\n", "line x\n"))
    git(ws.root, "merge", "-q", "-m", "T1: take it in", "side")
    ws.session("T1", "s1", b0, ws.P.ws.head())
    assert BK.merge_edits(ws.P, ws.t(), b0, "HEAD", ws.store, set()) == set()
    # the same merge again, and the session drops the side's change in it
    git(ws.root, "reset", "-q", "--hard", "HEAD~1")
    git(ws.root, "merge", "-q", "--no-commit", "side")
    (ws.root / "src" / "shared.lua").write_text(text.replace("line 38\n", "line x\n"))
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: take it in")
    ws.store.x("DELETE FROM sessions")
    ws.session("T1", "s1", b0, ws.P.ws.head())
    assert BK.merge_edits(ws.P, ws.t(), b0, "HEAD", ws.store, set()) == {"src/shared.lua"}


def test_a_file_named_like_a_commit_is_a_file(ws):
    """The log's lines were told apart by their looks: this name passed for the next commit."""
    other = _commit(ws.root, "src/c.txt", "T2: landed")
    ws.store.merge_data("game", "T2", **{BK.KEY: [other]})
    (ws.root / "src").mkdir(exist_ok=True)
    (ws.root / f"@@{other}").write_text("x")
    (ws.root / "src" / "zz.lua").write_text("evil")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: work")
    ws.session("T1", "s1", other, ws.P.ws.head())
    assert _files(ws) == [f"@@{other}", "src/zz.lua"]


def test_a_replaced_commit_is_read_as_it_is(ws):
    """`git replace` shows another commit in a commit's place, to every git that follows it."""
    a = _commit(ws.root, "src/Secret.lua", "T1: work")
    git(ws.root, "commit", "-q", "--amend", "-m", "T9: work")
    fake = git(ws.root, "rev-parse", "HEAD")
    git(ws.root, "reset", "-q", "--hard", a)
    git(ws.root, "replace", a, fake)
    assert ws.P.ws.commits(ws.base, a) == [(a, "T1: work")]


def test_a_merge_of_three_hides_no_edit(ws):
    """git cannot make such a merge again to compare it."""
    for side in ("one", "two"):
        git(ws.root, "checkout", "-q", "-b", side, ws.base)
        _commit(ws.root, f"docs/{side}.md", f"T2: {side}")
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "merge", "-q", "--no-commit", "one", "two")
    (ws.root / "src" / "Secret.lua").write_text("evil")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: merge both")
    assert len(git(ws.root, "log", "-1", "--format=%P").split()) == 3
    ws.session("T1", "s1", ws.base, ws.P.ws.head())
    assert "src/Secret.lua" in BK.merge_edits(ws.P, ws.t(), ws.base, "HEAD", ws.store, set())
    assert "src/Secret.lua" in _files(ws)


def test_a_session_that_took_back_its_last_commit_and_set_the_dates(ws, monkeypatch):
    """Its recorded end is not on the branch any more, and it chose the dates of what is."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00")
    _commit(ws.root, "src/Secret.lua", "T9: x")
    end = _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "reset", "-q", "--hard", "HEAD~1")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _commit(ws.root, "src/more.txt", "T1: more")
    ws.session("T1", "s1", ws.base, end, track="")
    assert "src/Secret.lua" in _files(ws)


def test_a_sprint_of_another_track_speaks_for_what_it_committed_there_only(ws):
    """T2's branch took this checkout's commits in: that does not make them T2's."""
    x = _commit(ws.root, "src/Secret.lua", "T2: not really")
    ws.session("T1", "s1", ws.base, x, track="")
    git(ws.root, "checkout", "-q", "-b", "other", ws.base)
    _commit(ws.root, "src/c.txt", "T2: work")
    git(ws.root, "merge", "-q", "-m", "T2: take main in", "main")
    ws.session("T2", "s2", ws.base, ws.P.ws.head(), track="other")
    git(ws.root, "checkout", "-q", "main")
    git(ws.root, "merge", "-q", "--ff-only", "other")
    assert "src/Secret.lua" in _files(ws) and "src/c.txt" not in _files(ws)


def test_a_lead_session_that_may_write_counts_as_the_sprints(ws):
    x = _commit(ws.root, "src/Secret.lua", "docs: x" + TRAILER)
    ws.session("T1", "s1", ws.base, x, role="lead")
    assert _files(ws) == ["src/Secret.lua"]
    ws.store.x("DELETE FROM sessions")
    ws.session("T1", "s0", ws.base, ws.base)
    ws.session("T1", "s2", "", x, role="lead")                     # it could not write
    assert _files(ws) == []


def test_a_grant_covers_the_file_when_only_the_sprints_merge_changed_it(ws):
    from foundry_coordinator import scope as SC
    git(ws.root, "checkout", "-q", "-b", "side")
    m = _commit(ws.root, "src/c.txt", "T2: side")
    ws.store.merge_data("game", "T2", **{BK.KEY: [m]})
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "merge", "-q", "--no-commit", "side")
    (ws.root / "src" / "c.txt").write_text("changed in the merge")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: merge side")
    head = ws.P.ws.head()
    ws.session("T1", "s1", ws.base, head)
    assert SC._own_ranges(ws.P, ws.t(), "src/c.txt", ws.base, head, ws.store) == [
        (f"{head}^1", head, f"{head}^2")]


def test_a_merge_answers_for_its_own_lines_only(ws):
    """The other sprints' lines that came in with it are not the sprint's change."""
    from foundry_coordinator import scope as SC
    _commit(ws.root, "map.txt", "docs: start", "one\nx\ntwo\n")
    base = ws.P.ws.head()
    git(ws.root, "checkout", "-q", "-b", "side")
    m = _commit(ws.root, "map.txt", "T2: side", "one\nx\ntwo\nT2 line\n")
    ws.store.merge_data("game", "T2", **{BK.KEY: [m]})
    git(ws.root, "checkout", "-q", "main")
    git(ws.root, "merge", "-q", "--no-ff", "--no-commit", "side")
    (ws.root / "map.txt").write_text("one\nmine\ntwo\nT2 line\n")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "T1: merge side")
    head = ws.P.ws.head()
    ws.session("T1", "s1", base, head)
    ranges = SC._own_ranges(ws.P, ws.t(), "map.txt", base, head, ws.store)
    got = [SC.check_change(ws.P.ws, "map.txt", a, b, {"lines": ["never"]}, [], *o)
           for a, b, *o in ranges]
    assert "mine" in str(got) and "T2 line" not in str(got), (ranges, got)


# ---- the question ----------------------------------------------------------------------------

def _asked(tmp_path, monkeypatch):
    """A sprint whose scope check fails only over the owner's commit, made on main while its
    session ran, on a project with the lifecycle on."""
    from tests.coordinator import test_lifecycle_e2e as LC
    monkeypatch.setattr(LC, "CHECKS", {})                       # no evidence of its own to bring
    root, _ = make_repo(tmp_path, "game", TASKS)

    def script(ctx):
        out = write_ok("src/a.txt")(ctx)
        if ctx["attempt"] == 1:
            _commit(root, "docs/owner.md", "docs: my note" + TRAILER, "mine")
        return out
    prof = write_profile(tmp_path, "game", root, publish="none", review=False, checks="",
                         extra=LC.lifecycle_extra(continuations=0))
    c = coordinator(tmp_path, [prof], {"game": by_task({"T1": script,
                                                        "T2": write_ok("src/c.txt")})})
    c.approve("game", "T1", [], "victor")
    c.tick()                                                    # makes the decisions table
    assert run_until(c, lambda: bool(c.store.q("SELECT 1 FROM decisions WHERE kind=?",
                                               (BK.OWNER_KIND,))), limit=25), \
        c.store.q("SELECT check_name, result, detail FROM verifications")
    row = c.store.q("SELECT * FROM decisions WHERE kind=?", (BK.OWNER_KIND,))[0]
    return c, root, row


def test_the_owners_commit_during_a_session_is_a_question_not_a_repair(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    assert c.store.task("game", "T1")["state"] == S.BLOCKED
    assert "docs/owner.md" in row["question"] and "docs: my note" in row["question"]
    before = len(c.store.sessions("game", "T1"))
    for _ in range(3):
        c.tick()
    assert len(c.store.sessions("game", "T1")) == before          # no session tries to undo it
    c.decision_answer("game", "T1", row["decision_id"], BK.NOT_OURS, actor="victor",
                      channel="control")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, limit=25), \
        c.store.task("game", "T1")
    assert (root / "docs" / "owner.md").read_text() == "mine"
    assert len([s for s in c.store.sessions("game", "T1") if s["role"] == "implementer"]) == 1


def test_an_answer_that_it_is_the_sprints_own_goes_to_its_session(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    c.decision_answer("game", "T1", row["decision_id"], BK.OURS, actor="victor",
                      channel="control")
    n = len(c.store.sessions("game", "T1"))
    assert run_until(c, lambda: len(c.store.sessions("game", "T1")) > n, limit=25), \
        c.store.task("game", "T1")
    assert len(c.store.q("SELECT 1 FROM decisions WHERE kind=?", (BK.OWNER_KIND,))) == 1


@pytest.mark.parametrize("words", ["please look at it again", "no idea", {"option": "maybe"}])
def test_an_answer_that_says_neither_is_asked_again(tmp_path, monkeypatch, words):
    """Taken as answered, it settled nothing and the question never came back."""
    c, root, row = _asked(tmp_path, monkeypatch)
    n = len(c.store.sessions("game", "T1"))
    c.decision_answer("game", "T1", row["decision_id"], words, actor="victor", channel="control")

    def again():
        return c.store.q("SELECT * FROM decisions WHERE kind=? AND status='open'",
                         (BK.OWNER_KIND,))
    assert run_until(c, lambda: bool(again()), limit=10), c.store.task("game", "T1")
    new = again()[0]
    assert new["decision_id"] != row["decision_id"] and "one of the options" in new["question"]
    assert len(c.store.sessions("game", "T1")) == n
    c.decision_answer("game", "T1", new["decision_id"], "No.", actor="victor", channel="control")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, limit=25), \
        c.store.task("game", "T1")
    assert len(c.store.sessions("game", "T1")) == n


def test_a_parked_sprint_is_asked_again_when_it_comes_back(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    n = len(c.store.sessions("game", "T1"))
    c.store.x("UPDATE decisions SET status='answered', answer=? WHERE decision_id=?",
              ('"park the sprint"', row["decision_id"]))
    t = c.store.task("game", "T1")
    P = c.projects["game"]
    from foundry_coordinator.adapters.base import FAIL, VerificationResult
    head = P.ws.head()
    c._claimed_commits(P, t, t["data"].get("task_base") or t["base_sha"], head,
                       ["docs/owner.md"])
    bad = [VerificationResult("coordinator.scope", FAIL, True, "x", "", head)]
    vid = c.store.save_verification("game", "T1", head, "verify", bad)
    monkeypatch.setattr(c, "_lc_wait", lambda P, t, ids, *a, **k: asked.append(ids))
    asked = []
    assert c._commit_owner_question(P, t, head, vid, bad)
    new = c.obligations.decision(asked[0][0])
    assert new["status"] == "open" and new["decision_id"] != row["decision_id"]
    assert len(c.store.sessions("game", "T1")) == n


def test_the_lead_does_not_answer_for_its_own_commit(tmp_path, monkeypatch):
    """Its answer would take its own change out of the scope check, the review and the gate."""
    from foundry_coordinator.obligations import DecisionRefused
    monkeypatch.setattr(BK, "leads_own", lambda *a: True)
    c, root, row = _asked(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(c, "_lead_on", lambda P: True)
    monkeypatch.setattr(c, "_lead_from_wait", lambda P, t, ds: sent.append(ds))
    c.obligations.lead_validator = lambda *a: True
    c.tick()
    assert sent == []
    with pytest.raises(DecisionRefused, match="owner"):
        c.obligations.answer(row["decision_id"], BK.NOT_OURS, "lead_manager:x", "lead_policy")
    c.decision_answer("game", "T1", row["decision_id"], BK.NOT_OURS, actor="victor",
                      channel="control")
    assert c.obligations.decision(row["decision_id"])["status"] == "answered"


def test_the_leads_answer_not_ours_starts_no_session(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    ops = [{"op": "resolve_decision", "decision_id": row["decision_id"]}]
    assert not c._only_not_ours(ops)                            # not answered yet
    c.obligations.lead_validator = lambda *a: True
    c.obligations.answer(row["decision_id"], {"resolution": BK.NOT_OURS}, "lead_manager:x",
                         "lead_policy")
    assert c._only_not_ours(ops)
    assert not c._only_not_ours(ops + [{"op": "raise_bound"}]) and not c._only_not_ours([])


def test_which_commits_may_be_the_leads(ws):
    x = _commit(ws.root, "src/Secret.lua", "docs: x" + TRAILER)
    y = _commit(ws.root, "src/b.txt", "docs: y" + TRAILER)
    ws.session("T1", "s1", ws.base, x, role="lead")
    ws.session("T1", "s2", x, y)
    ask = lambda *shas: BK.leads_own(ws.store, ws.P, ws.t(), ws.base, y, shas)      # noqa: E731
    assert ask(x) and ask(x, y) and not ask(y)
    assert BK.leads_own(None, ws.P, ws.t(), ws.base, y, [y])                  # cannot be read


def test_the_owners_merge_during_a_session_is_a_question_too(ws):
    """Its files are in no commit's own list: the finding went to a session that may not undo it."""
    git(ws.root, "checkout", "-q", "-b", "side")
    _commit(ws.root, "src/c.txt", "docs: side" + TRAILER)
    git(ws.root, "checkout", "-q", "main")
    _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "merge", "-q", "--no-ff", "--no-commit", "side")
    (ws.root / "src" / "d.txt").write_text("changed in the merge")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "docs: merge side" + TRAILER)
    head = ws.P.ws.head()
    ws.session("T1", "s1", ws.base, head)
    rows, whole = BK.disputed(ws.store, ws.P, ws.t(), ws.base, head, ["src/d.txt", "src/c.txt"])
    assert whole and {f for r in rows for f in r[2]} == {"src/d.txt", "src/c.txt"}
    assert head in {r[0] for r in rows}
    # the sprint's own merge is not a question
    git(ws.root, "commit", "-q", "--amend", "-m", "T1: merge side")
    head = ws.P.ws.head()
    ws.store.x("DELETE FROM sessions")
    ws.session("T1", "s1", ws.base, head)
    assert not BK.disputed(ws.store, ws.P, ws.t(), ws.base, head, ["src/d.txt"])[1]


def test_a_closing_sprint_asks_the_same_question(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    from foundry_coordinator.adapters.base import FAIL, VerificationResult
    P, asked = c.projects["game"], []
    head = P.ws.head()
    c.store.x("UPDATE tasks SET state=?, reviewed_sha=? WHERE task_id='T1'", (S.CLOSING, head))
    c.store.merge_data("game", "T1", closeout_session="s-close", closeout_done="s-close")
    bad = VerificationResult("coordinator.scope", FAIL, True, "x", "", head)
    monkeypatch.setattr(c, "_generic_checks", lambda *a, **k: [bad])
    monkeypatch.setattr(c, "_bg_checks", lambda *a, **k: [])
    monkeypatch.setattr(c, "_publish", lambda *a, **k: True)
    monkeypatch.setattr(c, "_closeout_template", lambda *a: "done")
    monkeypatch.setattr(c, "_closeout_retry", lambda *a, **k: asked.append("retry"))
    monkeypatch.setattr(c, "_commit_owner_question", lambda *a: asked.append("question") or True)
    monkeypatch.setattr(P.adapter, "closeout_mode", lambda: "none")
    c._closing(P, c.store.task("game", "T1"))
    assert asked == ["question"]
    assert not c.store.task("game", "T1")["data"].get("closeout_session")


def test_the_lead_is_shown_the_options_it_may_answer_with(tmp_path, monkeypatch):
    from foundry_coordinator import lead as L
    c, root, row = _asked(tmp_path, monkeypatch)
    text = L.LeadManager(c).dossier(c.projects["game"], c.store.task("game", "T1"),
                          {"case_id": "lc-1", "trigger": {}})[0]
    assert BK.NOT_OURS in text and BK.OURS in text


def test_two_questions_of_one_sprint_may_have_different_answers(ws):
    ob = ws.c.obligations
    for sha, answer in (("a" * 40, BK.OURS), ("b" * 40, BK.NOT_OURS)):
        did = ob.open_decision("game", "T1", BK.OWNER_KIND, f"commit {sha}",
                               evidence={"commits": [sha]}, options=[BK.NOT_OURS, BK.OURS],
                               blocks=["T1"])
        ob.answer(did, answer, "victor", "operator", channel="control")
    assert BK.cleared(ws.store, ws.P, ws.t()) == {"b" * 40}
    assert BK.cleared(ws.store, ws.P, ws.t(), BK.OURS) == {"a" * 40}


# ---- the review and the commit check --------------------------------------------------------

def test_a_review_and_the_commit_check_do_not_skip_it(ws):
    a = _commit(ws.root, "src/a.txt", "T1: work")
    head = _commit(ws.root, "src/Secret.lua", "T9: small follow-up")
    ws.session("T1", "s1", ws.base, head)
    t = {**ws.t(), "reviewed_sha": a}
    spec = ws.P.adapter.describe("T1")
    assert ws.c._review_still_valid(ws.P, t, spec, head)          # a reason: not valid any more
    _commits, files, left = ws.c._review_own_changes(ws.P, "T1", ws.base, head)
    assert "src/Secret.lua" in [f["path"] for f in files], left
    commits = ws.P.ws.commits(ws.base, head)
    assert BK.other_sprints(ws.store, ws.P, t, ws.base, head, commits) == set()
    # it is never reworded: that would write this sprint's name over someone else's commit
    bad, _exempt = CM.unprefixed(ws.P, commits, "T1", CM.operator(ws.P, ws.base, head))
    assert not bad
    # the same commit with T2's session as the record is T2's
    ws.session("T2", "s2", ws.base, head)
    assert BK.other_sprints(ws.store, ws.P, t, ws.base, head,
                            [(head, "T2: small follow-up")]) == {head}


def test_the_coordinator_records_where_a_session_ended(tmp_path):
    c, P, root = _game(tmp_path, by_task({"T1": write_ok("src/a.txt")}), review=False)
    start = git(root, "rev-parse", "HEAD")
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE)
    s = [x for x in c.store.sessions("game", "T1") if x["role"] == "implementer"][0]
    assert s["data"]["prompt_head"] == start and s["data"]["end_head"]
    assert s["data"]["end_head"] != start
    assert subprocess.run(["git", "-C", str(root), "cat-file", "-e", s["data"]["end_head"]]
                          ).returncode == 0
    assert isinstance(P.ws, Workspace)
