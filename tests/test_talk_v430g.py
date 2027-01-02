"""Projects and sprints made by talking (v0.181.434), the router's part, over its routes: the switch, who may
ask, that only the card's yes files an order, for which machine, and that the yes is for what the card showed."""

from pathlib import Path

import pytest

from foundry_automation import talk_plan as TP
from foundry_router import key_makers, owner_door, talk_tools
from foundry_router.client_auth import INTERNAL_ACTOR_HEADER
from foundry_router.client_keys import hash_key
from foundry_router.control_center import ACTION_KINDS, TALK_ACTIONS
from tests.test_chat_engine import FakeModel, call, chat, reply  # noqa: F401
from tests.test_chat_full_admin_v360 import ADMIN_KEY, admin  # noqa: F401
from tests.test_chat_router_tools import router  # noqa: F401
from tests.test_control_center import COORD, OP_KEY, cc, login  # noqa: F401
from tests.test_releases_r1_v357 import env  # noqa: F401

PC = {"Authorization": f"Bearer {OP_KEY}"}
SPRINT = {"title": "Read a list", "what": "Reads a file.", "done_when": ["an empty file gives nothing"],
          "files": ["src/my_tool/read.py"]}
MADE = "a" * 64
CARD = {"id": "my-tool", "name": "My tool", "folder": "/work/my-tool", "personas": {"implementer": "Worker-1"},
        "sprints": [{"id": "S-1", "title": "Read a list", "text": "# S-1", "files": ["a.py"], "after": [],
                     "changes_checks": []}]}


class Talk:
    """An admin's chat with the switch on, and the machines that take the orders."""

    def __init__(self, run, client, svc):
        self.run, self.client, self.svc, self.h = run, client, svc, run.h
        have = str(svc.personas.list(enabled_only=True)[0]["virtual_name"])
        self.card = {**CARD, "personas": {"implementer": have}}
        self.thread = self.new()

    def new(self):
        return self.client.post("/control/api/chat/threads", headers=self.h, json={}).json()["thread_id"]

    def say(self, *calls, thread=None):
        self.run.eng._model_fn = FakeModel(reply("", calls), reply("ok"))
        r = self.client.post(f"/control/api/chat/threads/{thread or self.thread}/turns", headers=self.h,
                             json={"text": "make it"})
        assert r.status_code == 200, r.text
        return r.json()

    def one(self, tool, thread=None, **args):
        t = self.say(call(tool, **args), thread=thread)
        return t["results"][0]["result"] if t["results"] and t["results"][0]["ok"] else (
            t["results"][0]["error"] if t["results"] else t["refused"][0]["reason"] if t["refused"] else t)

    def yes(self, t):
        return self.client.post(f"/control/api/chat/confirms/{t['confirm']['confirm_id']}", headers=self.h,
                                json={"decision": "confirm", "picked": ["c1"]})

    def beat(self, source="client:pc", kind="client", headers=PC, features=("stack_control", "project_by_talk"), **kw):
        r = self.client.post("/v1/foundry/telemetry/heartbeat", headers=headers, json={
            "contract": "foundry.cc.v1", "features": list(features), **kw,
            "source": {"id": source, "kind": kind, "host": source.split(":")[1], "version": "9.9.9"}})
        assert r.status_code == 200, r.text

    def claim(self, source="client:pc", headers=PC, **kw):
        r = self.client.post("/v1/foundry/control/claim", headers=headers, json={
            "source_id": source, **({"source_kind": "client"} if source.startswith("client") else kw)})
        return r.json().get("actions") or []

    def report(self, a, status, result, source="client:pc", headers=PC):
        return self.client.post(f"/v1/foundry/control/actions/{a['action_id']}/status", headers=headers, json={
            "source_id": source, "status": status, "detail": "", "result": result})

    def checked(self, made=MADE):
        """A plan with a good check; its number."""
        n = self.one("project_plan", name="My tool", sprints=[SPRINT])["plan"]
        self.check(n, made)
        return n

    def check(self, n, made=MADE):
        assert "not answered" in self.one("plan_check", plan=n)["state"]
        [a] = self.claim()
        assert a["kind"] == "talk_project_check"
        assert self.report(a, "applied", {"ok": True, "made": made, "card": self.card}).status_code == 200
        return a


def noted(svc, name, by_person=True):
    """The key as it is now, as if it had been there always (or as if a program had made it)."""
    c = next(c for c in svc.config_store.config.clients if c.name == name)
    who = "before" if by_person else "house"
    key_makers._put(svc, name, key_makers.key_looks(c), by_person, who, by_person, who)


@pytest.fixture()
def talk(admin, client, app):  # noqa: F811
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=True))
    noted(svc, "boss")
    r = client.put("/control/api/chat/settings", headers=admin.h, json={"projects_by_talk": True})
    assert r.status_code == 200 and r.json()["projects_by_talk"] is True, r.text
    t = Talk(admin, client, app.state.services)
    t.beat()
    return t


def test_off_as_delivered_the_chat_is_as_it_was(chat, client, app):  # noqa: F811
    eng = app.state.services.chat
    assert client.get("/control/api/chat/settings").json()["projects_by_talk"] is False
    t = chat("make me a program", reply("", [call("project_plan", name="x", sprints=[]),
                                             call("project_result", "c2", project="p")]), reply("no"))
    assert {r["reason"] for r in t["refused"]} == {"unknown tool 'project_plan'", "unknown tool 'project_result'"}
    assert eng._model_fn.seen[0][0]["content"] == eng._system(None)
    assert not any(n in eng._catalog_text for n in ("project_new", "project_result", "plan_check"))
    assert not eng.talk_only & {x["name"] for x in eng.catalog()}
    assert not eng.talk_only & {x.name for x in owner_door.offered(eng)}
    assert len(eng.talk_only) == 8


def test_only_an_admin_switches_it_and_only_an_admin_s_chat_has_it(chat, client, app):  # noqa: F811
    r = client.put("/control/api/chat/settings", headers=chat.h, json={"projects_by_talk": True})
    assert r.status_code == 403 and r.json()["code"] == "admin_only"
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.setdefault("operator_chat", {}).update(projects_by_talk=True))
    t = chat("make it", reply("", [call("project_plan", name="x y", sprints=[SPRINT]),
                                   call("project_new", "c2", plan="pln-1")]), reply("no"))
    assert all(r["reason"].startswith("unknown tool") for r in t["refused"]) and len(t["refused"]) == 2
    prompt = svc.chat._model_fn.seen[0][0]["content"]
    assert prompt.startswith(svc.chat._system(None)) and "project_result(" in prompt and "project_new" not in prompt
    assert not svc.chat.talk_only & {x.name for x in owner_door.offered(svc.chat)}


@pytest.mark.parametrize("kind", TALK_ACTIONS)
def test_no_route_and_no_key_files_such_an_order(talk, kind):
    assert kind not in ACTION_KINDS
    for body in ({"kind": kind, "payload": {"plan": {}}}, {"kind": kind, "project_id": "proj", "task_id": "T"}):
        for h in (talk.h, COORD, PC):
            r = talk.client.post("/control/api/actions", headers=h, json={**body, "idempotency_key": "k"})
            assert r.status_code in (400, 401, 403, 404), r.text
    assert not talk.svc.db.query("SELECT 1 FROM cc_actions")


def test_the_yes_makes_what_the_card_showed(talk):
    n = talk.checked()
    assert talk.claim() == []
    t = talk.say(call("project_new", plan=n))
    [c] = t["confirm"]["calls"]
    shown = c["preview"]["talk"]
    assert c["args"] == {"plan": n} and shown["made"] == MADE and shown["folder"] == "/work/my-tool"
    assert shown["sprints"] == CARD["sprints"] and shown["host"] == "pc" and talk.claim() == []
    r = talk.yes(t).json()
    assert r["results"][0]["ok"], r
    assert talk.yes(t).status_code == 409                          # a second click
    [a] = talk.claim()
    assert a["kind"] == "talk_project_make" and a["payload"]["made"] == MADE
    assert a["payload"]["plan"] == TP.plan_of({"kind": "project", "id": "my-tool", "name": "My tool",
                                               "sprints": [SPRINT]})
    assert "being made" in talk.one("project_new", plan=n) and "being made" in talk.one("plan_check", plan=n)
    talk.report(a, "applied", {"ok": True, "say": "My tool is made, in /work/my-tool", "folder": "/work/my-tool"})
    got = talk.one("plan_look", plan=n)
    assert got["state"] == "made" and "is made" in got["say"]
    assert "made already" in talk.one("project_new", plan=n)
    assert len(talk.svc.db.query("SELECT 1 FROM cc_actions WHERE kind='talk_project_make'")) == 1


def test_a_card_is_always_asked_for(talk):
    talk.client.put("/control/api/chat/settings", headers=talk.h, json={"auto_classes": {"sprint": True}})
    t = talk.say(call("project_new", plan=talk.checked()))
    assert t["confirm"]["calls"][0]["mode"] == "confirm" and talk.claim() == []


def test_a_check_after_the_card_takes_the_card_back(talk):
    n = talk.checked()
    t = talk.say(call("project_new", plan=n))
    talk.check(n, "b" * 64)
    r = talk.yes(t).json()["results"][0]
    assert not r["ok"] and "checked again" in r["error"] and talk.claim() == []
    assert talk.yes(talk.say(call("project_new", plan=n))).json()["results"][0]["ok"]
    assert talk.claim()[0]["payload"]["made"] == "b" * 64


def test_the_card_of_one_pc_is_no_yes_for_another(talk):
    talk.beat("client:other")
    n = talk.one("project_plan", name="My tool", sprints=[SPRINT])["plan"]
    good = {"ok": True, "made": MADE, "card": talk.card}
    for pc in ("pc", "other"):                                     # both are set up alike: the same hash
        talk.one("plan_check", plan=n, machine=pc)
        [a] = talk.claim(f"client:{pc}")
        talk.report(a, "applied", good, source=f"client:{pc}")
        if pc == "pc":
            old = talk.say(call("project_new", plan=n))
            assert old["confirm"]["calls"][0]["preview"]["talk"]["host"] == "pc"
    r = talk.yes(old).json()["results"][0]
    assert not r["ok"] and "checked again" in r["error"]
    assert talk.claim("client:other") == [] and talk.claim() == []
    new = talk.say(call("project_new", plan=n))
    assert new["confirm"]["calls"][0]["preview"]["talk"]["host"] == "other"
    assert talk.yes(new).json()["results"][0]["ok"] and talk.claim() == []
    assert talk.claim("client:other")[0]["kind"] == "talk_project_make"


def rescope(talk, by_person=True, **kw):
    """The admin's key as it is from now on. A save outside a request is nobody's: who made the key is noted again."""
    talk.svc.config_store.save(lambda raw: next(c for c in raw["clients"] if c["name"] == "boss").update(kw))
    noted(talk.svc, "boss", by_person)


def no_order(talk):
    return talk.claim() == [] and not talk.svc.db.query("SELECT 1 FROM cc_actions WHERE kind='talk_project_make'")


def test_a_key_that_lost_admin_in_between_makes_nothing(talk):
    t = talk.say(call("project_new", plan=talk.checked()))
    rescope(talk, scopes=["operator"])
    r = talk.yes(t)                                                # its sessions ended with the save
    assert r.status_code == 401 and r.json()["code"] == "login_required", r.text
    [card] = talk.svc.db.query("SELECT status FROM chat_confirms WHERE confirm_id=?", (t["confirm"]["confirm_id"],))
    assert card["status"] == "pending" and no_order(talk)
    talk.h = login(talk.client, ADMIN_KEY)                         # the same key again, an operator's by now
    r = talk.yes(t).json()["results"][0]
    assert not r["ok"] and r["error"].startswith("unknown tool") and no_order(talk)


WHY = {"a key other programs may hold": "the key boss also has the scope inference",
       "no person made it": "no person is known who made the key boss. Run on the router's own machine",
       "the page is not protected": "protect the page first",
       "a tool's call": "this call comes from a chat or a tool"}


@pytest.mark.parametrize("case", WHY)
def test_only_a_person_says_yes_and_the_answer_says_what_helps(talk, case):
    n = talk.checked()
    settings = "/control/api/chat/settings"
    assert talk.client.get(settings, headers=talk.h).json()["projects_by_talk_cannot"] == ""
    t, h = talk.say(call("project_new", plan=n)), dict(talk.h)
    if case == "a key other programs may hold":
        rescope(talk, scopes=["admin", "operator", "inference"])
    elif case == "no person made it":
        rescope(talk, by_person=False)
    elif case == "the page is not protected":
        talk.svc.config_store.save(lambda raw: raw["client_auth"].update(protect_admin=False))
    else:
        talk.h = {**h, INTERNAL_ACTOR_HEADER: "boss"}
    r = talk.yes(t).json()["results"][0]                          # on the card that was there already
    assert not r["ok"] and r["error"].startswith("only a person says this: ") and WHY[case] in r["error"], r
    t = talk.say(call("project_new", plan=n))                      # and there is no new one
    assert not t.get("confirm") and WHY[case] in t["refused"][0]["reason"] and no_order(talk)
    assert WHY[case] in talk.client.get(settings, headers=talk.h).json()["projects_by_talk_cannot"]
    talk.h = h
    rescope(talk, scopes=["admin"])
    talk.svc.config_store.save(lambda raw: raw["client_auth"].update(protect_admin=True))
    assert talk.yes(talk.say(call("project_new", plan=n))).json()["results"][0]["ok"] and len(talk.claim()) == 1


def test_a_key_that_is_switched_off_says_no_yes(talk):
    t = talk.say(call("project_new", plan=talk.checked()))
    rescope(talk, enabled=False)
    r = talk.yes(t)
    assert r.status_code == 401 or r.json()["results"][0]["error"].startswith("unknown tool"), r.text
    assert no_order(talk)


def test_the_way_in_that_is_named_works(talk):
    """A program's key makes one: it plans, and no card comes of it. A person's key makes one: the yes counts."""
    house = "fnd_talk430_house_key_abcdef"
    talk.svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "house", "key_hash": hash_key(house), "scopes": ["admin", "inference"], "enabled": True}))
    noted(talk.svc, "boss")
    for name, by in (("joe", house), ("jane", ADMIN_KEY)):
        r = talk.client.post("/admin/api/setup/clients", headers={"Authorization": f"Bearer {by}"},
                             json={"name": name, "scopes": ["admin"]})
        assert r.status_code == 200, r.text
        talk.client.cookies.clear()
        talk.h = login(talk.client, r.json()["key"])
        talk.thread = talk.new()
        t = talk.say(call("project_new", plan=talk.checked()))
        if name == "joe":
            why = t["refused"][0]["reason"]
            assert not t.get("confirm") and "no person is known who made the key joe. An admin whose own sign-in counts" in why
            assert no_order(talk)
        else:
            assert talk.yes(t).json()["results"][0]["ok"] and len(talk.claim()) == 1


def test_who_is_a_person(talk, monkeypatch):
    """The rule is the watching Owner's (owner_acts.person, tested there); here: that it is asked, and what it says."""
    from types import SimpleNamespace as NS
    from foundry_router import owner_acts
    from foundry_router.person import nobody

    def why(headers=None, **s):
        req = NS(headers=headers or {}, app=NS(state=NS(services=talk.svc)))
        return nobody(req, {"client_id": s.get("actor"), **s})
    key = dict(actor="boss", client_id="boss")
    assert why(**key) == "" and why(actor="key:boss", client_id="boss", user_session=True) == ""
    assert "comes from a chat or a tool" in why({INTERNAL_ACTOR_HEADER: "boss"}, **key)
    assert "nobody is known by name" in why(actor="user:", user_session=True)
    assert "no person is known who made the account pat" in why(actor="user:pat", user_session=True)
    assert "gone or switched off" in why(actor="nobody-here")
    for name in ("claude-code", "openwebui", "foundry-owner", "mcp-tools"):
        talk.svc.config_store.save(lambda raw: raw["clients"].append(
            {"name": name, "key_hash": hash_key(f"fnd_talk430_{name}"), "scopes": ["admin"], "enabled": True}))
        noted(talk.svc, name)
        assert "named like a program's" in why(actor=name), name
    rescope(talk, scopes=["admin"], enabled=False)
    assert "gone or switched off" in why(**key)
    seen = []
    monkeypatch.setattr(owner_acts, "person", lambda svc, s, inside=False: seen.append(inside) or {"name": s["actor"]})
    assert why(**key) == "" and why({INTERNAL_ACTOR_HEADER: "x"}, **key) == "" and seen == [False, True]


def test_a_plan_belongs_to_its_chat(talk):
    n = talk.checked()
    other = talk.new()
    for tool in ("plan_look", "plan_check", "project_new"):
        assert "no plan" in str(talk.one(tool, thread=other, plan=n))


def test_only_the_machine_of_the_check_gets_the_order_and_may_answer(talk):
    n = talk.one("project_plan", name="My tool", sprints=[SPRINT])["plan"]
    talk.beat("client:other")
    assert "several machines" in talk.one("plan_check", plan=n)
    assert "not answered" in talk.one("plan_check", plan=n, machine="pc")["state"]
    assert talk.claim("client:other") == []                        # another machine
    talk.beat("client:pc", headers=COORD)
    assert talk.claim("client:pc", headers=COORD) == []            # its name, another key
    [a] = talk.claim()
    good = {"ok": True, "made": MADE, "card": talk.card}
    assert talk.report(a, "applied", good, headers=COORD).status_code == 404
    assert talk.report(a, "applied", good, source="client:other").status_code == 404
    assert talk.one("plan_look", plan=n)["state"] == "checking"
    assert talk.report(a, "applied", good).status_code == 200
    assert talk.one("plan_look", plan=n)["state"] == "checked"


def test_what_the_machine_refuses_is_said_and_there_is_no_card(talk):
    n = talk.one("project_plan", name="My tool", sprints=[SPRINT])["plan"]
    assert "no good check" in talk.one("project_new", plan=n)
    talk.one("plan_check", plan=n)
    [a] = talk.claim()
    talk.report(a, "rejected", {"ok": False, "say": "the folder is there already"})
    got = talk.one("plan_look", plan=n)
    assert got["state"] == "refused" and "there already" in got["say"]
    assert "no good check" in talk.one("project_new", plan=n)


def test_an_order_nobody_took_can_be_asked_for_again(talk):
    n = talk.checked()
    talk.yes(talk.say(call("project_new", plan=n)))
    talk.svc.db.execute("UPDATE cc_actions SET expires_ts=1 WHERE kind='talk_project_make'")
    assert talk.claim() == [] and talk.one("plan_look", plan=n)["state"] == "not made"
    talk.check(n)
    assert talk.yes(talk.say(call("project_new", plan=n))).json()["results"][0]["ok"] and len(talk.claim()) == 1


def test_plans_are_checked_word_by_word(talk):
    def no(**kw):
        return str(talk.one("project_plan", **{"name": "My tool", "sprints": [SPRINT], **kw}))
    assert "Windows" in no(id="con") and "short name" in no(id="My Tool") and "reserved" in no(id="foundry")
    assert "may start with #" in no(sprints=[{**SPRINT, "what": "a\n# b"}])
    assert "path" in no(sprints=[{**SPRINT, "files": []}]) and "inside" in no(sprints=[{**SPRINT, "files": ["../x"]}])
    n = talk.one("project_plan", name="My tool", sprints=[SPRINT, {**SPRINT, "title": "B"}])["plan"]
    m = talk.one("plan_change", plan=n, add=[{**SPRINT, "title": "C", "after": ["1"]}], remove=[1])
    assert m["plan"] != n and [s[:4] for s in m["sprints"]] == ["1. B", "2. C"]
    m = talk.one("plan_change", plan=m["plan"], put={"2": {**SPRINT, "title": "D", "after": ["1"]}})
    assert talk.one("plan_look", plan=m["plan"], sprint=2)["sprint"]["title"] == "D"


def test_sprints_go_to_the_coordinator_of_the_project_and_the_end_comes_back(talk):
    with_it = dict(kind="coordinator", headers=COORD, projects=["my-tool", "game"],
                   project_pause={p: {"paused": False} for p in ("my-tool", "game")},
                   features=["queue", "sprint_by_talk"], software={"my-tool": {
                       "kind": "python", "folder": "/work/my-tool", "branch": "main", "try_text": "python run.py",
                       "open": 1, "done": [{"id": "S-1", "title": "Read", "sha": "abc", "ts": 5}]}})
    talk.beat("coordinator:pc", **with_it)
    mine = dict(source="coordinator:pc", headers=COORD)
    assert "is a game" in str(talk.one("sprint_plan", project="game", sprints=[SPRINT]))
    n = talk.one("sprint_plan", project="my-tool", sprints=[SPRINT])["plan"]
    talk.one("plan_check", plan=n)
    [a] = talk.claim(**mine, projects=["my-tool"])
    assert a["kind"] == "talk_sprint_check" and a["project_id"] == "my-tool"
    talk.report(a, "applied", {"ok": True, "made": MADE, "card": {**talk.card, "pushes": "origin/main"}}, **mine)
    assert "no plan for this" in talk.one("project_new", plan=n)
    t = talk.say(call("sprint_add", plan=n))
    assert t["confirm"]["calls"][0]["preview"]["talk"]["pushes"] == "origin/main"
    assert talk.yes(t).json()["results"][0]["ok"]
    [a] = talk.claim(**mine, projects=["my-tool"])
    assert a["kind"] == "talk_sprint_add" and a["payload"]["made"] == MADE
    talk.report(a, "queued", {"id": "pq-1"}, **mine)
    assert talk.one("plan_look", plan=n)["state"] == "sent"
    talk.report(a, "applied", {"ok": True, "say": "S-2: in the project"}, **mine)
    assert talk.one("plan_look", plan=n)["state"] == "made"

    got = talk.one("project_result", project="my-tool")
    assert got["how_to_try"] == "python run.py" and got["finished"][0]["sprint"] == "S-1" and got["waiting"] == 1
    assert "is a game" in str(talk.one("project_result", project="game"))


def test_the_result_says_nothing_it_does_not_know(talk):
    got = talk_tools.result_of(talk.run.eng, "my-tool", {"kind": "python", "done": [], "open": 0})
    assert got["finished"] == [] and "say nothing about it" in got["how_to_try"] and got["note"] == ""


def test_a_persona_this_router_does_not_have(talk):
    talk.card["personas"] = {"implementer": "Nobody"}
    assert "Nobody" in talk.one("project_new", plan=talk.checked())


def test_the_page_shows_the_whole_plan():
    page = (Path(talk_tools.__file__).parent / "ui" / "static" / "automation.html").read_text("utf-8")
    at = page[page.index("function talkHtml(t)"):page.index("function previewHtml(c, full)")]
    for part in ("t.folder", "s.text", "s.files", "s.changes_checks", "t.pushes", "t.personas", "t.checks",
                 "t.agent_file", "t.left_out"):
        assert part in at, part
    assert "projects_by_talk" in page and "esc(s.projects_by_talk_cannot)" in page
