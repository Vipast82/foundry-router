"""[automation] picture_labels: the owner labels past pictures without seeing what the reviewer said."""
import base64
import hashlib
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import picture_labels as PL
from foundry_coordinator import quality as Q
from foundry_coordinator.automation import set_live
from tests.coordinator.helpers import FakeFoundry, coordinator, make_repo, write_profile

PNG = b"\x89PNG\r\n\x1a\n"


class Router(FakeFoundry):
    def __init__(self):
        super().__init__()
        self.sent, self.answers, self.taken = [], [], []

    def labels_ask(self, project, items):
        self.sent += items
        return {"ok": True}

    def labels_answers(self, project):
        return {"answers": [a for a in self.answers if [a["id"], a["at"]] not in self.taken]}

    def labels_taken(self, project, answers):
        self.taken += answers


@pytest.fixture
def w(tmp_path):
    root, _ = make_repo(tmp_path, "game", [{"id": "T1", "title": "T1", "spec": "x", "scope": ["src/**"]}])
    pf = write_profile(tmp_path, "game", root)
    f = Router()
    c = coordinator(tmp_path, [pf], {"game": lambda ctx: {}}, {"game": f})
    P = c.projects["game"]
    files = {}
    c.store.x("INSERT INTO tasks (project_id, task_id, state, data) VALUES ('game','T1','COMPLETE','{}')")
    assert c.store.task("game", "T1")["state"] == "COMPLETE"
    P.ws.bytes_at = lambda rev, rel: files.get((rev, rel))
    now = NS(t=1e9)
    c.clock = lambda: now.t

    def review(n, verdict, findings=(), rels=None, old=False, **kw):
        rels = rels or [f"docs/e/{n}.png"]
        arts = {}
        for r in rels:
            files[(f"r{n}", r)] = PNG + f"{n}{r}".encode()
            arts[r] = hashlib.sha256(files[(f"r{n}", r)]).hexdigest()
        d = {"verdict": verdict, "persona": "Eye", "served_model": "vm", "revision": f"r{n}", "artifacts": arts,
             "findings": list(findings), **kw}
        if not old:
            d["frames"] = PL.frames_of(verdict, list(findings), rels)
        c.store.event("game", "T1", "model_visual_review", detail=d)

    def look():
        now.t += PL.EVERY_S + 1
        PL.tick(c, P)
    return NS(c=c, P=P, f=f, files=files, review=review, look=look)


def test_what_a_review_said_of_each_picture():
    a, b, c = "e/a.png", "e/b.png", "e/c.png"
    assert PL.frames_of("approve", [], [a, b]) == {a: False, b: False}
    assert PL.frames_of("changes_required", [f"{a}: cut off"], [a, b]) == {a: True, b: False}
    # a finding that names no picture: nothing is certain about the others
    assert PL.frames_of("changes_required", [f"{a}: cut off", "ugly"], [a, b]) == {a: True}
    assert PL.frames_of("uncertain", ["?"], [a]) == {}
    # recorded before the pictures were named: a large set, or a full list of findings, is not certain
    arts = {f"e/{i}.png": str(i) for i in range(12)}
    assert PL.judged({"verdict": "approve", "artifacts": arts}) == {}
    assert PL.judged({"verdict": "approve", "artifacts": {a: "1"}, "fast_lane": True}) == {a: False}
    # outside the fast lane it names every picture of the sprint, also those it did not look at
    assert PL.judged({"verdict": "approve", "artifacts": {a: "1", b: "2"}}) == {}
    full = [f"{a}: {i}" for i in range(10)]
    assert PL.judged({"verdict": "changes_required", "artifacts": {a: "1", c: "2"}, "findings": full}) == {a: True}


def test_half_of_each_kind_without_the_verdict_and_counted_apart(w):
    for i in range(12):
        w.review(i, "approve")
    for i in range(12, 16):
        w.review(i, "changes_required", [f"docs/e/{i}.png: the button is cut off"])
    w.look()
    assert w.f.sent == [] and Q.testers(w.c.store, w.P)["labels"]["want"] == 0            # off: nothing
    set_live(w.P, "picture_labels", 8)
    w.look()
    assert len(w.f.sent) == PL.A_TURN
    for _ in range(4):
        w.look()
    assert len(w.f.sent) == 8 == len({x["id"] for x in w.f.sent})
    n = lambda x: int(x["rel"].split("/")[-1][:-4])                                       # noqa: E731
    assert sum(n(x) >= 12 for x in w.f.sent) == 4                                         # half and half
    assert all(set(x) == {"id", "task", "rel", "image"} for x in w.f.sent)                # nothing said about it
    assert base64.b64decode(w.f.sent[0]["image"]).startswith(PNG)
    # the owner sees a fault in one that passed, and none in one that was faulted
    bad = [x for x in w.f.sent if n(x) >= 12]
    good = [x for x in w.f.sent if n(x) < 12]
    says = {**{x["id"]: False for x in bad}, **{x["id"]: True for x in good}, good[0]["id"]: False, bad[0]["id"]: True}
    w.f.answers = [{"id": i, "good": g, "at": 5.0} for i, g in says.items()] + [{"id": "junk", "good": "yes", "at": 1}]
    w.look()
    assert len(w.f.taken) == 8
    st = PL.status(w.c.store, w.P)
    assert st["models"] == [{"model": "vm", "persona": "Eye", "passed": 4, "passed_wrong": 1, "faulted": 4,
                             "faulted_wrong": 1}]
    assert (st["want"], st["asked"], st["answered"]) == (8, 8, 8)
    w.look()
    assert len(w.f.sent) == 8


def test_a_picture_that_is_gone_makes_room_and_the_same_bytes_are_asked_once(w):
    w.review(1, "approve")
    w.review(1, "changes_required", ["docs/e/1.png: blurred"])                            # looked at again
    w.review(2, "approve")
    w.files[("r2", "docs/e/2.png")] = b"other bytes"
    set_live(w.P, "picture_labels", 1)
    w.look()
    w.look()
    assert [x["rel"] for x in w.f.sent] == ["docs/e/1.png"]
    set_live(w.P, "picture_labels", 5)
    w.look()
    w.look()
    assert [x["rel"] for x in w.f.sent] == ["docs/e/1.png"]
    assert PL.status(w.c.store, w.P)["asked"] == 1
    r = w.c.store.q("SELECT fault, state FROM picture_labels ORDER BY rel")
    assert [(x["fault"], x["state"]) for x in r] == [(1, "sent"), (0, "gone")]


def test_only_finished_sprints_whose_verdict_the_owner_never_saw(w):
    set_live(w.P, "picture_labels", 5)
    w.review(1, "approve")
    w.c.store.x("UPDATE tasks SET state='CHECKING'")
    w.look()
    assert w.f.sent == []
    w.c.store.x("UPDATE tasks SET state='COMPLETE'")
    w.look()
    assert len(w.f.sent) == 1
    w.review(2, "approve")
    w.c.store.event("game", "T1", "pictures_to_owner", detail={"pictures": 1})
    w.look()
    assert len(w.f.sent) == 1
