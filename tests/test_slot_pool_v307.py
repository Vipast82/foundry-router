"""v0.181.307: the router's slot pool (Roblox game factory plan 8.2, phase 2.1). Access →
Machines → Assign to moves a slot between projects: slot_release to the old project's
coordinator, the settings move on its `applied`, keys narrowed, slot_assigned to the new one."""

from foundry_automation import document as D
from foundry_router import slot_pool as SP
import pytest

from foundry_router.control_center import FEATURE_GATED_ACTIONS, SLOT_POOL_ACTIONS, ACTION_KINDS


@pytest.fixture(autouse=True)
def _inline(monkeypatch):
    # the move runs on a thread in the router; here it runs inside report() so tests see it
    monkeypatch.setattr(SP, "RUN_INLINE", True)


def _svc(app):
    return app.state.services


def _deploy(app, project, roblox=None):
    d = D.empty(project)
    d["settings"]["roles"] = {"implementer": "Foundry-Kilo-Local"}
    if roblox:
        d["settings"]["roblox"] = roblox
    _svc(app).automation._append(project, d, "test", "", "test")


def _slot(app, client):
    _deploy(app, "animaluprising")
    _deploy(app, "crashmageddon", {"test_place_id": 333, "test_universe_id": 444,
                                   "never_publish_place_ids": [555]})
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-2", "ip": "192.168.0.52",
        "place_link": "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:111+universeId:222"})
    assert r.status_code == 200, r.text
    # its secrets key, as enrollment makes it
    svc = _svc(app)

    def mutate(raw):
        raw.setdefault("clients", [])
        raw["clients"] = (raw["clients"] or []) + [{
            "name": "slot-2", "key_hash": "x" * 64, "key_hint": "fnd_…", "scopes": ["secrets"],
            "projects": ["animaluprising"], "slots": ["slot-2"], "enabled": True}]
    svc.config_store.save(mutate)
    return svc


def _beat(svc, project, features=("slot_pool",), sid="coordinator:ws"):
    svc.control.heartbeat({"source": {"id": sid, "kind": "coordinator", "version": "0.181.307"},
                           "contract": "foundry.cc.v1", "coordinator_version": "0.181.307",
                           "features": list(features), "projects": [project]},
                          {"client_id": "coord", "projects": []})


def _slots(svc, project):
    return ((svc.automation.deployed(project)["doc"]["settings"]).get("slots") or {})


def test_the_kinds_are_gated_and_not_in_the_public_action_api():
    for k, f in (("slot_release", "slot_pool"), ("slot_assigned", "slot_pool"),
                 ("slot_ask", "slot_ask")):
        assert k in SLOT_POOL_ACTIONS and FEATURE_GATED_ACTIONS[k] == f
        assert k not in ACTION_KINDS          # only Access → Machines queues them


def test_assign_sends_a_release_then_moves_the_slot_on_applied(app, client):
    svc = _slot(app, client)
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "releasing"
    # nothing moved yet
    assert "slot-2" in _slots(svc, "animaluprising")
    assert "slot-2" not in _slots(svc, "crashmageddon")
    # a coordinator without slot_pool is not handed it
    _beat(svc, "animaluprising", features=("tracks",))
    assert svc.control.claim("coordinator:ws", ["animaluprising"], []) == []
    _beat(svc, "animaluprising")
    acts = svc.control.claim("coordinator:ws", ["animaluprising"], [])
    assert [a["kind"] for a in acts] == ["slot_release"]
    assert acts[0]["payload"] == {"slot": "slot-2", "to": "crashmageddon"}
    svc.control.report(acts[0]["action_id"], "coordinator:ws", "applied", "released", {})
    # moved: A's settings lose it, B's get it with B's own game fields
    assert "slot-2" not in _slots(svc, "animaluprising")
    s = _slots(svc, "crashmageddon")["slot-2"]
    assert s["host"] == "studio@192.168.0.52"
    assert s["au_push_url"] == "ssh://studio@192.168.0.52/srv/studio-slot/crashmageddon.git"
    assert s["repo"] == "/home/studio/work/crashmageddon"
    assert s["place_id"] == 333 and s["universe_id"] == 444 and s["rojo_never_place_ids"] == [555]
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon"
    assert svc.machines.projects_of(m) == ["crashmageddon"]
    key = next(c for c in svc.config_store.config.clients if c.name == "slot-2")
    assert key.projects == ["crashmageddon"]
    view = client.get("/admin/api/slot-pool").json()
    row = next(x for x in view["slots"] if x["name"] == "slot-2")
    assert row["project"] == "crashmageddon" and row["last_move"]["state"] == "moved"
    # B's coordinator gets slot_assigned
    _beat(svc, "crashmageddon", sid="coordinator:b")
    acts = svc.control.claim("coordinator:b", ["crashmageddon"], [])
    assert [a["kind"] for a in acts] == ["slot_assigned"]
    assert acts[0]["payload"] == {"slot": "slot-2", "from": "animaluprising", "reseed": True}


def test_a_refusal_leaves_the_slot_with_the_reason(app, client):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "rejected",
                       "S12 holds slot:slot-2", {})
    assert "slot-2" in _slots(svc, "animaluprising")
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["state"] == "refused" and "S12 holds slot:slot-2" in row["last_move"]["detail"]
    # a second assign is allowed after a refusal
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200 and r.json()["state"] == "releasing"


def test_one_move_at_a_time_and_cancel(app, client):
    _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "busy"
    r = client.post("/admin/api/machines/slot-2/assign/cancel")
    assert r.status_code == 200 and r.json()["move"]["state"] == "cancelled"
    r = client.post("/admin/api/machines/slot-2/assign/cancel")
    assert r.status_code == 404


def test_bad_targets_are_refused(app, client):
    _slot(app, client)
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "nope"})
    assert r.status_code == 404
    r = client.post("/admin/api/machines/slot-9/assign", json={"project": "crashmageddon"})
    assert r.status_code == 404
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "animaluprising"})
    assert r.status_code == 200 and r.json()["state"] == "unchanged"


def test_force_needs_the_confirm_text_and_an_offline_coordinator(app, client):
    svc = _slot(app, client)
    body = {"project": "crashmageddon", "force": True}
    r = client.post("/admin/api/machines/slot-2/assign", json={**body, "confirm": "yes"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "confirm"
    assert "slot-2 animaluprising crashmageddon" in r.json()["error"]["message"]
    _beat(svc, "animaluprising")
    r = client.post("/admin/api/machines/slot-2/assign",
                    json={**body, "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "online"
    # the coordinator goes quiet: force moves it at once, no release order
    svc.db.execute("UPDATE cc_sources SET last_seen=1")
    r = client.post("/admin/api/machines/slot-2/assign",
                    json={**body, "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "moved" and "forced" in r.json()["detail"]
    assert "slot-2" in _slots(svc, "crashmageddon")
    assert not [a for a in svc.control.claim("coordinator:ws", ["animaluprising"], [])
                if a["kind"] == "slot_release"]


def test_a_slot_the_old_project_does_not_hold_moves_at_once(app, client):
    svc = _slot(app, client)
    svc.automation.put_slot("animaluprising", "slot-2", None, "test")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "moved"
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"


def test_settings_for_drops_the_old_games_fields():
    class Svc:
        class automation:
            @staticmethod
            def deployed(p):
                return {"doc": {"settings": {}}}
    m = {"name": "slot-2", "slot": "slot-2", "host": "studio@h", "os": "linux"}
    old = {"host": "studio@h", "container": "studio-slot", "place_id": 1, "universe_id": 2,
           "repo": "/home/studio/work/AnimalUprising", "rojo_never_place_ids": [9],
           "au_push_url": "ssh://studio@h/srv/studio-slot/AnimalUprising.git",
           "secrets": ["AU_X"], "vnc_port": 6080}
    out = SP.settings_for(Svc, m, old, "crashmageddon")
    assert out["container"] == "studio-slot" and out["vnc_port"] == 6080
    assert "place_id" not in out and "universe_id" not in out and "secrets" not in out
    assert "rojo_never_place_ids" not in out
    assert out["au_push_url"].endswith("/crashmageddon.git")


def test_the_machines_page_has_the_assign_menu():
    from pathlib import Path
    html = Path("foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    assert 'api("slot-pool")' in html and "data-mc-assign=" in html
    assert "/assign/cancel" in html and "data-mc-assign-force" in html


def test_cancel_is_refused_once_the_coordinator_has_the_order(app, client):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    r = client.post("/admin/api/machines/slot-2/assign/cancel")
    assert r.status_code == 409 and r.json()["error"]["code"] == "taken"
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"


def test_an_expired_order_ends_the_move_and_force_is_offered(app, client):
    svc = _slot(app, client)
    out = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"}).json()
    svc.db.execute("UPDATE cc_actions SET status='expired' WHERE action_id=?", (out["action_id"],))
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["state"] == "failed" and "expired" in row["last_move"]["detail"]
    # no coordinator is online: force works
    r = client.post("/admin/api/machines/slot-2/assign", json={
        "project": "crashmageddon", "force": True,
        "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 200 and r.json()["state"] == "moved"


def test_force_takes_over_an_order_nobody_took(app, client):
    svc = _slot(app, client)
    out = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"}).json()
    r = client.post("/admin/api/machines/slot-2/assign", json={
        "project": "crashmageddon", "force": True,
        "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 200 and r.json()["state"] == "moved"
    assert svc.control.action_view(out["action_id"])["status"] == "cancelled"


def test_an_older_coordinator_is_named_instead_of_waiting(app, client):
    svc = _slot(app, client)
    _beat(svc, "animaluprising", features=("tracks",))
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "old_coordinator"
    assert "older than v0.181.307" in r.json()["error"]["message"]


def test_force_refuses_the_main_slot(app, client):
    svc = _slot(app, client)
    doc = svc.automation.deployed("animaluprising")["doc"]
    doc["settings"]["studio"] = {"main_slot": "slot-2"}
    svc.automation._append("animaluprising", doc, "test", "", "test")
    r = client.post("/admin/api/machines/slot-2/assign", json={
        "project": "crashmageddon", "force": True,
        "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "main_slot"


def test_a_refused_move_puts_the_slot_back_and_gives_it_back(app, client, monkeypatch):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    real = svc.automation.put_slot

    def put_slot(project, slot, settings, actor, note="", **kw):
        if project == "crashmageddon" and settings is not None:
            raise RuntimeError("refused")
        return real(project, slot, settings, actor, note=note, **kw)
    monkeypatch.setattr(svc.automation, "put_slot", put_slot)
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert "slot-2" in _slots(svc, "animaluprising")
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    back = [x for x in svc.control.claim("coordinator:ws", ["animaluprising"], [])
            if x["kind"] == "slot_assigned"]
    assert back and back[0]["payload"] == {"slot": "slot-2", "from": "crashmageddon"}


def test_the_lane_keys_are_narrowed_too(app, client):
    svc = _slot(app, client)

    def mutate(raw):
        raw["clients"] += [
            {"name": "slot-2-kilo", "key_hash": "y" * 64, "scopes": ["inference"],
             "projects": ["animaluprising"], "slots": ["slot-2"], "enabled": True},
            {"name": "slot-3-kilo", "key_hash": "z" * 64, "scopes": ["inference"],
             "projects": ["animaluprising"], "slots": ["slot-3"], "enabled": True}]
    svc.config_store.save(mutate)
    svc.automation.put_slot("animaluprising", "slot-2", None, "test")
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    keys = {c.name: c.projects for c in svc.config_store.config.clients}
    assert keys["slot-2"] == ["crashmageddon"] and keys["slot-2-kilo"] == ["crashmageddon"]
    assert keys["slot-3-kilo"] == ["animaluprising"]


def test_force_takes_over_a_claimed_order_once_the_coordinator_is_gone(app, client):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.db.execute("UPDATE cc_sources SET last_seen=0")          # A went offline holding it
    r = client.post("/admin/api/machines/slot-2/assign", json={
        "project": "crashmageddon", "force": True,
        "confirm": "slot-2 animaluprising crashmageddon NOT CHECKED"})
    assert r.status_code == 200 and r.json()["state"] == "moved"
    # A answers late: the slot is already B's; A only gets its record cleared
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"


def test_a_failed_release_gives_the_slot_back(app, client):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "failed", "boom", {})
    back = [x for x in svc.control.claim("coordinator:ws", ["animaluprising"], [])
            if x["kind"] == "slot_assigned"]
    assert back and back[0]["payload"]["slot"] == "slot-2"
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_an_applied_release_whose_move_never_ran_is_finished_later(app, client, monkeypatch):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    real = SP.on_report
    monkeypatch.setattr(SP, "on_report", lambda *x, **k: None)   # the router "restarted"
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    monkeypatch.setattr(SP, "on_report", real)
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    svc.machines.db.execute("UPDATE slot_moves SET updated_ts=0")
    client.get("/admin/api/slot-pool")
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"


def test_config_saves_take_one_lock(tmp_path):
    """v0.181.372 (13/T1): two threads that save at once, not the save's source text. A save
    that fails puts its own document back; without one lock it took the other thread's
    finished save away with it."""
    import threading
    from foundry_router.config import ConfigStore
    p = tmp_path / "config.yaml"
    p.write_text("server: {host: 127.0.0.1, port: 1}\n", encoding="utf-8")
    store = ConfigStore(p)
    store.load()
    inside, other_done = threading.Event(), threading.Event()

    def slow_and_fails(raw):
        raw.setdefault("logging", {})["level"] = "WARNING"
        inside.set()
        other_done.wait(1.0)                  # the other save would finish here without the lock
        raise RuntimeError("refused")

    def first():
        with pytest.raises(RuntimeError):
            store.save(slow_and_fails)

    def second():
        inside.wait(5)
        store.save(lambda raw: raw.setdefault("logging", {}).__setitem__("level", "DEBUG"))
        other_done.set()
    ts = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert ConfigStore(p).load().logging.level == "DEBUG" and store.raw["logging"]["level"] == "DEBUG"


# ---- v0.181.371 (D22): a forced move asks the slot's host first

CONF = "slot-2 animaluprising crashmageddon"
ASK = "/admin/api/machines/slot-2/assign/ask"


def _ask(svc, client, answer=None, feats=("slot_pool", "slot_ask")):
    """crashmageddon's coordinator is online and answers the question with `answer`."""
    _beat(svc, "crashmageddon", features=feats, sid="coordinator:b")
    r = client.post(ASK, json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    if answer is not None:
        now = svc.db.query_one("SELECT action_id FROM slot_asks WHERE machine='slot-2'")["action_id"]
        a = next(x for x in svc.control.claim("coordinator:b", ["crashmageddon"], [])
                 if x["action_id"] == now)            # an older question may still wait
        svc.control.report(a["action_id"], "coordinator:b", "queued", "asking", {})
        svc.control.report(a["action_id"], "coordinator:b", "applied", "x", answer)
        return a, client.get(ASK + "?project=crashmageddon").json()
    return None, r.json()


def _force(client, confirm):
    return client.post("/admin/api/machines/slot-2/assign", json={
        "project": "crashmageddon", "force": True, "confirm": confirm})


def test_force_is_refused_while_the_host_says_busy(app, client):
    svc = _slot(app, client)
    a, h = _ask(svc, client, {"state": "busy", "why": "slot-busy.gate"})
    # the order carries where the slot is, and no key, password or place id
    assert set(a["payload"]["slot"]) == {"id", "host", "container", "os", "foundry_host_dir"}
    assert a["payload"]["slot"]["host"] == _slots(svc, "animaluprising")["slot-2"]["host"]
    assert h["state"] == "busy" and h["asked"] == "crashmageddon"
    for text in (CONF, CONF + " NOT CHECKED"):
        r = _force(client, text)
        assert r.status_code == 409 and r.json()["error"]["code"] == "host_busy"
        assert "slot-busy.gate" in r.json()["error"]["message"]
    assert "slot-2" in _slots(svc, "animaluprising")


def test_force_after_an_idle_answer_takes_the_short_confirm(app, client):
    svc = _slot(app, client)
    _, h = _ask(svc, client, {"state": "idle", "why": "no lock"})
    assert h["state"] == "idle" and h["confirm"] == CONF
    r = _force(client, CONF)
    assert r.status_code == 200 and "its host said: idle" in r.json()["detail"]


def test_force_waits_for_the_answer_and_an_old_one_is_not_idle(app, client):
    svc = _slot(app, client)
    _, h = _ask(svc, client)
    assert h["state"] == "asking"
    assert _force(client, CONF).json()["error"]["code"] == "asking"
    # nobody answered in time
    svc.db.execute("UPDATE slot_asks SET ts=ts-100")
    h = client.get(ASK + "?project=crashmageddon").json()
    assert h["state"] == "unknown" and h["confirm"] == CONF + " NOT CHECKED"
    _, h = _ask(svc, client, {"state": "idle", "why": "no lock"})
    assert h["state"] == "idle"
    svc.db.execute("UPDATE slot_asks SET ts=ts-900")
    r = _force(client, CONF)
    assert r.json()["error"]["code"] == "confirm" and "minutes old" in r.json()["error"]["message"]


def test_without_a_coordinator_that_can_ask_the_confirm_says_not_checked(app, client):
    svc = _slot(app, client)
    _, h = _ask(svc, client, feats=("slot_pool",))           # older than v0.181.371
    assert h["state"] == "unknown" and "no other coordinator" in h["why"]
    assert h["confirm"] == CONF + " NOT CHECKED"
    r = _force(client, CONF)
    assert r.status_code == 409 and "nobody checked" in r.json()["error"]["message"]
    r = _force(client, CONF + " NOT CHECKED")
    assert r.status_code == 200 and "NOT CHECKED whether it was idle" in r.json()["detail"]


def test_an_answer_that_could_not_be_had_is_unknown(app, client):
    svc = _slot(app, client)
    _, h = _ask(svc, client, {"state": "unknown", "why": "ssh: no route"})
    assert h["state"] == "unknown" and h["why"] == "ssh: no route"
    assert _force(client, CONF).status_code == 409


def test_the_host_is_not_asked_while_its_own_coordinator_is_online(app, client):
    svc = _slot(app, client)
    _beat(svc, "animaluprising")
    r = client.post(ASK, json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "online"


def test_the_force_button_asks_first(tmp_path):
    import json as J
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("no node")
    html = Path("foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    i = html.index("async function askSlotHost(")
    fn = html[i:html.index("\n}", i) + 2]
    f = tmp_path / "a.js"
    f.write_text(fn + """
const calls = [], left = [{state: "asking"}, {state: "asking"}, {state: "busy", why: "gate"}];
const api = async (p, o) => { calls.push([p, (o || {}).method || "GET"]); return left.shift(); };
askSlotHost("slot 2", "b", async () => {}).then(h => console.log(JSON.stringify({h, calls})));
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    out = J.loads(r.stdout)
    assert out["h"]["state"] == "busy"
    assert out["calls"] == [["machines/slot%202/assign/ask", "POST"],
                            ["machines/slot%202/assign/ask?project=b", "GET"],
                            ["machines/slot%202/assign/ask?project=b", "GET"]]
    j = html.index('querySelectorAll("[data-mc-assign-force]")')
    body = html[j:j + 3500]
    assert body.index("askSlotHost(") < body.index("openModal(") if "openModal(" in body else \
        "askSlotHost(" in body
