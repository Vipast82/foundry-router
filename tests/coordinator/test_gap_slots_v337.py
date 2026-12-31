"""v0.181.337 (gap audit release 3, slots and the Studio sync): a reseed runs the real push; a
slot moved away closes its discard-only items; a killed gate's leftover record is handed back
first; items over a slot's cap are kept back (the slot gets them again, one alert); a lane on a
slot pushes too; the push leaves a script edited mid-push alone; the import's mounts go into
release.project.json, scripts under other services are listed, a LocalScript's RunContext is
read; the plan's Models: line; the account check on every reseed, hourly and after a container
start; every slot command names its project (D44); the slot host's spec check and slot use
reach the heartbeat. Fakes and temp folders only."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import plancheck as PC
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from foundry_coordinator import studio_edits as SE
from foundry_coordinator.projects.roblox import studio_gate as G
from foundry_coordinator.projects.roblox import studio_import as SI
from tests.coordinator.test_slot_push_v329 import (  # noqa: F401  (game is a fixture)
    RUNTIME, _a, _bash, _clone, _local_slot, _posix, _Slot, game, git)
from tests.coordinator.test_slot_reseed_v308 import REMOTE, _c

ROOT = Path(__file__).resolve().parents[2]
SLOT_DIR = ROOT / "contrib" / "studio-slot"


# ---- item 18: the reseed pushes for real -----------------------------------------------
def _reseed(monkeypatch, answers):
    seen = []

    def run(argv, timeout=None):
        s = " ".join(argv)
        seen.append((s, timeout))
        if "slot-checkout" in s:
            return 0, "SLOT-CHECKOUT abc OK (sync mcp_push)"
        for k, v in answers:
            if k(s):
                return v
        return 0, "ok container"
    monkeypatch.setattr(SK, "_run", run)
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    monkeypatch.setattr(SK, "keep_fresh", lambda *a, **k: {"ok": True})
    box = {"sync": "mcp_push"}
    SP._reseed_work({"id": "slot-1", "container": "c", "host": "studio@h"}, "crash", "C:/w",
                    "main", box)
    return box, seen


def test_a_reseed_runs_the_real_push_and_names_its_project(monkeypatch):
    box, seen = _reseed(monkeypatch, [])
    assert box.get("ok") is True, box
    co = [s for s, _ in seen if "slot-checkout" in s]
    assert co and "slot-checkout slot/_keep --expect-project crash --sync mcp_push" in co[0]
    doc = [(s, t) for s, t in seen if " doctor " in f" {s} "]
    assert doc and "--sync mcp_push --push" in doc[-1][0]
    assert doc[-1][1] == SP.STEP_TIMEOUT_S["doctor"] + 720       # the push's own time


def test_an_older_slot_host_falls_back_to_the_dry_run(monkeypatch):
    box, seen = _reseed(monkeypatch, [(lambda s: "--push" in s,
                                       (2, "foundry-slot: unknown option: --push"))])
    assert box.get("ok") is True, box
    doc = [s for s, _ in seen if " doctor " in f" {s} "]
    assert "--push" in doc[0] and "--push" not in doc[1] and "--sync mcp_push" in doc[1]


def test_foundry_slot_takes_push_only_with_mcp_push():
    fs = (SLOT_DIR / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    assert '[ "$PUSH_REAL" = 0 ] || [ "$SYNC_ARG" = mcp_push ] || bad "--push needs --sync mcp_push"' in fs
    assert "--push)" in fs
    r = subprocess.run([_bash(), "-n", str(SLOT_DIR / "proxmox" / "foundry-slot.sh")],
                       capture_output=True)
    assert r.returncode == 0, r.stderr


def test_the_doctor_pushes_for_real_only_when_safe():
    """Review: the real push ran after failed checks, without a known TEST place or with
    another account signed in; a real push that fails falls back to the dry run."""
    fs = (SLOT_DIR / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    body = fs[fs.index('real="$PUSH_REAL" push_note=""'):fs.index('"PUSH-CHECK none") ok')]
    assert '[ "$real" = 1 ] && [ "$bad" != 0 ]; then real=0' in body
    assert '[ -z "$PLACE_ARG" ] || [ "$PLACE_ARG" = 0 ] || [ "$place" != "$PLACE_ARG" ]' in body
    assert '!= "$ROBLOX_ARG" ]' in body and "real=0" in body
    assert "for pass in 1 2; do" in body and "continue" in body and "the first gate pushes" in body
    assert fs.index("usage() { sed -n '2,77p'") and "#   --push " in fs[:fs.index("set -euo")]


# ---- item 19: a slot that left, a killed wrapper, items over the cap -------------------
def _item(iid, sid, based=False, state="open", kind=None):
    it = {"id": iid, "branch": f"studio-edits/2026-12-01-{iid}", "state": state,
          "studio": sid, "based": based,
          "scripts": [{"path": "src/a.lua", "hash": "22222222", "names": ["A"]}]}
    if kind:
        it["kind"] = kind
    return it


def test_a_slot_that_leaves_closes_only_its_discard_only_items(game):
    SE.update(str(game), lambda d: d.update(
        items=[_item("11111111", "slot-1"), _item("22222222", "slot-1", based=True),
               _item("33333333", "slot-2"), _item("44444444", "slot-1", kind="import")],
        discard=[{"names": ["A"], "hash": "1", "studio": "slot-1"},
                 {"names": ["B"], "hash": "2", "studio": "slot-2"}],
        deferred=[_item("55555555", "slot-1"), _item("66666666", "slot-2")]))
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        workspace=str(game), raw={"animaluprising": {"studio_sync": "mcp_push"}}))
    assert SE.slot_left(P, "slot-1") == 1
    d = SE.load(str(game))
    by = {i["id"]: i for i in d["items"]}
    assert by["11111111"]["state"] == "closed" and "left crash" in by["11111111"]["detail"]
    assert by["22222222"]["state"] == "open"          # it can still be accepted or merged
    assert by["33333333"]["state"] == "open" and by["44444444"]["state"] == "open"
    assert [x["studio"] for x in d["discard"]] == ["slot-2"]
    assert [x["id"] for x in d["deferred"]] == ["66666666"]


def test_releasing_a_slot_calls_slot_left(monkeypatch):
    c, P = _c(REMOTE)
    calls = []
    monkeypatch.setattr(SE, "slot_left", lambda P_, s: calls.append(s) or 2)
    monkeypatch.setattr(SP, "check", lambda *a: [])
    SP.release(c, P, "slot-2", "victor", to_project="other")
    assert calls == ["slot-2"]
    assert ("studio_edits_slot_left", {"slot": "slot-2", "closed": 2}) in c.store.events


def test_put_record_notes_what_it_sent_and_a_killed_gate_is_handed_back_first(
        game, tmp_path, monkeypatch):
    _local_slot(monkeypatch)
    slot = _clone(game, tmp_path / "slotco")
    head = git(slot, "rev-parse", "HEAD")
    sent, why = SL.put_record({"container": "x"}, _posix(slot), str(game), "slot-1", head)
    assert why == "" and SE.pending_sent(str(game), "slot-1")["head"] == head
    # the wrapper was killed here: the next gate hands the leftover back before it copies
    s = _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK (sync mcp_push)\n")
    a = _a(sync="mcp_push", studio_id="slot-1")
    a.worktree = str(game)
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    assert SL._run_gate(a, {"host": "", "container": "c"}) == 0
    assert len(s.back) == 2 and s.back[0][4] == sent and s.back[0][5] == head
    assert SE.pending_sent(str(game), "slot-1") is None     # cleared after the hand-back


def test_a_failed_leftover_hand_back_keeps_the_note(game, monkeypatch, capsys):
    SE.note_sent(str(game), "slot-1", {"items": [], "discard": []}, "a" * 40)
    _Slot(monkeypatch, b"SLOT-CHECKOUT abc123 OK (sync mcp_push)\n")
    monkeypatch.setattr(SL, "take_back", lambda *a, **k: {"error": "the slot's record could not be read"})
    a = _a(sync="mcp_push", studio_id="slot-1")
    a.worktree = str(game)
    monkeypatch.delenv("FOUNDRY_SLOT_PROJECT", raising=False)
    SL._run_gate(a, {"host": "", "container": "c"})
    out = capsys.readouterr().out
    assert "leftover record not handed back" in out
    assert SE.pending_sent(str(game), "slot-1") is not None


def test_items_over_the_cap_are_kept_back_and_sent_to_the_slot_again(game, monkeypatch):
    monkeypatch.setattr(SE, "MAX_OPEN_PER_STUDIO", 1)
    head = git(game, "rev-parse", "HEAD")
    a, b = _item("aaaaaaa1", "slot-1"), _item("bbbbbbb2", "slot-1")
    for it in (a, b):
        it.update(base="", head=head)

    def fake_take(repo, sid, head_, new, room, fetch, mapped, out):
        for it in new:
            if len(out["added"]) >= room:
                out.setdefault("deferred", []).append(it)
            else:
                out["added"].append({**it, "_sha": head_})
    monkeypatch.setattr(SE, "_take", fake_take)
    sent = SE.load(str(game))
    r = SE.hand_back(str(game), "slot-1", sent, {"items": [a, b]}, head, lambda *x: True,
                     lambda rev: {})
    assert [i["id"] for i in r["added"]] == ["aaaaaaa1"] and r["deferred"] == ["bbbbbbb2"]
    assert r["refused"] == []                                    # kept back, not refused
    d = SE.load(str(game))
    assert [x["id"] for x in d["deferred"]] == ["bbbbbbb2"]
    copy = SE.for_slot(d, "slot-1")
    ids = {i["id"]: i for i in copy["items"]}
    assert ids["bbbbbbb2"]["state"] == "open" and ids["bbbbbbb2"]["deferred"] is True
    assert SE.for_slot(d, "slot-2")["items"] == []               # never another Studio's
    # once the owner answered the first, the kept-back one comes in on the next hand-back
    SE.update(str(game), lambda x: [i.update(state="accepted") for i in x["items"]])
    sent = SE.load(str(game))
    r = SE.hand_back(str(game), "slot-1", sent, {"items": [a, b]}, head, lambda *x: True,
                     lambda rev: {})
    assert [i["id"] for i in r["added"]] == ["bbbbbbb2"] and r["deferred"] == []
    assert SE.load(str(game)).get("deferred") == []


def _branch_git(real, branches, fetched="f" * 40):
    """git with the branch refs faked (`branches`: ref -> sha); the rest is the real git."""
    def g(repo, *args):
        ok = subprocess.CompletedProcess(args, 0, b"", b"")
        if args[0] == "update-ref":
            if args[1] == "-d":
                branches.pop(args[2], None)
            else:
                branches[args[1]] = args[2]
            return ok
        if args[:2] == ("rev-parse", "--verify") and args[-1].startswith("refs/"):
            ref = args[-1]
            if "incoming" in ref:
                return subprocess.CompletedProcess(args, 0, fetched.encode() + b"\n", b"")
            if ref in branches:
                return subprocess.CompletedProcess(args, 0, branches[ref].encode() + b"\n", b"")
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real(repo, *args)
    return g


def test_a_kept_back_item_is_checked_against_the_commit_its_gate_pushed(game, monkeypatch):
    """Review: a kept-back item handed back after HEAD moved was refused ("made by a push of
    another commit"); it is checked against the head the coordinator noted when it kept it."""
    monkeypatch.setattr(SE, "MAX_OPEN_PER_STUDIO", 1)
    head = git(game, "rev-parse", "HEAD")
    a, b = _item("aaaaaaa1", "slot-1"), _item("bbbbbbb2", "slot-1")
    for it in (a, b):
        it.update(base="", head=head)
    pushed = []
    monkeypatch.setattr(SE, "check_branch", lambda repo, it, h, ref="", mapped=None:
                        pushed.append((it["id"], h)) or "")
    monkeypatch.setattr(SE, "_git", _branch_git(SE._git, {}))
    SE.hand_back(str(game), "slot-1", SE.load(str(game)), {"items": [a, b]}, head,
                 lambda *x: True, lambda rev: {})
    d = SE.load(str(game))
    assert d["deferred"][0]["pushed"] == head and "_pushed" not in d["items"][0]
    SE.update(str(game), lambda x: [i.update(state="accepted") for i in x["items"]])
    later = "1" * 40                                           # the sprint committed since
    pushed.clear()
    r = SE.hand_back(str(game), "slot-1", SE.load(str(game)), {"items": [a, b]}, later,
                     lambda *x: True, lambda rev: {})
    assert pushed == [("bbbbbbb2", head)] and r["refused"] == []


def test_a_resumed_hand_back_adopts_its_own_branch_and_refuses_another(game, monkeypatch):
    """Review: a hand-back killed after it made a branch and before the record was written
    refused that item on the re-run; with resume, the same commit is checked and adopted."""
    head = git(game, "rev-parse", "HEAD")
    a = _item("aaaaaaa1", "slot-1")
    a.update(base="", head=head)
    ref = "refs/heads/" + a["branch"]
    monkeypatch.setattr(SE, "check_branch", lambda *x, **k: "")
    branches = {ref: "f" * 40}
    monkeypatch.setattr(SE, "_git", _branch_git(SE._git, branches))
    r = SE.hand_back(str(game), "slot-1", {"items": []}, {"items": [a]}, head,
                     lambda *x: True, lambda rev: {})
    assert r["added"] == [] and "already here" in r["refused"][0][1]      # no resume: refused
    r = SE.hand_back(str(game), "slot-1", {"items": []}, {"items": [a]}, head,
                     lambda *x: True, lambda rev: {}, resume=True)
    assert [i["id"] for i in r["added"]] == ["aaaaaaa1"] and r["refused"] == []
    assert "_resume" not in SE.load(str(game))["items"][0] and branches[ref] == "f" * 40
    b = _item("bbbbbbb2", "slot-1")
    b.update(base="", head=head)
    branches["refs/heads/" + b["branch"]] = "e" * 40                     # another commit
    r = SE.hand_back(str(game), "slot-1", SE.load(str(game)), {"items": [b]}, head,
                     lambda *x: True, lambda rev: {}, resume=True)
    assert r["added"] == [] and "already here" in r["refused"][0][1]
    assert branches["refs/heads/" + b["branch"]] == "e" * 40             # never moved


def test_an_item_the_record_already_holds_is_skipped_not_refused(game):
    """Review: a hand-back cut off after it wrote, run again from the leftover note, refused
    each item it had added ("a branch of that name is already here")."""
    head = git(game, "rev-parse", "HEAD")
    a = _item("aaaaaaa1", "slot-1")
    a.update(base="", head=head)
    SE.update(str(game), lambda d: d["items"].append(dict(a)))
    r = SE.hand_back(str(game), "slot-1", {"items": [], "discard": []}, {"items": [a]}, head,
                     lambda *x: (_ for _ in ()).throw(AssertionError("fetched")),
                     lambda rev: {})
    assert r["refused"] == [] and r["added"] == []


def test_a_kept_back_script_holds_the_sprints_that_change_it(game):
    """Review: a kept-back item was not in the Inbox nor in the hold, so a sprint changing
    its script went on and stopped on the slot ("edited by hand ... in the Inbox")."""
    from tests.coordinator.test_studio_edits_v327 import _Store, _proj
    it = _item("aaaaaaa1", "slot-1")
    it["scripts"] = [{"path": "src/server/Runtime.server.lua", "hash": "22222222",
                      "names": ["ServerScriptService", "Server", "Runtime"]}]
    SE.update(str(game), lambda d: d.update(deferred=[it]))
    P, st = _proj(game), _Store()
    c = SimpleNamespace(store=st)
    why = SE.hold(c, P, {"task_id": "S1", "data": {}}, SimpleNamespace(scope=["src/server"]))
    assert "kept back" in why and "slot-1's Studio" in why and "Runtime.server.lua" in why
    assert st.data["S1"][SE.KEY] == why
    assert SE.hold(c, P, {"task_id": "S2", "data": {}},
                   SimpleNamespace(scope=["src/client"])) == ""
    SE.update(str(game), lambda d: d.update(deferred=[]))       # taken in or gone: lifts
    assert SE.hold(c, P, {"task_id": "S1", "data": {SE.KEY: why}},
                   SimpleNamespace(scope=["src/server"])) == ""


def test_kept_back_items_raise_one_alert_per_slot(game):
    from foundry_coordinator.store import Store
    SE.update(str(game), lambda d: d.update(deferred=[_item("aaaaaaa1", "slot-1"),
                                                      _item("bbbbbbb2", "slot-1")]))
    store = Store(str(game.parent / "c.sqlite"))
    c = SimpleNamespace(store=store)
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        workspace=str(game), raw={"animaluprising": {"studio_sync": "mcp_push"}}))
    SE.refused_notice(c, P)
    SE.refused_notice(c, P)
    ev = [e for e in store.events("crash") if e["kind"] == "operator_notice"]
    assert len(ev) == 1
    assert ev[0]["detail"]["kind"] == "studio_edits_waiting" and "2 more" in ev[0]["detail"]["text"]
    # cleared when none wait; a later run of kept-back items is told again
    SE.update(str(game), lambda d: d.update(deferred=[]))
    SE.refused_notice(c, P)
    SE.update(str(game), lambda d: d.update(deferred=[_item("ccccccc3", "slot-1")]))
    SE.refused_notice(c, P)
    assert len([e for e in store.events("crash") if e["kind"] == "operator_notice"]) == 2


# ---- item 21 (Python side): an edit made during the push is a hand edit, not a failure ----
def _during(game):
    from tests.coordinator.test_studio_edits_v327 import HashStudio, RUNTIME, commit, sync

    class MidPush(HashStudio):
        def _push(self, it, tag, bundle):
            if tuple(it["n"]) == RUNTIME and it.get("h") and self.armed:
                self.dm[RUNTIME]["src"] = "print('typed while the push ran')\n"
                raise RuntimeError("changed in Studio during the push (left alone; the next "
                                   "push asks about it): ServerScriptService.Server.Runtime")
            super()._push(it, tag, bundle)
    fake = MidPush()
    fake.armed = False
    sync(game, fake)
    commit(game, "src/server/Runtime.server.lua", "print('head changed it')\n")
    fake.armed = True
    return fake, RUNTIME, sync


def test_an_edit_made_during_the_push_is_exported_and_never_a_tooling_stop(game):
    fake, runtime, sync = _during(game)
    res = sync(game, fake)                                     # no GateTooling
    assert res["edited_during"] == ["src/server/Runtime.server.lua"]
    assert "src/server/Runtime.server.lua" in res["hand_edits"] and res["hand_edits_branch"]
    assert fake.dm[runtime]["src"] == "print('typed while the push ran')\n"   # left alone
    [it] = SE.open_items(SE.load(str(game)))
    assert it["scripts"][0]["hash"] == G.fnv1a32_hex(b"print('typed while the push ran')\n")


def test_an_editor_draft_is_a_push_failure_never_an_export(game):
    """Review: the callback's `old` can be an open editor's draft; the source then reads as
    the scan did: nothing is exported and the push fails for that script, as before."""
    fake, runtime, sync = _during(game)
    orig = type(fake)._push

    def draft(self, it, tag, bundle):
        if tuple(it["n"]) == runtime and it.get("h"):
            raise RuntimeError("changed in Studio during the push (left alone; the next "
                               "push asks about it): ServerScriptService.Server.Runtime")
        orig(self, it, tag, bundle)
    fake._push = draft.__get__(fake)
    with pytest.raises(G.GateTooling, match="unsaved draft that differs") as e:
        sync(game, fake)
    assert SE.open_items(SE.load(str(game))) == []
    # check of the fixes: the owner closes or saves the editor; never a push retry or a
    # slot Studio restart (studio_push_failed), which would repeat or lose the draft
    from foundry_coordinator import autoheal as AH
    assert "Studio push failed for" not in str(e.value)
    assert AH.plan("studio_calls_error", str(e.value)) == ("studio_draft", "restart")
    assert AH.plan("fast_lane_gate_error", str(e.value))[0] == "studio_draft"
    assert "studio_draft" in AH.OWNER_SIGS


def test_an_edit_made_during_the_push_to_a_script_under_test_stops_for_the_owner(game):
    fake, runtime, sync = _during(game)
    with pytest.raises(G.GateTooling, match="edited by hand in Studio and left alone"):
        sync(game, fake, under_test=["src/server/Runtime.server.lua"])
    assert len(SE.open_items(SE.load(str(game)))) == 1


def test_any_other_push_failure_still_stops_the_gate(game):
    fake, runtime, sync = _during(game)

    def boom(it, tag, bundle):
        raise RuntimeError("HttpService is not allowed to access that host")
    fake._push = boom
    with pytest.raises(G.GateTooling, match="Studio push failed for"):
        sync(game, fake)


# ---- item 20: a lane on a slot pushes ---------------------------------------------------
def test_a_lane_worktree_on_a_slot_pushes_too():
    slot = {"container": "c", "repo": "/r", "foundry": "/opt/foundry", "id": "slot-4"}
    argv = SL.wrap_pipeline(slot, ["pipeline"], "C:/AU/.lanes/slot-4/l1", "T1", "abc",
                            lane_worktree="/srv/foundry-lanes/crash/l1", sync="mcp_push")
    i = argv.index("--")
    assert argv[i - 4:i] == ["--sync", "mcp_push", "--studio-id", "slot-4"]
    assert "--lane-worktree" in argv
    # v0.181.345 (D49 W2): a Windows slot pushes too (its slot-checkout answers the handshake)
    assert SL.push_capable({**slot, "container": "", "os": "windows"})


# ---- item 21: an edit made during the push is left alone --------------------------------
def test_the_push_snippet_checks_the_scanned_hash_inside_the_write():
    code = G.SYNC_PUSH
    assert "SES:UpdateSourceAsync(inst, function(old)" in code
    assert "if type(old) == \"string\" and edited(old) then" in code
    assert "changed in Studio during the push" in code
    # the plain write and the StringValue are checked before they write
    assert code.index("if edited(inst.Source) then error(during) end") < \
        code.index("SES:UpdateSourceAsync")
    assert "if edited(inst.Value) then error(during) end" in code


def test_each_push_item_carries_its_scanned_hash(game):
    from tests.coordinator.test_studio_sync_v299 import FakeStudio, run_sync, write
    fake = FakeStudio()
    run_sync(game, fake)
    write(game, "src/shared/Util.lua", "return {changed = true}\n")
    git(game, "commit", "-qam", "change util")
    fake.calls.clear()
    run_sync(game, fake)
    items = [x for k, x in fake.calls if k == "push"][0]
    assert len(items) == 1 and re.fullmatch(r"[0-9a-f]{8}", items[0]["h"])
    # a missing script has no scanned hash to compare
    fake.dm.pop(("ReplicatedStorage", "Shared", "Util"))
    write(game, "src/shared/Util.lua", "return {again = true}\n")
    git(game, "commit", "-qam", "again")
    fake.calls.clear()
    run_sync(game, fake)
    items = [x for k, x in fake.calls if k == "push"][0]
    assert "h" not in items[0]


# ---- item 22: the import ----------------------------------------------------------------
def test_the_import_adds_its_mounts_to_release_project_json(game):
    rel = {"name": "game", "tree": {"$className": "DataModel",
                                    "ReplicatedStorage": {"$path": "src/shared"}}}
    (game / "release.project.json").write_text(json.dumps(rel), encoding="utf-8")
    git(game, "add", "-A")
    git(game, "commit", "-qm", "release map")
    got = SI.release_project(str(game))
    out = SI.project_with_roots(got, [1])
    node = out["tree"]["ServerScriptService"]
    assert node["$path"] == "src/studio/ServerScriptService" and node["$ignoreUnknownInstances"]
    assert out["tree"]["ReplicatedStorage"]["$path"] == "src/shared"   # left alone
    files = {"src/studio/ServerScriptService/Main.server.luau": "print(1)\n"}
    branch, sha, base = SI.commit(str(game), files, out, "import", {"scripts": []}, release=out)
    shown = json.loads(git(game, "show", f"{sha}:release.project.json"))
    assert shown["tree"]["ServerScriptService"]["$path"] == "src/studio/ServerScriptService"
    assert git(game, "rev-parse", "HEAD") == base                 # the working tree untouched


def test_a_release_map_that_does_not_parse_stops_the_import(game):
    (game / "release.project.json").write_text("{bad,}", encoding="utf-8")
    git(game, "add", "-A")
    git(game, "commit", "-qm", "bad")
    with pytest.raises(SI.ImportError_):
        SI.release_project(str(game))


def test_no_release_map_is_left_out():
    assert SI.release_project(str(ROOT / "does-not-exist")) is None


def test_scripts_under_other_services_and_local_runcontext():
    code = SI.SYNC_LIST
    assert 'if d:IsA("Script") then' in code and "__OTHER__" in code
    listing = {"s": [], "o": [], "x": ["Lighting.Sky.Spin", "Teams.Red.Join"], "xn": 205}
    p = SI.plan(listing, None)
    why = {x["path"]: x["why"] for x in p["not_taken"]}
    assert why["Lighting.Sky.Spin"].startswith("under a service the import does not take")
    assert p["elsewhere_count"] == 205
    lines = []
    SI.report(p, lines.append)
    assert any("5 more script(s) under services" in x for x in lines)
    # a LocalScript with RunContext Client is refused like a Script's
    listing = {"s": [{"r": 1, "n": ["A"], "a": [], "c": "LocalScript", "x": 0, "d": False,
                      "e": True, "rc": "Client", "h": "00000000"}], "o": []}
    p = SI.plan(listing, None)
    assert p["files"] == {} and "RunContext Client" in p["not_taken"][0]["why"]


# ---- item 23: the plan's Models: line ---------------------------------------------------
def test_the_models_line_is_read_and_a_missing_one_warns_only():
    assert PC.models_line("intro\n- **Models:** the boat gets a sail\n") == "the boat gets a sail"
    assert PC.models_line("Model files: none") == ""
    f = PC.check_models("no line", ["tests/place_instances.json", "src/a.lua"])
    assert f and f[0]["warn_only"] is True and "Models:" in f[0]["text"]
    assert PC.check_models("Models: arena walls", ["tests/place_instances.json"]) == []
    assert PC.check_models("no line", ["src/a.lua"]) == []


def _pc(tmp_path, text, mode):
    ws = tmp_path / "ws"
    (ws / "docs" / "progress").mkdir(parents=True)
    (ws / "docs" / "progress" / "GP-1_PLAN.md").write_text(text, encoding="utf-8")
    data = {}
    events = []
    store = SimpleNamespace(merge_data=lambda pid, tid, **kw: data.update(kw),
                            event=lambda *a, **k: events.append((a, k)))
    c = SimpleNamespace(store=store, clock=lambda: 1.0, log=lambda m: None, projects={},
                        tracks=None)
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(
        workspace=str(ws), raw={"roblox": {"studio_sync": "mcp_push"}}), adapter=None)
    t = {"task_id": "GP-1", "data": {}}
    spec = SimpleNamespace(scope=["tests/place_instances.json"])
    return c, P, t, spec, data, events


def test_a_rojo_game_gets_no_models_check(tmp_path, monkeypatch):
    """Check of the fixes: the Models: line is for games whose models live in the place; a
    Rojo game (AU) keeps its plan check and its record as before."""
    P = SimpleNamespace(id="animaluprising", profile=SimpleNamespace(
        workspace=str(tmp_path), raw={"animaluprising": {"studio_sync": "rojo"}}))
    assert PC._models_apply(P) is False
    c = SimpleNamespace(log=lambda *a: None)
    got = PC.check(c, P, "T1", "Models: a new arena\n", ["tests/place_instances.json"])
    assert not any(f.get("kind") == "models" for f in got)


def test_a_missing_models_line_never_blocks_and_a_present_one_is_shown(tmp_path, monkeypatch):
    monkeypatch.setattr(PC, "auto_get", lambda P, k: "block")
    monkeypatch.setattr(PC, "check_sprints", lambda *a: [])
    c, P, t, spec, data, events = _pc(tmp_path, "# plan\nnothing\n", "block")
    assert PC.at_start(c, P, t, spec) == ""                     # warned, never held
    assert data["plan_check"]["warn_only"] and not data["plan_check"]["blocked"]
    assert any(a[2] == "plan_check" for a, _ in events)
    c, P, t, spec, data, events = _pc(tmp_path / "b", "# plan\nModels: arena walls\n", "block")
    PC.at_start(c, P, t, spec)
    shown = [k["detail"] for a, k in events if a[2] == "plan_models"]
    assert shown and shown[0]["models"] == "arena walls"
    assert data["plan_check"]["models"] == "arena walls"


# ---- item 24: the account check ---------------------------------------------------------
def test_every_reseed_checks_the_account_when_the_settings_name_a_roblox_user():
    c, P = _c({**REMOTE, "roblox_user": 4242, "signin_owner": "son"})
    SP.set_reseed(c.store, "crash", "slot-2", state="waiting")
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    box = started[0][4]
    assert box["acct"] == {"roblox_user": 4242, "owner": "son"}
    # a slot whose settings name no user (AU's) is reseeded as before
    c, P = _c(REMOTE)
    SP.set_reseed(c.store, "crash", "slot-2", state="waiting")
    started = []
    SP.tick(c, P, start=lambda fn, args: started.append(args))
    assert "acct" not in started[0][4]


def _keep(slot_cfg, monkeypatch, answer, started_at="2026-12-15T01:00:00Z"):
    c, P = _c(slot_cfg)
    c.clock = lambda: c.__dict__.setdefault("now", 1000.0)
    seen = []
    monkeypatch.setattr(SK, "read_disk", lambda s: {})
    monkeypatch.setattr(SK, "read_foundry", lambda s: {"started": started_at})
    monkeypatch.setattr(SK, "read_specs", lambda s: {})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    monkeypatch.setattr(SP, "_foundry_slot", lambda s, args, t: seen.append(args) or answer)
    runs = []
    SK.tick(c, P, start=lambda fn, args: (fn(*args), runs.append(args)))
    SK.tick(c, P, start=lambda fn, args: (fn(*args), runs.append(args)))
    return c, P, seen


def test_the_idle_account_check_finds_another_account_and_stops_gates(monkeypatch):
    cfg = {**REMOTE, "roblox_user": 4242, "signin_owner": "son"}
    c, P, seen = _keep(cfg, monkeypatch, (1, "FAIL account: Studio is signed in as 99"))
    assert seen and seen[0][:2] == ["doctor", "--slot"] and "--account-only" in seen[0]
    rec = SP.reseeds(c.store, "crash")["slot-2"]
    assert rec["state"] == "needs_signin" and rec["account"] is True and rec["roblox_user"] == 4242
    assert "son's Roblox sign-in" in rec["detail"]
    assert SP.blocked(c.store, "crash", "slot-2")                 # gates wait
    assert any(k == "slot_needs_signin" for k, _ in c.store.events)


def test_the_account_check_is_hourly_and_after_a_container_start(monkeypatch):
    cfg = {**REMOTE, "roblox_user": 4242}
    c, P, seen = _keep(cfg, monkeypatch, (0, "ok account: 4242"))
    assert len(seen) == 1                                        # once, not every 10 minutes
    st = c._slotkeep["crash"]["slot-2"]
    assert st["account"] == "ok" and st["started"] == "2026-12-15T01:00:00Z"
    # ten minutes later, the container started again: checked again at once
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1
    monkeypatch.setattr(SK, "read_foundry", lambda s: {"started": "2026-12-15T02:00:00Z"})
    SK.tick(c, P, start=lambda fn, args: fn(*args))
    SK.tick(c, P, start=lambda fn, args: fn(*args))
    assert len(seen) == 2
    assert SP.reseeds(c.store, "crash").get("slot-2", {}).get("state") != "needs_signin"


def test_a_doctor_that_cannot_check_counts_neither_the_hour_nor_the_start(monkeypatch):
    """Review: right after a container start Studio is not up yet; that answer set the hour,
    so another account went unseen for an hour."""
    cfg = {**REMOTE, "roblox_user": 4242}
    c, P, seen = _keep(cfg, monkeypatch, (1, "FAIL studio: not running"))
    st = c._slotkeep["crash"]["slot-2"]
    assert st["account"] == "not read" and "acct_at" not in st and "started" not in st
    assert SP.reseeds(c.store, "crash").get("slot-2", {}).get("state") != "needs_signin"
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1                      # the next round checks again
    SK.tick(c, P, start=lambda fn, args: fn(*args))
    SK.tick(c, P, start=lambda fn, args: fn(*args))
    assert len(seen) >= 2


def test_studio_not_answering_for_three_rounds_needs_sign_in(monkeypatch):
    """Review: a Studio signed out on the desktop stops at the sign-in screen and never
    answers; that was "not read" for ever and gates kept starting."""
    cfg = {**REMOTE, "roblox_user": 4242}
    c, P, seen = _keep(cfg, monkeypatch, (1, "FAIL mcp: the Studio MCP did not answer"))
    st = c._slotkeep["crash"]["slot-2"]
    assert st["unread"] == 1 and st["account"] == "not read"
    for n in (2, 3):
        c.now = 1000.0 + n * (SK.CHECK_EVERY_S + 1)
        SK.tick(c, P, start=lambda fn, args: fn(*args))
        SK.tick(c, P, start=lambda fn, args: fn(*args))
    rec = SP.reseeds(c.store, "crash")["slot-2"]
    assert rec["state"] == "needs_signin" and "has not answered for 30 minutes" in rec["detail"]
    assert st["unread"] == 0


def test_an_account_answer_for_a_slot_released_meanwhile_changes_nothing(monkeypatch):
    cfg = {**REMOTE, "roblox_user": 4242}
    monkeypatch.setattr(SP, "released", lambda store, pid, sid: True)
    c, P, seen = _keep(cfg, monkeypatch, (1, "FAIL account: Studio is signed in as 99"))
    assert SP.reseeds(c.store, "crash").get("slot-2", {}).get("state") != "needs_signin"


def test_fleet_stops_saying_needs_signin_once_the_reseed_passed(monkeypatch):
    cfg = {**REMOTE, "roblox_user": 4242}
    c, P, seen = _keep(cfg, monkeypatch, (1, "FAIL account: Studio is signed in as 99"))
    st = c._slotkeep["crash"]["slot-2"]
    assert st["account"] == "needs sign-in"
    monkeypatch.setattr(SP, "reseeds", lambda store, pid: {})   # the reseed passed
    SK.tick(c, P, start=lambda fn, args: None)
    assert "account" not in st


def test_no_account_check_without_a_roblox_user_or_while_busy(monkeypatch):
    c, P, seen = _keep(dict(REMOTE), monkeypatch, (0, "ok"))
    assert seen == []
    cfg = {**REMOTE, "roblox_user": 4242}
    monkeypatch.setattr(SK, "idle", lambda c_, P_, sid: False)
    c, P, seen = _keep(cfg, monkeypatch, (0, "ok"))
    assert seen == []


def test_the_container_start_is_read_with_the_image():
    s = {**REMOTE, "id": "slot-2"}
    assert "{{.State.StartedAt}}" in SK.image_script(s)
    got = SK.parse_image("IMAGE_ID=sha256:x\nIMAGE_RELEASE=v0.181.300\nSTARTED=2026-12-15T01:02:03Z\n")
    assert got["started"] == "2026-12-15T01:02:03Z"


# ---- item 25: every slot command names its project (D44) --------------------------------
def test_the_coordinator_side_guard_refuses_another_project():
    g = SL.guard_sh("Crash")
    assert '"${_g,,}" != crash' in g and "exit 9" in g
    assert SL.guard_sh("") == "" and SL.guard_sh("a;rm -rf /") == SL.guard_sh("arm-rf")
    bash = _bash()
    for env, want in (({"SLOT_PROJECT": "crash"}, 0), ({"SLOT_PROJECT": "other"}, 9),
                      ({}, 9)):                       # none set = animaluprising
        e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
        r = subprocess.run([bash, "-c", g + "echo ran"], env={**e, **env}, capture_output=True)
        assert r.returncode == want, (env, r.stdout)
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    r = subprocess.run([bash, "-c", SL.guard_sh("animaluprising") + "echo ran"], env=e,
                       capture_output=True)
    assert r.returncode == 0                          # AU's slots set none: unchanged


def test_resync_and_the_lane_copy_carry_the_guard(monkeypatch):
    seen = []
    monkeypatch.setattr(SL, "_docker", lambda s, script, timeout=None, stdout=None:
                        seen.append(script) or subprocess.CompletedProcess([], 0, b"back\n"))
    SL.resync({"container": "c"}, project="crash")
    assert seen[0].startswith(SL.guard_sh("crash"))
    assert seen[0].endswith("studio-reopen --wait --expect-project crash")
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "crash")
    SL.copy_to_lane({"container": "c"}, "/r", "/srv/x", "T1")
    assert seen[1].startswith(SL.guard_sh("crash"))
    SL.stop({"container": "c"}, "crash")                       # review: a cancel's pkill too
    assert seen[2].startswith(SL.guard_sh("crash")) and "pkill" in seen[2]
    SL.stop({"container": "c"})
    assert seen[3].startswith("pkill")                         # no project: as before


def test_cancelling_studio_calls_stops_the_slot_pipeline_of_this_project_only(tmp_path,
                                                                                 monkeypatch):
    """v0.181.372 (13/T1): through the cancel itself, not the module's source text."""
    from foundry_coordinator import studio_calls as SC
    slot = {"container": "c", "repo": "/srv/repo", "foundry": "/srv/foundry"}
    stopped, started = [], []
    monkeypatch.setattr(SL, "stop", lambda s, project=None: stopped.append((s, project)))
    monkeypatch.setattr(SL, "exec_argv", lambda s, argv: ["slot-exec", *argv])
    monkeypatch.setattr(SC, "settings", lambda P: {"runner_module": "x.studio_gate"})
    monkeypatch.setattr(SC.subprocess, "Popen", lambda argv, **k: started.append(argv))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    sc._procs, events = {}, []
    sc.store = SimpleNamespace(event=lambda *a, **k: events.append(a))
    sc._gate_dir = lambda P, tid: str(tmp_path)
    sc._slot = lambda P: slot
    sc._release_runner_lock = lambda tid, P=None: None
    sc._kill(SimpleNamespace(id="crash"), "T1", {"head": "h", "pid": None}, "cancelled")
    assert stopped == [(slot, "crash")]
    cmd = started[0][-1]
    assert cmd.startswith(SL.guard_sh("crash", slot)) and "stop-playtest" in cmd


def test_the_gate_marker_names_its_project():
    m = SL.GateMark({"host": "studio@h", "foundry_host_dir": "/srv/studio-slot/foundry"},
                    "T1", "crash")
    assert "project=%s" in m._write_script() and " crash " in m._write_script()


@pytest.mark.parametrize("script", ["slot-checkout.sh", "studio-reopen.sh"])
def test_the_slot_scripts_refuse_another_project_and_an_empty_one(tmp_path, script):
    bash = _bash()
    body = (SLOT_DIR / script).read_text(encoding="utf-8")
    # only the guard: cut the script after it
    end = body.index("case \"${_p,,}\" in") if script == "slot-checkout.sh" else \
        body.index("# the router's slot settings")
    f = tmp_path / script
    f.write_text(body[:end] + "\necho PASSED\n", encoding="utf-8", newline="\n")
    args = ["abc", "--expect-project", "crash"] if script == "slot-checkout.sh" else \
        ["--wait", "--expect-project", "crash"]
    base = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    for env, rc in (({"SLOT_PROJECT": "crash"}, 0), ({"SLOT_PROJECT": "other"}, 9), ({}, 9)):
        r = subprocess.run([bash, _posix(f), *args], env={**base, **env}, capture_output=True)
        assert r.returncode == rc, (script, env, r.stdout)
        if rc == 9:
            assert b"SLOT-GUARD" in r.stdout


# ---- items 24-26: what reaches the heartbeat --------------------------------------------
def test_slot_use_names_gates_and_bound_tracks():
    c, P = _c(REMOTE)
    assert SP.use(c) == {}
    c.store.locks = lambda: [{"resource": SL.LOCK_PREFIX + "slot-2"}]
    assert SP.use(c) == {"crash": {"slot-2": "gate"}}
    c.store.locks = lambda: []
    c.store._tracks = [{"state": "running", "data": {"slot": "slot-2"}}]
    from foundry_coordinator.tracks.manager import LIVE_STATES
    c.store._tracks[0]["state"] = sorted(LIVE_STATES)[0]
    assert SP.use(c) == {"crash": {"slot-2": "bound"}}


def test_the_host_spec_check_is_read_and_cut(monkeypatch):
    s = {**REMOTE, "id": "slot-2"}
    res = {"kind": "slot_host", "level": "yellow", "ts": 5.0, "rows": [
        {"id": "ram", "label": "RAM", "have": "16 GB", "level": "yellow", "text": "x" * 500}]}
    seen = []
    monkeypatch.setattr(SK, "_run", lambda argv, timeout=None: seen.append(argv[-1])
                        or (0, json.dumps(res)))
    got = SK.read_specs(s)
    assert got["level"] == "yellow" and len(got["rows"][0]["text"]) == 120
    assert seen == ["foundry-slot spec-check --json"]              # v0.181.424: measured there and then
    monkeypatch.setattr(SK, "_run", lambda argv, timeout=None: (0, '{"level": "purple"}'))
    assert SK.read_specs(s) == {}
    assert SK.read_specs({"container": "c"}) == {}                # a local slot has none


def test_the_board_view_carries_specs_and_account(monkeypatch):
    c, P = _c(REMOTE)
    c.clock = lambda: 1.0
    c._slotkeep = {"crash": {"slot-2": {"specs": {"level": "ok", "rows": []},
                                         "account": "needs sign-in"}}}
    v = SK.view(c, P)
    assert v["slot-2"]["specs"]["level"] == "ok" and v["slot-2"]["account"] == "needs sign-in"
