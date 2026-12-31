"""Fleet (fleet.py, GET /admin/api/fleet): one row per machine across all projects, joined from
Access → Machines, the workstation check-ins, the Foundry Client and coordinator heartbeats and
the deployed settings; the three lane checks of a slot kept apart; the consistency warnings."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from foundry_automation import document as D
from foundry_router import __version__
from foundry_router import fleet as FL
from foundry_router.config import ClientConfig
from tests.test_control_center import COORD, cc  # noqa: F401


def _deploy(app, project, slots=None, remote=False, kind="kilo"):
    d = D.empty(project)
    d["settings"]["roles"] = {"implementer": "Foundry-Kilo-Local"}
    d["settings"]["client"] = {"kind": kind}
    d["settings"]["automation"] = {"remote_lanes": remote}
    if slots:
        d["settings"]["slots"] = slots
    app.state.services.automation._append(project, d, "test", "", "test")


def _beat(client, kind, host, version, **extra):
    r = client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
        "source": {"id": f"{kind}:{host}", "kind": kind, "host": host, "version": version},
        "contract": "foundry.cc.v1", "coordinator_version": version, "projects": ["proj"],
        "sent_ts": time.time(), **extra})
    assert r.status_code == 200, r.text


TRACKS = {"proj": {
    "max_agents": 3, "agents_running": 2, "main": {"sprint": "M-1", "quiescent": False},
    "tracks": [{"name": "lane-a", "state": "running", "host": "slot-2", "slot": "slot-2",
                "current_sprint": "S-1", "sprints": [], "needs": ["studio"], "merge": {}},
               {"name": "here-b", "state": "running", "host": "", "slot": "slot-3",
                "current_sprint": "S-2", "sprints": [], "needs": [], "merge": {}},
               {"name": "old", "state": "merged", "host": "slot-2", "current_sprint": "",
                "sprints": [], "needs": [], "merge": {}}],
    "lane_tunnels": {"slot-2": {"state": "up", "since": 1.0, "error": "", "failures": 0},
                     "slot-3": {"state": "down", "since": 2.0, "error": "connection refused",
                                "failures": 4}},
    "slots": {"slot-2": {"lanes": True, "os": "linux", "studio": "container", "disk_pct": 42,
                         "foundry": __version__},
              "slot-3": {"lanes": False, "os": "windows", "studio": "native", "disk_pct": 91,
                         "foundry": "0.181.200"}},
    "remote_lanes": True, "client_kind": "opencode", "junction": {"disk_pct": 61},
    "studio": {"journal": []}}}


def _fleet_env(app, client):
    svc = app.state.services
    _deploy(app, "proj", kind="opencode", remote=True,
            slots={"slot-2": {"container": "studio-slot", "lanes": True},
                   "slot-3": {"os": "windows", "studio": "native", "lanes": False}})
    _deploy(app, "proj2", remote=True)                       # remote lanes, no slot at all
    for slot, ip in (("slot-2", "10.0.0.2"), ("slot-3", "10.0.0.3")):
        r = client.post("/admin/api/machines", json={"kind": "slot", "project": "proj",
                                                     "slot": slot, "ip": ip})
        assert r.status_code == 200, r.text
    # slot-3 has lane keys (a client key named like one) but its lanes setting is off;
    # slot-2 has its lanes setting on but no keys
    svc.config_store.config.clients.append(
        ClientConfig(name="slot-3-kilo", key="slot3-kilo-key-123456", scopes=["inference"],
                     note="lane key"))
    svc.machines.claim("proj", "coordinator", "ws-pc", "10.0.0.9")
    _beat(client, "coordinator", "ws-pc", "0.181.1", features=["tracks", "track_lanes"],
          tracks=TRACKS)
    _beat(client, "client", "ws-pc", __version__, client_version=__version__,
          features=["stack_control"],
          components=[{"name": "kilo", "enabled": True, "state": "running"},
                      {"name": "opencode", "enabled": False, "state": "stopped"}])


def test_fleet_joins_machines_claims_heartbeats_and_settings(app, client, cc):  # noqa: F811
    _fleet_env(app, client)
    r = client.get("/admin/api/fleet")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    d = r.json()
    assert d["router_version"] == __version__
    rows = {m["name"]: m for m in d["machines"]}
    assert set(rows) == {"ws-pc", "slot-2", "slot-3"}
    ws = rows["ws-pc"]
    assert ws["kind"] == "workstation" and ws["active_for"] == ["proj"]
    assert ws["version"] == __version__ and ws["version_ok"] is True   # the client's own version
    assert ws["components"]["opencode"]["enabled"] is False
    assert ws["disk_pct"] == 61
    assert {(x["track"], x["sprint"]) for x in ws["running"]} == {("main", "M-1"), ("here-b", "S-2")}
    s2, s3 = rows["slot-2"], rows["slot-3"]
    assert s2["kind"] == "slot" and s2["projects"] == ["proj"] and s2["os"] == "linux"
    assert s2["lanes"] == {"keys": False, "setting": True, "agent": True, "remote_lanes": True,
                           "enabled": False}
    assert s2["tunnel"]["state"] == "up" and s2["disk_pct"] == 42
    assert s2["version"] == __version__ and s2["version_ok"] is True
    assert [(x["track"], x["sprint"], x.get("lane")) for x in s2["running"]] == [("lane-a", "S-1", True)]
    assert s3["os"] == "windows" and s3["studio"] == "native"
    assert s3["lanes"]["keys"] is True and s3["lanes"]["setting"] is False
    assert s3["lanes"]["agent"] is False and s3["tunnel"]["error"] == "connection refused"
    assert s3["version_ok"] is False and s3["disk_pct"] == 91
    assert [x["track"] for x in s3["running"]] == ["here-b"] and s3["running"][0]["studio_only"]
    for m in d["machines"]:
        assert m["links"] == {"machines": "/ui#Machines", "tracks": "/ui/automation#tracks"}
    projs = {p["id"]: p for p in d["projects"]}
    assert projs["proj"]["client_kind"] == "opencode" and projs["proj"]["remote_lanes"] is True
    assert projs["proj"]["workstation"] == "ws-pc" and projs["proj"]["reported"] is True
    assert projs["proj"]["slots"]["slot-2"]["lanes"] is True


def test_fleet_warns_about_what_does_not_fit(app, client, cc):  # noqa: F811
    _fleet_env(app, client)
    w = client.get("/admin/api/fleet").json()["warnings"]
    kinds = {(x["kind"], x.get("machine") or x.get("project")) for x in w}
    assert ("opencode_off", "ws-pc") in kinds                    # proj is on OpenCode
    assert ("remote_lanes_no_slot", "proj2") in kinds            # proj2: no slot has lanes
    assert ("lane_setting_no_keys", "slot-2") in kinds           # setting on, no keys
    assert ("lane_keys_setting_off", "slot-3") in kinds          # keys, setting off
    assert ("version_mismatch", "slot-3") in kinds               # v0.181.200 vs the router
    assert not any(k == "version_mismatch" and m in ("ws-pc", "slot-2") for k, m in kinds)
    text = " ".join(x["text"] for x in w)
    assert "OpenCode server is off" in text and "remote_lanes on" in text
    # proj has a slot with lanes on, so it gets no remote_lanes warning
    assert ("remote_lanes_no_slot", "proj") not in kinds


def test_fleet_is_empty_but_answers_with_nothing_set_up(client):
    r = client.get("/admin/api/fleet")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["machines"] == [] and d["warnings"] == [] and d["router_version"] == __version__


# ------------------------------------------------------------------ v0.181.300
# B4 the slot image, B5 failed tracks, B6 both workstation versions, B9 disk, B10 secrets locked

def _fleet_env_300(app, client):
    import copy
    from foundry_router import fleet
    svc = app.state.services
    _deploy(app, "proj", slots={"slot-2": {"container": "studio-slot-2"},
                                "slot-3": {"container": "studio-slot-3"},
                                "slot-4": {"container": "studio-slot-4"}})
    for slot, ip in (("slot-2", "10.0.0.2"), ("slot-3", "10.0.0.3"), ("slot-4", "10.0.0.4")):
        r = client.post("/admin/api/machines", json={"kind": "slot", "project": "proj",
                                                     "slot": slot, "ip": ip})
        assert r.status_code == 200, r.text
    tracks = copy.deepcopy(TRACKS)
    tracks["proj"]["tracks"] += [
        {"name": "broke-1", "state": "failed", "host": "", "current_sprint": "S-9", "sprints": [],
         "needs": [], "merge": {}},
        {"name": "broke-2", "state": "failed", "host": "", "current_sprint": "", "sprints": [],
         "needs": [], "merge": {}}]
    tracks["proj"]["slots"] = {
        "slot-2": {"disk_pct": 42, "foundry": __version__, "image": fleet.SLOT_IMAGE_RELEASE,
                   "image_created": "2026-12-12T03:04:05"},
        "slot-3": {"disk_pct": 92, "foundry": __version__, "image": "",
                   "image_created": "2026-11-20T10:00:00"},
        "slot-4": {"disk_pct": 50, "foundry": __version__, "image": "0.181.200",
                   "image_pending": "v0.181.300"}}
    svc.machines.claim("proj", "coordinator", "ws-pc", "10.0.0.9")
    _beat(client, "coordinator", "ws-pc", "0.181.279", features=["tracks", "track_lanes"],
          tracks=tracks)
    _beat(client, "client", "ws-pc", "0.181.275", client_version="0.181.275",
          manager_version="0.181.270", features=["stack_control"], components=[])
    # slot-2 and slot-3's last secrets pull was refused: the store was locked
    for name in ("slot-2", "slot-3"):
        svc.secret_store.record_pull(name, "10.0.0.2", "slot-secrets/1", "http", "proj",
                                     name, [], "locked", "secret_store_locked")


def test_fleet_rows_show_images_failed_tracks_and_both_workstation_versions(app, client, cc):  # noqa: F811
    from foundry_router import fleet
    _fleet_env_300(app, client)
    d = client.get("/admin/api/fleet").json()
    assert d["slot_image_release"] == fleet.SLOT_IMAGE_RELEASE
    rows = {m["name"]: m for m in d["machines"]}
    ws = rows["ws-pc"]
    # B6: the client's and the coordinator's own versions, each checked against the router
    assert ws["client_version"] == "0.181.275" and ws["coordinator_version"] == "0.181.279"
    assert ws["version"] == "0.181.275" and ws["version_ok"] is False
    assert ws["coordinator_version_ok"] is False
    # the installed Foundry Client app itself (heartbeat manager_version), older than the router
    assert ws["client_app_version"] == "0.181.270" and ws["client_app_ok"] is False
    # B5: each track keeps its state; the failed ones are counted
    states = {x["track"]: x["state"] for x in ws["running"]}
    assert states["broke-1"] == "failed" and states["here-b"] == "running"
    assert ws["failed_tracks"] == 2
    # B4: the image a slot runs, checked against the last release that changed the image
    s2, s3, s4 = rows["slot-2"], rows["slot-3"], rows["slot-4"]
    assert s2["image"] == fleet.SLOT_IMAGE_RELEASE and s2["image_ok"] is True
    assert s3["image"] == "" and s3["image_ok"] is False and s3["image_created"].startswith("2026-11-20")
    assert s4["image"] == "0.181.200" and s4["image_ok"] is False and s4["image_pending"] == "v0.181.300"
    # B10: the last pull, display only
    assert s2["secrets_pull"]["outcome"] == "locked" and s4["secrets_pull"] is None


def test_fleet_warns_about_old_images_full_disks_locked_secrets_and_split_versions(app, client, cc):  # noqa: F811
    _fleet_env_300(app, client)
    w = client.get("/admin/api/fleet").json()["warnings"]
    kinds = {(x["kind"], x.get("machine")) for x in w}
    assert ("client_coordinator_mismatch", "ws-pc") in kinds
    assert ("client_app_old", "ws-pc") in kinds
    assert ("slot_image_unknown", "slot-3") in kinds and ("slot_image_old", "slot-4") in kinds
    assert not any(m == "slot-2" and k.startswith("slot_image") for k, m in kinds)
    assert ("disk_full", "slot-3") in kinds and not any(k == "disk_full" and m == "slot-2" for k, m in kinds)
    [lk] = [x for x in w if x["kind"] == "secret_store_locked"]
    assert lk["machines"] == ["slot-2", "slot-3"] and "Unlock it on Access → Secrets" in lk["text"]
    by = {(x["kind"], x.get("machine")): x["text"] for x in w}
    assert "Client runs v0.181.275 and its coordinator v0.181.279" in by[("client_coordinator_mismatch", "ws-pc")]
    assert "no release label" in by[("slot_image_unknown", "slot-3")]
    assert "v0.181.300 is built and switches at the slot's next idle" in by[("slot_image_old", "slot-4")]
    assert "92% full" in by[("disk_full", "slot-3")] and "slot-keep" in by[("disk_full", "slot-3")]
    # a slot whose upkeep never read an image (an older coordinator) gets no image warning
    assert not any(k.startswith("slot_image") for k, m in
                   {(x["kind"], x.get("machine")) for x in
                    client.get("/admin/api/fleet").json()["warnings"]} if m == "slot-2")



def test_the_client_app_version_is_checked_against_the_router_and_escaped(app, client, cc):  # noqa: F811
    """Review 5: an app as new as the router, or newer, is not flagged."""
    svc = app.state.services
    _deploy(app, "proj")
    svc.machines.claim("proj", "coordinator", "ws-a", "10.0.0.9")
    _beat(client, "coordinator", "ws-a", __version__, features=["tracks"], tracks=TRACKS)
    _beat(client, "client", "ws-a", __version__, client_version=__version__, manager_version=__version__,
          components=[])
    rows = {m["name"]: m for m in client.get("/admin/api/fleet").json()["machines"]}
    assert rows["ws-a"]["client_app_version"] == __version__ and rows["ws-a"]["client_app_ok"] is True
    _beat(client, "client", "ws-a", __version__, client_version=__version__, manager_version="99.0.0",
          components=[])
    d = client.get("/admin/api/fleet").json()
    assert {m["name"]: m for m in d["machines"]}["ws-a"]["client_app_ok"] is True
    assert not any(w["kind"] == "client_app_old" for w in d["warnings"])


# ---- v0.181.379: which machine holds the whole history of a game

def _copy(client, copy, host="ws-pc"):
    tracks = {"proj": {**TRACKS["proj"], "junction": {"disk_pct": 61, "copy": copy}}}
    _beat(client, "coordinator", host, __version__, features=["tracks"], tracks=tracks)


def _project(client):
    d = client.get("/admin/api/fleet").json()
    return next(p for p in d["projects"] if p["id"] == "proj")["full_copy"], \
        {w["kind"]: w["text"] for w in d["warnings"]}


def test_fleet_names_the_machine_with_the_full_copy(app, client, cc):  # noqa: F811
    _fleet_env(app, client)
    assert _project(client)[0] is None                          # an older coordinator does not say
    _copy(client, {"whole": True, "ok": True, "at": 1000.0, "last_ok": 1000.0})
    got, warns = _project(client)
    assert got == {"machine": "ws-pc", "whole": True, "ok": True, "at": 1000.0, "why": ""}
    assert not {"no_full_copy", "full_copy_fault"} & set(warns)
    _copy(client, {"whole": True, "ok": False, "at": 1000.0, "why": "missing blob 1234"})
    assert "missing blob 1234" in _project(client)[1]["full_copy_fault"]
    _copy(client, {"whole": False})
    got, warns = _project(client)
    assert got["whole"] is False and "--refetch" in warns["no_full_copy"] and "ws-pc" in warns["no_full_copy"]
    _copy(client, {"whole": "yes", "ok": "<b>"})
    assert _project(client)[0] is None


def test_two_workstations_of_one_project_the_order_of_their_reports_changes_nothing(app, client, cc):  # noqa: F811
    _fleet_env(app, client)
    sound, part = {"whole": True, "ok": True, "at": 1000.0}, {"whole": False}
    for order in (("ws-pc", "ws-2"), ("ws-2", "ws-pc")):
        for h in order:
            _copy(client, sound if h == "ws-pc" else part, h)
        got, warns = _project(client)
        assert got["machine"] == "ws-pc" and got["whole"] is True and "no_full_copy" not in warns
        assert FL.full_copy_elsewhere(app.state.services, "proj", [], "ws-2") is True
        assert FL.full_copy_elsewhere(app.state.services, "proj", [], "ws-pc") is False
    bad = {"whole": True, "ok": False, "at": 1000.0, "why": "missing blob 1234"}
    _copy(client, bad, "ws-2")                                   # two whole copies, one with a fault
    got, warns = _project(client)
    assert got["machine"] == "ws-pc" and "ws-2" in warns["full_copy_fault"] and "ws-pc holds" in warns["full_copy_fault"]
    _copy(client, bad)
    assert "No other machine" in _project(client)[1]["full_copy_fault"]
    _copy(client, part)
    _copy(client, part, "ws-2")
    warn = _project(client)[1]["no_full_copy"]
    assert warn.index("--refetch --no-filter origin") < warn.index("--unset")


def test_a_whole_copy_on_a_computer_that_is_off_is_not_lost(app, client, cc, monkeypatch):  # noqa: F811
    _fleet_env(app, client)
    _copy(client, {"whole": True, "ok": True, "at": 1000.0})
    _copy(client, {"whole": False}, "ws-2")
    real, away = FL._sources, [0]

    def sources(svc):
        return [{**s, "fresh": False, "last_seen": time.time() - away[0]}
                if s.get("kind") == "coordinator" and s.get("host") == "ws-pc" else s for s in real(svc)]
    monkeypatch.setattr(FL, "_sources", sources)
    for away[0], lost in ((3600 * 10, False), (86400 * 8, True)):
        got, warns = _project(client)
        assert (got["machine"], got["whole"]) == (("ws-2", False) if lost else ("ws-pc", True))
        assert ("no_full_copy" in warns) is lost
        assert FL.full_copy_elsewhere(app.state.services, "proj", [], "ws-3") is False    # only one that reports now


def test_a_new_workstation_takes_the_recent_history_when_another_one_has_it_all(app, client, cc):  # noqa: F811
    _fleet_env(app, client)

    def enrol(name, hostname):
        r = client.post("/admin/api/machines", json={"kind": "workstation", "name": name, "project": "proj"})
        assert r.status_code == 200, r.text
        r = client.post("/v1/foundry/enroll", json={"code": r.json()["code"], "hostname": hostname})
        assert r.status_code == 200, r.text
        return r.json()["game"].get("recent_only", False)
    assert enrol("ws-a", "a") is False                          # nobody is known to have it all
    _copy(client, {"whole": False})
    assert enrol("ws-b", "b") is False
    _copy(client, {"whole": True, "ok": False, "why": "x"})
    assert enrol("ws-c", "c") is False                          # the one that has it has a fault
    _copy(client, {"whole": True})
    assert enrol("ws-d", "d") is True
    assert enrol("ws-e", "WS-PC") is False                      # that machine itself, installed anew


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_shows_the_full_copy(tmp_path):
    ui = (Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")

    def fn(name):
        return ui[ui.index(f"function {name}("):ui.index("\n}\n", ui.index(f"function {name}(")) + 3]
    rows = [None, {"machine": "ws-pc", "whole": True, "ok": True, "at": 1, "why": ""},
            {"machine": "<b>x", "whole": True, "ok": False, "at": None, "why": '"><img>'},
            {"machine": "ws-pc", "whole": False, "ok": None, "at": None, "why": ""}]
    f = tmp_path / "c.js"
    f.write_text("\n".join([re.search(r"^const esc = .*$", ui, re.M).group(0), fn("fleetAgo"), fn("fleetCopy"),
                            f"process.stdout.write(JSON.stringify({json.dumps(rows)}.map(fleetCopy)));"]), encoding="utf-8")
    p = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    none, good, bad, part = json.loads(p.stdout)
    assert "not reported" in none and "ws-pc" in good and ">checked<" in good and "days ago" in good
    assert "check failed" in bad and "<img>" not in bad and "<b>" not in bad and ">none<" in part
    assert "fleetCopy(p.full_copy)" in ui and ">full copy</th>" in ui


def test_a_slots_last_reading_counts_as_heard_and_says_when_it_is_old(app, client, cc):  # noqa: F811
    """v0.181.424: also while a track holds the slot; the last good values stay while it does not answer."""
    import copy
    _fleet_env(app, client)
    now = time.time()
    seen = copy.deepcopy(TRACKS)
    seen["proj"]["slots"]["slot-2"].update(
        disk_at=now - 1200, lost={"ts": now - 600, "why": "no route", "min": 20}, foundry="0.181.1",
        specs={"level": "ok", "rows": [], "ts": now - 1200, "failed": "timed out", "failed_at": now - 5})
    seen["proj"]["slots"]["slot-3"].update(disk_at=now + 9e6)                        # a wrong clock moves nothing
    _beat(client, "coordinator", "ws-pc", "0.181.1", features=["tracks", "track_lanes"], tracks=seen)
    rows = {m["name"]: m for m in client.get("/admin/api/fleet").json()["machines"]}
    s2 = rows["slot-2"]
    assert abs(s2["last_seen"] - (now - 1200)) < 2 and s2["disk_pct"] == 42 and s2["version"] == "0.181.1"
    assert abs(s2["lost"]["read"] - (now - 1200)) < 2 and s2["lost"]["why"] == "no route"
    assert s2["specs"]["failed"] == "timed out" and abs(s2["specs"]["ts"] - (now - 1200)) < 2
    assert "lost" not in rows["slot-3"] and (rows["slot-3"]["last_seen"] or 0) < now + 300
