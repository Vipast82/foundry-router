"""v0.181.299 "Rojo optional": [animaluprising] studio_sync = rojo | mcp_push | manual.

The mcp_push half runs studio_gate.sync_head against an in-process fake Studio (a dict
DataModel that answers the runner's own "-- foundry-sync:*" Luau snippets and fetches each
pushed file over HTTP from the runner's real repo bridge), never Studio itself. The rest
covers every place the mode changes behaviour: service needs, infra checks, doctor, role
rules, prompts, fast lane, studio_calls, merge retry, auto-heal and the client doctor."""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.request
from types import SimpleNamespace

import pytest

from foundry_automation import role_rules as RR
from foundry_automation import service_map as SM
from foundry_automation.studio_sync import mode_of, owner_words
from foundry_coordinator.projects.animaluprising import studio_gate as G
from tests.coordinator.test_tracks_studio_batch import env  # noqa: F401  (fixture)
from tests.coordinator.test_studio_gate import fakes, repo  # noqa: F401  (fixtures)

SERVICES = ("ReplicatedStorage", "ServerScriptService", "StarterPlayer", "Workspace",
            "ReplicatedFirst")
SCRIPTS = ("Script", "LocalScript", "ModuleScript")
LONG = r"\[(=*)\[\n(.*?)\]\1\]"

PROJECT = {"name": "t", "tree": {
    "$className": "DataModel",
    "ReplicatedStorage": {"Shared": {"$path": "src/shared"},
                          "Packages": {"$path": "Packages"}},
    "ServerScriptService": {"Server": {"$path": "src/server"},
                            "S46_check": {"$path": "tests/S46_check.lua"}},
    "StarterPlayer": {"StarterPlayerScripts": {"Client": {"$path": "src/client"}}},
    "Workspace": {"Models": {"$path": "assets"}}}}


# ---- the fake Studio -------------------------------------------------------------
class FakeStudio:
    """The official MCP's execute_luau (Edit DM) for the sync snippets only. `dm` maps a
    name tuple ("ServerScriptService", "Server", "Runtime") to {c, src, tag}."""

    def __init__(self):
        self.dm: dict = {}
        self.calls: list = []                 # (kind, payload)
        self.fail_paths: set = set()          # a file ending in one of these fails its write
        self.error = ""                       # every call answers this tool error
        self.gets: list = []                  # every HttpService GET the pushes made

    def resolve(self, timeout=30.0):
        return "TEST"

    def put(self, names, cls, src="", tag=None):
        self.dm[tuple(names)] = {"c": cls, "src": src, "tag": tag}

    def _find(self, names):
        names = tuple(names)
        if not names or names[0] not in SERVICES:
            return None
        if len(names) == 1:
            return {"c": "Service", "src": "", "tag": None}
        return self.dm.get(names)

    def _children(self, names):
        names = tuple(names)
        return [k for k in self.dm if len(k) == len(names) + 1 and k[:len(names)] == names]

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        assert datamodel == "Edit"
        if self.error:
            return {"text": self.error, "is_error": True}
        m = re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S)
        items = json.loads(m.group(2)) if m else None
        kind = code.split("\n", 1)[0].replace("-- foundry-sync:", "")
        self.calls.append((kind, items))
        if kind == "scan":
            out = []
            for names in items:
                x = self._find(names)
                if x is None:
                    out.append({"c": "", "h": "missing"})
                elif x["c"] in SCRIPTS or x["c"] == "StringValue":
                    out.append({"c": x["c"], "h": G.fnv1a32_hex(x["src"].encode("utf-8"))})
                else:
                    out.append({"c": x["c"], "h": ""})
                if x is not None and len(tuple(names)) > 1:
                    out[-1]["t"] = x["tag"] is not None
                    if x.get("p"):                       # v0.181.327: FoundrySyncHash
                        out[-1]["p"] = x["p"]
            return {"text": json.dumps({"r": out}), "is_error": False}
        if kind == "stamp":                              # v0.181.327
            res = {"stamped": []}
            for i, it in enumerate(items, 1):
                x = self._find(it["n"])
                if x is not None and x["tag"] is not None and \
                        G.fnv1a32_hex(x["src"].encode("utf-8")) == it["h"]:
                    x["p"] = it["h"]
                    res["stamped"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        if kind == "untracked":
            got, seen = [], set()
            for root in items:
                root = tuple(root)
                for k, v in self.dm.items():
                    if k[:len(root)] == root and k not in seen and v["c"] in SCRIPTS \
                            and v["tag"] is None:
                        seen.add(k)
                        got.append({"n": list(k), "c": v["c"], "k": len(self._children(k))})
            return {"text": json.dumps({"u": got}), "is_error": False}
        if kind == "adopt":
            tag = re.search(r"local TAG = " + LONG, code, re.S).group(2)
            res = {"adopted": []}
            for i, names in enumerate(items, 1):
                x = self._find(names)
                if x is not None and x["tag"] is None:
                    x["tag"] = tag
                    if x["c"] in SCRIPTS:                # v0.181.327: adopt stamps the hash
                        x["p"] = G.fnv1a32_hex(x["src"].encode("utf-8"))
                    res["adopted"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        if kind == "clean":
            res = {"deleted": [], "kept": []}
            for i, names in enumerate(items, 1):
                x = self._find(names)
                if x is not None and x["tag"] is None and x["c"] in SCRIPTS \
                        and not self._children(names):
                    del self.dm[tuple(names)]
                    res["deleted"].append(i)
                elif x is not None:
                    res["kept"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        if kind == "tagged":
            got = [{"n": list(k), "c": v["c"]} for k, v in self.dm.items()
                   if k[0] in items and v["tag"] is not None]
            return {"text": json.dumps({"tagged": got}), "is_error": False}
        if kind == "push":
            tag = re.search(r"local TAG = " + LONG, code, re.S).group(2)
            url = re.search(r"local BUNDLE = " + LONG, code, re.S).group(2)
            bundle = {}
            if url:
                self.gets.append(url)
                bundle = json.loads(urllib.request.urlopen(url, timeout=10).read()
                                    .decode("utf-8"))
            res = {"ok": [], "fail": []}
            for i, it in enumerate(items, 1):
                try:
                    self._push(it, tag, bundle)
                    res["ok"].append(i)
                except Exception as e:                       # noqa: BLE001
                    res["fail"].append({"i": i, "e": str(e)})
            return {"text": json.dumps(res), "is_error": False}
        if kind == "delete":
            res = {"deleted": [], "kept": []}
            for i, names in enumerate(items, 1):
                x = self._find(names)
                if x is not None and x["tag"] is not None:
                    if self._children(names):
                        res["kept"].append(i)
                    else:
                        del self.dm[tuple(names)]
                        res["deleted"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        raise AssertionError(f"unexpected Edit snippet: {code[:80]!r}")

    def _push(self, it, tag, bundle):
        names = tuple(it["n"])
        if len(names) < 2:
            raise RuntimeError("a whole service cannot be a script")
        if names[0] not in SERVICES:
            raise RuntimeError(f"no service {names[0]}")
        for k in range(2, len(names)):
            if self._find(names[:k]) is None:
                self.put(names[:k], "Folder", tag=tag)
        where = it.get("k") or it.get("u") or ""
        if any(where.endswith(p) for p in self.fail_paths):
            raise RuntimeError("HttpService is not allowed to access that host")
        if "k" in it:
            src = bundle[it["k"]]
        else:
            self.gets.append(it["u"])
            src = urllib.request.urlopen(it["u"], timeout=10).read().decode("utf-8")
        x = self._find(names)
        if x is not None and x["c"] != it["c"]:
            if x["tag"] is None:
                raise RuntimeError(f"class conflict: {'.'.join(names)} is a {x['c']} Foundry did "
                                   f"not make (left alone); HEAD needs a {it['c']}")
        self.put(names, it["c"], src, tag)
        self.dm[names]["p"] = G.fnv1a32_hex(src.encode("utf-8"))   # v0.181.327

    def kinds(self):
        return [k for k, _ in self.calls]

    def pushed(self):
        return [tuple(it["n"]) for k, items in self.calls if k == "push" for it in items]


# ---- a small game checkout -------------------------------------------------------
def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def write(repo, rel, text, binary=False):
    p = repo.joinpath(*rel.split("/"))
    p.parent.mkdir(parents=True, exist_ok=True)
    if binary:
        p.write_bytes(text)
    else:
        p.write_text(text, encoding="utf-8", newline="\n")


FILES = {
    "src/shared/init.lua": "return {name = 'Shared'}\n",
    "src/shared/Util.lua": "local U = {}\nfunction U.add(a, b) return a + b end\nreturn U\n",
    "src/shared/Data.json": '{"a": 1}\n',
    "src/shared/Notes.txt": "plain text\n",
    "src/shared/README.md": "# not synced\n",
    "src/server/Runtime.server.lua": "print('server')\n",
    "src/server/Boot/init.server.luau": "print('boot')\n",
    "src/server/Boot/Helper.lua": "return 1\n",
    "src/client/Runtime.client.lua": "print('client')\n",
    "tests/S46_check.lua": "return {ok = true}\n",
}


@pytest.fixture
def game(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "0")       # never the live 34873
    repo = tmp_path / "game"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "core.autocrlf", "false")
    write(repo, "default.project.json", json.dumps(PROJECT, indent=2))
    write(repo, ".gitignore", "Packages/\n.plan/\n")
    for rel, text in FILES.items():
        write(repo, rel, text)
    write(repo, "assets/Tree.rbxm", b"<roblox!\x89\xff\x00binary", binary=True)
    # wally: never committed, a nested Rojo project per package (working tree, read-only)
    write(repo, "Packages/Promise.lua", "return require(script.Parent._Index['e_promise@4.0.0']"
                                        ".promise)\n")
    write(repo, "Packages/_Index/e_promise@4.0.0/promise/default.project.json",
          json.dumps({"name": "promise", "tree": {"$path": "lib"}}))
    write(repo, "Packages/_Index/e_promise@4.0.0/promise/lib/init.lua", "return 'promise'\n")
    write(repo, "Packages/_Index/e_promise@4.0.0/promise/README.md", "not in the tree\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def gate(repo, fake, **kw):
    return G.Gate(str(repo), "SYNC1", "sprint", official=fake, community=object(),
                  create_dir=False, sync="mcp_push", **kw)


def run_sync(repo, fake, **kw):
    g = gate(repo, fake)
    try:
        return g, G.sync_head(g, **kw)
    finally:
        g.close()


# ---- sync_head -------------------------------------------------------------------
def test_first_push_writes_every_mapped_script_with_rojo_classes_and_tags(game):
    fake = FakeStudio()
    _, res = run_sync(game, fake)
    head = git(game, "rev-parse", "HEAD")
    dm = fake.dm
    assert dm[("ReplicatedStorage", "Shared")]["c"] == "ModuleScript"          # init.lua
    assert dm[("ReplicatedStorage", "Shared", "Util")]["src"] == FILES["src/shared/Util.lua"]
    assert dm[("ReplicatedStorage", "Shared", "Notes")]["c"] == "StringValue"
    assert dm[("ServerScriptService", "Server", "Runtime")]["c"] == "Script"
    assert dm[("ServerScriptService", "Server", "Boot")]["c"] == "Script"     # init.server.luau
    assert dm[("ServerScriptService", "Server", "Boot", "Helper")]["c"] == "ModuleScript"
    assert dm[("StarterPlayer", "StarterPlayerScripts", "Client", "Runtime")]["c"] == "LocalScript"
    assert dm[("ServerScriptService", "S46_check")]["src"] == FILES["tests/S46_check.lua"]
    # wally from the working tree; the package's project tree decides (README not in it)
    assert dm[("ReplicatedStorage", "Packages", "Promise")]["c"] == "ModuleScript"
    pkg = ("ReplicatedStorage", "Packages", "_Index", "e_promise@4.0.0", "promise")
    assert dm[pkg]["src"] == "return 'promise'\n" and res["wally"] == 2
    # folders it made are tagged too; everything written carries FoundrySync=<head12>
    assert dm[("StarterPlayer", "StarterPlayerScripts")]["c"] == "Folder"
    assert {v["tag"] for v in dm.values()} == {head[:12]}
    # not pushed: models and non-script files (listed), README never synced at all
    assert sorted(x["path"] for x in res["not_pushed"]) == ["assets/Tree.rbxm",
                                                            "src/shared/Data.json"]
    assert not any("README" in ".".join(k) for k in dm)
    assert res["targets"] == 10 and res["pushed"] == 10 and res["missing"] == 10
    assert res["failed"] == [] and fake.kinds().count("push") == 1
    # the written files were scanned again after the push
    assert fake.kinds() == ["scan", "tagged", "untracked", "push", "scan"]
    # one bridge request for the whole chunk (a JSON bundle), not one per file
    assert res["requests"] == 1 and len(fake.gets) == 1 and "/b/" in fake.gets[0]
    line = G.sync_summary(res)
    assert "10 mapped file(s), 10 differed (10 missing, 0 changed), pushed 10" in line
    assert "NOT PUSHED 2" in line


def test_second_push_is_a_no_op(game):
    fake = FakeStudio()
    run_sync(game, fake)
    fake.calls.clear()
    _, res = run_sync(game, fake)
    assert res["differ"] == 0 and res["pushed"] == 0 and res["unchanged"] == 10
    assert fake.kinds() == ["scan", "tagged", "untracked"]       # nothing written or deleted


def test_only_the_changed_file_is_pushed(game):
    fake = FakeStudio()
    run_sync(game, fake)
    write(game, "src/shared/Util.lua", "return {changed = true}\n")
    git(game, "commit", "-qam", "change util")
    write(game, "src/server/Runtime.server.lua", "print('uncommitted')\n")   # never pushed
    fake.calls.clear()
    _, res = run_sync(game, fake)
    assert res["differ"] == 1 and res["changed"] == 1 and res["pushed"] == 1
    assert fake.pushed() == [("ReplicatedStorage", "Shared", "Util")]
    assert fake.dm[("ReplicatedStorage", "Shared", "Util")]["src"] == "return {changed = true}\n"
    assert fake.dm[("ServerScriptService", "Server", "Runtime")]["src"] == "print('server')\n"
    # a hand edit in Studio to a script with no recorded hash (pushed before v0.181.327) is a
    # difference too, and HEAD wins; with a hash it is kept and asked about (test_studio_edits_v327)
    fake.dm[("ServerScriptService", "S46_check")].pop("p")
    fake.dm[("ServerScriptService", "S46_check")]["src"] = "-- edited in Studio\n"
    _, res = run_sync(game, fake)
    assert res["pushed"] == 1
    assert fake.dm[("ServerScriptService", "S46_check")]["src"] == FILES["tests/S46_check.lua"]


def test_only_tagged_instances_gone_at_head_are_deleted(game):
    fake = FakeStudio()
    run_sync(game, fake)
    fake.put(("ServerScriptService", "Server", "Manual"), "ModuleScript", "-- by hand")
    fake.put(("ReplicatedStorage", "Untagged"), "Folder")
    git(game, "rm", "-q", "src/server/Boot/Helper.lua", "src/shared/Notes.txt")
    git(game, "commit", "-qm", "drop two files")
    fake.calls.clear()
    _, res = run_sync(game, fake)
    assert res["gone"] == 2 and res["deleted"] == 2 and res["pushed"] == 0
    assert ("ServerScriptService", "Server", "Boot", "Helper") not in fake.dm
    assert ("ReplicatedStorage", "Shared", "Notes") not in fake.dm
    assert ("ServerScriptService", "Server", "Boot") in fake.dm               # still at HEAD
    assert ("ServerScriptService", "Server", "Manual") in fake.dm             # untagged: kept
    assert ("ReplicatedStorage", "Untagged") in fake.dm
    # ... and named: an untagged script HEAD does not map, under a mounted folder
    assert res["untracked"] == ["ServerScriptService.Server.Manual"]
    assert "UNTRACKED 1" in G.sync_summary(res)
    # a tagged instance whose file is gone but that holds something else is kept and listed
    git(game, "rm", "-q", "src/server/Boot/init.server.luau")
    git(game, "commit", "-qm", "drop boot")
    fake.put(("ServerScriptService", "Server", "Boot", "Other"), "Part")
    _, res = run_sync(game, fake)
    assert res["kept"] == ["ServerScriptService.Server.Boot"]
    assert ("ServerScriptService", "Server", "Boot") in fake.dm


def test_a_wrong_class_is_replaced_only_when_foundry_made_it(game):
    fake = FakeStudio()
    head = git(game, "rev-parse", "HEAD")
    fake.put(("ServerScriptService", "Server"), "Folder")
    fake.put(("ServerScriptService", "Server", "Runtime"), "ModuleScript", "x", tag=head[:12])
    fake.put(("ServerScriptService", "S46_check"), "Script", "y")              # untagged
    g = gate(game, fake)
    try:
        with pytest.raises(G.GateTooling) as e:
            G.sync_head(g)
    finally:
        g.close()
    msg = str(e.value)
    assert "wrong class for HEAD" in msg and "push --adopt-clean" in msg
    assert "ServerScriptService.S46_check (Script, HEAD needs a ModuleScript)" in msg
    assert "push" not in fake.kinds()                       # stopped before writing anything
    assert fake.dm[("ServerScriptService", "S46_check")]["c"] == "Script"     # left alone
    # without the untagged conflict, the tagged wrong-class instance is replaced
    del fake.dm[("ServerScriptService", "S46_check")]
    run_sync(game, fake)
    assert fake.dm[("ServerScriptService", "Server", "Runtime")]["c"] == "Script"


def test_rojo_made_instances_are_adopted_then_deleted_when_gone_at_head(game):
    fake = FakeStudio()
    run_sync(game, fake)
    for v in fake.dm.values():                       # what Rojo leaves: the same, untagged
        v["tag"] = None
    fake.calls.clear()
    _, res = run_sync(game, fake)
    assert res["differ"] == 0 and res["to_adopt"] == 10 and res["adopted"] == 10
    assert "adopt" in fake.kinds() and "push" not in fake.kinds()
    assert "adopted 10" in G.sync_summary(res)
    scripts = [k for k, v in fake.dm.items() if v["c"] in SCRIPTS + ("StringValue",)]
    assert all(fake.dm[k]["tag"] for k in scripts)
    # a server script deleted at HEAD after the switch is removed now (it was adopted)
    git(game, "rm", "-q", "src/server/Runtime.server.lua")
    git(game, "commit", "-qm", "drop runtime")
    _, res = run_sync(game, fake)
    assert res["deleted"] == 1 and ("ServerScriptService", "Server", "Runtime") not in fake.dm
    # a dry run reports what it would adopt and adopts nothing
    fake.dm[("ServerScriptService", "S46_check")]["tag"] = None
    g = gate(game, fake)
    try:
        res = G.sync_head(g, dry_run=True)
    finally:
        g.close()
    assert res["to_adopt"] == 1 and res["adopted"] == 0
    assert fake.dm[("ServerScriptService", "S46_check")]["tag"] is None


def test_adopt_clean_deletes_only_untagged_childless_scripts_head_no_longer_maps(game):
    fake = FakeStudio()
    run_sync(game, fake)
    for v in fake.dm.values():
        v["tag"] = None
    # Runtime.server.lua renamed to Runtime.lua: the Rojo-made Script has the wrong class
    git(game, "mv", "src/server/Runtime.server.lua", "src/server/Runtime.lua")
    git(game, "commit", "-qm", "rename")
    fake.put(("ServerScriptService", "Server", "Old"), "Script", "-- gone at HEAD")
    fake.put(("ServerScriptService", "Server", "Parent"), "ModuleScript", "-- has a child")
    fake.put(("ServerScriptService", "Server", "Parent", "Kid"), "Part")
    g = gate(game, fake)
    try:
        with pytest.raises(G.GateTooling) as e:              # a normal push refuses
            G.sync_head(g)
        assert "ServerScriptService.Server.Runtime (Script, HEAD needs a ModuleScript)" \
            in str(e.value)
        res = G.sync_head(g, adopt_clean=True)
    finally:
        g.close()
    assert sorted(res["cleaned"]) == ["ServerScriptService.Server.Old",
                                      "ServerScriptService.Server.Runtime"]
    assert res["untracked"] == ["ServerScriptService.Server.Parent"]  # children: kept, named
    assert ("ServerScriptService", "Server", "Old") not in fake.dm
    assert ("ServerScriptService", "Server", "Parent") in fake.dm
    assert fake.dm[("ServerScriptService", "Server", "Runtime")]["c"] == "ModuleScript"
    assert fake.dm[("ServerScriptService", "Server", "Runtime")]["tag"]
    # never anything outside the mounted folders, never a non-script
    fake.put(("ReplicatedStorage", "Loose"), "Script", "-- not under a mount")
    g = gate(game, fake)
    try:
        res = G.sync_head(g, adopt_clean=True)
    finally:
        g.close()
    assert ("ReplicatedStorage", "Loose") in fake.dm and res["cleaned"] == []


def test_push_chunks_fetch_one_bundle_each(game, monkeypatch):
    monkeypatch.setattr(G, "SYNC_PUSH_CHUNK", 3)
    fake = FakeStudio()
    _, res = run_sync(game, fake)
    assert res["pushed"] == 10 and fake.kinds().count("push") == 4
    assert res["requests"] == 4 and len(fake.gets) == 4
    assert all("/b/" in u for u in fake.gets)
    # a byte cap splits too; a file over it goes alone
    monkeypatch.setattr(G, "SYNC_PUSH_CHUNK", 50)
    monkeypatch.setattr(G, "SYNC_BUNDLE_BYTES", 30)
    targets = [{"path": f"f{i}.lua"} for i in range(4)]
    files = {"f0.lua": b"x" * 10, "f1.lua": b"x" * 10, "f2.lua": b"x" * 50, "f3.lua": b"x"}
    assert G._push_chunks([0, 1, 2, 3], targets, files) == [[0, 1], [2], [3]]


def test_a_push_failure_is_a_tooling_stop_never_a_pass(game):
    fake = FakeStudio()
    fake.fail_paths = {"src/shared/Util.lua"}
    g = gate(game, fake)
    try:
        with pytest.raises(G.GateTooling) as e:
            G.push_studio(g, "mcp_push")
    finally:
        g.close()
    assert "src/shared/Util.lua" in str(e.value) and "HttpService" in str(e.value)
    assert not any(c["id"] == "host.studio_push" for c in g.checks)
    fake2 = FakeStudio()
    fake2.error = "UNKNOWN: Studio is not connected"
    g = gate(game, fake2)
    try:
        with pytest.raises(G.GateTooling) as e:
            G.sync_head(g)
    finally:
        g.close()
    assert "sync scan" in str(e.value)


def test_a_model_under_test_stops_the_push_and_a_dry_run_writes_nothing(game):
    fake = FakeStudio()
    g = gate(game, fake)
    try:
        res = G.sync_head(g, dry_run=True, under_test=["assets/Tree.rbxm"])
        assert res["dry_run"] and res["differ"] == 10 and res["pushed"] == 0
        assert res["models_under_test"] == ["assets/Tree.rbxm"]
        assert "push" not in fake.kinds() and fake.dm == {}
        with pytest.raises(G.GateTooling) as e:
            G.sync_head(g, under_test=["assets/Tree.rbxm"])
        assert "cannot write model files" in str(e.value) and "studio_sync = rojo" in str(e.value)
        assert fake.dm == {}
    finally:
        g.close()


def test_push_studio_runs_only_in_mcp_push_and_records_a_check(game):
    fake = FakeStudio()
    g = G.Gate(str(game), "SYNC1", "sprint", official=fake, community=object(), sync="mcp_push")
    try:
        assert G.push_studio(g, "rojo") is None and G.push_studio(g, "manual") is None
        assert fake.calls == []
        G.push_studio(g, "mcp_push")
        [c] = [c for c in g.checks if c["id"] == "host.studio_push"]
        assert c["result"] == "PASS" and "STUDIO PUSH (studio_sync = mcp_push)" in c["detail"]
    finally:
        g.close()


def test_missing_wally_install_stops_before_anything_is_written(game):
    import shutil
    shutil.rmtree(game / "Packages")
    fake = FakeStudio()
    g = gate(game, fake)
    try:
        with pytest.raises(G.GateTooling) as e:
            G.sync_head(g)
    finally:
        g.close()
    assert "Packages/ is mounted but not installed" in str(e.value) and fake.calls == []


def test_the_bridge_serves_only_the_files_it_was_handed(game):
    b = G.RepoBridge(str(game))
    b.serve({"src/shared/Util.lua": b"return 1\n", "Packages/_Index/a@1/x.lua": b"x",
             "bin.lua": b"\xff\xfe"})
    assert b.content("/f/src/shared/Util.lua") == b"return 1\n"
    assert b.content("/f/" + "Packages/_Index/a%401/x.lua") == b"x"
    assert b.content("/f/default.project.json") is None
    assert b.content("/f/../secrets.txt") is None and b.content("/f/") is None
    # bundles: only handed files, one JSON map per id; unknown ids and paths are refused
    bid = b.bundle(["src/shared/Util.lua", "Packages/_Index/a@1/x.lua"])
    assert json.loads(b.content(f"/b/{bid}")) == {"src/shared/Util.lua": "return 1\n",
                                                  "Packages/_Index/a@1/x.lua": "x"}
    assert b.bundle(["src/shared/Util.lua", "default.project.json"]) == ""
    assert b.content("/b/nope") is None and b.content("/b/") is None
    assert b.content(f"/b/{b.bundle(['bin.lua'])}") is None      # never a lossy bundle
    assert not G._utf8(b"\xff\xfe") and G._utf8("é".encode("utf-8"))
    b.serve({})
    assert b.content(f"/b/{bid}") is None                         # serve() drops bundles


def test_the_wally_walk_never_leaves_the_checkout(game, tmp_path):
    winapi = pytest.importorskip("_winapi")
    if not hasattr(winapi, "CreateJunction"):
        pytest.skip("no junctions here")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Secret.lua").write_text("return 'secret'\n", encoding="utf-8")
    winapi.CreateJunction(str(outside), str(game / "Packages" / "Evil"))
    write(game, "Packages/_Index/e_bad@1.0.0/bad/default.project.json",
          json.dumps({"name": "bad", "tree": {"$path": "../../../../src/shared"}}))
    plan = G.sync_plan(str(game), "HEAD")
    paths = {t["path"] for t in plan["targets"]}
    assert not any("Secret" in p or "Evil" in p for p in paths)
    assert not any(t["src"] == "worktree" and t["path"].startswith("src/")
                   for t in plan["targets"])                     # $path out of its package


def test_rojo_mapping_edge_cases():
    mounts = G.rojo_mounts(PROJECT)
    t = G.rojo_targets
    assert t(mounts, "src/server/Boot/init.server.luau") == [
        (["ServerScriptService", "Server", "Boot"], "Script")]
    assert t(mounts, "src/client/Runtime.client.lua") == [
        (["StarterPlayer", "StarterPlayerScripts", "Client", "Runtime"], "LocalScript")]
    assert t(mounts, "src/shared/Data.json") == [(["ReplicatedStorage", "Shared", "Data"], None)]
    assert t(mounts, "src/shared/README.md") == []
    assert t(mounts, "Packages/_Index/roblox_react@17.3.13/react/init.lua")[0][0][-2:] == \
        ["roblox_react@17.3.13", "react"]                               # dotted names whole
    assert G.rojo_resolve(mounts, "src/shared/init.lua") == ["ReplicatedStorage.Shared"]


def test_the_push_command_and_doctor_by_mode(game, monkeypatch, tmp_path):
    monkeypatch.setenv("AU_LOCK_DIR", str(tmp_path / "locks"))
    fake = FakeStudio()
    out = []
    rc = G.main(["--repo", str(game), "push", "--dry-run"], out=out.append, official=fake,
                community=object())
    assert rc == 0 and out[-1] == "PUSH DRY RUN" and fake.dm == {}
    assert any(o.startswith("NOT PUSHED assets/Tree.rbxm") for o in out)
    out = []
    assert G.main(["--repo", str(game), "push"], out=out.append, official=fake,
                  community=object()) == 0
    assert out[-1] == "PUSH DONE" and len(fake.dm) > 10
    assert not (tmp_path / "locks" / "studio.lock").exists()                # released
    ap = G.build_parser()
    assert G.sync_mode(ap.parse_args(["--repo", "x", "--sync", "manual", "doctor"])) == "manual"
    assert G.sync_mode(ap.parse_args(["--repo", "x", "doctor"])) == "rojo"
    # an inherited environment variable never switches a rojo project
    monkeypatch.setenv("FOUNDRY_STUDIO_SYNC", "mcp_push")
    assert G.sync_mode(ap.parse_args(["--repo", "x", "doctor"])) == "rojo"
    # --adopt-clean deletes, so it is never a dry run
    out = []
    assert G.main(["--repo", str(game), "push", "--dry-run", "--adopt-clean"], out=out.append,
                  official=fake, community=object()) == 2
    # whatever fails while the push is set up, studio.lock is released
    monkeypatch.setattr(G, "Gate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        G.main(["--repo", str(game), "push"], out=out.append, official=fake, community=object())
    assert not (tmp_path / "locks" / "studio.lock").exists()


DOCTOR_OK = json.dumps({"showDev": True, "http": True, "harness": True, "gateRunner": True,
                        "regressionIndex": True,
                        "devices": {d: True for d, _, _ in G.DEVICES}})


def _doctor_ids(game, monkeypatch, sync):
    seen = []

    class Studio(FakeStudio):
        client = SimpleNamespace(tool_names=lambda: ["execute_luau"])
        studio_name, studio_id = "TEST", "s1"

        def call(self, tool, args, timeout=30.0):
            assert tool == "get_studio_state"
            return {"text": '{"mode": "Edit"}', "is_error": False}

        def execute_luau(self, code, datamodel="Edit", timeout=120.0):
            if code.startswith("-- foundry-sync:"):
                return super().execute_luau(code, datamodel, timeout)
            return {"text": DOCTOR_OK, "is_error": False}

    monkeypatch.setattr(G.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    monkeypatch.setattr(G.shutil, "which", lambda n: "C:/lune.exe")
    out = []
    G.run_doctor(str(game), None, out=out.append, official=Studio(),
                 community=SimpleNamespace(tool_names=lambda: ["capture_screenshot"]), sync=sync)
    for o in out:
        m = re.match(r"(PASS|FAIL|WARN|UNKNOWN|SKIP): (doctor\.\w+)", o)
        if m:
            seen.append((m.group(2), m.group(1)))
    return dict(seen), out


def test_doctor_checks_rojo_only_in_rojo_mode(game, monkeypatch):
    ids, _ = _doctor_ids(game, monkeypatch, "rojo")
    assert ids.get("doctor.rojo") == "FAIL" and "doctor.push" not in ids
    ids, out = _doctor_ids(game, monkeypatch, "mcp_push")
    assert "doctor.rojo" not in ids
    # the dry run itself: real git, a fake Studio, nothing written (urlopen refused above)
    assert ids.get("doctor.push") == "PASS", out
    ids, _ = _doctor_ids(game, monkeypatch, "manual")
    assert "doctor.rojo" not in ids and ids.get("doctor.sync") == "PASS"


# ---- coordinator side ------------------------------------------------------------
def prof(mode=None, **raw):
    table = {} if mode is None else {"studio_sync": mode}
    return SimpleNamespace(raw={"animaluprising": table, **raw}, workspace="C:/w")


def test_mode_reader_defaults_to_rojo():
    assert mode_of(None) == "rojo" and mode_of({}) == "rojo" and mode_of("bogus") == "rojo"
    assert mode_of(prof("mcp_push")) == "mcp_push"
    assert mode_of(SimpleNamespace(profile=prof("manual"))) == "manual"
    assert mode_of({"studio_sync": "MANUAL"}) == "manual"
    assert owner_words(prof()) == "Studio and Rojo" and owner_words(prof("manual")) == "Studio"


def test_the_setting_is_in_the_schema_with_a_ui_control():
    from foundry_automation.schema import FIELDS
    [f] = [f for f in FIELDS if f.key == "animaluprising.studio_sync"]
    assert f.type == "enum" and f.default == "rojo"
    assert list(f.enum) == ["rojo", "mcp_push", "manual"]
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ex = open(os.path.join(here, "foundry_coordinator", "projects", "animaluprising",
                           "project.example.toml"), encoding="utf-8").read()
    assert '\nstudio_sync = "rojo"\n' in ex


def test_studio_needs_rojo_only_in_rojo_mode():
    assert "rojo" in SM.services_for(["studio"])
    assert "rojo" in SM.services_for(["studio"], prof())
    for mode in ("mcp_push", "manual"):
        assert "rojo" not in SM.services_for(["studio"], prof(mode))
        ok, missing = SM.evaluate(["studio"], {"rojo": False}, prof(mode))
        assert ok and "rojo" not in missing
    ok, missing = SM.evaluate(["studio"], {"rojo": False}, prof())
    assert not ok and "rojo" in missing


def _au(mode=None, **cfg):
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    a = AnimalUprisingAdapter.__new__(AnimalUprisingAdapter)
    a.p = SimpleNamespace(workspace="C:/w",
                          raw={"animaluprising": {"studio_sync": mode} if mode else {}})
    a.cfg = dict(cfg)
    a.studio_probe = None
    return a


def test_infra_checks_follow_the_mode_and_an_explicit_list_wins(monkeypatch):
    import urllib.request as UR
    monkeypatch.setattr(UR, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    assert [r["name"] for r in _au().infra_checks()] == ["rojo"]
    assert _au("mcp_push").infra_checks() == [] and _au("manual").infra_checks() == []
    assert [r["name"] for r in _au("mcp_push", infra_checks=["rojo"]).infra_checks()] == ["rojo"]


def test_profile_drift_wants_a_rojo_probe_only_in_rojo_mode(tmp_path):
    from foundry_coordinator import profile_drift
    eps = {"preflight_endpoints": ["rojo=http://127.0.0.1:34872/api/rojo"]}

    def row(raw):
        P = SimpleNamespace(profile=SimpleNamespace(raw=raw, workspace=str(tmp_path)),
                            adapter=SimpleNamespace(infra_checks=lambda: []))
        return {n: st for st, n, _ in profile_drift.checks(P)}["drift: preflight rojo"]
    assert row({"automation": {"preflight_endpoints": []}}) == "WARN"
    assert row({"automation": eps}) == "PASS"
    assert row({"automation": eps, "animaluprising": {"studio_sync": "mcp_push"}}) == "WARN"
    assert row({"automation": {"preflight_endpoints": []},
                "animaluprising": {"studio_sync": "manual"}}) == "PASS"


SCRIPT_TOOL = "robloxstudio-mcp_set_script_source"
LINE_TOOL = "robloxstudio-mcp_edit_script_lines"
RULES = {"implementer": {"permissions": {"studio_read": "allow", "studio_write": "allow"}},
         "lead": {"permissions": {"studio_read": "allow", "studio_write": "allow"}},
         "reviewer": {}}


def test_script_write_is_lifted_only_for_the_implementer_in_manual_mode():
    from foundry_coordinator.lead import kilo_decision
    for mode in ("", "rojo", "mcp_push"):
        rules = RR.session_rules("implementer", RULES["implementer"], "C:/w", studio_sync=mode)
        assert kilo_decision(rules, SCRIPT_TOOL, "*") == "deny", mode
    rules = RR.session_rules("implementer", RULES["implementer"], "C:/w", studio_sync="manual")
    assert kilo_decision(rules, SCRIPT_TOOL, "*") == "allow"
    assert kilo_decision(rules, LINE_TOOL, "*") == "allow"
    # the rest of the never-list stays denied in manual mode too
    for tool in ("robloxstudio-mcp_upload_asset", "Roblox_Studio_open_cloud_invoke",
                 "robloxstudio-mcp_import_rbxm", "robloxstudio-mcp_insert_asset"):
        assert kilo_decision(rules, tool, "*") == "deny", tool
    for role in ("reviewer", "lead", "deep_reviewer"):
        r = RR.session_rules(role, RULES.get(role), "C:/w", studio_sync="manual")
        assert kilo_decision(r, SCRIPT_TOOL, "*") == "deny", role
    # a role whose studio_write is deny gets deny even when lifted
    r = RR.session_rules("implementer", {"permissions": {"studio_write": "deny"}}, "C:/w",
                         studio_sync="manual")
    assert kilo_decision(r, SCRIPT_TOOL, "*") == "deny"
    # floor rules (no role rules deployed) only drop the deny, never add an allow
    fl = RR.floor_rules("implementer", "C:/w", studio_sync="manual")
    assert kilo_decision(fl, SCRIPT_TOOL, "*") is None
    assert kilo_decision(RR.floor_rules("implementer", "C:/w"), SCRIPT_TOOL, "*") == "deny"
    assert RR.STUDIO_NEVER == RR.STUDIO_NEVER_ALWAYS[:3] + RR.STUDIO_SCRIPT_WRITE + \
        RR.STUDIO_NEVER_ALWAYS[3:]
    assert len(RR.hard_denies("implementer", "manual")) == \
        len(RR.HARD_DENIES) - len(RR.STUDIO_SCRIPT_WRITE)


def test_the_au_adapter_passes_the_mode_into_session_rules(tmp_path):
    from foundry_coordinator.adapters.base import TaskSpec
    from foundry_coordinator.lead import kilo_decision
    from foundry_coordinator.profile import Profile
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter

    def adapter(mode):
        raw = {"role_rules": RULES, **({"animaluprising": {"studio_sync": mode}} if mode else {})}
        p = Profile(id="animaluprising", name="AU", version="1", path="x.toml", hash="h",
                    workspace=str(tmp_path), allowed_dirs=["src"], branch="master",
                    remote="origin", raw=raw, client={},
                    roles={"implementer": "Foundry-Kilo-Implementer"})
        return AnimalUprisingAdapter(p, str(tmp_path / "state"))
    spec = TaskSpec(project_id="animaluprising", task_id="UI-1", title="t", spec="plan",
                    scope=["src/client/Hud.lua"], data={"tier": "A"})
    assert kilo_decision(adapter(None).session_permissions(spec, "implement"),
                         SCRIPT_TOOL, "*") == "deny"
    assert kilo_decision(adapter("mcp_push").session_permissions(spec, "implement"),
                         SCRIPT_TOOL, "*") == "deny"
    assert kilo_decision(adapter("manual").session_permissions(spec, "implement"),
                         SCRIPT_TOOL, "*") == "allow"
    assert kilo_decision(adapter("manual").session_permissions(spec, "lead"),
                         SCRIPT_TOOL, "*") == "deny"
    # prompts: nothing new in rojo mode, the copy rule in manual, commit-first in mcp_push
    assert adapter(None)._studio_sync_notice() == ""
    man = adapter("manual")._studio_sync_notice()
    assert "copy the committed file content at HEAD into the mapped DataModel path from " \
           "default.project.json; never edit in Studio first; then ask for STUDIO_GATE; the " \
           "pre-play check proves the copy" in man
    assert "expected_revision" in man and "operation_id" in man
    assert "uncommitted edits never reach Studio" in adapter("mcp_push")._studio_sync_notice()


def test_fast_lane_runner_gets_the_mode_and_rojo_is_unchanged():
    from foundry_coordinator.fast_lane import FastLane

    def P(mode):
        return SimpleNamespace(profile=SimpleNamespace(
            fast_lane={"gate_module": "foundry_coordinator.projects.animaluprising.studio_gate"},
            workspace="C:/w", raw={"animaluprising": {"studio_sync": mode}} if mode else {}))
    base = FastLane._runner(None, P(None), "r1")
    assert "--sync" not in base and base[-2:] == ["--run-id", "r1"]
    assert FastLane._runner(None, P("mcp_push"), "r1")[-2:] == ["--sync", "mcp_push"]
    assert FastLane._runner(None, P("manual"), "r1")[-2:] == ["--sync", "manual"]
    cmd = FastLane._command(SimpleNamespace(_runner=lambda P_, r: FastLane._runner(None, P_, r),
                                            _files_arg=lambda files, r: ",".join(files)),
                            P("mcp_push"), "UI-1", ["a.lua"], "r1")
    assert cmd.index("--sync") < cmd.index("sprint")             # a top-level runner flag


def test_studio_calls_command_adds_the_mode_except_on_a_slot():
    from foundry_coordinator import studio_calls as SC
    cls = next(v for v in vars(SC).values() if isinstance(v, type) and hasattr(v, "_command")
               and hasattr(v, "_pipeline_args"))

    def P(mode):
        return SimpleNamespace(profile=SimpleNamespace(
            workspace="C:/w", raw={"animaluprising": {"studio_sync": mode}} if mode else {}))
    fake = SimpleNamespace(_slot=lambda P_: None, _pipeline_args=lambda *a: ["pipeline", "x"],
                           _bots_args=lambda *a: ["bots", "y"])
    fake._wrapped = lambda *a: cls._wrapped(fake, *a)
    assert "--sync" not in cls._command(fake, P(None), "T1", {}, [], "r", "A")
    assert cls._command(fake, P("mcp_push"), "T1", {}, [], "r", "A")[-2:] == ["--sync", "mcp_push"]
    assert cls._command(fake, P("manual"), "T1", {"kind": "bots"}, [], "r", "A")[-2:] == \
        ["--sync", "manual"]
    ap = SC._pipeline_parser()
    base = ["pipeline", "--repo", "C:/w", "--sprint", "T1", "--run-id", "r"]
    assert ap.parse_args(base + ["--sync", "mcp_push"]).sync == "mcp_push"
    assert ap.parse_args(base).sync == "rojo"


def test_merge_mount_change_retry_pushes_instead_of_restarting_rojo(env, monkeypatch):
    from foundry_coordinator import client_api
    from tests.coordinator.test_tracks_studio_batch import SPRINTS, events, track
    calls = []
    monkeypatch.setattr(client_api, "restart_component", lambda n: calls.append(("restart", n)) or "")
    monkeypatch.setattr(client_api, "studio_reopen",
                        lambda task, **k: calls.append(("reopen", task)) or {"job": "sr-1"})
    c, P, clock, root, pf = env([{"result": "PASS"}])
    c.tracks.create(P, "blender", SPRINTS)
    why = ("merge Studio batch: B1 tooling error: PRE-PLAY verify: UNRESOLVED "
           "tests/X_check.lua live=missing")
    P.profile.raw["animaluprising"] = {"studio_sync": "mcp_push"}
    c.tracks.merger._tooling_fault(P, track(c), why)
    assert calls == []
    evs = [e["detail"] for e in events(c, "track_gate_retry")]
    evs = [json.loads(e) if isinstance(e, str) else e for e in evs]
    assert len(evs) == 1 and evs[0]["studio_sync"].startswith("repush:")
    assert evs[0]["in_s"] < 120 and evs[0]["studio_reload"] == ""
    P.profile.raw["animaluprising"] = {"studio_sync": "manual"}
    c.tracks.merger._tooling_fault(P, track(c), why)
    assert calls == []
    evs = [e["detail"] for e in events(c, "track_gate_retry")]
    evs = [json.loads(e) if isinstance(e, str) else e for e in evs]
    assert len(evs) == 2 and any("studio_sync = manual" in e["studio_sync"] for e in evs)


class _Store:
    def __init__(self):
        self.ev = []

    def event(self, pid, tid, kind, detail=None):
        self.ev.append((kind, detail))

    def locks(self):
        return []


def test_autoheal_repushes_or_recopies_instead_of_restarting_rojo(tmp_path, monkeypatch):
    from foundry_coordinator import autoheal, client_api
    asked = []
    monkeypatch.setattr(client_api, "restart_component",
                        lambda name, **k: asked.append(("restart", name)) or "")
    monkeypatch.setattr(client_api, "component_serving", lambda name, api=None: "port 34872")
    monkeypatch.setattr(client_api, "studio_settings", lambda api=None: {"auto_reopen": True})
    monkeypatch.setattr(client_api, "studio_reopen",
                        lambda task, **k: asked.append(("reopen", task)) or {"job": "j1"})

    def setup(mode):
        c = SimpleNamespace(store=_Store())
        raw = {"animaluprising": {"studio_sync": mode}} if mode else {}
        P = SimpleNamespace(id="game", profile=SimpleNamespace(workspace=str(tmp_path), raw=raw),
                            adapter=SimpleNamespace(studio_busy=lambda tid: ""))
        return c, P
    t = {"task_id": "T1", "blocker": "PRE-PLAY verify: UNRESOLVED tests/X.lua live=missing"}
    c, P = setup("mcp_push")
    for sig in ("rojo_stale", "sync_stale", "rojo"):
        out = autoheal.repair(c, P, t, sig, "verify")
        assert [r["repair"] for r in out] == ["repush"] and asked == [], sig
    c, P = setup("manual")
    assert [r["repair"] for r in autoheal.repair(c, P, t, "rojo_stale", "restart")] == ["recopy"]
    assert asked == []
    # Studio itself gone: a reopen, still no Rojo restart
    c, P = setup("mcp_push")
    assert [r["repair"] for r in autoheal.repair(c, P, t, "studio", "restart")] == \
        ["reopen_studio"] and asked == [("reopen", "T1")]
    # rojo mode unchanged: Rojo restart + reopen for missing files
    asked.clear()
    c, P = setup(None)
    names = [r["repair"] for r in autoheal.repair(c, P, t, "rojo_stale", "verify")]
    assert "restart_rojo" in names and ("restart", "rojo") in asked
    # the stale texts of the non-Rojo modes have their own signature
    assert autoheal.infra_signature(
        "tooling: PRE-PLAY verify: ... host.live_hash ...; the Studio push is stale: "
        "studio_sync = mcp_push pushed, yet Studio is not HEAD") == "sync_stale"
    assert autoheal.infra_signature("Studio copy stale (studio_sync = manual: ...)") == \
        "sync_stale"
    assert autoheal.infra_signature("host.live_hash FAIL: Studio differs") == "rojo_stale"


def test_autoheal_in_manual_mode_restarts_the_implementer_not_a_lead_case(monkeypatch):
    from foundry_coordinator import autoheal
    cap = {}

    class Store:
        def task(self, pid, tid):
            return {"task_id": tid, "state": "verifying", "data": {}, "session_id": "s-1"}

        def release(self, pid, tid):
            pass

        def transition(self, pid, tid, to, ev, **kw):
            cap.update(kw)
            return {"task_id": tid, **kw}

        def event(self, *a, **k):
            pass
    monkeypatch.setattr(autoheal, "auto_get", lambda P, k: {"auto_heal_retries": 2,
                                                            "infra_backoff_seconds": 30}[k])
    monkeypatch.setattr(autoheal.S, "check", lambda *a, **k: None)
    monkeypatch.setattr(autoheal, "_studio_sync", lambda c, P: "manual")
    restarted = []
    c = SimpleNamespace(store=Store(), clock=lambda: 1000.0, log=lambda m: None,
                        playbook=None)
    P = SimpleNamespace(id="game", ws=SimpleNamespace(head=lambda: "a" * 40),
                        profile=SimpleNamespace(workspace="C:/w", raw={}))
    monkeypatch.setattr(autoheal, "repair", lambda *a: restarted.append(a[3:]) or [])
    refunded = []
    monkeypatch.setattr(autoheal, "_mark_infra_session", lambda *a: refunded.append(a))
    cls = next(iter(autoheal.VERIFY_CLASSES))
    autoheal.try_heal(c, P, {"task_id": "T1"}, autoheal.S.BLOCKED,
                      {"blocker": "tooling: the manual Studio copy is stale: studio_sync = "
                                  "manual, the implementer must copy HEAD into Studio again"},
                      cls, {})
    assert cap["data"]["auto_heal"]["signature"] == "sync_stale"
    assert cap["data"]["auto_heal"]["action"] == "restart"
    assert "restarting the session to copy HEAD into Studio again" in cap["blocker"]
    # a stale hand copy is the session's omission: the session counts (no infra refund)
    assert refunded == []
    # the same stop outside manual mode is still refunded as infrastructure
    monkeypatch.setattr(autoheal, "_studio_sync", lambda c, P: "rojo")
    autoheal.try_heal(c, P, {"task_id": "T2"}, autoheal.S.BLOCKED,
                      {"blocker": "Rojo / plugin sync is stale"}, "studio_calls_error", {})
    assert len(refunded) == 1


def test_client_doctor_warns_when_rojo_disagrees_with_a_project(tmp_path):
    from foundry_client import doctor as D
    profiles = tmp_path / "profiles"
    for pid, mode in (("au", "mcp_push"), ("au2", None), ("other", "manual")):
        d = profiles / pid
        d.mkdir(parents=True)
        mod = "foundry_coordinator.projects.animaluprising.adapter" if pid != "other" else "x.y"
        body = f'id = "{pid}"\n[adapter]\nmodule = "{mod}"\n'
        if mode:
            body += f'[animaluprising]\nstudio_sync = "{mode}"\n'
        (d / "project.toml").write_text(body, encoding="utf-8")
    state = tmp_path / "state"
    (state / "config").mkdir(parents=True)
    # the router's deployed revision wins over project.toml
    (state / "config" / "au2.json").write_text(json.dumps(
        {"doc": {"settings": {"animaluprising": {"studio_sync": "manual"}}}}), encoding="utf-8")
    cfg = {"workspace": {"profiles": str(profiles)}, "client": {"state_dir": str(state)}}
    assert D._project_sync_modes(cfg) == {"au": "mcp_push", "au2": "manual"}
    rows = {r["id"]: r for r in D._studio_sync_checks(cfg, {"rojo": {"enabled": True}})}
    assert rows["studio_sync_au"]["status"] == "warn" and "turn Rojo off" in \
        rows["studio_sync_au"]["detail"]
    assert all(r["status"] in ("ok", "warn", "info") for r in rows.values())
    (profiles / "au" / "project.toml").write_text(
        'id = "au"\n[adapter]\nmodule = "foundry_coordinator.projects.animaluprising.adapter"\n',
        encoding="utf-8")
    rows = {r["id"]: r for r in D._studio_sync_checks(cfg, {"rojo": {"enabled": False}})}
    assert rows["studio_sync_au"]["status"] == "warn" and "turn Rojo on" in \
        rows["studio_sync_au"]["detail"]
    assert rows["studio_sync_au2"]["status"] == "ok"
    assert D._studio_sync_checks({"workspace": {}}, {}) == []


# ---- review fixes (v0.181.299 review) ----------------------------------------------
def _profile_adapter(tmp_path, mode=None, rules=None):
    from foundry_coordinator.profile import Profile
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    raw = {"role_rules": rules or RULES,
           **({"animaluprising": {"studio_sync": mode}} if mode else {})}
    p = Profile(id="animaluprising", name="AU", version="1", path="x.toml", hash="h",
                workspace=str(tmp_path), allowed_dirs=["src"], branch="master",
                remote="origin", raw=raw, client={},
                roles={"implementer": "Foundry-Kilo-Implementer"})
    return AnimalUprisingAdapter(p, str(tmp_path / "state"))


def _spec():
    from foundry_coordinator.adapters.base import TaskSpec
    return TaskSpec(project_id="animaluprising", task_id="UI-1", title="t", spec="plan",
                    scope=["src/client/Hud.lua"], data={"tier": "A"})


def test_the_adapter_reads_the_mode_from_the_live_profile(tmp_path):
    from foundry_coordinator.lead import kilo_decision
    from foundry_coordinator.profile import Profile
    a = _profile_adapter(tmp_path)
    assert a.studio_sync == "rojo" and a.infra_checks_default() == ["rojo"]
    # a deploy changes the profile in place (config_pull: __dict__.update), never the adapter
    new = Profile(**{**a.p.__dict__, "raw": {**a.p.raw,
                                             "animaluprising": {"studio_sync": "manual"}}})
    a.p.__dict__.update(new.__dict__)
    assert a.studio_sync == "manual" and a.infra_checks_default() == []
    assert "STUDIO SYNC IS MANUAL" in a._studio_sync_notice()
    assert kilo_decision(a.session_permissions(_spec(), "implement"), SCRIPT_TOOL, "*") == "allow"
    a.p.raw["animaluprising"]["studio_sync"] = "mcp_push"           # edited in place too
    assert a.studio_sync == "mcp_push" and "COMMITTED CODE ONLY" in a._studio_sync_notice()


def test_an_owner_deny_beats_the_manual_lift():
    from foundry_coordinator.lead import kilo_decision
    rules = {"permissions": {"studio_read": "allow", "studio_write": "allow"},
             "deny_tools": [SCRIPT_TOOL],
             "extra": [{"permission": "*edit_script_lines", "action": "deny"}]}
    r = RR.session_rules("implementer", rules, "C:/w", studio_sync="manual")
    assert kilo_decision(r, SCRIPT_TOOL, "*") == "deny"                 # deny_tools wins
    assert kilo_decision(r, LINE_TOOL, "*") == "deny"                   # extra deny wins
    assert kilo_decision(r, "robloxstudio-mcp_insert_script_lines", "*") == "allow"
    # a kilo.jsonc (agent block) deny comes before session rules and still loses
    agent_block = [{"permission": "*set_script_source", "pattern": "*", "action": "deny"}]
    plain = RR.session_rules("implementer", RULES["implementer"], "C:/w", studio_sync="manual")
    assert kilo_decision(agent_block + plain, SCRIPT_TOOL, "*") == "allow"


def test_the_lift_is_only_for_the_main_workstation_implement_session(tmp_path, monkeypatch):
    from foundry_coordinator.lead import kilo_decision
    a = _profile_adapter(tmp_path, "manual")
    assert kilo_decision(a.session_permissions(_spec(), "implement"), SCRIPT_TOOL, "*") == "allow"
    for phase in ("closeout", "repair", "lead", "helper"):
        assert kilo_decision(a.session_permissions(_spec(), phase), SCRIPT_TOOL, "*") \
            in ("deny", None), phase
    assert a.studio_sync_for(_spec(), "closeout") == "rojo"
    # a track (its profile copies the main table) and a slot keep rojo for permissions
    t = _profile_adapter(tmp_path, "manual")
    t.p.__dict__["track"] = "assets-1"
    assert t.studio_sync_for(_spec(), "implement") == "rojo"
    assert kilo_decision(t.session_permissions(_spec(), "implement"), SCRIPT_TOOL, "*") == "deny"
    t.p.__dict__["slot"] = "slot-2"
    assert kilo_decision(t.session_permissions(_spec(), "implement"), SCRIPT_TOOL, "*") == "deny"
    m = _profile_adapter(tmp_path, "manual")
    m.p.raw["studio"] = {"main_slot": "slot-1"}                      # main sprint on a slot
    assert m.studio_sync_for(_spec(), "implement") == "rojo"
    assert kilo_decision(m.session_permissions(_spec(), "implement"), SCRIPT_TOOL, "*") == "deny"


def test_client_doctor_skips_an_empty_profiles_setting(tmp_path, monkeypatch):
    from foundry_client import doctor as D
    d = tmp_path / "au"
    d.mkdir()
    (d / "project.toml").write_text(
        'id = "au"\n[adapter]\nmodule = "foundry_coordinator.projects.animaluprising.adapter"'
        '\n[animaluprising]\nstudio_sync = "manual"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)                       # a project.toml under the cwd
    assert D._project_sync_modes({"workspace": {"profiles": ""}}) == {}
    assert D._studio_sync_checks({"workspace": {"profiles": ""}}, {"rojo": {"enabled": True}}) == []
    assert D._project_sync_modes({"workspace": {"profiles": str(tmp_path)}}) == {"au": "manual"}


# ---- a real gate entry point in mcp_push mode (calls pipeline) ---------------------------
def _calls_env(fakes, repo, monkeypatch, tmp_path):
    from tests.coordinator.test_studio_gate_calls import UI, host_half, rules
    monkeypatch.setenv("AU_LOCK_DIR", str(tmp_path / "locks"))
    (tmp_path / "locks").mkdir(exist_ok=True)
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "0")
    set_rules, _ = fakes
    set_rules(*rules(UI))
    host_half(repo, "C1")
    fake = FakeStudio()
    labels = []
    orig = G.Gate.edit

    def edit(self, code, label="edit", timeout=None):
        labels.append(label)
        if code.startswith("-- foundry-sync:"):            # the push goes to the fake Studio
            r = fake.execute_luau(code, "Edit", timeout or 120.0)
            self.raw(label, "", r["text"])
            return r["text"], r["is_error"]
        return orig(self, code, label, timeout)
    monkeypatch.setattr(G.Gate, "edit", edit)
    return fake, labels


def _run_calls_push(repo):
    out = []
    rc = G.main(["--repo", str(repo), "--sync", "mcp_push", "--timeout", "20", "--run-id",
                 "rid-C1", "calls", "--sprint", "C1", "--regression", "subset:ui"],
                out=out.append)
    return rc, out


def test_calls_mode_pushes_head_before_the_pre_play_verify(fakes, repo, monkeypatch, tmp_path):
    fake, labels = _calls_env(fakes, repo, monkeypatch, tmp_path)
    rc, out = _run_calls_push(repo)
    assert rc == 0, out
    assert out[-1].startswith("CALLS C1 PASS")
    first_sync = next(i for i, x in enumerate(labels) if x.startswith("sync scan"))
    assert "sync push 1-1 of 1" in labels
    assert first_sync < labels.index("verifyLive")              # push, then the proof
    assert fake.dm[("ReplicatedStorage", "TestLib", "StoryHarness")]["src"] == "return {}"
    text = (repo / "docs" / "progress" / "C1_studio_lines.txt").read_text(encoding="ascii")
    assert "NOTE STUDIO PUSH (studio_sync = mcp_push)" in text
    v = json.load(open(repo / ".plan" / "tmp" / "gate" / "C1" / "latest" / "calls.json",
                       encoding="utf-8"))
    assert any(c["id"] == "host.studio_push" and c["result"] == "PASS" for c in v["checks"])


def test_calls_mode_push_failure_is_an_error_and_never_verifies(fakes, repo, monkeypatch,
                                                                tmp_path):
    fake, labels = _calls_env(fakes, repo, monkeypatch, tmp_path)
    fake.fail_paths = {"tests/lib/StoryHarness.lua"}
    rc, out = _run_calls_push(repo)
    assert rc == 2, out
    assert any(o.startswith("ERROR: tooling: Studio push failed for 1 of 1") for o in out)
    assert out[-1].startswith("CALLS C1 ERROR")
    assert "verifyLive" not in labels
