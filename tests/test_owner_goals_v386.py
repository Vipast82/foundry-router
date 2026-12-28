"""v0.181.386, the owner's standing goals (owner_goals.py) and the timed check.

Through the door's own address, the page's own routes and the function the router's timer calls.
Sprints come in as the coordinator sends them (the telemetry route)."""
import pytest

from foundry_router import owner_door as OD
from foundry_router import owner_goals as OG
from foundry_router.chat_engine import ChatError
from tests.test_control_center import COORD, ingest, task_obs
from tests.test_owner_door_v382 import BOSS, OPERATOR, Door, door  # noqa: F401 (fixture)

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]


def sprint(door, tid, state):
    ingest(door.c, task_obs(state=state, task_id=tid, run_id=f"{tid}-a1", session=f"ses_{tid}"),
           headers=COORD)


def goals_on(door, **more):
    return door.on(goals=True, **more)


def add(door, **a):
    r = door.yes(door.call("owner_goal_add", **a))               # confirmed on the page
    assert r["ok"], r
    return r["result"]


# ------------------------------------------------------------------ it ships switched off

def test_it_ships_off_and_then_nothing_is_offered_checked_or_listed(door):
    assert door.svc.config_store.config.owner_tools.goals is False
    door.on()                                                    # the door, not the goals
    assert not set(OD.GOAL_TOOLS) & set(door.tools())
    for name, args in (("owner_goals", {}), ("owner_goal_add", {"text": "x", "done_when": "by_hand"}),
                       ("owner_goal_close", {"id": 1})):
        out = door.call(name, **args)
        assert not out.get("ok") and "switched off" in str(out), out
    assert door.eng.db.query("SELECT * FROM owner_goals") == []
    assert door.eng.db.query("SELECT * FROM chat_confirms") == []        # not even a card
    assert OG.tick(door.svc) == {"skipped": "off"}
    assert "goals" not in door.call("owner_brief")["result"]
    s, h = door.login()
    v = s.get("/control/api/chat/owner").json()["goals"]
    assert v["on"] is False and v["goals"] == [] and v["projects"] == []
    r = s.post("/control/api/chat/owner/goals", headers=h, json={"text": "x", "done_when": "by_hand"})
    assert r.status_code == 409 and r.json()["code"] == "goals_off"
    assert s.post("/control/api/chat/owner/goals/1/close", headers=h, json={}).status_code == 409


def test_the_tools_are_offered_only_while_goals_are_on(door):
    goals_on(door)
    tools = door.tools()
    assert set(OD.GOAL_TOOLS) <= set(tools)
    assert tools["owner_goals"]["description"].startswith("[read]")
    assert tools["owner_goal_add"]["description"].startswith("[memory: changes something, waits for the owner's OK")
    assert tools["owner_goal_add"]["inputSchema"]["properties"]["sprints"]["maxItems"] == OG.SPRINTS_MAX
    door.on(goals=False)
    assert not set(OD.GOAL_TOOLS) & set(door.tools())
    # the chat on the router's page never has them
    assert not set(OD.GOAL_TOOLS) - door.eng.door_only


def test_adding_a_goal_is_a_change_and_waits_for_a_card(door):
    door.on(goals=True)
    sprint(door, "T-1", "IMPLEMENTING")
    out = door.call("owner_goal_add", text="Ship the shop", done_when="sprints_complete",
                    project="proj", sprints=["T-1"])
    assert out.get("waiting") or out.get("card"), out
    assert door.eng.db.query("SELECT * FROM owner_goals") == []
    card = out["card"]
    s, h = door.login()
    [c] = [c for c in s.get("/control/api/chat/owner").json()["cards"] if c["confirm_id"] == card]
    assert "standing goal: Ship the shop (done when: sprints_complete, proj: T-1)" in str(c["calls"])
    r = s.post(f"/control/api/chat/owner/cards/{card}", headers=h, json={"decision": "confirm"})
    assert r.status_code == 200 and r.json()["status"] == "confirmed", r.text
    [g] = OG.goals(door.eng.db)
    # a confirmed change runs under the sign-in that said yes, as the owner's memory does
    assert g["text"] == "Ship the shop" and g["state"] == "open" and g["by"] == "boss2"
    # a close that cannot be done makes no card: a goal that is not there, one closed already
    cards = len(door.eng.db.query("SELECT * FROM chat_confirms"))
    out = door.call("owner_goal_close", id=999)
    assert not out.get("ok") and "no goal 999" in str(out) and not out.get("card")
    OG.close(door.eng.db, g["id"], "", "boss2", 9.0)
    out = door.call("owner_goal_close", id=g["id"])
    assert not out.get("ok") and "closed already" in str(out) and not out.get("card")
    assert len(door.eng.db.query("SELECT * FROM chat_confirms")) == cards
    s2, h2 = door.login()
    r = s2.post("/control/api/chat/owner/goals/99999999999999999999/close", headers=h2, json={})
    assert r.status_code == 404, r.text


# ------------------------------------------------------------------ what a goal may be

def test_what_is_refused_and_why(door):
    goals_on(door)
    sprint(door, "T-1", "IMPLEMENTING")
    bad = [
        ({"text": "", "done_when": "by_hand"}, "no text"),
        ({"text": "x" * 301, "done_when": "by_hand"}, "over 300 characters"),       # the engine's own limit
        ({"text": "x", "done_when": "when it feels done"}, "done_when"),
        ({"text": "x", "done_when": "queue_empty"}, "needs the project"),
        ({"text": "x", "done_when": "queue_empty", "project": "nope"}, "knows no project 'nope': proj"),
        ({"text": "x", "done_when": "queue_empty", "project": "proj", "sprints": ["T-1"]}, "every sprint"),
        ({"text": "x", "done_when": "sprints_complete", "project": "proj"}, "needs the sprint ids"),
        ({"text": "x", "done_when": "sprints_complete", "project": "proj", "sprints": ["a b"]},
         "not a sprint id"),
        ({"text": "x", "done_when": "sprints_complete", "project": "proj",
          "sprints": [f"S-{i}" for i in range(41)]}, "more than 40 items"),
        ({"text": "x", "done_when": "by_hand", "sprints": ["T-1"]}, "names no sprints"),
    ]
    for args, said in bad:
        out = door.call("owner_goal_add", **args)
        assert not out.get("ok") and said in str(out), (args, out)
    assert door.eng.db.query("SELECT * FROM owner_goals") == []
    g = add(door, text="  Ship   the shop ", done_when="sprints_complete", project="proj",
            sprints=["T-1", "T-1", "T-2"])
    assert g["text"] == "Ship the shop" and g["sprints"] == ["T-1", "T-2"]
    out = door.call("owner_goal_add", text="Ship the shop", done_when="sprints_complete",
                    project="proj", sprints=["T-1", "T-2"])
    assert not out.get("ok") and "stands already" in str(out)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(OG, "OPEN_MAX", 1)
        out = door.call("owner_goal_add", text="One too many", done_when="by_hand")
        assert not out.get("ok") and "at most 1 goals stand" in str(out)
    out = door.call("owner_goal_close", id=999)
    assert not out.get("ok") and "no goal" in str(out)
    assert len(door.eng.db.query("SELECT * FROM chat_confirms")) == 1    # the one confirmed; none for a refusal
    # the page's own route has no engine in front of it: the module's own limits answer
    s, h = door.login()
    for body, said in (
            ({"text": "x" * 301, "done_when": "by_hand"}, "at most 300 characters"),
            ({"text": "x", "done_when": "when it feels done"}, "done_when must be one of"),
            ({"text": "x", "done_when": "sprints_complete", "project": "proj",
              "sprints": [f"S-{i}" for i in range(41)]}, "at most 40 sprints"),
            ({"text": "x", "done_when": "by_hand", "project": "a b"}, "not a project id")):
        r = s.post("/control/api/chat/owner/goals", headers=h, json=body)
        assert r.status_code == 400 and said in r.json()["error"], (body, r.text)
    r = s.post(f"/control/api/chat/owner/goals/{g['id']}/close", headers=h, json={"why": "y" * 301})
    assert r.status_code == 400 and "at most 300" in r.json()["error"]
    assert [x["state"] for x in OG.goals(door.eng.db)] == ["open"]


def test_at_most_forty_goals_stand_at_once(door):
    goals_on(door)
    for i in range(OG.OPEN_MAX):
        OG.add(door.eng.db, f"goal {i}", "by_hand", "", None, "boss", 1.0)
    with pytest.raises(ChatError, match="at most 40 goals"):
        OG.add(door.eng.db, "one more", "by_hand", "", None, "boss", 1.0)
    OG.close(door.eng.db, 1, "", "boss", 2.0)
    OG.add(door.eng.db, "one more", "by_hand", "", None, "boss", 3.0)


# ------------------------------------------------------------------ the check

def test_named_sprints_complete_is_seen_by_the_timed_check_and_waits_in_the_inbox(door):
    goals_on(door)
    sprint(door, "T-1", "IMPLEMENTING")
    g = add(door, text="Ship the shop", done_when="sprints_complete", project="proj",
            sprints=["T-1", "T-2"])
    assert g["state"] == "open" and g["progress"]["says"] == \
        "0 of 2 complete; not seen by the router yet: T-2"
    assert OG.tick(door.svc)["moved"] == []                      # looked at when it was added
    assert OG.tick(door.svc) == {"skipped": "nothing changed"}
    sprint(door, "T-1", "COMPLETE")
    sprint(door, "T-2", "REVIEWING")
    out = OG.tick(door.svc)
    assert out == {"looked": 1, "moved": [g["id"]], "reached": []}
    [now] = door.call("owner_goals")["result"]["goals"]
    assert now["state"] == "open" and now["progress"]["met"] == 1 and now["progress"]["left"] == ["T-2"]
    assert now["progress"]["states"] == {"T-2": "REVIEWING"}
    assert door.call("owner_inbox")["result"]["counts"].get("goal") is None
    sprint(door, "T-2", "COMPLETE")
    assert OG.tick(door.svc)["reached"] == [g["id"]]
    assert OG.tick(door.svc) == {"skipped": "no open goal"}
    box = door.call("owner_inbox")["result"]
    [item] = [x for x in box["items"] if x["kind"] == "goal"]
    assert item["text"] == "goal reached: Ship the shop (all complete)"
    assert item["answer_with"] == "owner_goal_close" and item["id"] == str(g["id"])
    brief = door.call("owner_brief")["result"]
    assert [(x["state"], x["stands"]) for x in brief["goals"]] == [
        ("done", {"says": "all complete", "met": 2, "of": 2})]
    assert [x["kind"] for x in brief["inbox"]["items"] if x["kind"] == "goal"] == ["goal"]
    events = [e["message"] for e in door.svc.db.query("SELECT message FROM event_log WHERE source='owner'")]
    assert events == [f"goal {g['id']} reached: Ship the shop"]
    # a sprint that goes back after the goal was reached does not reopen it: the owner was told
    sprint(door, "T-2", "IMPLEMENTING")
    assert OG.tick(door.svc) == {"skipped": "no open goal"}
    assert [x["state"] for x in OG.goals(door.eng.db)] == ["done"]
    assert door.call("owner_inbox")["result"]["counts"]["goal"] == 1
    done = door.yes(door.call("owner_goal_close", id=g["id"], why="seen"))["result"]
    assert done["state"] == "closed" and done["closed_by"] == "boss2" and done["closed_why"] == "seen"
    assert door.call("owner_inbox")["result"]["counts"].get("goal") is None
    assert door.call("owner_goals")["result"]["goals"] == []
    assert [x["id"] for x in door.call("owner_goals", all=True)["result"]["goals"]] == [g["id"]]
    out = door.call("owner_goal_close", id=g["id"])
    assert not out.get("ok") and "closed already" in str(out)


def test_a_cancelled_sprint_is_said_and_never_counts_as_complete(door):
    goals_on(door)
    sprint(door, "T-1", "COMPLETE")
    sprint(door, "T-2", "CANCELLED")
    g = add(door, text="Both", done_when="sprints_complete", project="proj",
            sprints=["T-1", "T-2"])
    assert g["state"] == "open"
    assert "cancelled, so this goal cannot be reached as written: T-2" in g["progress"]["says"]


def test_a_goal_that_holds_already_is_reached_when_it_is_added(door):
    goals_on(door)
    sprint(door, "T-1", "COMPLETE")
    g = add(door, text="Done", done_when="sprints_complete", project="proj", sprints=["T-1"])
    assert g["state"] == "done" and g["done_ts"]
    assert door.call("owner_inbox")["result"]["counts"]["goal"] == 1
    assert [e["message"] for e in door.svc.db.query(
        "SELECT message FROM event_log WHERE source='owner'")] == [f"goal {g['id']} reached: Done"]


def test_queue_empty_wants_every_sprint_of_the_project_finished(door):
    goals_on(door)
    sprint(door, "T-1", "COMPLETE")
    sprint(door, "T-2", "BLOCKED")
    g = add(door, text="Nothing left", done_when="queue_empty", project="proj")
    assert g["state"] == "open" and g["progress"]["says"] == "1 of 2 sprints still to finish"
    assert g["progress"]["left"] == ["T-2"]
    sprint(door, "T-2", "CANCELLED")
    assert OG.tick(door.svc)["reached"] == [g["id"]]
    [now] = door.call("owner_goals")["result"]["goals"]
    assert now["progress"]["says"] == "every sprint is complete or cancelled"


def test_a_goal_closed_by_hand_is_never_reached_by_the_check(door):
    goals_on(door)
    sprint(door, "T-1", "COMPLETE")
    g = add(door, text="The trailer is cut", done_when="by_hand")
    assert g["state"] == "open" and g["progress"]["says"] == "open until you close it"
    sprint(door, "T-1", "IMPLEMENTING")
    out = OG.tick(door.svc)
    assert out["moved"] == [] and out["reached"] == []
    assert door.call("owner_inbox")["result"]["counts"].get("goal") is None


def test_the_check_reads_only_what_can_move_a_goal(door):
    """A heartbeat, a message or an alert is not a reason to look: only sprints are."""
    goals_on(door)
    sprint(door, "T-1", "IMPLEMENTING")
    add(door, text="Ship", done_when="sprints_complete", project="proj", sprints=["T-1"])
    OG.tick(door.svc)
    cc = door.svc.control
    with cc._tx() as c:
        for kind in ("source", "message", "part", "alert", "action"):
            cc._feed(c, kind, "proj", "ses_1", "x")
    assert OG.tick(door.svc) == {"skipped": "nothing changed"}
    with cc._tx() as c:
        cc._feed(c, "task", "proj", "ses_1", "T-1")
    assert OG.tick(door.svc) == {"looked": 1, "moved": [], "reached": []}


def test_the_check_asks_no_model_and_sends_nothing(door, monkeypatch):
    goals_on(door)
    sprint(door, "T-1", "IMPLEMENTING")
    add(door, text="Ship", done_when="sprints_complete", project="proj", sprints=["T-1"])
    import socket
    import urllib.request

    def no(*a, **k):
        raise AssertionError("the goals check went to the network")
    monkeypatch.setattr(socket, "create_connection", no)
    monkeypatch.setattr(urllib.request, "urlopen", no)
    monkeypatch.setattr(door.eng, "_model_fn", no)
    door.eng.db.execute("UPDATE cc_tasks SET state='COMPLETE'")
    with door.svc.control._tx() as c:
        door.svc.control._feed(c, "task", "proj", "", "T-1")
    def kept():
        return door.eng.db.query("SELECT * FROM cc_tasks"), door.eng.db.query("SELECT * FROM cc_feed ORDER BY seq")
    (tasks, feed), top = kept(), door.eng.db.query_one("SELECT MAX(seq) AS m FROM cc_feed")["m"]
    assert OG.tick(door.svc)["reached"]
    # it reads the control center's tables; all it adds there is the alert of the goal (v0.181.413)
    now, after = kept()
    assert now == tasks and [f for f in after if f["seq"] <= top] == feed
    new = [f for f in after if f["seq"] > top]
    assert [f["kind"] for f in new] == ["alert"]
    a = door.eng.db.query("SELECT alert_id, kind FROM cc_alerts")
    assert [(x["alert_id"], x["kind"]) for x in a] == [(new[0]["entity_id"], "goal")]
    src = (ROOT / "foundry_router" / "owner_goals.py").read_text(encoding="utf-8")
    for word in ("httpx", "urllib", "requests", "model_fn", "dispatch", "socket"):
        assert word not in src, word


def test_the_routers_timer_runs_the_check_as_its_own_step_before_the_alerts():
    src = (ROOT / "foundry_router" / "main.py").read_text(encoding="utf-8")
    loop = src[src.index("async def _control_watchdog_loop"):src.index("async def _server_samples_loop")]
    assert loop.index("owner_goals.tick, self") < loop.index("self.alerts.tick")
    step = loop[loop.index("if n % 4 == 0:"):loop.index("self.alerts.tick")]
    assert "try:" in step and 'log.exception("the goals check failed")' in step


def test_one_goal_that_cannot_be_measured_does_not_stop_the_others(door, monkeypatch):
    goals_on(door)
    sprint(door, "T-1", "COMPLETE")
    a = OG.add(door.eng.db, "first", "sprints_complete", "proj", ["T-1"], "boss", 1.0)
    door.eng.db.execute("UPDATE owner_goals SET state='open' WHERE id=?", (a["id"],))
    b = OG.add(door.eng.db, "second", "sprints_complete", "proj", ["T-9"], "boss", 1.0)
    c = OG.add(door.eng.db, "third", "by_hand", "", None, "boss", 1.0)
    door.eng.db.execute("UPDATE owner_goals SET done_when='[1, 2]' WHERE id=?", (c["id"],))
    real = OG.measure

    def measure(db, project, when):
        if when.get("sprints") == ["T-1"]:
            raise RuntimeError("the table is gone")
        return real(db, project, when)
    monkeypatch.setattr(OG, "measure", measure)
    sprint(door, "T-9", "COMPLETE")
    out = OG.tick(door.svc)
    assert out["reached"] == [b["id"]] and a["id"] in out["moved"]
    by_id = {g["id"]: g for g in OG.goals(door.eng.db)}
    assert by_id[a["id"]]["state"] == "open"
    assert by_id[a["id"]]["progress"]["says"] == "could not be checked: RuntimeError"
    # it is read again at the next pass though no sprint moved, and is reached once it can be
    monkeypatch.setattr(OG, "measure", real)
    assert OG.tick(door.svc)["reached"] == [a["id"]]
    assert OG.tick(door.svc) == {"skipped": "nothing changed"}
    # a row that is not a goal's JSON any more is said so, and the drawer still draws
    assert "cannot be read" in by_id[c["id"]]["progress"]["says"]
    s, _ = door.login()
    assert len(s.get("/control/api/chat/owner").json()["goals"]["goals"]) == 3


def test_a_goal_the_owner_closed_while_the_check_ran_is_not_called_reached(door, monkeypatch):
    goals_on(door)
    sprint(door, "T-1", "IMPLEMENTING")
    g = add(door, text="Ship", done_when="sprints_complete", project="proj", sprints=["T-1"])
    sprint(door, "T-1", "COMPLETE")
    real = OG.measure

    def measure(db, project, when):
        OG.close(db, g["id"], "changed my mind", "boss", 5.0)         # between the read and the write
        return real(db, project, when)
    monkeypatch.setattr(OG, "measure", measure)
    assert OG.tick(door.svc) == {"looked": 1, "moved": [], "reached": []}
    assert door.svc.db.query("SELECT message FROM event_log WHERE source='owner'") == []
    assert [x["state"] for x in OG.goals(door.eng.db, True)] == ["closed"]


def test_the_check_and_the_drawer_work_with_the_door_itself_off(door):
    door.svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(goals=True))
    assert not OD.enabled(door.svc)
    sprint(door, "T-1", "IMPLEMENTING")
    s, h = door.login()
    r = s.post("/control/api/chat/owner/goals", headers=h, json={
        "text": "Ship", "done_when": "sprints_complete", "project": "proj", "sprints": ["T-1"]})
    assert r.status_code == 200, r.text
    sprint(door, "T-1", "COMPLETE")
    assert OG.tick(door.svc)["reached"] == [r.json()["goal"]["id"]]


def test_only_the_last_ten_closed_goals_are_listed(door):
    goals_on(door)
    for i in range(12):
        g = OG.add(door.eng.db, f"goal {i}", "by_hand", "", None, "boss", float(i))
        OG.close(door.eng.db, g["id"], "", "boss", 100.0 + i)
    listed = door.call("owner_goals", all=True)["result"]["goals"]
    assert [x["text"] for x in listed] == [f"goal {i}" for i in range(11, 1, -1)]


# ------------------------------------------------------------------ the page

def test_the_page_switches_goals_on_adds_and_closes_and_logs_it(door):
    door.on()
    sprint(door, "T-1", "IMPLEMENTING")
    s, h = door.login()
    r = s.put("/control/api/chat/owner/settings", headers=h, json={"goals": "yes"})
    assert r.status_code == 400
    r = s.put("/control/api/chat/owner/settings", headers=h, json={"goals": True})
    assert r.status_code == 200 and r.json()["goals"]["on"] is True, r.text
    assert door.svc.config_store.raw["owner_tools"]["goals"] is True
    assert r.json()["goals"]["projects"] == ["proj"]
    assert [c["id"] for c in r.json()["goals"]["checks"]] == list(OG.CHECKS)
    r = s.post("/control/api/chat/owner/goals", headers=h, json={
        "text": "Ship the shop", "done_when": "sprints_complete", "project": "proj", "sprints": ["T-1"]})
    assert r.status_code == 200, r.text
    gid = r.json()["goal"]["id"]
    assert r.json()["goal"]["by"] == "boss2" and [g["id"] for g in r.json()["goals"]["goals"]] == [gid]
    r = s.post("/control/api/chat/owner/goals", headers=h, json={"text": "x", "done_when": "nope"})
    assert r.status_code == 400
    r = s.post(f"/control/api/chat/owner/goals/{gid}/close", headers=h, json={"why": "changed my mind"})
    assert r.status_code == 200 and r.json()["goal"]["state"] == "closed"
    assert [g["state"] for g in r.json()["goals"]["goals"]] == ["closed"]
    said = [a[2] for a in door.audit()]
    assert "Owner door standing goals switched on" in said
    assert f"goal {gid} added (sprints_complete)" in said and f"goal {gid} closed" in said
    # an operator looks and changes nothing; no CSRF header, nothing changes
    o, ho = door.login(OPERATOR)
    assert o.post("/control/api/chat/owner/goals", headers=ho,
                  json={"text": "x", "done_when": "by_hand"}).status_code == 403
    assert s.post("/control/api/chat/owner/goals", json={"text": "x", "done_when": "by_hand"}).status_code == 403
    assert o.put("/control/api/chat/owner/settings", headers=ho, json={"goals": False}).status_code == 403


def test_the_drawer_has_the_switch_the_list_and_the_form():
    page = (ROOT / "foundry_router" / "ui" / "static" / "automation.html").read_text(encoding="utf-8")
    for s in ('id="od-goals"', "goals: $(\"#od-goals\", d).checked", "function ownerGoalHtml(g, dis)",
              "data-od-goal-add", "data-od-goal-close", 'api("chat/owner/goals"', '"Close goal"',
              "No model is asked and nothing is sent anywhere"):
        assert s in page, s
    fn = page[page.index("function ownerGoalHtml"):page.index("const odIds")]
    for value in ("g.text", "g.project", "p.says", "g.closed_by", "g.closed_why", "g.sprints.join"):
        assert f"esc({value}" in fn, value                     # every value the owner or an agent wrote


def test_the_setting_is_in_the_config_and_the_documents():
    from foundry_router.config import OwnerToolsConfig
    assert OwnerToolsConfig().goals is False
    doc = (ROOT / "docs" / "OWNER.md").read_text(encoding="utf-8")
    assert "## Standing goals" in doc and "owner_tools.goals" in doc
    for name in OD.GOAL_TOOLS:
        assert f"`{name}`" in doc, name
