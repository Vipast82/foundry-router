"""v0.181.327: the drift guard (Roblox game factory plan 11 R2, D25, keep and ask).

The push records what it wrote on each script (FoundrySyncHash). A script Foundry made whose
Studio source differs from both that and HEAD is a hand edit: the push leaves it alone,
exports it to a studio-edits/<date>-<id> branch, records an item, and the owner answers in
the Inbox (accept, merge, discard). Sprints whose scope names those scripts wait. Runs
sync_head against the fake Studio of test_studio_sync_v299, extended with the hash
attribute and the read snippet."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from foundry_coordinator import prep_queue
from foundry_coordinator import studio_edits as SE
from foundry_coordinator import studio_host
from tests.coordinator.test_studio_sync_v299 import (  # noqa: F401  (game is a fixture)
    FakeStudio, G, LONG, game, gate, git, write)

RUNTIME = ("ServerScriptService", "Server", "Runtime")
UTIL = ("ReplicatedStorage", "Shared", "Util")


class HashStudio(FakeStudio):
    """The fake Studio with FoundrySyncHash (set by push and adopt) and the read snippet."""

    def _push(self, it, tag, bundle):
        super()._push(it, tag, bundle)
        x = self._find(it["n"])
        x["p"] = G.fnv1a32_hex(x["src"].encode("utf-8"))

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        kind = code.split("\n", 1)[0].replace("-- foundry-sync:", "")
        if kind == "stamp":
            items = json.loads(re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S).group(2))
            self.calls.append(("stamp", items))
            res = {"stamped": []}
            for i, it in enumerate(items, 1):
                x = self._find(it["n"])
                if x is not None and x["tag"] and \
                        G.fnv1a32_hex(x["src"].encode("utf-8")) == it["h"]:
                    x["p"] = it["h"]
                    res["stamped"].append(i)
            return {"text": json.dumps(res), "is_error": False}
        if kind == "read":
            m = re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S)
            items = json.loads(m.group(2))
            self.calls.append(("read", items))
            out = []
            for names in items:
                x = self._find(names)
                out.append({"s": x["src"]} if x is not None else {})
            return {"text": json.dumps({"r": out}), "is_error": False}
        r = super().execute_luau(code, datamodel, timeout)
        if kind == "scan" and not r.get("is_error"):
            m = re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S)
            items = json.loads(m.group(2))
            res = json.loads(r["text"])
            for names, row in zip(items, res["r"]):
                x = self._find(names)
                if x is not None and len(tuple(names)) > 1:
                    if x.get("p"):
                        row["p"] = x["p"]
                    if x.get("tag"):
                        row["g"] = x["tag"]
            r = {"text": json.dumps(res), "is_error": False}
        if kind == "tagged" and not r.get("is_error"):
            res = json.loads(r["text"])
            for row in res["tagged"]:
                x = self._find(row["n"])
                if x is not None and x["c"] in ("Script", "LocalScript", "ModuleScript"):
                    row["h"] = G.fnv1a32_hex(x["src"].encode("utf-8"))
                    if x.get("p"):
                        row["p"] = x["p"]
                    row["g"] = x["tag"]
            r = {"text": json.dumps(res), "is_error": False}
        if kind == "adopt":
            for names in json.loads(re.search(r"HS:JSONDecode\(" + LONG + r"\)", code,
                                              re.S).group(2)):
                x = self._find(names)
                if x is not None and x["tag"] and not x.get("p"):
                    x["p"] = G.fnv1a32_hex(x["src"].encode("utf-8"))
        return r


def sync(repo, fake, **kw):
    g = gate(repo, fake)
    try:
        return G.sync_head(g, **kw)
    finally:
        g.close()


def hand_edit(fake, names, text):
    fake.dm[tuple(names)]["src"] = text


def commit(repo, rel, text, msg="change"):
    write(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


# ---- the Luau the runner sends -------------------------------------------------------
def test_push_and_adopt_record_the_written_hash_and_scan_reads_it_back():
    assert 'SetAttribute("FoundrySyncHash", string.format("%08x", fnv1a32(held)))' in G.SYNC_PUSH
    assert "held = inst.Source" in G.SYNC_PUSH          # what Studio holds after the write
    assert "fnv1a32" in G.SYNC_PUSH.split("local okSES")[0]          # the hash function is in
    assert 'SetAttribute("FoundrySyncHash"' in G.SYNC_ADOPT
    assert 'GetAttribute("FoundrySyncHash")' in G.SYNC_SCAN and "out[i].p = p" in G.SYNC_SCAN
    assert G.SYNC_READ.startswith("-- foundry-sync:read")
    assert "Source" in G.SYNC_READ and ".Value" in G.SYNC_READ


# ---- the gate ------------------------------------------------------------------------
def test_a_hand_edit_is_left_alone_exported_and_recorded(game):
    fake = HashStudio()
    first = sync(game, fake)
    assert first["pushed"] >= 5 and first["hand_edits"] == []
    pushed_at = git(game, "rev-parse", "HEAD")
    hand_edit(fake, RUNTIME, "print('edited by hand in Studio')\n")
    commit(game, "src/shared/Util.lua", "return {v = 2}\n")             # HEAD moves on too
    res = sync(game, fake)
    assert res["hand_edits"] == ["src/server/Runtime.server.lua"]
    assert res["pushed"] == 1                                            # Util still pushed
    assert fake.dm[RUNTIME]["src"] == "print('edited by hand in Studio')\n"
    assert fake.dm[UTIL]["src"] == "return {v = 2}\n"
    br = res["hand_edits_branch"]
    assert re.fullmatch(r"studio-edits/\d{4}-\d{2}-\d{2}-[0-9a-f]{8}", br)
    # the branch sits on the commit that was pushed, its own diff is the hand edit
    assert git(game, "rev-parse", br + "^") == pushed_at
    assert git(game, "show", br + ":src/server/Runtime.server.lua") == \
        "print('edited by hand in Studio')"
    assert git(game, "diff", "--name-only", pushed_at, br) == "src/server/Runtime.server.lua"
    assert git(game, "status", "--porcelain") == ""                       # tree untouched
    [it] = SE.load(str(game))["items"]
    assert it["state"] == "open" and it["branch"] == br
    assert it["scripts"] == [{"path": "src/server/Runtime.server.lua", "names": list(RUNTIME),
                              "hash": G.fnv1a32_hex(b"print('edited by hand in Studio')\n"),
                              "gone": False}]
    assert it["based"] is True and it["base"] == pushed_at
    assert SE.record_path(str(game)).replace("\\", "/").endswith(".git/foundry/studio-edits.json")
    assert "HAND EDITS 1 left alone" in G.sync_summary(res)
    # the next push asks nothing new: one item, the edit still left alone
    again = sync(game, fake)
    assert again["hand_edits"] == ["src/server/Runtime.server.lua"]
    assert len(SE.load(str(game))["items"]) == 1


def test_an_edit_of_a_script_pushed_before_the_slots_history_starts_keeps_its_base(game, tmp_path):
    """v0.181.378: a cleaned slot has the recent history only (slot_clean.py)."""
    fake = HashStudio()
    sync(game, fake)                                        # both scripts are tagged with this commit
    commit(game, "docs/a.md", "1")
    commit(game, "src/shared/Util.lua", "return {v = 2}\n")
    start = git(game, "rev-parse", "HEAD")
    commit(game, "docs/a.md", "2")
    slot = tmp_path / "slot"
    subprocess.run(["git", "clone", "-q", "--depth", "2", game.as_uri(), str(slot)], check=True)
    git(slot, "config", "core.autocrlf", "false")
    git(slot, "config", "user.name", "t")
    git(slot, "config", "user.email", "t@t")
    git(slot, "checkout", "-q", "--force", "HEAD")
    for d in ("Packages", "ServerPackages"):                # installed, not committed
        if (game / d).is_dir():
            shutil.copytree(game / d, slot / d, dirs_exist_ok=True)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    hand_edit(fake, UTIL, "return 'mine'\n")
    res = sync(slot, fake)
    assert sorted(res["hand_edits"]) == ["src/server/Runtime.server.lua", "src/shared/Util.lua"]
    items = {i["scripts"][0]["path"]: i for i in SE.load(str(slot))["items"]}
    # the first is unchanged since it was pushed: the edit is based on the oldest commit there
    it = items["src/server/Runtime.server.lua"]
    assert it["based"] is True and it["base"] == start
    assert git(slot, "diff", "--name-only", start, it["branch"]) == "src/server/Runtime.server.lua"
    # the other one changed since: an edit based there would take that change back
    assert items["src/shared/Util.lua"]["based"] is False


def test_heads_own_change_is_pushed_and_scripts_from_before_327_get_their_hash(game):
    fake = HashStudio()
    sync(game, fake)
    commit(game, "src/server/Runtime.server.lua", "print('head changed it')\n")
    res = sync(game, fake)                       # Studio == last push: HEAD's change goes in
    assert res["hand_edits"] == [] and fake.dm[RUNTIME]["src"] == "print('head changed it')\n"
    # a script pushed before 327 that still equals HEAD gets its hash on the next push...
    fake.dm[RUNTIME].pop("p")
    res = sync(game, fake)
    assert res["stamped"] == 1 and fake.dm[RUNTIME]["p"]
    assert sync(game, fake)["stamped"] == 0                  # once
    # ...so a later hand edit is caught
    hand_edit(fake, RUNTIME, "print('edited after the stamp')\n")
    assert sync(game, fake)["hand_edits"] == ["src/server/Runtime.server.lua"]
    # one with no hash that was already edited by hand is overwritten (noted in the notes)
    fake.dm[UTIL].pop("p")
    hand_edit(fake, UTIL, "return 'edited before 327'\n")
    res = sync(game, fake)
    assert "src/shared/Util.lua" not in res["hand_edits"]
    assert fake.dm[UTIL]["src"] != "return 'edited before 327'\n" and fake.dm[UTIL]["p"]


def test_an_edited_script_the_sprint_changes_stops_the_gate_after_the_export(game):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    g = gate(game, fake)
    try:
        with pytest.raises(G.GateTooling, match="edited by hand in Studio and left alone"):
            G.sync_head(g, under_test=["src/server/Runtime.server.lua"])
    finally:
        g.close()
    assert len(SE.open_items(SE.load(str(game)))) == 1
    assert fake.dm[RUNTIME]["src"] == "print('mine')\n"


def test_a_dry_run_exports_nothing_and_a_changed_read_stops(game, monkeypatch):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    res = sync(game, fake, dry_run=True)
    assert res["hand_edits"] == ["src/server/Runtime.server.lua"]
    assert not os.path.exists(SE.record_path(str(game)))
    # the source changes between the scan and the read: nothing is pushed over it
    real = HashStudio.execute_luau

    def racy(self, code, datamodel="Edit", timeout=120.0):
        if code.startswith("-- foundry-sync:read"):
            hand_edit(self, RUNTIME, "print('typed again')\n")
        return real(self, code, datamodel, timeout)
    monkeypatch.setattr(HashStudio, "execute_luau", racy)
    with pytest.raises(G.GateTooling, match="changed in Studio while it was read"):
        sync(game, fake)
    assert fake.dm[RUNTIME]["src"] == "print('typed again')\n"


def test_an_unreadable_record_stops_the_push(game):
    fake = HashStudio()
    p = SE.record_path(str(game))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not json")
    with pytest.raises(G.GateTooling, match="hand-edit record cannot be read"):
        sync(game, fake)
    assert fake.pushed() == []


# ---- the owner's answer --------------------------------------------------------------
class _Store:
    def __init__(self):
        self.meta_ = {}
        self.events = []
        self.data = {}

    def meta(self, k):
        return self.meta_.get(k)

    def set_meta(self, k, v):
        self.meta_[k] = v

    def event(self, pid, tid, kind, detail=None):
        self.events.append((pid, tid, kind, detail))

    def merge_data(self, pid, tid, **kw):
        self.data.setdefault(tid, {}).update(kw)


def _proj(repo, mode="mcp_push", prep=True):
    raw = {"animaluprising": {"studio_sync": mode}, "prep_queue": {"enabled": prep}}
    return SimpleNamespace(id="proj", profile=SimpleNamespace(workspace=str(repo), raw=raw))


def _drift(game):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    res = sync(game, fake)
    return fake, res, SE.open_items(SE.load(str(game)))[0]


def test_discard_needs_the_exact_scripts_then_the_push_overwrites_once(game):
    fake, res, it = _drift(game)
    P = _proj(game)
    c = SimpleNamespace(store=_Store())
    with pytest.raises(SE.EditsError, match="names exactly the item's scripts"):
        SE.answer(c, P, it["id"], "discard", confirm=["src/other.lua"])
    with pytest.raises(SE.EditsError, match="choice is one of"):
        SE.answer(c, P, it["id"], "keep")
    out = SE.answer(c, P, it["id"], "discard", confirm=["src/server/Runtime.server.lua"])
    assert out.startswith("discarded")
    with pytest.raises(SE.EditsError, match="already discarded"):
        SE.answer(c, P, it["id"], "discard", confirm=["src/server/Runtime.server.lua"])
    res = sync(game, fake)
    assert res["hand_edits"] == [] and fake.dm[RUNTIME]["src"] == "print('server')\n"
    assert SE.load(str(game))["discard"] == []                 # used once
    # the same hand edit made again is asked about again
    hand_edit(fake, RUNTIME, "print('mine')\n")
    assert sync(game, fake)["hand_edits"] == ["src/server/Runtime.server.lua"]
    assert len(SE.open_items(SE.load(str(game)))) == 1


def test_accept_and_merge_queue_a_repo_change_and_settle_when_it_lands(game, monkeypatch):
    fake, res, it = _drift(game)
    P = _proj(game)
    added = []
    monkeypatch.setattr(prep_queue, "add", lambda c, pid, kind, msg, **kw: added.append(
        (pid, kind, msg, kw)) or {"id": "pq-0000000001"})
    c = SimpleNamespace(store=_Store())
    out = SE.answer(c, P, it["id"], "accept", actor="victor")
    assert "queued as repo change pq-0000000001" in out
    assert added[0][1] == "branch" and added[0][3]["source"] == it["branch"]
    assert SE.load(str(game))["items"][0]["state"] == "queued"
    with pytest.raises(SE.EditsError, match="already queued"):
        SE.answer(c, P, it["id"], "merge")
    # still held while queued; the entry lands: done, and the push may write HEAD over it
    monkeypatch.setattr(prep_queue, "get", lambda store, eid: {"status": "landed", "log": []})
    SE.settle(c, P)
    rec = SE.load(str(game))
    assert rec["items"][0]["state"] == "done" and SE.open_items(rec) == []
    assert rec["discard"][0]["hash"] == it["scripts"][0]["hash"]
    # merge: an entry of the merge kind (landed for real in the test below)
    hand_edit(fake, RUNTIME, "print('mine again')\n")
    sync(game, fake)
    it2 = SE.open_items(SE.load(str(game)))[0]
    SE.answer(c, P, it2["id"], "merge")
    assert added[-1][1] == "merge" and added[-1][3]["source"] == it2["branch"]
    # a failed entry opens the item again with the reason
    monkeypatch.setattr(prep_queue, "get", lambda store, eid: {
        "status": "failed", "log": [{"msg": "script exited 1: CONFLICT"}]})
    SE.settle(c, P)
    it2 = next(i for i in SE.load(str(game))["items"] if i["id"] == it2["id"])
    assert it2["state"] == "open" and "CONFLICT" in it2["detail"]


def test_an_edit_of_a_tracks_unmerged_code_waits_for_its_merge(game, monkeypatch):
    """Pushed while a merge was tested ([automation] merge_test_first): accept would bring the
    track's code to main."""
    main = git(game, "symbolic-ref", "--short", "HEAD")
    git(game, "checkout", "-q", "-b", "track/art")
    fake = HashStudio()
    commit(game, "src/shared/Util.lua", "return {v = 5}\n")
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    sync(game, fake)
    git(game, "checkout", "-q", main)
    [it] = SE.open_items(SE.load(str(game)))
    P = _proj(game)
    P.profile.branch = main
    monkeypatch.setattr(prep_queue, "add", lambda *a, **kw: {"id": "pq-0000000001"})
    c = SimpleNamespace(store=_Store())
    for choice in ("accept", "merge"):
        with pytest.raises(SE.EditsError, match="not merged yet"):
            SE.answer(c, P, it["id"], choice)
    # the track was put on a newer main: no branch has the old commit any more, main neither
    old = git(game, "rev-parse", "track/art")
    git(game, "checkout", "-q", "-B", "track/art", main)
    commit(game, "src/shared/New.lua", "return 1\n")
    git(game, "cherry-pick", old)
    git(game, "checkout", "-q", main)
    with pytest.raises(SE.EditsError, match="not merged yet"):
        SE.answer(c, P, it["id"], "accept")
    git(game, "merge", "-q", "--ff-only", "track/art")
    assert "queued" in SE.answer(c, P, it["id"], "accept")


def test_accept_needs_repo_changes_on(game):
    _f, _r, it = _drift(game)
    with pytest.raises(SE.EditsError, match="Repo changes, which is off"):
        SE.answer(SimpleNamespace(store=_Store()), _proj(game, prep=False), it["id"], "accept")


# ---- the coordinator: holds and the heartbeat ----------------------------------------
def test_only_sprints_that_change_the_edited_scripts_wait_and_one_notice(game):
    _f, _r, it = _drift(game)
    P = _proj(game)
    st = _Store()
    c = SimpleNamespace(store=st)
    hit = {"task_id": "S1", "data": {}}
    why = SE.hold(c, P, hit, SimpleNamespace(scope=["src/server/*.lua"]))
    assert "waiting for the owner's answer on Studio hand edits" in why
    assert "src/server/Runtime.server.lua" in why
    assert st.data["S1"][SE.KEY] == why
    assert studio_host.held({"data": st.data["S1"]})             # out of the lane
    assert SE.hold(c, P, {"task_id": "S2", "data": {}},
                   SimpleNamespace(scope=["src/client/Runtime.client.lua"])) == ""
    SE.hold(c, P, {"task_id": "S3", "data": {}}, SimpleNamespace(scope=["src/server"]))
    notices = [e for e in st.events if e[2] == "operator_notice"]
    assert len(notices) == 1 and notices[0][3]["kind"] == "studio_edits"
    # answered: the hold lifts
    SE.answer(c, P, it["id"], "discard", confirm=["src/server/Runtime.server.lua"])
    assert SE.hold(c, P, {"task_id": "S1", "data": {SE.KEY: why}},
                   SimpleNamespace(scope=["src/server/*.lua"])) == ""
    assert st.data["S1"][SE.KEY] is None


def test_rojo_projects_have_no_hand_edits_and_the_heartbeat_block(game):
    _f, _r, it = _drift(game)
    st = SE.status({"proj": _proj(game)})
    assert st["proj"]["items"][0]["id"] == it["id"]
    assert st["proj"]["items"][0]["scripts"] == ["src/server/Runtime.server.lua"]
    assert SE.status({"proj": _proj(game, "rojo")}) == {}
    assert SE.hold(SimpleNamespace(store=_Store()), _proj(game, "rojo"), {"task_id": "S1",
                   "data": {}}, SimpleNamespace(scope=["src/server/*.lua"])) == ""
    with pytest.raises(SE.EditsError, match="does not push to Studio"):
        SE.answer(SimpleNamespace(store=_Store()), _proj(game, "rojo"), it["id"], "accept")


def test_the_coordinator_declares_the_action_and_wires_the_hold():
    from foundry_coordinator import control
    assert "studio_edits_answer" in control.EDITS_KINDS
    src = open(control.__file__, encoding="utf-8").read()
    assert '"studio_edits": self._studio_edits_status()' in src
    assert '"studio_edits",' in src                              # a declared feature
    import inspect
    from foundry_coordinator import engine as E
    src = inspect.getsource(E.Coordinator)
    i = src.index("why = studio_edits.hold(self, P, t, spec)")
    # after the Studio-host hold, before the router's agent and any lock is kept
    assert src.index("why = studio_host.hold(self, P, t)") < i
    assert i < src.index("agent_lease.ask(self, P, tid, f\"a{attempt}\"")
    assert "self.store.release(P.id, t[\"task_id\"], give)" in src[i:i + 500]
    assert "return self._note(P, t, why)" in src[i:i + 600]


def test_the_coordinator_action_handler(game, monkeypatch):
    from foundry_coordinator import control
    _f, _r, it = _drift(game)
    P = _proj(game)
    reports = []
    fake = SimpleNamespace(c=SimpleNamespace(projects={"proj": P}, store=_Store()),
                           _report=lambda a, status, detail, extra=None: reports.append(
                               (status, detail)))
    a = {"project_id": "proj", "kind": "studio_edits_answer", "actor": "victor",
         "payload": {"id": it["id"], "choice": "discard", "confirm": ["nope.lua"]}}
    control.ControlChannel._edits_action(fake, a, "victor (control center)")
    assert reports[-1][0] == "rejected" and "names exactly" in reports[-1][1]
    a["payload"]["confirm"] = ["src/server/Runtime.server.lua"]
    control.ControlChannel._edits_action(fake, a, "victor (control center)")
    assert reports[-1][0] == "applied" and reports[-1][1].startswith("discarded")


# ---- review fixes: bases, superseded items, deleted scripts, real merges -------------
def test_a_tag_that_is_not_an_ancestor_of_head_gives_an_item_with_no_base(game):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('mine')\n")
    fake.dm[RUNTIME]["tag"] = "deadbeefdead"                  # a commit this repo lacks
    res = sync(game, fake)
    [it] = SE.open_items(SE.load(str(game)))
    assert it["based"] is False and it["base"] == ""
    # the branch sits on HEAD; only discard is offered
    assert git(game, "rev-parse", it["branch"] + "^") == git(game, "rev-parse", "HEAD")
    with pytest.raises(SE.EditsError, match="cannot tell which commit"):
        SE.answer(SimpleNamespace(store=_Store()), _proj(game), it["id"], "accept")
    assert res["hand_edits"] == ["src/server/Runtime.server.lua"]
    assert SE.status({"proj": _proj(game)})["proj"]["items"][0]["based"] is False


def test_scripts_pushed_from_different_commits_get_one_item_each_with_its_own_base(game):
    fake = HashStudio()
    sync(game, fake)
    first = git(game, "rev-parse", "HEAD")
    second = commit(game, "src/shared/Util.lua", "return {v = 2}\n")
    sync(game, fake)                                          # Util now tagged at `second`
    hand_edit(fake, RUNTIME, "print('a')\n")
    hand_edit(fake, UTIL, "return {v = 'hand'}\n")
    third = commit(game, "src/client/Runtime.client.lua", "print('c2')\n")
    sync(game, fake)
    items = SE.open_items(SE.load(str(game)))
    assert sorted(i["base"] for i in items) == sorted([first, second])
    for i in items:
        own = git(game, "diff", "--name-only", i["base"], i["branch"]).split()
        assert len(own) == 1 and own[0] in ("src/server/Runtime.server.lua", "src/shared/Util.lua")
    assert third


def test_an_item_is_superseded_when_studio_changes_again_or_the_edit_is_put_back(game):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('one')\n")
    sync(game, fake)
    [a] = SE.open_items(SE.load(str(game)))
    hand_edit(fake, RUNTIME, "print('two')\n")
    sync(game, fake)
    rec = SE.load(str(game))
    assert next(i for i in rec["items"] if i["id"] == a["id"])["state"] == "superseded"
    [b] = SE.open_items(rec)
    assert b["scripts"][0]["hash"] == G.fnv1a32_hex(b"print('two')\n")
    hand_edit(fake, RUNTIME, "print('server')\n")               # put back as pushed
    res = sync(game, fake)
    assert res["hand_edits"] == [] and SE.open_items(SE.load(str(game))) == []


def test_a_hand_edit_to_a_script_head_deleted_is_kept_and_exported(game):
    fake = HashStudio()
    sync(game, fake)
    pushed = git(game, "rev-parse", "HEAD")
    hand_edit(fake, RUNTIME, "print('keep me')\n")
    git(game, "rm", "-q", "src/server/Runtime.server.lua")
    git(game, "commit", "-q", "-m", "delete")
    res = sync(game, fake)
    assert RUNTIME in fake.dm and fake.dm[RUNTIME]["src"] == "print('keep me')\n"   # not deleted
    [it] = SE.open_items(SE.load(str(game)))
    assert it["scripts"][0]["gone"] is True and it["base"] == pushed
    assert git(game, "show", it["branch"] + ":src/server/Runtime.server.lua") == "print('keep me')"
    assert res["hand_edits"] == ["src/server/Runtime.server.lua"]
    # discarded: the next push deletes it as before
    SE.answer(SimpleNamespace(store=_Store()), _proj(game), it["id"], "discard",
              confirm=["src/server/Runtime.server.lua"])
    sync(game, fake)
    assert RUNTIME not in fake.dm
    # one whose commit cannot be found is kept and listed, never deleted
    fake2 = HashStudio()
    fake2.put(("ServerScriptService", "Old"), "Script", "print('x')\n", tag="deadbeefdead")
    fake2.dm[("ServerScriptService", "Old")]["p"] = "00000000"
    res = sync(game, fake2)
    assert ("ServerScriptService", "Old") in fake2.dm
    assert res["hand_edits_unmapped"] == ["ServerScriptService.Old"]


def _land(game, kind, branch):
    import tempfile
    P = SimpleNamespace(id="proj", profile=SimpleNamespace(workspace=str(game)))
    e = {"id": "pq-test", "kind": kind, "source": branch, "message": "Studio hand edits",
         "body": "", "command": "", "paths": []}
    with tempfile.TemporaryDirectory() as tmp:
        return prep_queue._apply_one(SimpleNamespace(), P, e, {"commit_timeout_seconds": 60},
                                     tmp)


def test_accept_and_merge_really_land_and_keep_heads_own_changes(game):
    fake = HashStudio()
    sync(game, fake)
    # Studio: the server script edited by hand; HEAD meanwhile changes the client script and
    # the server script's first line
    hand_edit(fake, RUNTIME, "print('server')\nprint('added in Studio')\n")
    commit(game, "src/client/Runtime.client.lua", "print('client 2')\n")
    sync(game, fake)
    [it] = SE.open_items(SE.load(str(game)))
    sha, note = _land(game, "branch", it["branch"])                # accept
    assert sha, note
    assert (game / "src/server/Runtime.server.lua").read_text(encoding="utf-8") == \
        "print('server')\nprint('added in Studio')\n"
    assert (game / "src/client/Runtime.client.lua").read_text(encoding="utf-8") == \
        "print('client 2')\n"                                       # HEAD's change kept
    git(game, "reset", "-q", "--hard", "HEAD~1")
    sha, note = _land(game, "merge", it["branch"])                 # merge: a merge commit
    assert sha, note
    assert len(git(game, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    assert (game / "src/client/Runtime.client.lua").read_text(encoding="utf-8") == \
        "print('client 2')\n"
    # merging again changes nothing: aborted, no half-open merge left behind
    assert _land(game, "merge", it["branch"])[0] == ""
    assert not (game / ".git" / "MERGE_HEAD").exists()
    assert git(game, "status", "--porcelain") == ""


def test_a_conflicting_merge_is_refused_and_leaves_the_checkout_clean(game):
    fake = HashStudio()
    sync(game, fake)
    hand_edit(fake, RUNTIME, "print('studio side')\n")
    commit(game, "src/server/Runtime.server.lua", "print('head side')\n")
    sync(game, fake)
    [it] = SE.open_items(SE.load(str(game)))
    sha, note = _land(game, "merge", it["branch"])
    assert sha is None and "stopped" in note
    assert not (game / ".git" / "MERGE_HEAD").exists()
    assert git(game, "status", "--porcelain") == ""


def test_one_projects_record_failing_never_blanks_the_others(game, monkeypatch):
    from foundry_coordinator import control
    _f, _r, it = _drift(game)
    good, bad = _proj(game), _proj(game)
    bad.id = "bad"
    real = SE.items_for
    monkeypatch.setattr(SE, "items_for", lambda P: (_ for _ in ()).throw(OSError("locked"))
                        if P is bad else real(P))
    fake = SimpleNamespace(c=SimpleNamespace(projects={"proj": good, "bad": bad}, store=_Store()))
    out = control.ControlChannel._studio_edits_status(fake)
    assert out["proj"]["items"][0]["id"] == it["id"]
    assert "cannot be read" in out["bad"]["error"]
    # the heartbeat raised the notice too (once)
    assert [e[3]["kind"] for e in fake.c.store.events] == ["studio_edits"]


def test_the_record_is_read_again_while_another_process_holds_it(game, monkeypatch):
    _drift(game)
    p = SE.record_path(str(game))
    real = open
    n = [0]

    def flaky(path, *a, **kw):
        if str(path) == p and n[0] < 3:
            n[0] += 1
            raise PermissionError("in use")
        return real(path, *a, **kw)
    monkeypatch.setattr("builtins.open", flaky)
    assert len(SE.load(str(game))["items"]) == 1 and n[0] == 3


def test_closed_items_are_trimmed_but_open_ones_never(game):
    def fill(rec):
        rec["items"] = [{"id": f"{k:08x}", "state": "done"} for k in range(SE.MAX_ITEMS + 30)]
        rec["items"].insert(0, {"id": "0pen0pen", "state": "open", "scripts": []})
    d = SE.update(str(game), fill)
    assert d["items"][0]["id"] == "0pen0pen"
    assert len([i for i in d["items"] if i["state"] == "done"]) == SE.MAX_ITEMS
