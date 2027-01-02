"""v0.181.435: what the Setup / Components page and `foundry-client provision` say about the tools
of a PC that was not set up by them. Each point through the page's route and the command, on a
made-up Windows and Linux machine: nothing is installed, and no check downloads or runs npx."""
import copy
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomli_w

from foundry_client import api
from foundry_client.provision import cli as CLI
from foundry_client.provision import here as HERE
from foundry_client.provision.runner import Result
from tests.test_provision import FakeRunner, recorded
from tests.win_ps import shells

from .test_setup_wizard import ENROL, env  # noqa: F401  (the page with a made-up machine)

ROOT = Path(__file__).resolve().parents[2]
OSES = ("windows", "linux")
SHELLS = shells()
PKG = "@chrrxs/robloxstudio-mcp"
ROJO = b"the pinned Rojo plugin"
PIN = "50a8d83db87deab4d65fd6100eb74396de232355b1ae89c641035d02c49db6f4"


class Machine(FakeRunner):
    """FakeRunner with what runs on it (the command asks the machine, the page the manager)."""

    def __init__(self, os_name):
        super().__init__(os_name)
        self.alive, self.ports, self.studio = set(), set(), False

    def pid_alive(self, pid):
        return pid in self.alive

    def port_open(self, port):
        return port in self.ports

    def studio_open(self):
        return self.studio


def at(r, *parts):
    """A path on the machine: Studio's Plugins folder, the app data, npm's cache."""
    win = r.os == "windows"
    base = {"plugins": "C:/Users/u/AppData/Local/Roblox/Plugins" if win else
            "/home/u/.local/share/vinegar/prefixes/studio/drive_c/users/u/AppData/Local/Roblox/Plugins",
            "npx": "C:/Users/u/AppData/Local/npm-cache/_npx" if win else "/home/u/.npm/_npx",
            "app": "C:/work/foundry" if win else "/work/foundry",
            "game": "C:/work/game" if win else "/work/game",
            "client": "C:/Users/u/AppData/Roaming/FoundryClient" if win
            else "/home/u/.config/foundry-client",
            "state": "C:/work/state" if win else "/work/state"}
    return "/".join([base[parts[0]], *parts[1:]])


def machine(os_name):
    r = Machine(os_name)
    r.files[at(r, "plugins", "other.rbxm")] = b"another plugin"
    return r


def kilo_file(r, *command, name="kilo.jsonc", key="robloxstudio-mcp"):
    r.files[at(r, "game", name)] = ("{ // Kilo\n " + json.dumps("mcp") + ": " + json.dumps({
        key: {"type": "local", "command": list(command), "enabled": True,
              "environment": {"SOME_KEY": "k-very-secret"}}}) + ",}").encode()


def npx_copy(r, version, plugin, where="a1"):
    base = at(r, "npx", where, "node_modules", PKG)
    r.files[base + "/package.json"] = json.dumps({"version": version}).encode()
    r.files[base + "/studio-plugin/MCPPlugin.rbxmx"] = plugin


def runs_foundry(r, mcp="3.6.0", **comps):
    """Settings of a PC that runs Foundry from its own checkout, and that checkout."""
    r.files[at(r, "app", "foundry_coordinator", "mcp_stdio.py")] = (
        f'X = 1\nCOMMUNITY_PACKAGE = "{PKG}@{mcp}"\n').encode()
    r.files[at(r, "app", "foundry_coordinator", "service.py")] = b"# the coordinator"
    r.files[at(r, "app", "foundry_router", "__init__.py")] = b'__version__ = "0.181.435"\n'
    r.files[at(r, "state", "coordinator.sqlite")] = b"a coordinator has worked here"
    return {"client": {"backend_url": "http://192.0.2.10:11435", "state_dir": at(r, "state")},
            "workspace": {"game": at(r, "game"), "deploy": at(r, "app"), "project": "game",
                          "profiles": at(r, "app", "foundry_coordinator", "projects")},
            "components": {"kilo": {"enabled": True, "port": 4096},
                           "coordinator": {"enabled": True}, **comps}}


class Seen:
    """The same question asked both ways: rows by component, and what the answer says of the PC."""

    def __init__(self, env, capsys, r, cfg=None, manifest=""):
        self.env, self.capsys, self.r, self.manifest = env, capsys, r, str(manifest)
        mgr, svc = env["mgr"], env["svc"]
        for part, values in (cfg or {}).items():
            for k, v in values.items():
                if isinstance(v, dict):
                    mgr.cfg[part].setdefault(k, {}).update(copy.deepcopy(v))
                else:
                    mgr.cfg[part][k] = v
        svc.runner_factory, svc.manifest_path = (lambda: r), self.manifest
        if cfg:
            r.files[at(r, "client", "client.toml")] = tomli_w.dumps(cfg).encode()

    def page(self):
        a = self.env["c"].get("/api/provision/components?fresh=true")
        assert a.status_code == 200, a.text
        assert "k-very-secret" not in a.text
        return {c["id"]: c for c in a.json()["components"]}

    def command(self, *args):
        rc = CLI.main([*args, *(["--manifest", self.manifest] if self.manifest else [])],
                      runner=self.r)
        out = self.capsys.readouterr().out
        assert "k-very-secret" not in out
        return rc, out

    def listed(self):
        rc, out = self.command("--json")
        assert rc == 0
        return {c["id"]: c for c in json.loads(out)["components"]}

    def both(self, cid):
        """The row of the page; the command's says the same."""
        p, c = self.page()[cid], self.listed()[cid]
        same = ("state", "version", "detail", "note", "without", "in_use", "path")
        assert {k: p[k] for k in same} == {k: c[k] for k in same}
        rc, text = self.command()
        assert rc == 0 and (p["note"] in text) and p["detail"] in text
        ran = [" ".join(x) for x in self.r.calls]
        assert not [x for x in ran if "npx" in x or " install" in x], ran      # a check only looks
        assert not self.r.downloads
        return p

    def plan(self, cid, action="install"):
        p = self.env["c"].post("/api/provision/plan", json={"components": [cid],
                                                            "action": action}).json()
        return {s["component"]: s for s in p["steps"]}

    def do(self, cid, action="install"):
        a = self.env["c"].post("/api/provision/apply", json={"components": [cid],
                                                             "action": action})
        assert a.status_code == 200, a.text
        j = self.env["c"].get("/api/provision/job").json()
        return j["job"]["state"], [e for e in j["events"] if e.get("component") == cid]


@pytest.fixture()
def rojo_pin(tmp_path):
    """The real manifest with the SHA-256 of a made-up Rojo plugin."""
    f = tmp_path / "components.toml"
    f.write_text((ROOT / "install" / "components.toml").read_text(encoding="utf-8").replace(
        PIN, hashlib.sha256(ROJO).hexdigest()), encoding="utf-8")
    return f


def with_rojo_download(r):
    r.web["https://github.com/rojo-rbx/rojo/releases/download/v7.7.1/Rojo.rbxm"] = ROJO
    return r


# ------------------------------------------------------------------------------- 1 Blender

def test_blender_from_its_own_installer_is_found_newest_patch_of_the_line(env, capsys):
    r = machine("windows")
    for v, out in (("4.5", "Blender 4.5.10"), ("5.0", "Blender 5.0.2")):
        p = f"C:/Program Files/Blender Foundation/Blender {v}/blender.exe"
        r.files[p], r.versions[p] = b"exe", out
    s = Seen(env, capsys, r)
    b = s.both("blender")
    assert (b["state"], b["version"]) == ("ok", "4.5.10") and "Blender 4.5" in b["path"]
    assert "tested with 4.5.12" in b["note"] and b["blocked"] == ""
    assert s.plan("blender")["blender"]["action"] == "keep"
    assert not b["removable"] and not b["remove_forceable"]      # Foundry cannot take that one away
    assert "its own installer" in b["remove_note"]


@pytest.mark.parametrize("os_name", OSES)
def test_blender_where_the_clients_setting_says(env, capsys, os_name):
    r = machine(os_name)
    p = "D:/apps/blender.exe" if os_name == "windows" else "/data/apps/blender"
    r.files[p], r.versions[p] = b"exe", "Blender 4.5.12"
    s = Seen(env, capsys, r, {"components": {"blender": {"path": p}}})
    b = s.both("blender")
    assert (b["state"], b["version"], b["note"]) == ("ok", "4.5.12", "")
    # a setting that names nothing: what is there counts, and the setting is named
    gone = machine(os_name)
    gone.program("blender", "Blender 4.5.12")
    b = Seen(env, capsys, gone, {"components": {"blender": {"path": p}}}).both("blender")
    assert b["state"] == "ok" and p in b["note"] and "not there" in b["note"]


@pytest.mark.parametrize("os_name", OSES)
def test_another_blender_line_is_named_and_none_is_missing(env, capsys, os_name):
    r = machine(os_name)
    r.program("blender", "Blender 5.0.2")
    b = Seen(env, capsys, r).both("blender")
    assert b["state"] == "wrong_version" and "5.0.2 is installed" in b["detail"] and "4.5.x" in b["detail"]
    assert Seen(env, capsys, machine(os_name)).both("blender")["state"] == "missing"


# ------------------------------------------------------------------------------- 2 Rojo's plugin

@pytest.mark.parametrize("os_name", OSES)
def test_the_plugin_rojo_itself_installs_counts_and_never_gets_a_second_one(env, capsys, os_name,
                                                                            rojo_pin):
    r = with_rojo_download(machine(os_name))
    mine = at(r, "plugins", "RojoManagedPlugin.rbxm")
    r.files[mine] = b"another build"
    s = Seen(env, capsys, r, manifest=rojo_pin)
    p = s.both("rojo-plugin")
    assert p["state"] == "there" and p["version"] == "" and "RojoManagedPlugin.rbxm" in p["detail"]
    assert s.plan("rojo-plugin")["rojo-plugin"]["action"] == "keep"
    state, events = s.do("rojo-plugin")                          # Install leaves it alone
    assert state == "done" and r.files[mine] == b"another build" and not r.downloads
    # Repair writes over that file and says which
    st = s.plan("rojo-plugin", "repair")["rojo-plugin"]
    assert "RojoManagedPlugin.rbxm is replaced" in st["warnings"][0]
    state, events = s.do("rojo-plugin", "repair")
    assert state == "done" and "RojoManagedPlugin.rbxm" in events[-1]["detail"]
    assert [f for f in r.files if "Plugins/Rojo" in f] == [mine] and r.files[mine] == ROJO
    r.downloads.clear()
    assert s.both("rojo-plugin")["version"] == "7.7.1"


@pytest.mark.parametrize("os_name", OSES)
def test_two_rojo_plugins_are_named_and_none_is_deleted(env, capsys, os_name, rojo_pin):
    r = with_rojo_download(machine(os_name))
    r.files[at(r, "plugins", "RojoManagedPlugin.rbxm")] = b"another build"
    r.files[at(r, "plugins", "Rojo.rbxm")] = ROJO
    s = Seen(env, capsys, r, manifest=rojo_pin)
    p = s.both("rojo-plugin")
    assert p["state"] == "double" and "delete RojoManagedPlugin.rbxm" in p["detail"]
    assert "keep Rojo.rbxm" in p["detail"] and p["blocked"]
    for action in ("install", "repair"):
        state, events = s.do("rojo-plugin", action)
        assert state == "failed" and "delete RojoManagedPlugin.rbxm" in events[-1]["detail"]
    assert len([f for f in r.files if "Plugins/Rojo" in f]) == 2 and not r.downloads


@pytest.mark.parametrize("os_name", OSES)
def test_a_plugin_foundry_put_there_earlier_is_known_to_be_older(env, capsys, os_name, rojo_pin):
    r = with_rojo_download(machine(os_name))
    mine = at(r, "plugins", "Rojo.rbxm")
    r.files[mine] = b"the 7.6 plugin"
    recorded(r, "rojo-plugin")
    rec = next(f for f in r.files if f.endswith("installed.json"))
    d = json.loads(r.files[rec])
    d["components"]["rojo-plugin"].update(version="7.6.1", sha256=hashlib.sha256(
        b"the 7.6 plugin").hexdigest())
    r.files[rec] = json.dumps(d).encode()
    s = Seen(env, capsys, r, manifest=rojo_pin)
    p = s.both("rojo-plugin")
    assert (p["state"], p["version"]) == ("wrong_version", "7.6.1")
    assert s.do("rojo-plugin")[0] == "done" and r.files[mine] == ROJO
    r.files[mine] = b"put there by a person since"                # no longer the recorded file
    assert Seen(env, capsys, r, manifest=rojo_pin).page()["rojo-plugin"]["state"] == "there"


# ------------------------------------------------------------------------------- 3 the MCP server

@pytest.mark.parametrize("os_name", OSES)
def test_the_server_npx_starts_is_shown_with_its_version_and_its_plugin(env, capsys, os_name):
    r = machine(os_name)
    r.program("npm", "")                                         # npm ls: no such global package
    cfg = runs_foundry(r)
    kilo_file(r, "cmd", "/c", "npx", "-y", f"{PKG}@3.6.0")
    npx_copy(r, "3.5.0", b"plugin 3.5", "a0")
    npx_copy(r, "3.6.0", b"plugin 3.6", "a1")
    plug = at(r, "plugins", "MCPPlugin.rbxmx")
    r.files[plug] = b"plugin 3.6"
    s = Seen(env, capsys, r, cfg)
    m = s.both("studio-mcp")
    assert (m["state"], m["version"]) == ("ok", "3.6.0")
    assert "coordinator starts 3.6.0" in m["note"] and "Kilo starts 3.6.0 (kilo.jsonc)" in m["note"]
    assert "npx brings it" in m["note"]
    assert (s.both("studio-mcp-plugin")["state"], s.page()["studio-mcp-plugin"]["version"]) == ("ok", "3.6.0")
    # the plugin of another version: a clear warning, and Install takes the right file from npx's copy
    r.files[plug] = b"plugin 3.5"
    p = s.both("studio-mcp-plugin")
    assert p["state"] == "wrong_version" and "the plugin is 3.5.0" in p["detail"]
    assert "3.6.0" in p["detail"] and "refuse each other" in p["detail"]
    assert s.do("studio-mcp-plugin")[0] == "done" and r.files[plug] == b"plugin 3.6"
    # no file of that version on this PC: said, not guessed
    for f in [f for f in r.files if "_npx/a1" in f]:
        del r.files[f]
    r.files[plug] = b"something else"
    p = s.both("studio-mcp-plugin")
    assert p["state"] == "there" and "could not be compared" in p["detail"]


@pytest.mark.parametrize("os_name", OSES)
def test_mixed_older_and_unfixed_servers_are_said_with_the_file(env, capsys, os_name):
    r = machine(os_name)
    r.program("npm", "")
    cfg = runs_foundry(r)
    kilo_file(r, "npx", "-y", f"{PKG}@3.5.0")
    s = Seen(env, capsys, r, cfg)
    m = s.both("studio-mcp")
    assert m["state"] == "wrong_version" and "different versions are started" in m["detail"]
    assert "3.5.0 (kilo.jsonc)" in m["detail"] and "Write 3.6.0 there" in m["blocked"]
    state, events = s.do("studio-mcp")                           # an install would change nothing
    assert state == "failed" and "would not change what is started" in events[-1]["detail"]
    assert not [c for c in r.calls if "install" in c]
    kilo_file(r, "npx", "-y", PKG + "@latest")
    assert "no fixed version" in s.both("studio-mcp")["detail"]
    r.files[at(r, "game", "kilo.jsonc")] = b"{ broken"           # could not look: not ok, not missing
    m = s.both("studio-mcp")
    assert m["state"] == "ok" and "Could not read kilo.jsonc" in m["note"]
    del r.files[at(r, "app", "foundry_coordinator", "mcp_stdio.py")]
    m = s.both("studio-mcp")
    assert m["state"] == "unknown" and "could not check" in m["detail"]


def test_a_server_on_another_machine_or_switched_off_is_not_counted():
    from foundry_client.provision.here import read, started
    assert started(["ssh", "-i", "k", "u@192.0.2.9", "docker exec -i c robloxstudio-mcp"]) == {}
    assert started(["npx", "-y", PKG + "@3.7.0"]) == {"version": "3.7.0", "how": "npx"}
    assert started(["C:/n/robloxstudio-mcp.cmd"]) == {"version": "", "how": "program"}
    assert started("npx") == {} and started(["node", "x.js"]) == {}
    r = machine("linux")
    cfg = runs_foundry(r)
    kilo_file(r, "npx", "-y", f"{PKG}@3.5.0")
    r.files[at(r, "game", "kilo.jsonc")] = r.files[at(r, "game", "kilo.jsonc")].replace(
        b'"enabled": true', b'"enabled": false')
    assert [e["who"] for e in read(r, cfg).mcp] == ["the coordinator"]


# ------------------------------------------------------------------------------- 4 Node

@pytest.mark.parametrize("os_name", OSES)
def test_a_newer_node_is_a_note_and_blocks_nothing(env, capsys, os_name):
    r = machine(os_name)
    r.program("node", "v24.19.0")
    s = Seen(env, capsys, r)
    d = s.both("node")
    assert d["state"] == "ok" and "newer than 22.21.0" in d["note"] and not d["blocked"]
    assert "ninstall" not in json.dumps([d["note"], d["detail"], d["repair_blocked"]])
    assert list(s.plan("kilo")) == ["kilo"] and not s.plan("kilo")["kilo"].get("blocked")
    r.program("node", "v22.10.0")
    d = s.both("node")
    assert d["state"] == "ok" and "tested with 22.21.0" in d["note"]
    r.program("node", "v20.11.0")
    d = s.both("node")
    assert d["state"] == "wrong_version" and "22 or newer" in d["detail"] and not d["blocked"]


# ------------------------------------------------------------------------------- 5 luau-lsp

@pytest.mark.parametrize("os_name", OSES)
def test_a_missing_luau_lsp_says_what_does_not_work_and_holds_nothing_up(env, capsys, os_name):
    s = Seen(env, capsys, machine(os_name))
    d = s.both("luau-lsp")
    assert d["state"] == "missing" and d["optional"] and "type check" in d["without"]
    assert s.plan("luau-lsp")["luau-lsp"]["action"] == "install"
    doc = env["c"].get("/api/setup/doctor").json()
    assert d["without"] in [a["detail"] for a in doc["attention"] if a["id"] == "luau-lsp"]
    s.r.program("luau-lsp", "1.70.1")
    assert s.both("luau-lsp")["without"] == ""


# ------------------------------------------------------------------------------- 6 Kilo / OpenCode

@pytest.mark.parametrize("os_name", OSES)
@pytest.mark.parametrize("cid,old,want,new", [("kilo", "7.8.32", "7.8.40", "7.11.5"),
                                              ("opencode", "2.3.2", "2.5.1", "2.7.0")])
def test_an_older_coding_client_is_a_gap_and_a_newer_one_a_note(env, capsys, os_name, cid, old,
                                                                want, new):
    r = machine(os_name)
    r.program("node", "v24.19.0")
    r.program(cid, old)
    s = Seen(env, capsys, r)
    d = s.both(cid)
    assert d["state"] == "wrong_version" and d["version_wanted"] == want
    assert f"{old} is installed; this release was tested with {want}" in d["detail"]
    assert "Updating Foundry does not update this tool" in d["detail"]
    warn = " ".join(s.plan(cid)[cid]["warnings"])
    assert ("kilo.db" in warn and "copy the file first" in warn) == (cid == "kilo")
    r.program(cid, new)
    d = s.both(cid)
    assert d["state"] == "ok" and f"newer than {want}" in d["note"]
    assert f"replaced by the older {want}" in " ".join(s.plan(cid, "repair")[cid]["warnings"])


@pytest.mark.parametrize("os_name", OSES)
def test_a_tool_in_use_is_not_changed_and_a_new_one_can_still_come(env, capsys, os_name):
    r = machine(os_name)
    r.program("node", "v24.19.0")
    r.program("npm", "")
    r.program("kilo", "7.8.32")
    cfg = runs_foundry(r)
    s = Seen(env, capsys, r, cfg)
    env["mgr"].procs["coordinator"].state = "running"            # the page asks the manager
    r.files[at(r, "state", "coordinator.heartbeat")] = json.dumps(
        {"ts": time.time(), "pid": 77}).encode()                 # the command the machine
    r.alive.add(77)
    d = s.both("kilo")
    assert "The coordinator runs on this PC now" in d["in_use"] and d["blocked"] == d["in_use"]
    for action in ("install", "repair", "uninstall"):
        st = s.env["c"].post("/api/provision/plan", json={
            "components": ["kilo"], "action": action, "force": ["kilo"]}).json()["steps"][0]
        assert "Stop it first" in st["blocked"] and not st["elevated"], action
    state, events = s.do("kilo")
    assert state == "failed" and "a tool in use is not changed" in events[-1]["detail"]
    rc, out = s.command("--apply", "--components", "kilo", "--no-elevate")
    assert rc == 1 and "a tool in use is not changed" in out
    assert not [c for c in r.calls if "install" in c or "uninstall" in c]
    assert not s.plan("luau-lsp")["luau-lsp"].get("blocked")      # not there: nothing uses it
    env["mgr"].procs["coordinator"].state = "stopped"
    assert s.page()["kilo"]["in_use"] == d["in_use"]              # the page sees the heartbeat too
    r.alive.clear()
    assert s.both("kilo")["in_use"] == ""
    r.ports.add(4096)                                            # Kilo's server alone is enough
    env["mgr"].procs["kilo"].state = "running"
    assert "The Kilo server runs" in s.both("kilo")["in_use"]


# ------------------------------------------------------------------------------- 7 Foundry is here

@pytest.mark.parametrize("os_name", OSES)
def test_a_pc_that_runs_foundry_is_told_so_and_gets_no_second_one(env, capsys, os_name):
    r = machine(os_name)
    c = env["c"]
    assert c.get("/api/setup").json()["runs_here"] == {}
    assert c.get("/api/setup").json()["show_wizard"] is True
    env["svc"].runner_factory = lambda: r
    assert any(x["selected"] for x in c.get("/api/provision/components?fresh=true").json()["components"])
    s = Seen(env, capsys, r, runs_foundry(r))
    st = c.get("/api/setup").json()
    h = st["runs_here"]
    assert not st["show_wizard"] and h["same"] is False and h["checkout"] == at(r, "app")
    assert (h["version"], h["router"], h["projects"]) == ("0.181.435", "http://192.0.2.10:11435", ["game"])
    rows = s.page().values()
    assert not [x for x in rows if x["selected"]] and [x for x in rows if x["uses"]]
    assert h["text"] in s.command()[1]                           # the command says it too
    # the server refuses the second installation until a person says so
    d = env["tmp"] / "cfg" / "setup"
    d.mkdir(parents=True, exist_ok=True)
    (d / "enrolment.json").write_text(json.dumps({**ENROL, "keys": {}, "fresh": False}), encoding="utf-8")
    a = c.post("/api/setup/apply", json={"components": []})
    assert a.status_code == 409 and "Set up anyway" in a.json()["error"]
    assert c.get("/api/provision/job").json()["job"] is None
    assert c.post("/api/setup/apply", json={"components": [], "anyway": True}).status_code == 200


def test_settings_alone_are_not_a_running_foundry():
    """Enrolled, but the checkout is not there yet, the coordinator is off or has never run: the
    wizard goes on."""
    from foundry_client.provision.here import read
    r = machine("windows")
    cfg = runs_foundry(r)
    assert read(r, cfg).runs["kind"] == "workstation"
    assert read(r, {**cfg, "components": {"coordinator": {"enabled": False}}}).runs == {}
    assert read(machine("windows"), cfg).runs == {}
    del r.files[at(r, "state", "coordinator.sqlite")]
    assert read(r, cfg).runs == {}
    slot = {**cfg, "lane": {"enabled": True, "root": "C:/lanes"},
            "components": {"coordinator": {"enabled": False}}}
    assert read(r, slot).runs["kind"] == "slot"


# ------------------------------------------------------------------------------- honest both ways

@pytest.mark.parametrize("os_name", OSES)
def test_a_program_that_does_not_answer_is_could_not_check(env, capsys, os_name):
    r = machine(os_name)
    r.program("kilo", "7.8.40")
    r.fail["--version"] = 124                                    # no answer in time
    s = Seen(env, capsys, r)
    d = s.both("kilo")
    assert d["state"] == "unknown" and "could not be checked" in d["detail"] and d["path"]
    r.fail.clear()
    r.versions[r.path["kilo"]] = "a build of my own"
    assert s.both("kilo")["state"] == "there"
    r.files[at(r, "client", "client.toml")] = b"not = [toml"     # the settings themselves
    rc, out = s.command()
    assert rc == 0 and "settings could not be read" in out


BEFORE = {  # the plan for a PC with nothing on it: component, action, elevated on Windows, on Linux
    "git": ("install", True, True), "python": ("install", True, True),
    "node": ("install", True, True), "pwsh": ("install", True, True),
    "kilo": ("install", False, True), "opencode": ("install", False, True),
    "studio-mcp": ("install", False, True), "luau-lsp": ("install", False, True),
    "roblox-studio": ("manual", False, False), "rokit": ("install", False, True),
    "studio-mcp-plugin": ("install", False, None), "rojo-plugin": ("install", False, None),
    "blender": ("install", False, True), "rojo": ("later", False, False),
    "selene": ("later", False, False), "stylua": ("later", False, False)}


@pytest.mark.parametrize("os_name", OSES)
def test_a_pc_with_nothing_on_it_gets_the_same_plan_as_before(env, capsys, os_name):
    r = Machine(os_name)
    s = Seen(env, capsys, r)
    rc, out = s.command("--plan", "--json", "--components", "all")
    mine = json.loads(out)
    page = env["c"].post("/api/provision/plan", json={"components": list(BEFORE)}).json()
    for p in (mine, page):
        got = {x["component"]: (x["action"], x["elevated"]) for x in p["steps"]}
        want = {k: (a, w if os_name == "windows" else lin) for k, (a, w, lin) in BEFORE.items()}
        want = {k: v if v[1] is not None else ("later", False) for k, v in want.items()}
        assert got == want and [x["component"] for x in p["steps"]] == list(BEFORE)
        assert p["warnings"] == [] and p["added"] == {}
        said = {x["component"]: x["detail"] for x in p["steps"]}
        assert said["node"] == "node was not found" and said["studio-mcp"] == "npm was not found"
    assert not r.calls and "already runs" not in s.command()[1]
    node = [x for x in mine["steps"] if x["component"] == "node"][0]
    assert node["detected"]["want"] == "22.21.0"                  # a fresh install takes the pin


def test_a_check_of_npm_looks_for_no_newer_npm(env, capsys):
    r = machine("windows")
    r.program("npm", "")
    envs, run = [], r.run
    r.run = lambda argv, cwd="", env=None, timeout=0: (envs.append((argv[1:], env)),
                                                       run(argv, cwd, env, timeout))[1]
    Seen(env, capsys, r).page()
    asked = [e for a, e in envs if a[:1] in (["ls"], ["root"])]
    assert asked and all(e == {"npm_config_update_notifier": "false"} for e in asked)
    assert isinstance(run(["x"]), Result)


# ------------------------------------------------------------------------------- the page itself

PAGE = r"""
const fs = require("fs"), html = fs.readFileSync(process.argv[2], "utf8"), data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const els = {}, sent = [];
const el = k => els[k] = els[k] || {innerHTML: "", textContent: "", value: "", dataset: {}, hidden: false, setAttribute() {}, querySelectorAll: () => [], append() {}, remove() {}};
globalThis.document = {querySelector: s => s === "nav" || s.startsWith("#v-") || s === "#problems" || s === "#ver" || s === "#overall" || s === "#cv-prog" || [...Object.values(els)].some(e => e.innerHTML.includes(`id="${s.slice(1)}"`)) ? el(s) : null,
  querySelectorAll: () => [], createElement: () => el("made"), body: el("body"), getElementsByName: () => []};
globalThis.location = {hash: data.hash}; globalThis.sessionStorage = {getItem: () => "", setItem() {}}; globalThis.history = {replaceState() {}};
globalThis.setInterval = () => 0; globalThis.confirm = t => { sent.push(["confirm", t]); return true; };
globalThis.fetch = async (u, o) => { sent.push([u, o.body || ""]); const k = Object.keys(data.answers).filter(x => u.startsWith("/api/" + x)).sort((a, b) => b.length - a.length)[0];
  return {ok: !!k, status: k ? 200 : 404, json: async () => k ? data.answers[k] : {}}; };
const code = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).pop();
new Function(code + "\n;globalThis.W = W;")();
const wait = ms => new Promise(r => setTimeout(r, ms));
(async () => { await wait(60); const out = {first: els["#v-setup"] ? els["#v-setup"].innerHTML : "", comps: els["#v-components"] ? els["#v-components"].innerHTML : ""};
  if (els["#su-h-anyway"] && els["#su-h-anyway"].onclick) { els["#su-h-anyway"].onclick(); await wait(30); out.step1 = els["#v-setup"].innerHTML; out.anyway = W.anyway; }
  if (data.press && els["#v-components"].onclick) { const b = {dataset: data.press, textContent: "Update"}; await els["#v-components"].onclick({target: {closest: () => b}}); }
  out.sent = sent; console.log(JSON.stringify(out)); process.exit(0); })();
"""


def show(tmp_path, answers, view, press=None):
    (tmp_path / "p.js").write_text(PAGE, encoding="utf-8")
    (tmp_path / "d.json").write_text(json.dumps({"answers": answers, "hash": f"#v={view}",
                                                 "press": press}), encoding="utf-8")
    page = Path(api.__file__).parent / "static" / "client.html"
    r = subprocess.run(["node", str(tmp_path / "p.js"), str(page), str(tmp_path / "d.json")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_setup_page_shows_what_runs_here_first(env, capsys, tmp_path):
    r = machine("windows")
    Seen(env, capsys, r, runs_foundry(r))
    answers = {p: env["c"].get("/api/" + p).json() for p in ("setup", "status", "provision/job",
                                                             "provision/components")}
    got = show(tmp_path, answers, "setup")
    assert "Foundry already runs on this PC" in got["first"] and "C:/work/foundry" in got["first"]
    assert "Enrol this PC" not in got["first"] and 'class="act primary" id="su-h-status"' in got["first"]
    assert 'class="act" id="su-h-anyway"' in got["first"]         # never the main button
    assert got["anyway"] is True and "Enrol this PC" in got["step1"] and "second" in got["step1"]
    # a new PC goes straight to step 1, as before
    answers["setup"] = {**answers["setup"], "runs_here": {}}
    got = show(tmp_path, answers, "setup")
    assert "Enrol this PC" in got["first"] and "already runs" not in got["first"]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_components_page_is_calm_and_warns_before_an_update(env, capsys, tmp_path):
    r = machine("windows")
    r.program("node", "v24.19.0")
    r.program("kilo", "7.8.32")
    s = Seen(env, capsys, r)
    answers = {p: env["c"].get("/api/" + p).json() for p in ("setup", "status", "provision/job",
                                                             "provision/components?fresh=true")}
    answers["provision/components"] = answers.pop("provision/components?fresh=true")
    answers["provision/plan"] = {"steps": list(s.plan("kilo").values())}
    answers["provision/apply"] = {"ok": True}
    got = show(tmp_path, answers, "components", {"cv": "install", "cid": "kilo"})
    rows = {x.split("</b>")[0]: x for x in got["comps"].split("<tr><td><b>")[1:]}
    node, kilo, luau = rows["Node.js 22"], rows["Kilo CLI"], rows["luau-lsp"]
    assert 'class="bad"' not in node and "st-ok" in node and "newer than 22.21.0" in node
    assert "Update to 7.8.40" in kilo and "does not update this tool" in kilo and "kilo.db" in kilo
    assert 'class="bad"' not in luau and "st-missing" not in luau and "type check" in luau
    assert "installed, updated or removed by itself" in got["comps"]
    asked = [t for k, t in got["sent"] if k == "confirm"]
    assert len(asked) == 1 and "copy the file first" in asked[0]
    assert "/api/provision/apply" in [k for k, _ in got["sent"]]


# ------------------------------------------------------------------------------- an installer's run

def fresh_from_installer(os_name):
    """What workstation.ps1 / .sh have done when they come to the tools: the release's checkout,
    client.toml from the enrolment, the game with its kilo.jsonc; nothing has run yet."""
    from foundry_client import config, workstation
    r = Machine(os_name)
    for p in ("git", "pwsh"):
        r.program(p, {"git": "git version 2.56.1", "pwsh": "7.6.9"}[p])
    r.program("node", "v22.21.0")
    if os_name == "windows":
        r.program("py", "Python 3.12.10")
    else:
        r.program("python3", "Python 3.12.3")
    root = "C:/Foundry" if os_name == "windows" else "/srv/foundry"
    enr = {**ENROL, "project": "game", "router": "http://192.0.2.10:11435"}
    L = workstation.layout(root, "game", os_name == "windows")
    cfg = workstation.merged_settings(config.DEFAULTS, workstation.client_settings(enr, L, "file"), True)
    r.files[at(r, "client", "client.toml")] = tomli_w.dumps(cfg).encode()
    r.files[L["app"] + "/foundry_coordinator/mcp_stdio.py"] = f'COMMUNITY_PACKAGE = "{PKG}@3.6.0"\n'.encode()
    r.files[L["app"] + "/foundry_router/__init__.py"] = b'__version__ = "0.181.435"\n'
    r.files[L["game"] + "/kilo.jsonc"] = json.dumps({"mcp": {"s": {"command": [
        "npx", "-y", f"{PKG}@3.6.0"]}}}).encode()
    r.files[at(r, "plugins", "other.rbxm")] = b"another plugin"
    with_npm(r)
    return r, L


def with_npm(r, root="C:/npm/node_modules"):
    """npm that installs: the global package with its plugin file, and the coding clients."""
    import tomllib
    m = tomllib.loads((ROOT / "install" / "components.toml").read_text(encoding="utf-8"))["components"]
    npm = r.path["npm"]
    have = {}

    def run(argv):
        if argv[0] != npm:
            return None
        if argv[1] == "root":
            return Result(0, root)
        if argv[1] == "ls":
            return Result(0, f"{PKG}@{have[PKG]}") if PKG in have else Result(1, "(empty)")
        if argv[1] in ("install", "uninstall"):
            pkg, _, v = argv[-1].rpartition("@") if argv[1] == "install" else (argv[-1], "", "")
            have.pop(pkg, None)
            if argv[1] == "install":
                have[pkg] = v
                if pkg == PKG:
                    r.files[f"{root}/{PKG}/package.json"] = json.dumps({"version": v}).encode()
                    r.files[f"{root}/{PKG}/studio-plugin/MCPPlugin.rbxmx"] = b"plugin " + v.encode()
                for n in ("kilo", "opencode"):
                    if m[n][r.os]["package"] == pkg:
                        r.program(n, v)
            return Result(0, "")
        return None
    for c in m.values():
        rec = c.get(r.os) or {}
        if rec.get("kind") == "npm":
            r.npm_integrity[f"{rec['package']}@{c['version']}"] = rec["integrity"]
    r.on_run.insert(0, ("npm", run))
    return have


TOOLS = "kilo,opencode,studio-mcp,studio-mcp-plugin"


def test_a_fresh_pc_gets_the_server_and_its_plugin_as_workstation_ps1_runs(capsys, tmp_path):
    ps1 = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    call = "foundry_client provision --apply --components $Components --enrollment $enrollFile --game $game"
    order = [ps1.index("clone -q --branch \"v$version\""), ps1.index("foundry_client workstation apply"),
             ps1.index("foundry_client workstation profile"), ps1.index(call)]
    assert order == sorted(order)                        # the settings and the checkout come first
    r, L = fresh_from_installer("windows")
    (tmp_path / "enrol.json").write_text(json.dumps(ENROL), encoding="utf-8")
    rc = CLI.main(["--apply", "--no-elevate", "--components", TOOLS, "--enrollment",
                   str(tmp_path / "enrol.json"), "--game", L["game"]], runner=r)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "already runs Foundry" not in out and "npx brings" not in out
    assert [c[-1] for c in r.calls if c[1:3] == ["install", "-g"]][-1] == f"{PKG}@3.6.0"
    assert r.files[at(r, "plugins", "MCPPlugin.rbxmx")] == b"plugin 3.6.0"


def test_a_fresh_pc_gets_them_as_workstation_sh_runs(capsys, tmp_path):
    sh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    root_call, user_call = "src_py provision --apply --machine-only", "provision --apply --user-only --no-elevate"
    order = [sh.index("SUMMARY=$(cd \"$ROOT\" && as_user \"$FPY\" -m foundry_client workstation apply"),
             sh.index("foundry_client workstation profile"), sh.index(root_call), sh.index(user_call)]
    assert order == sorted(order)
    assert 'FOUNDRY_CLIENT_CONFIG="$HOME_DIR/.config/foundry-client/client.toml" \\\n' \
           f"            {root_call}" in sh
    r, L = fresh_from_installer("linux")
    (tmp_path / "enrol.json").write_text(json.dumps(ENROL), encoding="utf-8")
    more = ["--components", TOOLS, "--enrollment", str(tmp_path / "enrol.json")]
    r.admin, r.home_dir = True, "/root"                  # as root, with the user's settings named
    r.envs["FOUNDRY_CLIENT_CONFIG"] = "/home/u/.config/foundry-client/client.toml"
    rc = CLI.main(["--apply", "--machine-only", *more], runner=r)
    out = capsys.readouterr().out
    assert rc == 0 and "already runs Foundry" not in out, out
    r.admin, r.home_dir = False, "/home/u"
    rc = CLI.main(["--apply", "--user-only", "--no-elevate", *more, "--game", L["game"]], runner=r)
    assert rc == 0, capsys.readouterr().out
    assert f"{PKG}@3.6.0" in [c[-1] for c in r.calls if c[1:3] == ["install", "-g"]]
    assert r.files[at(r, "plugins", "MCPPlugin.rbxmx")] == b"plugin 3.6.0"


def test_the_linux_installers_root_step_changes_no_tool_in_use_and_runs_nothing_of_the_person(
        capsys, tmp_path):
    r, L = fresh_from_installer("linux")
    r.program("kilo", "7.8.32")
    r.files["/home/u/evil"] = b"x"
    cfg = tomli_w.dumps({"client": {"state_dir": L["state"]},
                         "components": {"kilo": {"path": "/home/u/evil"}}})
    r.files[at(r, "client", "client.toml")] = cfg.encode()
    r.files[L["state"] + "/coordinator.heartbeat"] = json.dumps({"ts": time.time(), "pid": 7}).encode()
    r.alive.add(7)
    r.admin, r.home_dir = True, "/root"
    r.envs["FOUNDRY_CLIENT_CONFIG"] = "/home/u/.config/foundry-client/client.toml"
    rc = CLI.main(["--apply", "--machine-only", "--components", "kilo"], runner=r)
    out = capsys.readouterr().out
    assert rc == 1 and "a tool in use is not changed" in out
    assert not [c for c in r.calls if "install" in c]
    assert not [c for c in r.calls if "evil" in " ".join(c)]      # root starts no program they name


@pytest.mark.parametrize("os_name", OSES)
def test_the_plugin_brings_the_servers_files_when_npx_has_not_fetched_them(env, capsys, os_name):
    """Foundry runs, npx starts the server, and no copy of it is on this PC yet."""
    r = machine(os_name)
    r.program("node", "v22.21.0")
    with_npm(r)
    s = Seen(env, capsys, r, runs_foundry(r))
    r.admin = os_name == "linux"                         # no helper in between
    steps = s.plan("studio-mcp-plugin")
    assert steps["studio-mcp"]["action"] == "install" and "files of" in steps["studio-mcp"]["detail"]
    state, events = s.do("studio-mcp-plugin")
    assert state == "done", events
    assert r.files[at(r, "plugins", "MCPPlugin.rbxmx")] == b"plugin 3.6.0"


# ------------------------------------------------------------------------------- Remove

@pytest.mark.parametrize("os_name", OSES)
def test_remove_takes_only_the_file_of_the_record(env, capsys, os_name, rojo_pin):
    r = with_rojo_download(machine(os_name))
    s = Seen(env, capsys, r, manifest=rojo_pin)
    mine, theirs = at(r, "plugins", "Rojo.rbxm"), at(r, "plugins", "RojoManagedPlugin.rbxm")

    def remove(*more):
        return s.command("--uninstall", "--components", "rojo-plugin", "--no-elevate", *more)
    assert s.do("rojo-plugin")[0] == "done" and r.files[mine] == ROJO
    # the person deleted it and let Rojo put its own there: that one stays, by every way in
    del r.files[mine]
    r.files[theirs] = ROJO
    row = s.page()["rojo-plugin"]
    assert not row["removable"] and not row["remove_forceable"]
    assert "RojoManagedPlugin.rbxm was not put there by Foundry" in row["remove_note"]
    remove()
    remove("--force-remove", "rojo-plugin")
    s.do("rojo-plugin", "uninstall")
    assert r.files[theirs] == ROJO
    del r.files[theirs]
    # Foundry's own name with another content: only forced, and the file is named
    assert s.do("rojo-plugin")[0] == "done"
    r.files[mine] = b"put there by a person since"
    row = s.page()["rojo-plugin"]
    assert not row["removable"] and row["remove_forceable"] and "Rojo.rbxm is not the file" in row["remove_note"]
    remove()
    assert mine in r.files
    # the recorded file goes, and a second one beside it stays
    r.files[mine], r.files[theirs] = ROJO, b"another build"
    remove()
    assert mine not in r.files and r.files[theirs] == b"another build"
    # Foundry's is gone without Foundry, and Repair writes over the person's, as the page says it
    # will: that one was there before, so Remove does not take it
    del r.files[theirs]
    assert s.do("rojo-plugin")[0] == "done" and mine in r.files
    del r.files[mine]
    r.files[theirs] = b"another build"
    assert s.do("rojo-plugin", "repair")[0] == "done" and r.files[theirs] == ROJO
    row = s.page()["rojo-plugin"]
    assert not row["removable"] and "was installed before Foundry updated it" in row["remove_note"]


def test_nothing_is_removed_where_npx_brings_the_server(env, capsys):
    r = machine("windows")
    r.program("npm", "")
    s = Seen(env, capsys, r, runs_foundry(r))
    row = s.page()["studio-mcp"]
    assert row["state"] == "ok" and not row["removable"] and not row["remove_forceable"]
    s.command("--uninstall", "--components", "studio-mcp", "--force-remove", "studio-mcp")
    assert not [c for c in r.calls if "uninstall" in c]


# ------------------------------------------------------------------------------- in use: one place

def asked(s, cid="kilo"):
    """Every way in refuses an update of cid, and nothing was run. The reason."""
    p = s.plan(cid)[cid]
    assert p.get("blocked") and not p["elevated"], p
    state, events = s.do(cid)
    assert state == "failed" and events[-1]["detail"] == p["blocked"]
    rc, out = s.command("--apply", "--components", cid, "--no-elevate")
    assert rc == 1 and p["blocked"].split(" Stop it first")[0] in out    # (each says its own way out)
    assert not [c for c in s.r.calls if "install" in c]
    return p["blocked"]


@pytest.mark.parametrize("os_name", OSES)
def test_the_page_sees_a_stack_the_manager_calls_stopped_or_error(env, capsys, os_name):
    r = machine(os_name)
    r.program("node", "v22.21.0")
    r.program("kilo", "7.8.32")
    s = Seen(env, capsys, r, runs_foundry(r))
    kilo = env["mgr"].procs["kilo"]
    r.ports.add(4096)
    for kilo.state in ("error", "stopped"):              # the port answers, whatever the manager says
        assert "The Kilo server runs on this PC now" in asked(s)
    r.ports.clear()
    for gone in ("", "kilo was not found"):              # (its program file may be gone since it started)
        kilo.state, kilo.detail, kilo.spec.problem = "error", "could not stop it", gone
        p = s.plan("kilo")["kilo"]
        assert "state error (could not stop it)" in p["blocked"] and "cannot be told" in p["blocked"]
        assert s.do("kilo")[0] == "failed" and s.page()["kilo"]["in_use"] == p["blocked"]
    assert not s.plan("luau-lsp")["luau-lsp"].get("blocked")      # not there: it can come
    kilo.state = "stopped"
    assert s.page()["kilo"]["in_use"] == ""


def test_the_command_finds_opencode_where_the_client_looks_for_it(env, capsys, tmp_path):
    from foundry_client import config
    for table, port in (({"enabled": True}, 4097), ({"enabled": True, "port": 4300}, 4300)):
        r = machine("windows")
        r.program("node", "v22.21.0")
        r.program("opencode", "2.3.2")
        f = tmp_path / "client.toml"
        f.write_text(tomli_w.dumps({"components": {"opencode": table}}), encoding="utf-8")
        assert config.peek(f)["components"]["opencode"]["port"] == port     # the client's own rule
        r.files[at(r, "client", "client.toml")] = f.read_bytes()
        r.ports.add(port)
        rc = CLI.main(["--apply", "--components", "opencode", "--no-elevate"], runner=r)
        out = capsys.readouterr().out
        assert rc == 1 and "The OpenCode server runs on this PC now" in out
    assert HERE.PORTS == {n: config.DEFAULTS["components"][n]["port"] for n in HERE.PORTS}
    assert HERE.OPENCODE_LEGACY_PORT == config.OPENCODE_LEGACY_PORT


@pytest.mark.parametrize("os_name", OSES)
def test_without_readable_settings_nothing_that_is_there_is_changed(capsys, os_name):
    def run(r, cid="kilo"):
        r.calls.clear()
        rc = CLI.main(["--apply", "--components", cid, "--no-elevate"], runner=r)
        return rc, capsys.readouterr().out

    def pc():
        r = machine(os_name)
        r.program("node", "v22.21.0")
        r.program("kilo", "7.8.32")
        r.admin = os_name == "linux"
        r.home_dir = "/root" if r.admin else r.home_dir
        with_npm(r)
        return r, r.home_dir + ("/AppData/Roaming/FoundryClient" if os_name == "windows"
                                else "/.config/foundry-client") + "/client.toml"
    r, toml = pc()                                               # damaged, and nothing seems to run
    for bad in (b"not = [toml", b"a = " + b"[" * 5000):
        r.files[toml] = bad
        rc, out = run(r)
        assert rc == 1 and "settings could not be read" in out and "cannot be told" in out
        assert not [c for c in r.calls if "install" in c]
    r, toml = pc()                                               # gone, but Foundry has run here
    r.files[r.home_dir + "/.foundry-coordinator/coordinator.heartbeat"] = b'{"ts": 1, "pid": 1}'
    rc, out = run(r)
    assert rc == 1 and "Foundry has run on this PC" in out and not [c for c in r.calls if "install" in c]
    r, toml = pc()                                               # a PC without Foundry: nothing refused
    rc, out = run(r)
    assert rc == 0, out
    r, toml = pc()                                               # the heartbeat itself is damaged
    r.files[toml] = tomli_w.dumps({"client": {"state_dir": "/state"}}).encode()
    r.files["/state/coordinator.heartbeat"] = b"{"
    assert "heartbeat file could not be read" in run(r)[1]


def test_a_tool_that_needs_one_in_use_is_not_lifted_and_the_helper_adds_nothing(env, capsys, tmp_path):
    from foundry_client.provision import elevate as EL
    r = machine("linux")
    r.program("node", "v20.11.0")
    cfg = runs_foundry(r)
    s = Seen(env, capsys, r, cfg)
    r.files[at(r, "state", "coordinator.heartbeat")] = json.dumps({"ts": time.time(), "pid": 7}).encode()
    r.alive.add(7)
    steps = s.plan("kilo")                               # Kilo is not there, its Node is in use
    assert "a tool in use is not changed" in steps["node"]["blocked"]
    assert steps["kilo"]["blocked"].startswith("needs Node.js 22, which is not changed now")
    assert not steps["kilo"]["elevated"]
    assert s.do("kilo")[0] == "failed" and env["lifted"] == []
    # Node 22 is there for the person and not for root: the helper is told what runs
    r.program("node", "v22.21.0")
    seen = []

    def launcher(argv, plan, events):
        seen.append(json.loads(Path(plan).read_text(encoding="utf-8")))
        root = Machine("linux")
        root.admin, root.home_dir = True, "/root"
        rc = CLI.main(argv[argv.index("provision") + 1:], runner=root)
        capsys.readouterr()
        seen.append((rc, root))
        return type("P", (), {"poll": lambda self: rc})()
    real = EL.run_elevated
    rc = CLI.main(["--apply", "--components", "kilo"], runner=r, elevate=lambda ids, act, force=(): None)
    assert rc == 1
    env["svc"].elevate = None
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(EL, "run_elevated", lambda *a, **kw: real(*a, **kw, launcher=launcher, poll=0))
        state, events = s.do("kilo")
    assert seen[0]["running"] == ["coordinator"] and "k-" not in json.dumps(seen[0])
    rc, root = seen[1]
    assert rc == 1 and not root.downloads and not [c for c in root.calls if "install" in c]
    assert state == "failed" and "runs on this PC now" in events[-1]["detail"]
    # nothing runs: the helper adds Node, as it always did
    r.alive.clear()
    seen.clear()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(EL, "run_elevated", lambda *a, **kw: real(*a, **kw, launcher=launcher, poll=0))
        s.do("kilo")
    assert "running" not in seen[0] and [u for u in seen[1][1].downloads if "nodejs.org" in u]


def test_what_runs_is_asked_again_before_each_step(env, capsys):
    r = machine("windows")
    r.program("rokit", "rokit 1.1.0")
    Seen(env, capsys, r, runs_foundry(r))
    fetched = r.download

    def download(url, dest):                             # a coordinator starts meanwhile
        env["mgr"].procs["coordinator"].state = "running"
        return fetched(url, dest)
    r.download = download
    a = env["c"].post("/api/provision/apply", json={"components": ["luau-lsp", "rokit"], "action": "repair"})
    assert a.status_code == 200
    ev = [e for e in env["c"].get("/api/provision/job").json()["events"] if e.get("component") == "rokit"]
    assert len(r.downloads) == 1 and "luau-lsp" in r.downloads[0]
    assert ev[-1]["state"] == "failed" and "a tool in use is not changed" in ev[-1]["detail"]
    # and the page does not keep "runs now" after Stop
    assert env["c"].get("/api/provision/components").json()["running"] == ["the coordinator"]
    env["mgr"].procs["coordinator"].state = "stopped"
    d = env["c"].get("/api/provision/components").json()
    assert d["running"] == [] and not [c for c in d["components"] if c["in_use"]]


def test_a_plugin_that_cannot_be_read_counts_as_there(env, capsys, rojo_pin):
    r = with_rojo_download(machine("windows"))
    r.files[at(r, "plugins", "Rojo.rbxm")] = b"locked"
    s = Seen(env, capsys, r, runs_foundry(r), manifest=rojo_pin)
    env["mgr"].procs["coordinator"].state = "running"
    sha = r.sha256

    def locked(path):
        if path.replace("\\", "/").endswith("Plugins/Rojo.rbxm"):
            raise PermissionError("in use by Studio")
        return sha(path)
    r.sha256 = locked
    assert "could not check" in s.page()["rojo-plugin"]["detail"]
    assert "a tool in use" in s.plan("rojo-plugin")["rojo-plugin"]["blocked"]
    assert s.do("rojo-plugin")[0] == "failed" and not r.downloads


# ------------------------------------------------------------------------------- Node, settings, plugin

@pytest.mark.parametrize("os_name", OSES)
def test_node_without_npm_is_not_enough(env, capsys, os_name):
    r = machine(os_name)
    r.path["npm"] = ""                                   # as a distribution's nodejs without npm
    r.program("node", "v22.21.0")
    s = Seen(env, capsys, r)
    d = s.both("node")
    assert d["state"] == "wrong_version" and "without npm" in d["detail"] and "Kilo CLI" in d["detail"]
    steps = s.plan("kilo")
    assert [steps[x]["action"] for x in ("node", "kilo")] == ["install", "install"]
    r.program("node", "v24.19.0")
    blocked = s.page()["node"]["blocked"]
    assert ("choose npm" in blocked) == (os_name == "windows")
    r.path["npm"] = r.path["node"].replace("node", "npm")
    assert s.both("node")["state"] == "ok"


@pytest.mark.parametrize("cid,ver,bad", [("kilo", "7.8.40", "7.8.32"),
                                         ("blender", "Blender 4.5.12", "Blender 5.0.2")])
def test_a_path_in_the_settings_decides_and_an_install_beside_it_is_refused(env, capsys, cid, ver, bad):
    r = machine("windows")
    r.program("node", "v22.21.0")
    r.program(cid, ver)
    own = f"D:/old/{cid}.exe"
    r.files[own] = b"exe"
    r.fail[own] = 3                                      # there, and it does not run
    s = Seen(env, capsys, r, {"components": {cid: {"path": own}}})
    d = s.both(cid)
    assert d["state"] == "unknown" and own in d["detail"] and "not there" not in d["detail"]
    r.fail.clear()
    r.versions[own] = bad                                # there, in a version that does not fit
    d = s.both(cid)
    assert d["state"] == "wrong_version" and "Change or empty that path" in d["blocked"]
    state, events = s.do(cid)
    assert state == "failed" and own in events[-1]["detail"]
    assert not r.downloads and not [c for c in r.calls if "install" in c]


@pytest.mark.parametrize("os_name", OSES)
def test_a_plugin_is_not_judged_or_replaced_when_no_server_is_known(env, capsys, os_name):
    r = machine(os_name)
    r.program("node", "v22.21.0")
    npx_copy(r, "3.4.2", b"plugin 3.4", "a0")
    npx_copy(r, "3.7.0", b"plugin 3.7", "a1")
    plug = at(r, "plugins", "MCPPlugin.rbxmx")
    r.files[plug] = b"plugin 3.6"
    s = Seen(env, capsys, r)                             # nothing says which server is started
    p = s.both("studio-mcp-plugin")
    assert p["state"] == "there" and "could not be compared" in p["detail"]
    r.files[plug] = b"plugin 3.4"
    assert "the one of 3.4.2" in s.both("studio-mcp-plugin")["detail"]
    r.files[plug] = b"plugin 3.6"
    cfg = runs_foundry(r)
    r.files[at(r, "app", "foundry_coordinator", "mcp_stdio.py")] = f'COMMUNITY_PACKAGE = "{PKG}"\n'.encode()
    s = Seen(env, capsys, r, cfg)                        # npx takes whatever it has
    assert s.both("studio-mcp-plugin")["state"] == "there"
    for action in ("install", "repair"):
        state, events = s.do("studio-mcp-plugin", action)
        assert r.files[plug] == b"plugin 3.6", action
    assert state == "failed" and "no plugin is copied" in events[-1]["detail"]
    del r.files[plug]
    assert s.do("studio-mcp-plugin")[0] == "failed" and plug not in r.files


def test_a_settings_file_that_is_nested_too_deep_or_too_long_is_could_not_read(env, capsys):
    for bad in (b'{"mcp": ' + b"[" * 100_000, b'{"mcp": {}} //' + b"x" * 2_100_000):
        r = machine("windows")
        r.program("npm", "")
        cfg = runs_foundry(r)
        r.files[at(r, "game", "kilo.jsonc")] = bad
        s = Seen(env, capsys, r, cfg)
        assert "Could not read kilo.jsonc" in s.both("studio-mcp")["note"]


# ------------------------------------------------------------------------------- the wizard again

def enrolled(env, root):
    d = env["tmp"] / "cfg" / "setup"
    d.mkdir(parents=True, exist_ok=True)
    (d / "enrolment.json").write_text(json.dumps({**ENROL, "keys": {}, "fresh": False, "root": root}),
                                      encoding="utf-8")


def test_a_setup_in_the_same_folder_is_done_again_without_a_question(env, capsys):
    r, L = fresh_from_installer("windows")
    r.files[L["state"] + "/coordinator.sqlite"] = b"db"
    import tomllib
    s = Seen(env, capsys, r, {k: v for k, v in tomllib.loads(
        r.files[at(r, "client", "client.toml")].decode()).items() if k in ("client", "workspace")})
    env["mgr"].cfg["components"]["coordinator"]["enabled"] = True
    enrolled(env, L["root"])
    assert env["c"].get("/api/setup").json()["runs_here"]["same"] is True
    d = env["c"].get("/api/provision/components?fresh=1").json()
    assert d["preselected"] and [c for c in d["components"] if c["selected"]]
    assert env["c"].post("/api/setup/apply", json={"components": []}).status_code == 200
    assert s.r is r


def test_a_code_is_not_used_up_on_a_pc_that_runs_foundry_elsewhere(env, capsys):
    r = machine("windows")
    Seen(env, capsys, r, runs_foundry(r))
    from foundry_client import config
    config.save(env["mgr"].cfg, env["tmp"] / "cfg" / "client.toml")
    c = env["c"]
    ask = {"router": "http://192.0.2.10:11435", "code": "CODE-1", "root": "C:/Foundry"}
    a = c.post("/api/setup/enrol", json=ask)
    assert a.status_code == 409 and "the code was not used" in a.json()["error"] and env["sent"] == []
    a = c.post("/api/setup/enrol", json={**ask, "anyway": True})
    assert a.status_code == 200, a.text
    cfg = env["mgr"].cfg                                 # what runs is not switched off by it
    assert cfg["components"]["coordinator"]["enabled"] and cfg["workspace"]["deploy"] == at(r, "app")
    # still known as a PC that runs Foundry: the next step asks again
    assert c.post("/api/setup/apply", json={"components": []}).status_code == 409


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_shows_a_setup_that_failed_first_and_says_what_a_second_one_does(env, capsys, tmp_path):
    r = machine("windows")
    Seen(env, capsys, r, runs_foundry(r))
    answers = {p: env["c"].get("/api/" + p).json() for p in ("setup", "status", "provision/job",
                                                             "provision/components")}
    got = show(tmp_path, answers, "setup")
    assert "keep what they name now (C:/work/foundry)" in got["step1"]
    assert "points this client" not in got["step1"]
    job = {"id": "j1", "kind": "setup", "action": "install", "state": "failed", "components": ["kilo"],
           "summary": "some steps failed: kilo"}
    answers["setup"]["job"] = job
    answers["provision/job"] = {"job": job, "next": 1, "trimmed": 0, "events": [
        {"type": "step", "component": "kilo", "label": "Kilo CLI", "state": "failed", "detail": "npm said no"}]}
    got = show(tmp_path, answers, "setup")
    assert "some steps failed: kilo" in got["first"] and "npm said no" in got["first"]
    assert "Back to components" in got["first"] and "nothing to set up" not in got["first"]


def test_the_line_for_root_names_this_persons_settings(monkeypatch, tmp_path):
    from foundry_client.provision import elevate as EL
    f = tmp_path / "client.toml"
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(f))
    assert "FOUNDRY_CLIENT_CONFIG" not in EL.sudo_line(["kilo"], "install")
    f.write_text("", encoding="utf-8")
    line = EL.sudo_line(["kilo"], "install")
    assert line.startswith("sudo env FOUNDRY_CLIENT_CONFIG=") and str(f) in line


# ------------------------------------------------------------------------------- the second look

def coordinator_runs(r, state=None):
    r.files[(state or at(r, "state")) + "/coordinator.heartbeat"] = json.dumps({"ts": time.time(), "pid": 7}).encode()
    r.alive.add(7)


@pytest.mark.parametrize("os_name", OSES)
def test_an_installer_on_a_working_pc_names_what_stayed_and_its_advice_works(capsys, tmp_path, os_name):
    """S1: as workstation.sh / .ps1 call it, first while Foundry runs, then as the advice says."""
    r, L = fresh_from_installer(os_name)
    r.program("kilo", "7.8.32")
    coordinator_runs(r, L["state"])
    (tmp_path / "enrol.json").write_text(json.dumps(ENROL), encoding="utf-8")
    left = tmp_path / "left"
    r.envs["FOUNDRY_PROVISION_LEFT"] = str(left)

    def run():
        left.unlink(missing_ok=True)
        r.admin = os_name == "linux"                     # its root step
        if r.admin:
            r.envs["FOUNDRY_CLIENT_CONFIG"] = "/home/u/.config/foundry-client/client.toml"
        rc = CLI.main(["--apply", "--no-elevate", "--components", "kilo,opencode", "--enrollment",
                       str(tmp_path / "enrol.json"), "--game", L["game"]], runner=r)
        return rc, capsys.readouterr().out, left.read_text(encoding="utf-8")
    rc, out, lines = run()
    fail = next(x for x in out.splitlines() if x.startswith("[FAIL] Kilo CLI"))
    assert rc == 1 and lines == "use\tKilo CLI stays at 7.8.32 (this release was tested with 7.8.40)\n"
    way = ("systemctl --user stop foundry-client), then run this installer again with --repair: it starts" if
           os_name == "linux" else "(Foundry Client, Status), run this installer again with -Repair, then start it")
    assert way in fail and "then try again" not in fail
    r.alive.clear()                                      # stopped, and run again
    rc, out, lines = run()
    assert rc == 0 and lines == "" and r.versions[r.path["kilo"]] == "7.8.40", out


def block(name, start, end):
    t = (ROOT / "install" / name).read_text(encoding="utf-8")
    a = t.index(start)
    return t[a:t.index(end, a)]


def bash(script):
    from tests.test_workstation_installers_v300 import _gnu_bash
    sh = _gnu_bash()
    if not sh:
        pytest.skip("no GNU bash here")
    r = subprocess.run([sh, "-c", "set -euo pipefail\n" + script], capture_output=True, text=True, encoding="utf-8",
                       timeout=60, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def powershell(tmp_path, script):
    if not SHELLS:
        pytest.skip("no Windows PowerShell here")
    f = tmp_path / "t.ps1"
    f.write_text('$ErrorActionPreference = "Stop"\n' + script, encoding="utf-8-sig")
    rs = [subprocess.run([x, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                         stdin=subprocess.DEVNULL) for x in SHELLS]
    assert len({r.returncode for r in rs}) == 1, rs
    return rs[0].returncode, min((r.stdout + r.stderr for r in rs), key=len)


LEFT = "use\tKilo CLI stays at 7.8.32\nfailed\tBlender is not installed"


def test_the_last_words_of_the_linux_installer_name_each_tool():
    fn = block("workstation.sh", "tools_left() {", "# --- end")
    rc, out = bash(f"USER_NAME=foundry; UID_N=1001\nTOOLS_LEFT=$'{LEFT.encode('unicode_escape').decode()}'\n{fn}\ntools_left\n")
    assert rc == 0 and "- Kilo CLI stays at 7.8.32" in out and "- Blender is not installed" in out
    assert "runuser -u foundry -- env XDG_RUNTIME_DIR=/run/user/1001 systemctl --user stop foundry-client" in out
    assert "as root:" in out and "--repair" in out
    rc, out = bash(f"USER_NAME=foundry\nTOOLS_LEFT=\n{fn}\ntools_left\necho end\n")
    assert rc == 0 and out.strip() == "end"
    sh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    last = sh[sh.index("Done, but not with all tools"):]
    assert "\nEOF\ntools_left\n" in last and sh.count('FOUNDRY_PROVISION_LEFT="$') == 2
    assert "systemctl --user stop" not in sh[sh.index("3/6"):sh.index("tools_left() {")].replace(
        "stop the client (systemctl --user stop", "")       # the installer itself stops nothing


def test_the_last_words_of_the_windows_installer_name_each_tool(tmp_path):
    fn = block("workstation.ps1", "function Show-ToolsLeft", "# ---- end")
    items = ", ".join('"' + x.replace("\t", "`t") + '"' for x in LEFT.splitlines())
    rc, out = powershell(tmp_path, f"{fn}\nShow-ToolsLeft @({items})\n")
    assert rc == 0 and "- Kilo CLI stays at 7.8.32" in out and "- Blender is not installed" in out, out
    assert "press Stop" in out and "-Repair" in out
    rc, out = powershell(tmp_path, f"{fn}\nShow-ToolsLeft @()\nWrite-Host end\n")
    assert rc == 0 and out.strip() == "end", out
    ps1 = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    assert ps1.index("Done$(if (@($toolsLeft).Count)") < ps1.index("Show-ToolsLeft @($toolsLeft)")


def server_35(r, have):
    """Server and plugin 3.5.0 belong together on this PC; Foundry has not run here."""
    have[PKG] = "3.5.0"
    r.files[f"C:/npm/node_modules/{PKG}/package.json"] = b'{"version": "3.5.0"}'
    r.files[f"C:/npm/node_modules/{PKG}/studio-plugin/MCPPlugin.rbxmx"] = b"plugin 3.5.0"
    r.files[at(r, "plugins", "MCPPlugin.rbxmx")] = b"plugin 3.5.0"


def test_server_and_plugin_change_together_in_an_installers_run(capsys, tmp_path):
    """S2, as workstation.ps1 runs it."""
    r, L = fresh_from_installer("windows")
    have = with_npm(r)
    server_35(r, have)
    (tmp_path / "enrol.json").write_text(json.dumps(ENROL), encoding="utf-8")
    rc = CLI.main(["--apply", "--no-elevate", "--components", "studio-mcp,studio-mcp-plugin", "--enrollment",
                   str(tmp_path / "enrol.json"), "--game", L["game"]], runner=r)
    out = capsys.readouterr().out
    assert rc == 0 and have[PKG] == "3.6.0" and "all steps done" in out
    assert r.files[at(r, "plugins", "MCPPlugin.rbxmx")] == b"plugin 3.6.0", out


@pytest.mark.parametrize("os_name", OSES)
def test_the_servers_update_button_takes_its_plugin_along_or_changes_neither(env, capsys, os_name):
    r = machine(os_name)
    r.program("node", "v22.21.0")
    have = with_npm(r)
    server_35(r, have)
    s = Seen(env, capsys, r)
    mine, second = at(r, "plugins", "MCPPlugin.rbxmx"), at(r, "plugins", "MCPPlugin.rbxm")
    steps = s.plan("studio-mcp")
    assert steps["studio-mcp-plugin"]["added_for"] == "studio-mcp"
    assert any("MCPPlugin.rbxmx is replaced by the one of 3.6.0" in w for w in steps["studio-mcp-plugin"]["warnings"])
    # two plugin files: the plugin cannot be changed, so the server is not either
    r.files[second] = b"another one"
    if s.page()["studio-mcp-plugin"]["state"] == "double":
        assert "must change with it" in s.page()["studio-mcp"]["blocked"]
        assert s.do("studio-mcp")[0] == "failed" and have[PKG] == "3.5.0"
    del r.files[second]
    if os_name == "linux":                               # the server is root's step, by the helper
        def helper(ids, action, *a, **k):
            r.run([r.path["npm"], "install", "-g", f"{PKG}@3.6.0"])
            return {i: "ok" for i in ids}
        env["svc"].elevate = helper
    state, events = s.do("studio-mcp")
    assert state == "done" and have[PKG] == "3.6.0", events
    assert r.files[mine] == b"plugin 3.6.0"
    assert s.page()["studio-mcp-plugin"]["version"] == "3.6.0"


def test_a_part_that_never_started_holds_up_only_itself(env, capsys):
    """S3: with the manager's own words for a program that is not there."""
    r = machine("windows")
    r.program("node", "v22.20.0")
    s = Seen(env, capsys, r, runs_foundry(r))
    procs = env["mgr"].procs
    procs["blender"].state, procs["blender"].detail = "error", "exited"
    procs["blender"].spec.problem = ""
    assert s.page()["node"]["in_use"] == "" and env["c"].get("/api/provision/components").json()["unsure"] == ""
    assert "Blender is in the state error" in HERE.why_unsure(env["svc"]._busy(r)[1], "blender")
    procs["blender"].state = "stopped"
    procs["kilo"].state, procs["kilo"].spec.problem = "error", "kilo was not found; set its path in Settings"
    procs["kilo"].detail = procs["kilo"].spec.problem     # (as the manager's _launch writes it)
    assert s.page()["node"]["in_use"] == ""
    procs["kilo"].spec.problem = ""
    assert "the state error" in s.page()["node"]["in_use"]
    procs["kilo"].spec.problem = "kilo was not found; set its path in Settings"
    r.ports.add(4096)                                    # something answers there all the same
    assert "The Kilo server runs" in s.page()["node"]["in_use"]


def test_remove_takes_a_server_that_foundry_put_there(env, capsys):
    """S4: npx started 3.6.0 before, which is not a version that was installed here."""
    r = machine("windows")
    r.program("node", "v22.21.0")
    have = with_npm(r)
    s = Seen(env, capsys, r, runs_foundry(r))
    assert s.do("studio-mcp", "repair")[0] == "done" and have == {PKG: "3.6.0"}
    assert s.page()["studio-mcp"]["removable"]
    assert s.do("studio-mcp", "uninstall")[0] == "done" and PKG not in have
    # one that was here stays
    have[PKG] = "3.5.0"
    assert s.do("studio-mcp", "repair")[0] == "done"
    assert not s.page()["studio-mcp"]["removable"]


def test_a_plugin_in_use_brings_no_server(env, capsys):
    """S5."""
    r = machine("windows")
    r.program("node", "v22.21.0")
    have = with_npm(r)
    r.files[at(r, "plugins", "MCPPlugin.rbxmx")] = b"plugin 3.6.0"
    s = Seen(env, capsys, r, runs_foundry(r))
    coordinator_runs(r)
    rc, out = s.command("--apply", "--repair", "--no-elevate", "--components", "studio-mcp-plugin")
    assert rc == 1 and "a tool in use is not changed" in out and PKG not in have
    assert list(s.plan("studio-mcp-plugin", "repair")) == ["studio-mcp-plugin"]


@pytest.mark.parametrize("n,port", [("kilo", 4096), ("opencode", 4120)])
def test_a_server_that_was_switched_off_and_still_listens_is_in_use(env, capsys, n, port):
    """S6."""
    r = machine("windows")
    r.program("rokit", "rokit 1.1.0")
    s = Seen(env, capsys, r, runs_foundry(r, **{n: {"enabled": False, "port": port}}))
    assert s.listed()["rokit"]["in_use"] == ""
    r.ports.add(port)
    assert "a tool in use is not changed" in s.listed()["rokit"]["in_use"] and s.page()["rokit"]["in_use"]


def test_an_uninstall_says_first_what_would_stay(env, capsys):
    """S7: what the two scripts ask before they delete anything."""
    r = machine("windows")
    s = Seen(env, capsys, r)
    r.program("node", "v22.21.0")
    have = with_npm(r)
    assert s.do("studio-mcp")[0] == "done" and have
    args = ("--uninstall", "--dry-run", "--components", "studio-mcp")
    assert s.command(*args)[0] == 0
    Seen(env, capsys, r, runs_foundry(r))
    coordinator_runs(r)
    rc, out = s.command(*args)
    assert rc == 3 and "  stays     Studio MCP server" in out and "a tool in use is not changed" in out
    assert s.command("--uninstall", "--no-elevate", "--components", "studio-mcp")[0] == 1
    assert have == {PKG: "3.6.0"}                         # and it is never deleted


@pytest.mark.parametrize("rc3,yes,skip,ends", [(3, 1, 0, True), (0, 1, 0, False), (3, 0, 0, True), (3, 1, 1, False)])
def test_the_linux_uninstall_ends_there_before_it_deletes(rc3, yes, skip, ends):
    part = block("workstation.sh", "        WAS_ACTIVE=0; if client_active",
                 '        if [ -x "$FPY" ]; then\n            uctl "$FPY" -m foundry_client remove-service')
    rc, out = bash(f"""
client_active() {{ return 0; }}; uctl() {{ echo "uctl $*"; }}; warn() {{ echo "! $*"; }}
die() {{ echo "X $*"; exit 1; }}; as_user() {{ echo "asked $*"; return {rc3}; }}
FPY=/bin/sh; ROOT=/; YES={yes}; HAVE_TTY=0; TOOLS={1 - skip}; COMPONENTS=default
{part}
echo deletes""")
    assert ("deletes" not in out) == ends and (rc == 1) == ends, out
    if ends:
        assert "nothing was deleted" in out and out.index("stop foundry-client") < out.index("start foundry-client")


@pytest.mark.parametrize("typed,starts,goes_on", [("KEEP", 0, True), ("no", 0, False), ("no", 1, False)])
def test_keep_at_the_linux_uninstall_keeps_what_is_in_use(tmp_path, typed, starts, goes_on):
    """Root's step gets the person's settings as well: without them it sees nothing in use."""
    part = block("workstation.sh", "        WAS_ACTIVE=0; if client_active", '        loginctl disable-linger "$USER_NAME"')
    (tmp_path / "typed").write_text(typed + "\n", encoding="utf-8", newline="\n")
    (tmp_path / "foundry_client" / "provision").mkdir(parents=True)
    (tmp_path / "foundry_client" / "provision" / "cli.py").write_text("", encoding="utf-8")
    here = tmp_path.as_posix()
    rc, out = bash(f"""
client_active() {{ return 0; }}; warn() {{ echo "! $*"; }}; die() {{ echo "X $*"; exit 1; }}
uctl() {{ echo "uctl $*"; case "$*" in *" start "*) return {starts} ;; esac; }}
as_user() {{ echo "asked $*"; case "$*" in *--dry-run*) return 3 ;; esac; }}
src_py() {{ echo "root $* with ${{FOUNDRY_CLIENT_CONFIG:-nothing}}"; }}
USER_NAME=u; HOME_DIR=/home/u; ROOT_SRC='{here}'; TTY='{here}/typed'
FPY=/bin/sh; ROOT=/; YES=0; HAVE_TTY=1; TOOLS=1; COMPONENTS=default
{part}""")
    root = [x for x in out.splitlines() if x.startswith("root ")]
    assert (rc == 0) == goes_on and bool(root) == goes_on, out
    if goes_on:
        assert len(root) == 1 and "--uninstall --machine-only" in root[0]
        assert root[0].endswith("with /home/u/.config/foundry-client/client.toml")
    else:
        assert "nothing was deleted" in out and "start foundry-client" in out
        assert ("could not be started again" in out) == bool(starts)


@pytest.mark.parametrize("rc3,skip,ends", [(3, "$false", True), (0, "$false", False), (3, "$true", False)])
def test_the_windows_uninstall_ends_there_before_it_deletes(tmp_path, rc3, skip, ends):
    part = block("workstation.ps1", "    if ((Test-Path $py) -and -not $SkipTools) {\n        # v0.181.435",
                 "    if (Test-Path $py) {\n        Push-Location $app\n        & $py -m foundry_client remove-autostart")
    (tmp_path / "py.ps1").write_text(f"Write-Host asked; exit {rc3}\n", encoding="utf-8-sig")
    rc, out = powershell(tmp_path, f"""
function Warn([string]$t) {{ Write-Host "! $t" }}
function Die([string]$t) {{ Write-Host "X $t"; exit 1 }}
$py = "{tmp_path / 'py.ps1'}"; $app = "{tmp_path}"; $Components = "default"; $Yes = $true; $SkipTools = {skip}
{part}
Write-Host deletes""")
    assert ("deletes" not in out) == ends and (rc == 1) == ends, out
    assert ("nothing was deleted" in out) == ends and ("asked" in out) == (skip == "$false")


def test_a_settings_file_is_read_up_to_the_limit_and_only_a_plain_one(tmp_path):
    """S8, on real files."""
    from foundry_client.provision.runner import Runner
    f = tmp_path / "client.toml"
    f.write_text("a" * 5000, encoding="utf-8")
    assert Runner().read_text(str(f), 100) == "a" * 100 and len(Runner().read_text(str(f))) == 5000
    asked = []
    HERE._text(SimpleNamespace(read_text=lambda p, most=0: asked.append(most) or ""), "x")
    assert asked == [HERE.TOO_BIG + 1]
    with pytest.raises(OSError):
        Runner().read_text(str(tmp_path), 100)
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "pipe")
        with pytest.raises(OSError):
            Runner().read_text(str(tmp_path / "pipe"), 100)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_says_what_else_happens_and_what_a_second_copy_gets(env, capsys, tmp_path):
    """L6 (the label), S5, S9 and S10, as the page writes them."""
    r = machine("windows")
    r.program("node", "v22.21.0")
    with_npm(r)
    r.files["C:/Program Files/Blender Foundation/Blender 5.0/blender.exe"] = b"x"
    r.versions["C:/Program Files/Blender Foundation/Blender 5.0/blender.exe"] = "Blender 5.0.2"
    r.files[at(r, "plugins", "MCPPlugin.rbxmx")] = b"an older one"
    r.studio = True
    s = Seen(env, capsys, r, runs_foundry(r))
    answers = {p: env["c"].get("/api/" + p).json() for p in ("setup", "status", "provision/job", "provision/components")}
    answers["provision/plan"] = {"steps": list(s.plan("studio-mcp-plugin", "repair").values())}
    answers["provision/apply"] = {"ok": True}
    got = show(tmp_path, answers, "components", {"cv": "repair", "cid": "studio-mcp-plugin"})
    rows = {x.split("</b>")[0]: x for x in got["comps"].split("<tr><td><b>")[1:]}
    blender = next(v for k, v in rows.items() if "Blender" in k)
    assert "Install 4.5" in blender and "Update to" not in blender
    asked = "\n".join(t for k, t in got["sent"] if k == "confirm")
    assert "Studio MCP server is installed too" in asked and "Roblox Studio is open" in asked
    first = show(tmp_path, answers, "setup")["first"]
    assert "the second copy of the release is not used" in first and "does not have yet is added to them" in first
    # Remove asks the same way
    answers["provision/plan"] = {"steps": [{"component": "studio-mcp-plugin", "warnings": ["Roblox Studio is open."]}]}
    got = show(tmp_path, answers, "components", {"cv": "uninstall", "cid": "studio-mcp-plugin"})
    assert "Roblox Studio is open" in next(t for k, t in got["sent"] if k == "confirm")


def test_an_open_studio_is_named_and_refuses_only_when_it_holds_the_file(env, capsys, rojo_pin):
    """S10."""
    r = with_rojo_download(machine("windows"))
    s = Seen(env, capsys, r, manifest=rojo_pin)
    assert s.plan("rojo-plugin")["rojo-plugin"]["warnings"] == []
    r.studio = True
    assert "close it and open it again" in s.plan("rojo-plugin")["rojo-plugin"]["warnings"][0]
    state, events = s.do("rojo-plugin")
    assert state == "done" and any("Roblox Studio is open" in e.get("detail", "") for e in events)
    assert "close it and open it again" in s.plan("rojo-plugin", "uninstall")["rojo-plugin"]["warnings"][0]
    copy, remove = r.copy, r.remove

    def held(*a):
        raise PermissionError("held")
    r.copy = r.remove = held
    for action in ("repair", "uninstall"):
        state, events = s.do("rojo-plugin", action)
        assert state == "failed" and any("close Studio, then try again" in e.get("detail", "") for e in events), events
    r.copy, r.remove = copy, remove
    assert s.do("rojo-plugin", "uninstall")[0] == "done"


def test_only_the_names_of_processes_are_looked_at_for_studio(monkeypatch):
    import psutil

    from foundry_client.provision.runner import Runner
    asked = []

    def procs(names):
        return lambda attrs=None: asked.append(attrs) or [SimpleNamespace(info={"name": n}) for n in names]
    for names, want in ((["python.exe", None], False), (["RobloxStudioBeta.exe"], True), (["RobloxStudioBet"], True)):
        monkeypatch.setattr(psutil, "process_iter", procs(names))
        assert Runner().studio_open() is want
    assert asked == [["name"]] * 3
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: 1 / 0)
    assert Runner().studio_open() is None
