"""v0.181.347 (D60): on a Windows slot the lanes, Rojo and the gate's checkout and pipeline run
as a third, non-admin lanes account (slot.env's LANES_USER). Through the Git bash scripts with
stand-ins: foundry-slot push-check runs the push as that account only (the admin's doctor
refuses it on such a slot), the reseed never reaches that account's client and refuses a slot
with no lanes account before changing anything, slot-checkout keeps its marks in the state
folder that account may write, and each account keeps its own settings pull."""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401 (fixtures)
    BASH, WIN_DIR, _as_lanes, _lines, _me, _posix, _write, needs_bash, relay, slot)


@needs_bash
def test_push_check_runs_the_push_as_the_lanes_account_only(slot):
    root, log = slot["root"], slot["log"]
    (root / "work" / "Crash" / ".git").mkdir(parents=True)
    args = ("--place-id", "333", "--roblox-user", "42", "--push")
    # slot.env names another account (this is the admin): never pushed, the line says why
    r = slot["run"]("push-check", *args)
    assert r.returncode == 1
    assert _lines(r)[-1].startswith("FAIL push: not checked as ") and \
        _lines(r)[-1].endswith("run foundry-slot push-check as the lanes account slotlanes")
    assert not log("push.log")
    # and so does the admin's doctor with --sync mcp_push
    r = slot["run"]("doctor", "--project", "crash", "--sync", "mcp_push", "--push", *args[:4])
    assert r.returncode == 1 and any(x.startswith("FAIL push: not checked as") for x in _lines(r))
    assert "ok studio: running" in _lines(r) and not log("push.log")
    # as the lanes account: the relay, the probe, Rojo and the push; none of the admin's checks
    # (Studio's process, the project, the mirror, the place, HTTP and the account)
    _as_lanes(root, _me())
    log("proc.log")
    r = slot["run"]("push-check", *args)
    assert r.returncode == 0, r.stdout + r.stderr
    got = [x.split(":")[0] for x in _lines(r)]
    assert got == ["ok relay", "ok mcp", "ok sync", "ok push"], _lines(r)
    assert _lines(r)[-1].startswith("ok push: the slot's checkout was pushed to Studio")
    assert len(log("push.log")) == 1
    # its log goes to the state folder, the one the lanes account may write in the slot root
    assert (root / "state" / ".push-check.txt").exists()
    assert not (root / ".push-check.txt").exists()
    assert "RobloxStudio" not in " ".join(log("proc.log"))   # no process check of Studio
    # the real push is still gated: another account in Studio gets the dry run
    slot["mcp"](uid=99)
    r = slot["run"]("push-check", *args)
    assert "(no real push: Studio is not signed in as the owner)" in r.stdout
    assert all("--dry-run" in x for x in log("push.log"))
    for bad in (("--sync", "rojo2"), ("--account-only", "--roblox-user", "42")):
        assert slot["run"]("push-check", *bad).returncode == 2, bad
    # a slot.env with no lanes account (an older slot run by hand): push-check never pushes
    log("push.log")
    _as_lanes(root, "")
    r = slot["run"]("push-check", *args)
    assert r.returncode == 1 and _lines(r)[-1].startswith(
        "FAIL push: slot.env names no lanes account (LANES_USER)") and not log("push.log")


@needs_bash
def test_a_reseed_needs_the_lanes_account_and_its_state_folder(slot):
    root, log = slot["root"], slot["log"]
    good = (root / "slot.env").read_text(encoding="utf-8")
    old = "".join(x + "\n" for x in good.splitlines() if not x.startswith("LANES_"))
    _write(root / "slot.env", old)
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 1 and "names no lanes account (LANES_USER): run " \
        "install\\slot.ps1 -LanesUser <account>" in r.stderr
    # nothing changed: no lock taken, no mirror, no mark, no client asked
    assert (root / "slot.env").read_text(encoding="utf-8") == old
    assert not (root / "Other.git").exists() and not (root / "state" / ".reseeded").exists()
    assert not log("client.log") and not log("secrets.log")
    _write(root / "slot.env", good)
    (root / "state").rmdir()
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 1 and "no " in r.stderr and "/state (the lanes account's folder)" in r.stderr
    assert (root / "slot.env").read_text(encoding="utf-8") == good and not log("client.log")
    # a slot.env whose LANES_USER is no account name is never used
    (root / "state").mkdir()
    _write(root / "slot.env", good.replace("LANES_USER=slotlanes", "LANES_USER=a;b"))
    r = slot["run"]("status")
    assert r.returncode == 1 and "LANES_USER is not an account name" in r.stderr


@needs_bash
def test_the_reseed_never_reaches_the_lanes_accounts_client_or_profile(slot):
    """Review (pass 2): the admin's reseed ran the lanes account's client with APPDATA set to
    that account's profile (a file there could be a link the admin then wrote through). It now
    runs no client at all, as the admin or as the lanes account, and the slot.env it writes
    names no profile; the mark is a new file, never one written through."""
    root, log = slot["root"], slot["log"]
    script = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert "LANES_APPDATA" not in script and "client()" not in script
    for who in (None, _me()):
        if who:
            _as_lanes(root, who)
        r = slot["run"]("reseed", "--project", "other", "--game", "Other", APPDATA="C:/mine")
        assert r.returncode == 0, r.stdout + r.stderr
        assert not log("client.log") and not log("appdata.log")
        assert "LANES_APPDATA" not in (root / "slot.env").read_text(encoding="utf-8")
    # a mark the lanes account left as something else is replaced by a new empty file
    mark = root / "state" / ".reseeded"
    mark.unlink()
    _write(mark, "left by another account")
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0 and mark.read_bytes() == b""


@needs_bash
def test_slot_checkout_keeps_its_marks_in_the_state_folder(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    subprocess.run(["git", "--git-dir", str(root / "Crash.git"), "branch", "slot/T1", "main"],
                   check=True)
    (root / "relay").mkdir()
    _write(root / "relay" / "mcp-relay.json", "{}")
    lg = _posix(tmp_path / "logs")
    fr = _write(tmp_path / "fake-reopen", f'#!/usr/bin/env bash\necho reopen >> "{lg}/reopen.log"\n')
    env = {"FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_SLOT_NAP": "0",
           "FOUNDRY_MCP_RELAY_FILE": _posix(root / "relay" / "mcp-relay.json")}
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}

    def checkout(*extra):
        r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1", *extra],
                           capture_output=True, text=True, env={**e, **slot["env"], **env},
                           timeout=180)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout.strip().splitlines()[-1]
    assert checkout("--sync", "mcp_push").endswith("(sync mcp_push)")
    assert (root / "state" / ".foundry-sync").read_text(encoding="utf-8").strip() == "mcp_push"
    assert not (root / ".foundry-sync").exists()
    assert " OK" in checkout()                                    # back to Rojo
    assert not (root / "state" / ".foundry-sync").exists()


def test_the_scripts_name_the_new_verb_and_folder():
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert "foundry-slot push-check [--place-id <n>] [--roblox-user <id>] [--push]" in fs
    assert "usage() { sed -n '2,/^# Exit codes/p' \"$0\"; }" in fs
    co = (WIN_DIR / "slot-checkout").read_text(encoding="utf-8")
    assert 'STATE="$ROOT"; [ ! -d "$ROOT/state" ] || STATE="$ROOT/state"' in co
    assert 'FLAG="$STATE/.foundry-sync"' in co and 'RESEEDED="$STATE/.reseeded"' in co


from tests.test_slot_secrets import Fake, server  # noqa: E402,F401


@needs_bash
def test_each_account_keeps_its_own_settings_pull(server, tmp_path):
    """Review (pass 2): C:/Foundry/secrets (and its manifest's tag) is shared by a Windows
    slot's accounts, their settings files are not: the shared tag made the second account's pull
    "unchanged", and it kept no settings (or another project's). The wrapper sends the tag only
    after this account's own full pull for that project and slot."""
    import os
    import sys
    root = tmp_path / "slot"
    root.mkdir()
    key = tmp_path / "key.txt"
    key.write_text("fnd_test_slot_key_for_unit_tests\n", encoding="utf-8")
    sec = tmp_path / "secrets"

    def env_file(project):
        _write(root / "slot.env", f"FOUNDRY_SLOT=w\nFOUNDRY_PROJECT={project}\n"
                                  f"SLOT_PROJECT={project}\nFOUNDRY_URL={server.url}\n")

    def pull(account):
        home = tmp_path / account
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("FOUNDRY_", "SLOT_"))},
               "FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_DIR": _posix(Path(ROOT)),
               "FOUNDRY_PY": _posix(Path(sys.executable)), "FOUNDRY_SLOT_KEY_FILE": _posix(key),
               "FOUNDRY_SECRETS_DIR": _posix(sec), "USERPROFILE": str(home), "HOME": _posix(home)}
        r = subprocess.run([BASH, str(WIN_DIR / "slot-secrets")], capture_output=True, text=True,
                           env=env, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        return home / ".config" / "foundry-slot"
    env_file("crash")
    admin = pull("admin")
    assert server.seen[-1]["inm"] is None and (admin / "slot.env").is_file()
    lanes = pull("lanes")
    assert server.seen[-1]["inm"] is None and (lanes / "slot.env").is_file()
    # its own tag counts on its next pull, and the other account's too
    pull("lanes")
    assert server.seen[-1]["inm"]
    pull("admin")
    assert server.seen[-1]["inm"]
    # another project: a full pull for each account, whatever tag the folder holds
    env_file("other")
    pull("admin")
    assert server.seen[-1]["inm"] is None
    pull("lanes")
    assert server.seen[-1]["inm"] is None
    assert '"project": "other"' in (lanes / ".last-pull.json").read_text(encoding="utf-8")
    # the image's slot-secrets.py is unchanged (a Linux slot's image stays as it was)
    assert ".last-pull" not in (Path(ROOT) / "contrib/studio-slot/slot-secrets.py").read_text(
        encoding="utf-8")
