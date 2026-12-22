"""[automation] picture_review_ends: the list before the build, two fix rounds that stay on it,
then the owner's yes or no while the sprint closes."""
import base64
import hashlib
import json
import os
import re

import pytest

from foundry_coordinator import pictures as PIC
from foundry_coordinator import quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.adapters.foundry import FoundryError
from tests.coordinator.helpers import FakeFoundry, coordinator, make_repo, run_until, write_profile
from tests.coordinator.test_fast_lane import env as fast  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n"
DONE = '```coordinator-report\n{"status": "DONE", "summary": "ok"}\n```'
A, B = "docs/evidence/A-1/menu.png", "docs/evidence/A-1/shop.png"


class Router(FakeFoundry):
    """The reviewer's answers and the router's half of the questions."""

    def __init__(self):
        super().__init__()
        self.agreed = {"list": [{"check": "the menu shows five buttons"}]}
        self.looks, self.asked, self.taken, self.answers = [], [], [], []
        self.find = lambda n, rel: []                # look number, frame -> findings
        self.down = 0
        self.blind = lambda text: False              # a look that gives no usable answer
        self.first = {"good": False, "findings": ["the paws are too big"]}

    def persona_info(self, persona, client=""):
        return {"exists": True, "enabled": True, "strict": True, "client_allowed": True,
                "routes": [{"model": "vm", "vision": True}]}

    def chat(self, persona, messages, *, session_id="", max_tokens=4000, schema=None):
        body = messages[-1]["content"]
        if session_id.startswith("picture-list"):
            if isinstance(self.agreed, Exception):
                raise self.agreed
            self.planned = body[0]["text"]
            return json.dumps(self.agreed), {"served_model": "vm"}
        if session_id.startswith("first-look"):
            self.looked = body
            return json.dumps(self.first), {"served_model": "vm"}
        if not isinstance(body, list):
            return super().chat(persona, messages, session_id=session_id, max_tokens=max_tokens,
                                schema=schema)
        text = "\n".join(p.get("text") or "" for p in body)
        self.looks.append(text)
        if self.blind(text):
            return "I cannot say.", {"served_model": "vm"}
        frames = [{"path": r, "sha256": h, "image_seen": True, "subject_present": True, "validity": "ok",
                   "observation": "seen", "findings": self.find(len(self.looks), r)}
                  for r, h in re.findall(r"Required frame (\S+), SHA256 ([0-9a-f]{64})", text)]
        return json.dumps({"verdict": "changes_required" if any(f["findings"] for f in frames) else "approve",
                           "frames": frames}), {"served_model": "vm"}

    def pictures_ask(self, project, items):
        if self.down:
            self.down -= 1
            raise FoundryError("POST /v1/foundry/control/pictures/ask: HTTP 503")
        self.asked += items
        return {"ok": True}

    def pictures_answers(self, project):
        got = {a["id"] for a in self.answers} | {i for i, _ in self.taken}
        still = sorted({x["task"] for x in self.asked if x["id"] not in got})
        return {"answers": list(self.answers), "open_tasks": still, "open": len(still), "questions": [
            {k: x[k] for k in ("id", "task", "sha", "revision")} for x in self.asked if x["id"] not in got]}

    def pictures_withdraw(self, project, ids):
        self.asked = [x for x in self.asked if x["id"] not in ids]
        return {"ok": True}

    def pictures_taken(self, project, answers):
        self.taken += [tuple(x) for x in answers]
        self.answers = [a for a in self.answers if (a["id"], a["at"]) not in self.taken]
        return {"ok": True}

    def answer(self, rel, yes, note="", at=1.0):
        [x] = [x for x in self.asked if x["rel"] == rel]
        self.answers.append({"id": x["id"], "task": x["task"], "rel": rel, "finding": x["finding"],
                             "yes": yes, "note": note, "by": "victor", "at": at, "sha": x["sha"],
                             "revision": x["revision"]})


def world(tmp_path, on=True, frames=(A, B), extra="", files=None, task=None, script=None):
    f, prompts = Router(), []
    root, _ = make_repo(tmp_path, "game", [{
        "id": "A-1", "title": "The menu", "spec": "Build the menu with five buttons.",
        "tags": ["visual"], "scope": ["src/**", "docs/evidence/A-1/**"], **(task or {})}],
        extra_files=files)

    def work(ctx):
        prompts.append(ctx["prompt"])
        n = len(prompts)
        for rel in frames:
            p = os.path.join(ctx["workspace"], rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(PNG + rel.encode() + b"%d" % n)
        return {"writes": {"src/a.txt": f"OK {n}"}, "run": [["git", "add", "-A"]], "commit": f"A-1: work {n}",
                "final": DONE}
    prof = write_profile(tmp_path, "game", root, extra=f"""
[approval]
visual_model = true
asset_judge = true
[[approval.rules]]
match = "visual"
kind = "visual"
artifacts = ["docs/evidence/{{task}}/*.png"]
{extra}
[automation]
picture_review_ends = {str(on).lower()}
""")
    text = prof.read_text(encoding="utf-8")
    prof.write_text(text.replace("[roles]", '[roles]\nvisual_reviewer = "Foundry-Vision"').replace(
        '"docs", "art"]', '"docs", "art", "assets"]').replace(
        "max_review_calls = 4", "max_review_calls = 12"), encoding="utf-8")
    c = coordinator(tmp_path, [prof], {"game": script(prompts) if script else work}, foundry={"game": f})
    now = [1e6]
    c.clock = lambda: now[0]
    return c, c.projects["game"], f, prompts, now


def finish(c, tid="A-1", limit=60):
    ok = run_until(c, lambda: c.store.task("game", tid)["state"] == S.COMPLETE, limit)
    assert ok, {k: c.store.task("game", tid)[k] for k in ("state", "next_action", "blocker")}
    return c.store.task("game", tid)


def events(c, kind):
    return [{**e, "detail": json.loads(e["detail"] or "{}") if isinstance(e["detail"], str) else e["detail"]}
            for e in reversed(c.store.events("game", 500)) if e["kind"] == kind]


def test_the_list_comes_before_the_build_and_two_rounds_end_it(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    # look 1: both frames; look 2: the menu stays wrong, the shop gets a wish and a new defect
    f.find = lambda n, rel: {
        (1, A): ["the fifth button is missing"], (1, B): ["the price is cut off"],
        (2, A): ["LIST 2: the fifth button is still missing"],
        (2, B): ["NOTE: a warmer colour would be nice", "note: I would like a border"],
        (3, A): ["LIST 2: still missing", "NEW: the title is gone"]}.get((n, rel), [])
    c.approve("game", "A-1", [], "victor")
    t = finish(c)
    assert "Build the menu with five buttons" in f.planned
    assert "1. the menu shows five buttons" in prompts[0] and "2 fix rounds" in prompts[0]
    assert len(f.looks) == 3 and len(prompts) == 3, len(f.looks)
    # the first look has the agreed list; the later ones the round's findings and the earlier picture
    assert "the menu shows five buttons" in f.looks[0] and "EARLIER" not in f.looks[0]
    assert "LIST 1: the menu shows five buttons" in f.looks[1] and "the fifth button is missing" in f.looks[1]
    assert f"EARLIER picture of {A}" in f.looks[1]
    # round 1 sent both, round 2 only what is on the list
    assert "missing" in prompts[1] and "cut off" in prompts[1]
    assert "still missing" in prompts[2] and "border" not in prompts[2]
    # the rest went to the owner, once, and the sprint is closed
    [q] = f.asked
    assert (q["task"], q["rel"], q["title"]) == ("A-1", A, "The menu")
    assert "still missing" in q["finding"] and "the title is gone" in q["finding"]
    assert base64.b64decode(q["image"]).startswith(PNG)
    assert hashlib.sha256(base64.b64decode(q["image"])).hexdigest() == q["sha"]
    [n] = [e for e in events(c, "operator_notice") if "yes or no" in e["detail"]["title"]]
    assert "Pictures" in n["detail"]["text"]
    assert any("border" in x for x in t["data"]["visual_notes"])
    m = Q.picture_rounds(c.store, P, ["A-1"])
    assert (m["value"], m["of"], m["parts"][0]["n"]) == (2.0, 1, 1)


def test_off_changes_nothing(tmp_path):
    c, P, f, prompts, _ = world(tmp_path, on=False)
    f.agreed = AssertionError("no list is asked for")
    f.find = lambda n, rel: ["NOTE: odd"] if n == 1 else []
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert "picture review checks" not in prompts[0] and "What was agreed" not in f.looks[0]
    assert len(prompts) == 2 and not f.asked and not events(c, "picture_list_agreed")


def test_a_look_with_only_notes_accepts(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    f.find = lambda n, rel: ["the button is missing"] if n == 1 else ["NOTE: I would like more trees"]
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert len(prompts) == 2 and not f.asked
    assert [e["detail"]["why"] for e in events(c, "visual_approval_accepted_with_notes")] == [
        "(nothing left of the agreed list)"]


def test_a_reviewer_that_is_away_holds_the_sprint_half_an_hour_at_most(tmp_path):
    c, P, f, prompts, now = world(tmp_path)
    f.agreed = FoundryError("HTTP 503")
    c.approve("game", "A-1", [], "victor")
    for _ in range(3):
        c.tick()
    t = c.store.task("game", "A-1")
    assert not prompts and t["next_action"].startswith("waiting"), t
    now[0] += PIC.WAIT_MAX_S + 1
    finish(c)
    assert "picture review checks" not in prompts[0]
    [e] = events(c, "picture_list_agreed")
    assert e["detail"]["items"] == 0


def _left(tmp_path):
    """A sprint that closed with both pictures left to the owner."""
    c, P, f, prompts, now = world(tmp_path)
    f.find = lambda n, rel: ["LIST 1: a button is missing"] if n <= 3 else []
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert sorted(x["rel"] for x in f.asked) == [A, B]
    return c, P, f, prompts, now


def test_yes_keeps_the_picture_and_no_opens_the_sprint_for_it(tmp_path):
    c, P, f, prompts, now = _left(tmp_path)
    f.answer(B, True)

    def sweep():
        now[0] += PIC.POLL_S + 1
        PIC.sweep(c, P)
    sweep()
    assert c.store.task("game", "A-1")["state"] == S.COMPLETE and not f.taken     # one is still open
    f.answer(A, False, "the fifth button, please")
    sweep()
    assert c.store.task("game", "A-1")["state"] == S.QUEUED and len(f.taken) == 2
    [e] = events(c, "pictures_answered")
    assert e["detail"] == {"yes": 1, "no": 1}
    was, looks = len(prompts), len(f.looks)
    finish(c)
    p = prompts[was]
    assert "The owner: the fifth button, please" in p and A in p and "from the owner's answer" in p
    assert B not in p.split("## What the picture review checks")[1].split("\n## ")[0]
    assert "the fifth button, please" in f.looks[looks]                  # the review checks that list
    assert len(f.asked) == 2                                             # and this time it is right
    sweep()
    assert c.store.meta("pictures_open:game") == "0"
    before = len(events(c, "pictures_answered"))
    sweep()
    assert len(events(c, "pictures_answered")) == before


def test_an_answer_the_router_kept_opens_the_sprint_once(tmp_path):
    """`taken` failed after the sprint was opened: the same no comes again."""
    c, P, f, prompts, now = _left(tmp_path)
    f.answer(A, False)
    f.answer(B, True)
    real, f.pictures_taken = f.pictures_taken, lambda *a: (_ for _ in ()).throw(FoundryError("HTTP 503"))
    now[0] += 100
    PIC.sweep(c, P)
    assert c.store.task("game", "A-1")["state"] == S.QUEUED
    finish(c)
    f.pictures_taken = real
    now[0] += 100
    PIC.sweep(c, P)
    assert c.store.task("game", "A-1")["state"] == S.COMPLETE and not f.answers
    assert len(events(c, "repair_reopened")) == 1


def test_pictures_the_router_does_not_take_are_sent_again(tmp_path):
    c, P, f, prompts, now = world(tmp_path, frames=(A,))
    f.find, f.down = (lambda n, rel: ["LIST 1: a button is missing"]), 2
    c.approve("game", "A-1", [], "victor")
    assert run_until(c, lambda: f.down == 1, 60)
    c.tick()
    t = c.store.task("game", "A-1")
    assert t["state"] != S.COMPLETE and "could not be sent" in t["next_action"] and not f.asked
    looks = len(f.looks)
    for _ in range(3):
        now[0] += PIC.POLL_S + 1
        c.tick()
    finish(c)
    assert len(f.asked) == 1 and len(f.looks) == looks                   # no paid look was repeated


# ---------------------------------------------------------------------------- a family of models

ASSETS = """
rubric = "asset"
asset_from = ['^assets/source/([A-Z]+-[A-Z]+)/']
references = ["assets/source/{asset}/ref.png"]
scope_any = ["assets/source/**"]
"""
CAT, DOG = "docs/evidence/A-1/cat.png", "docs/evidence/A-1/dog.png"


def _family(tmp_path, first):
    def script(prompts):
        def work(ctx):
            prompts.append(ctx["prompt"])
            n = len(prompts)
            rels = [CAT] if n == 1 else [CAT, DOG]
            for rel in rels:
                p = os.path.join(ctx["workspace"], rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as fh:
                    fh.write(PNG + rel.encode())
            rep = first if n == 1 else {"status": "DONE", "summary": "ok"}
            return {"writes": {"src/a.txt": f"OK {n}"}, "run": [["git", "add", "-A"]],
                    "commit": f"A-1: work {n}", "final": f"```coordinator-report\n{json.dumps(rep)}\n```"}
        return work
    c, P, f, prompts, now = world(
        tmp_path, extra=ASSETS, script=script,
        files={"assets/source/AN-CAT/ref.png": "x", "assets/source/AN-DOG/ref.png": "x"},
        task={"scope": ["src/**", "docs/evidence/A-1/**", "assets/source/AN-CAT/**", "assets/source/AN-DOG/**"]})
    return c, P, f, prompts, now


def test_the_first_model_is_looked_at_before_the_others(tmp_path, monkeypatch):
    from foundry_coordinator import asset_judge as AJ
    monkeypatch.setattr(AJ, "checklist", lambda *a: ("ok", [{"part": "Tail", "check": "it is ringed"}], ""))
    c, P, f, prompts, _ = _family(tmp_path, {"status": "FIRST_LOOK", "summary": "cat", "frames": [CAT]})
    spec = P.adapter.describe("A-1")
    if not PIC.family(P, spec):
        pytest.fail(f"no family: {PIC._rule(P, spec)}")
    c.approve("game", "A-1", [], "victor")
    assert run_until(c, lambda: len(prompts) >= 2, 40), c.store.task("game", "A-1")
    assert "Tail: it is ringed" in prompts[0] and "FIRST_LOOK" in prompts[0] and "AN-CAT" in prompts[0]
    assert "the paws are too big" in prompts[1]
    d = c.store.task("game", "A-1")["data"]
    assert d["first_look"]["state"] == "done"
    assert d["picture_list"]["items"][-1] == "first look: the paws are too big"
    assert any("cat.png" in (p.get("text") or "") for p in f.looked)
    [e] = events(c, "picture_first_look")
    assert e["detail"]["findings"] == 1


def test_a_first_look_without_a_committed_frame_is_told_once(tmp_path, monkeypatch):
    from foundry_coordinator import asset_judge as AJ
    monkeypatch.setattr(AJ, "checklist", lambda *a: ("ok", [{"part": "", "check": "x"}], ""))
    c, P, f, prompts, _ = _family(tmp_path, {"status": "FIRST_LOOK", "frames": ["src/a.txt", DOG]})
    c.approve("game", "A-1", [], "victor")
    assert run_until(c, lambda: len(prompts) >= 2, 40)
    assert "None of the frames you named" in prompts[1] and not hasattr(f, "looked")


# ------------------------------------------------------------------------------- the filter

def test_keep_sorts_a_later_looks_findings(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    odd = "docs/evidence/A-1/a b.png"
    fs = [f"{A}: LIST 2: wrong", f"{A}: a defect with no label", f"{A}: NOTE: nicer", f"{odd}: note: a wish",
          f"[batch 2/3] {A}: NOTE: later", f"candidate B (the best of 2: A 3/5 x; B 4/5 y): {A}: NOTE: mine",
          f"candidate B: {A}: LIST 1: no tail", "NOTES on the door are unreadable"]
    arts = {A: "1", odd: "2"}
    assert PIC.keep(c, P, "A-1", fs, "r1", arts) == fs                              # the first look
    PIC.sent_back(c, P, "A-1", "r1", fs[:1], "r1", arts)
    # the look that asked for the round, read again after a session that changed nothing
    assert PIC.keep(c, P, "A-1", fs, "r1", arts) == fs
    assert PIC.keep(c, P, "A-1", fs, "r2", arts) == [fs[0], fs[1], fs[6], fs[7]]
    assert c.store.task("game", "A-1")["data"]["visual_notes"] == fs[2:6]


def test_what_goes_on_the_list_and_nothing_is_cut(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    many = [f"{A}: defect {n}" for n in range(120)]
    PIC.sent_back(c, P, "A-1", "r1", many, "", {A: "1"})
    PIC.sent_back(c, P, "A-1", "r2", [f"{A}: LIST 3: still", f"{A}: LIST 999: no such point",
                                      f"{A}: the enlist 4 button is gone", many[0]], "", {A: "1"})
    d = c.store.task("game", "A-1")["data"]
    assert d["picture_list"]["items"] == many + [f"{A}: LIST 999: no such point", f"{A}: the enlist 4 button is gone"]
    assert d["picture_round"] == {"revision": "r2", "look": "r2", "n": 2}


# --------------------------------------------------------------- what the review of this found

def test_a_session_that_fixes_nothing_is_not_approved_by_its_old_look(tmp_path):
    c, P, f, prompts, _ = world(tmp_path, frames=())
    def work(ctx):
        prompts.append(ctx["prompt"])
        first = len(prompts) == 1
        if first:
            os.makedirs(os.path.join(ctx["workspace"], os.path.dirname(A)), exist_ok=True)
            with open(os.path.join(ctx["workspace"], A), "wb") as fh:
                fh.write(PNG + b"same")
        return {**({"writes": {"src/a.txt": "OK"}, "run": [["git", "add", "-A"]], "commit": "A-1: work"}
                   if first else {}), "final": DONE}
    c.projects["game"].client.script = work
    f.find = lambda n, rel: ["the fifth button is missing"]             # no label: a plain finding
    c.approve("game", "A-1", [], "victor")
    finish(c)
    [q] = f.asked
    assert "fifth button" in q["finding"] and len(prompts) == 3
    assert not [a for a in c.store.approvals("game", "A-1", "visual") if a["approver"].startswith("model:")]


def test_findings_of_earlier_batches_survive_a_last_batch_nobody_could_judge(tmp_path):
    from types import SimpleNamespace as NS

    from foundry_coordinator import visual_approval as VA
    c, P, f, prompts, _ = world(tmp_path, on=False)
    c.approve("game", "A-1", [], "victor")
    c.store.merge_data("game", "A-1", visual_round={"revision": "r1", "judged": ["1"], "findings": [f"{A}: broken"],
                                                    "actor": "x"})
    sent = []
    c.reject_human = lambda pid, tid, findings, actor: sent.append(findings)
    P.profile.raw["approval"]["visual_rounds_max"] = 4
    P.profile.raw["approval"]["visual_inconclusive_retries"] = 0
    VA._uncertain(c, P, c.store.task("game", "A-1"), "r1", {A: "1", B: "2"}, "m", "f" * 20, 5, ["no answer"],
                  [NS()], [NS()], False)
    assert any("broken" in x for x in sent[0]) and not c.store.approvals("game", "A-1", "visual")


def test_an_unchanged_picture_the_owner_refused_is_not_taken(tmp_path):
    c, P, f, prompts, now = _left(tmp_path)
    f.answer(B, True)
    f.answer(A, False, "five buttons")
    looks = len(f.looks)

    def lazy(ctx):                               # captures nothing again
        prompts.append(ctx["prompt"])
        return {"writes": {"src/a.txt": f"OK {len(prompts)}"}, "run": [["git", "add", "-A"]],
                "commit": "A-1: words", "final": DONE}
    c.projects["game"].client.script = lazy
    now[0] += 100
    PIC.sweep(c, P)
    t = c.store.task("game", "A-1")
    assert t["state"] == S.QUEUED and not c.store.approvals("game", "A-1", "visual")
    was = len(prompts)
    finish(c)
    assert len(f.looks) == looks                                         # no look was paid for it
    assert "still the same one" in prompts[was + 1] and "five buttons" in prompts[was + 1]
    new = f.asked[2:]
    assert [x["rel"] for x in new] == [A] and new[0]["id"] not in {x["id"] for x in f.asked[:2]}


def test_a_no_whose_track_failed_is_told_once(tmp_path):
    c, P, f, prompts, now = _left(tmp_path)
    f.answer(A, False)
    f.answer(B, True)
    c.store.task_track = lambda pid, tid: "ui"
    c.store.track = lambda pid, name: {"state": "failed"}
    c.tracks.delivered = lambda P_, t: False
    for _ in range(3):
        now[0] += 100
        PIC.sweep(c, P)
    assert c.store.task("game", "A-1")["state"] == S.COMPLETE and not f.taken
    assert len([e for e in events(c, "operator_notice") if "your no waits" in e["detail"]["title"]]) == 1


def test_a_router_that_will_never_take_them_does_not_hold_the_sprint(tmp_path):
    c, P, f, prompts, now = world(tmp_path, frames=(A,))
    f.find = lambda n, rel: ["LIST 1: a button is missing"]
    def full(project, items):
        raise FoundryError("POST /v1/foundry/control/pictures/ask: HTTP 409 full 300 pictures wait")
    f.pictures_ask = full
    c.approve("game", "A-1", [], "victor")
    finish(c)
    [n] = [e for e in events(c, "operator_notice") if "could not be put to you" in e["detail"]["title"]]
    assert "a button is missing" in n["detail"]["text"]


def test_the_owner_gets_the_picture_a_finding_is_about(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    f.find = lambda n, rel: []
    c.approve("game", "A-1", [], "victor")
    t = finish(c)
    head = P.ws.head()
    arts = {r: hashlib.sha256(P.ws.bytes_at(head, r)).hexdigest() for r in (A, B)}
    assert PIC.to_owner(c, P, t, head, arts, [
        f"{A}: worse than {B}", f"candidate B (the best of 2: A 3/5 x): {B}: dark", "no frame is named",
        f"checklist C4 tail: ringed -> fails (see {B})"])
    by = {x["rel"]: x for x in f.asked}
    assert set(by) == {A, B, ""} and by[A]["finding"] == f"worse than {B}"
    assert by[B]["finding"].startswith("dark\nchecklist C4") and not by[""]["image"]
    assert "names no single picture" in by[""]["finding"]
    # a frame whose bytes at that commit are other ones than were judged: no picture
    f.asked.clear()
    assert PIC.to_owner(c, P, t, P.ws.head() + "", {A: "0" * 64}, [f"{A}: x"], "")
    c.store.merge_data("game", "A-1", picture_left=None)
    assert PIC.to_owner(c, P, t, head, {A: "0" * 64}, [f"{A}: x"], "")
    assert [x["image"] for x in f.asked] == [""]


def test_switched_on_in_the_middle_the_next_look_is_the_first(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    c.store.merge_data("game", "A-1", visual_changes_rounds=5, fast_lane={"vision_rounds": 3})
    assert "fix round" not in PIC.look_note(c, P, "A-1")
    fs = [f"{A}: NOTE: a wish"]
    assert PIC.keep(c, P, "A-1", fs, "r9", {A: "1"}) == fs
    assert PIC.rounds_done(c.store.task("game", "A-1")["data"]) == 0
    from foundry_coordinator.obligations import visual_round_allowance
    assert visual_round_allowance(P, c.store.task("game", "A-1")) == 2


def test_the_router_down_is_a_failed_try_not_a_stop(tmp_path):
    c, P, f, prompts, now = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    real = f.bind
    def down(*a, **k):
        raise FoundryError("HTTP 503")
    f.bind = down
    for _ in range(PIC.TRIES):
        assert PIC.agree(c, P, c.store.task("game", "A-1")) == "" or now
        now[0] += PIC.RETRY_S + 1
    d = c.store.task("game", "A-1")["data"]["picture_list"]
    assert d.get("items") == [] or d["tries"] == PIC.TRIES, d
    f.bind = real
    finish(c)


def test_switched_off_while_the_first_model_is_looked_at(tmp_path, monkeypatch):
    from foundry_coordinator import asset_judge as AJ
    monkeypatch.setattr(AJ, "checklist", lambda *a: ("ok", [{"part": "", "check": "x"}], ""))
    c, P, f, prompts, _ = _family(tmp_path, {"status": "FIRST_LOOK", "frames": [CAT]})
    def pending(*a):
        raise PIC.MC.Pending("first look")
    monkeypatch.setattr(PIC, "_look", pending)
    c.approve("game", "A-1", [], "victor")
    assert run_until(c, lambda: PIC.looking(c.store.task("game", "A-1")), 40)
    from foundry_coordinator import automation as AU
    AU.set_live(P, "picture_review_ends", False)
    assert run_until(c, lambda: len(prompts) >= 2, 40)
    assert "No look is due" in prompts[1] and not PIC.looking(c.store.task("game", "A-1"))


def test_a_checklist_that_came_back_broken_is_asked_for_again(tmp_path):
    """Before the build a bad answer was kept as the list's own, so every later look had none."""
    from foundry_coordinator import asset_judge as AJ
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    good = {"checklist": [{"id": f"C{n}", "part": "Tail", "check": f"ring {n}", "side": "center",
                           "kind": "presence"} for n in range(1, 9)], "limitations": []}
    said = ["no json", json.dumps(good)]
    f.chat = lambda *a, **k: (said.pop(0), {"served_model": "vm"})
    t = {**c.store.task("game", "A-1"), "run_id": "before-the-build"}

    def ask(sfx):
        return AJ._checklist(c, P, t, ["AN-CAT"], [("r.png", "image/png", PNG)], "", "", "fp", "Foundry-Vision",
                             [{"model": "vm", "vision": True}], "", sfx, "")
    assert ask(f"{AJ.PRE}0")[0] is None and ask(f"{AJ.PRE}0")[1]
    items = ask(f"{AJ.PRE}1")[0]
    assert len(items) == 8 and not said
    assert ask("")[0] == items                       # the look after the build scores the same list


# ------------------------------------------------- what nobody could judge, and the owner's no

def test_a_batch_nobody_could_judge_is_the_owners_not_taken(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    P.profile.raw["approval"]["visual_batch_frames"] = 1
    f.blind = lambda text: f"Required frame {A}" in text
    c.approve("game", "A-1", [], "victor")
    finish(c)
    [q] = f.asked
    assert q["rel"] == A and "could not be judged" in q["finding"] and q["image"] and q["sha"]
    [a] = c.store.approvals("game", "A-1", "visual")
    assert "the owner decides" in a["note"] and len(prompts) == 1
    assert q["sha"] not in c.store.task("game", "A-1")["data"].get("vision_clean", [])


def test_unjudged_frames_are_looked_at_again_after_a_fix_round(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    P.profile.raw["approval"]["visual_batch_frames"] = 1
    f.blind = lambda text: f"Required frame {B}" in text and len(prompts) == 1
    f.find = lambda n, rel: ["the button is missing"] if rel == A and len(prompts) == 1 else []
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert len(prompts) == 2 and "button is missing" in prompts[1] and "could not be judged" not in prompts[1]
    assert not f.asked and any(f"Required frame {B}" in x for x in f.looks[-2:])


def test_a_first_look_nobody_could_judge_goes_to_the_owner_and_a_no_binds(tmp_path):
    c, P, f, prompts, now = world(tmp_path)
    f.blind = lambda text: True
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert sorted(x["rel"] for x in f.asked) == [A, B] and all(x["sha"] for x in f.asked)
    f.answer(A, False, "too dark")
    f.answer(B, True)
    now[0] += 100
    PIC.sweep(c, P)
    d = c.store.task("game", "A-1")
    assert d["state"] == S.QUEUED and list(d["data"]["picture_refused"].values()) == ["too dark"]
    assert not d["data"].get("picture_left")


def test_a_no_about_no_single_picture_binds_the_set(tmp_path):
    c, P, f, prompts, now = _left(tmp_path)
    [a] = c.store.approvals("game", "A-1", "visual")[-1:]
    c.repair_reopen = lambda *x: None
    t = c.store.task("game", "A-1")
    assert PIC._reopen(c, P, t, [{"id": "x", "at": 1, "sha": "", "rel": "", "note": "warmer light", "by": "v",
                                  "finding": "x", "revision": a["revision"]}], "m", "i")
    d = c.store.task("game", "A-1")["data"]
    assert d["vision_clean"] == [] and d["picture_refused"] == {}
    [said] = PIC.refused(c, P, "A-1", a["artifacts"])
    assert "warmer light" in said and "not one of them" in said
    assert PIC.refused(c, P, "A-1", {**a["artifacts"], A: "0" * 64}) == []


def test_the_no_holds_with_the_setting_off(tmp_path):
    from foundry_coordinator import automation as AU
    c, P, f, prompts, now = _left(tmp_path)
    f.answer(A, False, "five buttons")
    f.answer(B, True)

    def lazy(ctx):                               # captures nothing again
        prompts.append(ctx["prompt"])
        return {"writes": {"src/a.txt": f"OK {len(prompts)}"}, "run": [["git", "add", "-A"]],
                "commit": "A-1: words", "final": DONE}
    P.client.script = lazy
    now[0] += 100
    PIC.sweep(c, P)
    AU.set_live(P, "picture_review_ends", False)
    was, asked = len(prompts), len(f.asked)
    finish(c)
    assert len(prompts) - was == 3 and [x["rel"] for x in f.asked[asked:]] == [A]


def test_what_the_judge_leaves_to_the_owner_is_asked_at_the_end(tmp_path, monkeypatch):
    from foundry_coordinator import visual_approval as VA
    c, P, f, prompts, _ = world(tmp_path)
    P.profile.raw["approval"].update(visual_rounds_max=4, visual_rounds_before_judge=1)
    monkeypatch.setattr(VA, "_judge", lambda c, P, t, r, arts, fs: [
        {"finding": x, "ruling": "real" if "missing" in x else "owner", "instruction": ""} for x in fs])
    f.find = lambda n, rel: {(1, A): ["the button is missing"], (2, A): ["LIST 2: still missing"],
                             (2, B): ["NEW: is this blue right?"]}.get((len(prompts), rel), [])
    c.approve("game", "A-1", [], "victor")
    finish(c)
    assert "blue" not in prompts[2] and "still missing" in prompts[2]
    [q] = f.asked
    assert q["rel"] == B and "blue" in q["finding"]                      # the last look was clean


def test_a_question_about_a_picture_that_is_gone_is_withdrawn(tmp_path):
    c, P, f, prompts, now = _left(tmp_path)
    [a] = c.store.approvals("game", "A-1", "visual")[-1:]
    now[0] += 100
    PIC.sweep(c, P)
    assert len(f.asked) == 2                     # as they were judged: nothing to take back
    c.store.add_approval("game", "A-1", "visual", "f" * 40, {**a["artifacts"], A: "0" * 64}, "model:x", "")
    now[0] += 100
    PIC.sweep(c, P)
    assert [x["rel"] for x in f.asked] == [B] and len(events(c, "pictures_withdrawn")) == 1


def test_a_judge_that_looks_blind_gets_no_name_and_no_earlier_picture(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    c.store.merge_data("game", "A-1", picture_round={"revision": "r", "n": 1}, picture_list={"items": [
        f"candidate B (the best of 2: A 3/5 x): {A}: worse than {B}", f"checklist C4 tail: ringed -> no (see {A}, {B})"]})
    n = PIC.look_note(c, P, "A-1", blind=(A, B))
    assert "LIST 1: worse than one picture" in n and "LIST 2: checklist C4 tail: ringed -> no\n" in n
    assert "png" not in n and "candidate" not in n and "earlier picture" not in n and "NOTE:" in n
    assert "earlier picture" in PIC.look_note(c, P, "A-1") and A in PIC.look_note(c, P, "A-1")


def test_hundreds_of_pictures_are_not_hundreds_of_questions(tmp_path):
    c, P, f, prompts, _ = world(tmp_path)
    c.approve("game", "A-1", [], "victor")
    arts = {f"docs/evidence/A-1/{n:03}.png": f"{n:064}" for n in range(100)}
    assert PIC.to_owner(c, P, c.store.task("game", "A-1"), P.ws.head(), arts, PIC.unjudged(sorted(arts), []))
    assert len(f.asked) == PIC.ASK_MAX + 1
    assert "099.png: could not be judged" in f.asked[-1]["finding"] or len(f.asked[-1]["finding"]) == 2000


# --------------------------------------------------------------------------------- the fast lane

@pytest.fixture
def quick(fast):  # noqa: F811
    """A fast-lane sprint with the setting on; look number -> what its frames are told."""
    from tests.coordinator import test_fast_lane as FT

    def build(says):
        e = fast([FT.GREEN], extra=FT.VISUAL + FT.vis_override() + "\n[automation]\npicture_review_ends = true\n",
                 vision=["changes_required"] * len(says))
        e.asked, real, left = [], e.ff.chat, list(says)

        def chat(persona, messages, *, session_id="", **k):
            raw, meta = real(persona, messages, session_id=session_id, **k)
            if session_id.startswith("fast-lane-vision") and left:
                got, text = json.loads(raw), left.pop(0)
                for f in got["frames"]:
                    f["findings"] = [text]
                raw = json.dumps(got)
            return raw, meta
        e.ff.chat = chat
        e.ff.pictures_ask = lambda project, items: e.asked.extend(items)
        e.ff.pictures_answers = lambda project: {"answers": [], "open": 1, "open_tasks": ["T1"]}
        e.c.approve("game", "T1", [], "victor")
        return e, FT, FT.drive(e, lambda t: t["state"] == S.COMPLETE)
    return build


def test_the_fast_lane_ends_after_two_rounds_too(quick):
    e, FT, t = quick(["the tab row overlaps", "LIST 1: it still overlaps", "it overlaps, no label"])
    assert len(FT.events(e, "fast_lane_vision_changes")) == 2
    [q] = e.asked
    assert q["rel"] == FT.CAP and q["finding"] == "it overlaps, no label" and q["image"]
    [a] = e.c.store.approvals("game", "T1", "visual")[:1]
    assert a["note"].startswith("accepted with notes after 2 CHANGES")
    assert t["data"]["picture_round"]["n"] == 2


def test_the_fast_lane_says_when_only_notes_were_left(quick):
    e, FT, t = quick(["the tab row overlaps", "NOTE: a warmer colour"])
    assert not e.asked and len(FT.events(e, "fast_lane_vision_changes")) == 1
    a = e.c.store.approvals("game", "T1", "visual")[0]
    assert "nothing left of the agreed list" in a["note"] and "warmer" in a["note"]
    assert a["approver"].startswith("coordinator:")


def test_the_fast_lane_does_not_take_a_refused_picture(quick):
    e, FT, t = quick([])
    P, fl = e.c.projects["game"], e.c.fast_lane
    looks = len([x for x in e.ff.chats if x.get("packet") == "vision"])
    _, arts, _ = fl._frames(P, [{"path": FT.CAP}])
    e.c.store.revoke_approvals("game", "T1", "the owner said no to a picture")
    e.c.store.merge_data("game", "T1", picture_refused={arts[FT.CAP]: "bigger tabs"}, vision_clean=[])
    sent = []
    fl._vision_changes = lambda *a: sent.append(a[8])
    fl._vision(P, FT.task(e), None, t["head_sha"], {"head": t["head_sha"]},
               {"captures": [{"path": FT.CAP}]}, [])
    assert "bigger tabs" in sent[0][0]
    assert len([x for x in e.ff.chats if x.get("packet") == "vision"]) == looks


def test_the_fast_lane_cuts_nothing_of_the_one_list(quick, monkeypatch):
    many = [f"defect {n}" for n in range(90)]
    monkeypatch.setattr("foundry_coordinator.visual_approval._valid_verdict", lambda a, frames, arts, first=[1]: (
        ("changes_required", [f"{frames[0][0]}: {x}" for x in many]) if first and not first.clear() else ("approve", [])))
    e, FT, t = quick([])
    [sent] = [x for x in e.c.store.events("game", 500) if x["kind"] == "fast_lane_vision_changes"]
    assert '"findings": 90' in json.dumps(sent["detail"]) or sent["detail"]["findings"] == 90
    assert "defect 89" in json.dumps(t["data"]["picture_list"])


def test_the_fast_lane_asks_the_owner_about_what_nobody_could_judge(quick, monkeypatch):
    monkeypatch.setattr("foundry_coordinator.visual_approval._valid_verdict",
                        lambda a, frames, arts: ("uncertain", ["no valid verdict"]))
    e, FT, t = quick([])
    [q] = e.asked
    assert q["rel"] == FT.CAP and "could not be judged: no valid verdict" in q["finding"] and q["image"]
