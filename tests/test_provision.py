"""foundry-client provision (v0.181.300): detect / plan / install / verify / uninstall of the
workstation's tools from install/components.toml. Every test runs a fake machine (FakeRunner):
nothing is ever installed, downloaded or elevated for real."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import pathlib
import re

import pytest

from foundry_client.provision import cli as CLI
from foundry_client.provision import elevate as EL
from foundry_client.provision.engine import Context, default_selection, parse_selection, version_ok
from foundry_client.provision.manifest import load_manifest
from foundry_client.provision.runner import Result

ROOT = pathlib.Path(__file__).resolve().parents[1]
M = load_manifest(ROOT / "install" / "components.toml")


def n(p: str) -> str:
    return str(p).replace("\\", "/")


class FakeRunner:
    """A machine: files (path -> bytes), programs on PATH (name -> path) that answer
    `--version` with what `versions` says, and package managers whose installs change both."""

    def __init__(self, os_name="windows", admin=False):
        self.os = os_name
        self.admin = admin
        self.home_dir = "C:/Users/u" if os_name == "windows" else "/home/u"
        self.envs = {"LOCALAPPDATA": "C:/Users/u/AppData/Local", "APPDATA": "C:/Users/u/AppData/Roaming",
                     "USER": "u"} if os_name == "windows" else {"USER": "u"}
        self.files: dict[str, bytes] = {}
        self.path: dict[str, str] = {}
        self.versions: dict[str, str] = {}        # program path -> --version output
        self.web: dict[str, bytes] = {}           # url -> bytes (default: b"payload")
        self.calls: list[list] = []
        self.downloads: list[str] = []
        self.links, self.path_added, self.path_removed = [], [], []
        self.fail: dict[str, int] = {}            # substring of the command -> exit code
        self.on_run = []                          # (substring, fn(argv)) side effects
        self.npm_integrity = {}
        self.strangers_below, self.root_links = {}, set()   # root -> what others made in it
        self.strangers = {}                       # path -> (owner that is a stranger, who may write)

    # -- helpers for tests
    def program(self, name, version_out, where=""):
        where = where or (f"C:/bin/{name}.exe" if self.os == "windows" else f"/usr/bin/{name}")
        self.path[name] = where
        self.files[where] = b"exe"
        self.versions[where] = version_out
        if name == "node" and "npm" not in self.path:         # Node's own packages bring npm
            self.program("npm", "", where.replace("node", "npm"))
        return where

    # -- the Runner API
    def others_who_write(self, path):
        return self.strangers.get(path, ("", []))[1]

    def strangers_in(self, root):
        return self.strangers_below.get(root, [])

    def is_link(self, path):
        return path in self.root_links

    def foreign_owner(self, path):
        return self.strangers.get(path, ("", []))[0]

    def is_admin(self):
        return self.admin

    def env(self, name):
        return self.envs.get(name, "")

    def home(self):
        return self.home_dir

    def which(self, name):
        return self.path.get(name, "")

    def tempdir(self):
        return "C:/tmp/prov" if self.os == "windows" else "/tmp/prov"

    def cleanup(self):
        pass

    def run(self, argv, cwd="", env=None, timeout=0):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        line = " ".join(argv)
        for frag, code in self.fail.items():
            if frag in line:
                return Result(code, f"{frag} failed here")
        for frag, fn in self.on_run:
            if frag in line:
                out = fn(argv)
                if isinstance(out, Result):
                    return out
        exe = n(argv[0])
        if "view" in argv and "dist.integrity" in argv:
            spec = argv[argv.index("view") + 1]
            return Result(0, self.npm_integrity.get(spec, "sha512-other"))
        if exe in self.versions and len(argv) > 1 and argv[1] in ("--version", "-3.12", "-NoLogo", "-b", "ls"):
            v = self.versions[exe]
            return Result(0 if v else 1, v)
        return Result(0, "")

    def exists(self, path):
        p = n(path).rstrip("/")
        return p in self.files or any(k.startswith(p + "/") for k in self.files)

    def glob(self, pattern):
        return sorted(k for k in self.files if fnmatch.fnmatch(k, n(pattern)))

    def read_text(self, path, most=0):
        text = self.files[n(path)].decode()
        return text[:most] if most else text

    def makedirs(self, path):
        pass

    def write_text(self, path, text):
        self.files[n(path)] = text.encode()

    def download(self, url, dest):
        self.downloads.append(url)
        self.files[n(dest)] = self.web.get(url, b"payload")

    def sha256(self, path):
        return hashlib.sha256(self.files[n(path)]).hexdigest()

    def extract(self, archive, dest, kind, strip=0, members=None, clean=False):
        if clean:
            self.remove(dest)
        self.calls.append(["extract", n(archive), n(dest), kind])
        self.files[n(dest) + "/.extracted"] = b""

    def copy(self, src, dst):
        self.files[n(dst)] = self.files[n(src)]

    def remove(self, path):
        p = n(path).rstrip("/")
        gone = [k for k in self.files if k == p or k.startswith(p + "/")]
        for k in gone:
            del self.files[k]
        return bool(gone)

    def symlink(self, target, link):
        self.links.append((n(target), n(link)))

    def chmod_x(self, path):
        pass

    def add_user_path(self, folder):
        self.path_added.append(n(folder))
        return True

    def remove_user_path(self, folder):
        self.path_removed.append(n(folder))
        return True


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def windows_machine(**kw) -> FakeRunner:
    r = FakeRunner("windows", **kw)
    r.program("git", "git version 2.56.1.windows.1")
    r.program("py", "Python 3.12.10")
    r.program("pwsh", "7.6.9")
    return r


def recorded(r: FakeRunner, *ids, previous=""):
    """Write Foundry's install record for ids (as an earlier install of Foundry's would)."""
    ctx = Context(M, r)
    for cid in ids:
        scope = M.get(cid).scope(r.os)
        path = n(ctx.record_path(scope))
        data = json.loads(r.files[path].decode()) if path in r.files else {"schema": 1, "components": {}}
        data["components"][cid] = {"version": M.get(cid).version, "scope": scope, "kind": "x",
                                   "at": 1, "previous": previous}
        r.files[path] = json.dumps(data).encode()


def winget_installs(r: FakeRunner, wid: str, name: str, version_out: str):
    def fn(argv):
        if "install" in argv and wid in argv:
            r.program(name, version_out)
    r.on_run.append((wid, fn))


# ---------------------------------------------------------------------------- versions / selection

def test_version_rules():
    assert version_ok("v22.21.0", "22.21.0", "exact")
    assert not version_ok("24.19.0", "22.21.0", "exact")
    assert version_ok("Python 3.12.11", "3.12.10", "minimum")
    assert not version_ok("3.11.9", "3.12.10", "minimum")
    assert version_ok("7.7.1", "7.6.9", "minimum") and version_ok("", "", "any")


def test_the_projects_coding_client_picks_kilo_or_opencode():
    """B7: Kilo / OpenCode preselected from the enrolment's coding_clients, overridable."""
    sel = default_selection(M, "windows", ["opencode"])
    assert "opencode" in sel and "kilo" not in sel and "blender" in sel
    sel = default_selection(M, "linux", ["kilo"])
    assert "kilo" in sel and "opencode" not in sel
    both = default_selection(M, "windows", None)
    assert "kilo" in both and "opencode" in both
    got = parse_selection(M, "windows", "default,-blender,+kilo", ["opencode"])
    assert "kilo" in got and "opencode" in got and "blender" not in got
    assert parse_selection(M, "windows", "git,node") == ["git", "node"]
    with pytest.raises(ValueError):
        parse_selection(M, "windows", "default,+frobnicate")


# ---------------------------------------------------------------------------- detect / plan

def test_detect_states_on_windows():
    r = windows_machine()
    r.program("node", "v20.11.0")
    ctx = Context(M, r)
    assert ctx.detect("git")["state"] == "ok"
    d = ctx.detect("node")
    assert d["state"] == "wrong_version" and "22.21.0" in d["detail"]
    assert ctx.detect("luau-lsp")["state"] == "missing"
    assert ctx.detect("rojo")["state"] == "needs_game"
    assert ctx.detect("roblox-studio")["state"] == "manual"
    r.files["C:/Users/u/AppData/Local/Roblox/Versions/version-1/RobloxStudioBeta.exe"] = b""
    assert ctx.detect("roblox-studio", fresh=True)["state"] == "ok"


def test_plan_splits_machine_steps_needing_administrator_from_user_steps():
    r = windows_machine()
    ctx = Context(M, r)
    plan = ctx.plan(["node", "kilo", "luau-lsp", "git"], "install")
    steps = {s["component"]: s for s in plan["steps"]}
    assert steps["git"]["action"] == "keep"                  # already right: left alone
    assert steps["node"]["action"] == "install" and steps["node"]["elevated"]
    assert steps["kilo"]["action"] == "install" and not steps["kilo"]["elevated"]
    order = [s["component"] for s in plan["steps"]]
    assert order.index("node") < order.index("kilo")         # needs first
    assert plan["elevation"]
    # a dependency not chosen but missing is added, and says why
    plan = ctx.plan(["opencode"], "install")
    assert [s["component"] for s in plan["steps"]] == ["node", "opencode"]
    assert plan["added"] == {"node": "opencode"}
    # administrator already: nothing to elevate
    assert not Context(M, windows_machine(admin=True)).plan(["node"])["elevation"]


def test_game_tools_wait_for_the_game_and_plugins_for_a_plugins_folder():
    r = FakeRunner("linux")
    ctx = Context(M, r)
    plan = ctx.plan(["selene", "studio-mcp-plugin"], "install")
    acts = {s["component"]: s["action"] for s in plan["steps"]}
    assert acts["selene"] == "later" and acts["studio-mcp-plugin"] == "later"
    assert plan["steps"][-1]["component"] in ("selene", "studio-mcp-plugin")


# ---------------------------------------------------------------------------- apply

def test_apply_runs_machine_steps_through_one_elevated_helper_then_user_steps():
    r = windows_machine()
    winget_installs(r, "OpenJS.NodeJS.22", "node", "v22.21.0")
    r.npm_integrity["@kilocode/cli@7.8.40"] = M.get("kilo").recipe("windows")["integrity"]

    def npm_install(argv):
        if "install" in argv and "@kilocode/cli@7.8.40" in argv:
            r.program("kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd")
    r.on_run.append(("@kilocode/cli@7.8.40", npm_install))
    events, lifted = [], []

    def elevate(ids, action):
        lifted.append((list(ids), action))
        # the helper (elevated) installs node; we play it here with an admin context
        r.admin = True
        try:
            res = Context(M, r, emit=events.append).apply(Context(M, r).plan(ids, action),
                                                          machine_only=True)
        finally:
            r.admin = False
        return res["results"]

    ctx = Context(M, r, emit=events.append)
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    res = ctx.apply(ctx.plan(["kilo"], "install"), elevate=elevate)
    assert res["ok"], events
    assert lifted == [(["node"], "install")]
    winget = [c for c in r.calls if c[0] == "winget"][0]
    assert winget[winget.index("--id") + 1] == "OpenJS.NodeJS.22"
    assert winget[winget.index("--version") + 1] == "22.21.0"
    assert "--scope" in winget and winget[winget.index("--scope") + 1] == "machine"
    # the integrity check ran before the install, as the user
    npm_calls = [c for c in r.calls if "npm.cmd" in c[0]]
    assert npm_calls[0][1:3] == ["view", "@kilocode/cli@7.8.40"]
    assert any(c[1] == "install" for c in npm_calls)
    states = [(e["component"], e["state"]) for e in events if e["type"] == "step"]
    assert ("node", "waiting") in states and ("kilo", "ok") in states
    assert events[-1]["type"] == "done" and events[-1]["state"] == "ok"
    assert all(set(e) >= {"ts", "type", "component", "label", "action", "state", "detail"}
               for e in events)


def test_a_declined_elevation_fails_the_machine_steps_and_skips_what_needs_them():
    r = windows_machine()
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["kilo"], "install"), elevate=lambda ids, act: {})
    assert not res["ok"]
    assert res["results"] == {"node": "failed", "kilo": "failed"}
    kilo = [e for e in events if e["component"] == "kilo"]
    assert kilo[-1]["state"] == "skipped" and "Node.js 22" in kilo[-1]["detail"]
    assert not [c for c in r.calls if "npm" in c[0]]            # nothing ran for kilo


def test_no_elevate_callback_says_administrator_rights_are_needed():
    r = windows_machine()
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["node"], "install"), elevate=None)
    assert res["results"]["node"] == "failed"
    assert "administrator" in [e for e in events if e["component"] == "node"][-1]["detail"]
    assert not r.calls or all(c[0] != "winget" for c in r.calls)


def test_a_download_with_the_wrong_sha256_installs_nothing():
    r = FakeRunner("linux", admin=True)
    url = "https://github.com/JohnnyMorganz/luau-lsp/releases/download/1.70.1/luau-lsp-linux-x86_64.zip"
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["luau-lsp"], "install"))
    assert res["results"]["luau-lsp"] == "failed"
    assert r.downloads and r.downloads[0].startswith("https://github.com/JohnnyMorganz/luau-lsp/")
    assert not [c for c in r.calls if c[0] == "extract"]
    assert "SHA-256" in [e for e in events if e["type"] == "step" and e["state"] == "failed"][-1]["detail"]
    assert url == r.downloads[0] or "luau-lsp" in r.downloads[0]


def test_a_download_with_the_pinned_sha256_is_extracted_and_verified(monkeypatch):
    r = FakeRunner("linux", admin=True)
    rec = M.get("luau-lsp").recipe("linux")
    blob = b"the real zip"
    monkeypatch.setitem(M.components["luau-lsp"].recipes["linux"], "sha256", sha(blob))
    ctx = Context(M, r)
    url = ctx.expand(rec["url"], M.get("luau-lsp"), rec)
    r.web[url] = blob

    def extracted(argv):
        pass
    orig = r.extract

    def extract(archive, dest, kind, strip=0, members=None):
        orig(archive, dest, kind, strip, members)
        r.program("luau-lsp", "1.70.1", "/usr/local/bin/luau-lsp")
    r.extract = extract
    res = ctx.apply(ctx.plan(["luau-lsp"], "install"))
    assert res["ok"], res


def test_npm_integrity_mismatch_stops_before_npm_install():
    r = windows_machine()
    r.program("node", "v22.21.0")
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["opencode"], "install"))
    assert res["results"]["opencode"] == "failed"
    assert "does not have the pinned integrity" in [
        e for e in events if e["type"] == "step" and e["state"] == "failed"][-1]["detail"]
    assert not [c for c in r.calls if len(c) > 1 and c[1] == "install"]


def test_roblox_studio_is_never_installed_only_linked():
    r = windows_machine()
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["roblox-studio"], "install"))
    assert res["ok"] and res["results"]["roblox-studio"] == "manual"
    ev = [e for e in events if e["component"] == "roblox-studio"][-1]
    assert ev["state"] == "waiting" and ev["link"].startswith("https://")
    assert r.calls == [] or all("Roblox" not in " ".join(c) for c in r.calls if c[0] == "winget")


def test_the_game_tools_run_one_rokit_install_in_the_game():
    r = windows_machine()
    r.program("rokit", "rokit 1.2.0", "C:/Users/u/.rokit/bin/rokit.exe")
    r.files["C:/g/rokit.toml"] = b"[tools]\n"

    def rokit(argv):
        for t, v in (("rojo", "Rojo 7.7.1"), ("selene", "selene 0.31.0"), ("stylua", "stylua 2.5.2")):
            r.program(t, v, f"C:/Users/u/.rokit/bin/{t}.exe")
    r.on_run.append(("--no-trust-check", rokit))
    ctx = Context(M, r, game="C:/g")
    res = ctx.apply(ctx.plan(["rojo", "selene", "stylua"], "install"))
    assert res["ok"], res
    assert sum(1 for c in r.calls if "--no-trust-check" in c) == 1


def test_the_studio_mcp_plugin_is_copied_into_studios_plugins_folder():
    r = windows_machine()
    r.program("node", "v22.21.0")
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    r.versions["C:/Program Files/nodejs/npm.cmd"] = "@chrrxs/robloxstudio-mcp@3.6.0"
    r.on_run.append(("root -g", lambda argv: Result(0, "C:/Users/u/AppData/Roaming/npm/node_modules")))
    src = "C:/Users/u/AppData/Roaming/npm/node_modules/@chrrxs/robloxstudio-mcp/studio-plugin/MCPPlugin.rbxmx"
    r.files[src] = b"<roblox/>"
    ctx = Context(M, r)
    res = ctx.apply(ctx.plan(["studio-mcp-plugin"], "install"))
    assert res["ok"], res
    assert r.files["C:/Users/u/AppData/Local/Roblox/Plugins/MCPPlugin.rbxmx"] == b"<roblox/>"


# ---------------------------------------------------------------------------- uninstall

def test_uninstall_keeps_system_packages_studio_and_the_game_tools():
    r = FakeRunner("linux", admin=True)
    r.program("git", "git version 2.47.0")
    r.program("blender", "Blender 4.5.12", "/opt/blender/blender")
    r.files["/opt/blender/blender"] = b"exe"
    recorded(r, "blender")                                   # Foundry installed Blender
    ctx = Context(M, r)
    plan = ctx.plan(["git", "roblox-studio", "selene", "blender"], "uninstall")
    acts = {s["component"]: s["action"] for s in plan["steps"]}
    assert acts["git"] == "keep" and acts["roblox-studio"] == "keep" and acts["selene"] == "keep"
    assert acts["blender"] == "uninstall"
    res = ctx.apply(plan)
    assert res["ok"]
    assert not r.exists("/opt/blender")
    assert not [c for c in r.calls if c[0] in ("apt-get", "winget")]


def test_uninstall_on_windows_uses_winget_and_npm():
    r = windows_machine(admin=True)
    r.program("node", "v22.21.0")
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    r.program("kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd")
    recorded(r, "kilo", "node")
    ctx = Context(M, r)
    plan = ctx.plan(["kilo", "node"], "uninstall")
    assert [s["component"] for s in plan["steps"]] == ["kilo", "node"]       # reverse order
    ctx.apply(plan)
    assert ["winget", "uninstall", "--id", "OpenJS.NodeJS.22"] == r.calls[-1][:4] or \
        any(c[:4] == ["winget", "uninstall", "--id", "OpenJS.NodeJS.22"] for c in r.calls)
    assert any(c[1:4] == ["uninstall", "-g", "@kilocode/cli"] for c in r.calls if "npm" in c[0])


# ---------------------------------------------------------------------------- the CLI

def test_cli_plan_dry_run_runs_nothing(capsys):
    r = windows_machine()
    assert CLI.main(["--plan", "--dry-run", "--components", "all"], runner=r) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "[administrator]" in out
    assert not [c for c in r.calls if c[0] in ("winget", "npm") or "install" in c]


def test_cli_apply_json_events_and_the_enrolment_picks_opencode(tmp_path, capsys):
    enr = tmp_path / "enroll.json"
    enr.write_text(json.dumps({"coding_clients": ["opencode"]}), encoding="utf-8")
    r = windows_machine(admin=True)
    winget_installs(r, "OpenJS.NodeJS.22", "node", "v22.21.0")
    rc = CLI.main(["--apply", "--json", "--components", "default,-blender,-luau-lsp,-rokit,"
                   "-studio-mcp,-studio-mcp-plugin,-rojo-plugin,-roblox-studio",
                   "--enrollment", str(enr)], runner=r)
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    comps = {e["component"] for e in lines if e["type"] == "step"}
    assert "opencode" in comps and "kilo" not in comps
    assert [e["type"] for e in lines if e["type"] != "note"][0] == "plan"
    assert lines[-1]["type"] == "done"
    assert rc == 1                       # npm is not on this fake PATH: opencode fails, says so


def test_the_elevated_helper_reads_only_ids_and_action_from_its_plan_file(tmp_path, capsys):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"components": ["node", "rm -rf /"], "action": "install"}),
                    encoding="utf-8")
    events = tmp_path / "ev.jsonl"
    r = windows_machine(admin=True)
    winget_installs(r, "OpenJS.NodeJS.22", "node", "v22.21.0")
    rc = CLI.main(["--apply", "--plan", str(plan), "--machine-only", "--events", str(events),
                   "--yes"], runner=r)
    assert rc == 0
    got = [json.loads(x) for x in events.read_text(encoding="utf-8").splitlines()]
    assert got[-1]["type"] == "done" and got[-1]["results"] == {"node": "ok"}
    assert all("rm -rf" not in " ".join(c) for c in r.calls)


def test_the_parent_reads_the_helpers_events_file(tmp_path):
    seen = []

    class P:
        def __init__(self):
            self.code = None

        def poll(self):
            return self.code

    def launcher(argv, plan, events):
        assert "--machine-only" in argv and "--plan" in argv
        assert json.loads(open(plan, encoding="utf-8").read()) == {
            "components": ["node"], "action": "install", "game": ""}
        with open(events, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "step", "component": "node", "state": "ok",
                                "detail": "installed"}) + "\n")
            f.write(json.dumps({"type": "done", "results": {"node": "ok"}}) + "\n")
        p = P()
        p.code = 0
        return p
    out = EL.run_elevated(["node"], "install", seen.append, launcher=launcher, poll=0)
    assert out == {"node": "ok"}
    assert seen and seen[0]["elevated"] and not [e for e in seen if e.get("type") == "done"]


def test_without_a_desktop_linux_prints_the_exact_sudo_line(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    seen = []
    out = EL.run_elevated(["node", "kilo"], "install", seen.append, os_name="linux")
    assert out == {"node": "failed", "kilo": "failed"}
    assert "sudo " in seen[0]["detail"] and "--machine-only --components node,kilo" in seen[0]["detail"]


def test_provision_is_dispatched_before_anything_heavy_is_imported():
    src = (ROOT / "foundry_client" / "__main__.py").read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert main.index('argv[0] == "provision"') < main.index('argv[0] == "coordinator"')
    # the provisioner imports only the standard library and foundry_platform (stdlib only
    # itself): workstation.sh runs it pre-venv
    for f in (ROOT / "foundry_client" / "provision").glob("*.py"):
        for m in re.findall(r"^(?:from|import) (\S+)", f.read_text(encoding="utf-8"), re.M):
            assert m.startswith(".") or m.split(".")[0] in {"foundry_platform", "stat",
                "__future__", "argparse", "json", "os", "sys", "re", "time", "getpass", "ntpath",
                "posixpath", "shlex", "subprocess", "tempfile", "typing", "glob", "hashlib",
                "shutil", "tarfile", "urllib", "zipfile", "dataclasses", "pathlib", "tomllib",
                "ctypes", "uuid"}, (f.name, m)


# ---------------------------------------------------------------------------- review fixes (v0.181.300)

def test_remove_touches_only_what_foundry_installed():
    """Item 1: the install record decides. Git and Python on Windows are never removed (forced
    or not); Node that was there before Foundry stays unless forced; what Foundry installed goes."""
    r = windows_machine(admin=True)
    r.program("node", "v22.21.0")
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    r.program("kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd")
    recorded(r, "kilo")
    ctx = Context(M, r)
    plan = ctx.plan(["git", "python", "pwsh", "node", "kilo"], "uninstall", force=["git", "python"])
    st = {s["component"]: s for s in plan["steps"]}
    assert st["git"]["action"] == "keep" and st["python"]["action"] == "keep"     # never
    assert "Git stays installed" in st["git"]["detail"]
    assert st["node"]["action"] == "keep" and st["node"]["why"] == "not_recorded"
    assert st["node"]["forceable"] and "--force-remove node" in st["node"]["detail"]
    assert st["pwsh"]["action"] == "keep"
    assert st["kilo"]["action"] == "uninstall"
    ctx.apply(plan)
    assert not [c for c in r.calls if c[:2] == ["winget", "uninstall"]]
    assert any(c[1:4] == ["uninstall", "-g", "@kilocode/cli"] for c in r.calls if "npm" in c[0])
    assert ctx.recorded("kilo") == {}                       # the record forgets it
    # forced per component: node goes
    plan = Context(M, r).plan(["node"], "uninstall", force=["node"])
    assert plan["steps"][0]["action"] == "uninstall" and plan["steps"][0]["forced"]


def test_an_install_is_recorded_with_what_was_there_before():
    r = windows_machine(admin=True)
    r.program("pwsh", "7.4.1")                               # older: Foundry updates it
    winget_installs(r, "Microsoft.PowerShell", "pwsh", "7.6.9")
    winget_installs(r, "OpenJS.NodeJS.22", "node", "v22.21.0")
    ctx = Context(M, r)
    assert ctx.apply(ctx.plan(["pwsh", "node"], "install"))["ok"]
    rec = json.loads(r.files["C:/ProgramData/Foundry/provision/installed.json"].decode())
    assert rec["components"]["node"]["previous"] == "" and rec["components"]["node"]["scope"] == "machine"
    assert rec["components"]["pwsh"]["previous"] == "7.4.1"
    plan = Context(M, r).plan(["pwsh", "node"], "uninstall")
    st = {s["component"]: s for s in plan["steps"]}
    assert st["node"]["action"] == "uninstall"               # Foundry put it there
    assert st["pwsh"]["action"] == "keep" and st["pwsh"]["why"] == "previous"


def test_linux_never_empties_or_removes_a_package_owned_folder():
    """Item 1: /opt/microsoft/powershell/7 from the powershell .deb is neither wiped by a repair
    nor removed by an uninstall, even forced or recorded."""
    r = FakeRunner("linux", admin=True)
    r.program("pwsh", "7.6.9", "/opt/microsoft/powershell/7/pwsh")
    r.program("dpkg", "", "/usr/bin/dpkg")

    def dpkg(argv):
        if argv[1:3] == ["-S", "/opt/microsoft/powershell/7"]:
            return Result(0, "powershell: /opt/microsoft/powershell/7")
        return Result(1, f"dpkg-query: no path found matching pattern {argv[-1]}")
    r.on_run.append(("dpkg -S", dpkg))
    recorded(r, "pwsh")
    events = []
    ctx = Context(M, r, emit=events.append)
    res = ctx.apply(ctx.plan(["pwsh"], "repair"))
    assert res["results"]["pwsh"] == "failed"
    assert "system package powershell" in [e for e in events if e["type"] == "step"
                                           and e["state"] == "failed"][-1]["detail"]
    assert r.exists("/opt/microsoft/powershell/7/pwsh") and not r.downloads
    plan = Context(M, r).plan(["pwsh"], "uninstall", force=["pwsh"])
    assert plan["steps"][0]["action"] == "keep" and plan["steps"][0]["why"] == "package"
    assert r.exists("/opt/microsoft/powershell/7/pwsh")


def test_uninstall_removes_the_per_user_tools_before_the_elevated_step_removes_node():
    """Item 2: a standard (non-admin) Windows user: npm uninstall of Kilo runs while Node is
    still there; the elevated helper (Node) runs last."""
    r = windows_machine(admin=False)
    r.program("node", "v22.21.0")
    r.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    r.program("kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd")
    recorded(r, "kilo", "node")
    order = []
    r.on_run.append(("@kilocode/cli", lambda argv: order.append("npm uninstall kilo")))

    def elevate(ids, action):
        order.append(f"elevated {action} {','.join(ids)}")
        return {i: "ok" for i in ids}
    ctx = Context(M, r)
    plan = ctx.plan(["node", "kilo"], "uninstall")
    assert {s["component"]: s["elevated"] for s in plan["steps"]} == {"kilo": False, "node": True}
    res = ctx.apply(plan, elevate=elevate)
    assert res["ok"], res
    assert order == ["npm uninstall kilo", "elevated uninstall node"]


def test_a_forced_removal_travels_to_the_elevated_helper(tmp_path):
    r = windows_machine(admin=False)
    r.program("node", "v22.21.0")
    seen = []

    def elevate(ids, action, force=()):
        seen.append((list(ids), action, list(force)))
        return {i: "ok" for i in ids}
    ctx = Context(M, r)
    ctx.apply(ctx.plan(["node"], "uninstall", force=["node"]), elevate=elevate)
    assert seen == [(["node"], "uninstall", ["node"])]
    plan_file, events = EL.write_plan(["node"], "uninstall", "", ["node"])
    try:
        assert json.loads(open(plan_file, encoding="utf-8").read())["force"] == ["node"]
    finally:
        EL._cleanup(plan_file)
    assert "--force-remove node" in EL.sudo_line(["node"], "uninstall", force=["node"])
    # the CLI: --force-remove names components, with --uninstall only
    assert CLI.main(["--apply", "--force-remove", "node", "--no-elevate"], runner=windows_machine()) == 2
    assert CLI.main(["--uninstall", "--force-remove", "frob", "--no-elevate"], runner=windows_machine()) == 2


def test_node_newer_than_the_pin_on_windows_works_and_blocks_nothing():
    """Item 8: winget cannot put Node 22 over Node 24 (an MSI downgrade), and need not: any Node
    22 or newer is good (v0.181.435). No winget call, and the coding clients do not wait."""
    r = windows_machine(admin=True)
    r.program("node", "v24.19.0")
    ctx = Context(M, r)
    assert [s["component"] for s in ctx.plan(["kilo"], "install")["steps"]] == ["kilo"]
    res = ctx.apply(ctx.plan(["node"], "install"))
    assert res["ok"] and res["results"] == {"node": "ok"}
    res = ctx.apply(ctx.plan(["node"], "repair"))               # said, not tried
    assert res["results"] == {"node": "failed"} and "nothing to do" in ctx.install_blocker("node")
    assert not [c for c in r.calls if c[0] == "winget"]
    # an older Node is upgraded the normal way
    r2 = windows_machine(admin=True)
    r2.program("node", "v20.11.0")
    assert not Context(M, r2).install_blocker("node")


def test_the_events_tail_reads_crlf_and_partial_lines_once(tmp_path):
    """Item 5: a byte offset, whole lines only, CRLF, no duplicates; a line that does not decode
    never marks a machine step failed."""
    f = tmp_path / "ev.jsonl"
    seen = []
    t = EL.Tail(str(f), seen.append)
    one = json.dumps({"type": "step", "component": "node", "state": "running", "detail": "\u00e9"},
                     ensure_ascii=False).encode("utf-8")
    two = json.dumps({"type": "step", "component": "node", "state": "ok"}).encode()
    f.write_bytes(one + b"\r\n" + two[:10])                # CRLF, and half of the next line
    t.poll()
    assert [e["state"] for e in seen] == ["running"] and seen[0]["detail"] == "\u00e9"
    t.poll()
    assert len(seen) == 1                                    # nothing twice, half a line waits
    with open(f, "ab") as fh:
        fh.write(two[10:] + b"\r\n" + b"\xff\xfe not utf-8\n")
    t.poll()
    assert [e["state"] for e in seen] == ["running", "ok"]
    assert t.results == {"node": "ok"}
    with open(f, "ab") as fh:
        fh.write(json.dumps({"type": "done", "results": {"node": "ok"}}).encode() + b"\n")
    t.poll()
    assert t.results == {"node": "ok"} and len(seen) == 2


def test_the_helpers_folder_and_events_file_are_private_and_never_followed(tmp_path):
    """Item 4: the plan folder 0700 and the events file 0600 (the person's); the helper opens it
    with O_NOFOLLOW and refuses anything but a plain file with one link."""
    import os
    import stat as _stat
    plan, events = EL.write_plan(["node"], "install")
    try:
        if os.name != "nt":
            assert _stat.S_IMODE(os.stat(os.path.dirname(plan)).st_mode) == 0o700
            assert _stat.S_IMODE(os.stat(events).st_mode) == 0o600
        with EL.open_events(events) as fh:
            fh.write("{}\n")
    finally:
        EL._cleanup(plan)
    if os.name != "nt":
        target = tmp_path / "victim"
        target.write_text("keep", encoding="utf-8")
        link = tmp_path / "events.jsonl"
        link.symlink_to(target)
        with pytest.raises(OSError):
            EL.open_events(str(link))
        hard = tmp_path / "hard.jsonl"
        os.link(target, hard)
        with pytest.raises(OSError):
            EL.open_events(str(hard))
        assert target.read_text(encoding="utf-8") == "keep"
    # an AppImage is never run with APPIMAGE_EXTRACT_AND_RUN as root (a predictable /tmp path)
    src = (ROOT / "foundry_client" / "provision" / "elevate.py").read_text(encoding="utf-8")
    assert "APPIMAGE_EXTRACT_AND_RUN=1" not in src.replace("APPIMAGE_EXTRACT_AND_RUN as root", "")
    assert "d=$(mktemp -d)" in EL.APPIMAGE_AS_ROOT and "--appimage-extract usr/lib/foundry-client" in EL.APPIMAGE_AS_ROOT
    assert 'rm -rf "$d"' in EL.APPIMAGE_AS_ROOT
    cli = (ROOT / "foundry_client" / "provision" / "cli.py").read_text(encoding="utf-8")
    assert "EL.open_events(events_file)" in cli and 'open(events_file, "a"' not in cli


def test_the_appimage_helper_line_unpacks_into_a_fresh_root_folder(monkeypatch):
    monkeypatch.setattr(EL.sys, "frozen", True, raising=False)
    monkeypatch.setenv("APPIMAGE", "/home/u/FoundryClient.AppImage")
    monkeypatch.setattr(EL._plat, "is_windows", lambda *a: False)
    argv = EL.helper_argv()
    assert argv[:2] == ["/bin/sh", "-c"] and argv[3] == "/home/u/FoundryClient.AppImage"
    assert "env" not in argv


def test_a_machine_component_never_needs_a_per_user_one():
    assert M.validate() == []
    import copy
    raw = copy.deepcopy(M.raw)
    raw["components"]["node"]["needs"] = ["rojo-plugin"]
    from foundry_client.provision.manifest import Manifest
    errs = Manifest(raw).validate()
    assert any("node.windows: a machine component cannot need the per-user rojo-plugin" in e for e in errs)
