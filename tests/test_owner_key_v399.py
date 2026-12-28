"""v0.181.399, the Owner key: a client key with the scope `owner` opens the Owner door and the
model, and nothing else. It asks; an admin confirms on the router's page, and the change runs
with that admin's rights."""
import json
import pathlib
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from foundry_router import owner_door as OD
from foundry_router.ui import setup_routes as SR
from tests.test_owner_door_v382 import ASK, BOSS, BOSS2, PW, _people, door  # noqa: F401 (fixture)

ROOT = pathlib.Path(__file__).resolve().parents[1]
BEARER = {"Authorization": "Bearer " + ASK}


def _scopes(door, name, scopes, **more):  # noqa: F811
    door.svc.config_store.save(lambda raw: [c.update(scopes=scopes, **more) for c in raw["clients"]
                                            if c["name"] == name])


@pytest.mark.parametrize("protect", [False, True])
def test_it_signs_in_nowhere_and_reaches_no_admin_address(door, protect):  # noqa: F811
    door.on()
    door.svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=protect))
    c = TestClient(door.peer, base_url="https://testserver")
    assert c.post("/control/api/login", json={"key": ASK}).status_code in (401, 403)
    assert c.post("/auth/login", json={"key": ASK}).status_code in (401, 403, 409)   # 409: users are off
    assert not c.cookies
    for method, path in (("GET", "/admin/api/setup/clients"), ("POST", "/admin/api/setup/clients"),
                         ("GET", "/admin/api/config")):
        r = c.request(method, path, headers=BEARER, json={"name": "x", "scopes": ["admin"]} if method == "POST" else None)
        assert r.status_code == 403 and "Owner tools only" in r.text, (path, r.text)
    assert "x" not in [k.name for k in door.svc.config_store.config.clients]
    for path in ("/v1/foundry/control/claim", "/v1/foundry/telemetry/batch"):
        assert c.post(path, headers=BEARER, json={}).status_code == 403, path
    assert door.rpc("tools/list").status_code == 200             # its own door stays open


def test_with_users_on_it_signs_in_nowhere_either(door):  # noqa: F811
    door.on()
    _people(door)
    door.svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    c = TestClient(door.peer, base_url="https://testserver")
    for path in ("/auth/login", "/control/api/login"):
        assert c.post(path, json={"key": ASK}).status_code in (401, 403), path
    assert c.get("/admin/api/users", headers=BEARER).status_code == 403
    assert c.post("/auth/login", json={"name": "anna", "password": PW}).status_code == 200


def test_the_ordinary_tool_server_does_not_take_it(door):  # noqa: F811
    door.on()
    h = {**BEARER, "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert door.c.post("/mcp/", headers=h, json=body).status_code == 401
    door.svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    assert door.c.post("/mcp/", headers=h, json=body).status_code == 401
    who, why = door.svc.mcp_aggregator._key_of({"authorization": "Bearer " + ASK})
    assert who is None and "Owner tools only" in why


def test_it_may_use_the_model_and_only_the_owners_persona(door):  # noqa: F811
    r = door.c.get("/v1/models", headers=BEARER)
    assert r.status_code == 200 and {m["id"] for m in r.json()["data"]} <= {"Foundry-Owner"}
    r = door.c.post("/v1/chat/completions", headers=BEARER, json={
        "model": "Foundry-Chat", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code in (403, 404), r.text


def test_a_draft_runs_and_a_change_runs_with_the_rights_of_who_confirmed_it(door, monkeypatch):  # noqa: F811
    door.on()
    seen = []

    @door.eng._add("x_draft", "Drafts.", "draft", {"text": {"type": "string"}})
    async def x_draft(ctx, a):
        seen.append((ctx.actor, list(ctx.scopes), ctx.admin))
        return {"result": "drafted"}

    @door.eng._add("x_change", "Changes.", "sprint", {"text": {"type": "string"}})
    async def x_change(ctx, a):
        seen.append((ctx.actor, list(ctx.scopes), ctx.admin))
        return {"result": "changed", "changed": ["x"]}
    assert door.call("x_draft", text="a")["result"] == "drafted"
    out = door.call("x_change", text="a")
    assert out["waiting"] and len(seen) == 1
    assert door.yes(out)["ok"]
    assert seen == [("asker", list(OD.READS_WITH), None), ("boss2", ["admin"], None)]


def test_every_tool_that_is_no_read_draft_or_preview_waits(door):  # noqa: F811
    """The whole catalog, by what the door says of each tool."""
    door.on()
    for name, t in door.tools().items():
        cls = door.eng.tools[name].cls
        assert ("waits for the owner's OK" in t["description"]) is (cls not in ("read", "draft", "preview")), name


@pytest.mark.parametrize("more", ["admin", "operator", "orchestration", "telemetry", "secrets"])
def test_a_key_that_can_do_more_is_refused_and_cannot_be_made(door, more):  # noqa: F811
    door.on()
    _scopes(door, "asker", ["owner", "inference", more])         # by hand, in config.yaml
    r = door.rpc("tools/list")
    assert r.status_code == 403 and f"({more})" in r.json()["message"] and "make one" in r.json()["message"]
    assert OD.keys(door.svc) == []
    h = {"Authorization": "Bearer " + BOSS}
    r = door.c.post("/admin/api/setup/clients", headers=h, json={"name": "k", "scopes": ["owner", more]})
    assert r.status_code == 400 and "can only ask" in r.text
    r = door.c.patch("/admin/api/setup/clients/boss2", headers=h, json={"scopes": [more, "owner"]})
    assert r.status_code == 400 and "can only ask" in r.text


def test_the_keys_page_makes_one_that_opens_the_door(door):  # noqa: F811
    door.on()
    h = {"Authorization": "Bearer " + BOSS}
    d = door.c.get("/admin/api/setup/clients", headers=h).json()
    p = d["presets"]["owner"]
    assert "owner" in d["scopes"] and p == SR.PRESETS["owner"]
    r = door.c.post("/admin/api/setup/clients", headers=h, json={
        "name": "owner-agent", "scopes": p["scopes"], "personas": p["personas"], "note": p["note"]})
    assert r.status_code == 200, r.text
    assert "owner_brief" in door.tools(r.json()["key"])
    assert OD.keys(door.svc) == ["asker", "owner-agent"]
    _scopes(door, "asker", ["owner", "inference"], projects=["proj"])
    assert "limited to projects" in door.rpc("tools/list").json()["message"]
    assert OD.keys(door.svc) == ["owner-agent"]


def test_an_owner_key_is_never_a_users(door):  # noqa: F811
    _people(door)
    r = door.c.post("/admin/api/owners", headers={"Authorization": "Bearer " + BOSS2},
                    json={"kind": "client", "name": "asker", "owner": "ben"})
    assert r.status_code == 400 and "owner scope" in r.text, r.text


def test_it_counts_as_a_model_key_for_the_release_account():
    from foundry_router import release_read as RR
    assert not {"owner", "inference", "media"} - RR.MODEL_SCOPES


def test_the_page_and_the_documents_say_how_to_make_one():
    page = (ROOT / "foundry_router/ui/static/automation.html").read_text(encoding="utf-8")
    assert "od-cls" not in page and "direct_classes" not in page and "for: owner" in page
    main = (ROOT / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    assert "    owner: `<p><b>The Owner agent</b>" in main and "FOUNDRY_OWNER_KEY" in main
    client = (ROOT / "foundry_client/static/client.html").read_text(encoding="utf-8")
    assert "scopes admin and inference" not in client and "for: owner" in client
    doc = (ROOT / "docs/OWNER.md").read_text(encoding="utf-8")
    assert "for: **owner**" in doc and "has the **admin** scope" not in doc
    assert "| `owner` |" in (ROOT / "docs/CLIENTS.md").read_text(encoding="utf-8")
    json.dumps(SR.PRESETS)                                       # what the page is sent


# ------------------------------------------------------------------ the card: what it shows is what runs

def _deploy_card(door, **changes):  # noqa: F811
    changes = {"roles.implementer": "Foundry-Kilo-Local", **changes}
    assert door.call("set_settings", project="proj", changes=changes)["ok"]
    out = door.call("deploy_settings", project="proj")
    assert out["waiting"], out
    return out


def test_a_deploy_runs_the_draft_its_card_showed_and_no_other(door):  # noqa: F811
    door.on()
    st = door.svc.automation
    st.draft("proj")
    out = _deploy_card(door, **{"review.max_diff_bytes": 2000})
    assert door.call("set_settings", project="proj", changes={"review.max_diff_bytes": 3000})["ok"]
    r = door.yes(out)
    assert r["ok"] is False and "the draft changed after this card was made" in r["error"]
    assert st.deployed("proj") is None
    out = door.call("deploy_settings", project="proj")           # asked again: the new draft
    assert door.yes(out)["ok"]
    assert st.deployed("proj")["doc"]["settings"]["review"]["max_diff_bytes"] == 3000


def test_the_same_draft_written_again_still_deploys(door):  # noqa: F811
    door.on()
    st = door.svc.automation
    st.draft("proj")
    out = _deploy_card(door, **{"review.max_diff_bytes": 2000})
    assert door.call("set_settings", project="proj", changes={"review.max_diff_bytes": 2000})["ok"]
    assert door.yes(out)["ok"] and st.deployed("proj")["rev"] == 1


def test_a_deploy_card_is_for_the_revision_it_was_compared_with(door):  # noqa: F811
    door.on()
    st = door.svc.automation
    st.draft("proj")
    out = _deploy_card(door, **{"review.max_diff_bytes": 2000})
    st.deploy("proj", st.draft("proj")["etag"], "somebody else", "boss")
    r = door.yes(out)
    assert r["ok"] is False and st.deployed("proj")["rev"] == 1


def test_a_failed_call_of_the_same_card_does_not_vouch_for_a_draft(door):  # noqa: F811
    """A chat card of two calls: the roll back fails, and the draft changed since the card."""
    door.on()
    st, eng = door.svc.automation, door.eng
    st.draft("proj")
    assert door.call("set_settings", project="proj", changes={
        "roles.implementer": "Foundry-Kilo-Local", "review.max_diff_bytes": 2000})["ok"]
    ctx = OD.Ctx(eng, "asker", [], ["operator"], OD.DOOR, "t")
    calls = [eng.validate_call({"id": i, "tool": n, "args": {"project": "proj", **a}}, ctx)[0]
             for i, n, a in (("c1", "rollback_settings", {"rev": 7}), ("c2", "deploy_settings", {}))]
    assert all(calls)
    cid = eng._make_confirm(ctx, calls)
    assert door.call("set_settings", project="proj", changes={"review.max_diff_bytes": 3000})["ok"]
    s, h = door.login()
    r = s.post(f"/control/api/chat/owner/cards/{cid}", headers=h, json={"decision": "confirm"})
    back, deploy = r.json()["results"]
    assert not back["ok"] and not deploy["ok"] and "the draft changed" in deploy["error"]
    assert st.deployed("proj") is None


@pytest.mark.parametrize("written_meanwhile", [False, True])
def test_a_deploy_after_a_roll_back_of_the_same_card(door, monkeypatch, written_meanwhile):  # noqa: F811
    """The roll back replaces the draft, so the deploy behind it runs that one. What somebody
    writes to the draft while the roll back is still at work is on no card and is not deployed."""
    door.on()
    st, eng = door.svc.automation, door.eng
    st.draft("proj")
    for n in (1000, 2000):
        assert door.call("set_settings", project="proj", changes={
            "roles.implementer": "Foundry-Kilo-Local", "review.max_diff_bytes": n})["ok"]
        st.deploy("proj", st.draft("proj")["etag"], "by hand", "boss")
    ctx = OD.Ctx(eng, "asker", [], ["operator"], OD.DOOR, "t")
    calls = [eng.validate_call({"id": i, "tool": n, "args": {"project": "proj", **a}}, ctx)[0]
             for i, n, a in (("c1", "rollback_settings", {"rev": 1}), ("c2", "deploy_settings", {}))]
    assert all(calls)
    cid = eng._make_confirm(ctx, calls)
    was, wrote = eng._apply_router_doc, []

    async def slow(*a, **k):
        if written_meanwhile and not wrote:
            wrote.append(door.eng.svc.automation.draft("proj"))
            doc = json.loads(json.dumps(wrote[0]["doc"]))
            doc["settings"]["review"]["max_diff_bytes"] = 9000
            st._write_draft("proj", doc, wrote[0]["base_rev"], "somebody")
        return await was(*a, **k)
    monkeypatch.setattr(eng, "_apply_router_doc", slow)
    s, h = door.login()
    back, deploy = s.post(f"/control/api/chat/owner/cards/{cid}", headers=h,
                          json={"decision": "confirm"}).json()["results"]
    assert back["ok"], back
    assert deploy["ok"] is not written_meanwhile, deploy
    if written_meanwhile:
        assert wrote and "the draft changed" in deploy["error"]
    assert st.deployed("proj")["doc"]["settings"]["review"]["max_diff_bytes"] == 1000


def test_a_card_that_starts_some_tracks_shows_those(door):  # noqa: F811
    door.on()
    door.svc.automation.draft("proj")
    door.svc.db.execute(
        "INSERT INTO cc_actions (action_id, kind, project_id, status, result, created_ts) "
        "VALUES ('act-2','tracks_propose','proj','applied',?,1)",
        (json.dumps({"plan_id": "trp-1", "tracks": [{"name": "a", "sprints": ["S-1"]},
                                                    {"name": "b", "sprints": ["S-2"]}]}),))
    card = _card(door, door.call("track_start", project="proj", plan_id="trp-1", names=["b"]))
    assert [t["name"] for t in card["preview"]["plan"]["tracks"]] == ["b"]
    card = _card(door, door.call("track_start", project="proj", plan_id="trp-1"))
    assert [t["name"] for t in card["preview"]["plan"]["tracks"]] == ["a", "b"]
    r = door.call("track_start", project="proj", plan_id="trp-1", names=["b", "c"])
    assert not r.get("ok") and "no track c; it has: a, b" in r["error"]


def _card(door, out):  # noqa: F811
    s, _ = door.login()
    cards = s.get("/control/api/chat/owner").json()["cards"]
    return next(c for c in cards if c["confirm_id"] == out["card"])["calls"][0]


def test_a_door_card_holds_every_row_and_every_argument(door, monkeypatch):  # noqa: F811
    door.on()
    st = door.svc.automation
    st.draft("proj")
    rows = [{"path": f"role_rules.implementer.bash.r{i:03}", "op": "added", "from": None, "to": "allow", "apply": "next_session"}
            for i in range(150)]
    monkeypatch.setattr(st, "diff", lambda *a, **k: {"changes": list(rows)})
    call = _card(door, door.call("deploy_settings", project="proj"))
    assert [c["path"] for c in call["preview"]["changes"]] == [r["path"] for r in rows]
    text = "x" * 400 + " and this too"
    call = _card(door, door.call("owner_memory_add", kind="approval", text=text))
    assert call["args"]["text"] == text and text not in call["summary"]


def test_a_card_that_runs_a_plan_shows_its_steps(door):  # noqa: F811
    door.on()
    door.svc.automation.draft("proj")                            # the router knows the project
    steps = [{"kind": "cancel_task", "task_id": "T-1", "deps": [], "note": "old", "why": "a"},
             {"kind": "queue_approve", "task_id": "T-2", "deps": ["T-1"], "note": "", "why": "b"}]
    door.svc.db.execute(
        "INSERT INTO cc_actions (action_id, kind, project_id, status, result, created_ts) "
        "VALUES ('act-1','assistant_plan','proj','applied',?,1)",
        (json.dumps({"plan_id": "asp-1", "steps": steps, "warnings": ["w"]}),))
    eng, ctx = door.eng, OD.Ctx(door.eng, "asker", [], ["operator"], OD.DOOR, "t")

    def shown(**a):
        return eng._preview({"tool": "run_sprint_steps", "args": {"project": "proj", **a}}, ctx)
    p = shown(plan_id="asp-1")
    assert [(s["n"], s["kind"], s["task_id"]) for s in p["steps"]] == [
        (0, "cancel_task", "T-1"), (1, "queue_approve", "T-2")] and p["warnings"] == ["w"]
    assert [s["n"] for s in shown(plan_id="asp-1", steps=[1])["steps"]] == [1]
    # and what cannot run as shown is refused before there is a card
    assert "no proposal 'trp-9'" in door.call("track_start", project="proj", plan_id="trp-9")["error"]
    assert "no plan 'asp-2'" in door.call("run_sprint_steps", project="proj", plan_id="asp-2")["error"]
    r = door.call("run_sprint_steps", project="proj", plan_id="asp-1", steps=[5])
    assert "0 to 1" in r["error"]
    for n in ("1", 1.0, True):
        r = door.call("run_sprint_steps", project="proj", plan_id="asp-1", steps=[n])
        assert not r.get("ok") and not r.get("waiting"), (n, r)
    steps[0]["kind"] = "queue_approve"
    door.svc.db.execute("UPDATE cc_actions SET result=? WHERE action_id='act-1'",
                        (json.dumps({"plan_id": "asp-1", "steps": steps}),))
    r = door.call("run_sprint_steps", project="proj", plan_id="asp-1", steps=[1])
    assert "step 1 waits for T-1, which step 0 queues" in r["error"]
    assert door.call("run_sprint_steps", project="proj", plan_id="asp-1", steps=[0, 1])["waiting"]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_prints_values_steps_and_plans_in_full(tmp_path):
    """The page's own functions, run in node on rows as the store makes them."""
    page = (ROOT / "foundry_router/ui/static/automation.html").read_text(encoding="utf-8")

    def cut(a, b):
        return page[page.index(a):page.index(b, page.index(a))]
    long = "y" * 900 + "END"
    js = ("const esc = s => String(s ?? ''); const warnings = [];\n"
          + cut("function short(v)", "async function openDiff") + cut("function previewHtml", "function confirmHtml")
          + "const out = [previewHtml({preview: {changes: [{path: 'review.max', from: 1000, to: 2000}, "
          + "{path: 'review.text', from: null, to: %s}], note: 'a note'}}, true)," % json.dumps(long)
          + "previewHtml({preview: {steps: [{n: 3, kind: 'cancel_task', task_id: 'T-9', deps: [], note: 'why not'}]}}, true),"
          + "previewHtml({preview: {plan: {plan_id: 'trp-1', tracks: [{name: 'ux', sprints: ['UX-1']}]}}}, true),"
          + "previewHtml({preview: {changes: [{path: 'a.b', before: 'old', after: 'new'}]}}),"
          + "plainly('a\\u202eb')];\nconsole.log(JSON.stringify(out));")
    f = tmp_path / "p.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    values, steps, plan, page_rows, mark = json.loads(r.stdout)
    assert "− 1000" in values and "+ 2000" in values and long in values and "a note" in values
    assert 'value="3"' in steps and "cancel_task" in steps and "T-9" in steps and "why not" in steps
    assert "UX-1" in plan and "trp-1" in plan
    assert "− old" in page_rows and "+ new" in page_rows
    assert mark == "a\\u202eb"


def test_the_drawer_prints_the_whole_call():
    page = (ROOT / "foundry_router/ui/static/automation.html").read_text(encoding="utf-8")
    fn = page[page.index("function ownerCardHtml"):page.index("async function openOwnerDoor")]
    assert "plainly(JSON.stringify(x.args || {}, null, 1))" in fn and "previewHtml(x, true)" in fn
    assert "const val = full ? whole : short;" in page and "p.steps" in page


def test_both_sign_ins_refuse_a_mix_written_by_hand(door):  # noqa: F811
    _scopes(door, "asker", ["owner", "admin", "operator"])
    c = TestClient(door.peer, base_url="https://testserver")
    assert c.post("/control/api/login", json={"key": ASK}).status_code == 401
    _people(door)
    door.svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    assert c.post("/auth/login", json={"key": ASK}).status_code == 403
