"""Slot upkeep (slotkeep.py): items 17, 18 and 19 of COORDINATOR_AUTOMATION_NEEDS. The
readings and the push run in a worker, never on the tick thread; the tick writes the events."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from foundry_coordinator import __version__, automation, board, slotkeep
from foundry_coordinator import slots as SL
from tests.coordinator.test_budget_policy import game

DF = """Filesystem     1024-blocks      Used Available Capacity Mounted on
/dev/sda2        229585956 181234532  36628208      84% /srv
"""


def world(tmp_path, monkeypatch, pct=84, version=__version__, push_rc=0):
    c, P, clk = game(tmp_path)
    P.profile.raw["slots"] = {
        "slot-1": {"container": "au-slot-1"},
        "slot-3": {"container": "au-slot-3", "host": "studio@192.0.2.117"}}
    ran = {"cmd": [], "push": []}

    def run(argv, timeout=60.0, stdout=None):
        line = " ".join(str(a) for a in argv)
        ran["cmd"].append(line)
        if "rev-parse --verify" in line:
            return 0, "a" * 40 + "\n"
        if " df " in f" {line} " or "df -P" in line:
            return 0, DF.replace("84%", f"{pct}%")
        if "__version__" in line:
            return 0, f'0123456789ab\n"{version}"\n'
        return 0, ""

    def git(cwd, *args, timeout=300, env=None):
        ran["push"].append(list(args))
        return subprocess.CompletedProcess(args, push_rc, stdout=b"" if push_rc == 0 else b"denied")
    monkeypatch.setattr(slotkeep, "_run", run)
    monkeypatch.setattr(SL, "_git", git)
    _host_commands_go_to(monkeypatch, run)
    return c, P, clk, ran


def _host_commands_go_to(monkeypatch, run):
    """What slots.py itself starts on the slot's host (the Foundry checkout after a push) goes to
    the same stand-in as slotkeep's own commands (v0.181.394)."""
    import types

    def sp_run(argv, **kw):
        if argv[0] == "git":                          # this machine's own checkout, only read
            return subprocess.run(argv, **kw)
        rc, out = run(argv)
        return subprocess.CompletedProcess(argv, rc, stdout=out.encode(), stderr=b"")
    fake = types.ModuleType("subprocess")             # slots.py's own, not every module's
    fake.__dict__.update(subprocess.__dict__)
    fake.run = sp_run
    monkeypatch.setattr(SL, "subprocess", fake)


def sync(target, args):
    target(*args)


def events(c, kind):
    return [json.loads(r["detail"]) for r in c.store.q(
        "SELECT detail FROM events WHERE kind=? ORDER BY id", (kind,))]


def rounds(c, P, clk, n=1):
    out = []
    for _ in range(n):
        slotkeep.tick(c, P, start=sync)      # starts the workers
        clk.advance(1)
        out += slotkeep.tick(c, P, start=sync)   # collects
    return out


def test_parse_df_and_the_bare_path():
    assert slotkeep.parse_df(DF) == {"pct": 84, "free_gb": 34.9, "total_gb": 219.0}
    assert slotkeep.parse_df("ssh: connect to host 192.0.2.117 port 22: timed out") is None
    assert slotkeep.bare_path({"au_push_url": "ssh://studio@h/srv/studio-slot/AnimalUprising.git"}) \
        == "/srv/studio-slot/AnimalUprising.git"
    assert slotkeep.bare_path({}) == ""


def test_replay_a_full_slot_disk_raises_one_alert_a_day(tmp_path, monkeypatch):
    """2026-11-21: the slots stood at 84% / 80% / 77% and nobody was told."""
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=84)
    out = rounds(c, P, clk)
    alerts = [e for e in events(c, "operator_notice") if e.get("kind") == "slot_disk"]
    assert sorted(a["slot"] for a in alerts) == ["slot-1", "slot-3"]
    a = alerts[0]
    assert a["alert_class"] == "watch" and a["title"].endswith("disk 84% full")
    assert "34.9 GB free of 219.0 GB; alert at 80%" in a["text"]
    # read again every ten minutes, alerted once a day
    for _ in range(6):
        clk.advance(601)
        rounds(c, P, clk)
    assert len([e for e in events(c, "operator_notice") if e.get("kind") == "slot_disk"]) == 2
    clk.advance(24 * 3600)
    rounds(c, P, clk)
    assert len([e for e in events(c, "operator_notice") if e.get("kind") == "slot_disk"]) == 4
    # the limit is a setting; 0 = no alert
    c2, P2, clk2, _ = world(tmp_path / "b", monkeypatch, pct=84)
    automation.set_live(P2, "slot_disk_alert_pct", 90)
    rounds(c2, P2, clk2)
    automation.set_live(P2, "slot_disk_alert_pct", 0)
    clk2.advance(601)
    rounds(c2, P2, clk2)
    assert [e for e in events(c2, "operator_notice") if e.get("kind") == "slot_disk"] == []


def test_an_idle_remote_slot_gets_the_main_branch_every_few_hours(tmp_path, monkeypatch):
    """FIN-4a and BAL-2e3: a lane's first push to a slot took over 30 minutes because the
    slot's copy had nothing committed since its last lane."""
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=40)
    rounds(c, P, clk)
    # the remote slot only: a local slot has no copy to push to
    assert len(ran["push"]) == 1
    args = ran["push"][0]
    assert args[:3] == ["push", "-q", "--force"] and args[-1] == "a" * 40 + ":refs/heads/slot/_keep"
    # v0.181.306: the game's own mirror (this test project's id is "game"; AU's stays
    # AnimalUprising.git)
    assert args[3:5] == ["--", "ssh://studio@192.0.2.117/srv/studio-slot/game.git"]
    [e] = events(c, "slot_kept_fresh")
    assert e["slot"] == "slot-3" and e["head"] == "a" * 12 and "while it was idle" in e["text"]
    # not again until slot_keep_fresh_hours have passed
    for _ in range(5):
        clk.advance(601)
        rounds(c, P, clk)
    assert len(ran["push"]) == 1
    clk.advance(4 * 3600)
    rounds(c, P, clk)
    assert len(ran["push"]) == 2
    # 0 = never
    automation.set_live(P, "slot_keep_fresh_hours", 0)
    clk.advance(9 * 3600)
    rounds(c, P, clk)
    assert len(ran["push"]) == 2


def test_a_slot_with_a_lane_or_a_held_lock_is_not_pushed_to(tmp_path, monkeypatch):
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=40)
    c.store.add_track("game", "fin4a", "parallel", str(tmp_path / "wt"), "track/fin4a", "a" * 40,
                      ["studio"], ["T1"], "victor", state="running", data={"slot": "slot-3"})
    assert not slotkeep.idle(c, P, "slot-3") and slotkeep.idle(c, P, "slot-1")
    rounds(c, P, clk)
    assert ran["push"] == []
    assert slotkeep.view(c, P)["slot-3"]["disk_pct"] == 40    # it is still read


def test_a_failed_push_is_an_event_and_is_tried_again(tmp_path, monkeypatch):
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=40, push_rc=1)
    rounds(c, P, clk)
    [e] = events(c, "slot_keep_failed")
    assert e["slot"] == "slot-3" and e["error"] == "denied"
    assert c.store.meta("slot_fresh:game:slot-3") in (None, "")
    clk.advance(601)
    rounds(c, P, clk)
    assert len(ran["push"]) == 2


def test_nothing_runs_on_the_tick_thread_and_one_worker_per_slot(tmp_path, monkeypatch):
    c, P, clk, ran = world(tmp_path, monkeypatch)
    started = []
    slotkeep.tick(c, P, start=lambda target, args: started.append((target, args)))
    assert len(started) == 2 and ran["cmd"] == []             # nothing was run by the tick
    for _ in range(5):                                        # workers not done: none added
        clk.advance(700)
        slotkeep.tick(c, P, start=lambda target, args: started.append((target, args)))
    assert len(started) == 2
    for target, args in started:
        target(*args)
    state = c._slotkeep[P.id]
    boxes = [st["box"] for st in state.values()]
    assert len(boxes) == 2 and all("done" in b for b in boxes) and ran["cmd"]
    slotkeep.tick(c, P, start=lambda target, args: None)      # collected, and asked again
    assert not any(st.get("box") is b for st in state.values() for b in boxes)
    # a command that blows up leaves a finished, empty result
    box: dict = {}
    monkeypatch.setattr(slotkeep, "read_disk", lambda slot: 1 / 0)
    slotkeep._work({"container": "x"}, {}, box)
    assert "ZeroDivisionError" in box["error"] and "done" in box


def test_the_board_shows_each_slots_disk_version_and_a_version_that_differs(tmp_path, monkeypatch):
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=77, version="0.181.117")
    rounds(c, P, clk)
    v = slotkeep.view(c, P)
    assert v["slot-3"]["disk_pct"] == 77 and v["slot-3"]["foundry"] == "0.181.117"
    assert v["slot-3"]["behind"] == f"runs v0.181.117, this coordinator v{__version__}"
    assert v["slot-3"]["fresh_hours"] == 0.0 and "fresh_hours" not in v["slot-1"]
    b = board.build(c, P)
    seat = next(s for s in b["seats"] if s["seat"] == "slot-3")
    assert seat["upkeep"].startswith("disk 77%, Foundry v0.181.117 (differs: runs v0.181.117")
    assert "slot-3" in board.text(b) and "disk 77%" in board.text(b)
    # the same version: nothing "differs"
    c2, P2, clk2, _ = world(tmp_path / "b", monkeypatch, pct=10)
    rounds(c2, P2, clk2)
    assert "behind" not in slotkeep.view(c2, P2)["slot-1"]


def test_the_push_sends_the_files_that_are_running_not_only_the_last_commit(tmp_path):
    """Item 19: a deploy by copy left the deploy checkout's files ahead of its HEAD, and the
    slots ran the old commit until somebody committed a "deploy snapshot" by hand."""
    root = str(tmp_path / "foundry")
    os.makedirs(os.path.join(root, "pkg"))

    def git(*a):
        return subprocess.run(["git", "-C", root, *a], capture_output=True, text=True, check=True,
                              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
                              ).stdout.strip()
    git("init", "-q")
    for name, text in (("pkg/__init__.py", "__version__ = '1'\n"), ("pkg/a.py", "A = 1\n"),
                       ("README.md", "x\n"), (".gitignore", "*.sqlite\n")):
        with open(os.path.join(root, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    head = git("rev-parse", "HEAD")
    assert SL.foundry_snapshot(root) == (head, "")            # clean: the commit itself
    # a deploy by copy: a changed file, a new module, a state file and a stray folder
    for name, text in (("pkg/a.py", "A = 2\n"), ("pkg/new.py", "N = 1\n"),
                       ("state.sqlite", "db"), ("notes/secret.txt", "s")):
        os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
        with open(os.path.join(root, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    before = git("status", "--porcelain")
    sha, note = SL.foundry_snapshot(root)
    assert sha != head and git("rev-parse", f"{sha}^") == head
    files = git("ls-tree", "-r", "--name-only", sha).splitlines()
    assert "pkg/new.py" in files and "state.sqlite" not in files
    assert "notes/secret.txt" not in files                     # only the code packages' new files
    assert git("show", f"{sha}:pkg/a.py") == "A = 2"
    assert "1 changed, 1 new" in note and "notes/secret.txt" in note
    # nothing about the checkout moved
    assert git("rev-parse", "HEAD") == head and git("status", "--porcelain") == before


def test_save_dirty_copies_the_list_and_the_files_and_changes_nothing(tmp_path, monkeypatch):
    calls = []

    def run(argv, timeout=60.0, stdout=None):
        line = " ".join(str(a) for a in argv)
        calls.append(line)
        if "tar --null" in line:
            stdout.write(b"TAR")
            return 0, ""
        if "ls-files" in line:
            return 0, "docs/evidence/X/a.png\nscratch.blend\n"
        return 0, ""
    monkeypatch.setattr(slotkeep, "_run", run)
    got = slotkeep.save_dirty({"container": "au-slot-1"}, "/home/studio/work/blender",
                              str(tmp_path / "save"))
    assert got["files"] == 2
    assert open(got["list"], encoding="utf-8").read() == "docs/evidence/X/a.png\nscratch.blend\n"
    assert open(got["tar"], "rb").read() == b"TAR"
    assert not any("checkout" in c and "sparse" in c or " clean" in c or " reset" in c for c in calls)
    # nothing dirty: a list, no tar
    monkeypatch.setattr(slotkeep, "_run", lambda argv, timeout=60.0, stdout=None: (0, ""))
    got = slotkeep.save_dirty({"container": "au-slot-1"}, "/x", str(tmp_path / "save2"))
    assert got == {"files": 0, "list": got["list"], "tar": ""}
    # a slot that cannot be reached is an error, never an empty save
    monkeypatch.setattr(slotkeep, "_run", lambda argv, timeout=60.0, stdout=None: (255, "no route"))
    with pytest.raises(RuntimeError):
        slotkeep.save_dirty({"container": "au-slot-1"}, "/x", str(tmp_path / "save3"))


def test_cli_sparse_saves_first_and_refuses_without_yes(tmp_path, monkeypatch, capsys):
    from foundry_coordinator import cli
    c, P, clk, ran = world(tmp_path, monkeypatch)
    did = []
    monkeypatch.setattr(slotkeep, "checkouts", lambda slot: ["/home/studio/work/AnimalUprising",
                                                             "/home/studio/work/blender"])
    monkeypatch.setattr(slotkeep, "save_dirty", lambda slot, co, dest: (
        did.append(("save", co)), {"files": 3, "list": dest + "/l.txt", "tar": dest + "/t.tar"})[1])
    monkeypatch.setattr(slotkeep, "sparse", lambda slot, co: (did.append(("sparse", co)), "1.2G")[1])
    args = type("A", (), {"project": "game", "kcmd": "sparse", "slot": "slot-1", "yes": False})()
    assert cli._slot_keep_cmd(c, args) == 2 and did == []
    assert "--yes" in capsys.readouterr().out
    args.yes = True
    assert cli._slot_keep_cmd(c, args) == 0
    # only the Blender checkouts are made sparse, each saved first
    assert did == [("save", "/home/studio/work/blender"), ("sparse", "/home/studio/work/blender")]
    out = capsys.readouterr().out
    assert "3 file(s) saved" in out and "1.2G" in out


def test_the_settings_are_in_the_schema():
    from foundry_automation import schema
    for k, d in (("slot_keep_fresh_hours", 4), ("slot_disk_alert_pct", 80)):
        assert schema.AUTOMATION_DEFAULTS[k] == d and schema._AUTO_DESC[k]
        assert schema.find_field(f"automation.{k}") is not None


# ------------------------------------------------------------------ v0.181.300
# B4 the image a slot runs, B3 an idle slot gets the deployed Foundry, the host's lease.

IMAGE_OUT = ("IMAGE_ID=sha256:abc\nIMAGE_RELEASE=0.181.300\nIMAGE_CREATED=2026-12-12T03:04:05.1Z\n"
             "IMAGE_PENDING=v0.181.301\n")


def world2(tmp_path, monkeypatch, version=__version__, image=IMAGE_OUT, checkout_rc=0,
           checkout_out="cafecafecafe\n"):
    """world() plus the image reading and the Foundry checkout on the host."""
    c, P, clk, ran = world(tmp_path, monkeypatch, pct=40, version=version)
    inner = slotkeep._run

    def run(argv, timeout=60.0, stdout=None):
        line = " ".join(str(a) for a in argv)
        if "org.foundry.release" in line:
            ran["cmd"].append(line)
            return 0, image
        if "checkout -q --force --detach FETCH_HEAD" in line:
            ran["cmd"].append(line)
            return checkout_rc, checkout_out
        return inner(argv, timeout, stdout)
    monkeypatch.setattr(slotkeep, "_run", run)

    _host_commands_go_to(monkeypatch, run)
    monkeypatch.setattr(SL, "foundry_snapshot", lambda root: ("cafe" * 10, ""))
    return c, P, clk, ran


def test_the_image_a_slot_runs_is_read_and_reaches_the_board_and_the_heartbeat(tmp_path, monkeypatch):
    assert slotkeep.parse_image(IMAGE_OUT) == {"image": "0.181.300",
                                               "image_created": "2026-12-12T03:04:05",
                                               "image_pending": "v0.181.301"}
    # an image built before the label: read, but no release
    assert slotkeep.parse_image("IMAGE_ID=sha256:x\nIMAGE_RELEASE=<no value>\n")["image"] == ""
    assert slotkeep.parse_image("Error: No such object: studio-slot") == {}
    s = SL.configured(type("P", (), {"raw": {"slots": {"slot-3": {
        "container": "au-slot-3", "host": "studio@192.0.2.117"}}}})())["slot-3"]
    script = slotkeep.image_script(s)
    assert "docker inspect -f '{{.Image}}' au-slot-3" in script
    assert '{{index .Config.Labels "org.foundry.release"}}' in script
    assert "/srv/studio-slot/slot.env" in script and "foundry/studio-slot:$t" in script
    c, P, clk, ran = world2(tmp_path, monkeypatch)
    rounds(c, P, clk)
    v = slotkeep.view(c, P)
    assert v["slot-3"]["image"] == "0.181.300" and v["slot-3"]["image_pending"] == "v0.181.301"
    assert v["slot-3"]["image_created"] == "2026-12-12T03:04:05"
    assert "image v0.181.300 (v0.181.301 built, switches at the next idle)" in slotkeep.words(v["slot-3"])
    # the remote slot's image is read over its ssh, the local one with docker here
    assert any(l.startswith("ssh") and "org.foundry.release" in l for l in ran["cmd"])
    assert any(l.startswith("docker inspect") and "au-slot-1" in l for l in ran["cmd"])
    # the coordinator heartbeat's slots block carries them to the router's Fleet
    from foundry_coordinator.control import ControlChannel
    st = ControlChannel._track_status_of(type("X", (), {"c": c, "store": c.store, "clock": c.clock})(),
                                  type("TM", (), {"status": lambda self, P: {"tracks": []},
                                                  "main_of": lambda self, P: P})(), P)
    assert st["slots"]["slot-3"]["image"] == "0.181.300"
    assert st["slots"]["slot-3"]["image_pending"] == "v0.181.301"
    # a Windows slot has no image to read
    assert slotkeep.read_image({"os": "windows", "host": "me@h"}) == {}


def test_an_idle_slot_with_an_older_foundry_gets_the_deployed_one(tmp_path, monkeypatch):
    """B3: slot-1 stayed on v0.181.276 for a week: only a gate moved a slot's Foundry."""
    c, P, clk, ran = world2(tmp_path, monkeypatch, version="0.181.276")
    rounds(c, P, clk)
    deploy = [a for a in ran["push"] if a[-1].endswith(":refs/heads/deploy")]
    assert deploy and deploy[0][3] == "ssh://studio@192.0.2.117/srv/studio-slot/foundry.git"
    co = [l for l in ran["cmd"] if "checkout -q --force --detach FETCH_HEAD" in l]
    # the host checks again that nothing runs there before the checkout moves
    assert co and "slot-busy.*" in co[0] and "pgrep -f" in co[0] and "exit 75" in co[0]
    assert "flock -w 60 9" in co[0]
    [e] = events(c, "slot_foundry_updated")
    assert e["slot"] == "slot-3" and e["from"] == "0.181.276" and "while it was idle" in e["text"]
    # at most once an hour
    for _ in range(4):
        clk.advance(601)
        rounds(c, P, clk)
    assert len([a for a in ran["push"] if a[-1].endswith(":refs/heads/deploy")]) == 1
    clk.advance(3600)
    rounds(c, P, clk)
    assert len([a for a in ran["push"] if a[-1].endswith(":refs/heads/deploy")]) == 2
    # the same version as this coordinator: nothing sent
    c2, P2, clk2, ran2 = world2(tmp_path / "b", monkeypatch)
    rounds(c2, P2, clk2)
    assert not any(a[-1].endswith(":refs/heads/deploy") for a in ran2["push"])


def test_never_while_a_track_or_a_lock_holds_the_slot_and_the_host_gets_a_lease(tmp_path, monkeypatch):
    c, P, clk, ran = world2(tmp_path, monkeypatch, version="0.181.276")
    c.store.acquire([SL.LOCK_PREFIX + "slot-3"], "game", "AS-J05")
    rounds(c, P, clk)
    assert not any(a[-1].endswith(":refs/heads/deploy") for a in ran["push"])
    assert events(c, "slot_foundry_updated") == []
    me = slotkeep.owner_id("game")
    lease = [l for l in ran["cmd"] if "slot-busy.lease" in l]
    assert lease and "until=" in lease[-1] and "+ 1500" in lease[-1] and "holds slot-3" in lease[-1]
    assert f"/srv/studio-slot/slot-busy.lease.{me}" in lease[-1] and f"owner=" in lease[-1]
    # free again: only this coordinator's own lease goes; gate markers are never touched here
    c.store.release("game", "AS-J05")
    clk.advance(601)
    rounds(c, P, clk)
    gone = [l for l in ran["cmd"] if "slot-busy.lease" in l and "FETCH_HEAD" not in l][-1]
    assert f"rm -f /srv/studio-slot/slot-busy.lease.{me}" in gone
    assert "slot-busy.gate" not in gone and "mmin" not in gone and "*" not in gone
    assert len(events(c, "slot_foundry_updated")) == 1
    # a local slot gets no lease (no host)
    assert not any("slot-busy" in l and "au-slot-1" in l for l in ran["cmd"])


def test_a_busy_host_or_a_failed_push_is_retried_and_only_a_failure_is_an_event(tmp_path, monkeypatch):
    c, P, clk, ran = world2(tmp_path, monkeypatch, version="0.181.276", checkout_rc=75,
                            checkout_out="BUSY: slot-busy.gate\n")
    rounds(c, P, clk)
    assert events(c, "slot_foundry_updated") == [] and events(c, "slot_foundry_update_failed") == []
    clk.advance(601)
    rounds(c, P, clk)                                  # busy is not a try: asked again next round
    assert len([l for l in ran["cmd"] if "FETCH_HEAD" in l]) == 2
    c2, P2, clk2, ran2 = world2(tmp_path / "b", monkeypatch, version="0.181.276", checkout_rc=1,
                                checkout_out="fatal: not a git repository")
    rounds(c2, P2, clk2)
    [e] = events(c2, "slot_foundry_update_failed")
    assert "not a git repository" in e["error"] and "the next gate sends it" in e["text"]


def test_cli_image_and_foundry_run_only_on_an_idle_remote_slot(tmp_path, monkeypatch, capsys):
    from foundry_coordinator import cli
    c, P, clk, ran = world2(tmp_path, monkeypatch, version="0.181.276")
    calls = []

    def sp_run(argv, **kw):
        calls.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 3, stdout=b"slot-3 is busy (gate X): will switch at the next idle", stderr=b"")
    args = type("A", (), {"project": "game", "kcmd": "image", "slot": "slot-3", "yes": False,
                          "version": ""})()
    assert cli._slot_keep_cmd(c, args) == 2 and "--yes" in capsys.readouterr().out
    args.yes = True
    c.store.acquire([SL.LOCK_PREFIX + "slot-3"], "game", "AS-J05")
    import subprocess as real_sp
    monkeypatch.setattr(real_sp, "run", sp_run)
    assert cli._slot_keep_cmd(c, args) == 1 and calls == []
    assert "busy" in capsys.readouterr().out
    c.store.release("game", "AS-J05")
    assert cli._slot_keep_cmd(c, args) == 0              # 3 = built, switches at the next idle
    assert calls and calls[-1].startswith("ssh") and "foundry-slot update --version " + __version__ in calls[-1]
    assert "--root /srv/studio-slot" in calls[-1]
    assert "will switch at the next idle" in capsys.readouterr().out
    args.slot = "slot-1"                                   # a local slot has none
    assert cli._slot_keep_cmd(c, args) == 2



def test_a_coordinator_removes_only_its_own_lease(tmp_path, monkeypatch):
    """Review 2: a second project on the slot, or a standby junction's coordinator, saw the slot
    free and removed the active coordinator's lease (and a live gate marker older than 15 min)."""
    import socket
    monkeypatch.setattr(socket, "gethostname", lambda: "ws pc/1")
    a, b = slotkeep.owner_id("game"), slotkeep.owner_id("other")
    assert a != b and a == "ws_pc_1-game" and "/" not in a
    monkeypatch.setattr(socket, "gethostname", lambda: "junction-2")
    assert slotkeep.owner_id("game") != a                   # the standby junction: another owner
    seen = []
    monkeypatch.setattr(slotkeep, "_run", lambda argv, timeout=60.0, stdout=None: (seen.append(" ".join(argv)), (0, ""))[1])
    slot = {"id": "slot-3", "host": "studio@192.0.2.117", "container": "studio-slot",
            "foundry_host_dir": "/srv/studio-slot/foundry"}
    assert slotkeep.lease(slot, True, "game holds slot-3", a)
    assert slotkeep.lease(slot, False, "", b)
    assert f"slot-busy.lease.{a}" in seen[0] and f"slot-busy.lease.{b}" in seen[1]
    assert f"slot-busy.lease.{a}" not in seen[1] and "slot-busy.gate" not in seen[1]
    # written whole (temp file, then rename): a reader never sees half a lease
    assert "mv -f" in seen[0]
