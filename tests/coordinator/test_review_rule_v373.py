"""[automation] review_product_only and blind_review_percent: a review sends a sprint back for the
product, not for paperwork; a share of the approvals is reviewed once more, blind."""
import json

import pytest

from foundry_coordinator import quality as Q
from foundry_coordinator import review as R
from foundry_coordinator import review_rule as RR
from foundry_coordinator import states as S
from tests.coordinator.helpers import (FakeFoundry, coordinator, make_repo, review_json, run_until, write_ok,
                                       write_profile)

SHA = "a" * 40


def world(tmp_path, answer, setting, script=None):
    root, _ = make_repo(tmp_path, "game", [{"id": "T1", "title": "The shop", "spec": "Write src/a.txt.",
                                            "scope": ["src/**"]}])
    pf = write_profile(tmp_path, "game", root, extra=f"[automation]\n{setting}\n")
    pf.write_text(pf.read_text().replace("[closeout]", '[closeout]\nmode = "session"\ntemplate = false'))
    seen = []

    def reply(packet):
        seen.append(packet)
        return answer(packet, len(seen))
    f = FakeFoundry(reply)
    chat = f.chat
    f.asked = []

    def spy(persona, messages, **kw):
        f.asked.append((persona, messages[0]["content"], kw))
        return chat(persona, messages, **kw)
    f.chat = spy
    c = coordinator(tmp_path, [pf], {"game": script or write_ok("src/a.txt")}, {"game": f})
    c.approve("game", "T1", [], "victor")
    return c, c.projects["game"], f, seen


def said(packet, verdict="CHANGES_REQUIRED", *findings, **more):
    d = json.loads(review_json(packet))
    return json.dumps({**d, "verdict": verdict, "findings": [
        {"severity": s, "kind": k, "file": p, "line": None, "message": m} for s, k, p, m in findings], **more})


def state(c):
    return c.store.task("game", "T1")["state"]


def kinds(c, kind):
    return [json.loads(e["detail"] or "{}") for e in c.store.q(
        "SELECT detail FROM events WHERE kind=? ORDER BY rowid", (kind,))]


PAPER = ("minor", "paperwork", "docs/plan.md", "the NEXT line of the plan is old")


def test_paperwork_alone_does_not_send_a_sprint_back(tmp_path):
    prompts = []

    def script(ctx):
        prompts.append(ctx["prompt"])
        return write_ok("src/a.txt")(ctx)
    c, P, f, seen = world(tmp_path, lambda p, n: said(p, "CHANGES_REQUIRED", PAPER, missing_evidence=[
        "the last gate block of docs/progress/T1_EVIDENCE_RAW.log"]), "review_product_only = true\nquality_records = true", script)
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert len(seen) == 1                                     # one review, no second round
    [r] = c.store.reviews("game", "T1")
    assert r["verdict"] == "APPROVED" and len(r["result"]["paper"]) == 2
    [e] = kinds(c, "review_paper_only")
    assert "NEXT line" in e["asked"][0]
    assert any("not an instruction to change code" in p and "NEXT line of the plan is old" in p for p in prompts)
    system, schema = f.asked[0][1], f.asked[0][2]["schema"]
    assert '"kind"' in system and "kind" in schema["properties"]["findings"]["items"]["required"]
    assert "kind" not in R.SCHEMA["properties"]["findings"]["items"]["properties"]
    m = {x["key"]: x for x in Q.build(c.store, P)["measures"]}
    assert m["rejections_useful"]["parts"][0]["n"] == 1


def test_off_the_same_review_sends_it_back_and_the_words_are_as_before(tmp_path):
    c, P, f, seen = world(tmp_path, lambda p, n: said(p, "CHANGES_REQUIRED", PAPER) if n == 1 else review_json(p),
                          "review_product_only = false", write_ok("src/a.txt"))
    assert run_until(c, lambda: len(seen) >= 1 and state(c) in (S.CHANGES_REQUIRED, S.IMPLEMENTING))
    assert (f.asked[0][1], f.asked[0][2]["schema"]) == R.with_operator_ids((R.SYSTEM, R.SCHEMA), [])
    assert c.store.reviews("game", "T1")[0]["verdict"] == "CHANGES_REQUIRED"
    assert not kinds(c, "blind_review") and not kinds(c, "review_paper_only")


class _C:
    """What `settle` uses of the coordinator."""
    def __init__(self):
        self.events, self.store = [], self

    def _lc(self, P, what):
        return False

    def event(self, *a, **kw):
        self.events.append(a)


@pytest.mark.parametrize("why,verdict,findings,more,want", [
    ("a fault of the product", "CHANGES_REQUIRED", [("minor", "product", "docs/a.md", "x")], {}, False),
    ("no kind", "CHANGES_REQUIRED", [("minor", None, "docs/a.md", "x")], {}, False),
    ("paper on a source file", "CHANGES_REQUIRED", [("major", "evidence", "src/a.lua", "x")], {}, False),
    ("paper on a test", "CHANGES_REQUIRED", [("major", "evidence", "tests/a.lua", "x")], {}, False),
    ("a weak test", "CHANGES_REQUIRED", [("major", "test", "", "asserts nothing")], {}, False),
    ("a repair of the code", "CHANGES_REQUIRED", [PAPER], {"required_repairs": ["make the button work"]}, False),
    ("a repair names code", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["update the plan and src/a.lua"]}, False),
    ("nothing said", "CHANGES_REQUIRED", [], {"required_repairs": ["update the plan"]}, False),
    ("blocked", "BLOCKED", [PAPER], {}, False),
    ("a fault it calls evidence", "CHANGES_REQUIRED",
     [("major", "evidence", "docs/evidence/T1/run.log", "the log shows the purchase fails")], {}, False),
    ("a repair of the game with a document in it", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["Make the door open as docs/plans/T1.md asks"]}, False),
    ("a tick that is none", "CHANGES_REQUIRED", [PAPER], {"required_repairs": ["Tick rate must drop to 10 Hz"]}, False),
    ("another", "CHANGES_REQUIRED", [PAPER], {"required_repairs": ["Tick the economy once per second"]}, False),
    ("work that a document asks for", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["Add the server-side price check that docs/progress/T1_PLAN.md asks for"]}, False),
    ("a value from a document", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["Replace the placeholder price with the one in docs/PRICES.md"]}, False),
    ("a line for a document", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["Add the missing gate line to docs/progress/T1_PLAN.md"]}, True),
    ("approved without a proof", "APPROVED", [PAPER],
     {"missing_evidence": ["No run shows that a purchase survives a rejoin"]}, False),
    ("a line cut off", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["update docs/plan.md " + "x" * 600 + " and stop the double charge"]}, False),
    ("a stale log", "CHANGES_REQUIRED", [("minor", "evidence", "docs/evidence/T1/gate.json", "old")],
     {"required_repairs": ["put the new docs/evidence/T1/gate.json in the evidence"]}, True),
    ("missing evidence and no finding", "CHANGES_REQUIRED", [], {"missing_evidence": ["docs/a.md"]}, False),
    ("a fault told as missing evidence", "CHANGES_REQUIRED", [PAPER],
     {"missing_evidence": ["evidence that the shop saves what a player bought"]}, False),
    ("a product repair in words of paper", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["show the status effect in the capture zone"]}, False),
    ("a second step", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["update docs/plan.md and stop the double charge"]}, False),
    ("a named service", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["add ShopService to docs/plan.md"]}, False),
    ("marks and documents", "CHANGES_REQUIRED", [PAPER],
     {"required_repairs": ["tick the last step", "commit docs/evidence/T1/a.png, then update docs/plan.md"]}, True),
    ("paper that names code", "CHANGES_REQUIRED",
     [("minor", "evidence", "", "no log line proves src/a.lua ever runs")], {}, False),
    ("an unknown severity", "CHANGES_REQUIRED", [PAPER, ("critical", "paperwork", "", "x")], {}, False),
    ("a small finding about the product", "CHANGES_REQUIRED", [PAPER, ("info", "product", "", "x")], {}, False),
    ("a path outside", "CHANGES_REQUIRED", [("minor", "evidence", "C:/x/a.lua", "old")], {}, False),
    ("more than is read", "CHANGES_REQUIRED", [PAPER] * 61, {}, False),
    ("approved, a small product note, a log missing", "APPROVED", [("minor", "product", "src/a.lua", "name")],
     {"missing_evidence": ["the boot count of docs/evidence/T1/boot.log"]}, True),
    ("approved with a major", "APPROVED", [("major", "product", "src/a.lua", "crash")], {}, False),
])
def test_when_in_doubt_it_stays_a_rejection(why, verdict, findings, more, want):
    from types import SimpleNamespace
    P = SimpleNamespace(id="game", profile=SimpleNamespace(raw={"automation": {"review_product_only": True}}))
    text = json.dumps({"sprint_id": "T1", "reviewed_commit_sha": SHA, "verdict": verdict, "findings": [
        {"severity": s, "file": p, "message": m, **({"kind": k} if k else {})} for s, k, p, m in findings],
        "evidence_inspected": [], "missing_evidence": [], "required_repairs": [], "residual_risks": [], **more})
    res = R.validate(text, project_id="game", task_id="T1", head_sha=SHA, scope=[])
    before = res["verdict"]
    out = RR.settle(_C(), P, {"task_id": "T1"}, res, text)
    assert (out["verdict"] == "APPROVED") is want, why
    assert want or out["verdict"] == before


def test_a_blind_review_sends_back_what_the_first_one_missed(tmp_path):
    ran = []

    def script(ctx):
        if ctx["phase"] == "closeout":
            return {"final": '```coordinator-report\n{"status": "DONE", "summary": "closed"}\n```'}
        ran.append(ctx["prompt"])
        return write_ok("src/a.txt", f"OK {len(ran)}")(ctx)

    def answer(packet, n):
        # 1: the approval; 2: the blind one; 3: after the fix; 4: its own blind one
        return said(packet, "CHANGES_REQUIRED", ("major", "product", "src/a.txt", "the price is negative")) \
            if n == 2 else review_json(packet)
    c, P, f, seen = world(tmp_path, answer, "blind_review_percent = 100\nquality_records = true", script)
    assert run_until(c, lambda: state(c) == S.COMPLETE, limit=80)
    assert len(seen) == 4 and any("the price is negative" in p for p in ran)
    assert "APPROVED" not in seen[1].split("## Task")[0] and "price is negative" in seen[2]
    assert [e["result"] for e in kinds(c, "blind_review")] == ["rejected", "ok"]
    rs = c.store.reviews("game", "T1")
    assert [r["verdict"] for r in rs] == ["APPROVED", "CHANGES_REQUIRED", "APPROVED"]
    m = {x["key"]: x for x in Q.build(c.store, P)["measures"]}["approvals_missed"]
    assert (m["value"], m["of"]) == (50.0, 2)
    assert len({b["session_id"] for b in f.binds if b["purpose"] == "review"}) == 4


@pytest.mark.parametrize("bad", ["not json", "raise", "minor"])
def test_a_blind_review_never_stops_a_sprint(tmp_path, bad):
    def answer(packet, n):
        if n == 1:
            return review_json(packet)
        if bad == "raise":
            raise RuntimeError("the router is away")
        return bad if bad != "minor" else said(packet, "CHANGES_REQUIRED", ("minor", "product", "src/a.txt", "a name"))
    c, P, f, seen = world(tmp_path, answer, "blind_review_percent = 100")
    assert run_until(c, lambda: state(c) == S.COMPLETE, limit=80)
    assert [e["result"] for e in kinds(c, "blind_review")] == ["ok" if bad == "minor" else "none"]
    if bad == "minor":                                   # not lost: the closing step gets it
        assert "a name" in RR.notes(c.store, "game", c.store.task("game", "T1"))[0]


def test_a_finding_that_is_plain_text_keeps_the_rejection():
    from types import SimpleNamespace
    P = SimpleNamespace(id="game", profile=SimpleNamespace(raw={}))
    d = {"sprint_id": "T1", "reviewed_commit_sha": SHA, "verdict": "CHANGES_REQUIRED", "evidence_inspected": [],
         "missing_evidence": [], "required_repairs": [], "residual_risks": [], "findings": [
             {"severity": "minor", "kind": "paperwork", "file": "", "message": "old"}, "the shop crashes"]}
    text = json.dumps(d)
    res = R.validate(text, project_id="game", task_id="T1", head_sha=SHA, scope=[])
    assert len(res["findings"]) == 1 and RR.settle(_C(), P, {"task_id": "T1"}, res, text) is res


@pytest.mark.parametrize("answer", ["repairs", "missing", "blocked"])
def test_a_blind_fault_outside_the_findings_counts_and_blocked_does_not(tmp_path, answer):
    more = {"repairs": {"required_repairs": ["stop the double charge"]}, "blocked": {},
            "missing": {"missing_evidence": ["nothing shows the shop saves"]}}[answer]
    c, P, f, seen = world(tmp_path, lambda p, n: said(
        p, "BLOCKED" if answer == "blocked" else "CHANGES_REQUIRED", **more) if n == 2 else review_json(p),
        "blind_review_percent = 100")
    assert run_until(c, lambda: bool(kinds(c, "blind_review")), limit=80)
    assert kinds(c, "blind_review")[0]["result"] == ("none" if answer == "blocked" else "rejected")


def test_the_approval_is_never_applied_after_a_blind_rejection(tmp_path, monkeypatch):
    c, P, f, seen = world(tmp_path, lambda p, n: said(p, "CHANGES_REQUIRED", ("major", "product", "src/a.txt", "bad"))
                          if n == 2 else review_json(p), "blind_review_percent = 100\n[lifecycle]\nenabled = true\nevidence = false\nobligations = false")
    first = []
    real = RR._back
    monkeypatch.setattr(RR, "_back", lambda c_, P_, tid, rid, row: first.append((rid, row)) or real(c_, P_, tid, rid, row))
    assert run_until(c, lambda: bool(first), limit=80)
    rid, row = first[0]
    t = c.store.task("game", "T1")
    assert t["state"] != S.APPROVED and rid in t["data"]["lc_rereview"]
    rev = c.store.review(rid, "game", "T1")
    for word in ("rejected", "running"):                 # "running": the coordinator went down after it was saved
        c.store.merge_data("game", "T1", blind_review={rid: word})
        assert RR.hold(c, P, c.store.task("game", "T1"), rev)["review"]["review_id"] == row["review_id"]
    assert c.store.task("game", "T1")["data"]["blind_review"][rid] == "rejected"
    assert RR.is_blind(row) and not RR.is_blind(rev)


def test_a_sprint_that_leaves_the_review_drops_the_call(tmp_path):
    from types import SimpleNamespace as NS
    c, P, f, seen = world(tmp_path, lambda p, n: review_json(p), "blind_review_percent = 100")
    assert not RR.busy(c, P, c.store.task("game", "T1"))
    c._blind_reviews = {("blind_review", "game", "T1", "rev-x"): {"rsid": "review-1", "head": SHA}}
    ended = []
    c._end_review_binding = lambda P_, sid, why: ended.append((sid, why))
    c.store.merge_data("game", "T1", blind_review={"rev-x": "running"})
    RR.sweep(c, NS(id="other"))
    c.store.x("UPDATE tasks SET state='PAUSED', resume_state='REVIEWING'")       # it comes back for the answer
    RR.sweep(c, P)
    assert not ended
    c.store.x("UPDATE tasks SET state='READY', resume_state=NULL")
    RR.sweep(c, P)
    assert ended == [("review-1", "aborted")] and not c._blind_reviews
    assert c.store.task("game", "T1")["data"]["blind_review"] == {"rev-x": "none"}


def test_a_summary_without_a_place_for_them_still_shows_the_notes():
    from types import SimpleNamespace as NS

    from foundry_coordinator.projects.roblox import closeout_template as CT
    spec = NS(task_id="T1", title="The shop", tier="B", tags=[], scope=[], data={})
    text = CT.summary(spec, {"review_notes": ["the plan is old"]}, "## What shipped\n")
    assert text.count("- the plan is old") == 1 and "## Follow-ups" in text
    assert "Follow-ups" not in CT.summary(spec, {}, "## What shipped\n")
    assert CT.summary(spec, {"review_notes": ["the plan is old"]}, None).count("- the plan is old") == 1


def test_the_share_is_picked_by_the_review_and_a_restart_does_not_ask_twice(tmp_path):
    from types import SimpleNamespace
    P = SimpleNamespace(id="game", profile=SimpleNamespace(raw={"automation": {"blind_review_percent": 5}}))
    n = sum(RR.picked(P, f"T{i}", f"rev-{i}") for i in range(4000))
    assert 140 < n < 260
    P = SimpleNamespace(id="game", profile=SimpleNamespace(raw={"automation": {}}))
    assert not any(RR.picked(P, "T1", f"rev-{i}") for i in range(300))
    c, P, f, seen = world(tmp_path, lambda p, n: review_json(p), "blind_review_percent = 100")
    assert run_until(c, lambda: state(c) == S.COMPLETE, limit=80)
    rev = c.store.reviews("game", "T1")[0]
    c.store.merge_data("game", "T1", blind_review={rev["review_id"]: "running"})
    asked = len(seen)
    assert RR.hold(c, P, c.store.task("game", "T1"), rev) is None and len(seen) == asked
    assert c.store.task("game", "T1")["data"]["blind_review"] == {rev["review_id"]: "none"}


def test_a_picture_in_git_lfs_is_listed_with_its_real_size():
    new = ("diff --git a/docs/evidence/T1/a.png b/docs/evidence/T1/a.png\n--- /dev/null\n+++ b/docs/evidence/T1/a.png\n"
           "@@ -0,0 +1,3 @@\n+version https://git-lfs.github.com/spec/v1\n+oid sha256:" + "1" * 64 + "\n+size 482113\n")
    assert R.lfs_note(new).startswith("stored in Git LFS: its pointer says 482113 bytes;")
    changed = new.replace("+oid", "-size 9\n+oid")
    assert "(before: 9)" in R.lfs_note(changed)
    assert R.lfs_note("+size 5\n") == "" and R.lfs_note(new + "x" * 4000) == ""
    budget = {"packet_chars": 60000, "source": "test", "max_tokens": 4000, "diff_cap": None}
    build = lambda **kw: R.build_packet(                     # noqa: E731
        project_id="game", task_id="T1", title="t", spec="s", scope=["docs/**"], base="b" * 40, head=SHA,
        commits=[], verification=[], files=[{"path": "docs/evidence/T1/a.png", "added": 3, "deleted": 0}],
        patch=lambda rel: new, priority=lambda f: 9, evidence=[], contract={}, provenance={}, budget=dict(budget), **kw)[0]
    line = lambda text: next(x for x in text.splitlines() if x.startswith("- docs/evidence/T1/a.png"))  # noqa: E731
    assert "482113 bytes" in line(build(lfs_sizes=True)) and "+3/-0" not in line(build(lfs_sizes=True))
    assert "+3/-0" in line(build()) and "LFS" not in line(build())         # the rule is off: as before
