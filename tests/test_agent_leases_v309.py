"""v0.181.309: agent assignments and leases (agent_leases.py; Roblox game factory plan 8.3,
item 2.2). The router counts each project's implementer agents per backend group; off by
default (every lease granted and recorded)."""

import time

import pytest

from foundry_automation import document as D
from foundry_router import agent_leases as AL


KEY = "coord-test-key-agent-leases"


@pytest.fixture()
def client(client, app):
    """The conftest client with a coordinator key (the orchestration scope /v1/foundry needs)."""
    # in the saved config: a settings save reloads the config from it
    def put(raw):
        raw["clients"] = list(raw.get("clients") or []) + [
            {"name": "coord", "key": KEY, "scopes": ["inference", "orchestration"]}]
    app.state.services.config_store.save(put)
    client.headers.update({"Authorization": f"Bearer {KEY}"})
    return client


def _deploy(app, project):
    d = D.empty(project)
    d["settings"]["roles"] = {"implementer": "Foundry-Kilo-Local"}
    app.state.services.automation._append(project, d, "test", "", "test")


@pytest.fixture()
def svc(app, monkeypatch):
    s = app.state.services
    _deploy(app, "animaluprising")
    _deploy(app, "crash")
    real_get = s.personas.get
    monkeypatch.setattr(s.personas, "get", lambda name: None if name == "No-Such-Persona" else (
        real_get(name) or {"enabled": True, "virtual_name": name}))
    # the persona's chain: Claude first, then local
    monkeypatch.setattr(AL, "_routes", lambda svc, persona: [("meridian", "sonnet"),
                                                             ("strata", "qwen")])

    async def usage(svc, routes):
        return dict(getattr(s, "_test_usage", {}))
    monkeypatch.setattr(AL, "_usage", usage)
    return s


def _set(client, body):
    return client.post("/admin/api/config/agent_leases", json=body)


GROUPS = [{"name": "claude", "backends": ["meridian"]}, {"name": "local", "backends": ["strata"]}]


def _ask(client, project="crash", session="s1", role="implementer"):
    return client.post("/v1/foundry/agents/lease", json={
        "project": project, "role": role, "persona": "Foundry-Implementer", "session": session})


def test_off_by_default_every_lease_is_granted_and_recorded(svc, client):
    assert svc.config_store.config.agent_leases.enforce is False
    _set(client, {"groups": GROUPS})
    r = _ask(client).json()
    assert r["granted"] and r["enforced"] is False and r["group"] == "claude"
    assert "enforce is off" in r["reason"]
    v = client.get("/admin/api/agent-assignments").json()
    assert [x["session"] for x in v["leases"]] == ["s1"]
    # asked again for the same session: the same lease
    assert _ask(client).json()["lease_id"] == r["lease_id"]
    # a reviewer does not take an agent
    rv = _ask(client, session="r1", role="reviewer").json()
    assert rv["granted"] and rv["counted"] is False and "lease_id" not in rv


def test_enforced_counts_wait_release_and_fall_to_the_next_group(svc, client):
    r = _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "crash", "group": "claude", "count": 1}]})
    assert r.status_code == 200, r.text
    a = _ask(client, session="s1").json()
    assert a["granted"] and a["enforced"] and a["group"] == "claude"
    b = _ask(client, session="s2").json()
    assert not b["granted"] and b["wait"] and b["holders"][0]["session"] == "s1"
    assert "claude: 1 of 1" in b["reason"]
    # a second assignment in the chain's next group: s2 gets a local agent
    _set(client, {"assignments": [{"project": "crash", "group": "claude", "count": 1},
                                  {"project": "crash", "group": "local", "count": 1}]})
    b = _ask(client, session="s2").json()
    assert b["granted"] and b["group"] == "local"
    c = _ask(client, session="s3").json()
    assert not c["granted"] and c["wait"]
    client.post(f"/v1/foundry/agents/lease/{a['lease_id']}/release")
    assert _ask(client, session="s3").json()["group"] == "claude"


def test_no_assignment_refuses_with_a_plain_reason(svc, client):
    _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "animaluprising", "group": "claude", "count": 1}]})
    r = _ask(client, project="crash").json()
    assert not r["granted"] and r["wait"] is False
    assert r["reason"].startswith("no assigned backend can serve Foundry-Implementer for crash")


def test_renew_and_expiry(svc, client):
    _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "lease_seconds": 60,
                  "assignments": [{"project": "crash", "group": "claude", "count": 1}]})
    a = _ask(client, session="s1").json()
    r = client.post(f"/v1/foundry/agents/lease/{a['lease_id']}/renew").json()
    assert r["ok"] and r["expires_ts"] >= a["expires_ts"]
    svc.db.execute("UPDATE agent_leases SET expires_ts=? WHERE id=?", (time.time() - 1,
                                                                      a["lease_id"]))
    assert _ask(client, session="s2").json()["granted"]          # the expired one freed itself
    r = client.post(f"/v1/foundry/agents/lease/{a['lease_id']}/renew")
    assert r.status_code == 409 and r.json()["code"] == "ended"


def test_the_lower_count_applies_over_the_usage_percent(svc, client):
    _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "crash", "group": "claude", "count": 2, "low_count": 1, "low_over_pct": 75}]})
    svc._test_usage = {"meridian": {"accounts": [{"windows": [
        {"used": 80}, {"used": 99, "applies": False}]}]}}
    assert _ask(client, session="s1").json()["granted"]
    b = _ask(client, session="s2").json()
    assert not b["granted"] and "lower count: usage 80% >= 75%" in b["reason"]
    svc._test_usage = {"meridian": {"accounts": [{"windows": [{"used": 50}]}]}}
    assert _ask(client, session="s2").json()["granted"]


def test_the_settings_post_checks_and_filters(svc, client):
    r = _set(client, {"groups": GROUPS, "assignments": [
        {"project": "crash", "group": "gpt", "count": 1}]})
    assert r.status_code == 400 and "no group named gpt" in r.json()["error"]
    r = _set(client, {"groups": GROUPS + [{"name": "claude", "backends": []}]})
    assert r.status_code == 400 and "unique" in r.json()["error"]
    r = _set(client, {"groups": GROUPS, "assignments": [
        {"project": "crash", "group": "claude", "count": 1},
        {"project": "crash", "group": "claude", "count": 2}]})
    assert r.status_code == 400 and "one assignment per project and group" in r.json()["error"]
    # enforce on while animaluprising has no assignment: confirm first
    r = _set(client, {"enforce": True, "groups": GROUPS, "assignments": [
        {"project": "crash", "group": "claude", "count": 1}]})
    assert r.status_code == 409 and r.json()["zero"] == ["animaluprising"]
    assert svc.config_store.config.agent_leases.enforce is False
    r = _set(client, {"enforce": True, "confirm_zero": True, "something": "else",
                      "groups": GROUPS, "assignments": [
                          {"project": "crash", "group": "claude", "count": 1}]})
    assert r.status_code == 200
    cfg = svc.config_store.config.agent_leases
    assert cfg.enforce and [g.name for g in cfg.groups] == ["claude", "local"]
    assert "something" not in svc.config_store.raw.get("agent_leases", {})
    assert "animaluprising has no assignment" in " ".join(r.json()["warnings"])


def test_the_default_config_writes_nothing(svc, client):
    assert "agent_leases" not in svc.config_store.raw
    r = _set(client, {"enforce": False})
    assert r.status_code == 200 and "agent_leases" not in svc.config_store.raw


def test_the_page_is_wired():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
            / "index.html").read_text(encoding="utf-8")
    for needle in ('"Agent assignments": tabAgentAssignments', "async function tabAgentAssignments",
                   'api("agent-assignments")', "config/agent_leases", "confirm_zero"):
        assert needle in html, needle


def test_a_count_of_zero_refuses_and_a_lower_count_of_zero_waits(svc, client):
    _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "crash", "group": "claude", "count": 0}]})
    r = _ask(client).json()
    assert not r["granted"] and r["wait"] is False and "no assigned backend" in r["reason"]
    _set(client, {"assignments": [{"project": "crash", "group": "claude", "count": 1,
                                   "low_count": 0, "low_over_pct": 75}], "confirm_zero": True})
    svc._test_usage = {"meridian": {"accounts": [{"windows": [{"used": 90}]}]}}
    r = _ask(client).json()
    assert not r["granted"] and r["wait"] is True and "lower count" in r["reason"]
    # a rolled-over window is not current: the full count again
    svc._test_usage = {"meridian": {"accounts": [{"windows": [{"used": 90, "rolled_over": True}]}]}}
    assert _ask(client).json()["granted"]


def test_a_missing_persona_and_a_chain_that_cannot_serve(svc, client, monkeypatch):
    _set(client, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "crash", "group": "claude", "count": 1}]})
    r = client.post("/v1/foundry/agents/lease", json={
        "project": "crash", "persona": "No-Such-Persona", "session": "s9"}).json()
    assert not r["granted"] and r["wait"] is False and "does not exist" in r["reason"]
    monkeypatch.setattr(svc.personas, "get", lambda name: {"enabled": True, "virtual_name": name})
    monkeypatch.setattr(AL, "_routes", lambda svc, persona: [])        # every backend down
    r = _ask(client).json()
    assert not r["granted"] and r["wait"] is True and "can serve right now" in r["reason"]
    # no persona named: any group the project has a row in
    r = client.post("/v1/foundry/agents/lease", json={"project": "crash", "session": "s8"}).json()
    assert r["granted"] and r["group"] == "claude"


def test_confirm_when_a_save_with_enforce_on_cuts_a_project_to_zero(svc, client):
    both = [{"project": "crash", "group": "claude", "count": 1},
            {"project": "animaluprising", "group": "claude", "count": 1}]
    assert _set(client, {"enforce": True, "groups": GROUPS, "assignments": both}).status_code == 200
    r = _set(client, {"assignments": both[:1]})
    assert r.status_code == 409 and r.json()["zero"] == ["animaluprising"]
    assert _set(client, {"assignments": both[:1], "confirm_zero": True}).status_code == 200


def test_the_lower_count_comes_with_its_percent_and_is_not_higher(svc, client):
    r = _set(client, {"groups": GROUPS, "assignments": [
        {"project": "crash", "group": "claude", "count": 1, "low_count": 1}]})
    assert r.status_code == 400 and "together" in r.json()["error"]
    r = _set(client, {"groups": GROUPS, "assignments": [
        {"project": "crash", "group": "claude", "count": 1, "low_count": 2, "low_over_pct": 75}]})
    assert r.status_code == 400 and "not be above" in r.json()["error"]


def test_view_capacity_warnings_and_the_router_document(svc, client, monkeypatch):
    monkeypatch.setattr(svc.ledger, "backend_streams", lambda: [
        {"backend": "strata", "streams_allowed": 2}, {"backend": "meridian", "streams_allowed": None}])
    _set(client, {"groups": GROUPS + [{"name": "ghost", "backends": ["nope"]}], "assignments": [
        {"project": "crash", "group": "local", "count": 3},
        {"project": "elsewhere", "group": "claude", "count": 1}]})
    v = client.get("/admin/api/agent-assignments").json()
    cap = {g["name"]: g["capacity"] for g in v["groups"]}
    assert cap["local"] == 2 and cap["claude"] is None
    assert "_router" not in v["projects"] and set(v["projects"]) == {"animaluprising", "crash"}
    w = " | ".join(v["warnings"])
    assert "group local: the assignments add up to 3, its backends run 2 at once" in w
    assert "elsewhere: no project with that id is deployed" in w
    assert "_router" not in w


def test_admin_release_and_a_key_for_another_project(svc, client, monkeypatch):
    _set(client, {"groups": GROUPS})
    a = _ask(client).json()
    r = client.post(f"/admin/api/agent-assignments/leases/{a['lease_id']}/release")
    assert r.status_code == 200
    assert client.get("/admin/api/agent-assignments").json()["leases"] == []
    b = _ask(client, session="s2").json()
    svc.config_store.save(lambda raw: raw["clients"].append({
        "name": "au-only", "key": "au-only-key", "scopes": ["orchestration"],
        "projects": ["animaluprising"]}))
    au = {"Authorization": "Bearer au-only-key"}
    r = client.post("/v1/foundry/agents/lease", headers=au, json={
        "project": "crash", "persona": "P", "session": "s3"})
    assert r.status_code == 403
    assert client.post(f"/v1/foundry/agents/lease/{b['lease_id']}/renew", headers=au).status_code == 403
    assert client.post(f"/v1/foundry/agents/lease/{b['lease_id']}/release", headers=au).status_code == 403
    # role names are not case sensitive
    r = client.post("/v1/foundry/agents/lease", json={
        "project": "crash", "role": "Implementer", "persona": "P", "session": "s4"}).json()
    assert "lease_id" in r
