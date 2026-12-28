"""v0.181.306 (Roblox game factory plan 1.9): slots for any game. A slot's game mirror is
game_push_url (au_push_url still read and still written), a slot configured by hand gets the
project's folder name, the Blender slot script clones the project's mirror, and the slot image
carries GAME_* names and SLOT_PROJECT (AU_* still set and read)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from foundry_coordinator import slots as SL

ROOT = Path(__file__).resolve().parents[2]
SLOT_DIR = ROOT / "contrib" / "studio-slot"


def _prof(pid, slots):
    return SimpleNamespace(id=pid, raw={"slots": slots})


def test_a_hand_configured_slot_gets_the_projects_folder():
    got = SL.configured(_prof("crash", {"s1": {"container": "c", "host": "studio@10.0.0.9"}}))
    s = got["s1"]
    assert s["game_push_url"] == "ssh://studio@10.0.0.9/srv/studio-slot/crash.git"
    assert s["au_push_url"] == s["game_push_url"]                  # both names, one value
    assert s["repo"] == "/home/studio/work/crash"
    win = SL.configured(_prof("crash", {"w": {"host": "v@10.0.0.8", "os": "windows"}}))["w"]
    assert win["game_push_url"] == "v@10.0.0.8:C:/Foundry/studio-slot/crash.git"


def test_au_slots_keep_their_values():
    au = SL.configured(_prof("animaluprising", {"s1": {"container": "c", "host": "studio@h"}}))
    s = au["s1"]
    assert s["au_push_url"] == "ssh://studio@h/srv/studio-slot/AnimalUprising.git"
    assert s["repo"] == "/home/studio/work/AnimalUprising"
    # a written old key wins, and so does a written repo
    old = SL.configured(_prof("crash", {"s1": {"container": "c", "host": "studio@h",
                                               "au_push_url": "ssh://x/y.git",
                                               "repo": "/r"}}))["s1"]
    assert old["game_push_url"] == "ssh://x/y.git" and old["repo"] == "/r"
    assert SL.game_push_url({"game_push_url": "a", "au_push_url": "b"}) == "a"
    assert SL.game_push_url({"au_push_url": "b"}) == "b" and SL.game_push_url({}) == ""
    local = SL.configured(_prof("crash", {"s1": {"container": "c"}}))["s1"]
    assert local["game_push_url"] == "" and local["au_push_url"] == ""


def test_the_slot_run_takes_the_new_flag_and_the_old_one(monkeypatch):
    slot = {"id": "s1", "container": "c", "repo": "/r", "foundry": "/f", "host": "studio@h",
            "game_push_url": "ssh://studio@h/srv/studio-slot/crash.git"}
    argv = SL.wrap_pipeline(slot, ["pipeline", "--repo", "W"], "W", "T1", "abc")
    # sent as the old flag name, which every release takes
    assert argv[argv.index("--au-push-url") + 1] == slot["game_push_url"]
    seen = []
    monkeypatch.setattr(SL, "run", lambda a: seen.append(a) or 0)
    base = ["run", "--container", "c", "--slot-repo", "/r", "--worktree", "W", "--task", "T1",
            "--head", "abc"]
    assert SL.main(argv[argv.index("run"):]) == 0
    assert seen[-1].game_push_url == slot["game_push_url"]
    assert SL.main(base + ["--game-push-url", "ssh://new", "--", "x"]) == 0
    assert seen[-1].game_push_url == "ssh://new"
    # an older coordinator's command still works
    assert SL.main(base + ["--au-push-url", "ssh://old", "--", "x"]) == 0
    assert seen[-1].game_push_url == "ssh://old"


def test_the_lune_cache_is_exported_under_both_names():
    txt = SL.lune_cache_export("/x/y", game=True)
    assert "export AU_LUNE_CACHE_DIR=/x/y GAME_LUNE_CACHE_DIR=/x/y" in txt


def test_blender_slot_script_clones_the_projects_mirror():
    from foundry_coordinator import slot_blender as SB
    au = SB.remote_script("wt", 5, 0, ["-b"])
    assert "git clone -q --shared /work/AnimalUprising" in au      # the default: AU, as before
    crash = SB.remote_script("wt", 5, 0, ["-b"], source="/work/crash")
    assert "git clone -q --shared /work/crash" in crash and "/work/AnimalUprising" not in crash


def test_slot_keeper_reads_the_new_key():
    from foundry_coordinator import slotkeep
    assert slotkeep.bare_path({"game_push_url": "ssh://studio@h/srv/studio-slot/crash.git"}) \
        == "/srv/studio-slot/crash.git"
    assert slotkeep.bare_path({"au_push_url": "ssh://studio@h/srv/studio-slot/A.git"}) \
        == "/srv/studio-slot/A.git"


def test_the_slot_image_carries_game_names_and_the_project():
    for f in ("docker-compose.yml", "proxmox/docker-compose.yml"):
        t = (SLOT_DIR / f).read_text(encoding="utf-8")
        assert 'AU_LOCK_DIR: "/home/studio/locks"' in t                # AU_* still set
        assert 'GAME_LOCK_DIR: "/home/studio/locks"' in t and "SLOT_PROJECT:" in t, f
    pc = (SLOT_DIR / "proxmox/docker-compose.yml").read_text(encoding="utf-8")
    assert 'GAME_SOURCE: "/work/${SLOT_GAME:-AnimalUprising}"' in pc
    for f in ("entrypoint.sh", "slot-checkout.sh"):
        t = (SLOT_DIR / f).read_text(encoding="utf-8")
        assert '_p="${SLOT_PROJECT:-${FOUNDRY_PROJECT:-}}"' in t, f
        assert 'AU_SOURCE="${GAME_SOURCE:-${AU_SOURCE:-/work/$GAME_NAME}}"' in t, f
    assert "GAME_CHECKOUT" in (SLOT_DIR / "rojo-seed.sh").read_text(encoding="utf-8")
    host = (SLOT_DIR / "proxmox/setup-host.sh").read_text(encoding="utf-8")
    assert "settings.game_push_url" in host and "settings.au_push_url" in host
    assert "$env:SLOT_PROJECT = $project" in (ROOT / "install/slot.ps1").read_text(encoding="utf-8")


def test_the_slot_image_release_is_this_one():
    from foundry_router import fleet
    assert fleet.SLOT_IMAGE_RELEASE >= "0.181.306"      # 0.181.308 moved it again


def test_the_old_au_push_url_flag_still_parses():
    from foundry_coordinator import slots as SL
    seen = {}
    real = SL.run
    try:
        SL.run = lambda a: seen.setdefault("a", a) and 0
        SL.main(["run", "--container", "c", "--slot-repo", "/r", "--worktree", "C:/w",
                 "--task", "T", "--head", "h", "--host", "studio@h",
                 "--au-push-url", "ssh://h/old.git", "pipeline"])
    finally:
        SL.run = real
    assert seen["a"].game_push_url == "ssh://h/old.git"


# -- review fixes (v0.181.306) ---------------------------------------------------------------

def test_the_game_folder_follows_the_push_url_like_the_slot_host():
    from foundry_coordinator import slots as SL
    assert SL.game_folder("crash", "ssh://h/srv/studio-slot/CrashCourse.git") == "CrashCourse"
    assert SL.game_folder("crash", "h:C:/Foundry/studio-slot/CrashCourse.git") == "CrashCourse"
    assert SL.game_folder("crash", "ssh://h/srv/studio-slot/bad name.git") == "crash"
    assert SL.game_folder("crash", "") == "crash"
    assert SL.game_folder("animaluprising", "") == "AnimalUprising"
    prof = SimpleNamespace(id="crash", raw={"slots": {"slot-2": {
        "container": "c", "host": "studio@h",
        "game_push_url": "ssh://studio@h/srv/studio-slot/CrashCourse.git"}}})
    assert SL.configured(prof)["slot-2"]["repo"] == "/home/studio/work/CrashCourse"


def test_the_pipeline_still_sends_the_old_flag_name():
    from foundry_coordinator import slots as SL
    argv = SL.wrap_pipeline({**SL.DEFAULTS, "host": "studio@h", "container": "c", "repo": "/r",
                             "au_push_url": "ssh://h/g.git"}, [], "C:/t", "T", "h")
    assert "--au-push-url" in argv and "--game-push-url" not in argv
    assert argv[argv.index("--au-push-url") + 1] == "ssh://h/g.git"


def test_the_lune_export_adds_the_game_name_only_for_another_game():
    from foundry_coordinator import slots as SL
    au = SL.lune_cache_export("/c")
    assert "GAME_LUNE_CACHE_DIR" not in au and "export AU_LUNE_CACHE_DIR=/c; fi" in au
    other = SL.lune_cache_export("/c", game=True)
    assert "export AU_LUNE_CACHE_DIR=/c GAME_LUNE_CACHE_DIR=/c; fi" in other


def test_the_blender_command_takes_both_flag_names():
    import argparse
    from foundry_coordinator import slot_blender as SB
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    SB.add_parser(sub)
    for flag in ("--game-push-url", "--au-push-url"):
        a = p.parse_args(["blender", flag, "ssh://h/g.git", "x.py"])
        assert a.au_push_url == "ssh://h/g.git"
