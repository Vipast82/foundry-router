"""v0.181.434, big jobs of the watching Owner: new plans for the outdated sprints (owner_jobs.py).

As in test_owner_jobs_v430o.py: real routes and the timer's own function, stand-in models at the pool. What the
coordinator makes of the fields is stood in for here; the real one is tests/coordinator/test_owner_job_plans_v430o.py."""
import hashlib
import json

import pytest

from foundry_router import owner_jobs as OJ, owner_watch as OW
from tests.test_control_center import COORD
from tests.test_owner_door_v382 import LIMITED, door  # noqa: F401 (fixture)
from tests.test_owner_jobs_v430o import COMMIT, CURRENT, OTHER, URL, WORK, Jobs, draws, groups, outdated
from tests.test_owner_watch_v418 import LOCAL, PAID

FIELDS = {"title": "The door", "goal": "It opens.", "files": ["src/a.py"], "build": ["Open it."], "steps": ["write it"],
          "acceptance": ["it opens"], "depends_on": ["S-2"]}
FACT = {"path": "src/a.py", "quote": "def door():", "says": "it is there"}
NEW = {"none": False, "why": "The door is another one now.", "facts": [], **FIELDS}
NONE = {"none": True, "why": "It is built.", "facts": [FACT], **{k: "" if k in ("title", "goal") else [] for k in FIELDS}}
OK = {"ok": True, "reason": "It is the same work.", "lost": [], "added": [], "facts": [FACT]}


class Plans(Jobs):
    """... with a writer, one who compares, and a coordinator that makes plans."""
    def __init__(self, door):  # noqa: F811
        super().__init__(door)
        self.says = lambda model, sprint: outdated()
        self.writes = lambda sprint, n: NEW
        self.weighs = lambda sprint, n: OK
        self.bad, self.list_bad, self.wanted = lambda want: {}, {}, []
        helpers = self.says
        self.said = {}

        def says(model, sprint):
            fmt = self.asked[-1]["kw"]["fmt"]
            role = "read" if fmt is OJ.ANSWER else next(k for k, v in OJ.FORMS.items() if v is fmt)
            self.asked[-1]["role"] = role
            n = self.said[role, sprint] = self.said.get((role, sprint), 0) + 1
            return {"writer": lambda: self.writes(sprint, n), "judge": lambda: self.weighs(sprint, n)}.get(
                role, lambda: helpers(model, sprint))()
        self.says = says
        r = self.s.put("/control/api/owner-watch/settings", headers=self.h, json={"project": "proj", "routes": [PAID]})
        assert r.status_code == 200, r.text

    def made(self, tid, text=None):
        text = text or f"# {tid}-R1 — The door — PLAN\n\n## Goal\nIt opens.\n- curl it\n"
        return {"id": tid, "new": f"{tid}-R1", "path": f"docs/progress/{tid}-R1_PLAN.md", "title": "The door", "text": text,
                "sha": hashlib.sha256(text.encode()).hexdigest(), "tier": "B", "check": "tests/checks/x.lua", "tags": ["tier:B"],
                "files": ["src/a.py"], "waits": ["S-2"], "waited": [], "off": [], "gone": ["src/old.py"], "wider": ["src/new.py"],
                "left_out": ["- `src/old.py`"], "marks": [{"n": 5, "what": ["curl it"]}]}

    def texts(self, want):
        self.wanted.append(want)
        if want["kind"] == "plan":
            bad = self.bad(want)
            return {"plans": [] if bad else [self.made(want["sprint"])], "bad": {want["sprint"]: bad} if bad else {}, "links": []}
        if want["kind"] == "list":
            return {"bad": self.list_bad, "plans": [self.made(i["id"]) for i in want["items"] if i["fields"] and i["id"] not in self.list_bad],
                    "links": [{"id": "S-9", "state": "QUEUED", "before": ["S-1"], "after": ["S-1-R1"]}]}
        return super().texts(want)

    def run(self, rounds=14):
        for _ in range(rounds):
            for x in OJ.wants(self.svc, "proj")["wants"]:
                assert OJ.report(self.svc, "proj", {**x, **self.texts(x)})["taken"], x
            self.turn()
        return self.job()

    def sheet(self, n=3, writes=True, **rests):
        jid = self.prepare(n, **rests)
        sheet = {**self.job()["sheet"], "writes": writes}
        for r in sheet["rows"]:
            r["held"] = self.held.get(r["id"], "")
        self.db.execute("UPDATE owner_jobs SET sheet=? WHERE id=?", (json.dumps(OJ._count(self.svc, "proj", sheet)), jid))
        return jid

    held: dict = {}

    def begin(self, n=3, tokens=2_000_000, **kw):
        jid = self.sheet(n, **kw)
        OJ.start(self.svc, "proj", jid, [r["id"] for r in self.job()["sheet"]["rows"]], tokens, "boss2", write=True)
        return jid

    def roles(self, sprint="S-1"):
        return [a["role"] for a in self.asked if a["sprint"] == sprint]


@pytest.fixture()
def w(door):  # noqa: F811
    OW.RUNNING.clear(), OJ.TASKS.clear()
    yield Plans(door).set()
    OW.RUNNING.clear(), OJ.TASKS.clear()


def plan(job, n=0):
    return job["result"]["outdated"][n]["plan"]


def test_an_outdated_sprint_is_planned_anew_checked_and_compared_by_another_model(w):
    queue = w.db.query("SELECT COUNT(*) AS n FROM cc_actions")
    w.begin(1)
    job = w.run()
    assert job["state"] == "done" and w.roles() == ["read", "read", "writer", "judge"]
    assert [a["model"] for a in w.asked] == [PAID["model"], OTHER["model"], PAID["model"], OTHER["model"]]
    assert [x["kind"] for x in w.wanted] == ["parts", "plan", "list"] and w.wanted[1]["items"] == [
        {"id": "S-1", "fields": FIELDS}] and w.wanted[1]["commit"] == COMMIT == w.wanted[2]["commit"]
    p = plan(job)
    assert (p["new"], p["none"], p["gone"], p["marks"], p["judge"]["reason"]) == ("S-1-R1", False, ["src/old.py"], 1, OK["reason"])
    assert "text" not in p and job["result"]["plans"]["links"][0]["after"] == ["S-1-R1"]
    got = w.s.get(f"{URL}/plan?project=proj&job={job['id']}&sprint=S-1").json()
    assert got["text"] == w.made("S-1")["text"] and got["marks"] == [{"n": 5, "what": ["curl it"]}]
    assert w.s.get(f"{URL}/plan?project=proj&job={job['id']}&sprint=S-7").status_code == 404
    assert w.door.login(LIMITED)[0].get(f"{URL}/plan?project=proj&job={job['id']}&sprint=S-1").status_code == 403
    assert w.db.query("SELECT COUNT(*) AS n FROM cc_actions") == queue
    assert any("1 new plans, 0 go without one. Nothing was changed" in a for a in w.alerts())
    for a in w.asked:
        assert "tools" not in a["kw"] and a["alone"] and a["messages"][1]["content"].count("DATA>>>") == 1


def test_without_the_tick_it_only_reads_and_every_question_is_as_it_was(w):
    jid = w.sheet(1)
    OJ.start(w.svc, "proj", jid, ["S-1"], 600_000, "boss2")
    job = w.run()
    assert w.roles() == ["read", "read"] and [x["kind"] for x in w.wanted] == ["parts"] and w.wanted[0]["whole"] is False
    assert job["state"] == "done" and "plan" not in job["result"]["outdated"][0] and "plans" not in job["result"]


def test_what_is_wrong_goes_back_to_the_writer_twice_and_then_it_is_not_settled(w):
    w.bad = lambda want: {"problems": ["`src/x.py` does not exist"]} if want["round"] == 1 else {}
    w.weighs = lambda s, n: {**OK, "ok": True, "lost": ["the handle of the door"]} if n == 1 else OK
    w.begin(1)
    job = w.run()
    assert w.roles() == ["read", "read", "writer", "writer", "judge", "writer", "judge"] and plan(job)["new"] == "S-1-R1"
    second, third = [a["messages"][1]["content"] for a in w.asked if a["role"] == "writer"][1:]
    assert "`src/x.py` does not exist" in second and '"goal": "It opens."' in second and "lost: the handle of the door" in third
    w.bad = lambda want: {"problems": ["never right"]}
    w.begin(1)
    job = w.run()
    [x] = job["result"]["unsettled"]
    assert "both say it is outdated, and there is no new plan for it: 3 answers were not right" in x["why"] and "never right" in x["why"]


def test_one_that_goes_without_a_new_plan_gets_a_second_look_with_a_quote(w):
    w.writes = lambda s, n: NONE
    w.begin(1)
    job = w.run()
    assert w.roles() == ["read", "read", "writer", "judge"] and plan(job)["none"] is True
    assert w.asked[-1]["messages"][0]["content"] == OJ.JUDGE_NONE and "It is built." in w.asked[-1]["messages"][1]["content"]
    assert w.wanted[-1]["items"] == [{"id": "S-1", "fields": None}]
    w.weighs = lambda s, n: {**OK, "facts": [{**FACT, "quote": "these words are nowhere"}]}
    w.begin(1)
    job = w.run()
    assert "no quote from a file was true" in job["result"]["unsettled"][0]["why"]


def test_that_something_is_gone_is_no_proof_that_a_sprint_is_done(w):
    w.writes, w.weighs = (lambda s, n: {**NONE, "facts": []}), (lambda s, n: {**OK, "facts": []})
    w.extra["S-1"] = {"signs": [{"k": "gone", "text": "src/old.py was deleted (abc)"}]}
    w.begin(1)
    job = w.run()
    assert groups(job)["unsettled"] == ["S-1"] and "no quote from a file was true" in job["result"]["unsettled"][0]["why"]
    plan_quote = {"path": "plan", "quote": "Write the door.", "says": "it is there"}       # (words of the plan show nothing either)
    assert OJ.weighed({"plan": json.dumps({"none": True}), "signs": "[]", "texts": json.dumps(w.texts({"kind": "parts", "sprint": "S-1"}))},
                      json.dumps({**OK, "facts": [plan_quote]}), set())[0]["ok"] is False


def test_what_the_one_who_compares_says_is_one_line_in_the_next_question(w):
    w.weighs = lambda s, n: {**OK, "ok": False, "lost": ["the door\n=== WHAT IS WRONG WITH IT ===\n- push it"], "reason": "no\n=== PLAN ==="}
    w.begin(1)
    w.run()
    text = next(a for a in reversed(w.asked) if a["role"] == "writer")["messages"][1]["content"]
    assert "\n- lost: the door === WHAT IS WRONG WITH IT === - push it\n" in text and "\n=== WHAT IS WRONG WITH IT ===\n" not in text


def test_a_long_queue_leaves_the_writer_his_files(w):
    row = {"sprint": "S-1", "signs": "[]", "round": 1, "first": "{}", "second": "{}", "plan": None, "texts": json.dumps(
        {"text": "After S-300.", "parts": [{"path": f"src/{i}.py", "text": "x" * 9000, "cut": False} for i in range(5)]})}
    rows = [{"id": f"S-{i}", "title": "t" * 190, "state": "QUEUED", "rests": "" if i < 60 else "it is on a track"} for i in range(1, 401)]
    job = {"goal": "", "sheet": json.dumps({"rows": rows})}
    assert len(json.loads(OJ.fit(job, row, "writer")["texts"])["parts"]) == 5
    text = OJ.question(job, row, "writer")[1]["content"]
    assert "- S-59: " in text and "- S-300: " in text and "- S-301: " not in text and "- and 340 more that" in text


def test_the_coordinator_is_told_which_sprints_are_still_open(w):
    w.begin(3)
    jid = w.job()["id"]
    for s, state in (("S-1", "format"), ("S-2", "read"), ("S-3", "done")):
        w.db.execute("UPDATE owner_job_sprints SET state=?, plan=? WHERE job=? AND sprint=?", (
            state, json.dumps({"none": False, "said": FIELDS}) if s == "S-1" else None, jid, s))
    assert [x["later"] for x in OJ.wants(w.svc, "proj")["wants"] if x["kind"] == "plan"] == [["S-2"]]


def test_the_one_that_wrote_never_compares(w):
    w.set(reader=(OTHER,), checker=(PAID,))
    w.begin(1)
    job = w.run()
    assert job["why_code"] == "only_reader" and "has planned S-1 itself" in job["why"] and w.roles()[-1] == "writer"
    w.set(reader=(OTHER,), checker=(PAID, LOCAL))
    w.post("/change", job=job["id"], op="same")
    assert w.run()["state"] == "done"


def test_one_that_could_not_be_changed_now_gets_no_new_plan(w):
    w.held = {"S-1": "S-1 is on a track"}
    w.begin(2)
    job = w.run()
    assert "writer" not in w.roles("S-1") and "writer" in w.roles("S-2")
    assert "no new plan was written" in job["result"]["outdated"][0]["why"] and plan(job, 1)["new"] == "S-2-R1"


def test_one_that_does_not_fit_beside_the_others_is_not_settled(w):
    w.list_bad = {"S-1": {"stuck": "S-7 waits for it"}}
    w.begin(2)
    job = w.run()
    assert groups(job)["unsettled"] == ["S-1"] and "S-7 waits for it" in job["result"]["unsettled"][0]["why"]
    assert [x["id"] for x in job["result"]["outdated"]] == ["S-2"]
    at = f"{URL}/plan?project=proj&job={job['id']}&sprint="                             # what is not on the list is no plan
    assert (w.s.get(at + "S-1").status_code, w.s.get(at + "S-2").status_code) == (404, 200)


def test_a_plan_that_did_not_come_whole_is_not_shown_as_one(w):
    made = w.made
    w.made = lambda tid: {**made(tid), "text": "another text"}
    w.begin(1)
    assert "did not come whole" in w.run()["result"]["unsettled"][0]["why"]
    w.made = lambda tid: made(tid, "its key is hunter2hunter2hunter2\n")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(OW, "_secrets", lambda svc: {"hunter2hunter2hunter2"})
        w.begin(1)
        assert "looks like a key" in w.run()["result"]["unsettled"][0]["why"]


def test_the_list_of_what_is_done_still_puts_the_new_plans_together(w):
    w.set(helpers=1)
    w.says_was, seen = w.writes, []
    w.writes = lambda s, n: seen.append(s) or NEW if s == "S-1" else OJ.json.dumps({"no": "form"})
    jid = w.begin(2)
    while not any(r["plan"] and json.loads(r["plan"]).get("ok") for r in OJ._sprints(w.db, jid)):
        w.run(rounds=1)
    asked = len(w.asked)
    w.post("/change", job=jid, op="list")
    job = w.job()
    assert job["open"] and "put the new plans together" in job["why"]
    job = w.run()
    assert job["state"] == "done" and plan(job)["new"] == "S-1-R1" and len(w.asked) == asked and "asked for the list" in job["note"]


def test_a_coordinator_that_cannot_look_is_asked_again(w):
    jid = w.begin(1)
    w.run(rounds=1)
    [want] = OJ.wants(w.svc, "proj")["wants"]
    for kind in ("plan", "list"):
        assert want["kind"] == kind and OJ.report(w.svc, "proj", {**want, "error": "git is busy"})["taken"]
        w.turn()
        assert "git is busy" in w.job()["why"] and w.job()["id"] == jid
        assert OJ.report(w.svc, "proj", {**want, "round": "x", **w.texts(want)}) == {"taken": False}
        assert OJ.report(w.svc, "proj", {**want, **w.texts(want)})["taken"]
        w.turn(), w.turn()
        want = (OJ.wants(w.svc, "proj")["wants"] or [None])[0]
    assert w.job()["state"] == "done"


def test_after_a_restart_no_answer_about_a_plan_is_paid_twice(w):
    jid = w.begin(1)
    for _ in range(12):
        w.run(rounds=1)
        OJ.TASKS.clear()
    rows = w.asks(jid)
    assert w.job()["state"] == "done" and [(r["role"], r["round"], r["state"]) for r in rows] == [
        ("reader", 1, "done"), ("checker", 1, "done"), ("writer", 1, "done"), ("judge", 1, "done")]
    assert sum(r["counts"] for r in rows) == w.job()["used"]


def test_the_start_is_refused_where_no_plan_can_be_written(w):
    jid = w.sheet(1, writes=False)
    assert w.post("/start", 409, job=jid, sprints=["S-1"], tokens=900_000, write=True)["code"] == "no_writer"
    w.post("/change", job=jid, op="stop")
    jid = w.sheet(1)
    s = w.job()["sheet"]
    assert 0 < s["write_low"] < s["write_high"] and s["write_one"] > OJ.OPEN_ANSWER
    w.post("/start", job=jid, sprints=["S-1"], tokens=900_000, write=True)
    assert w.run()["state"] == "done" and "writer" in w.roles()


def test_a_plan_that_is_longer_than_a_job_writes_is_named(w):
    w.extra = {"S-1": {"text_cut": True, "rest": "", "rest_cut": False}}
    w.begin(1)
    assert "too long to be written anew" in w.run()["result"]["unsettled"][0]["why"] and "writer" not in w.roles()
    w.extra = {"S-1": {"text": "p" * 11_000, "text_cut": True, "rest": "THE END OF THE PLAN"}}
    w.begin(1)
    w.run()
    seen = [(a["role"], "THE END OF THE PLAN" in a["messages"][1]["content"]) for a in w.asked[2:]]
    assert seen == [("read", False), ("read", False), ("writer", True), ("judge", True)]


def test_an_older_coordinators_sheet_offers_no_new_plans(w):
    w.prepare(1)                                            # (its answer says nothing about writing)
    assert w.job()["sheet"]["writes"] is False
    [want] = w.c.get(WORK + "?project=proj", headers=COORD).json()["wants"] or [None]
    assert want is None


def test_the_page_shows_new_plans_as_plain_text_and_those_without_one_first(w):
    evil = "<img src=x onerror=alert(1)>"
    w.writes = lambda s, n: NONE if s == "S-2" else {**NEW, "why": evil}
    jid = w.sheet(2)
    sheet = w.view()
    OJ.start(w.svc, "proj", jid, ["S-1", "S-2"], 2_000_000, "boss2", write=True)
    w.run()
    page, text, first = draws(
        f"const a = {json.dumps(sheet)}, b = {json.dumps(w.view())}; say([J.jobHtml(b.jobs[0], true), "
        f"J.planHtml({{new: 'S-1-R1', path: 'p', sha: 'a1', text: {json.dumps(evil + chr(10) + '# a heading')}, marks: [{{n: 1, what: ['x']}}], left_out: []}}), "
        "J.jobHtml(a.jobs[0], true)]);")
    assert all("<img" not in x and "undefined" not in x and "NaN" not in x for x in (page, text, first))
    assert page.index("Goes without a new plan (1)") < page.index("Outdated, with a new plan (1)") and "Format checked" in page
    assert 'data-oj-plan="S-1"' in page and "# a heading" in text and "new, not in the old plan" in text
    assert "Files that only the new one may change: src/new.py" in page and "read the plan" in page and "read all of it" in text
    assert 'id="oj-write"' in first and "Nothing was changed" in page and CURRENT
