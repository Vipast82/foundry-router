"""[automation] split_sprints_above: a sprint planned above the limit is split before its first session.
The parts run first, the sprint itself keeps its whole plan and runs last."""
import json
import shutil
from pathlib import Path

import pytest

from foundry_coordinator import quality as Q
from foundry_coordinator import sizing as SZ
from foundry_coordinator import states as S
from foundry_coordinator.profile import Profile
from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
from tests.coordinator.helpers import (FakeFoundry, coordinator, git, make_repo, review_json, run_until, write_ok,
                                       write_profile)

ROOT = Path(__file__).resolve().parents[2]


def part(title="The shop's prices", files=("src/a.txt",), lines=600, **kw):
    return {"title": title, "goal": "Prices exist.", "files": list(files), "build": "Write the price list.",
            "acceptance": ["a price is a whole number"], "steps": ["write src/a.txt"], "lines": lines, **kw}


def answer(lines=1800, parts=None, rest="The shop panel.", rest_lines=500):
    parts = [part(), part("The shop's service", lines=700)] if parts is None else parts
    return json.dumps({"lines": lines, "why": "two services and a panel", "parts": parts, "rest": rest,
                       "rest_lines": rest_lines})


class Repo:
    """What sizing asks of a game's adapter, on the generic one: its plans are rows of tasks.json."""
    def __init__(self, P):
        self.P = P
        P.adapter.plan_text = lambda tid: next(x for x in self.rows() if x["id"] == tid)["spec"]
        P.adapter.split_plans = self.split_plans
        P.adapter.check_split = lambda *a: ""

    def rows(self):
        return json.loads((Path(self.P.profile.workspace) / "tasks.json").read_text(encoding="utf-8"))

    def split_plans(self, tid, ids, size):
        rows = [x for x in self.rows() if x["id"] not in ids]
        new = [{"id": i, "title": p["title"], "spec": p["build"], "scope": p["files"], "plan": "tasks.json"}
               for i, p in zip(ids, size["parts"])]
        return {"tasks.json": json.dumps(rows + new, indent=1)}


def world(tmp_path, replies, setting="split_sprints_above = 1000", tier="A", spec="Write src/a.txt.", clock=None):
    root, _ = make_repo(tmp_path, "game", [
        {"id": "T0", "title": "Base", "spec": "x", "scope": ["src/**"]},
        {"id": "T1", "title": "The shop", "spec": spec, "scope": ["src/**"], "plan": "tasks.json", "tier": tier},
        {"id": "T2", "title": "After", "spec": "x", "scope": ["src/**"]}])
    pf = write_profile(tmp_path, "game", root, extra=f"[automation]\n{setting}\n")
    pf.write_text(pf.read_text().replace("[closeout]", '[closeout]\nmode = "session"\ntemplate = false'))
    asked = []

    def reply(packet):
        if packet.startswith("{"):
            asked.append(json.loads(packet))
            a = replies[min(len(asked), len(replies)) - 1]
            if isinstance(a, Exception):
                raise a
            return a
        return review_json(packet)
    f, ran = FakeFoundry(reply), []

    def script(ctx):
        ran.append(ctx["prompt"])
        return write_ok("src/a.txt", f"OK {ctx['task_id']}")(ctx)
    c = coordinator(tmp_path, [pf], {"game": script}, {"game": f}, clock=clock)
    P = c.projects["game"]
    Repo(P)
    return c, P, f, asked, ran


def state(c, tid="T1"):
    return (c.store.task("game", tid) or {}).get("state")


def size(c, tid="T1"):
    return c.store.task("game", tid)["data"].get("size") or {}


def kinds(c, kind):
    return [json.loads(e["detail"] or "{}") for e in c.store.q(
        "SELECT detail FROM events WHERE kind=? ORDER BY rowid", (kind,))]


def deps(c, tid):
    return c.store.queue_entry("game", tid)["deps"]


def test_a_big_sprint_is_split_and_the_sprint_itself_runs_last_and_whole(tmp_path):
    c, P, f, asked, ran = world(tmp_path, [answer()])
    c.approve("game", "T1", [], "victor")
    c.approve("game", "T2", ["T1"], "victor")
    assert run_until(c, lambda: size(c).get("state") == "split")
    assert not ran                                            # before any session
    assert [r["task_id"] for r in c.store.queue("game")] == ["T1-P1", "T1-P2", "T1", "T2"]
    assert deps(c, "T1-P1") == [] and deps(c, "T1-P2") == ["T1-P1"]
    assert deps(c, "T1") == ["T1-P1", "T1-P2"] and deps(c, "T2") == ["T1"]
    ws = P.profile.workspace
    assert git(ws, "log", "-1", "--format=%s") == "T1: split into T1-P1, T1-P2 and the rest"
    assert git(ws, "status", "--porcelain") == ""
    assert c.store.queue_entry("game", "T1-P1")["approved_by"] == "victor"
    [e] = kinds(c, "sprint_split")
    assert "1800" in e["text"] and "T1-P1, T1-P2 run before it" in e["text"]
    order = []

    def done():
        order.extend(i for i in ("T1-P1", "T1-P2", "T1") if state(c, i) == S.COMPLETE and i not in order)
        return state(c) == S.COMPLETE
    assert run_until(c, done, limit=120)
    assert order == ["T1-P1", "T1-P2", "T1"]
    assert len(asked) == 1                                    # asked once; the parts are not sized again
    assert P.adapter.describe("T1").scope == ["src/**"]       # its own plan is whole
    m = Q.big_sprints(c.store, P, ["T1", "T1-P1", "T1-P2"])
    assert m["of"] == 1 and m["value"] == len(c.store.q("SELECT 1 FROM sessions WHERE task_id LIKE 'T1%'"))
    assert m["parts"] == [{"label": "split first", "n": m["value"]}]


def test_a_small_sprint_and_one_that_cannot_be_cut_start_as_they_are(tmp_path):
    for n, (a, want) in enumerate([(answer(400, []), "small"), (answer(3000, []), "whole")]):
        (tmp_path / str(n)).mkdir()
        c, P, f, asked, ran = world(tmp_path / str(n), [a])
        c.approve("game", "T1", [], "victor")
        assert run_until(c, lambda: state(c) == S.COMPLETE)
        assert size(c)["state"] == want and len(c.store.queue("game")) == 1 and len(asked) == 1


def test_off_nothing_is_asked_or_kept(tmp_path):
    c, P, f, asked, ran = world(tmp_path, [answer()], "split_sprints_above = 0")
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert not asked and not size(c)


@pytest.mark.parametrize("kw", [{"tier": "C"}, {"spec": "Write src/a.txt.\nSplit: no, one engine\n"}])
def test_a_picture_sprint_and_a_plan_that_says_no_are_not_sized(tmp_path, kw):
    c, P, f, asked, ran = world(tmp_path, [answer()], **kw)
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert not asked and len(c.store.queue("game")) == 1


def test_a_bad_answer_is_asked_again_with_the_reasons_then_the_sprint_runs_whole(tmp_path):
    now = [1000.0]
    c, P, f, asked, ran = world(tmp_path, [answer(parts=[part(files=["other/x.txt"])]), "no json", RuntimeError("away")],
                                clock=lambda: now[0])
    c.approve("game", "T1", [], "victor")

    def step():
        now[0] += SZ.RETRY_S + 1
        return size(c).get("state") == "whole"
    assert run_until(c, step)
    assert len(asked) == SZ.TRIES
    assert "does not list: other/x.txt" in asked[1]["your_last_answer_could_not_be_used"][0]
    assert "one piece" in kinds(c, "sprint_not_split")[0]["text"]
    assert run_until(c, lambda: state(c) == S.COMPLETE)
    assert {b["session_id"] for b in f.binds if b["session_id"].startswith("size-")} <= {s for s, _ in f.ended}


@pytest.mark.parametrize("why,change", [
    ("does not list", {"files": ["../../etc/x"]}), ("does not list", {"files": ["src/../verify.py"]}),
    ("has no acceptance", {"acceptance": [" "]}), ("still above", {"lines": 1001}), ("still above", {"lines": "?"}),
    ("has no files", {"files": []}), ("has no acceptance", {"acceptance": "a price is whole"}),
    ("acceptance lines of part", {"acceptance": ["x" * 290] * 12}), ("has no files", {"files": True}), ("still above", {"lines": float("inf")})])
def test_what_makes_a_part_unusable(why, change):
    ans, bad = SZ.read(json.loads(answer(parts=[{**part(), **change}])), ["src/**"], 1000)
    assert any(why in b for b in bad), bad


def test_the_rest_must_be_said_and_small():
    assert SZ.read(json.loads(answer(rest=" ")), ["src/**"], 1000)[1]
    assert SZ.read(json.loads(answer(rest_lines=1500)), ["src/**"], 1000)[1]
    assert SZ.read(json.loads(answer()), ["src/**"], 1000)[1] == []
    assert SZ.read({}, ["src/**"], 1000)[1]


def test_on_a_track_the_parts_run_on_it_before_the_sprint(tmp_path):
    c, P, f, asked, ran = world(tmp_path, [answer()])
    c.store.add_track("game", "ux", "ui", P.profile.workspace, "track/ux", git(P.profile.workspace, "rev-parse", "HEAD"),
                      [], ["T0", "T1", "T2"], "victor", state="stopped")
    c.store.approve("game", "T1", [], "victor", track="ux")
    c.store.merge_data("game", "T1", deps_dropped=["OLD-1"], size={
        "state": "split_next", "lines": 1800, "limit": 1000, "why": "", "parts": json.loads(answer())["parts"],
        "rest": "r", "rest_lines": 1, "plan": SZ._hash(P.adapter.plan_text("T1"))})
    c.store.x("UPDATE tasks SET state='READY' WHERE task_id='T1'")
    assert SZ.split(c, P, c.store.task("game", "T1")) and state(c) == S.QUEUED
    assert c.store.track("game", "ux")["sprints"] == ["T0", "T1-P1", "T1-P2", "T1", "T2"]
    assert c.store.task_track("game", "T1-P2") == "ux"
    assert c.store.task("game", "T1-P1")["data"]["deps_dropped"] == ["OLD-1"]


def test_a_stop_in_the_middle_is_finished_and_foreign_changes_are_left_alone(tmp_path):
    c, P, f, asked, ran = world(tmp_path, [answer()])
    c.approve("game", "T1", [], "victor")
    st = {"state": "split_next", "lines": 1800, "limit": 1000, "why": "", "parts": json.loads(answer())["parts"],
          "rest": "r", "rest_lines": 1, "plan": SZ._hash(P.adapter.plan_text("T1"))}
    c.store.merge_data("game", "T1", size=st)
    ids = ["T1-P1", "T1-P2"]
    assert SZ._commit(c, P, c.store.task("game", "T1"), st, ids) == ""      # committed, then stopped
    c.store.x("UPDATE tasks SET state='READY'")
    assert SZ.split(c, P, c.store.task("game", "T1")) and len(c.store.queue("game")) == 3

    (tmp_path / "b").mkdir()
    c, P, f, asked, ran = world(tmp_path / "b", [answer()])
    c.approve("game", "T1", [], "victor")
    c.store.merge_data("game", "T1", size=st)
    file = Path(P.profile.workspace) / "tasks.json"
    file.write_text(file.read_text() + "\n")
    before = file.read_bytes()
    assert SZ.split(c, P, c.store.task("game", "T1")) and not c.store.holds("game", "T1")
    assert file.read_bytes() == before and size(c)["state"] == "whole" and len(c.store.queue("game")) == 1


def test_a_refused_commit_leaves_no_files(tmp_path, monkeypatch):
    c, P, f, asked, ran = world(tmp_path, [answer()])
    c.approve("game", "T1", [], "victor")
    c.store.merge_data("game", "T1", size={"state": "split_next", "lines": 1800, "limit": 1000, "why": "",
                                           "parts": json.loads(answer())["parts"], "rest": "r", "rest_lines": 1, "plan": SZ._hash(P.adapter.plan_text("T1"))})
    old = P.adapter.split_plans
    P.adapter.split_plans = lambda *a: {**old(*a), "docs/T1-P1.md": "x"}
    monkeypatch.setattr("foundry_coordinator.bookkeeping.commit", lambda *a, **k: ("", "hook says no"))
    assert SZ.split(c, P, c.store.task("game", "T1")) and state(c) != S.IMPLEMENTING
    assert git(P.profile.workspace, "status", "--porcelain") == ""
    assert "hook says no" in size(c)["why"]


def ready(tmp_path, automation=None, **kw):
    """A sprint whose answer is in: it is split with its next start."""
    c, P, f, asked, ran = world(tmp_path, [answer()], *([automation] if automation else []), **kw)
    c.approve("game", "T1", [], "victor")
    c.store.merge_data("game", "T1", size={"state": "split_next", "lines": 1800, "limit": 1000, "why": "",
                                           "parts": json.loads(answer())["parts"], "rest": "r", "rest_lines": 1,
                                           "plan": SZ._hash(P.adapter.plan_text("T1"))})
    c.store.x("UPDATE tasks SET state='READY'")
    return c, P


def test_a_plan_that_changed_since_is_sized_again(tmp_path):
    c, P = ready(tmp_path)
    c.store.merge_data("game", "T1", size={**size(c), "plan": "another"})
    assert SZ.split(c, P, c.store.task("game", "T1"))
    assert size(c) == {} and len(c.store.queue("game")) == 1 and state(c) == S.READY


@pytest.mark.parametrize("ran", [{"attempt": 1}, {"run_id": "r"}, {"started_ts": 1.0}])
def test_a_sprint_with_work_in_it_is_never_split(tmp_path, ran):
    c, P = ready(tmp_path)
    c.store.update_task("game", "T1", **ran)
    assert SZ.split(c, P, c.store.task("game", "T1"))
    assert size(c)["state"] == "whole" and len(c.store.queue("game")) == 1


def test_a_cancelled_part_blocks_the_sprint_and_a_cancelled_sprint_names_its_parts(tmp_path):
    c, P = ready(tmp_path)
    assert SZ.split(c, P, c.store.task("game", "T1")) and state(c) == S.QUEUED
    c.cancel("game", "T1-P2", "no")
    c._queued(P, c.store.task("game", "T1"))
    assert state(c) == S.BLOCKED and "T1-P2 is CANCELLED" in c.store.task("game", "T1")["blocker"]
    c.cancel("game", "T1", "no")
    [n] = [e for e in kinds(c, "operator_notice") if e.get("kind") == "split_parts_left"]
    assert n["parts"] == ["T1-P1"]


def test_no_later_sprint_takes_the_checkout_before_the_parts(tmp_path):
    c, P, f, asked, ran = world(tmp_path, [answer(), answer(100, [])])
    c.approve("game", "T1", [], "victor")
    c.approve("game", "T2", [], "victor")
    assert run_until(c, lambda: bool(ran))
    first = next(i for i in ("T1", "T1-P1", "T1-P2", "T2") if (c.store.task("game", i) or {}).get("sessions"))
    assert first == "T1-P1"


def test_a_failure_in_the_middle_leaves_nothing_and_frees_the_checkout(tmp_path):
    c, P = ready(tmp_path)
    old, real, n = P.adapter.split_plans, P.ws.write, []
    P.adapter.split_plans = lambda *a: {**old(*a), "docs/T1-P1.md": "x"}

    def write(rel, data):
        n.append(rel)
        if len(n) == 2:
            raise PermissionError("in use")
        return real(rel, data)
    P.ws.write = write
    assert SZ.split(c, P, c.store.task("game", "T1"))
    assert "in use" in size(c)["why"] and not c.store.holds("game", "T1")
    assert git(P.profile.workspace, "status", "--porcelain") == ""


def test_off_a_plan_that_cannot_be_read_is_the_starts_to_say(tmp_path):
    from foundry_coordinator.adapters.project import AdapterError
    for n, top in enumerate((0, 1000)):
        (tmp_path / str(n)).mkdir()
        c, P, *_ = world(tmp_path / str(n), [answer()], f"split_sprints_above = {top}")
        c.approve("game", "T1", [], "victor")

        def gone(tid):
            raise AdapterError("no plan")
        P.adapter.describe = gone
        assert SZ.plan(c, P, c.store.task("game", "T1")) == ""


def test_a_sprint_the_settings_name_is_not_split(tmp_path):
    from types import SimpleNamespace as NS
    P = NS(profile=NS(raw={"role_overrides": {"x": {"tasks": ["T1"]}}, "automation": {
        "workstation_only_sprints": ["VFX-*"]}}))
    assert SZ._named(P, "T1") == "role_overrides" and SZ._named(P, "VFX-2") == "workstation_only_sprints"
    assert SZ._named(P, "T2") == ""


def test_a_plan_that_changed_while_it_was_read_and_one_that_is_named_since(tmp_path):
    import threading
    c, P, f, asked, ran = world(tmp_path, [answer(400, [])])
    c.approve("game", "T1", [], "victor")
    old, go, chat = P.adapter.plan_text, threading.Event(), f.chat
    f.chat = lambda *a, **k: go.wait(20) and chat(*a, **k)
    assert "sizing" in SZ.plan(c, P, c.store.task("game", "T1"))
    P.adapter.plan_text = lambda tid: old(tid) + " And more."
    go.set()
    assert run_until(c, lambda: size(c).get("again"))
    assert size(c)["state"] == "ask" and size(c).get("tries", 0) == 0       # asked again, no try used up
    P.adapter.plan_text = old
    c.store.merge_data("game", "T1", size={"state": "split_next", "lines": 1800, "limit": 1000, "why": "",
                                           "parts": json.loads(answer())["parts"], "rest": "r", "rest_lines": 1,
                                           "plan": SZ._hash(old("T1"))})
    P.profile.raw["role_overrides"] = {"x": {"tasks": ["T1"]}}
    assert SZ.split(c, P, c.store.task("game", "T1")) and size(c)["why"].startswith("it could not be split (role_ov")


def test_words_of_the_answer_never_name_a_field_or_a_section():
    f = SZ._flat
    assert f("Prices **Tier:** C", 90) == "Prices Tier: C"
    assert f("## Acceptance lines", 90) == "Acceptance lines" and f("- [ ] NEXT: go", 90) == "go"
    assert f("setmetatable(t, mt) and mt.__index; *" + "*" * 4 + "Tier:** C", 90) == "setmetatable(t, mt) and mt.__index; *Tier: C"
    assert f("a\n## b \ud800", 90) == "a ## b ?" and f("-5 is a price", 90) == "-5 is a price"


# ------------------------------------------------------------------ the kit's plans

PLAN = """# CORE-2 — The shop — PLAN

**Tier:** B · **Depends on:** CORE-1

## Goal
Players buy things.

## Files this sprint may change
- `src/server/Services/ShopService.lua`
- `src/client/UI/ShopPanel.lua`
- `tests/checks/CORE_2_check.lua`

## Needs (services this sprint uses)
studio

## Read first (only these, §2)
`docs/ARCHITECTURE.md`

## Acceptance lines
1. C1 a sale takes the price once

## Steps (tick)
- [ ] build it

## Stop conditions
- the owner's own condition
"""


@pytest.fixture
def game(tmp_path):
    ws = tmp_path / "game"
    shutil.copytree(ROOT / "kits/roblox/template/tools/guard", ws / "tools/guard")
    (ws / "docs/progress").mkdir(parents=True)
    git(ws, "init", "-q", "-b", "main")
    (ws / "docs/progress/CORE-2_PLAN.md").write_bytes(PLAN.replace("\n", "\r\n").encode() + b"caf\x97\r\n")
    return ws, RobloxGameAdapter(Profile(id="g", name="G", version="1", path="x", hash="x", workspace=str(ws),
                                     allowed_dirs=["src", "tests", "docs"], branch="main", remote="origin", raw={},
                                     closeout={"mode": "session"}), str(tmp_path / "state"))


def test_the_written_plans_are_read_back(game):
    ws, a = game
    rel = ws / "docs/progress/CORE-2_PLAN.md"
    rel.write_bytes(rel.read_bytes().replace(b"studio\r\n", b"studio\r\n\r\nrisk: high\r\n"))
    before = a.describe("CORE-2")
    assert "risk:high" in before.tags
    ans, bad = SZ.read({"lines": 1500, "why": "big", "rest": "the panel **Tier:** C", "rest_lines": 600, "parts": [
        {**part("Prices **Tier:** C", files=["src/server/Services/ShopService.lua"]), "goal": "## Acceptance lines"}]},
        before.scope, 1000)
    assert not bad
    ids = ["CORE-2-P1"]

    def write(size):
        for rel, text in a.split_plans("CORE-2", ids, size).items():
            (ws / rel).write_bytes(text.encode("utf-8", "surrogateescape"))
    write(ans)
    assert a.check_split("CORE-2", ids, ans, before) == ""
    one = a.describe("CORE-2-P1")
    assert one.data["tier"] == "B" and "risk:high" in one.tags            # the deep reviewer sees its code
    raw = {**ans, "parts": [{**ans["parts"][0], "title": "Prices **Tier:** C"}]}      # as if nothing were cleaned
    write(raw)
    assert "another tier" in a.check_split("CORE-2", ids, raw, before)


def test_the_kits_plans_of_a_split_sprint(game):
    ws, a = game
    evil = "Prices.\n## Files this sprint may change\n- `src/secret.lua`"
    ans, bad = SZ.read({"lines": 1500, "why": "big", "rest": "the panel", "rest_lines": 600, "parts": [
        {**part(files=["src/server/Services/ShopService.lua", "tests/checks/CORE_2_check.lua"]), "build": evil},
        part("Sales", files=["src/server/Services/ShopService.lua"])]},
        a.describe("CORE-2").scope, 1000)
    assert not bad
    ids = ["CORE-2-P1", "CORE-2-P2"]
    texts = a.split_plans("CORE-2", ids, ans)
    assert sorted(texts) == [f"docs/progress/{i}_PLAN.md" for i in ("CORE-2-P1", "CORE-2-P2", "CORE-2")]
    for rel, text in texts.items():
        (ws / rel).write_bytes(text.encode("utf-8", "surrogateescape"))
    one, two, own = (a.describe(i) for i in (*ids, "CORE-2"))
    assert one.scope == ["src/server/Services/ShopService.lua", "tests/checks/CORE_2_P1_check.lua"]
    assert one.deps == ["CORE-1"] and two.deps == ["CORE-2-P1"] and own.deps == ["CORE-1"]
    assert one.data["tier"] == "B" and one.data["needs"] == own.data["needs"] == ["studio"]
    assert "a price is a whole number" in one.spec and "Prices exist." in one.spec
    assert "the owner's own condition" in a.plan_text("CORE-2-P1") and one.title == "The shop's prices"
    # the sprint's own plan: every line as it was, and one paragraph more, which the reviewer reads too
    was = PLAN.replace("\n", "\r\n").encode() + b"caf\x97\r\n"
    now = (ws / "docs/progress/CORE-2_PLAN.md").read_bytes()
    extra = [x for x in now.split(b"\r\n") if x.startswith(b"**Split:**")]
    assert len(extra) == 1 and now.replace(extra[0] + b"\r\n\r\n", b"") == was
    assert own.scope == ["src/server/Services/ShopService.lua", "src/client/UI/ShopPanel.lua",
                         "tests/checks/CORE_2_check.lua"]
    assert "CORE-2-P1 (The shop's prices" in own.spec and "the panel" in own.spec
    assert a.split_plans("CORE-2", ids, ans)["docs/progress/CORE-2_PLAN.md"].encode(
        "utf-8", "surrogateescape") == now            # written once
