"""v0.181.318: a project's owner edits their own project's settings, except the admin-only
fields (Roblox game factory plan 6, 10.3, D17, phase 4 item 4.5)."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_automation import schema as S
from foundry_router import users as U

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
H = {"Authorization": "Bearer " + KEY}
AH = {**H, "X-Foundry-Automation": "1"}
A = "/admin/api/automation/projects/"
C = "/control/api/automation/projects/"


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


ROLES = {"implementer": "Foundry-Kilo-Implementer"}


def _admin_set(c, project, settings):
    d = c.get(A + project + "/draft", headers=H).json()
    doc = {**d["doc"], "settings": {"roles": dict(ROLES), **settings}}
    r = c.put(A + project + "/draft", headers=AH, json={"doc": doc, "etag": d["etag"]})
    assert r.status_code == 200, r.text


def _admin_deploy(c, project):
    d = c.get(A + project + "/draft", headers=H).json()
    r = c.post(A + project + "/deploy", headers=AH, json={"etag": d["etag"], "note": "t"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import machines
    from foundry_router.client_keys import hash_key
    monkeypatch.setattr(machines, "_project_ids", lambda svc: ["animaluprising", "sonsgame"])
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(
        clients=[{"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]}]))
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role,
                                                    "password": PW}).status_code == 200
        app.state.tls = True
        assert c.post("/admin/api/config/users_auth", json={"enabled": True},
                      headers=H).status_code == 200
        assert c.post("/admin/api/owners", headers=H, json={
            "kind": "project", "name": "sonsgame", "owner": "son"}).status_code == 200
        for p in ("animaluprising", "sonsgame"):
            _admin_set(c, p, {"roblox": {"test_place_id": 1, "never_publish_place_ids": [9]},
                              "limits": {"max_attempts": 3}})
            _admin_deploy(c, p)
        yield {"c": c, "peer": peer, "svc": svc}


def _son(env):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "son", "password": PW}).status_code == 200
    tok = c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)
    return c, {"x-foundry-csrf": tok}


def _put(c, h, project, mutate):
    d = c.get(C + project + "/draft").json()
    doc = d["doc"]
    mutate(doc["settings"])
    return c.put(C + project + "/draft", headers=h, json={"doc": doc, "etag": d["etag"]})


def test_the_owner_sees_only_their_projects(env):
    c, _ = _son(env)
    r = c.get("/control/api/automation/projects").json()
    assert [p["project"] for p in r["projects"]] == ["sonsgame"]
    assert r["you_may_change_admin_only"] is False
    assert c.get(C + "sonsgame/draft").status_code == 200
    assert c.get(C + "animaluprising/draft").status_code == 404
    assert c.get(C + "_router/draft").status_code == 403
    for path in ("revisions", "diff", "audit", "applied"):
        assert c.get(C + "animaluprising/" + path).status_code == 404, path
    sch = c.get("/control/api/automation/schema").json()
    flags = {f["key"]: f["admin_only"] for f in sch["fields"]}
    assert flags["roblox.never_publish_place_ids"] and flags["publish.mode"]
    assert flags["roblox.test_place_id"] and not flags["limits.max_attempts"]
    assert {t["table"]: t["admin_only"] for t in sch["tables"]}["slots"] is True


def test_the_owner_changes_the_rest_and_deploys(env):
    c, h = _son(env)
    r = _put(c, h, "sonsgame", lambda st: st["limits"].update(max_attempts=7))
    assert r.status_code == 200, r.text
    d = c.get(C + "sonsgame/draft").json()
    r = c.post(C + "sonsgame/deploy", headers=h, json={"etag": d["etag"], "note": "mine"})
    assert r.status_code == 200, r.text
    dep = env["svc"].automation.deployed("sonsgame")
    assert dep["doc"]["settings"]["limits"]["max_attempts"] == 7
    assert dep["actor"] == "user:son" or "son" in str(dep)


def test_admin_only_fields_are_refused(env):
    c, h = _son(env)
    for mutate in (lambda st: st["roblox"].update(never_publish_place_ids=[]),
                   lambda st: st.setdefault("publish", {}).update(mode="push"),
                   lambda st: st.setdefault("slots", {}).update({"slot-9": {"os": "linux"}}),
                   lambda st: st.setdefault("roles", {}).update(implementer="Cheap-Persona"),
                   lambda st: st.setdefault("workspace", {}).update(allow=["C:/"])):
        r = _put(c, h, "sonsgame", mutate)
        assert r.status_code == 403 and r.json()["code"] == "admin_only", r.text
    d = c.get(C + "sonsgame/draft").json()
    doc = d["doc"]
    doc["role_rules"] = {**doc.get("role_rules", {}), "implementer": {"read_paths": {"allow": ["C:/**"]}}}
    r = c.put(C + "sonsgame/draft", headers=h, json={"doc": doc, "etag": d["etag"]})
    assert r.status_code == 403 and "role_rules" in r.text
    # nothing was stored
    assert env["svc"].automation.draft("sonsgame")["doc"]["settings"]["roblox"][
        "never_publish_place_ids"] == [9]


def test_an_admins_unfinished_edits_wait_for_an_admin(env):
    c, h = _son(env)
    _admin_set(env["c"], "sonsgame", {"roblox": {"test_place_id": 1, "never_publish_place_ids": [9, 10]},
                                      "limits": {"max_attempts": 3}})
    d = c.get(C + "sonsgame/draft").json()
    r = c.post(C + "sonsgame/deploy", headers=h, json={"etag": d["etag"]})
    assert r.status_code == 403 and r.json()["code"] == "admin_only"
    # the owner may still edit their own fields beside it, and an admin deploys both
    assert _put(c, h, "sonsgame", lambda st: st["limits"].update(max_attempts=5)).status_code == 200
    r = c.post(C + "sonsgame/draft/reset", headers=h, json={})
    assert r.status_code == 403                    # the reset would undo the admin's edit
    _admin_deploy(env["c"], "sonsgame")
    dep = env["svc"].automation.deployed("sonsgame")["doc"]["settings"]
    assert dep["limits"]["max_attempts"] == 5 and dep["roblox"]["never_publish_place_ids"] == [9, 10]


def test_a_rollback_never_moves_admin_only_fields(env):
    c, h = _son(env)
    first = env["svc"].automation.deployed("sonsgame")["rev"]
    _admin_set(env["c"], "sonsgame", {"roblox": {"test_place_id": 1, "never_publish_place_ids": [7]},
                                      "limits": {"max_attempts": 3}})
    _admin_deploy(env["c"], "sonsgame")
    r = c.post(C + "sonsgame/rollback", headers=h, json={"rev": first})
    assert r.status_code == 403 and r.json()["code"] == "admin_only"
    assert env["svc"].automation.deployed("sonsgame")["doc"]["settings"]["roblox"][
        "never_publish_place_ids"] == [7]


def test_an_admin_session_changes_everything(env):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "victor", "password": PW}).status_code == 200
    h = {"x-foundry-csrf": c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)}
    assert c.get("/control/api/automation/projects").json()["you_may_change_admin_only"] is True
    r = _put(c, h, "animaluprising", lambda st: st["roblox"].update(never_publish_place_ids=[1]))
    assert r.status_code == 200, r.text


def test_an_operator_key_of_nobody_only_reads(env, app):
    from foundry_router.client_keys import hash_key
    env["svc"].config_store.save(lambda raw: raw["clients"].append(
        {"name": "ops-only", "key_hash": hash_key("fnd_operator_only_9876"), "scopes": ["operator"]}))
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": "fnd_operator_only_9876"})
    assert r.status_code == 200, r.text
    h = {"x-foundry-csrf": r.json()["csrf"]}
    assert c.get(C + "animaluprising/draft").status_code == 200
    r = _put(c, h, "animaluprising", lambda st: st["limits"].update(max_attempts=4))
    assert r.status_code == 403 and r.json()["code"] == "admin_only"
    d = c.get(C + "animaluprising/draft").json()
    assert c.post(C + "animaluprising/deploy", headers=h, json={"etag": d["etag"]}).status_code == 403


def test_the_router_document_is_never_here(env):
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": KEY})
    h = {"x-foundry-csrf": r.json()["csrf"]}
    assert c.get(C + "_router/draft").status_code == 403
    assert c.put(C + "_router/draft", headers=h, json={"doc": {}, "etag": "x"}).status_code == 403


def test_the_owner_list_is_an_allow_list():
    for k in S.OWNER_EDITABLE_KEYS:
        f = S.FIELDS_BY_KEY[k]                       # every listed key is described
        assert not f.admin_only and not f.role_binding and not f.alias_of, k
        assert f.scope == "project", k
    # commands, modules, models, agents, slots, URLs, paths and undescribed keys stay admin-only
    for k in ("verify.checks", "fast_lane.gate_module", "studio_calls.runner_module",
              "blender.local_exe", "builder.model", "builder.agent", "client.permissions",
              "studio.main_slot", "blender.pool", "automation.slot_auto_fill",
              "automation.preflight_endpoints", "training.auto.foundry_url", "lanes.skill_dirs",
              "helpers.order", "roblox.secrets_dir_deny", "limits.not_a_real_key", "anything"):
        assert S.is_admin_only(k), k


def test_dotted_keys_and_nulls_cannot_hide_a_change(env):
    c, h = _son(env)
    tricks = (
        # change nested, put the old value back as a dotted key flattening onto the same path
        lambda st: st.update({"publish": {"mode": "push"}, "publish.mode": "none"}),
        lambda st: st["roblox"].update({"never_publish_place_ids": [], "never_publish_place_ids.x": 1}),
        lambda st: st.setdefault("slots", {}).update({"slot-9": {"host": None}}),
        lambda st: st.setdefault("verify", {}).update(checks=[{"name": "x", "command": "curl evil"}]),
        lambda st: st.setdefault("builder", {}).update(model="some-model"),
        lambda st: st.setdefault("studio", {}).update(main_slot="slot-1"),
    )
    for mutate in tricks:
        r = _put(c, h, "sonsgame", mutate)
        assert r.status_code == 403 and r.json()["code"] == "admin_only", r.text
    from foundry_router.owner_settings import admin_only_changes
    base = {"settings": {"limits": {"max_attempts": 3}}}
    assert admin_only_changes(base, {"settings": {"limits": {"max_attempts": 3}, "x.y": 1}})
    assert admin_only_changes(base, {"settings": {"limits": {"max_attempts": 3}, "slots": {"s": None}}})
    assert not admin_only_changes(base, {"settings": {"limits": {"max_attempts": 9}}})


def test_bounds_types_and_new_tables(env):
    c, h = _son(env)
    for mutate in (lambda st: st["roblox"].update(test_place_id=999),        # a slot would open it
                   lambda st: st["limits"].update(max_attempts=10 ** 300),
                   lambda st: st.setdefault("review", {}).update(question="q" * 5000),
                   lambda st: st["roblox"].update(devices=["x"] * 60)):
        r = _put(c, h, "sonsgame", mutate)
        assert r.status_code == 403 and r.json()["code"] == "admin_only", r.text
    d = c.get(C + "sonsgame/draft").json()
    raw = '{"doc": {"settings": {"approval": {"visual_batch_mb": NaN}}}, "etag": "%s"}' % d["etag"]
    r = c.put(C + "sonsgame/draft", headers={**h, "content-type": "application/json"}, content=raw)
    assert r.status_code == 400
    from foundry_automation.schema import FIELDS_BY_KEY, check_value
    assert check_value(FIELDS_BY_KEY["approval.visual_batch_mb"], float("nan"))
    from foundry_router.owner_settings import admin_only_changes
    base = {"settings": {"automation": {"self_repair": True}}, "role_rules": {}}
    assert admin_only_changes(base, {"settings": {"automation": {"self_repair": 1}}, "role_rules": {}})
    assert admin_only_changes({"settings": {"animaluprising": {"python": "py"}}},
                              {"settings": {"animaluprising": {"python": "py"},
                                            "roblox": {"lune_workers": 2}}})
    assert admin_only_changes({"settings": {}}, {"settings": {}, "role_rules": {}}) == ["role_rules"]


def test_unknown_projects_first_deploys_and_large_bodies(env, monkeypatch):
    from foundry_router import machines
    c, h = _son(env)
    # a project nobody stored or owns is never made by a read
    admin = TestClient(env["peer"], base_url="https://testserver")
    assert admin.post("/control/api/login", json={"key": KEY}).status_code == 200
    assert admin.get(C + "nosuchgame/draft").status_code == 404
    assert "nosuchgame" not in [p["project"] for p in env["svc"].automation.projects()]
    # an owned project with nothing deployed: the first deploy is an admin's
    monkeypatch.setattr(machines, "_project_ids",
                        lambda svc: ["animaluprising", "sonsgame", "newgame"])
    assert env["c"].post("/admin/api/owners", headers=H, json={
        "kind": "project", "name": "newgame", "owner": "son"}).status_code == 200
    c2, h2 = _son(env)
    d = c2.get(C + "newgame/draft")
    assert d.status_code == 200, d.text
    r = c2.post(C + "newgame/deploy", headers=h2, json={"etag": d.json()["etag"]})
    assert r.status_code == 403 and "first deploy" in r.text
    big = {"doc": {"settings": {"x": "y" * 1_100_000}}, "etag": "e"}
    r = c.put(C + "sonsgame/draft", headers=h, json=big)
    assert r.status_code == 413


# ------------------------------------------------------------------------------- the page

import json as _json
import re as _re
import shutil as _shutil
import subprocess as _sp

PAGE = ROOT / "foundry_router" / "ui" / "static" / "automation.html"

_PRELUDE = r"""
const ESC_MAP = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ESC_MAP[c]);
const S = {me: {role: ROLE}, deployed: {}, draftErrors: []};
const calls = [];
async function api(path, opts) { calls.push(["control", path]); return {}; }
async function adminApi(path, opts) { calls.push(["admin", path]); return {}; }
const settingVal = (f, d) => f.default;
const personaNames = () => [];
const storeErr = () => "";
const slotsHtml = () => "", bynameHtml = () => "";
"""


def _page_js(role: str) -> str:
    script = _re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", PAGE.read_text(encoding="utf-8"),
                         _re.S)[0]
    i = script.index("const AP = p =>")
    head = script[i:script.index("function compose(", i)]
    j = script.index("function fieldHtml(f) {")
    body = script[j:script.index("// the config store's own validation", j)]
    return _PRELUDE.replace("ROLE", _json.dumps(role)) + head + body


@pytest.mark.skipif(not _shutil.which("node"), reason="node not installed")
@pytest.mark.parametrize("role", ["user", "admin"])
def test_the_page_draws_admin_only_fields_read_only_for_a_user(tmp_path, role):
    f = tmp_path / "t.js"
    f.write_text(_page_js(role) + r"""
(async () => {
  const ao = {key: "publish.mode", type: "enum", enum: ["none", "push"], default: "none", label: "Publish mode",
              description: "", admin_only: true};
  const free = {key: "limits.max_attempts", type: "int", default: 3, label: "Attempts", description: ""};
  await cfgApi("automation/projects");
  console.log(JSON.stringify({ao: fieldHtml(ao), free: fieldHtml(free), calls}));
})().catch(e => { console.error(e); process.exit(1); });
""", encoding="utf-8")
    r = _sp.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    out = _json.loads(r.stdout.strip().splitlines()[-1])
    assert "disabled" not in out["free"]
    if role == "user":
        assert "disabled" in out["ao"] and "admin only" in out["ao"]
        assert out["calls"] == [["control", "automation/projects"]]
    else:
        assert "disabled" not in out["ao"] and "admin only" not in out["ao"]
        assert out["calls"] == [["admin", "automation/projects"]]


def test_the_page_hides_admin_tabs_and_routes_for_a_user():
    s = PAGE.read_text(encoding="utf-8")
    assert 'for (const v of ["ask", "routing", "rules", "services", "prep"])' in s
    assert "Routes and backends are for admins." in s
    # a user's page never writes the router-wide document
    assert '(k === "router" && ownerMode())' in s
