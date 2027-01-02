"""Projects and sprints made by talking: the operator chat's tools for it (v0.181.434).

The model writes a plan; every word of it is checked here and kept under a number. `plan_check` sends it to
the machine that would make it, which puts everything together and writes nothing. Its answer is what the
card shows, and its hash is what the yes is for. The call on the card holds the plan's number and nothing
else. After the yes the same machine puts it together once more, and makes it only when the hash is the same.

Off as delivered (operator_chat.projects_by_talk). Off, the chat knows none of these tools and its prompt
is as it was. A plan belongs to the chat it was made in and to the admin who made it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Optional

from foundry_automation import talk_plan as TP

from .chat_engine import OWNER_DOOR, ChatError, Ctx
from .control_center import _j, _s, _uj

PROJECT_FEATURE, SPRINT_FEATURE = "project_by_talk", "sprint_by_talk"
RESULT_TOOL = "project_result"           # reading: for everybody who may see the project
ARGS_MAX = 30000                         # a plan is longer than the arguments of other tools may be
KEEP_S, CHECK_TTL_S = 30 * 86400, 24 * 3600
WAIT_CHECK_S, WAIT_MAKE_S = 75, 75
SCHEMA = ("""CREATE TABLE IF NOT EXISTS talk_plans (
      id TEXT PRIMARY KEY, thread_id TEXT, actor TEXT, kind TEXT, project TEXT, doc TEXT, state TEXT,
      target TEXT, check_id TEXT, made TEXT, report TEXT, make_id TEXT, result TEXT, ts REAL,
      checked_ts REAL)""",)
OPEN = ("accepted", "claimed", "queued", "delivered")

PROMPT = (
    "- Projects and sprints by talking is ON. \"Make me a program that ...\": ask what you need to know "
    "first (who uses it, what goes in, what comes out, what must it never do), then project_plan with small "
    "sprints, each with what it builds, the files it may change and points that say when it is done. \"Add a "
    "sprint for ...\": sprint_plan. Write a few sprints per call and the next ones with plan_change. Each of "
    "these gives the plan a new number. Then plan_check with that number: the machine puts it together and "
    "writes nothing. When it finds something, change the plan and check again. When it holds, project_new or "
    "sprint_add with the number: that is the card, and nothing is made before the operator's yes. Nothing "
    "starts by itself: after a project is made, the operator starts its first sprint. \"What is finished, and "
    "how do I try it?\": project_result; say what it returns and make nothing up. Only Python programs for "
    "now; a game has its own page (Automation, New game).")


def on(svc) -> bool:
    return bool(getattr(getattr(svc.config_store.config, "operator_chat", None), "projects_by_talk", False))


def usable(eng, name: str, ctx: Ctx) -> bool:
    """May this turn use the tool? Otherwise it is an unknown one."""
    if ctx.thread_id == OWNER_DOOR or not on(eng.svc):
        return False
    return name == RESULT_TOOL or (ctx.real_admin and not ctx.projects)


def prompt(eng, ctx: Ctx) -> str:
    """What stands at the end of the system prompt ("" while it is off)."""
    names = [n for n in sorted(eng.talk_only) if usable(eng, n, ctx)]
    if not names:
        return ""
    return "\n" + (PROMPT + "\n" if "project_plan" in names else "") + "\n".join(
        eng._tool_line(eng.tools[n]) for n in names)


# ---------------------------------------------------------------------- plans

def _row(eng, ctx: Ctx, number: Any) -> dict:
    """A plan of this chat and this sign-in. Another's is not there."""
    r = eng.db.query_one("SELECT * FROM talk_plans WHERE id=?", (str(number or ""),))
    if not r or r["thread_id"] != ctx.thread_id or r["actor"] != ctx.actor:
        raise ChatError(f"no plan {_s(number, 40)} in this chat", "not_found", 404)
    if r["state"] in ("checking", "sent"):        # its order may have ended without a word to us
        a = _action(eng, r["check_id"] if r["state"] == "checking" else r["make_id"])
        if a.get("status") not in OPEN:
            said = a.get("result") or {"say": a.get("status_detail") or "its order is gone"}
            on_report(eng.svc, {**a, "task_id": r["id"]},
                      a["status"] if a.get("status") == "applied" else "failed", said)
            r = eng.db.query_one("SELECT * FROM talk_plans WHERE id=?", (r["id"],))
    return {**r, **{k: _uj(r[k], {}) or {} for k in ("doc", "target", "report", "result")}}


def _keep(eng, ctx: Ctx, doc: dict) -> dict:
    try:
        doc = TP.plan_of(doc)
    except TP.PlanError as e:
        raise ChatError(str(e), "bad_plan") from None
    now, pid = eng.clock(), f"pln-{uuid.uuid4().hex[:10]}"
    project = doc["id"] if doc["kind"] == "project" else doc["project"]
    eng.db.execute("DELETE FROM talk_plans WHERE ts < ?", (now - KEEP_S,))
    eng.db.execute("INSERT INTO talk_plans (id, thread_id, actor, kind, project, doc, state, ts) "
                   "VALUES (?,?,?,?,?,?,'draft',?)", (pid, ctx.thread_id, ctx.actor, doc["kind"], project,
                                                      _j(doc), now))
    return {"result": {"plan": pid, "project": project, "sprints": [
        f"{n}. {s['title']} ({len(s['done_when'])} points)" for n, s in enumerate(doc["sprints"], 1)],
        "next": "plan_check with this number"}}


def _names(p: dict) -> str:
    n = len(p["doc"].get("sprints") or [])
    return f"{n} sprint{'' if n == 1 else 's'}"


def _free_id(eng, pid: str) -> str:
    from .new_game import taken
    why = TP.id_problem(pid) or taken(eng.svc, pid)
    return why and f"{why}; give the project another id"


def _sources(eng, feature: str, project: str = "") -> list:
    kind = "coordinator" if project else "client"
    return [s for s in eng.svc.control.sources([project] if project else None)
            if s.get("kind") == kind and s.get("fresh") and s.get("client_id")
            and feature in ((s.get("detail") or {}).get("features") or [])]


def _target(eng, p: dict, machine: str) -> dict:
    """The one machine a plan is for: {source, client_id, host}."""
    if p["kind"] == "project":
        found = _sources(eng, PROJECT_FEATURE)
        none = ("no PC that can make a project is connected: it needs the Foundry Client with a router key and "
                "its coordinator switched on, both of this version")
    else:
        found = _sources(eng, SPRINT_FEATURE, p["project"])
        none = f"the coordinator of {p['project']} is not connected, or older than this router"
    if machine:
        found = [s for s in found if machine.casefold() in (str(s.get("host") or "").casefold(),
                                                            s["source_id"].casefold())]
    if not found:
        raise ChatError(none, "no_machine", 409)
    if len(found) > 1:
        raise ChatError("several machines could do it: name one as `machine` ("
                        + ", ".join(str(s.get("host") or s["source_id"]) for s in found[:6]) + ")",
                        "which_machine", 409)
    s = found[0]
    return {"source": s["source_id"], "client_id": s["client_id"], "host": str(s.get("host") or "")}


def software_projects(eng, projects: list) -> dict:
    """{project: what its coordinator says about it} of the projects that are not games."""
    out = eng.svc.control._coord_blocks(projects, "software")[0]
    return {k: v for k, v in out.items() if isinstance(v, dict) and (not projects or k in projects)}


def _action(eng, aid: str) -> dict:
    a = (eng.svc.control.action_view(aid, with_log=False) or {}) if aid else {}
    if a.get("status") == "accepted" and float(a.get("expires_ts") or 0) < eng.clock():
        a["status"] = "expired"
    return a


def on_report(svc, action: dict, status: str, result: dict) -> None:
    """A machine answered (control_center.report): its answer stays with the plan, under the order it
    was for. An order that is no longer the plan's own changes nothing."""
    from .control_center import TALK_ACTIONS
    if action.get("kind") not in TALK_ACTIONS or status not in ("applied", "rejected", "failed"):
        return
    ok, text = status == "applied", _j(result)
    if action["kind"] in ("talk_project_check", "talk_sprint_check"):
        made = str(result.get("made") or "") if ok else ""
        svc.db.execute("UPDATE talk_plans SET state=?, made=?, report=?, checked_ts=? WHERE id=? AND "
                       "check_id=? AND make_id IS NULL",
                       ("checked" if made else "refused", made, text, svc.chat.clock(), action["task_id"],
                        action["action_id"]))
    else:
        svc.db.execute("UPDATE talk_plans SET state=?, result=? WHERE id=? AND make_id=?",
                       ("made" if ok else "not made", text, action["task_id"], action["action_id"]))


def _card_problem(eng, p: dict) -> str:
    """Why the card of this plan cannot be shown, or its yes not be taken ("" = it can)."""
    if p["state"] != "checked" or not p["made"]:
        return {"made": "that plan is made already", "sent": "that plan is being made"}.get(
            p["state"], f"plan {p['id']} has no good check yet: plan_check first")
    if float(p["checked_ts"] or 0) < eng.clock() - CHECK_TTL_S:
        return "the check of that plan is a day old: plan_check again"
    if p["kind"] == "project":
        why = _free_id(eng, p["project"])
        have = {str(c["virtual_name"]) for c in eng.svc.personas.list(enabled_only=True)}
        lost = [v for v in ((p["report"].get("card") or {}).get("personas") or {}).values() if v not in have]
        if why or lost:
            return why or f"the project needs the persona {', '.join(sorted(set(lost)))}, which is not on this router or off"
    return ""


def _card(p: dict) -> dict:
    card = p["report"].get("card") or {}
    return {"talk": {**card, "plan": p["id"], "kind": p["kind"], "made": p["made"], "check": p["check_id"],
                     "host": p["target"].get("host") or ""}}


def register(eng) -> None:                        # noqa: C901 - one place for these tools
    for sql in SCHEMA:
        eng.db.execute(sql)
    eng.svc.control.add_report_hook(lambda a, status, result: on_report(eng.svc, a, status, result))
    before = set(eng.tools)
    P = {"type": "string", "max": 120}
    NUMBER = {"type": "string", "max": 40, "desc": "the plan's number"}
    SPRINTS = {"type": "array", "max_items": TP.MAX_SPRINTS,
               "desc": "{title, what, done_when: [points], files: [paths], after: [numbers], "
                       "changes_checks: [paths]}"}
    form = ("A sprint is {title, what: several sentences, done_when: [points one can test], files: [each file "
            "it may create or change, like src/<package>/read.py or tests/test_read.py], after: [numbers of "
            "earlier sprints of this plan, or ids such as S-4]; changes_checks: [those of its files that change "
            "how the project is tested]}. No line of `what` may start with #.")

    @eng._add("project_plan", "Write the plan of a new Python program. `id`: the folder's name (default: from "
              "the name); <package> is the id with _ for -. The first sprint changes src/<package>/__main__.py "
              "if the program is to be started with python run.py. " + form, "draft",
              {"name": P, "id": P, "sprints": SPRINTS}, ("name", "sprints"))
    async def project_plan(ctx: Ctx, a: dict):
        pid = a.get("id") or TP.id_from(a["name"])
        if not pid:
            raise ChatError("give the project an id too: lower-case letters, digits, - and _", "bad_plan")
        why = _free_id(eng, pid)
        if why:
            raise ChatError(why, "taken", 409)
        return _keep(eng, ctx, {"kind": "project", "id": pid, "name": a["name"], "sprints": a["sprints"]})

    @eng._add("sprint_plan", "Write the plan of more sprints for a project that is not a game. " + form, "draft",
              {"project": P, "sprints": SPRINTS}, ("project", "sprints"), "project")
    async def sprint_plan(ctx: Ctx, a: dict):
        if a["project"] not in software_projects(eng, []):
            raise ChatError(f"{a['project']} is a game, or its coordinator is not connected: sprints by "
                            "talking are for other projects", "not_here", 409)
        return _keep(eng, ctx, {"kind": "sprints", "project": a["project"], "sprints": a["sprints"]})

    @eng._add("plan_change", "Change a plan: `add` puts sprints at its end, `put` {\"2\": {sprint}} writes one "
              "anew, `remove` [3] takes some out. `after` in what you send: the numbers the changed plan will have. "
              "The changed plan gets a new number.", "draft",
              {"plan": NUMBER, "add": SPRINTS, "put": {"type": "object"}, "remove": {"type": "array"}}, ("plan",))
    async def plan_change(ctx: Ctx, a: dict):
        doc = _row(eng, ctx, a["plan"])["doc"]
        rows, fresh = dict(enumerate(doc["sprints"], 1)), set()
        for n, s in (a.get("put") or {}).items():
            if not str(n).isdecimal() or int(n) not in rows:
                raise ChatError(f"the plan has no sprint {_s(n, 20)}", "bad_plan")
            rows[int(n)] = s
            fresh.add(int(n))
        gone = {int(n) for n in a.get("remove") or [] if str(n).isdecimal()}
        place = {n: i for i, n in enumerate([n for n in rows if n not in gone], 1)}
        out = []
        for n in place:
            s = rows[n]
            if n not in fresh:
                s = {**s, "after": [str(place.get(int(x), "")) if str(x).isdecimal() else x
                                    for x in s["after"] if not (str(x).isdecimal() and int(x) in gone)]}
            out.append(s)
        return _keep(eng, ctx, {**doc, "sprints": [*out, *(a.get("add") or [])]})

    @eng._add("plan_look", "Read a plan again: its sprints, its last check and what became of it; with "
              "`sprint` (its number) the whole of that one.", "read",
              {"plan": NUMBER, "sprint": {"type": "integer"}}, ("plan",))
    async def plan_look(ctx: Ctx, a: dict):
        p = _row(eng, ctx, a["plan"])
        order = _action(eng, p["make_id"] or p["check_id"] or "")
        rows = p["doc"]["sprints"]
        if a.get("sprint"):
            return {"result": {"plan": p["id"], "sprint": rows[a["sprint"] - 1]
                               if 0 < a["sprint"] <= len(rows) else None}}
        return {"result": {"plan": p["id"], "state": p["state"], "say": (p["result"] or p["report"]).get("say", ""),
                           "order": {k: order.get(k) for k in ("status", "status_detail")} if order else None,
                           "project": p["project"],
                           "sprints": [f"{n}. {s['title']}" for n, s in enumerate(rows, 1)]}}

    @eng._add("plan_check", "Have a plan put together on the machine that would make it. Nothing is written. "
              "`machine` only when several could do it.", "preview", {"plan": NUMBER, "machine": P}, ("plan",))
    async def plan_check(ctx: Ctx, a: dict):
        p = _row(eng, ctx, a["plan"])
        if p["make_id"] and _action(eng, p["make_id"]).get("status") in (*OPEN, "applied"):
            raise ChatError(_card_problem(eng, p), "stale", 409)
        if p["kind"] == "project" and _free_id(eng, p["project"]):
            raise ChatError(_free_id(eng, p["project"]), "taken", 409)
        target = _target(eng, p, str(a.get("machine") or ""))
        kind = "talk_project_check" if p["kind"] == "project" else "talk_sprint_check"
        pid = "" if p["kind"] == "project" else p["project"]
        act = eng.svc.control.talk_action(ctx.store_actor, kind, pid, p["id"], {"plan": p["doc"]},
                                          f"check plan {p['id']} ({_names(p)})", target["source"],
                                          target["client_id"], f"check-{uuid.uuid4().hex}")
        eng.db.execute("UPDATE talk_plans SET state='checking', target=?, check_id=?, made=NULL, report=NULL, "
                       "make_id=NULL, result=NULL WHERE id=?", (_j(target), act["action_id"], p["id"]))
        done = await eng._wait_action(act["action_id"], WAIT_CHECK_S)
        p = _row(eng, ctx, p["id"])
        if p["state"] == "checking":
            return {"result": {"plan": p["id"], "state": "the machine has not answered yet",
                               "detail": done.get("status_detail"), "next": "plan_look in a minute"}}
        card = p["report"].get("card") or {}
        return {"result": {"plan": p["id"], "holds": p["state"] == "checked",
                           "say": p["report"].get("say") or done.get("status_detail"),
                           **{k: card[k] for k in ("folder", "personas", "try", "pushes", "left_out") if k in card},
                           "sprints": [s.get("id") for s in card.get("sprints") or []],
                           "next": ("project_new" if p["kind"] == "project" else "sprint_add")
                           + " with this number" if p["state"] == "checked" else "change the plan"}}

    def make_tool(name: str, kind: str, order: str, does: str, title: str):
        def check(a: dict, ctx: Ctx) -> str:
            if ctx.nobody:
                return ctx.nobody
            try:
                p = _row(eng, ctx, a["plan"])
            except ChatError as e:
                return str(e)
            return f"plan {p['id']} is no plan for this" if p["kind"] != kind else _card_problem(eng, p)

        @eng._add(name, does, "sprint", {"plan": NUMBER}, ("plan",), check=check,
                  summary=lambda a: f"{title} (plan {a['plan']})", force_confirm=lambda a: True,
                  preview=lambda a, ctx: _card(_row(eng, ctx, a["plan"])))
        async def make(ctx: Ctx, a: dict):
            p = _row(eng, ctx, a["plan"])
            # the yes is for that one check: what it found, and the machine that made it
            shown = ctx.shown.get("talk") or {}
            if not p["made"] or (shown.get("made"), shown.get("check")) != (p["made"], p["check_id"]):
                raise ChatError("the plan was checked again after this card was made: nothing was made. Ask "
                                "for the card again to see what it holds now, and on which PC", "stale", 409)
            act = eng.svc.control.talk_action(
                ctx.store_actor, order, "" if kind == "project" else p["project"], p["id"],
                {"plan": p["doc"], "made": p["made"]}, f"{title} (plan {p['id']}, {_names(p)})",
                p["target"]["source"], p["target"]["client_id"], f"make-{p['check_id']}")
            eng.db.execute("UPDATE talk_plans SET state='sent', make_id=? WHERE id=? AND state='checked'",
                           (act["action_id"], p["id"]))
            done = await eng._wait_action(act["action_id"], WAIT_MAKE_S)
            got, status = done.get("result") or {}, done.get("status")
            if status in ("rejected", "failed", "expired", "cancelled"):
                raise ChatError(str(got.get("say") or done.get("status_detail") or status), "not_made", 409)
            out = {"plan": p["id"], "status": status, "say": got.get("say") or done.get("status_detail")}
            if status != "applied":
                out["next"] = "plan_look shows when it is done"
            elif kind == "project":
                out.update(folder=got.get("folder"), sprints=got.get("sprints"), settings=got.get("settings"),
                           next=("the coordinator on that PC is stopped and was left so; the project is in the "
                                 "list when the operator starts it" if got.get("stopped") else
                                 "the coordinator starts anew when no agent is working; then the project is in "
                                 "the list") + ", and its first sprint waits for the operator to start it. Its "
                                "settings come to the page with Import on the Automation page")
            return {"result": out, "changed": [f"{p['project']}: {out['say']}"]}
        return make

    make_tool("project_new", "project", "talk_project_make", "Make the project of a checked plan: folder, "
              "starter files, sprints, first commit, settings. Always a card.", "Make the project")
    make_tool("sprint_add", "sprints", "talk_sprint_add", "Put the sprints of a checked plan into the "
              "project. Always a card.", "Add the sprints")

    @eng._add(RESULT_TOOL, "What is finished in a project that is not a game, when, with which checks, and how "
              "to try it.", "read", {"project": P}, ("project",), "project")
    async def project_result(ctx: Ctx, a: dict):
        facts = software_projects(eng, ctx.projects).get(a["project"])
        if facts is None:
            raise ChatError(f"{a['project']} is a game, or its coordinator is not connected", "not_here", 409)
        return {"result": await asyncio.to_thread(result_of, eng, a["project"], facts)}

    eng.talk_only = frozenset(set(eng.tools) - before)


def result_of(eng, project: str, facts: dict) -> dict:
    """The answer to "what is finished and how do I try it?", put together from what is recorded."""
    done = []
    for d in (facts.get("done") or [])[:10]:
        if not isinstance(d, dict):
            continue
        r = eng.db.query_one("SELECT data FROM cc_tasks WHERE project_id=? AND task_id=?",
                             (project, str(d.get("id"))))
        t = (_uj(r["data"], {}) or {}) if r else {}
        ver = [v for v in t.get("verification") or [] if isinstance(v, dict)]
        rev = next((x for x in reversed(t.get("reviews") or []) if isinstance(x, dict)), {})
        done.append({"sprint": _s(d.get("id"), 80), "title": _s(d.get("title"), 200), "finished": d.get("ts"),
                     "commit": _s(d.get("sha"), 40),
                     "checks": {_s(v.get("check_name"), 80): _s(v.get("result"), 20) for v in ver[:20]},
                     "review": _s(rev.get("verdict"), 40)})
    tries = _s(facts.get("try_text"), 2000)
    return {"project": project, "folder": _s(facts.get("folder"), 400), "finished": done,
            "waiting": int(facts.get("open") or 0),
            "how_to_try": tries or "the project's settings say nothing about it (How to try it, on its settings page)",
            "note": "it runs code that agents wrote, with your own rights on that PC" if tries else ""}


__all__ = ["on", "usable", "prompt", "register", "on_report", "software_projects", "result_of", "PROMPT",
           "ARGS_MAX", "RESULT_TOOL", "PROJECT_FEATURE", "SPRINT_FEATURE"]
