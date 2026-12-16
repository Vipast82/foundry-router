"""v0.181.329: a Studio slot pushes too (Roblox game factory plan 11 R1).

A slot's mode follows the project's studio_sync: with mcp_push, slot-checkout stops the slot's
Rojo (and keeps it stopped), the gate in the slot pushes HEAD into the slot's Studio, and the
slot doctor checks a dry-run push. Each Studio has its own place, so hand-edit items and
discards carry the Studio they belong to; the coordinator copies its record into the slot
before the gate and takes back what the slot's push changed (new items with their branches,
checked here; discards used; items superseded). rojo and manual projects, AnimalUprising
among them, run exactly as before."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slots as SL
from foundry_coordinator import studio_edits as SE
from tests.coordinator.test_studio_import_v328 import keep_gate_profile  # noqa: F401
from tests.coordinator.test_studio_edits_v327 import (  # noqa: F401  (game is a fixture)
    RUNTIME, HashStudio, commit, game, git, hand_edit, sync)

ROOT = Path(__file__).resolve().parents[2]
SLOT_DIR = ROOT / "contrib" / "studio-slot"
LOCAL = {"container": "studio-slot-1", "repo": "/home/studio/work/crash", "foundry": "/opt/foundry",
         "id": "slot-1"}


def _bash():
    for b in (r"C:\Program Files\Git\bin\bash.exe", "bash"):     # Git Bash before WSL's
        try:
            subprocess.run([b, "-c", "true"], capture_output=True, timeout=30, check=True)
            return b
        except (OSError, subprocess.SubprocessError):
            continue
    pytest.skip("no bash")


# ---- the command the coordinator builds ------------------------------------------------
def test_the_slot_command_asks_for_the_push_only_for_mcp_push_container_slots():
    args = ["pipeline", "--repo", "C:/w", "--sprint", "T1"]
    plain = SL.wrap_pipeline(LOCAL, args, "C:/w", "T1", "abc")
    assert "--sync" not in plain and "--studio-id" not in plain
    push = SL.wrap_pipeline(LOCAL, args, "C:/w", "T1", "abc", sync="mcp_push")
    i = push.index("--")
    assert push[i - 4:i] == ["--sync", "mcp_push", "--studio-id", "slot-1"]
    assert push[i + 1:] == args                         # the pipeline's own argv is unchanged
    # v0.181.345 (D49 W2): a Windows slot pushes too (it kept its Rojo before);
    # v0.181.337: a lane's worktree on the slot pushes too
    assert "--sync" in SL.wrap_pipeline({**LOCAL, "os": "windows"}, args, "C:/w", "T1",
                                        "abc", sync="mcp_push")
    assert "--sync" in SL.wrap_pipeline(LOCAL, args, "C:/w", "T1", "abc", sync="mcp_push",
                                        lane_worktree="/srv/lanes/a")
    seen = {}                                           # the run parser takes the new flags
    real = SL.run
    try:
        SL.run = lambda ns: seen.setdefault("a", ns) and 0
        SL.main(push[push.index("run"):])
    finally:
        SL.run = real
    assert seen["a"].sync == "mcp_push" and seen["a"].studio_id == "slot-1"


def test_studio_calls_passes_the_project_mode_to_a_slot():
    from foundry_coordinator import studio_calls as SC
    cls = next(v for v in vars(SC).values() if isinstance(v, type) and hasattr(v, "_command")
               and hasattr(v, "_pipeline_args"))

    def P(mode):
        return SimpleNamespace(id="crash", ws=SimpleNamespace(head=lambda: "abc"),
                               profile=SimpleNamespace(
                                   workspace="C:/w", studio_calls={},
                                   raw={"animaluprising": {"studio_sync": mode}} if mode else {}))
    fake = SimpleNamespace(_slot=lambda P_: dict(LOCAL),
                           _pipeline_args=lambda *a: ["pipeline", "--repo", "C:/w"],
                           _bots_args=lambda *a: ["bots"])
    for mode, want in ((None, False), ("rojo", False), ("manual", False), ("mcp_push", True)):
        cmd = cls._command(fake, P(mode), "T1", {}, [], "r", "A", head="abc")
        assert ("--sync" in cmd[:cmd.index("--")]) is want, mode
        assert cmd[cmd.index("--") + 1:] == ["pipeline", "--repo", "C:/w"]


# ---- the slot's gate run ---------------------------------------------------------------
class _Slot:
    """The slot side of _run_gate: slot-checkout's answer, the record copy, the pipeline."""

    def __init__(self, monkeypatch, checkout: bytes):
        self.calls, self.spawned, self.put, self.back = [], [], [], []
        monkeypatch.setattr(SL, "_docker", self.docker)
        monkeypatch.setattr(SL, "copy_back", lambda *a, **k: [])
        monkeypatch.setattr(SL, "put_record", lambda c, repo, wt, sid="", head="":
                            self.put.append((repo, wt, sid)) or ({"items": [], "discard": []}, ""))
        monkeypatch.setattr(SL, "take_back", lambda *a, **k: self.back.append(a)
                            or {"added": [], "refused": [], "used": 0, "superseded": 0})
        self.real_popen = subprocess.Popen
        monkeypatch.setattr(SL.subprocess, "Popen", self.popen)
        self.checkout = checkout

    def docker(self, c, script, timeout=None, stdout=None):
        self.calls.append(script)
        return subprocess.CompletedProcess([], 0, self.checkout)

    def popen(self, argv, **kw):
        if argv and argv[0] == "git":          # the coordinator's own git (the sent note)
            return self.real_popen(argv, **kw)
        self.spawned.append(argv[-1])
        return SimpleNamespace(wait=lambda: 0)


def _a(**kw):
    return SimpleNamespace(container="c", slot_repo="/home/studio/work/crash", head="abc123",
                           task="T1", checkout_timeout=60, pipeline=["pipeline", "--repo", "C:/w"],
                           foundry="/opt/foundry", path_prefix="", worktree="C:/w", **kw)


def test_a_pushing_slot_gate_copies_the_record_in_and_takes_it_back(monkeypatch):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK (sync mcp_push)\n")
    assert SL._run_gate(_a(sync="mcp_push", studio_id="slot-1"),
                        {"host": "", "container": "c"}) == 0
    assert s.calls[0] == "slot-checkout abc123 --sync mcp_push"
    assert s.put == [("/home/studio/work/crash", "C:/w", "slot-1")]
    assert "FOUNDRY_STUDIO_ID=slot-1" in s.spawned[0]
    assert s.spawned[0].rstrip().endswith("--sync mcp_push")
    assert len(s.back) == 1 and s.back[0][3] == "slot-1" and s.back[0][5] == "abc123"


def test_an_older_slot_image_serves_rojo_and_the_gate_uses_it(monkeypatch, capsys):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK\n")       # no "(sync mcp_push)"
    assert SL._run_gate(_a(sync="mcp_push", studio_id="slot-1"),
                        {"host": "", "container": "c"}) == 0
    assert s.put == [] and s.back == []
    assert "--sync" not in s.spawned[0] and "FOUNDRY_STUDIO_ID" not in s.spawned[0]
    assert "older than v0.181.329 and serves Rojo" in capsys.readouterr().out


def test_a_rojo_slot_gate_is_unchanged(monkeypatch):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK\n")
    SL._run_gate(_a(), {"host": "", "container": "c"})
    assert s.calls[0] == "slot-checkout abc123" and s.put == [] and s.back == []
    assert "--sync" not in s.spawned[0]


def test_a_slot_with_no_usable_id_keeps_rojo(monkeypatch, capsys):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK (sync mcp_push)\n")
    SL._run_gate(_a(sync="mcp_push", studio_id="//"), {"host": "", "container": "c"})
    assert s.calls[0] == "slot-checkout abc123"         # never asked to stop Rojo
    assert s.put == [] and "--sync" not in s.spawned[0]
    assert "no usable id" in capsys.readouterr().out


def test_a_record_that_cannot_reach_the_slot_stops_the_gate(monkeypatch, capsys):
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK (sync mcp_push)\n")
    monkeypatch.setattr(SL, "put_record", lambda *a: (None, "the record could not be copied"))
    assert SL._run_gate(_a(sync="mcp_push", studio_id="slot-1"),
                        {"host": "", "container": "c"}) == 3
    assert s.spawned == [] and "SLOT FAIL: the record could not be copied" in capsys.readouterr().out


# ---- one record, several Studios -------------------------------------------------------
def test_items_and_discards_belong_to_their_studio(game, monkeypatch):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('by hand in the slot')\n")
    monkeypatch.setenv("FOUNDRY_STUDIO_ID", "slot-1")
    res = sync(game, fake)
    assert res["hand_edits"] == ["src/server/Runtime.server.lua"]
    it = SE.open_items(SE.load(str(game)))[0]
    assert it["studio"] == "slot-1"
    # the workstation's Studio (no id) neither dedups against it nor supersedes it
    monkeypatch.delenv("FOUNDRY_STUDIO_ID")
    SE.reconcile(str(game), {"src/server/Runtime.server.lua": "00000000"})
    assert SE.load(str(game))["items"][0]["state"] == "open"
    assert SE.held(SE.load(str(game))) == set()
    assert SE.held(SE.load(str(game)), "slot-1") == {
        ("src/server/Runtime.server.lua", it["scripts"][0]["hash"])}
    # a discard answered for the slot's item is the slot's to use, never the workstation's
    c = SimpleNamespace(store=None)
    P = SimpleNamespace(id="g", profile=SimpleNamespace(
        workspace=str(game), raw={"animaluprising": {"studio_sync": "mcp_push"}}))
    assert "discarded" in SE.answer(c, P, it["id"], "discard",
                                    confirm=["src/server/Runtime.server.lua"])
    d = SE.load(str(game))
    assert d["discard"][0]["studio"] == "slot-1"
    assert SE.discards(d) == set() and len(SE.discards(d, "slot-1")) == 1
    st = SE.status({"g": P})
    assert st == {}                                     # answered: nothing open
    # the heartbeat names the Studio of an open item
    SE.update(str(game), lambda r: r["items"][0].update(state="open"))
    assert SE.status({"g": P})["g"]["items"][0]["studio"] == "slot-1"


# ---- the hand-back -------------------------------------------------------------------
def _clone(src: Path, dst: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(src), str(dst)], check=True, capture_output=True)
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        subprocess.run(["git", "-C", str(dst), "config", k, v], check=True)
    return dst


def _local_slot(monkeypatch):
    """_docker runs the script with this machine's bash (the slot is a folder here)."""
    b = _bash()

    def docker(slot, script, timeout=None, stdout=None):
        return subprocess.run([b, "-c", script], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    monkeypatch.setattr(SL, "_docker", docker)
    monkeypatch.setattr(SL, "exec_argv", lambda slot, args, interactive=False: [b] + list(args[1:]))


def _posix(p: Path) -> str:
    return str(p).replace("\\", "/")


def test_the_slot_hands_back_new_items_with_checked_branches(game, tmp_path, monkeypatch):
    _local_slot(monkeypatch)
    slot = _clone(game, tmp_path / "slotco")
    head = git(slot, "rev-parse", "HEAD")
    SE.update(str(game), lambda d: d.update(items=[
        {"id": "11111111", "branch": "studio-edits/2026-12-01-11111111", "state": "open",
         "actor": "victor", "scripts": [{"path": "x.lua", "hash": "22222222", "names": ["X"]}]}]))
    sent, why = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1")
    assert why == "" and [i["id"] for i in sent["items"]] == ["11111111"]   # the whole record
    # the slot gets only its own Studio's part: no other Studio's item, no names
    assert json.loads((slot / ".git" / "foundry" / "studio-edits.json").read_text("utf-8")) == \
        {"items": [], "discard": []}
    # the slot's push exports a hand edit in the slot's checkout
    monkeypatch.setenv("FOUNDRY_STUDIO_ID", "slot-1")
    made = SE.export(str(slot), [{"path": "src/server/Runtime.server.lua", "names": list(RUNTIME),
                                  "hash": "0badf00d", "tag": head,
                                  "source": "print('slot hand edit')\n"}], head)
    monkeypatch.delenv("FOUNDRY_STUDIO_ID")
    r = SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1", sent, head)
    assert [i["id"] for i in r["added"]] == [made[0]["id"]] and r["refused"] == []
    d = SE.load(str(game))
    assert d["items"][1]["studio"] == "slot-1" and d["items"][1]["state"] == "open"
    br = d["items"][1]["branch"]
    assert git(game, "for-each-ref", "refs/foundry/incoming") == ""      # quarantine emptied
    assert git(game, "show", f"{br}:src/server/Runtime.server.lua") == "print('slot hand edit')"
    # handed back once: the next run's copy holds it, so nothing is added twice
    sent2, _ = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1")
    copy = json.loads((slot / ".git" / "foundry" / "studio-edits.json").read_text("utf-8"))
    assert [i["id"] for i in copy["items"]] == [made[0]["id"]] and "actor" not in copy["items"][0]
    assert SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1", sent2,
                        head)["added"] == []


def test_a_branch_that_changes_other_files_is_refused_and_deleted(game, tmp_path, monkeypatch):
    _local_slot(monkeypatch)
    slot = _clone(game, tmp_path / "slotco")
    head = git(slot, "rev-parse", "HEAD")
    sent, _ = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1")
    monkeypatch.setenv("FOUNDRY_STUDIO_ID", "slot-1")
    made = SE.export(str(slot), [{"path": "src/server/Runtime.server.lua", "names": list(RUNTIME),
                                  "hash": "0badf00d", "tag": head, "source": "x = 1\n"}], head)
    monkeypatch.delenv("FOUNDRY_STUDIO_ID")
    # the slot rewrites its branch to also change another file
    br = made[0]["branch"]
    write_extra = slot / "extra.txt"
    write_extra.write_text("not a hand edit\n", encoding="utf-8")
    git(slot, "checkout", "-q", br)
    git(slot, "add", "extra.txt")
    git(slot, "commit", "-q", "--amend", "-m", "forged")
    r = SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1", sent, head)
    assert r["added"] == [] and r["refused"] and "does not name" in r["refused"][0][1]
    assert git(game, "branch", "--list", br) == ""          # never left behind
    assert SE.load(str(game))["items"] == []


def _forge(slot, head, path, names, mode="100644", content=b"forged\n"):
    """A slot-made item and branch that names `path` itself (the slot writes both)."""
    blob = subprocess.run(["git", "-C", str(slot), "hash-object", "-w", "--stdin"], input=content,
                          capture_output=True, check=True).stdout.decode().strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(slot / ".git" / "forge-index")}
    subprocess.run(["git", "-C", str(slot), "read-tree", head], env=env, check=True)
    subprocess.run(["git", "-C", str(slot), "update-index", "--add", "--cacheinfo",
                    f"{mode},{blob},{path}"], env=env, check=True)
    tree = subprocess.run(["git", "-C", str(slot), "write-tree"], env=env, capture_output=True,
                          check=True).stdout.decode().strip()
    c = subprocess.run(["git", "-C", str(slot), "commit-tree", tree, "-p", head, "-m", "x"],
                       capture_output=True, check=True).stdout.decode().strip()
    iid = os.urandom(4).hex()
    br = f"studio-edits/2026-12-15-{iid}"
    subprocess.run(["git", "-C", str(slot), "update-ref", f"refs/heads/{br}", c], check=True)
    return {"id": iid, "branch": br, "base": head, "head": head, "state": "open",
            "studio": "slot-1", "created": float("nan"),
            "scripts": [{"path": path, "names": names, "hash": "0badf00d"}]}


@pytest.mark.parametrize("path, names, mode, why", [
    ("tools/hooks/precommit_check.py", ["X"], "100644", "not a script the push maps there"),
    ("default.project.json", ["X"], "100644", "not a script the push maps there"),
    ("src/server/Runtime.server.lua", ["Workspace", "Other"], "100644",
     "not a script the push maps there"),                      # mapped, but not to those names
    ("src/server/Runtime.server.lua", list(RUNTIME), "120000", "in a way a hand edit never does"),
])
def test_a_slot_cannot_land_files_the_push_does_not_map(game, tmp_path, monkeypatch, path, names,
                                                        mode, why):
    _local_slot(monkeypatch)
    slot = _clone(game, tmp_path / "slotco")
    head = git(slot, "rev-parse", "HEAD")
    sent, _ = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1")
    item = _forge(slot, head, path, names, mode)
    rec = slot / ".git" / "foundry" / "studio-edits.json"
    rec.write_text(json.dumps({"items": [item], "discard": []}), encoding="utf-8")   # has NaN
    r = SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1", sent, head)
    assert r["added"] == [] and why in r["refused"][0][1], r
    assert git(game, "branch", "--list", item["branch"]) == ""
    assert git(game, "for-each-ref", "refs/foundry/incoming") == ""


def test_items_from_an_older_slot_foundry_are_listed_as_refused(game):
    head = git(game, "rev-parse", "HEAD")
    got = {"items": [{"id": "abcdef12", "branch": "studio-edits/2026-12-15-abcdef12",
                      "state": "open", "head": head, "base": head,
                      "scripts": [{"path": "a.lua", "hash": "11111111", "names": ["A"]}]}],
           "discard": []}
    r = SE.hand_back(str(game), "slot-1", {"items": [], "discard": []}, got, head,
                     fetch=lambda it, into: False)
    assert r["refused"] and "older than v0.181.329" in r["refused"][0][1]


def test_a_slot_adds_no_more_than_its_share_of_open_items(game):
    head = git(game, "rev-parse", "HEAD")
    mine = [{"id": f"{n:08x}", "branch": f"studio-edits/2026-12-15-{n:08x}", "state": "open",
             "studio": "slot-1", "scripts": []} for n in range(SE.MAX_OPEN_PER_STUDIO)]
    new = {"id": "fedcba98", "branch": "studio-edits/2026-12-15-fedcba98", "state": "open",
           "studio": "slot-1", "base": head, "head": head,
           "scripts": [{"path": "a.lua", "hash": "11111111", "names": ["A"]}]}
    called = []
    r = SE.hand_back(str(game), "slot-1", {"items": mine, "discard": []},
                     {"items": mine + [new], "discard": []}, head,
                     fetch=lambda it, into: called.append(it) or False)
    # v0.181.337: kept back for the next gate (not refused), never fetched now
    assert called == [] and r["refused"] == [] and r["deferred"] == ["fedcba98"]


def test_a_slot_keeps_hand_edits_of_imported_scripts_as_its_own(game, tmp_path, monkeypatch):
    # a slot's place may be shared with the owner's (Team Create): keep and ask, never overwrite
    from tests.coordinator.test_studio_edits_v327 import _land
    from tests.coordinator.test_studio_import_v328 import MAIN, place, run
    fake = place()
    assert run(game, fake, tmp_path)[0] == 0
    _land(game, "branch", SE.open_items(SE.load(str(game)))[0]["branch"])
    fake.dm[MAIN]["src"] = "print('changed in Studio')\n"           # untagged, not as imported
    monkeypatch.setenv("FOUNDRY_STUDIO_ID", "slot-1")
    res = sync(game, fake)
    assert res["hand_edits"] and fake.dm[MAIN]["src"] == "print('changed in Studio')\n"
    it = [i for i in SE.open_items(SE.load(str(game))) if i.get("kind") != "import"][0]
    assert it["studio"] == "slot-1"


def test_a_slot_record_that_breaks_mid_way_leaves_no_branch(game, tmp_path, monkeypatch):
    _local_slot(monkeypatch)
    slot = _clone(game, tmp_path / "slotco")
    head = git(slot, "rev-parse", "HEAD")
    sent, _ = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1")
    item = _forge(slot, head, "src/server/Runtime.server.lua", list(RUNTIME))
    item["created"] = 1.8e9
    rec = slot / ".git" / "foundry" / "studio-edits.json"
    rec.write_text(json.dumps({"items": [item], "discard": [{"names": 5, "studio": "slot-1"}]}),
                   encoding="utf-8")
    r = SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1", sent, head)
    assert [i["id"] for i in r["added"]] == [item["id"]]           # a bad discard is skipped
    monkeypatch.setattr(SE, "update", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    item2 = _forge(slot, head, "src/server/Runtime.server.lua", list(RUNTIME))
    item2["created"] = 1.8e9
    rec.write_text(json.dumps({"items": [item2], "discard": []}), encoding="utf-8")
    with pytest.raises(OSError):
        SL.take_back({"container": "x"}, _posix(slot), str(game), "slot-1",
                     SE.load(str(game)), head)
    assert git(game, "branch", "--list", item2["branch"]) == ""    # the failed write took it back
    assert git(game, "for-each-ref", "refs/foundry/incoming") == ""


def test_the_hand_back_map_never_reads_wally_folders(game):
    from foundry_coordinator.projects.roblox import studio_gate as SG
    head = git(game, "rev-parse", "HEAD")
    m = SG.script_map(str(game), head)
    assert "src/server/Runtime.server.lua" in m
    assert not any(p.split("/", 1)[0] in SG.WALLY_DIRS for p in m)


def test_hand_back_takes_used_discards_and_superseded_items_of_its_studio_only(game):
    head = git(game, "rev-parse", "HEAD")
    rec = {"items": [
        {"id": "aaaaaaaa", "branch": "studio-edits/2026-12-15-aaaaaaaa", "state": "open",
         "studio": "slot-1", "scripts": [{"path": "a.lua", "hash": "11111111", "names": ["A"]}]},
        {"id": "bbbbbbbb", "branch": "studio-edits/2026-12-15-bbbbbbbb", "state": "open",
         "scripts": [{"path": "b.lua", "hash": "22222222", "names": ["B"]}]},
        {"id": "cccccccc", "branch": "studio-edits/2026-12-15-cccccccc", "state": "open",
         "studio": "slot-1", "scripts": [{"path": "c.lua", "hash": "33333333", "names": ["C"]}]}],
        "discard": [{"names": ["D"], "hash": "44444444", "studio": "slot-1"},
                    {"names": ["D"], "hash": "44444444"}]}
    SE.update(str(game), lambda d: d.update(rec))
    sent = json.loads(json.dumps(SE.load(str(game))))
    got = json.loads(json.dumps(sent))
    got["discard"] = []                          # the slot used its discard (and saw no other)
    for i in got["items"]:
        i["state"] = "superseded"                # it marks all three, even the main Studio's
    # meanwhile the owner answered item cccccccc here
    SE.update(str(game), lambda d: d["items"][2].update(state="queued"))
    r = SE.hand_back(str(game), "slot-1", sent, got, head, fetch=lambda it, into: False)
    assert r["used"] == 1 and r["superseded"] == 1
    d = SE.load(str(game))
    assert [i["state"] for i in d["items"]] == ["superseded", "open", "queued"]
    assert d["discard"] == [{"names": ["D"], "hash": "44444444"}]


@pytest.mark.parametrize("bad", [
    {"id": "zz", "branch": "studio-edits/2026-12-15-zz"},
    {"branch": "main"},
    {"branch": "studio-edits/2026-12-15-deadbeef"},                    # id mismatch
    {"kind": "import"},
    {"studio": "slot-2"},
    {"scripts": [{"path": "../x.lua", "hash": "11111111", "names": ["X"]}]},
    {"scripts": [{"path": "C:/x.lua", "hash": "11111111", "names": ["X"]}]},
    {"scripts": [{"path": "a.lua", "hash": "nothex!!", "names": ["X"]}]},
    {"scripts": []},
    {"head": "abc"},
])
def test_clean_item_takes_only_checked_fields(bad):
    good = {"id": "aaaaaaaa", "branch": "studio-edits/2026-12-15-aaaaaaaa", "state": "open",
            "studio": "slot-1", "base": "", "head": "a" * 40, "created": float("nan"),
            "scripts": [{"path": "src/a.lua", "hash": "11111111", "names": ["A"], "x": 1}],
            "extra": "dropped"}
    it = SE.clean_item(good, "slot-1")
    assert it is not None and "extra" not in it and "x" not in it["scripts"][0]
    import math
    assert math.isfinite(it["created"])                  # NaN never reaches the heartbeat
    assert SE.clean_item({**good, **bad}, "slot-1") is None


# ---- the slot pool's reseed --------------------------------------------------------------
def test_the_reseed_asks_the_slot_to_push_and_the_doctor_to_check_it(monkeypatch):
    from foundry_coordinator import slotkeep as SK
    seen = []

    def run(argv, timeout=None):
        s = " ".join(argv)
        seen.append(s)
        if "slot-checkout" in s:
            return 0, "SLOT-CHECKOUT abc OK (sync mcp_push)"
        return 0, "ok container\nok sync: Rojo stopped"
    monkeypatch.setattr(SK, "_run", run)
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    monkeypatch.setattr(SK, "keep_fresh", lambda *a, **k: {"ok": True})
    box = {"sync": "mcp_push"}
    SP._reseed_work({"id": "slot-1", "container": "c", "host": "studio@h"}, "crash", "C:/w",
                    "main", box)
    assert box.get("ok") is True, box
    assert any("slot-checkout slot/_keep --expect-project crash --sync mcp_push" in s
               for s in seen)
    assert any("doctor" in s and "--sync mcp_push" in s for s in seen)
    # an older image (no "(sync mcp_push)") gets the doctor without the push check
    seen.clear()
    monkeypatch.setattr(SK, "_run", lambda argv, timeout=None: seen.append(" ".join(argv)) or (
        (0, "SLOT-CHECKOUT abc OK") if "slot-checkout" in " ".join(argv) else (0, "ok x")))
    box = {"sync": "mcp_push"}
    SP._reseed_work({"id": "slot-1", "container": "c", "host": "studio@h"}, "crash", "C:/w",
                    "main", box)
    assert box.get("ok") is True and not any("doctor" in s and "--sync" in s for s in seen)


def test_the_slot_pool_reads_the_project_mode():
    src = Path(SP.__file__).read_text(encoding="utf-8")     # the file, not inspect (mid-run safe)
    assert 'if mode_of(P.profile) == "mcp_push":' in src and 'box["sync"] = "mcp_push"' in src


# ---- the slot's scripts --------------------------------------------------------------------
def _stubs(tmp_path: Path) -> Path:
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "calls.log"
    (bin_ / "pkill").write_text(f'#!/bin/sh\necho "pkill $* flag=$(cat "$HOME/.foundry-sync" '
                                f'2>/dev/null)" >> "{_posix(log)}"\nexit 0\n',
                                encoding="ascii", newline="\n")
    (bin_ / "pkill").chmod(0o755)
    for name in ("studio-reopen", "slot-secrets", "rokit", "wally"):
        (bin_ / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{_posix(log)}"\nexit 0\n',
                                 encoding="ascii", newline="\n")
        (bin_ / name).chmod(0o755)
    return bin_


def test_slot_checkout_stops_rojo_for_a_pushing_project_and_starts_it_again(game, tmp_path):
    b = _bash()
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(game), str(mirror)], check=True,
                   capture_output=True)
    home, co = tmp_path / "home", tmp_path / "home" / "work" / "crash"
    home.mkdir()
    bin_ = _stubs(tmp_path)
    env = {**os.environ, "HOME": _posix(home), "SLOT_PROJECT": "crash",
           "GAME_SOURCE": _posix(mirror), "GAME_CHECKOUT": _posix(co),
           "PATH": _posix(bin_) + os.pathsep + os.environ.get("PATH", "")}
    log = tmp_path / "calls.log"

    def run(*args):
        r = subprocess.run([b, _posix(SLOT_DIR / "slot-checkout.sh"), *args], env=env,
                           capture_output=True, timeout=120)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def calls():
        return log.read_text(encoding="utf-8") if log.exists() else ""
    head = git(game, "rev-parse", "HEAD")
    # another project's guard comes first: Rojo is left alone
    rc, out = run(head, "--expect-project", "other", "--sync", "mcp_push")
    assert rc == 9 and not (home / ".foundry-sync").exists()
    rc, out = run(head, "--expect-project", "crash", "--sync", "mcp_push")
    assert rc == 0 and out.strip().endswith(f"SLOT-CHECKOUT {head} OK (first checkout) (sync mcp_push)"), out
    assert (home / ".foundry-sync").read_text().strip() == "mcp_push"
    assert "pkill -f [r]ojo serve" in calls()           # leaving Rojo: it synced the move first
    # a new file: no Rojo restart and no reopen (the gate's push writes it)
    new = commit(game, "src/server/New.server.lua", "print('new')\n")
    subprocess.run(["git", "-C", str(game), "push", "-q", str(mirror), "HEAD:refs/heads/main"],
                   check=True, capture_output=True)
    n = calls().count("studio-reopen")
    rc, out = run(new, "--sync", "mcp_push")
    assert rc == 0 and out.strip().endswith(f"SLOT-CHECKOUT {new} OK (sync mcp_push)"), out
    assert calls().count("studio-reopen") == n
    # the project serves Rojo again: the flag goes, Studio reopens
    rc, out = run(new)
    assert rc == 0 and "OK (Rojo again)" in out and not (home / ".foundry-sync").exists()
    # the flag went after the checkout, and a Rojo started meanwhile was stopped then
    assert calls().strip().splitlines()[-2] == "pkill -f [r]ojo serve flag="
    assert calls().count("studio-reopen") == n + 1


def test_the_entrypoint_rojo_loop_and_the_doctor_follow_the_mode():
    e = (SLOT_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'if [ "$(cat "$HOME/.foundry-sync" 2>/dev/null)" = mcp_push ]; then' in e
    f = (SLOT_DIR / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    for needle in ('--sync) SYNC_ARG="${2:-}"; shift 2 ;;',
                   """docker exec "$CONTAINER" pgrep -f '[r]ojo serve'""", '"PUSH-CHECK busy") ok',
                   "--sync mcp_push push", "--dry-run", '"PUSH-CHECK rc=0") if [ "$real" = 1 ]; then ok "push:'):
        assert needle in f, needle


def test_foundry_slot_refuses_a_bad_sync_mode():
    b = _bash()
    r = subprocess.run([b, str(SLOT_DIR / "proxmox" / "foundry-slot.sh"), "doctor", "--sync",
                        "carrier-pigeon"], capture_output=True, timeout=60)
    assert r.returncode == 2 and "--sync takes rojo, mcp_push or manual" in \
        r.stderr.decode("utf-8", "replace")


def test_the_slot_image_release_moved():
    from foundry_router import fleet
    assert fleet.SLOT_IMAGE_RELEASE >= "0.181.329"        # moved again by v0.181.337 (D44)
