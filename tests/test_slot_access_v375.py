"""v0.181.375 (plan 17.1 D73): a user's workstation has its own ssh key on the slots of that user's
projects, held to Foundry's slot commands: the router's half, from the workstation's registration to
the host's report, and the coordinator's half."""

import json
import shlex
from types import SimpleNamespace

import pytest

from foundry_router import machines as M
from foundry_router import slot_access as SA
from foundry_router import slot_pool as SP
from foundry_router.client_keys import hash_key
from tests.test_isolation_v317 import COORD, H, env  # noqa: F401
from tests.test_my_slots_v325 import _login
from tests.test_slot_pool_v307 import _beat, _deploy, _inline  # noqa: F401
from tests.test_slot_ssh import _pub

WS_KEY, SLOT_KEY = "fnd_sons_workstation_1", "fnd_sons_slot_key_0001"
WS, SLOT = ({"Authorization": "Bearer " + k} for k in (WS_KEY, SLOT_KEY))
AUTH, REPORT = "/v1/foundry/secrets/authorized-keys", "/v1/foundry/secrets/limited-keys"
MINE = _pub(41, comment="foundry-coordinator@SONS-PC")


@pytest.fixture
def slot(env):                                                         # noqa: F811
    """The son's workstation key and slot-7, which serves his game."""
    svc, c = env["svc"], env["c"]
    env["peer"].app.state.tls = {"port": 8443, "fingerprint": "AB:CD"}
    for p in ("animaluprising", "sonsgame"):
        _deploy(SimpleNamespace(state=SimpleNamespace(services=svc)), p, {"test_place_id": 333})
    r = c.post("/admin/api/machines", headers=H, json={
        "kind": "slot", "project": "sonsgame", "slot": "slot-7", "ip": "192.0.2.57", "place_id": 333})
    assert r.status_code == 200, r.text

    def add(raw):
        raw["clients"] += [
            {"name": "sons-pc", "key_hash": hash_key(WS_KEY), "scopes": ["inference", "orchestration"],
             "projects": ["sonsgame"], "owner": "son", "enabled": True},
            {"name": "slot-7", "key_hash": hash_key(SLOT_KEY), "scopes": ["secrets"],
             "projects": ["sonsgame"], "slots": ["slot-7"], "owner": "son", "enabled": True}]
    svc.config_store.save(add)
    svc.db.execute("UPDATE machines SET owner='son', roblox_owner='son' WHERE name='slot-7'")
    # what only the host has: its enrolment gave it (test_the_enrolment_gives_the_host_its_own_key)
    return SimpleNamespace(svc=svc, c=c, env=env,
                           host={**SLOT, SA.HOST_HEADER: SA.new_host_key(svc, "slot-7")})


def switch(s, on=True):
    r = s.c.post("/admin/api/machines/settings", headers=H, json={"user_slot_keys": on})
    assert r.status_code == 200, r.text
    assert s.c.get("/admin/api/machines", headers=H).json()["settings"]["user_slot_keys"] is on


def give(s, key=MINE, headers=WS, name="SONS-PC"):
    return s.c.post("/v1/foundry/control/workstation-ssh", headers=headers, json={"name": name, "public_key": key})


def host(s, limited=True):
    """The slot host's refresh, up to the point where it reports what it kept."""
    r = s.c.post("/v1/foundry/secrets/host-keys", headers=s.host, json={"keys": [_pub(7)], "limited": limited})
    assert r.status_code == 200 or "turned off" in r.text, r.text
    r = s.c.get(AUTH, headers=s.host)
    assert r.status_code == 200, r.text
    return r.json()


def report(s, ans, present=None):
    fps = [M.fingerprint(k) for k in ans["limited"]["keys"]] if present is None else present
    r = s.c.post(REPORT, headers=s.host, json={"serial": ans["limited"]["serial"], "present": fps})
    assert r.status_code == 200, r.text
    return r.json()


def test_off_nothing_changes(slot):
    r = give(slot)
    assert r.status_code == 403, r.text                    # as before this release
    ans = host(slot)
    assert "limited" not in ans and MINE not in ans["keys"]
    c, _ = _login(slot.env)
    assert c.get("/auth/me/slots").json()["own_keys"] is False


def test_a_users_key_goes_to_the_slots_of_their_projects_only(slot):
    switch(slot)
    r = give(slot)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["limited"] is True and out["status"] == "new"
    assert [(s["slot"], s["access"]) for s in out["slots"]] == [("slot-7", "old_host")]
    assert "limited" in host(slot, limited=False) and not host(slot, limited=False)["limited"]["keys"]
    ans = host(slot)
    key = " ".join(MINE.split()[:2])
    assert ans["limited"]["keys"] == [key] and ans["limited"]["projects"] == ["sonsgame"]
    assert ans["limited"]["games"] == ["sonsgame"]
    assert not [k for k in ans["keys"] if key in k]        # never beside the admins', without its command
    assert give(slot).json()["slots"][0]["access"] == "waiting"
    report(slot, ans)
    assert give(slot).json()["slots"][0]["access"] == "ready"
    assert not [w for w in slot.c.get("/admin/api/machines", headers=H).json()["workstations"]
                if w["name"] == "SONS-PC"]
    # a slot of AU's never hears of it
    slot.svc.db.execute("UPDATE machines SET project='animaluprising', owner='', roblox_owner='' WHERE name='slot-7'")
    assert SA.keys_for(slot.svc, slot.svc.machines.get("slot-7")) == []
    assert give(slot).json()["slots"] == []


def test_a_key_is_one_persons(slot):
    switch(slot)
    admins = _pub(42)
    assert give(slot, admins, COORD, "VICTORS-PC").status_code == 200
    r = give(slot, admins)
    assert r.status_code == 409 and r.json()["error"]["code"] == "key_taken"
    assert give(slot).status_code == 200
    assert give(slot, MINE, COORD, "VICTORS-PC2").json()["status"] == "new"       # an admin's from now on
    assert SA.keys_for(slot.svc, slot.svc.machines.get("slot-7")) == []


@pytest.mark.parametrize("how", ["switch", "user off", "key off", "other project"])
def test_what_takes_the_key_away(slot, how):
    switch(slot)
    give(slot)
    ans = host(slot)
    report(slot, ans)
    svc = slot.svc
    if how == "switch":
        switch(slot, False)
    elif how == "user off":
        assert slot.c.post("/admin/api/users", headers=H, json={"name": "son", "enabled": False}).status_code == 200
    else:
        def change(raw):
            k = next(x for x in raw["clients"] if x["name"] == "sons-pc")
            k.update({"enabled": False} if how == "key off" else {"projects": ["animaluprising"]})
        svc.config_store.save(change)
    fp = M.fingerprint(MINE)
    ans = host(slot)["limited"]
    assert ans["keys"] == [] and ans["known"] == [fp], (how, ans)
    assert SA.waits_for(svc, "slot-7", "victor") in (["son"], ["?"])       # "?": the key is forgotten here already
    assert SA._row(svc.db, "slot-7")["known"] == [fp]      # until the host says it is gone
    report(slot, {"limited": ans}, [])
    assert SA._row(svc.db, "slot-7")["known"] == []
    assert "limited" not in host(slot) or how != "switch"


def test_a_report_about_an_older_answer_counts_for_nothing(slot):
    switch(slot)
    give(slot)
    first = host(slot)
    second = host(slot)
    assert report(slot, first, [])["stale"] is True
    assert SA._row(slot.svc.db, "slot-7")["known"]
    assert report(slot, second, [M.fingerprint(MINE), "SHA256:never-sent"])["left"] == 1
    assert slot.c.post(REPORT, headers=WS, json={"serial": 2, "present": []}).status_code in (401, 403)


def move(s, to="animaluprising", **more):
    for p, sid in (("sonsgame", "coordinator:ws"), ("animaluprising", "coordinator:b")):
        _beat(s.svc, p, features=("slot_pool", "slot_signin"), sid=sid)
    r = s.c.post("/admin/api/machines/slot-7/assign", headers=H, json={"project": to, **more})
    assert r.status_code == 200, r.text
    return r.json()


def released(s):
    a = [x for x in s.svc.control.claim("coordinator:ws", ["sonsgame"], []) if x["kind"] == "slot_release"][0]
    s.svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})


def test_a_slot_goes_to_someone_else_only_when_the_host_confirmed(slot):
    switch(slot)
    give(slot)
    report(slot, host(slot))
    assert move(slot)["state"] == "releasing"
    assert len(host(slot)["limited"]["keys"]) == 1         # a gate of the son's may still run
    released(slot)
    db = slot.svc.db
    mv = SP.open_move(db, "slot-7")
    assert mv["state"] == "releasing" and mv["detail"].startswith(SP.WAITS) and "son's key" in mv["detail"]
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    SP.settle(slot.svc, mv)                                # asked again: it still waits
    assert SP.open_move(db, "slot-7")
    ans = host(slot)                                       # the host takes it out
    assert ans["limited"]["keys"] == []
    report(slot, ans, [M.fingerprint(MINE)])               # something still runs for it
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    report(slot, host(slot))
    assert slot.svc.machines.get("slot-7")["project"] == "animaluprising"
    assert SP.open_move(db, "slot-7") is None


def test_a_waiting_move_can_be_cancelled_and_the_key_comes_back(slot):
    switch(slot)
    give(slot)
    report(slot, host(slot))
    move(slot)
    released(slot)
    assert host(slot)["limited"]["keys"] == []
    r = slot.c.post("/admin/api/machines/slot-7/assign/cancel", headers=H)
    assert r.status_code == 200 and r.json()["move"]["state"] == "cancelled", r.text
    assert len(host(slot)["limited"]["keys"]) == 1
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"


def test_force_does_not_skip_the_wait(slot, monkeypatch):
    monkeypatch.setattr(SP, "host_state", lambda svc, name: {"state": "idle", "why": ""})
    monkeypatch.setattr(slot.svc.control, "coordinator_online", lambda p: False)
    switch(slot)
    give(slot)
    report(slot, host(slot))
    r = move(slot, force=True, confirm="slot-7 sonsgame animaluprising")
    assert r["state"] == "releasing" and r["detail"].startswith(SP.WAITS)
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    report(slot, host(slot))
    assert slot.svc.machines.get("slot-7")["project"] == "animaluprising"


def test_a_slot_host_of_the_users_own(slot):
    c, csrf = _login(slot.env)
    body = {"name": "home", "project": "sonsgame", "ip": "192.168.0.90"}
    r = c.post("/auth/me/slots", json=body, headers=csrf)
    assert r.status_code == 409 and r.json()["error"]["code"] == "off"
    switch(slot)
    assert c.post("/auth/me/slots", json=body).status_code == 403             # no CSRF token
    for bad, code in (({"project": "animaluprising"}, "not_yours"), ({"ip": "192.0.2.57", "name": "x"}, "")):
        r = c.post("/auth/me/slots", json={**body, **bad}, headers=csrf)
        assert (r.status_code == 403) if code else r.status_code in (200, 409), r.text
    r = c.post("/auth/me/slots", json=body, headers=csrf)
    assert r.status_code == 200, r.text
    assert r.json()["code"] and "setup-host.sh" in r.json()["install"]["inside_lxc"]
    m = slot.svc.machines.get("son-home")
    assert m["owner"] == "son" and m["roblox_owner"] == "son" and m["project"] == "sonsgame"
    row = next(x for x in c.get("/auth/me/slots").json()["slots"] if x["name"] == "son-home")
    assert row["own"] is True and row["code_pending"] is True
    # it never serves anyone else, whoever asks
    r = slot.c.post("/admin/api/machines/son-home/assign", headers=H, json={"project": "animaluprising"})
    assert r.status_code in (400, 409) and "own machine" in r.text, r.text
    # an admin's slot is not theirs to take away
    for what in ("code", "remove"):
        assert c.post(f"/auth/me/slots/slot-7/{what}", json={}, headers=csrf).status_code == 404
    assert c.post("/auth/me/slots/son-home/code", json={}, headers=csrf).status_code == 200
    assert c.post("/auth/me/slots/son-home/remove", json={}, headers=csrf).status_code == 200
    assert slot.svc.machines.get("son-home") is None and SA.own_user(slot.svc, "son-home") == ""


# ------------------------------------------------------------------------------ coordinator

REMOTE = {"id": "slot-7", "host": "studio@192.0.2.57", "container": "studio-slot-7", "ssh": ["ssh"],
          "au_push_url": "ssh://studio@192.0.2.57/srv/studio-slot/sonsgame.git",
          "foundry_push_url": "ssh://studio@192.0.2.57/srv/studio-slot/foundry.git",
          "foundry_host_dir": "/srv/studio-slot/foundry"}


@pytest.fixture
def state(tmp_path):
    from foundry_coordinator import slot_ssh
    slot_ssh.configure(str(tmp_path))
    yield lambda **kv: slot_ssh._write_state({"ok": True, **kv})
    slot_ssh._dir = None


def test_the_coordinator_asks_by_name_on_a_users_workstation(state, monkeypatch):
    from foundry_coordinator import slotkeep as SK
    from foundry_coordinator import slots as SL
    said = []

    def run(argv, *a, **k):
        said.append(shlex.split(argv[-1]))
        return 0, "x"
    monkeypatch.setattr(SK, "_run", run)
    monkeypatch.setattr(SL, "host_argv", lambda slot, args: ["ssh", slot["host"], shlex.join(args)])
    asks = [lambda: SK.read_disk(REMOTE), lambda: SK.read_foundry(REMOTE), lambda: SK.read_specs(REMOTE),
            lambda: SK.read_image(REMOTE)]
    state()
    for a in asks:
        a()
    assert not SL.limited(REMOTE) and not [x for x in said if x[0] == "foundry-slot-access"]
    said.clear()
    state(limited=True)
    for a in asks:
        a()
    assert SL.limited(REMOTE)
    # v0.181.424: the spec check itself, a command the slot lets a user's key give; then the saved file
    assert ["foundry-slot", "spec-check", "--json"] in said
    said.remove(["foundry-slot", "spec-check", "--json"])
    assert {x[1] for x in said} == {"disk", "foundry", "specs", "image"}
    assert all([x[0], *x[2:4]] == ["foundry-slot-access", "--root", "/srv/studio-slot"] for x in said), said
    assert not SL.limited({**REMOTE, "host": ""})          # a slot on this PC
    assert SL.limited({**REMOTE, "limited": False}) is False


def test_a_gates_mark_is_a_word_too(state, monkeypatch):
    from foundry_coordinator import slots as SL
    said = []
    monkeypatch.setattr(SL.subprocess, "run", lambda argv, **k: said.append(shlex.split(argv[-1])) or
                        SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    state(limited=True)
    SL.GateMark(REMOTE, "S1", "sonsgame").start().stop()
    words = [x[1] for x in said if x[0] == "foundry-slot-access"]
    assert words[0] == "mark" and words[-1] == "unmark" and len(words) == len(said), said


def test_doctor_says_whose_key_it_is(state):
    from foundry_client.__main__ import _slot_ssh_line
    from foundry_coordinator import slot_ssh
    import time
    state(limited=True, ts=time.time(), fingerprint="SHA256:x", name="SONS-PC", access={"slot-7": "old_host"})
    line = _slot_ssh_line({"client": {"state_dir": slot_ssh.ssh_dir()[:-4]}})
    assert "this user's slots" in line and "slot-7: its host must be installed again with a new code" in line


# ------------------------------------------------------------------------------ after the review

def test_the_container_cannot_speak_for_its_host(slot):
    """The slot's own key is readable in the container, so it alone moves nothing here."""
    switch(slot)
    give(slot)
    ans = host(slot)
    report(slot, ans)
    was = SA._row(slot.svc.db, "slot-7")
    for h in (SLOT, {**SLOT, SA.HOST_HEADER: "fnd_guess"}, {**SLOT, SA.HOST_HEADER: ""}):
        r = slot.c.get(AUTH, headers=h)
        assert r.status_code == 200 and "limited" not in r.json()
        r = slot.c.post(REPORT, headers=h, json={"serial": was["serial"], "present": []})
        assert r.status_code == 403, r.text
        r = slot.c.post("/v1/foundry/secrets/host-keys", headers=h, json={"keys": [_pub(8)], "limited": False})
        assert r.status_code == 403, r.text
    assert SA._row(slot.svc.db, "slot-7") == was


def test_a_host_without_its_own_key_gets_no_users_key(slot):
    switch(slot)
    slot.svc.db.execute("UPDATE slot_access SET host_hash='' WHERE machine='slot-7'")
    give(slot)
    r = slot.c.post("/v1/foundry/secrets/host-keys", headers=SLOT, json={"keys": [_pub(7)], "limited": True})
    assert r.status_code == 200, r.text                    # a host from before this release goes on
    assert "limited" not in slot.c.get(AUTH, headers=SLOT).json()
    assert give(slot).json()["slots"][0]["access"] == "old_host"


def test_a_host_that_needs_a_new_code_is_named_everywhere(slot):
    switch(slot)
    give(slot)
    report(slot, host(slot))
    SA.needs_code(slot.svc, "slot-7")
    assert give(slot).json()["slots"][0]["access"] == "old_host"
    c, _ = _login(slot.env)
    assert [x["access"]["needs_code"] for x in c.get("/auth/me/slots").json()["slots"]] == [True]
    SA.new_host_key(slot.svc, "slot-7")
    assert SA._row(slot.svc.db, "slot-7")["needs_code"] == 0


def test_the_enrolment_gives_the_host_its_own_key(slot):
    r = slot.c.post("/admin/api/machines/slot-7/code", headers=H)
    assert r.status_code == 200, r.text
    r = slot.c.post("/v1/foundry/enroll", json={"code": r.json()["code"], "hostname": "pve"})
    assert r.status_code == 200, r.text
    new = r.json()["host_key"]
    row = SA._row(slot.svc.db, "slot-7")
    assert row["host_hash"] == hash_key(new) and new not in str(row)
    assert new not in slot.c.get("/admin/api/machines", headers=H).text


def test_a_key_that_does_not_name_its_type_is_refused(slot):
    switch(slot)
    kind, data = MINE.split()[:2]
    for bad in (f"ssh-rsa {data}", f"{kind} {'A' * 68}"):
        r = give(slot, bad)
        assert r.status_code == 400, r.text


def test_too_many_workstations_lose_none(slot, monkeypatch):
    switch(slot)
    assert give(slot).status_code == 200
    monkeypatch.setattr(SA, "MAX_KEYS", 1)
    assert give(slot, _pub(43)).json()["status"] == "changed"        # the same PC, a new key
    slot.svc.db.execute("UPDATE user_ssh_keys SET client='another-pc'")
    assert give(slot).status_code == 429
    assert len(slot.svc.db.query("SELECT * FROM user_ssh_keys")) == 1


def test_a_long_wait_raises_an_alert_and_its_end_clears_it(slot):
    switch(slot)
    give(slot)
    report(slot, host(slot))
    move(slot)
    released(slot)
    svc = slot.svc
    key = f"slot_host_wait:{SP.open_move(svc.db, 'slot-7')['id']}"

    def alerts():
        return svc.db.query("SELECT * FROM cc_alerts WHERE dedupe_key=? AND status='new'", (key,))
    assert SP.check_waits(svc) == 0 and not alerts()
    svc.db.execute("UPDATE slot_moves SET updated_ts=updated_ts-1200")
    SP.settle(svc, SP.open_move(svc.db, "slot-7"))         # asking again does not start the wait again
    assert SP.check_waits(svc) == 1 and len(alerts()) == 1
    report(slot, host(slot))
    assert SP.check_waits(svc) == 0 and not alerts()


def test_a_forced_move_that_waited_stops_when_the_old_coordinator_is_back(slot, monkeypatch):
    monkeypatch.setattr(SP, "host_state", lambda svc, name: {"state": "idle", "why": ""})
    on = []
    monkeypatch.setattr(slot.svc.control, "coordinator_online", lambda p: bool(on))
    switch(slot)
    give(slot)
    report(slot, host(slot))
    move(slot, force=True, confirm="slot-7 sonsgame animaluprising")
    on.append(1)
    report(slot, host(slot))
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    mv = slot.svc.db.query_one("SELECT * FROM slot_moves ORDER BY id DESC LIMIT 1")
    assert mv["state"] == "failed" and "back online" in mv["detail"]


def test_a_removed_slot_and_a_removed_user_leave_nothing_open(slot):
    switch(slot)
    give(slot)
    report(slot, host(slot))
    move(slot)
    released(slot)
    svc = slot.svc
    svc.machines.remove("slot-7")
    assert SP.open_move(svc.db, "slot-7") is None
    SA.set_own(svc, "son-home", "son")
    from foundry_router import owners as O
    O.forget(svc, "son")
    assert SA.own_user(svc, "son-home") == SA.REMOVED_USER
    assert not svc.db.query("SELECT * FROM user_ssh_keys")


def test_a_push_of_another_coordinator_in_between_is_tried_again(state, monkeypatch):
    from foundry_coordinator import slots as SL
    held = iter([b"aaaaaaaaaaaa\n", b"bbbbbbbbbbbb\n", b"aaaaaaaaaaaa\n", b"aaaaaaaaaaaa\n"])
    monkeypatch.setattr(SL, "foundry_snapshot", lambda root: ("b" * 40, ""))
    monkeypatch.setattr(SL, "_git", lambda *a, **k: SimpleNamespace(returncode=0, stdout=b""))
    monkeypatch.setattr(SL.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=next(held)))
    state()
    assert SL.push_foundry(REMOTE)[0] is True
    ok, why = SL.push_foundry(REMOTE)
    assert not ok and "it holds aaaaaaaaaaaa, not bbbbbbbbbbbb" in why


def test_a_gate_says_why_the_host_refuses(state, monkeypatch):
    from foundry_coordinator import slots as SL
    monkeypatch.setattr(SL, "_git", lambda *a, **k: SimpleNamespace(
        returncode=128, stdout=b"studio@192.0.2.57: Permission denied (publickey)."))
    # v0.181.394: the push also asks what the host's copy names (git ls-remote) and may run a
    # command on the host; both get a stand-in, as the push itself has, so nothing is started
    asked = []

    def refused(cwd, *args, **k):
        asked.append(args[0])
        raise ValueError("git ls-remote: studio@192.0.2.57: Permission denied (publickey).")
    monkeypatch.setattr(SL, "_quiet", refused)
    monkeypatch.setattr(SL.subprocess, "run", lambda argv, *a, **k: asked.append(argv[0]) or SimpleNamespace(
        returncode=255, stdout=b"", stderr=b"Permission denied (publickey)."))
    # a refused key is tried again for some minutes (test_slot_host_waits_v431k): not here
    monkeypatch.setattr(SL, "GATE_KEY_WAIT_S", 0.0)
    state(limited=True)
    ok, why = SL.push_sources(REMOTE, ".", "S1", "HEAD")
    assert not ok and "does not allow this PC's own key" in why
    assert "ls-remote" in asked                                 # the stand-ins are on its path
    ok, why = SL.push_foundry(REMOTE)
    assert not ok and "does not allow this PC's own key" in why
    state()
    assert "own key" not in SL.push_sources(REMOTE, ".", "S1", "HEAD")[1]


def test_a_users_reseed_waits_for_the_sign_out_and_signs_nobody_out(state, monkeypatch):
    from foundry_coordinator import slot_pool as CP
    said = []

    def run(argv, *a, **k):
        said.append(" ".join(map(str, argv)))
        return 1, "stop here"
    from foundry_coordinator import slotkeep as SK
    monkeypatch.setattr(SK, "_run", run)
    box = {"acct": {"signout": True, "account": "sons", "owner": "son"}}
    state(limited=True, access={"slot-7": "waiting"})
    CP._reseed_work(REMOTE, "sonsgame", ".", "master", box)
    assert "within 5 minutes" in box["busy"] and not said
    box = {}
    state(limited=True, access={})
    CP._reseed_work(REMOTE, "sonsgame", ".", "master", box)
    assert "sign" in box["busy"] and not said
    box = {"acct": {"signout": True, "account": "sons", "owner": "son"}}
    state(limited=True, access={"slot-7": "ready"})
    CP._reseed_work(REMOTE, "sonsgame", ".", "master", box)
    assert box.get("signed_out") is True and "busy" not in box
    assert not [x for x in said if "--signout" in x], said


# ------------------------------------------------------------------------------ both halves

def test_the_hosts_own_program_against_the_router(slot, tmp_path, monkeypatch):
    """slot-keys.py as its timer runs it: the key comes, goes when the slot moves on, and the move ends."""
    from tests.test_slot_access_host_v375 import SLOT as DIR, load
    sk = load("slot-keys")
    root, lib, kept = tmp_path / "srv", tmp_path / "lib", {}
    (root / "slot-key").mkdir(parents=True)
    lib.mkdir()
    (root / "slot.env").write_text("FOUNDRY_URL=https://r\nSLOT_CONTAINER=studio-slot\n", encoding="utf-8")
    (root / "slot-key" / "slot-key.txt").write_text(SLOT_KEY + "\n", encoding="utf-8")
    (lib / "slot-access.py").write_bytes((DIR / "slot-access.py").read_bytes())
    monkeypatch.setattr(sk, "ROOT", str(root))
    monkeypatch.setattr(sk, "ACCESS", str(tmp_path / "access"))
    monkeypatch.setattr(sk, "GATE", str(lib / "slot-access.py"))
    monkeypatch.setattr(sk, "access_path", lambda r: str(tmp_path / "access" / "slot.json"))
    monkeypatch.setattr(sk, "host_keys", lambda: [" ".join(_pub(7).split()[:2])])
    monkeypatch.setattr(sk, "gpu_report", lambda c: {})
    did, starts = [], [False, True, True]                  # (the first restart fails)
    monkeypatch.setattr(sk, "write_authorized", lambda keys, user: kept.update(lines=keys) or True)
    monkeypatch.setattr(sk, "end_runs", lambda gone, r, c: did.append("end_runs") or [])
    monkeypatch.setattr(sk, "end_idle", lambda user: did.append("end_idle"))
    monkeypatch.setattr(sk, "restart", lambda r, c: did.append("restart") or (starts.pop(0) if "end_runs" in did else True))
    monkeypatch.setattr(sk, "sign_out", lambda r, c, names: (did.append("sign_out") or "done") if "end_runs" in did else "")
    monkeypatch.setattr(sk, "apply_cpu_limit", lambda *a: "")

    class Conn:
        def request(self, method, path, body=None, headers=None):
            if path.endswith("limited-keys"):
                did.append(json.loads(body))
            self.r = slot.c.request(method, path, content=body, headers=headers)

        def getresponse(self):
            return SimpleNamespace(status=self.r.status_code, read=lambda: self.r.content)

        def close(self):
            pass
    monkeypatch.setattr(sk, "connect", lambda *a: Conn())

    def refresh():
        assert sk.main(["--root", str(root)]) == 0
        return [x for x in kept.get("lines") or [] if x.startswith("restrict,command=")]
    switch(slot)
    give(slot)
    slot.svc.db.execute("UPDATE slot_access SET host_hash='' WHERE machine='slot-7'")
    assert refresh() == []                                 # enrolled before this release
    (tmp_path / "access").mkdir(exist_ok=True)
    (tmp_path / "access" / "slot.host").write_text(slot.host[SA.HOST_HEADER] + "\n", encoding="utf-8")
    slot.svc.db.execute("UPDATE slot_access SET host_hash=? WHERE machine='slot-7'",
                        (hash_key(slot.host[SA.HOST_HEADER]),))
    assert len(refresh()) == 1
    assert give(slot).json()["slots"][0]["access"] == "ready"
    move(slot)
    released(slot)
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    # everything ends before the report; what did not end is still reported as there
    did.clear()
    assert refresh() == [] and did[:-1] == ["end_runs", "end_idle", "restart"] and len(did[-1]["present"]) == 1
    assert slot.svc.machines.get("slot-7")["project"] == "sonsgame"
    did.clear()
    assert refresh() == [] and did[:-1] == ["end_runs", "end_idle", "restart", "sign_out"]
    assert did[-1]["present"] == [] and did[-1]["signed_out"] is True
    assert slot.svc.machines.get("slot-7")["project"] == "animaluprising"
    assert any("studio_signed_out" in e.values() for e in slot.svc.machines.events())
