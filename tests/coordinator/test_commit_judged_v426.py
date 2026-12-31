"""v0.181.426: a question whose commit it is that the Lead does not answer goes to the code review, not
to the owner. The commit stays and is in the review; the owner can change the answer afterwards."""

import json

import pytest

from foundry_coordinator import bookkeeping as BK
from foundry_coordinator import states as S
from foundry_coordinator.obligations import DecisionRefused
from tests.coordinator.helpers import FakeFoundry, by_task, coordinator, git, make_repo, review_json, run_until, write_ok, write_profile
from tests.coordinator.test_commit_owner_v368 import TASKS, TRAILER, _commit

IT = "docs/owner.md"


def _run(tmp_path, monkeypatch, review=None, rel=IT, lead=None, limit=30, until=None):
    """A sprint whose session had the checkout when somebody else committed `rel` on main."""
    from tests.coordinator import test_lifecycle_e2e as LC
    monkeypatch.setattr(LC, "CHECKS", {})
    root, _ = make_repo(tmp_path, "game", TASKS)

    def script(ctx):
        out = write_ok("src/a.txt")(ctx)
        if ctx["attempt"] == 1:
            _commit(root, rel, "docs: my note" + TRAILER, "mine")
        return out
    prof = write_profile(tmp_path, "game", root, publish="none", checks="", extra=LC.lifecycle_extra(continuations=0))
    seen = []

    def answers(p):
        seen.append(p)
        return (review or review_json)(p)
    c = coordinator(tmp_path, [prof], {"game": by_task({"T1": script, "T2": write_ok("src/c.txt")})},
                    {"game": FakeFoundry(answers)})
    if lead:
        monkeypatch.setattr(c, "_lead_on", lambda P: True)
        lead(c)
    c.approve("game", "T1", [], "owner")
    ok = run_until(c, until and (lambda: until(c)) or (lambda: c.store.task("game", "T1")["state"] == S.COMPLETE), limit=limit)
    assert ok, ([(h["to_state"], str(h.get("evidence") or h)[:300]) for h in c.store.history("game", "T1")][-6:], {k: str(v)[:300] for k, v in c.store.task("game", "T1").items() if k in ("state", "next_action", "blocker")},
                c.store.q("SELECT kind, detail FROM events ORDER BY rowid DESC LIMIT 6"))
    return c, root, seen


def _rows(c):
    return [c.obligations.decision(r["decision_id"]) for r in c.store.q(
        "SELECT decision_id FROM decisions WHERE kind=? ORDER BY opened_ts, decision_id", (BK.OWNER_KIND,))]


def _says(p, words):
    return json.dumps({**json.loads(review_json(p)), "residual_risks": [words]})


def test_without_a_lead_the_review_judges_it_and_nobody_is_asked(tmp_path, monkeypatch):
    sha = {}

    def review(p):
        sha["x"] = git(tmp_path / "game", "log", "--format=%H", "-1", "--", IT).strip()
        return _says(p, f"COMMIT {sha['x'][:12]}: not the sprint's, because it is the owner's note")
    c, root, seen = _run(tmp_path, monkeypatch, review)
    [d] = _rows(c)
    assert d["status"] == "answered" and BK.owner_answer(d["answer"]) == BK.JUDGED
    assert "it is the owner's note" in d["answer"] and d["actor"].startswith("reviewer:")
    assert (root / "docs" / "owner.md").read_text() == "mine"     # the commit stays
    text = seen[0]
    assert "COMMITS WHOSE MAKER NO RECORD SETTLES" in text and sha["x"][:12] in text
    assert "docs/owner.md" in text and "+mine" in text              # and the review sees its change
    assert len([s for s in c.store.sessions("game", "T1") if s["role"] == "implementer"]) == 1
    assert S.BLOCKED not in [h["to_state"] for h in c.store.history("game", "T1")]
    assert "commit_owner_judged" in [e["kind"] for e in c.store.q("SELECT kind FROM events")]


def test_a_review_that_says_nothing_judges_it_as_the_sprints(tmp_path, monkeypatch):
    c, _root, seen = _run(tmp_path, monkeypatch)
    [d] = _rows(c)
    assert d["answer"] == BK.JUDGED and d["actor"] == "policy:commit_owner"
    assert "when you cannot tell, it is the sprint's" in seen[0]


def test_the_reviews_objection_goes_to_the_session(tmp_path, monkeypatch):
    def review(p):
        return json.dumps({**json.loads(review_json(p)), "verdict": "CHANGES_REQUIRED", "findings": [
            {"severity": "major", "file": IT, "line": None, "message": "does not belong here"}]})
    c, _root, _seen = _run(tmp_path, monkeypatch, review, until=lambda c: len(
        [s for s in c.store.sessions("game", "T1") if s["role"] == "implementer"]) > 1)
    assert len(_rows(c)) == 1


@pytest.mark.parametrize("rel", ["kilo.jsonc", ".env", ".claude/settings.json", ".github/workflows/x.yml"])
def test_a_file_no_session_may_change_is_still_asked(tmp_path, monkeypatch, rel):
    c, _root, _seen = _run(tmp_path, monkeypatch, rel=rel, until=lambda c: bool(
        c.store.q("SELECT 1 FROM sqlite_master WHERE name='decisions'")) and bool(_rows(c)))
    for _ in range(3):
        c.tick()
    [d] = _rows(c)
    assert d["status"] == "open"


def test_the_lead_is_asked_first_and_the_review_takes_what_it_leaves(tmp_path, monkeypatch):
    got = []

    def lead(c):
        monkeypatch.setattr(BK, "leads_own", lambda *a: False)

        def take(P, t, ds):
            got.append(ds[0]["decision_id"])
            if len(got) == 3:                                    # it gives the question back
                c.store.merge_data("game", "T1", lead_handback={ds[0]["decision_id"]: 1})
        monkeypatch.setattr(c, "_lead_from_wait", take)
    c, _root, seen = _run(tmp_path, monkeypatch, lead=lead)
    [d] = _rows(c)
    assert got == [d["decision_id"]] * 3 and BK.owner_answer(d["answer"]) == BK.JUDGED
    assert "NO RECORD SETTLES" in seen[-1]


def test_a_commit_the_lead_may_have_made_goes_to_the_review_at_once(tmp_path, monkeypatch):
    def lead(c):
        monkeypatch.setattr(BK, "leads_own", lambda *a: True)
        monkeypatch.setattr(c, "_lead_from_wait", lambda *a: 1 / 0)
    c, _root, _seen = _run(tmp_path, monkeypatch, lead=lead)
    [d] = _rows(c)
    assert (d["evidence"]["lead_session"], BK.owner_answer(d["answer"])) == (True, BK.JUDGED)


def test_the_owner_changes_the_answer(tmp_path, monkeypatch):
    c, _root, _seen = _run(tmp_path, monkeypatch)
    [d] = _rows(c)
    change = lambda say, did=d["decision_id"]: c.decision_answer(                   # noqa: E731
        "game", "T1", did, say, actor="owner", channel="control")
    with pytest.raises(DecisionRefused, match="complete"):
        change(BK.OURS)
    c.store.x("UPDATE tasks SET state=? WHERE task_id='T1'", (S.REVIEWING,))
    for bad in ("maybe", "park the sprint", BK.JUDGED):
        with pytest.raises(ValueError, match="choose"):
            change(bad)
    assert len(_rows(c)) == 1
    change(BK.OURS)
    P, t = c.projects["game"], c.store.task("game", "T1")
    sets = lambda: [bool(BK.cleared(c.store, P, t, a)) for a in (BK.NOT_OURS, BK.OURS, BK.JUDGED)]   # noqa: E731
    assert sets() == [False, True, False]
    new = [x for x in _rows(c) if x["status"] == "answered"]
    assert len(new) == 1 and new[0]["supersedes"] == d["decision_id"] and new[0]["authority"] == "operator"
    change(BK.NOT_OURS, new[0]["decision_id"])
    assert sets() == [True, False, False]


def test_at_the_close_it_is_checked_and_reviewed_again(tmp_path, monkeypatch):
    from foundry_coordinator.adapters.base import FAIL, VerificationResult
    c, _root, _seen = _run(tmp_path, monkeypatch)
    P = c.projects["game"]
    head = P.ws.head()
    c.store.x("DELETE FROM decisions")
    c.store.x("UPDATE tasks SET state=?, reviewed_sha=? WHERE task_id='T1'", (S.CLOSING, head))
    t = c.store.task("game", "T1")
    assert c._claimed_commits(P, t, t["data"].get("task_base") or t["base_sha"], head, [IT])
    revoked = []
    monkeypatch.setattr(c.store, "revoke_approvals", lambda *a: revoked.append(a))
    bad = [VerificationResult("coordinator.scope", FAIL, True, "x", "", head)]
    vid = c.store.save_verification("game", "T1", head, "closeout", bad)
    assert c._commit_owner_question(P, t, head, vid, bad)
    assert c.store.task("game", "T1")["state"] == S.VERIFYING and len(revoked) == 1


def test_the_git_commands_of_the_sessions(tmp_path, monkeypatch):
    c, _root, _seen = _run(tmp_path, monkeypatch)
    P, t = c.projects["game"], c.store.task("game", "T1")
    cmd = lambda x: {"parts": [{"type": "tool", "tool": "bash", "state": {"input": {"command": x}}}]}   # noqa: E731
    monkeypatch.setattr(P.client, "transcript", lambda sid, directory="": [
        cmd("git status"), cmd("git add -A && git commit -m 'docs: x'"), cmd("ls"), {"parts": None}, "x"])
    said = c._git_commands(P, t)
    assert "git commit -m 'docs: x'" in said and "git status" not in said
    monkeypatch.setattr(P.client, "transcript", lambda *a, **k: 1 / 0)
    assert "not readable" in c._git_commands(P, t) and "1 session(s) without a readable record" in c._git_commands(P, t)


def test_the_git_commands_of_every_session_and_what_is_missing(tmp_path, monkeypatch):
    c, _root, _seen = _run(tmp_path, monkeypatch)
    P, t = c.projects["game"], c.store.task("game", "T1")
    rows = [{"role": "implementer", "session_id": f"s{n}", "data": {}} for n in range(8)]
    monkeypatch.setattr(c.store, "sessions", lambda *a, **k: rows)
    per = {"s0": 1}
    monkeypatch.setattr(P.client, "transcript", lambda sid, directory="": [{"parts": [{"type": "tool", "state": {
        "input": {"command": f"git commit -m {sid}-{n} " + "x" * 300}}} for n in range(per.get(sid, 2))]}])
    said = c._git_commands(P, t)
    assert "git commit -m s0-0" in said and "NOT SHOWN" not in said       # the first of eight sessions too
    per.update({f"s{n}": 12 for n in range(1, 8)})
    said = c._git_commands(P, t)
    assert "NOT SHOWN" in said and "no reason for" in said and len(said) < 16000


def test_a_review_from_before_is_not_used_again_and_the_next_gets_it_all(tmp_path, monkeypatch):
    c, _root, seen = _run(tmp_path, monkeypatch)
    P, t = c.projects["game"], c.store.task("game", "T1")
    assert t["data"].get("judged_unseen") is False                        # its review has seen it
    [d] = _rows(c)
    old = [r["review_id"] for r in c.store.reviews("game", "T1")]
    c.store.x("UPDATE decisions SET status='open', answer=NULL, evidence=? WHERE decision_id=?",
              (json.dumps({**d["evidence"], "asks": ""}), d["decision_id"]))
    c.store.x("UPDATE reviews SET verdict='CHANGES_REQUIRED'")
    c.store.x("UPDATE tasks SET state=? WHERE task_id='T1'", (S.REVIEWING,))
    assert c._judge_in_review(P, c.store.task("game", "T1"), d["decision_id"])
    t = c.store.task("game", "T1")
    assert t["data"]["judged_unseen"] is True and set(old) <= set(t["data"]["lc_rereview"])
    n = len(seen)
    assert run_until(c, lambda: len(seen) > n, limit=10)
    assert "NO RECORD SETTLES" in seen[-1] and "+mine" in seen[-1]


def test_a_change_after_the_last_check_is_checked_again(tmp_path, monkeypatch):
    c, _root, _seen = _run(tmp_path, monkeypatch)
    [d] = _rows(c)
    P, t = c.projects["game"], c.store.task("game", "T1")
    key = lambda: c._generic_key(P, t, c._reviewed_spec(P, "T1", P.ws.head())[0], P.ws.head(), "final", False)   # noqa: E731
    before = key()
    c.store.x("UPDATE tasks SET state=? WHERE task_id='T1'", (S.AWAITING_HUMAN,))
    c.decision_answer("game", "T1", d["decision_id"], BK.OURS, actor="owner", channel="control")
    assert c.store.task("game", "T1")["state"] == S.VERIFYING
    assert before and key() != before
