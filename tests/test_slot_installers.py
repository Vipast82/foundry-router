"""The slot installers (contrib/studio-slot/proxmox/setup-host.sh, install/slot.ps1) and the slot
image's scripts: repair without a code, the project's own game mirror, several slots on one host,
the Windows key re-sync. Text and syntax checks (the installers run on a VM), plus unit tests of
the Python pieces."""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import types

import pytest

from tests.stand_in import stand_in


ROOT = pathlib.Path(__file__).resolve().parents[1]
SLOT = ROOT / "contrib" / "studio-slot"
SETUP = SLOT / "proxmox" / "setup-host.sh"


def text(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


def _gnu_bash() -> str:
    exe = shutil.which("bash") or ""
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return exe if r.returncode == 0 and b"GNU bash" in (r.stdout or b"") else ""


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
@pytest.mark.parametrize("script", ["contrib/studio-slot/proxmox/setup-host.sh",
                                    "contrib/studio-slot/proxmox/foundry-slot.sh",
                                    "contrib/studio-slot/proxmox/create-slot-lxc.sh",
                                    "contrib/studio-slot/entrypoint.sh",
                                    "contrib/studio-slot/slot-checkout.sh",
                                    "contrib/studio-slot/lane-agent.sh",
                                    "install/git-server.sh", "install/create-git-lxc.sh"])
def test_the_slot_scripts_parse(script):
    r = subprocess.run([_gnu_bash(), "-n", str(ROOT / script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("script", ["contrib/studio-slot/proxmox/setup-host.sh",
                                    "contrib/studio-slot/proxmox/foundry-slot.sh",
                                    "contrib/studio-slot/proxmox/create-slot-lxc.sh",
                                    "contrib/studio-slot/Dockerfile",
                                    "contrib/studio-slot/entrypoint.sh",
                                    "contrib/studio-slot/slot-checkout.sh", "install/workstation.sh",
                                    "install/junction/junction-entrypoint.sh", "install/pins.env",
                                    "install/git-server.sh", "install/create-git-lxc.sh"])
def test_shell_files_keep_lf_line_endings(script):
    assert b"\r\n" not in (ROOT / script).read_bytes()


def test_no_installer_assumes_a_private_router_address():
    for p in ("contrib/studio-slot/proxmox/setup-host.sh", "install/workstation.sh",
              "install/workstation.ps1", "install/slot.ps1", "install/junction/docker-compose.yml",
              "install/junction/junction-entrypoint.sh", "install/create-workstation-lxc.sh",
              "contrib/studio-slot/proxmox/create-slot-lxc.sh", "install/git-server.sh",
              "install/create-git-lxc.sh"):
        t = text(ROOT / p)
        assert "192.168.0.112" not in t, p
    # asked for (no default) when not given
    assert 'read -r -p "Foundry router address (e.g.' in text(SETUP)
    assert '[ -n "$ROUTER" ] || die "no router address' in text(SETUP)


def test_setup_host_repairs_an_enrolled_slot_without_a_code():
    t = text(SETUP)
    assert "--repair) MODE=repair" in t and "--reenrol|--reenroll) MODE=enrol" in t
    assert '"/v1/foundry/secrets/enrollment"' in t
    # the router address and fingerprint come from the slot's own slot.env
    assert 'ROUTER="$(envget "$ENR_ROOT" FOUNDRY_URL)"' in t
    # the key is only (re)written on an enrolment, and a re-enrolment restarts a running slot
    assert 'if [ "$REPAIR" = 0 ]; then\n    py write-key' in t
    assert 'if [ "$KEYS_CHANGED" = 1 ] && [ "$WAS_RUNNING" = 1 ]; then' in t
    assert 'docker restart "$CONTAINER"' in t
    # the Foundry checkout is not moved under a running slot
    assert 'elif [ "$WAS_RUNNING" = 1 ]; then' in t
    # the answer is in a private temp folder, removed whatever happens
    assert "trap 'rm -rf \"$WORK\"' EXIT" in t and "chmod 700 \"$WORK\"" in t


def test_setup_host_uses_the_projects_mirror_and_a_folder_per_extra_slot():
    t = text(SETUP)
    assert 'game_name() { case "${1,,}" in \'\'|animaluprising) echo AnimalUprising' in t
    assert '"$GAME.git"' in t and "AnimalUprising.git" not in t.replace("echo AnimalUprising", "")
    assert '"$BASE"/*/foundry) ROOT="${HOST_DIR%/foundry}"' in t
    for k in ("SLOT_ROOT", "SLOT_GAME", "SLOT_AGENT_PORT", "SLOT_KILO_PORT", "SLOT_OPENCODE_PORT",
              "SLOT_LANES_ROOT"):
        assert f'echo "{k}=' in t, k
    # only a slot in its own folder is its own compose project: the first keeps its volume
    assert 'if [ "$SHARED" = 1 ]; then echo "COMPOSE_PROJECT_NAME=studio-' in t
    assert 'UNIT=foundry-slot-keys; [ "$SHARED" = 0 ] || UNIT="foundry-slot-keys-$SLOT"' in t
    assert "--root $ROOT" in t


def test_the_compose_files_take_the_slots_folder_and_game_with_todays_defaults():
    dc = text(SLOT / "proxmox" / "docker-compose.yml")
    assert '"${SLOT_ROOT:-/srv/studio-slot}/${SLOT_GAME:-AnimalUprising}.git:/work/${SLOT_GAME:-AnimalUprising}:ro"' in dc
    assert '"${SLOT_ROOT:-/srv/studio-slot}/foundry:/opt/foundry:ro"' in dc
    assert 'AU_SOURCE: "/work/${SLOT_GAME:-AnimalUprising}"' in dc
    # the AU LIVE place stays on the never-list until the router's setting replaces it
    assert 'ROJO_NEVER_PLACE_IDS: "${ROJO_NEVER_PLACE_IDS:-138024886323256}"' in dc
    lanes = text(SLOT / "proxmox" / "docker-compose.lanes.yml")
    assert '"/srv/foundry-lanes:/srv/foundry-lanes"' in lanes      # a slot's own folder is inside
    assert 'SLOT_LANES_ROOT: "${SLOT_LANES_ROOT:-/srv/foundry-lanes}"' in lanes
    assert "${SLOT_ROOT:-/srv/studio-slot}/${SLOT_GAME:-AnimalUprising}.git" in lanes


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
@pytest.mark.parametrize("project,name", [("", "AnimalUprising"), ("animaluprising", "AnimalUprising"),
                                          ("AnimalUprising", "AnimalUprising"),
                                          ("othergame", "othergame")])
def test_the_slot_image_scripts_name_the_game_like_the_coordinator(project, name):
    from foundry_coordinator.slots import game_repo_name
    from foundry_router.machines import game_repo_name as router_name
    assert game_repo_name(project) == router_name(project) == name
    for script in ("entrypoint.sh", "slot-checkout.sh"):
        t = text(SLOT / script)
        start = t.index('_p="${SLOT_PROJECT:-${FOUNDRY_PROJECT:-}}"')   # v0.181.306
        snippet = t[start:t.index("\n", t.index("case ", start))] + '\necho "$GAME_NAME"\n'
        r = subprocess.run([_gnu_bash(), "-c", snippet], capture_output=True, text=True,
                           env={"FOUNDRY_PROJECT": project, "PATH": "/usr/bin:/bin"})
        assert r.stdout.strip() == name, (script, r.stderr)


def test_configured_slots_take_the_routers_mirror_and_keep_aus_defaults():
    """The router writes a slot's mirror (and another game's checkout) when it is added; a slot
    configured by hand without them keeps AnimalUprising's, as before."""
    from foundry_coordinator import slots
    from foundry_router.machines import derived_slot
    au = types.SimpleNamespace(id="animaluprising", raw={"slots": {
        "s1": {"container": "studio-slot", "host": "studio@10.0.0.5"},
        "w1": {"os": "windows", "host": "me@10.0.0.6"}}})
    c = slots.configured(au)
    assert c["s1"]["au_push_url"] == "ssh://studio@10.0.0.5/srv/studio-slot/AnimalUprising.git"
    assert c["s1"]["repo"] == "/home/studio/work/AnimalUprising"
    assert c["w1"]["au_push_url"] == "me@10.0.0.6:C:/Foundry/studio-slot/AnimalUprising.git"
    og = types.SimpleNamespace(id="othergame", raw={"slots": {
        "s1": derived_slot("studio@10.0.0.5", {"container": "studio-slot"}, "othergame"),
        "w1": derived_slot("me@10.0.0.6", {"os": "windows"}, "othergame", "windows")}})
    c = slots.configured(og)
    assert c["s1"]["au_push_url"] == "ssh://studio@10.0.0.5/srv/studio-slot/othergame.git"
    assert c["s1"]["repo"] == "/home/studio/work/othergame"
    assert c["w1"]["au_push_url"] == "me@10.0.0.6:C:/Foundry/studio-slot/othergame.git"
    # AU's router settings stay what they were (no repo written)
    assert "repo" not in derived_slot("studio@h", {}, "animaluprising")


def test_slot_keys_takes_a_root_per_slot(tmp_path):
    t = text(SLOT / "proxmox" / "slot-keys.py")
    assert 'ap.add_argument("--root", default=ROOT)' in t
    assert 'a.key_file = a.key_file or f"{ROOT}/slot-key/slot-key.txt"' in t
    # it runs against a folder with no slot.env and says so
    import runpy
    mod = runpy.run_path(str(SLOT / "proxmox" / "slot-keys.py"), run_name="slot_keys")
    assert mod["main"](["--root", str(tmp_path)]) == 2


def test_the_windows_key_sync_keeps_hand_added_keys():
    import runpy
    mod = runpy.run_path(str(ROOT / "install" / "slot-keys-win.py"), run_name="slot_keys_win")
    old = ("ssh-ed25519 " + "A" * 60 + " mine\n"
           "ssh-ed25519 " + "B" * 60 + " old-ws foundry-managed\n")
    new = mod["merge"](old, ["ssh-ed25519 " + "C" * 60 + " ws"])
    assert ("A" * 60) in new and ("B" * 60) not in new
    assert new.endswith("ws foundry-managed\n")
    assert mod["merge"](new, ["ssh-ed25519 " + "C" * 60 + " ws"]) == new


def test_the_windows_key_sync_writes_in_place(tmp_path):
    import runpy
    mod = runpy.run_path(str(ROOT / "install" / "slot-keys-win.py"), run_name="slot_keys_win")
    ak = tmp_path / "administrators_authorized_keys"
    ak.write_text("ssh-ed25519 " + "A" * 60 + " mine\n", encoding="utf-8")
    assert mod["write_keys"](["ssh-ed25519 " + "C" * 60 + " ws"], str(ak)) is True
    assert mod["write_keys"](["ssh-ed25519 " + "C" * 60 + " ws"], str(ak)) is False
    assert mod["main"](["--root", str(tmp_path)]) == 2          # no slot.json: nothing done


def _slot_ps1() -> str:
    return text(ROOT / "install" / "slot.ps1")


def test_slot_ps1_repairs_keeps_passwords_and_resyncs_keys():
    t = _slot_ps1()
    assert "[switch]$Repair" in t and "[switch]$Reenrol" in t and "[string]$Fingerprint" in t
    assert '"/v1/foundry/secrets/enrollment"' in t
    # passwords: kept from the lane secrets file, else from the cryptographic generator
    assert "[Security.Cryptography.RandomNumberGenerator]::Create()" in t
    assert not re.search(r"\|\s*ForEach-Object\s*\{\s*Get-Random", t)     # the old passwords
    assert 'if (-not $vals[$pw]) { $vals[$pw] = New-Password }' in t
    # the scheduled task that keeps administrators_authorized_keys in step
    assert 'Register-ScheduledTask -TaskName "Foundry slot keys"' in t
    assert "install\\slot-keys-win.py" in t and "-RepetitionInterval (New-TimeSpan -Minutes 5)" in t
    # client.toml is merged, not overwritten; a re-enrolment restarts a running client
    # (v0.181.347, D60: by the lanes account itself, in a one-shot task run as it)
    assert '"workstation", "settings", "--settings", $f, "--report-change"' in t
    assert "Write-AccountSettings $lanesAcct $want" in t
    assert "[IO.File]::WriteAllText((Join-Path $cfgDir \"client.toml\")" not in t
    # v0.181.347 (D60): the lanes account's client restarts (its boot task) on a new key
    assert "$restart = $stoppedMine -or ($running -and ($keysChanged -or $cfgChanged))" in t
    assert 'Start-ScheduledTask -TaskName "Foundry lanes client"' in t
    # the game mirror is the project's; DRAFT stays until the Linux pilot (Db5)
    assert '$mirror = Join-Path $slotDir "$game.git"' in t
    assert "DRAFT" in t and "Db5" in t


def test_every_native_command_in_the_windows_installers_is_checked():
    """git / pip / npm / icacls / winget lines are followed by Test-Exit (or read $LASTEXITCODE)."""
    for name in ("slot.ps1", "workstation.ps1"):
        lines = text(ROOT / "install" / name).splitlines()
        for i, ln in enumerate(lines):
            s = ln.strip()
            if re.match(r"^(&\s*(git|npm|winget|icacls|py|\$py)\b|\$\w+\s*=\s*&\s*\$py\b|"
                        r"if \(.*\) \{ & (git|py)\b)", s) and "describe --tags" not in s:
                window = " ".join(x.strip() for x in lines[i:i + 3])
                assert "Test-Exit" in window or "$LASTEXITCODE" in window, f"{name}:{i + 1}: {s}"


def test_the_ps1_never_prints_the_slot_key():
    t = _slot_ps1()
    for ln in t.splitlines():
        if "Write-Host" in ln or ln.strip().startswith(("Ok ", "Warn ")):
            assert "$en.key" not in ln and "tmpKey" not in ln and "Get-Content -Raw -Encoding UTF8 $keyFile" not in ln, ln
    assert "Remove-Item -Recurse -Force $work" in t and "Lock-Folder $work" in t


# ------------------------------------------------------------------ v0.181.300: slot image upkeep
# B2 (image from its own checkout of the release, switched only while idle), the foundry-slot
# command (the coordinator can run it over ssh as studio), B9 disk, B11 the self-replaced copy's
# SHA-256, B13 uninstall, B15 FOUNDRY_REPO, B18 the router's settings, B4 the image label.

FSLOT = SLOT / "proxmox" / "foundry-slot.sh"

FAKE_DOCKER = r'''#!/bin/bash
# a fake docker for foundry-slot's tests: images are files in $FAKE_DIR
echo "docker $*" >> "$FAKE_DIR/log"
key() { echo "$1" | tr '/:' '__'; }
case "$1" in
  inspect)
    case "$3" in
      *State.Running*)
        if [ -n "${FAKE_DOCKER_DOWN:-}" ]; then
          echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock" >&2; exit 1; fi
        if [ -n "${FAKE_NO_CONTAINER:-}" ]; then echo "Error: No such object: $4" >&2; exit 1; fi
        echo "${FAKE_RUNNING:-true}" ;;
      *.Image*) cat "$FAKE_DIR/running" 2>/dev/null || echo sha256:old ;;
    esac ;;
  image)
    case "$2" in
      inspect)
        f="$FAKE_DIR/img_$(key "$5")"
        case "$4" in
          *org.foundry.release*) if [ -f "$f" ]; then cat "$f"; else echo '<no value>'; fi ;;
          *.Id*) [ -f "$f" ] || exit 1; echo "$5" ;;
          *Created*) echo 2026-12-12T03:04:05.123Z ;;
        esac ;;
      ls) for f in "$FAKE_DIR"/img_foundry_studio-slot_*; do [ -f "$f" ] && echo "${f##*_}"; done ;;
    esac ;;
  build)
    tag="" rel=""
    while [ $# -gt 0 ]; do
      case "$1" in -t) tag="$2"; shift ;; --build-arg) rel="${2#FOUNDRY_RELEASE=}"; shift ;; esac
      shift
    done
    [ -z "${FAKE_BUILD_FAIL:-}" ] || { echo "step 9 failed"; exit 1; }
    printf '%s\n' "$rel" > "$FAKE_DIR/img_$(key "$tag")" ;;
  exec)
    if [ -n "${FAKE_EXEC_ERR:-}" ]; then echo "$FAKE_EXEC_ERR" >&2; exit "${FAKE_EXEC_RC:-1}"; fi
    if [ -n "${FAKE_PGREP:-}" ]; then echo "$FAKE_PGREP"; exit 0; fi
    exit 1 ;;
  compose)
    tag=$(sed -n 's/^SLOT_IMAGE_TAG=//p' .env | tail -1)
    echo "foundry/studio-slot:$tag" > "$FAKE_DIR/running"
    echo "compose $* in $(pwd)" >> "$FAKE_DIR/log" ;;
esac
'''

# no flock in Git Bash: a fake that logs the call; -n (the update lock) fails with
# FAKE_UPDATE_HELD; -w (the slot lock) fails with FAKE_SLOT_LOCK_HELD, or lets a gate in first
# with FAKE_GATE_WHILE_WAITING (it writes that gate's marker before granting the lock)
FAKE_FLOCK = r'''#!/bin/bash
echo "flock $*" >> "$FAKE_DIR/log"
case "$1" in
  -n) [ -z "${FAKE_UPDATE_HELD:-}" ] || exit 1 ;;
  -w) [ -z "${FAKE_SLOT_LOCK_HELD:-}" ] || exit 1
      if [ -n "${FAKE_GATE_WHILE_WAITING:-}" ]; then
        printf 'until=%s\nby=gate LATE-1\n' $(( $(date +%s) + 3600 )) > "$FAKE_GATE_WHILE_WAITING"; fi ;;
esac
exit 0
'''


def _slot_root(tmp_path, **env_lines):
    """A slot folder as setup-host.sh leaves it, and a Foundry source with the image's files."""
    root = tmp_path / "srv" / "studio-slot"
    root.mkdir(parents=True)
    lines = {"FOUNDRY_SLOT": "slot-9", "SLOT_CONTAINER": "studio-slot",
             "FOUNDRY_URL": "http://127.0.0.1:9", "SLOT_IMAGE_TAG": "", **env_lines}
    (root / "slot.env").write_bytes("".join(f"{k}={v}\n" for k, v in lines.items()).encode())
    src = tmp_path / "src"
    (src / "contrib" / "studio-slot" / "proxmox").mkdir(parents=True)
    (src / "contrib" / "studio-slot" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (src / "contrib" / "studio-slot" / "proxmox" / "docker-compose.yml").write_text(
        "services: {}\n", encoding="utf-8")
    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    stand_in(fake / "bin" / "docker", FAKE_DOCKER)
    stand_in(fake / "bin" / "flock", FAKE_FLOCK)
    return root, src, fake


def _fslot(tmp_path, root, fake, *args, **env):
    import os
    e = {**os.environ, "FAKE_DIR": fake.as_posix(), "FOUNDRY_SLOT_BASE": root.as_posix(),
         "PATH": str(fake / "bin") + os.pathsep + os.environ.get("PATH", ""), **env}
    r = subprocess.run([_gnu_bash(), FSLOT.as_posix(), *args], capture_output=True, text=True,
                       encoding="utf-8", env=e, timeout=120)
    log = (fake / "log").read_text(encoding="utf-8") if (fake / "log").exists() else ""
    return r, log


def _env(root):
    return dict(l.split("=", 1) for l in (root / "slot.env").read_text(encoding="utf-8").splitlines()
                if "=" in l)


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_update_on_an_idle_slot_builds_the_release_and_switches(tmp_path):
    root, src, fake = _slot_root(tmp_path)
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300",
                    "--source", src.as_posix(), "--min-free-gb", "0")
    assert r.returncode == 0, r.stdout + r.stderr
    # built from the given checkout, tagged by release, labelled through the build arg
    assert ("docker build -t foundry/studio-slot:v0.181.300 --build-arg FOUNDRY_RELEASE=0.181.300 "
            + (src / "contrib" / "studio-slot").as_posix()) in log
    assert _env(root)["SLOT_IMAGE_TAG"] == "v0.181.300" and _env(root)["SLOT_IMAGE_RELEASE"] == "0.181.300"
    # idle: compose recreates it (no --build: the image is already there) from the image's checkout
    assert "compose compose up -d in" in log and "--build" not in log.split("docker build", 1)[1].split("\n", 1)[1]
    assert (root / "compose-dir").read_text(encoding="utf-8").strip().endswith("contrib/studio-slot/proxmox")
    assert not (root / "switch-pending").exists()
    # the same release again: nothing to build
    r, log2 = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300",
                     "--source", src.as_posix(), "--min-free-gb", "0")
    assert r.returncode == 0 and "already built" in r.stdout
    assert log2.count("docker build") == 1


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_never_recreates_a_busy_slot_and_switches_at_the_next_idle(tmp_path):
    """B2: a repair or update on a running slot used to recreate the container under a gate."""
    import time
    root, src, fake = _slot_root(tmp_path)
    (root / "slot-busy.gate.AS-J05-1-1").write_text(f"until={int(time.time()) + 3600}\nby=gate AS-J05\n",
                                                    encoding="utf-8")
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300",
                    "--source", src.as_posix(), "--min-free-gb", "0")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "docker build" in log and "compose" not in log
    assert "will switch at the next idle" in r.stdout and "gate AS-J05" in r.stdout
    assert (root / "switch-pending").exists()
    # still busy: the timer's run waits (exit 3, nothing recreated)
    r, log = _fslot(tmp_path, root, fake, "switch-if-idle")
    assert r.returncode == 3 and "compose" not in log
    # a gate marker that ran out (a killed gate) does not hold it forever; a process in the
    # container (a Kilo session's Studio MCP) does
    (root / "slot-busy.gate.AS-J05-1-1").write_text(f"until={int(time.time()) - 5}\nby=gate X\n",
                                                    encoding="utf-8")
    r, log = _fslot(tmp_path, root, fake, "idle", FAKE_PGREP="123 node /usr/local/bin/robloxstudio-mcp")
    assert r.returncode == 1 and "robloxstudio-mcp" in r.stdout
    # the coordinator's lease
    (root / "slot-busy.lease.ws-pc-game").write_text(
        f"until={int(time.time()) + 900}\nby=coordinator: game holds slot-9\n", encoding="utf-8")
    r, _ = _fslot(tmp_path, root, fake, "idle")
    assert r.returncode == 1 and "game holds slot-9" in r.stdout
    (root / "slot-busy.lease.ws-pc-game").unlink()
    r, _ = _fslot(tmp_path, root, fake, "idle")
    assert r.returncode == 0 and r.stdout.strip() == "idle"
    # idle now: the switch happens, once
    r, log = _fslot(tmp_path, root, fake, "switch-if-idle", "--quiet")
    assert r.returncode == 0 and "compose compose up -d" in log and not (root / "switch-pending").exists()
    # under the slot lock, the timer's run under the update lock
    assert log.index("flock -n 7") < log.index("flock -w 300 8") < log.index("compose compose up -d")
    assert not (root / "slot-switching").exists()
    r, log2 = _fslot(tmp_path, root, fake, "switch-if-idle", "--quiet")
    assert r.returncode == 0 and r.stdout == "" and log2.count("compose compose up") == 1
    r, _ = _fslot(tmp_path, root, fake, "status")
    assert "image v0.181.300" in r.stdout and r.stdout.strip().endswith("idle")


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_refuses_without_room_and_reports_a_failed_build(tmp_path):
    root, src, fake = _slot_root(tmp_path)
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300",
                    "--source", src.as_posix(), "--min-free-gb", "999999")
    assert r.returncode == 1 and "GB free" in r.stderr and "docker build" not in log
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300",
                    "--source", src.as_posix(), "--min-free-gb", "0", FAKE_BUILD_FAIL="1")
    assert r.returncode == 1 and "the build failed" in r.stderr and "compose" not in log
    assert _env(root)["SLOT_IMAGE_TAG"] == ""                 # slot.env untouched
    for bad in (["update", "--version", "latest"], ["frobnicate"], []):
        r, _ = _fslot(tmp_path, root, fake, *bad)
        assert r.returncode == 2, bad
    # several slots and no --slot: it asks which
    other = root / "slot-8"
    other.mkdir()
    (other / "slot.env").write_text("FOUNDRY_SLOT=slot-8\n", encoding="utf-8")
    r, _ = _fslot(tmp_path, root, fake, "idle")
    assert r.returncode == 1 and "--slot" in r.stderr
    r, _ = _fslot(tmp_path, root, fake, "idle", "--slot", "slot-8")
    assert r.returncode == 0


def _setup(*args, **env):
    import os
    return subprocess.run([_gnu_bash(), SETUP.as_posix(), *args], capture_output=True, text=True,
                          encoding="utf-8", env={**os.environ, **env}, timeout=60)


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_setup_host_uninstall_never_runs_without_both_explicit_choices():
    """B13: --uninstall needs --keep-/--delete-state AND --keep-/--delete-game; checked before
    anything else (here, not root: it stops at the root check only once both are given)."""
    for args in (["--uninstall"], ["--uninstall", "--keep-state"], ["--uninstall", "--delete-game"]):
        r = _setup(*args)
        assert r.returncode == 2 and "nothing is assumed" in r.stderr, args
    r = _setup("--keep-state")
    assert r.returncode == 2 and "with --uninstall only" in r.stderr
    r = _setup("--min-free-gb", "lots")
    assert r.returncode == 2
    r = _setup("--uninstall", "--keep-state", "--delete-game")
    assert r.returncode == 1 and "run this as root" in r.stderr
    t = text(SETUP)
    # it confirms by slot id unless --yes, never asks the router, and keeps hand-added ssh keys
    assert 'read -r -p "Type the slot id ($S) to go ahead: " ANS' in t
    assert "The router was not told: Access → Machines → Revoke (or Delete) $S." in t
    assert "sed -i '/^# >>> foundry-managed keys/,/^# <<< foundry-managed keys/d'" in t
    block = t[t.index('if [ "$MODE" = uninstall ]; then\n    [ -n "$ENR_ROOT" ]'):t.index("exit 0\nfi\n", t.index("Uninstalling Studio slot"))]
    assert not re.search(r"(?<![.\w-])py ", block) and "curl" not in block                    # no router call
    assert 'if [ "$UN_STATE" = delete-state ]; then' in block and 'if [ "$UN_GAME" = delete-game ]' in block


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_setup_host_update_hands_over_to_foundry_slot(tmp_path):
    import os
    # a slot installed before v0.181.300 has no foundry-slot: it says how to get one
    (tmp_path / "empty").mkdir()
    r = _setup("--update", PATH=str(tmp_path / "empty"))
    assert r.returncode == 1 and "setup-host.sh --repair once" in r.stderr
    stand_in(tmp_path / "foundry-slot", '#!/bin/bash\necho "foundry-slot $*"\n')
    r = _setup("--update", "--slot", "slot-2", PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
    assert r.returncode == 0 and r.stdout.strip() == "foundry-slot update --slot slot-2"
    r = _setup("--switch-if-idle", PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
    assert r.stdout.strip() == "foundry-slot switch-if-idle"


def test_setup_host_builds_from_its_own_checkout_and_switches_only_through_foundry_slot():
    t = text(SETUP)
    # B2: the image's checkout at the router's release, separate from the one the coordinator moves
    assert 'IMG_SRC="$ROOT/image-src"' in t
    assert '"+refs/tags/v$VERSION:refs/tags/v$VERSION"' in t
    assert 'COMPOSE_DIR="$IMG_SRC/contrib/studio-slot/proxmox"' in t
    assert "docker compose up -d --build" not in t                     # the old unsafe path
    assert ('/usr/local/bin/foundry-slot update --root "$ROOT" --version "$VERSION" \\\n'
            '    --source "$IMG_SRC"') in t
    assert 'install -m 755 "$IMG_SRC/contrib/studio-slot/proxmox/foundry-slot.sh" /usr/local/bin/foundry-slot' in t
    assert 'install -m 755 "$IMG_SRC/contrib/studio-slot/proxmox/slot-keys.py"' in t
    # the switch timer runs as studio and treats "busy, waiting" (3) as fine
    assert "User=$USER_NAME" in t and "SuccessExitStatus=3" in t
    assert "ExecStart=/usr/local/bin/foundry-slot switch-if-idle --root $ROOT --quiet" in t
    assert 'echo "SLOT_IMAGE_TAG=${OLD_TAG:-v$VERSION}"' in t      # the old one until it is built
    # B9: 40 GB free for a new slot, 5 for a repair, an override
    assert 'if [ -n "$ENR_ROOT" ]; then MIN_FREE=5; else MIN_FREE=40; fi' in t
    assert "--min-free-gb <n>" in t
    lxc = text(SLOT / "proxmox" / "create-slot-lxc.sh")          # v0.181.337: the router's
    assert '"$S_DISK")' in lxc and "S_DISK=160" in lxc            # value, 160 by default
    # B15: a fork or mirror, and then no self-replace from GitHub
    assert 'DEFAULT_REPO=https://github.com/Vipast82/foundry-router.git\nREPO="${FOUNDRY_REPO:-$DEFAULT_REPO}"' in t
    assert 'if [ -z "${FOUNDRY_SETUP_MATCHED:-}" ] && [ -z "${FOUNDRY_REPO:-}" ]' in t
    # B18: the mirror's name from the router's au_push_url for the slot
    assert 'PUSH_NAME="$(py get settings.au_push_url)"' in t
    # the compose file: the release's tag and its label build arg
    dc = text(SLOT / "proxmox" / "docker-compose.yml")
    assert "image: foundry/studio-slot:${SLOT_IMAGE_TAG:-latest}" in dc
    assert 'FOUNDRY_RELEASE: "${SLOT_IMAGE_RELEASE:-dev}"' in dc
    assert text(SLOT / "docker-compose.yml").startswith("# DEV ONLY")


def _setup_fn(t: str, start: str, end_marker: str = "\n}\n") -> str:
    i = t.index(start)
    return t[i:t.index(end_marker, i) + len(end_marker)]


def _setup_helpers() -> str:
    t = text(SETUP)
    return "USER_NAME=studio\nBASE=/srv/studio-slot\n" + "\n".join(
        l for l in t.splitlines() if l.startswith(("ok()", "warn()", "die()")))


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_setup_hosts_self_replaced_copy_is_checked_against_a_published_sha256(tmp_path):
    """B11, fail closed: from v0.181.300 every release publishes SHA256SUMS, so a copy whose sum
    cannot be read stops (FOUNDRY_ALLOW_UNVERIFIED=1 runs it with a loud warning); an older
    release has none (warn and run); a mismatch always stops."""
    import hashlib
    import os
    t = text(SETUP)
    fns = t[t.index("SUMS_FROM=0.181.300"):t.index("\n}\n", t.index("verify_copy() {")) + 3]
    copy = tmp_path / "setup-host.sh"
    stand_in(copy, "#!/bin/bash\necho new\n")
    good = hashlib.sha256(copy.read_bytes()).hexdigest()
    (tmp_path / "bin").mkdir()
    stand_in(tmp_path / "bin" / "curl", "#!/bin/bash\nexit 22\n")      # nothing published

    def run(rel="0.181.300", **env):
        script = _setup_helpers() + "\n" + fns + f'\nverify_copy "{copy.as_posix()}" {rel} && echo RAN\n'
        return subprocess.run([_gnu_bash(), "-c", script], capture_output=True, text=True,
                              encoding="utf-8", timeout=60,
                              env={**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep
                                   + os.environ["PATH"], **env})
    r = run()
    assert r.returncode == 1 and "RAN" not in r.stdout and "cannot read v0.181.300's SHA256SUMS" in r.stderr
    for rel in ("0.181.301", "0.182.0", "1.0.0"):
        assert run(rel).returncode == 1, rel
    r = run(FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.returncode == 0 and "RAN" in r.stdout and "NOT VERIFIED" in r.stdout
    assert run(FOUNDRY_ALLOW_UNVERIFIED="yes").returncode == 1               # only 1 counts
    r = run("0.181.299")                                                    # before SHA256SUMS
    assert r.returncode == 0 and "RAN" in r.stdout and "publishes no SHA-256" in r.stdout
    r = run(FOUNDRY_SETUP_SHA256=good.upper())
    assert r.returncode == 0 and "matches its published SHA-256" in r.stdout
    r = run(FOUNDRY_SETUP_SHA256="0" * 64)
    assert r.returncode == 1 and "RAN" not in r.stdout and "stopped, nothing changed" in r.stderr
    # a SHA256SUMS in the release names the file by its repo path
    stand_in(tmp_path / "bin" / "curl",
        f"#!/bin/bash\necho '{'1' * 64}  install/workstation.sh'\n"
        f"echo '{'2' * 64}  contrib/studio-slot/proxmox/setup-host.sh'\n")
    r = run()
    assert r.returncode == 1 and "2" * 64 in r.stderr
    stand_in(tmp_path / "bin" / "curl",
        f"#!/bin/bash\necho '{good} *contrib/studio-slot/proxmox/setup-host.sh'\n")
    assert run().returncode == 0
    # it reads no other downloaded file (no pins.env)
    assert "pins.env" not in t.replace("(no pins.env", "")


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_uninstall_refuses_to_delete_an_empty_root_or_system_path():
    """Every folder --uninstall deletes goes through safe_dir / safe_name first."""
    t = text(SETUP)
    fns = _setup_fn(t, "safe_dir() {") + _setup_fn(t, "safe_name() {", "esac; }\n")

    def run(call):
        return subprocess.run([_gnu_bash(), "-c", _setup_helpers() + "\n" + fns + "\n" + call + " && echo PASSED"],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
    for bad in ("''", "/", "//", "/srv", "/srv/", "/home/studio", "/usr", "relative/path",
                "/srv/studio-slot/..", "/srv/studio-slot/../..", "/srv//x", "/srv/studio-slot/."):
        r = run(f"safe_dir {bad}")
        assert r.returncode == 1 and "refusing to delete" in r.stderr, bad
    for good in ("/srv/studio-slot", "/srv/studio-slot/slot-4", "/srv/studio-lanes"):
        assert "PASSED" in run(f"safe_dir {good}").stdout, good
    for bad in ("''", ".", "..", "a/b", "'x y'", "'*'"):
        assert run(f"safe_name {bad}").returncode == 1, bad
    assert "PASSED" in run("safe_name AnimalUprising").stdout
    block = t[t.index('if [ "$MODE" = uninstall ]; then\n    [ -n "$ENR_ROOT" ]'):]
    block = block[:block.index("    exit 0\nfi\n")]
    assert 'safe_dir "$R"; safe_name "$G"' in block
    assert 'case "$R" in "$BASE"|"$BASE"/*) ;; *) die' in block
    assert 'safe_dir "$LR"; safe_name "$PJ"; rm -rf "${LR:?}/${PJ:?}.git"' in block
    assert 'rm -rf "${R:?}/${G:?}.git"' in block
    # every rm -rf in the block names a guarded variable
    for ln in block.splitlines():
        if "rm -rf" in ln:
            assert '"${R:?}' in ln or '"${LR:?}' in ln, ln


def test_a_repair_never_upgrades_docker_and_upgrade_docker_waits_for_idle():
    """Review 1: `apt-get install docker.io` on a repair upgraded Docker when a newer package
    existed; its restart restarted every container (a gate in progress died)."""
    t = text(SETUP)
    pk = t[t.index('bold "1/6 packages"'):t.index("systemctl enable --now docker ssh")]
    assert "dpkg-query -W -f='${Status}' \"$pkg\"" in pk
    assert 'apt-get install -y -qq --no-upgrade "${NEED[@]}"' in pk
    # apt runs only when something is missing; nothing is ever installed without --no-upgrade
    assert pk.index('if [ "${#NEED[@]}" -gt 0 ]; then\n    apt-get update -qq') > 0
    for ln in pk.splitlines():
        if "apt-get install" in ln:
            assert "--no-upgrade" in ln, ln
    up = t[t.index('if [ "$MODE" = upgrade-docker ]; then'):]
    up = up[:up.index("    exit 0\nfi\n")]
    # every slot on the host idle, each slot's lock held, before apt touches Docker
    assert 'for d in "${ENROLLED[@]}"; do' in up
    assert up.index('flock -w 300 "$LFD"') < up.index('foundry-slot idle --root "$d"') < up.index("--only-upgrade docker.io")
    assert "Nothing upgraded" in up
    assert "--upgrade-docker" in t[:t.index("set -euo pipefail")]


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_setup_host_upgrade_docker_needs_root():
    r = _setup("--upgrade-docker")
    assert r.returncode == 1 and "run this as root" in r.stderr


def test_foundry_slot_runs_as_studio_with_its_own_home_and_keeps_the_fork():
    """Review 4: root re-ran foundry-slot as studio with HOME=/root (docker build reads
    ~/.docker); a fork's FOUNDRY_REPO was lost for the timer and later updates."""
    fs = text(FSLOT)
    assert ('exec runuser -u "$USER_NAME" -- env HOME="$SH" USER="$USER_NAME" LOGNAME="$USER_NAME" \\\n'
            '        ${FOUNDRY_REPO:+FOUNDRY_REPO="$FOUNDRY_REPO"} "$(readlink -f "$0")" "${ORIG_ARGS[@]}"') in fs
    assert 'REPO="${FOUNDRY_REPO:-$(envget FOUNDRY_REPO)}"; REPO="${REPO:-$DEFAULT_REPO}"' in fs
    t = text(SETUP)
    assert 'runuser -u "$USER_NAME" -- env HOME="${h:-/home/$USER_NAME}"' in t
    assert t.count('runuser -u "$USER_NAME"') == 1                    # only inside as_studio
    assert 'as_studio /usr/local/bin/foundry-slot update --root "$ROOT"' in t
    assert 'echo "FOUNDRY_REPO=$REPO"' in t
    assert 'KEPT_REPO="$(envget "$ENR_ROOT" FOUNDRY_REPO)"' in t


@pytest.mark.skipif(not (_gnu_bash() and shutil.which("git")), reason="no GNU bash or git here")
def test_foundry_slot_update_fetches_from_the_fork_kept_in_slot_env(tmp_path):
    """FOUNDRY_REPO kept in slot.env: a later update (the timer, slot-keep image) fetches the
    release from the same fork or mirror, not GitHub."""
    root, src, fake = _slot_root(tmp_path)
    fork = tmp_path / "fork"
    (fork / "contrib" / "studio-slot" / "proxmox").mkdir(parents=True)
    (fork / "contrib" / "studio-slot" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (fork / "contrib" / "studio-slot" / "proxmox" / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    g = ["git", "-C", str(fork), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false"]
    subprocess.run(["git", "init", "-q", str(fork)], check=True)
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-qm", "fork"], check=True)
    subprocess.run(g + ["tag", "v0.181.300"], check=True)
    with open(root / "slot.env", "a", encoding="utf-8", newline="\n") as f:
        f.write(f"FOUNDRY_REPO={fork.as_posix()}\n")
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300", "--min-free-gb", "0")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (root / "image-src" / "contrib" / "studio-slot" / "Dockerfile").exists()
    assert (root / "image-src" / "contrib" / "studio-slot").as_posix() in log


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_counts_a_docker_error_as_busy(tmp_path):
    """Review 2: a docker that does not answer, or a process check that errors, is busy."""
    root, src, fake = _slot_root(tmp_path)
    r, _ = _fslot(tmp_path, root, fake, "idle", FAKE_DOCKER_DOWN="1")
    assert r.returncode == 1 and "docker does not answer" in r.stdout
    r, _ = _fslot(tmp_path, root, fake, "idle", FAKE_EXEC_ERR="Error response from daemon: container is restarting")
    assert r.returncode == 1 and "cannot check the processes" in r.stdout and "restarting" in r.stdout
    r, _ = _fslot(tmp_path, root, fake, "idle", FAKE_EXEC_ERR="OCI runtime exec failed", FAKE_EXEC_RC="126")
    assert r.returncode == 1 and "rc 126" in r.stdout
    # what is idle: no match (pgrep's 1, nothing on stderr), a stopped or missing container
    assert _fslot(tmp_path, root, fake, "idle")[0].returncode == 0
    assert _fslot(tmp_path, root, fake, "idle", FAKE_RUNNING="false")[0].returncode == 0
    assert _fslot(tmp_path, root, fake, "idle", FAKE_NO_CONTAINER="1")[0].returncode == 0
    # an update on such a slot builds but never switches
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300", "--source", src.as_posix(),
                    "--min-free-gb", "0", FAKE_DOCKER_DOWN="1")
    assert r.returncode == 3 and "compose" not in log and (root / "switch-pending").exists()


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_markers_one_per_gate_and_dead_ones_clear_only_by_age(tmp_path):
    """Review 2: one marker per gate (lanes); idle only when none is live; a marker nobody renewed
    clears by age (10 minutes past its own end), never because another gate ended."""
    import time
    root, src, fake = _slot_root(tmp_path)
    now = int(time.time())
    a = root / "slot-busy.gate.FIN-4a-100-1"
    b = root / "slot-busy.gate.BAL-2e-200-1"
    a.write_text(f"until={now + 3600}\nby=gate FIN-4a\n", encoding="utf-8")
    b.write_text(f"until={now + 3600}\nby=gate BAL-2e\n", encoding="utf-8")
    a.unlink()                                       # the first gate ends: removes only its own
    r, _ = _fslot(tmp_path, root, fake, "idle")
    assert r.returncode == 1 and "BAL-2e" in r.stdout
    b.write_text(f"until={now - 60}\nby=gate BAL-2e\n", encoding="utf-8")       # just ran out
    dead = root / "slot-busy.gate.OLD-1-300-1"
    dead.write_text(f"until={now - 4000}\nby=gate OLD-1\n", encoding="utf-8")
    lease = root / "slot-busy.lease.other-pc-game"
    lease.write_text(f"until={now - 4000}\nby=coordinator: x\n", encoding="utf-8")
    r, _ = _fslot(tmp_path, root, fake, "idle")
    assert r.returncode == 0
    assert b.exists() and not dead.exists() and not lease.exists()


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_foundry_slot_switches_under_the_slot_lock_and_checks_again_inside_it(tmp_path):
    """Review 2: a gate that writes its marker while foundry-slot waits for the slot lock wins:
    the check inside the lock sees it and the container is not recreated."""
    root, src, fake = _slot_root(tmp_path)
    late = root / "slot-busy.gate.LATE-1-9-1"
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300", "--source", src.as_posix(),
                    "--min-free-gb", "0", FAKE_GATE_WHILE_WAITING=late.as_posix())
    assert r.returncode == 3, r.stdout + r.stderr
    assert "flock -w 300 8" in log and "compose" not in log and "LATE-1" in r.stdout
    assert (root / "switch-pending").exists()
    late.unlink()
    # the slot lock held past 5 minutes (a stuck switch): waits for the next round
    r, log = _fslot(tmp_path, root, fake, "switch-if-idle", FAKE_SLOT_LOCK_HELD="1")
    assert r.returncode == 3 and "compose" not in log and "slot lock is held" in r.stdout
    # the timer while a manual update runs: nothing, exit 3; a second manual update: refused
    r, log = _fslot(tmp_path, root, fake, "switch-if-idle", FAKE_UPDATE_HELD="1")
    assert r.returncode == 3 and "compose" not in log and "another foundry-slot" in r.stdout
    assert (root / "switch-pending").exists()
    before = log.count("docker build")
    r, log = _fslot(tmp_path, root, fake, "update", "--version", "0.181.300", "--source", src.as_posix(),
                    "--min-free-gb", "0", FAKE_UPDATE_HELD="1")
    assert r.returncode == 1 and log.count("docker build") == before and "another foundry-slot" in r.stderr
    # free: it switches
    r, log = _fslot(tmp_path, root, fake, "switch-if-idle")
    assert r.returncode == 0 and "compose compose up -d" in log


def test_the_dockerfile_labels_the_release_and_keeps_the_pinned_args():
    """B4: the label Fleet reads; B17: the ARG names and values the pins test compares."""
    df = text(SLOT / "Dockerfile")
    assert "ARG FOUNDRY_RELEASE=dev" in df and 'LABEL org.foundry.release="${FOUNDRY_RELEASE}"' in df
    # declared last: a release with no image change rebuilds only the label
    assert df.index("ARG FOUNDRY_RELEASE") > df.index("COPY novnc-index.html")
    for arg in ("ARG MCP_VERSION=3.6.0", "ARG ROJO_VERSION=7.7.1", "ARG VINEGAR_VERSION=v1.9.4"):
        assert arg in df, arg


# the files that go into the slot image, hashed; when they change, fleet.SLOT_IMAGE_RELEASE moves
# to the release that changes them (Fleet then warns about every slot whose image is older)
SLOT_IMAGE_INPUTS_SHA256 = "924af7bfdbd0bbdc74ffc0dfda6489a1a990a94c435d6096f644a18fce3b83da"
SLOT_IMAGE_INPUTS_RELEASE = "0.181.379"


def slot_image_inputs_sha256() -> str:
    import hashlib
    df = (SLOT / "Dockerfile").read_bytes().replace(b"\r\n", b"\n")
    names = []
    for m in re.finditer(r"^COPY (?!--)(.+?) \S+$", df.decode("utf-8"), re.M):
        names += m.group(1).split()
    h = hashlib.sha256()
    for n in ["Dockerfile"] + sorted(set(names)):
        h.update(n.encode() + b"\0" + (SLOT / n).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def test_the_slot_image_release_moves_when_the_image_changes():
    from foundry_router import fleet
    got = slot_image_inputs_sha256()
    assert got == SLOT_IMAGE_INPUTS_SHA256, (
        "contrib/studio-slot's image files changed: set foundry_router/fleet.py SLOT_IMAGE_RELEASE "
        f"and SLOT_IMAGE_INPUTS_RELEASE here to this release, and SLOT_IMAGE_INPUTS_SHA256 to {got}")
    assert fleet.SLOT_IMAGE_RELEASE == SLOT_IMAGE_INPUTS_RELEASE
