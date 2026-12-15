"""v0.181.328: the Studio import (Roblox game factory plan 11 R2, D24).

A game that lives in Studio first gets its scripts into git once: `studio_gate import` lists
and reads every script through the MCP, commits files under src/studio/ on an import/<date>
branch (nothing in Studio changes, the working tree is untouched), and records an item the
owner approves in the Inbox. Until it lands, no sprint of a project with [roblox]
studio_import starts. After it lands, a script changed in Studio since the import (it has no
tag yet) is kept and asked about, never overwritten. Runs against the fake Studio of
test_studio_sync_v299 / test_studio_edits_v327, extended with the list snippet."""

from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

import pytest

from foundry_coordinator import prep_queue
from foundry_coordinator import studio_edits as SE
from foundry_coordinator import studio_host
from foundry_coordinator.projects.roblox import studio_import as SI
from tests.coordinator.test_studio_edits_v327 import (  # noqa: F401  (game is a fixture)
    HashStudio, _Store, _land, sync)
from tests.coordinator.test_studio_sync_v299 import LONG, G, game, git, write  # noqa: F401

SCRIPTS = ("Script", "LocalScript", "ModuleScript")
_GATE_KEYS = ("MODULE", "ENV_PREFIX", "DEVICES", "SIZE_NAMES", "DESKTOP_DEVICE", "RUN_LAST",
              "EVIDENCE_FOLDER", "LOCK_ENV", "LOCK_DEFAULT", "PROJECT_ID", "PLACE_WORD")


@pytest.fixture(autouse=True)
def keep_gate_profile(monkeypatch):
    """`--lock-dir` applies the runner's profile for the whole process: put it back after each
    test (a later test file reads AU_LOCK_DIR again)."""
    saved = {k: getattr(G, k) for k in _GATE_KEYS}
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "x")       # records the undo
    monkeypatch.delenv("FOUNDRY_GATE_BRIDGE_PORT")
    yield
    for k, v in saved.items():
        setattr(G, k, v)


class ListStudio(HashStudio):
    """The fake Studio with the import's list snippet. `dm` keys are name tuples; an
    ancestor missing from `dm` is a Folder."""

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        kind = code.split("\n", 1)[0].replace("-- foundry-sync:", "")
        if kind == "delimport" and not self.error:
            items = json.loads(re.search(r"HS:JSONDecode\(" + LONG + r"\)", code,
                                         re.S).group(2))
            self.calls.append(("delimport", items))
            res = {"deleted": [], "kept": []}
            for i, it in enumerate(items, 1):
                x = self._find(it["n"])
                if x is not None and x["tag"] is None and x["c"] in SCRIPTS \
                        and not self._children(tuple(it["n"])) \
                        and G.fnv1a32_hex(x["src"].encode("utf-8")) == it["h"]:
                    del self.dm[tuple(it["n"])]
                    res["deleted"].append(i)
                elif x is not None:
                    res["kept"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        if kind != "list" or self.error:
            return super().execute_luau(code, datamodel, timeout)
        roots = json.loads(re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S).group(2))
        self.calls.append(("list", roots))
        out = {"s": [], "o": [], "on": 0, "more": False}
        # every instance path: dm keys and the Folders they imply
        every = {k[:i] for k in self.dm for i in range(1, len(k) + 1)}

        def shared(path):
            low = path[-1].lower()
            return sum(1 for q in every if len(q) == len(path) and q[:-1] == path[:-1]
                       and q[-1].lower() == low) > 1
        for r, root in enumerate(roots, 1):
            root = tuple(root)
            if root[0] not in ("ReplicatedStorage", "ServerScriptService", "StarterPlayer",
                               "Workspace", "ReplicatedFirst"):
                continue
            for k, v in sorted(self.dm.items()):
                if k[:len(root)] != root or len(k) == len(root):
                    continue
                rel = k[len(root):]
                if len(rel) == 1 and v["c"] not in SCRIPTS and v["c"] != "Folder":
                    out["on"] += 1
                    out["o"].append({"r": r, "n": rel[0], "c": v["c"],
                                     "k": len(self._children(k))})
                if v["c"] in SCRIPTS:
                    chain = [(self.dm.get(root + rel[:i]) or {"c": "Folder"})["c"]
                             for i in range(1, len(rel))]
                    other = sum(1 for ch in self._children(k)
                                if self.dm[ch]["c"] not in SCRIPTS and
                                self.dm[ch]["c"] != "Folder")
                    dup = any(shared(root + rel[:i]) for i in range(1, len(rel) + 1))
                    out["s"].append({"r": r, "n": list(rel), "a": chain, "c": v["c"],
                                     "x": other, "d": dup, "e": v.get("en", True),
                                     "rc": v.get("rc", ""),
                                     "h": G.fnv1a32_hex(v["src"].encode("utf-8"))})
        return {"text": json.dumps(out), "is_error": False}


SSS = "ServerScriptService"
MAIN = (SSS, "Main")
CAM = ("StarterPlayer", "StarterPlayerScripts", "Cam")


def place():
    """The son's place: scripts in services, in a Folder, a script holding a script, a
    Model with a script inside, a part, and a name the seed's project map already uses."""
    s = ListStudio()
    s.put(MAIN, "Script", "print('main')\n")
    s.put((SSS, "Lib"), "ModuleScript", "return {}\n")
    s.put((SSS, "Lib", "Sub"), "ModuleScript", "return 1\n")
    s.put((SSS, "Tools"), "Folder")
    s.put((SSS, "Tools", "Helper"), "ModuleScript", "return 'help'\n")
    s.put((SSS, "Server"), "Folder")                          # the seed maps Server
    s.put((SSS, "Server", "Old"), "Script", "print('old')\n")
    s.put(("Workspace", "Car"), "Model")
    s.put(("Workspace", "Car", "Drive"), "Script", "print('drive')\n")
    s.put(("Workspace", "Baseplate"), "Part")
    s.put(CAM, "LocalScript", "print('cam')\n")
    s.put(("ReplicatedFirst", "bad:name"), "ModuleScript", "return 0\n")
    return s


def run(game, fake, tmp_path, *extra, strict=False):
    """place() has a script where the seed's map has its own folder: --skip-mapped unless
    strict."""
    out = []
    rc = G.main(["--repo", str(game), "--lock-dir", str(tmp_path / "locks"), "--sync",
                 "mcp_push", "import", *extra, *([] if strict else ["--skip-mapped"])],
                out=out.append, official=fake, community=object())
    return rc, out


def _proj(repo, imp=True, prep=True, mode="mcp_push"):
    raw = {"roblox": {"studio_sync": mode, "studio_import": imp},
           "prep_queue": {"enabled": prep}}
    return SimpleNamespace(id="proj", profile=SimpleNamespace(workspace=str(repo), raw=raw))


def show(repo, rev, path):
    return git(repo, "show", f"{rev}:{path}")


# ---- the plan (pure) -----------------------------------------------------------------
def test_the_plan_names_files_like_rojo_and_lists_what_it_did_not_take():
    fake = place()
    listing = json.loads(fake.execute_luau(
        G.fill(SI.SYNC_LIST, max="5000", items=G.luau_long(json.dumps(
            [list(r) for r, _ in SI.ROOTS]))))["text"])
    project = {"tree": {SSS: {"Server": {"$path": "src/server"}}}}
    p = SI.plan(listing, project)
    assert sorted(p["files"]) == [
        "src/studio/ServerScriptService/Lib/Sub.luau",
        "src/studio/ServerScriptService/Lib/init.luau",          # it holds a script
        "src/studio/ServerScriptService/Main.server.luau",
        "src/studio/ServerScriptService/Tools/Helper.luau",
        "src/studio/StarterPlayerScripts/Cam.client.luau"]
    assert p["files"]["src/studio/ServerScriptService/Main.server.luau"]["names"] == list(MAIN)
    why = {x["path"]: x["why"] for x in p["not_taken"]}
    assert "inside a Model" in why["Workspace.Car.Drive"]
    assert "already uses ServerScriptService.Server" in why["ServerScriptService.Server.Old"]
    assert "a file name cannot hold" in why["ReplicatedFirst.bad:name"]
    assert {(o["path"], o["class"]) for o in p["other"]} == {("Workspace.Car", "Model"),
                                                             ("Workspace.Baseplate", "Part")}


def test_the_plan_refuses_clashes_reserved_names_and_whole_mapped_services():
    rows = [{"r": 1, "n": ["A"], "a": [], "c": "Script", "h": "1"},
            {"r": 1, "n": ["a"], "a": [], "c": "ModuleScript", "h": "2"},     # case clash
            {"r": 1, "n": ["CON"], "a": [], "c": "Script", "h": "3"},
            {"r": 1, "n": ["x.server"], "a": [], "c": "ModuleScript", "h": "4"},
            {"r": 1, "n": ["init"], "a": [], "c": "Script", "h": "5"},
            {"r": 1, "n": ["Gui", "S"], "a": ["ScreenGui"], "c": "LocalScript", "h": "6"},
            {"r": 1, "n": ["K"], "a": [], "c": "Script", "h": "7"},
            {"r": 1, "n": ["K", "L"], "a": ["Script"], "c": "Script", "h": "8"},
            {"r": 2, "n": ["Mod"], "a": [], "c": "ModuleScript", "h": "9"}]
    p = SI.plan({"s": rows}, {"tree": {"ReplicatedStorage": {"$path": "src/shared"}}})
    assert sorted(p["files"]) == ["src/studio/ServerScriptService/K/L.server.luau",
                                  "src/studio/ServerScriptService/K/init.server.luau"]
    why = {x["path"]: x["why"] for x in p["not_taken"]}
    assert "two instances named" in why["ServerScriptService.A"]
    assert "two instances named" in why["ServerScriptService.a"]
    assert "Windows reserves" in why["ServerScriptService.CON"]
    assert "Rojo file type" in why["ServerScriptService.x.server"]
    assert "init script" in why["ServerScriptService.init"]
    assert "inside a ScreenGui" in why["ServerScriptService.Gui.S"]
    assert "maps ReplicatedStorage as a whole" in why["ReplicatedStorage.Mod"]
    # a script inside a refused script is refused too
    p = SI.plan({"s": [{"r": 1, "n": ["CON"], "a": [], "c": "Script", "h": "1"},
                       {"r": 1, "n": ["CON", "In"], "a": ["Script"], "c": "Script",
                        "h": "2"}]}, None)
    assert p["files"] == {} and len(p["not_taken"]) == 2


def test_the_project_map_gets_a_path_per_imported_service():
    proj = SI.project_with_roots({"name": "g", "tree": {SSS: {"Server": {"$path": "src/s"}},
                                                        "Workspace": {"$path": "w"}}},
                                 [1, 5, 9])
    assert proj["tree"][SSS] == {"Server": {"$path": "src/s"},
                                 "$path": "src/studio/ServerScriptService",
                                 "$ignoreUnknownInstances": True}
    assert proj["tree"]["StarterPlayer"]["StarterPlayerScripts"]["$path"] == \
        "src/studio/StarterPlayerScripts"
    assert proj["tree"]["Workspace"] == {"$path": "w", "$ignoreUnknownInstances": True}
    assert SI.project_with_roots(None, [2])["tree"]["ReplicatedStorage"]["$path"] == \
        "src/studio/ReplicatedStorage"


def test_the_list_snippet_yields_without_waiting_on_every_instance():
    assert "seen % 2000 == 0 then task.wait()" in SI.SYNC_LIST
    assert "if n % 200" not in SI.SYNC_LIST
    assert SI.SYNC_LIST.startswith("-- foundry-sync:list")
    assert "GetDescendants" in SI.SYNC_LIST and ":Destroy" not in SI.SYNC_LIST


# ---- the command ---------------------------------------------------------------------
def test_import_commits_a_branch_records_an_item_and_changes_nothing_else(game, tmp_path):
    fake = place()
    before = {k: dict(v) for k, v in fake.dm.items()}
    head = git(game, "rev-parse", "HEAD")
    rc, out = run(game, fake, tmp_path)
    assert rc == 0, out
    assert out[-1].startswith("IMPORT DONE: branch import/") and "approve it in the Inbox" in out[-1]
    assert "IMPORT TAKES 5 script(s)" in out
    assert any(o.startswith("NOT TAKEN Workspace.Car.Drive") for o in out)
    assert any(o.startswith("STAYS IN THE PLACE Workspace.Baseplate (Part") for o in out)
    assert fake.dm == before                              # nothing in Studio changed
    assert not [c for c in fake.calls if c[0] in ("push", "adopt", "stamp", "clean")]
    assert git(game, "rev-parse", "HEAD") == head and git(game, "status", "--porcelain") == ""
    it = SE.open_items(SE.load(str(game)))[0]
    assert it["kind"] == "import" and it["based"] is True and it["base"] == head
    assert it["taken"] == 5
    b = it["branch"]
    assert git(game, "rev-parse", f"{b}^") == head
    assert show(game, b, "src/studio/ServerScriptService/Main.server.luau") == "print('main')"
    assert show(game, b, "src/studio/ServerScriptService/Lib/init.luau") == "return {}"
    assert show(game, b, "src/studio/StarterPlayerScripts/Cam.client.luau") == "print('cam')"
    proj = json.loads(show(game, b, "default.project.json"))
    assert proj["tree"][SSS]["$path"] == "src/studio/ServerScriptService"
    assert proj["tree"][SSS]["Server"] == {"$path": "src/server"}       # the seed's map kept
    assert proj["tree"][SSS]["$ignoreUnknownInstances"] is True        # the place's models stay
    hashes = json.loads(show(game, b, ".foundry/studio-import.json"))  # in git
    assert len(hashes["scripts"]) == 5 and hashes["branch"] == b
    assert not (tmp_path / "locks" / "studio.lock").exists()            # released
    # a second run while the first waits compares instead (plan: "a second run compares")
    fake.dm[MAIN]["src"] = "print('main 2')\n"
    fake.put((SSS, "New"), "Script", "print('new')\n")
    rc, out = run(game, fake, tmp_path)
    assert rc == 0 and out[0].startswith("IMPORT COMPARES: import ") and \
        out[-1].startswith(f"IMPORT COMPARED with {b}")
    rc, out = run(game, fake, tmp_path, "--compare")
    assert rc == 0 and out[-1] == f"IMPORT COMPARED with {b}: 1 added, 1 changed, 0 removed in Studio"
    assert "CHANGED src/studio/ServerScriptService/Main.server.luau" in out
    assert "ADDED src/studio/ServerScriptService/New.server.luau" in out
    assert len(SE.load(str(game))["items"]) == 1                        # nothing written


def test_a_script_changed_while_it_is_read_writes_nothing(game, tmp_path, monkeypatch):
    fake = place()
    real = fake.execute_luau

    def racing(code, datamodel="Edit", timeout=120.0):
        if code.startswith("-- foundry-sync:read"):
            fake.dm[MAIN]["src"] = "print('typed meanwhile')\n"
        return real(code, datamodel, timeout)
    fake.execute_luau = racing
    rc, out = run(game, fake, tmp_path)
    assert rc == 2 and "changed in Studio while it was read" in out[-1]
    assert SE.load(str(game))["items"] == []
    assert "import/" not in git(game, "branch", "--list")


def test_duplicate_names_nested_holders_and_disabled_scripts(game, tmp_path):
    fake = ListStudio()
    for k in ("Folder", "folder"):                     # Studio's default name, twice by case
        fake.put((SSS, k), "Folder")
        fake.put((SSS, k, "S"), "Script", f"print('{k}')\n")
    fake.put((SSS, "Lib"), "Folder")                   # a Folder and a script share a name
    fake.put((SSS, "Lib", "A"), "ModuleScript", "return 1\n")
    fake.put((SSS, "lib"), "ModuleScript", "return 2\n")
    fake.put((SSS, "M"), "ModuleScript", "return {}\n")    # M > Folder F > Script S
    fake.put((SSS, "M", "F"), "Folder")
    fake.put((SSS, "M", "F", "S"), "Script", "print('s')\n")
    fake.put((SSS, "Off"), "Script", "print('off')\n")
    fake.dm[(SSS, "Off")]["en"] = False
    fake.put((SSS, "Cl"), "Script", "print('client')\n")
    fake.dm[(SSS, "Cl")]["rc"] = "Client"
    rc, out = run(game, fake, tmp_path)
    assert rc == 0, out
    b = SE.open_items(SE.load(str(game)))[0]["branch"]
    files = git(game, "ls-tree", "-r", "--name-only", b, "--", "src/studio").split()
    assert files == ["src/studio/ServerScriptService/M/F/S.server.luau",
                     "src/studio/ServerScriptService/M/init.luau"]
    for name in ("Folder.S", "folder.S", "Lib.A", "lib"):
        assert any(o.startswith(f"NOT TAKEN ServerScriptService.{name}: another instance "
                                "beside it") for o in out), name
    assert any(o.startswith("NOT TAKEN ServerScriptService.Off: a disabled script") for o in out)
    assert any(o.startswith("NOT TAKEN ServerScriptService.Cl: RunContext Client") for o in out)


def test_the_import_fills_an_empty_mounted_folder_and_refuses_bad_maps_and_rojo(game, tmp_path):
    proj = json.loads((game / "default.project.json").read_text(encoding="utf-8"))
    proj["tree"]["ReplicatedFirst"] = {"$path": {"optional": "src/first"}}
    write(game, "default.project.json", json.dumps(proj, indent=2))
    write(game, "src/first/.gitkeep", "")
    git(game, "add", "-A")
    git(game, "commit", "-qm", "template src/first")
    fake = ListStudio()
    fake.put(("ReplicatedFirst", "Loading"), "LocalScript", "print('loading')\n")
    rc, out = run(game, fake, tmp_path)
    assert rc == 0, out
    b = SE.open_items(SE.load(str(game)))[0]["branch"]
    assert show(game, b, "src/first/Loading.client.luau") == "print('loading')"
    assert json.loads(show(game, b, "default.project.json"))["tree"]["ReplicatedFirst"] == {
        "$path": "src/first", "$ignoreUnknownInstances": True}     # plain: the push maps it
    # landed, the first push keeps the script (it is mapped, unchanged since the import)
    _land(game, "branch", b)
    SE.update(str(game), lambda d: [i.update(state="done") for i in d["items"]])
    res = sync(game, fake)
    assert res["import_gone"] == [] and fake.dm[("ReplicatedFirst", "Loading")]["tag"]
    assert fake.dm[("ReplicatedFirst", "Loading")]["src"] == "print('loading')\n"
    # a run after it landed compares with HEAD: nothing differs
    rc, out = run(game, fake, tmp_path)
    assert rc == 0 and out[-1] == "IMPORT COMPARED with HEAD: 0 added, 0 changed, 0 removed in Studio"
    # a map that is not plain JSON stops the import (replacing it would drop every mount)
    git(game, "rm", "-q", ".foundry/studio-import.json")
    write(game, "default.project.json", '{"name": "t", // a comment\n "tree": {}}')
    git(game, "commit", "-qam", "jsonc")
    SE.update(str(game), lambda d: d.update(items=[]))
    rc, out = run(game, fake, tmp_path)
    assert rc == 2 and "not plain JSON" in out[-1]
    out = []
    assert G.main(["--repo", str(game), "--lock-dir", str(tmp_path / "locks"), "import"],
                  out=out.append, official=fake, community=object()) == 2
    assert "Rojo would replace the place's scripts" in out[-1]


def test_credentials_and_template_folders_stop_the_import_before_anything_is_written(
        game, tmp_path):
    fake = place()
    rc, out = run(game, fake, tmp_path, strict=True)        # Server is the seed's own folder
    assert rc == 2 and "Rename those folders in Studio" in out[-1] and "--skip-mapped" in out[-1]
    assert SE.load(str(game))["items"] == []
    fake.dm[MAIN]["src"] = 'local api_key = "abcdefghijklmnopqrstuvwxyz0123"\n'
    rc, out = run(game, fake, tmp_path)
    assert rc == 2 and "hold what looks like a credential" in out[-1]
    assert "CREDENTIAL src/studio/ServerScriptService/Main.server.luau: looks like a API key/token literal" in out
    assert SE.load(str(game))["items"] == [] and "import/" not in git(game, "branch", "--list")


def test_a_studio_error_is_a_plain_refusal(game, tmp_path):
    fake = place()
    fake.error = "Studio is not open"
    rc, out = run(game, fake, tmp_path)
    assert rc == 2 and out[-1].startswith("IMPORT NOT DONE") and "Studio is not open" in out[-1]
    assert SE.load(str(game))["items"] == []


# ---- readiness, the answer and landing -------------------------------------------------
def test_sprints_wait_until_the_import_lands_then_imported_scripts_are_guarded(
        game, tmp_path, monkeypatch):
    P = _proj(game)
    st = _Store()
    c = SimpleNamespace(store=st)
    spec = SimpleNamespace(scope=["src/other.lua"])
    why = SE.hold(c, P, {"task_id": "S1", "data": {}}, spec)
    assert why.startswith("waiting for the Studio import: with the place open in Studio")
    assert studio_host.held({"data": st.data["S1"]})                     # out of the lane
    # a project without the setting never waits
    assert SE.hold(c, _proj(game, imp=False), {"task_id": "S9", "data": {}}, spec) == ""
    fake = place()
    assert run(game, fake, tmp_path)[0] == 0
    it = SE.open_items(SE.load(str(game)))[0]
    assert "approve or discard" in SE.hold(c, P, {"task_id": "S1", "data": {}}, spec)
    notices = [e[3] for e in st.events if e[2] == "operator_notice"]
    assert notices[-1]["kind"] == "studio_import" and "5 script(s)" in notices[-1]["title"]
    blk = SE.status({"proj": P})["proj"]["items"][0]
    assert blk["kind"] == "import" and blk["taken"] == 5
    with pytest.raises(SE.EditsError, match="approved \\(accept\\) or discarded"):
        SE.answer(c, P, it["id"], "merge")
    added = []
    monkeypatch.setattr(prep_queue, "add", lambda c, pid, kind, msg, **kw: added.append(
        (pid, kind, msg, kw)) or {"id": "pq-0000000009"})
    assert "queued as repo change pq-0000000009" in SE.answer(c, P, it["id"], "accept")
    assert added[0][1] == "branch" and added[0][3]["source"] == it["branch"]
    assert "to land through Repo changes" in SE.hold(c, P, {"task_id": "S1", "data": {}}, spec)
    # it lands for real (the prep queue's branch kind), and settles
    sha, _note = _land(game, "branch", it["branch"])
    assert sha and git(game, "rev-parse", "HEAD") == sha
    assert (game / "src/studio/ServerScriptService/Main.server.luau").exists()
    # readiness reads git: the landed import counts in any clone, before the record settles
    assert SE.import_in_head(str(game))
    assert SE.hold(c, P, {"task_id": "S7", "data": {}}, spec) == ""
    # an already-applied landing has no sha of its own: the push finds it in the history
    monkeypatch.setattr(prep_queue, "get", lambda store, eid: {"status": "already_applied",
                                                               "log": [], "sha": ""})
    SE.settle(c, P)
    rec = SE.load(str(game))
    assert rec["import"]["id"] == it["id"] and rec["discard"] == []
    assert SE.imported(str(game), rec)[1] == sha
    assert SE.hold(c, P, {"task_id": "S1", "data": dict(st.data["S1"])}, spec) == ""
    assert st.data["S1"][SE.KEY] is None                                  # the hold lifts
    # the owner kept working in Studio before the first push: kept and asked, never lost
    fake.dm[MAIN]["src"] = "print('main, edited after the import')\n"
    res = sync(game, fake)
    assert res["hand_edits"] == ["src/studio/ServerScriptService/Main.server.luau"]
    assert fake.dm[MAIN]["src"] == "print('main, edited after the import')\n"
    assert fake.dm[MAIN]["tag"] is None                                   # never adopted
    assert fake.dm[(SSS, "Lib")]["tag"]                                   # the rest adopted
    edits = [i for i in SE.open_items(SE.load(str(game))) if i.get("kind") != "import"]
    assert len(edits) == 1 and edits[0]["based"] is True and edits[0]["base"] == sha
    assert show(game, edits[0]["branch"], "src/studio/ServerScriptService/Main.server.luau") \
        == "print('main, edited after the import')"
    # a script unchanged since the import still takes HEAD's newer version
    write(game, "src/studio/ServerScriptService/Tools/Helper.luau", "return 'help 2'\n")
    git(game, "commit", "-qam", "agent change")
    sync(game, fake)
    assert fake.dm[(SSS, "Tools", "Helper")]["src"] == "return 'help 2'\n"
    # scripts that live only in the place are left alone, and adopt-clean is refused
    assert fake.dm[("Workspace", "Car", "Drive")]["src"] == "print('drive')\n"
    with pytest.raises(G.GateTooling, match="imported from Studio, and --adopt-clean"):
        sync(game, fake, adopt_clean=True)
    assert ("Workspace", "Car", "Drive") in fake.dm


def test_an_imported_script_renamed_before_its_first_push_is_deleted_only_if_unchanged(
        game, tmp_path, monkeypatch):
    fake = place()
    fake.put((SSS, "Two"), "Script", "print('two')\n")
    assert run(game, fake, tmp_path)[0] == 0
    it = SE.open_items(SE.load(str(game)))[0]
    landed, _n = _land(game, "branch", it["branch"])
    # the first sprint renames Main and deletes Two before any push gave them a tag
    git(game, "mv", "src/studio/ServerScriptService/Main.server.luau",
        "src/studio/ServerScriptService/Boot.server.luau")
    git(game, "rm", "-q", "src/studio/ServerScriptService/Two.server.luau")
    git(game, "commit", "-qm", "rename")
    fake.dm[(SSS, "Two")]["src"] = "print('two, edited in Studio')\n"   # changed since
    res = sync(game, fake)
    assert MAIN not in fake.dm and (SSS, "Boot") in fake.dm               # no double run
    assert res["import_gone"] == ["ServerScriptService.Main"] and res["import_deleted"] == 1
    assert fake.dm[(SSS, "Two")]["src"] == "print('two, edited in Studio')\n"   # kept
    assert "ServerScriptService.Two" not in res["untracked"]
    assert res["hand_edits"] == ["src/studio/ServerScriptService/Two.server.luau"]   # asked
    edit = [i for i in SE.open_items(SE.load(str(game))) if i.get("kind") != "import"][0]
    assert edit["based"] is True and edit["scripts"][0]["gone"] is True
    # HEAD lost the hashes file while its history holds the landing: fail closed
    SE.update(str(game), lambda d: d.update({"import": {"id": it["id"], "landed": landed}}))
    git(game, "rm", "-q", ".foundry/studio-import.json")
    git(game, "commit", "-qm", "oops")
    with pytest.raises(G.GateTooling, match="hashes cannot be read"):
        sync(game, fake)
    # a branch cut before the landing (no hashes file, landing not in its history) pushes
    git(game, "checkout", "-q", "-b", "old", f"{landed}^")
    assert SE.imported(str(game), SE.load(str(game))) == ({}, "", {})


def test_a_script_that_stayed_in_the_place_is_never_overwritten(game, tmp_path):
    fake = place()
    fake.put((SSS, "Off"), "Script", "print('mine, disabled')\n")
    fake.dm[(SSS, "Off")]["en"] = False
    assert run(game, fake, tmp_path)[0] == 0
    _land(game, "branch", SE.open_items(SE.load(str(game)))[0]["branch"])
    # an agent later adds a file where that disabled script sits
    write(game, "src/studio/ServerScriptService/Off.server.luau", "print('agent')\n")
    git(game, "add", "-A")
    git(game, "commit", "-qm", "agent adds Off")
    res = sync(game, fake)
    assert fake.dm[(SSS, "Off")]["src"] == "print('mine, disabled')\n"
    assert "src/studio/ServerScriptService/Off.server.luau" in res["hand_edits"]
    it = [i for i in SE.open_items(SE.load(str(game))) if i.get("kind") != "import"][0]
    assert it["based"] is False                                 # only discard is offered


def test_a_queued_answer_whose_repo_change_is_gone_opens_again(game, tmp_path, monkeypatch):
    assert run(game, place(), tmp_path)[0] == 0
    it = SE.open_items(SE.load(str(game)))[0]
    P = _proj(game)
    c = SimpleNamespace(store=_Store())
    monkeypatch.setattr(prep_queue, "add", lambda *a, **k: {"id": "pq-2"})
    SE.answer(c, P, it["id"], "accept")
    monkeypatch.setattr(prep_queue, "get", lambda store, eid: None)
    SE.settle(c, P)
    i = SE.load(str(game))["items"][0]
    assert i["state"] == "open" and "gone" in i["detail"]


def test_the_kit_hook_reports_studio_code_without_blocking(tmp_path):
    import subprocess
    import sys
    from tests.test_roblox_kit_template import render
    root = render(tmp_path / "g", "mcp_push", False)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    git(root, "config", "core.autocrlf", "false")

    # a stylua that finds every file badly formatted (Studio code usually is)
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "stylua.bat").write_text("@exit /b 1\r\n", encoding="ascii")
    (tools / "stylua").write_text("#!/bin/sh\nexit 1\n", encoding="ascii")
    (tools / "stylua").chmod(0o755)
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""),
           "PYTHONIOENCODING": "utf-8"}

    def staged(rel):
        write(root, rel, "print('a')\n")
        git(root, "add", rel)
        r = subprocess.run([sys.executable, "tools/hooks/precommit_check.py"], cwd=root,
                           capture_output=True, text=True, encoding="utf-8", timeout=120,
                           env=env)
        git(root, "reset", "-q", "--", rel)
        return r
    r = staged("src/studio/ServerScriptService/Main.server.luau")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "stylua" not in r.stdout + r.stderr          # the owner's code is not formatted
    r = staged("src/server/Extra.server.lua")
    assert r.returncode != 0 and "stylua --check fails" in r.stdout + r.stderr
    # the import's hashes file may not be deleted
    write(root, ".foundry/studio-import.json", '{"scripts": []}\n')
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "seed")          # no hook installed in this copy
    git(root, "rm", "-q", ".foundry/studio-import.json")
    r = subprocess.run([sys.executable, "tools/hooks/precommit_check.py"], cwd=root,
                       capture_output=True, text=True, encoding="utf-8", timeout=120, env=env)
    assert r.returncode != 0 and "deleting or moving it stops every Studio push" in r.stdout


def test_discarding_an_import_lets_it_run_again_and_writes_no_discard(game, tmp_path):
    fake = place()
    assert run(game, fake, tmp_path)[0] == 0
    it = SE.open_items(SE.load(str(game)))[0]
    P = _proj(game)
    c = SimpleNamespace(store=_Store())
    with pytest.raises(SE.EditsError, match="names exactly"):
        SE.answer(c, P, it["id"], "discard", confirm=[])
    out = SE.answer(c, P, it["id"], "discard", confirm=[s["path"] for s in it["scripts"]])
    assert "run `studio_gate import` again" in out
    rec = SE.load(str(game))
    assert rec["discard"] == [] and SE.open_items(rec) == [] and "import" not in rec
    assert run(game, fake, tmp_path)[0] == 0


def test_a_failed_landing_opens_the_item_again(game, tmp_path, monkeypatch):
    assert run(game, place(), tmp_path)[0] == 0
    it = SE.open_items(SE.load(str(game)))[0]
    P = _proj(game)
    c = SimpleNamespace(store=_Store())
    monkeypatch.setattr(prep_queue, "add", lambda *a, **k: {"id": "pq-1"})
    SE.answer(c, P, it["id"], "accept")
    monkeypatch.setattr(prep_queue, "get", lambda store, eid: {
        "status": "failed", "log": [{"msg": "patch does not apply"}]})
    SE.settle(c, P)
    rec = SE.load(str(game))
    assert rec["items"][0]["state"] == "open" and "patch does not apply" in \
        rec["items"][0]["detail"] and "import" not in rec


def test_the_landed_import_survives_trimming():
    d = {"items": [], "discard": [], "import": {"id": "0123abcd", "landed": "a" * 40}}
    assert SE.import_landed(d)
    assert not SE.import_landed({"items": [{"kind": "import", "state": "done"}]})


# ---- the setting, the seed and the router -----------------------------------------------
def test_the_setting_ships_off_with_a_schema_control():
    from foundry_automation.schema import FIELDS
    f = {x.key: x for x in FIELDS}["roblox.studio_import"]
    assert f.type == "bool" and f.default is False and f.since == "0.181.328"


def test_new_game_sets_it_for_a_game_that_lives_in_studio(tmp_path):
    from foundry_coordinator import newgame as NG
    kw = dict(project_id="sons", name="S", workspace="", branch="main", url="", push_url="",
              studio_sync="mcp_push", client="opencode", assets=True, env_prefix="SONS",
              ids={}, rojo_port=NG.DEFAULT_ROJO_PORT,
              push_bridge_port=NG.DEFAULT_PUSH_BRIDGE_PORT)
    assert NG.project_raw(**kw, studio_only=True)["roblox"]["studio_import"] is True
    assert "studio_import" not in NG.project_raw(**kw)["roblox"]
    import argparse
    ap = argparse.ArgumentParser()
    NG.add_parser(ap.add_subparsers(dest="cmd"))
    a = ap.parse_args(["new-game", "--id", "sons", "--repo", str(tmp_path), "--sync", "rojo",
                       "--studio-only"])
    assert a.studio_only is True
    with pytest.raises(NG.SeedError, match="--studio-only needs --sync mcp_push or manual"):
        NG.seed(a, say=lambda s: None, ask=lambda s: "n")
    from foundry_router import new_game as RG
    g = {"id": "sons", "name": "S", "repo": "", "studio_sync": "mcp_push",
         "client": "opencode", "assets": True, "studio_only": True, "test_universe_id": 0,
         "test_place_id": 0, "live_universe_id": 0, "live_place_id": 0}
    assert "--studio-only" in RG.seed_command(g)
    assert "--studio-only" not in RG.seed_command({**g, "studio_only": False})
