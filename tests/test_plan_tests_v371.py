"""v0.181.371: tests the Roblox game factory plan asked for ("Test strategy") and nobody had
written: two real coordinators on one router's leases, the old project's secrets after a slot
moved, and the host half of the kit template's tools/gate.ps1."""
from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from foundry_router import agent_leases as RL
from foundry_router import slot_pool as SP
from tests.test_roblox_kit_template import render
from tests.test_slot_pool_v307 import _beat, _deploy
from tests.win_ps import SHELLS

PASS = "correct horse battery staple"


# ------------------------------------------------------------------ two coordinators, one router

GROUPS = [{"name": "claude", "backends": ["meridian"]}, {"name": "local", "backends": ["strata"]}]


@pytest.fixture()
def router(app, client, monkeypatch):
    s = app.state.services
    for p in ("animaluprising", "crash"):
        _deploy(app, p)
    monkeypatch.setattr(s.personas, "get", lambda name: {"enabled": True, "virtual_name": name})
    monkeypatch.setattr(RL, "_routes", lambda svc, persona: [("meridian", "sonnet"),
                                                             ("strata", "qwen")])

    async def usage(svc, routes):
        return {}
    monkeypatch.setattr(RL, "_usage", usage)

    def put(raw):
        raw["clients"] = list(raw.get("clients") or []) + [
            {"name": "coord-a", "key": "coord-a-test-key", "scopes": ["orchestration"],
             "projects": ["animaluprising"]},
            {"name": "coord-b", "key": "coord-b-test-key", "scopes": ["orchestration"],
             "projects": ["crash"]}]
    s.config_store.save(put)
    return s


class Coordinator:
    """One coordinator: its own state database, its own key, the real client and lease code. Only
    the socket is the test's: the client's request goes into the router app."""

    def __init__(self, tmp_path, http, name, key, project):
        from foundry_coordinator.adapters.foundry import FoundryClient, FoundryError
        from foundry_coordinator.store import Store

        class Wire(FoundryClient):
            def _req(self, method, path, body=None, query=None, timeout=None, headers=None):
                r = http.request(method, path, json=body, params=query,
                                 headers={"Authorization": f"Bearer {self.key}"})
                if r.status_code >= 400:
                    raise FoundryError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
                return r.json(), dict(r.headers)
        self.eng = SimpleNamespace(store=Store(str(tmp_path / f"{name}.sqlite")))
        self.P = SimpleNamespace(id=project, foundry=Wire("http://router", key))

    def start(self, tid):
        from foundry_coordinator import agent_lease as AL
        self.eng.store.approve(self.P.id, tid, [], "test")
        lid = AL.ask(self.eng, self.P, tid, "a1", "implementer", "Foundry-Implementer")
        self.eng.store.add_session(f"k-{tid}", self.P.id, tid, "a1", "implementer", "implement",
                                   1, "k", "P")
        self.eng.store.update_task(self.P.id, tid, session_id=f"k-{tid}", state="IMPLEMENTING")
        return lid

    def tick(self, stale=False):
        from foundry_coordinator import agent_lease as AL
        AL._LAST_TICK.clear()
        if stale:
            for t in self.eng.store.tasks(self.P.id):
                lease = (t.get("data") or {}).get(AL.KEY)
                if lease:
                    self.eng.store.merge_data(self.P.id, t["task_id"],
                                              **{AL.KEY: {**lease, "renewed": 0}})
        AL.tick(self.eng, self.P)


def _live(svc):
    return svc.db.query("SELECT project, session FROM agent_leases WHERE released_ts IS NULL "
                        "AND expires_ts>strftime('%s','now') ORDER BY session")


def test_two_coordinators_never_hold_more_agents_than_were_given(router, client, tmp_path):
    from foundry_coordinator import agent_lease as AL
    AL._NO_ROUTER.clear()
    client.headers.pop("Authorization", None)
    r = client.post("/admin/api/config/agent_leases", json={
        "enforce": True, "groups": GROUPS, "confirm_zero": True, "lease_seconds": 60,
        "assignments": [{"project": "animaluprising", "group": "claude", "count": 1},
                        {"project": "crash", "group": "claude", "count": 1},
                        {"project": "crash", "group": "local", "count": 1}]})
    assert r.status_code == 200, r.text
    a = Coordinator(tmp_path, client, "a", "coord-a-test-key", "animaluprising")
    b = Coordinator(tmp_path, client, "b", "coord-b-test-key", "crash")
    assert a.start("A1") and b.start("B1") and b.start("B2")
    for who, tid in ((a, "A2"), (b, "B3")):
        with pytest.raises(AL.AgentWait):
            who.start(tid)
    assert [(x["project"], x["session"]) for x in _live(router)] == [
        ("animaluprising", "A1:a1"), ("crash", "B1:a1"), ("crash", "B2:a1")]
    # A never gets B's free agent, and B's key cannot ask in A's name
    b.eng.store.update_session("k-B1", status="ended", ended_ts=1.0)
    b.tick()
    with pytest.raises(AL.AgentWait):
        a.start("A2")
    assert b.start("B3")
    r = client.post("/v1/foundry/agents/lease", json={
        "project": "animaluprising", "role": "implementer", "persona": "P", "session": "x"},
        headers={"Authorization": "Bearer coord-b-test-key"})
    assert r.status_code == 403
    # coordinator A dies: its lease runs out by itself, while B's tick keeps B's
    router.db.execute("UPDATE agent_leases SET expires_ts=strftime('%s','now')+1 "
                      "WHERE released_ts IS NULL")
    b.tick(stale=True)
    router.db.execute("UPDATE agent_leases SET expires_ts=1 WHERE project='animaluprising'")
    assert {x["project"] for x in _live(router)} == {"crash"} and len(_live(router)) == 2
    again = Coordinator(tmp_path, client, "a2", "coord-a-test-key", "animaluprising")
    assert again.start("A9")


# ------------------------------------------------------------------ a moved slot's secrets

def test_a_moved_slot_cannot_read_the_old_projects_secrets(app, client, monkeypatch):
    monkeypatch.setattr(SP, "RUN_INLINE", True)
    svc = app.state.services
    _deploy(app, "animaluprising")
    _deploy(app, "crashmageddon", {"test_place_id": 333, "test_universe_id": 444})
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-2", "ip": "192.168.0.52",
        "place_link": "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:111+universeId:222"})
    assert r.status_code == 200, r.text
    assert client.post("/admin/api/secrets/init", json={"passphrase": PASS}).status_code == 200
    for g, v in (("animaluprising", "value-of-the-old-game"), ("crashmageddon", "value-of-the-new")):
        assert client.put(f"/admin/api/secrets/{g}/OPEN_CLOUD_KEY",
                          json={"value": v}).status_code == 200
    r = client.post("/admin/api/setup/clients", json={
        "name": "slot-2", "scopes": ["secrets"], "projects": ["animaluprising"],
        "slots": ["slot-2"]})
    assert r.status_code == 200, r.text
    key = r.json()["key"]

    def pull(project):
        return client.get(f"/v1/foundry/secrets/bundle?project={project}&slot=slot-2",
                          headers={"Authorization": f"Bearer {key}"})
    assert [s["value"] for s in pull("animaluprising").json()["secrets"]] == [
        "value-of-the-old-game"]
    assert pull("crashmageddon").status_code == 403
    # the move, through the old project's coordinator
    assert client.post("/admin/api/machines/slot-2/assign",
                       json={"project": "crashmageddon"}).status_code == 200
    _beat(svc, "animaluprising")
    act = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(act["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"
    old = pull("animaluprising")
    assert old.status_code == 403 and "value-of-the-old-game" not in old.text
    # nor by asking for no project, or in another slot's name
    assert "value-of-the-old-game" not in client.get(
        "/v1/foundry/secrets/bundle?slot=slot-2",
        headers={"Authorization": f"Bearer {key}"}).text
    assert client.get("/v1/foundry/secrets/bundle?project=crashmageddon&slot=slot-1",
                      headers={"Authorization": f"Bearer {key}"}).status_code == 403
    assert [s["value"] for s in pull("crashmageddon").json()["secrets"]] == ["value-of-the-new"]


# ------------------------------------------------------------------ the template's gate, host half

PWSH = SHELLS[0] if SHELLS else ""


def _git(root, *a):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "core.autocrlf=false", *a], cwd=root, capture_output=True,
                       text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.mark.skipif(not PWSH, reason="no PowerShell on Windows")
@pytest.mark.parametrize("studio_sync", ["rojo", "mcp_push"])
def test_the_templates_gate_runs_its_host_half(tmp_path, studio_sync):
    root = render(tmp_path / "game", studio_sync, False)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    f = "src/server/Services/SampleService.lua"
    assert (root / f).is_file()

    def gate(*extra):
        r = subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            "tools/gate.ps1", "-Sprint", "SAMPLE-1", "-Files", f, "-Suites",
                            "SampleService", *extra], cwd=root, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=400)
        p = root / "docs" / "progress" / "SAMPLE-1_gate_verdicts.json"
        return r, json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    r, v = gate("-Regression", "none", "-Tier", "A")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert v["headSha"] == _git(root, "rev-parse", "HEAD") and v["tier"] == "A"
    bad = [k for k, x in v.items() if x is False]
    log = (root / "docs/progress/SAMPLE-1_EVIDENCE_RAW.log").read_text(encoding="utf-8")
    # without lune on this machine its two steps fail and say so; every other step passes
    assert bad == ([] if shutil.which("lune") else ["lune", "lune negative control"]), log[-4000:]
    assert {"HEAD", "clean tree", "index suites", "crlf", "hash expect", "NEXT"} <= set(v)
    expect = json.loads((root / "docs/progress/SAMPLE-1_gate_expect.json").read_text(encoding="utf-8"))
    assert f in json.dumps(expect)

    # the host half alone never passes a tier A gate
    r, _ = gate("-Tier", "A", "-Finish")
    assert r.returncode == 1 and "GATE SAMPLE-1 FAIL" in r.stdout

    # a file under test with an uncommitted change is refused, and so is an unknown suite
    (root / f).write_text((root / f).read_text(encoding="utf-8") + "-- x\n", encoding="utf-8",
                          newline="\n")
    r, v = gate("-Regression", "NoSuchSuite", "-Tier", "A")
    assert v["clean tree"] is False and v["index suites"] is False and v["NEXT"] is False
    assert v["lune"] is False                            # not run after a failed step
