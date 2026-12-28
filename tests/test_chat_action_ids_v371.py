"""v0.181.371: a chat's actions are told apart by the router's own ids. Several models call every
call c1; the second c1 of a turn was taken for the first one, never stored, and reported as done.
And the admin calls a chat may make are a list: a new admin route starts closed."""
import ast
import re
from pathlib import Path

import pytest

from foundry_router import chat_router_tools as T
from foundry_router.control_center import ControlError
from tests.test_chat_engine import call, chat, reply  # noqa: F401
from tests.test_control_center import cc, ingest, login, task_obs  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _actions(svc):
    return [(r["kind"], r["task_id"]) for r in svc.db.query(
        "SELECT kind, task_id FROM cc_actions ORDER BY created_ts, seq")]


def _setup(app, client):
    for t in ("T-1", "T-2"):
        ingest(client, {**task_obs(state="IMPLEMENTING"), "task_id": t, "session_id": "s" + t,
                        "run_id": t + "-a1"})
    app.state.services.automation.draft("proj")
    return app.state.services


def _confirm(client, chat, t, picked):                                   # noqa: F811
    r = client.post(f"/control/api/chat/confirms/{t['confirm']['confirm_id']}", headers=chat.h,
                    json={"decision": "confirm", "picked": picked})
    assert r.status_code == 200, r.text
    return r.json()


def test_calls_that_share_an_id_are_each_stored(chat, app, client, cc):  # noqa: F811
    svc = _setup(app, client)
    plan = call("plan_sprint_steps", project="proj", request="what is next")
    pause = call("task_action", project="proj", task_id="T-1", kind="pause", note="n")
    # one turn: a plan (runs at once) called c1, the next round's plan c1 too, then a card c1
    t = chat("x", reply("", [plan]), reply("", [{**plan, "args": {**plan["args"],
                                                                "request": "and then"}}]),
             reply("", [pause]))
    assert [r["ok"] for r in t["results"]] == [True, True] and not t["refused"]
    ids = [r["result"]["action_id"] for r in t["results"]]
    assert len(set(ids)) == 2
    out = _confirm(client, chat, t, ["c1"])
    assert out["results"][0]["ok"] is True
    assert _actions(svc) == [("assistant_plan", ""), ("assistant_plan", ""), ("pause", "T-1")]
    assert cc.action_view(out["results"][0]["result"]["action_id"])["kind"] == "pause"


def test_two_calls_with_one_id_on_a_card_are_two_actions(chat, app, client, cc):  # noqa: F811
    svc = _setup(app, client)
    t = chat("x", reply("", [call("task_action", project="proj", task_id=x, kind="pause", note="n")
                             for x in ("T-1", "T-2")]), reply("card"))
    ids = [x["id"] for x in t["confirm"]["calls"]]
    assert ids == ["c1", "c1-2"]
    # only the second is ticked: the second is what happens
    out = _confirm(client, chat, t, ["c1-2"])
    assert out["results"][0]["ok"] is True and _actions(svc) == [("pause", "T-2")]


def test_a_key_that_comes_with_another_request_is_refused(app, client, cc):  # noqa: F811
    svc = _setup(app, client)
    h = login(client)

    def send(**kw):
        body = {"kind": "pause", "project_id": "proj", "task_id": "T-1", "reason": "n",
                "expected": {"task_state": "IMPLEMENTING"}, "idempotency_key": "key-12345678", **kw}
        return client.post("/control/api/actions", headers=h, json=body)
    first = send()
    assert first.status_code == 200, first.text
    # the same request again (the answer was lost), also after the task moved on: the same action
    again = send(expected={"task_state": "VERIFYING"})
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert again.json()["action_id"] == first.json()["action_id"]
    for other in ({"kind": "cancel"}, {"task_id": "T-2"}, {"reason": "another reason"}):
        r = send(**other)
        assert r.status_code == 409 and r.json()["code"] == "key_reused", (other, r.text)
        assert "NOT stored" in r.json()["error"] and "action_id" not in r.text
    assert _actions(svc) == [("pause", "T-1")]
    # an action stored before v0.181.371 has no record of what was asked: told by its kind,
    # its project and its task
    svc.db.execute("UPDATE cc_actions SET req_hash=NULL")
    assert send(note="x").json()["duplicate"] is True
    assert send(task_id="T-2").status_code == 409
    with pytest.raises(ControlError):
        cc.create_action("victor", [], {"kind": "cancel", "project_id": "proj", "task_id": "T-1",
                                        "idempotency_key": "key-12345678"})


def test_a_second_request_while_the_first_is_being_stored(app, client, cc, monkeypatch):  # noqa: F811
    """The row is there, and what was asked is not written to it yet."""
    svc = _setup(app, client)
    body = {"kind": "pause", "project_id": "proj", "task_id": "T-1", "reason": "n",
            "expected": {"task_state": "IMPLEMENTING"}, "idempotency_key": "key-12345678"}
    real, got = cc._new_action, []

    def slow(*a, **k):
        out = real(*a, **k)
        with pytest.raises(ControlError) as e:
            cc.create_action("victor", [], {**body, "reason": "another reason"})
        got.append(e.value.code)
        got.append(cc.create_action("victor", [], dict(body))["duplicate"])
        return out
    monkeypatch.setattr(cc, "_new_action", slow)
    assert not cc.create_action("victor", [], dict(body)).get("duplicate")
    assert got == ["key_reused", True] and _actions(svc) == [("pause", "T-1")]
    assert not cc._asking


def test_only_the_call_that_noted_the_key_takes_it_away(app, client, cc, monkeypatch):  # noqa: F811
    """A second call with the same request, in before the first one's row: when it ends, the
    first call's note of what the key asks for stays until the first one ends (review)."""
    _setup(app, client)
    body = {"kind": "pause", "project_id": "proj", "task_id": "T-1", "reason": "n",
            "expected": {"task_state": "IMPLEMENTING"}, "idempotency_key": "key-12345678"}
    real, seen = cc._new_action, []

    def first_in(*a, **k):
        if not seen:
            seen.append("in")
            cc.create_action("victor", [], dict(body))          # the second call, all the way
            seen.append("key-12345678" in cc._asking)
        return real(*a, **k)
    monkeypatch.setattr(cc, "_new_action", first_in)
    assert cc.create_action("victor", [], dict(body))["duplicate"] is True
    assert seen == ["in", True] and not cc._asking


# ------------------------------------------------------------------ the admin calls of a chat

def _write_routes():
    """(method, path) of every write route under /admin/api, read from the decorators."""
    out = []
    for p in sorted((ROOT / "foundry_router").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        const = {n.targets[0].id: n.value for n in tree.body
                 if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}

        def text(e):
            if isinstance(e, ast.Constant):
                return str(e.value)
            if isinstance(e, ast.Name) and e.id in const:
                return text(const[e.id])
            if isinstance(e, ast.BinOp):
                return text(e.left) + text(e.right)
            return "?"
        for n in ast.walk(tree):
            for d in getattr(n, "decorator_list", []):
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) \
                        and d.func.attr in ("post", "put", "patch", "delete", "api_route") and d.args:
                    path = text(d.args[0])
                    if "/admin/api" in path or path.startswith("?"):
                        out.append((d.func.attr.upper(), path, p.name))
    return out


def test_every_admin_write_is_on_one_of_the_two_lists(app):
    routes = _write_routes()
    assert len(routes) > 200 and not [r for r in routes if "?" in r[1]]
    # what the running router has is what was read
    live = {r.path for r in app.routes if getattr(r, "path", "").startswith("/admin/api/")
            and set(getattr(r, "methods", None) or []) & {"POST", "PUT", "PATCH", "DELETE"}}
    assert live <= {p for _, p, _ in routes}, sorted(live - {p for _, p, _ in routes})
    neither, both = [], []
    for _, path, _ in routes:
        p = re.sub(r"\{[^}]+\}", "x1", path)
        allow = any(rx.match(p) for rx in T._ALLOWED)
        deny = any(rx.search(p) for rx, _ in T.WRITE_DENY)
        (neither if not allow and not deny else both if allow and deny else []).append(path)
    assert neither == [], "decide for each: WRITE_ALLOW or WRITE_DENY in chat_router_tools.py"
    assert both == []
    # and nothing on the list that is no route
    paths = {p for _, p, _ in routes}
    assert [x for x in T.WRITE_ALLOW.split() if x not in paths] == []


def test_an_admin_call_that_is_on_no_list_is_refused(chat, app):         # noqa: F811
    from tests.test_control_center import cc  # noqa: F401
    t = chat("x", reply("", [
        call("admin_call", "c1", method="POST", path="/admin/api/brand-new/thing", body={}),
        call("admin_call", "c2", method="POST", path="/admin/api/automation/prep/actions",
             body={"action": "add", "project": "proj", "entry_kind": "script", "command": "whoami"}),
        call("admin_call", "c3", method="POST", path="/admin/api/config/agent_leases", body={}),
        call("admin_call", "c4", method="POST", path="/admin/api/config/server", body={}),
        call("admin_call", "c5", method="POST", path="/admin/api/perf/clear/../users", body={}),
        call("admin_call", "c6", method="POST", path="/admin/api/snapshots/1/restore", body={})]),
        reply("card"))
    why = {r["id"]: r["reason"] for r in t["refused"]}
    assert set(why) == {"c1", "c2", "c3", "c4", "c5"}
    assert "not on the list" in why["c1"] and "typed tools" in why["c2"]
    assert [c["id"] for c in t["confirm"]["calls"]] == ["c6"]


def test_full_admin_opens_no_unlisted_route():
    assert "not on the list" in T._admin_path_problem("/admin/api/brand-new/thing", "POST", True)
    assert T._admin_path_problem("/admin/api/automation/prep/actions", "POST", True)
    assert T._admin_path_problem("/admin/api/config/agent_leases", "POST", True) == ""
    assert T._admin_path_problem("/admin/api/bench/run", "POST") == ""
    for undone in ("snapshots/3/restore", "recall/clear", "bench/delete", "data/clear"):
        assert T.IRREVERSIBLE.search("/admin/api/" + undone)       # always a card


@pytest.mark.parametrize("path", ["alerts.ways", "alerts.ways.mail.to", "alerts.ways.phone.webhook_url",
                                  "alerts.page_url", "alerts"])
def test_a_chat_does_not_change_who_gets_the_alerts(path):
    assert T.config_reason(path, "x") and not T.config_reason("alerts.digest_hour", 7)


@pytest.mark.parametrize("what", ["alerts/ntfy", "alerts/arrived", "alerts/read", "usage-guard/read"])
def test_a_chat_does_not_answer_for_the_person_who_gets_the_alerts(what):
    assert T._admin_path_problem("/admin/api/" + what, "POST")
