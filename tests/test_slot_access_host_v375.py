"""v0.181.375 (plan 17.1 D73): the slot host's half of a user's own ssh key: what slot-keys.py writes
for the router's answer, and that slot-access.py, the forced command, starts Foundry's slot commands
for that user's slots and nothing else."""

import base64
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.stand_in import stand_in
from tests.test_slot_ssh import _pub

ROOT = Path(__file__).resolve().parents[1]
SLOT = ROOT / "contrib" / "studio-slot" / "proxmox"
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the slot host is Linux")


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_v375", SLOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def keys(tmp_path, monkeypatch):
    sk = load("slot-keys")
    gate = tmp_path / "lib" / "slot-access.py"
    gate.parent.mkdir()
    gate.write_bytes((SLOT / "slot-access.py").read_bytes())
    monkeypatch.setattr(sk, "ACCESS", str(tmp_path / "access"))
    monkeypatch.setattr(sk, "GATE", str(gate))
    return sk


def answer(*ks, games=("sonsgame",), known=()):
    return {"serial": 1, "keys": [" ".join(k.split()[:2]) for k in ks], "games": list(games),
            "projects": list(games), "known": list(known)}


def test_the_answer_becomes_one_forced_line_per_key(keys):
    a, b = _pub(1), _pub(2)
    assert keys.write_access("/srv/studio-slot", answer(a)) == set()
    assert keys.write_access("/srv/studio-slot/slot-2", answer(a, b)) == set()
    lines = keys.limited_lines()
    assert len(lines) == 2 and all(x.startswith('restrict,command="/usr/bin/python3 -I ') for x in lines)
    assert all(keys.GATE in x for x in lines) and lines[0].endswith(a.split()[1] + " foundry-user")
    # never as an admin's: only a plain line is one, and the block is written whole each time
    assert not [x for x in lines if keys.PUBKEY_RE.match(x)]
    text = keys.merge_block("", [_pub(9), *lines])
    assert keys.merge_block(text, [_pub(9)]).count("restrict") == 0
    # gone from one slot, still on the other
    assert keys.write_access("/srv/studio-slot", answer()) == {keys.fingerprint(a)}
    assert len(keys.limited_lines()) == 2
    keys.write_access("/srv/studio-slot/slot-2", answer(b))
    assert len(keys.limited_lines()) == 1


def test_a_key_that_is_no_key_writes_nothing(keys):
    bad = ['ssh-ed25519 AAAA" ssh-rsa BBBB', "", 'command="sh" ' + _pub(1), _pub(1) + "\nssh-rsa AAAA", None]
    keys.write_access("/srv/studio-slot", {"keys": bad})
    assert keys.limited_lines() == [] and not os.path.exists(keys.access_path("/srv/studio-slot"))


def test_a_host_without_the_command_gives_no_user_a_key(keys):
    keys.write_access("/srv/studio-slot", answer(_pub(1)))
    os.remove(keys.GATE)
    assert keys.write_access("/srv/studio-slot", answer(_pub(1))) and keys.limited_lines() == []


def test_the_fingerprint_is_sshs(keys):
    import hashlib
    blob = base64.b64decode(_pub(3).split()[1])
    assert keys.fingerprint(_pub(3)) == "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


# --------------------------------------------------------------------------- the forced command

@pytest.fixture
def host(tmp_path, keys):
    """A host with the son's slot (serving sonsgame) and one of an admin's, and a docker that says
    what it was asked."""
    root, other = tmp_path / "srv", tmp_path / "srv" / "slot-au"
    for r, c, p, g in ((root, "studio-slot", "sonsgame", "sonsgame"),
                       (other, "studio-slot-au", "animaluprising", "AnimalUprising")):
        r.mkdir()
        (r / "slot.env").write_text(f"FOUNDRY_SLOT={r.name}\nSLOT_CONTAINER={c}\nFOUNDRY_PROJECT={p}\n"
                                    f"SLOT_GAME={g}\n", encoding="utf-8")
        for m in (g, "foundry"):
            subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(r / f"{m}.git")], check=True)
    (tmp_path / "runs").write_text("sonsgame\n")            # the container's own SLOT_PROJECT
    (tmp_path / "mounts").write_text("/home/studio\n")
    (tmp_path / "opens").write_text("")
    log, bin_ = tmp_path / "log", tmp_path / "bin"
    bin_.mkdir()
    stand_in(bin_ / "docker", f"""#!/bin/bash
printf '%s\\n' "docker $*" >> {log}
case "$*" in
  *State.Running*) echo true ;;
  *Mounts*) sed 's/^/env SLOT_PROJECT=/' {tmp_path}/runs; sed 's/^/mount /' {tmp_path}/mounts; cat {tmp_path}/opens ;;
  *pgrep*) exit 1 ;;
  "exec -i"*) cat ;;
esac
exit 0
""")
    stand_in(bin_ / "logger", f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {tmp_path}/journal\n")
    stand_in(bin_ / "foundry-slot", f"#!/bin/bash\nprintf '%s\\n' \"foundry-slot $*\" >> {log}\n")
    gate = Path(keys.GATE)
    text = gate.read_text(encoding="utf-8")
    text = text.replace('ACCESS = "/var/lib/foundry-slot"', f"ACCESS = {keys.ACCESS!r}")
    text = text.replace('"PATH": "', f'"PATH": "{bin_}:')
    gate.write_text(text, encoding="utf-8")
    keys.write_access(str(root), {**answer(_pub(1), games=("sonsgame", "second")), "names": ["son-pc"]})
    fp = keys.fingerprint(_pub(1))

    def ssh(cmd, key=fp, stdin=b""):
        r = subprocess.run([sys.executable, "-I", str(gate), "--key", key], input=stdin, capture_output=True,
                           env={**os.environ, "SSH_ORIGINAL_COMMAND": cmd}, timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()
    ssh.root, ssh.other, ssh.log, ssh.tmp, ssh.keys = root, other, log, tmp_path, keys
    ssh.journal = lambda: (tmp_path / "journal").read_text(encoding="utf-8").splitlines()
    ssh.said = lambda: log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return ssh


@linux
def test_what_the_gates_need_runs(host):
    R = str(host.root)
    rc, out, err = host(shlex.join(["docker", "exec", "-i", "studio-slot", "sh", "-c", "a b; c"]), stdin=b"hello")
    assert (rc, out) == (0, "hello"), err
    assert host.said()[-1] == "docker exec -i -u studio studio-slot sh -c a b; c"
    for args in (["doctor", "--root", R, "--project", "sonsgame", "--sync", "mcp_push", "--push", "--place-id", "3"],
                 ["reseed", "--root", R, "--project", "second"], ["status", "--slot", "srv"], ["idle", "--root", R]):
        assert host(shlex.join(["foundry-slot", *args]))[0] == 0, args
        assert host.said()[-1].startswith(f"foundry-slot {args[0]} --root {R} --slot srv")
    from foundry_automation.roblox_settings import format_place_ids
    ids = format_place_ids({"test_place": 1, "test_universe": 2, "never": [4, 5], "slot": "slot-1"})
    assert host(shlex.join(["foundry-slot", "doctor", "--root", R, "--place-ids", ids]))[0] == 0, ids
    assert host.said()[-1].endswith(f"--place-ids {ids}")
    # an option without a value is left out, so the next one is not taken for it
    assert host(shlex.join(["foundry-slot", "doctor", "--root", R, "--place-ids", "", "--place-id", "3"]))[0] == 0
    assert host.said()[-1] == f"foundry-slot doctor --root {R} --slot srv --place-id 3"
    rc, out, _ = host(f"foundry-slot-access disk --root {R}")
    assert rc == 0 and "Available" in out
    rc, out, _ = host(f"foundry-slot-access busy --root {R}")
    assert (rc, out.strip()) == (0, "SLOT-IDLE")


@linux
def test_the_clean_ups_question_is_for_this_slots_copy_only(host):
    """v0.181.378: `trim` runs the script setup-host.sh put beside the program, never one that was sent."""
    import json
    R = str(host.root)
    ask = {"op": "look", "side": "box", "bare": "/etc", "repo": "/", "project": "sonsgame"}
    rc, out, err = host(f"foundry-slot-access trim --root {R}", stdin=json.dumps(ask).encode())
    assert rc != 0 and "not one of Foundry's slot commands" in out + err            # an older host
    trim = Path(__file__).resolve().parents[1] / "foundry_coordinator" / "slot_trim.py"
    (Path(host.keys.GATE).parent / "slot-trim.py").write_bytes(trim.read_bytes())
    rc, out, err = host(f"foundry-slot-access trim --root {R}", stdin=json.dumps(ask).encode())
    got = json.loads(out.split("FOUNDRY-TRIM ", 1)[1])
    assert rc == 0 and got["refs"] == [] and got["bytes"] >= 0, err
    assert host(f"foundry-slot-access trim --root {host.other}", stdin=json.dumps(ask).encode())[0] != 0
    for op in ("files", "cut", "scratch"):                                          # the container's steps
        rc, out, _ = host(f"foundry-slot-access trim --root {R}", stdin=json.dumps({**ask, "op": op}).encode())
        assert rc == 1 and "KeyError" in out


@linux
def test_a_gates_mark_makes_the_slot_busy(host):
    R = str(host.root)
    assert host(f"foundry-slot-access mark --wait --root {R} --name slot-busy.gate.S1-1-1 --by 'gate S1' "
                "--project sonsgame")[0] == 0
    text = (host.root / "slot-busy.gate.S1-1-1").read_text()
    assert "by=gate S1\n" in text and "project=sonsgame\n" in text
    assert int(text.split("until=")[1].split()[0]) > time.time() + 3000
    rc, out, _ = host(f"foundry-slot-access busy --root {R}")
    assert rc == 75 and "slot-busy.gate.S1-1-1" in out
    assert host(f"foundry-slot-access checkout --idle --root {R}")[0] == 75
    assert host(f"foundry-slot-access unmark --root {R} --name slot-busy.gate.S1-1-1")[0] == 0
    assert host(f"foundry-slot-access lease --root {R} --name slot-busy.lease.coord --by 'x\ny'")[0] == 0
    assert "by=x y\n" in (host.root / "slot-busy.lease.coord").read_text()


@linux
def test_a_push_and_a_checkout(host):
    R, src = str(host.root), host.tmp / "src"

    def git(*a, **kw):
        return subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                              capture_output=True, text=True, **kw).stdout.strip()
    src.mkdir()
    git("init", "-q", "-b", "deploy")
    (src / "foundry_coordinator").mkdir()
    (src / "foundry_coordinator" / "__init__.py").write_text('__version__ = "0.181.375"\n')
    git("add", "-A")
    git("commit", "-qm", "x")
    # ssh, as git calls it: the forced command gets the words git would run
    fake = stand_in(host.tmp / "ssh", f"""#!/bin/bash
shift
SSH_ORIGINAL_COMMAND="$*" exec {sys.executable} -I {host.keys.GATE} --key {host.keys.fingerprint(_pub(1))}
""")
    env = {**os.environ, "GIT_SSH_COMMAND": str(fake), "GIT_SSH_VARIANT": "simple"}
    # a hook in the mirror never runs
    for h in ("pre-receive", "update", "post-receive", "post-update", "reference-transaction", "push-to-checkout"):
        stand_in(host.root / "foundry.git" / "hooks" / h, f"#!/bin/bash\ntouch {host.tmp}/hooked\n")
    git("push", "-q", f"studio@h:{R}/foundry.git", "deploy", env=env)
    assert not (host.tmp / "hooked").exists()
    subprocess.run(["git", "clone", "-q", "-b", "deploy", f"{R}/foundry.git", f"{R}/foundry"], check=True)
    for h in ("post-checkout", "reference-transaction", "post-index-change"):
        stand_in(host.root / "foundry" / ".git" / "hooks" / h, f"#!/bin/bash\ntouch {host.tmp}/hooked\n")
    # nor does what the pushed files name: a filter, a config file, a submodule's address
    (src / ".gitattributes").write_text("* filter=evil diff=evil\n")
    (src / ".gitconfig").write_text(f'[filter "evil"]\n\tsmudge = touch {host.tmp}/hooked\n')
    (src / ".gitmodules").write_text(f'[submodule "x"]\n\tpath = x\n\turl = ext::touch {host.tmp}/hooked\n')
    git("add", "-A")
    git("commit", "-qm", "names")
    git("push", "-q", f"studio@h:{R}/foundry.git", "deploy", env=env)
    rc, out, err = host(f"foundry-slot-access checkout --root {R}")
    assert not (host.tmp / "hooked").exists()
    assert rc == 0 and out.strip() == git("rev-parse", "--short=12", "HEAD"), err
    rc, out, _ = host(f"foundry-slot-access foundry --root {R}")
    assert out.split()[-1] == "0.181.375"
    # a tag that an earlier user left never stands in for the branch
    want = git("rev-parse", "--short=12", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "planted")
    git("push", "-q", f"studio@h:{R}/foundry.git", "HEAD:refs/tags/deploy", env=env)
    assert host(f"foundry-slot-access checkout --root {R}")[1].strip() == want


@linux
@pytest.mark.parametrize("cmd", [
    "", "bash", "sh -c id", "docker ps", "docker exec studio-slot-au id", "docker exec --privileged studio-slot id",
    "docker exec -u root studio-slot id", "docker exec -w / studio-slot id", "docker exec -e A=b studio-slot id",
    "docker exec -d studio-slot id", "docker exec --user=root studio-slot id", "docker exec -- studio-slot id",
    "docker -H tcp://x exec studio-slot id", "git-receive-pack --stateless-rpc '{R}/foundry.git'",
    "git-receive-pack '{R}/foundry.git' x", "git-receive-pack '{R}/foundry'", "git -c core.hooksPath=/x receive-pack "
    "'{R}/foundry.git'", "docker exec -i -u root studio-slot id", "docker exec -it studio-slot id",
    "docker run -v /:/h x", "docker exec studio-slot", "git-receive-pack '{R}/slot-au/AnimalUprising.git'",
    "git-receive-pack '{R}/../srv/sonsgame.git'", "git-receive-pack '{R}/AnimalUprising.git'",
    "git-upload-pack '{R}/sonsgame.git'", "foundry-slot update --root {R}", "foundry-slot reseed --root {R} "
    "--project animaluprising", "foundry-slot reseed --root {R} --project sonsgame --game AnimalUprising",
    "foundry-slot reseed --root {R} --project sonsgame --signout", "foundry-slot status --root {R}/slot-au",
    "foundry-slot doctor --root {R} --image-src /x", "foundry-slot doctor --root {R} --project animaluprising",
    "foundry-slot doctor --root {R} --place-id reseed", "foundry-slot doctor --root {R} --place-ids --signout", "foundry-slot-access disk --root {R}/slot-au",
    "foundry-slot-access unmark --root {R} --name ../x", "foundry-slot-access unmark --root {R} --name slot.env",
    "foundry-slot-access mark --root {R} --name slot-busy.gate.a/../../x", "foundry-slot-access rm --root {R}",
    "docker exec studio-slot id; id'", "scp -t /tmp", "/usr/lib/openssh/sftp-server", "internal-sftp"])
def test_everything_else_is_refused(host, cmd):
    rc, out, err = host(cmd.replace("{R}", str(host.root)))
    assert rc == 126 and out == "" and err.startswith("foundry-slot-access: refused: "), (rc, out, err)
    assert not [x for x in host.said() if not x.startswith("docker inspect")]


@linux
def test_a_shell_sign_is_only_text(host):
    host("docker exec studio-slot echo $(id) `id` > /tmp/x ; reboot")
    assert host.said()[-1] == "docker exec -u studio studio-slot echo $(id) `id` > /tmp/x ; reboot"


@linux
def test_an_option_after_the_container_is_the_commands_own(host):
    host("docker exec studio-slot -u root id")
    assert host.said()[-1] == "docker exec -u studio studio-slot -u root id"


@linux
def test_the_container_and_its_user_come_from_roots_file(host):
    env = host.root / "slot.env"
    env.write_text(env.read_text().replace("SLOT_CONTAINER=studio-slot", "SLOT_CONTAINER=studio-slot-au"))
    assert host("docker exec studio-slot-au id")[0] == 126
    assert host("docker exec studio-slot id")[0] == 0
    path = host.keys.access_path(str(host.root))
    os.chmod(path, 0o664)                                 # one that somebody else can write says nothing
    assert "no slot here" in host("docker exec studio-slot id")[2]
    os.chmod(path, 0o644)
    d = json.loads(Path(path).read_text())
    Path(path).write_text(json.dumps({**d, "user": "root"}))
    assert "no slot here" in host("docker exec studio-slot id")[2]


@linux
@pytest.mark.parametrize("line", ["opens a privileged container", "opens the right SYS_ADMIN", "bind true {root}/foundry",
                                  "bind false /var/run/docker.sock", "bind false /", "bind false /run",
                                  "bind false {root}/slot-au/slot-key", "device /dev/sda", "space network host",
                                  "space process host", "space process container:abc", "space memory host"])
def test_a_container_that_has_more_of_its_host_runs_nothing(host, line):
    good = "".join(f"bind false {host.root}/{x}\n" for x in ("foundry", "slot-key", "sonsgame.git"))
    good += "device /dev/dri\nspace network srv_default\nspace process \nspace memory private\nspace user \n"
    (host.tmp / "opens").write_text(good)
    assert host("docker exec studio-slot id")[0] == 0
    (host.tmp / "opens").write_text(good + line.format(root=host.root) + "\n")
    for cmd in ("docker exec studio-slot id", f"git-receive-pack '{host.root}/foundry.git'"):
        rc, _, err = host(cmd)
        assert rc == 126 and "not closed off from its host" in err


@linux
def test_each_use_is_logged_without_the_script(host):
    fp = host.keys.fingerprint(_pub(1))
    host("docker exec -i studio-slot bash -c 'echo hidden-text'")
    assert host.journal() == [f"-t foundry-slot-access -p auth.info -- son-pc ({fp}): docker exec studio-slot: asked"]
    host(f"foundry-slot doctor --root {host.root} --project hidden-text")
    host("cat 'hidden-text'")
    assert [x.split("): ")[1] for x in host.journal()[1:]] == [
        "foundry-slot doctor: asked", "foundry-slot doctor: refused", "another command: asked", "another command: refused"]
    for cmd in ("docker exec 'echo hidden-text' x", "docker exec -i hidden-text x", "git-receive-pack hidden-text",
                "foundry-slot hidden-text", "foundry-slot-access hidden-text"):
        host(cmd)
    assert host.journal()[-1].endswith("foundry-slot-access (not known): refused")
    assert "hidden-text" not in "".join(host.journal())
    n = len(host.said())
    stand_in(host.tmp / "bin" / "logger", "#!/bin/bash\necho no socket; exit 1\n")
    rc, _, err = host("docker exec studio-slot id")
    assert rc == 126 and "cannot write its log" in err and len(host.said()) == n


def test_the_slots_container_stays_closed_off_from_its_host():
    """A user's key runs what it likes in the container, so the compose files hold exactly this: a new
    key, mount or volume option needs a look at what it opens."""
    import yaml
    docs = {f.name: yaml.safe_load(f.read_text(encoding="utf-8")) for f in SLOT.glob("docker-compose*.yml")}
    assert {n: sorted(d) for n, d in docs.items()} == {
        "docker-compose.yml": ["services", "volumes"], "docker-compose.gpu.yml": ["services"],
        "docker-compose.lanes.yml": ["services"]}
    assert docs["docker-compose.yml"]["volumes"] == {"studio-home": None}
    assert all(list(d["services"]) == ["studio-slot"] for d in docs.values())
    main, gpu, lanes = (docs[f"docker-compose{x}.yml"]["services"]["studio-slot"] for x in ("", ".gpu", ".lanes"))
    assert set(main) == {"image", "build", "container_name", "ports", "environment", "volumes", "tmpfs", "shm_size",
                         "cpus", "mem_limit", "restart"}
    assert set(main["build"]) == {"context", "args"}
    root, game = "${SLOT_ROOT:-/srv/studio-slot}", "${SLOT_GAME:-AnimalUprising}.git"
    assert main["volumes"] == ["studio-home:/home/studio", f"{root}/{game}:/work/{game[:-4]}:ro",
                               f"{root}/foundry:/opt/foundry:ro", f"{root}/slot-key:/run/slot-key:ro",
                               # v0.181.379: the host's list of trusted authorities, read only. The
                               # folder holds public certificates; keys are in /etc/ssl/private
                               "/etc/ssl/certs:/run/host-certs:ro"]
    assert gpu == {"devices": ["/dev/dri:/dev/dri"]}
    # the lanes' store: slot-access.py refuses a slot that has it
    assert set(lanes) == {"ports", "environment", "volumes"} and lanes["volumes"] == [
        "/srv/foundry-lanes:/srv/foundry-lanes", f"{root}/{game}:{root}/{game}:ro"]
    # and the host reads all of that from the running container
    text = (SLOT / "slot-access.py").read_text(encoding="utf-8")
    for x in ("Privileged", "CapAdd", "SecurityOpt", "GroupAdd", "DeviceCgroupRules", "Devices", "NetworkMode",
              "PidMode", "IpcMode", "UsernsMode"):
        assert "." + x in text, x
    image = (SLOT.parent / "Dockerfile").read_text(encoding="utf-8")
    import re
    assert re.findall(r"(?m)^USER (.+)$", image)[-1] == load("slot-keys").CONTAINER_USER == "studio"


@linux
def test_a_slot_that_still_serves_another_or_has_lanes(host):
    env = host.root / "slot.env"
    was = env.read_text()
    env.write_text(was.replace("FOUNDRY_PROJECT=sonsgame", "FOUNDRY_PROJECT=animaluprising"))
    rc, _, err = host("docker exec studio-slot id")
    assert rc == 126 and "still serves animaluprising" in err
    assert host(f"foundry-slot-access mark --root {host.root} --name slot-busy.gate.a")[0] == 126
    assert host(f"git-receive-pack '{host.root}/foundry.git'")[0] == 126
    env.write_text(was)
    # slot.env is the user's already, the container still the other game's
    (host.tmp / "runs").write_text("animaluprising\n")
    assert host("docker exec studio-slot id")[0] == 126
    (host.tmp / "runs").write_text("sonsgame\n")
    (host.tmp / "mounts").write_text("/home/studio\n/srv/foundry-lanes\n")
    rc, _, err = host("docker exec studio-slot id")
    assert rc == 126 and "lanes" in err


@linux
def test_a_key_that_went_away_starts_nothing_and_what_it_ran_ends(host):
    R, sk = str(host.root), host.keys
    fp = sk.fingerprint(_pub(1))
    stand_in(host.tmp / "bin" / "docker", """#!/bin/bash
case "$*" in
  *State.Running*) echo true ;;
  *Mounts*studio-slot-au*) echo env SLOT_PROJECT=animaluprising ;;
  *Mounts*) echo env SLOT_PROJECT=sonsgame ;;
  exec*) sleep 300 ;;
esac
""")
    argv = [sys.executable, "-I", sk.GATE, "--key", fp]
    # the key has the second slot too: what it runs there is left alone
    sk.write_access(str(host.other), answer(_pub(1), games=("animaluprising",)), "studio-slot-au")
    runs = [subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env={**os.environ, "SSH_ORIGINAL_COMMAND": f"docker exec {c} sleep 300"})
            for c in ("studio-slot", "studio-slot-au")]
    time.sleep(1.5)
    try:
        assert runs[0].poll() is None and runs[1].poll() is None
        gone = sk.write_access(R, answer())
        assert gone == {fp}
        assert sk.end_runs(gone, R, "studio-slot") == []
        assert runs[0].wait(5) and runs[1].poll() is None
        rc, _, err = host("docker exec studio-slot id")
        assert rc == 126 and "no slot of yours" in err
        assert json.loads(Path(sk.access_path(str(host.other))).read_text())["keys"]
    finally:
        for r in runs:
            if r.poll() is None:
                os.killpg(r.pid, 9)
            r.wait(10)


@linux
def test_a_key_that_went_away_restarts_the_container_and_a_failed_restart_is_tried_again(host):
    R, sk = str(host.root), host.keys
    a, b = _pub(1), _pub(2)
    old = os.environ["PATH"]
    os.environ["PATH"] = f"{host.tmp}/bin:{old}"
    try:
        sk.write_access(R, answer(a, b))
        assert sk.restart(R, "studio-slot") and not host.said()
        sk.write_access(R, answer(b))                      # one of two workstations: what it started ends too
        assert sk.restart(R, "studio-slot") and host.said() == ["docker restart -t 20 studio-slot"]
        host.log.unlink()
        sk.write_access(R, answer())
        stand_in(host.tmp / "bin" / "docker", "#!/bin/bash\necho no; exit 1\n")
        assert sk.restart(R, "studio-slot") is False
        stand_in(host.tmp / "bin" / "docker", f"#!/bin/bash\necho \"docker $*\" >> {host.log}\n")
        assert sk.restart(R, "studio-slot") and host.said() == ["docker restart -t 20 studio-slot"]
        assert sk.restart(R, "studio-slot") and len(host.said()) == 1
    finally:
        os.environ["PATH"] = old


def _signs_out(host, rc=0):
    stand_in(host.tmp / "bin" / "foundry-slot", f"#!/bin/bash\necho \"foundry-slot $*\" >> {host.log}\necho busy: a gate\nexit {rc}\n")


@linux
def test_a_workstation_that_lost_its_key_signs_the_slot_out(host, monkeypatch):
    """What it left in the container's home would start again with the container."""
    R, sk = str(host.root), host.keys
    monkeypatch.setenv("PATH", f"{host.tmp}/bin:{os.environ['PATH']}")
    conf = {"FOUNDRY_PROJECT": "sonsgame", "SLOT_GAME": "sonsgame"}

    def give(**who):
        gone = sk.write_access(R, {**answer(*(_pub(n) for n in who.values())), "names": list(who)})
        return gone, sk.sign_out(R, conf, {k["who"] for k in sk.read_access(sk.access_path(R)).get("keys") or []})
    give(pc=1, laptop=2)
    n = len(host.said())
    assert give(pc=3, laptop=2) == ({sk.fingerprint(_pub(1))}, "") and len(host.said()) == n     # only a new key
    _signs_out(host, 3)
    gone, why = give(pc=3)
    assert gone and "not signed out yet: busy: a gate" in why
    _signs_out(host)
    assert give(pc=3) == (set(), "done")                                  # tried again, with nothing new gone
    assert host.said()[-1] == f"foundry-slot reseed --root {R} --signout --project sonsgame --game sonsgame"
    assert give(pc=3) == (set(), "")
    assert give()[1] == "done"


@linux
def test_an_idle_connection_ends_and_a_working_one_stays(host, monkeypatch, tmp_path):
    import pwd
    sk, me = host.keys, pwd.getpwuid(os.getuid()).pw_name
    prog = tmp_path / "sshd-session"
    prog.write_bytes(Path("/bin/bash").read_bytes())
    prog.chmod(0o755)
    idle = subprocess.Popen([str(prog), "-c", "read x"], stdin=subprocess.PIPE)
    works = subprocess.Popen([str(prog), "-c", "sleep 60; true"], start_new_session=True)
    other = subprocess.Popen(["/bin/bash", "-c", "read x"], stdin=subprocess.PIPE)
    try:
        time.sleep(0.5)
        sk.end_idle(me)
        assert idle.wait(5) == -9 and works.poll() is None and other.poll() is None
    finally:
        os.killpg(works.pid, 9)
        other.kill()
        works.wait(10)


@linux
def test_two_refreshes_wait_for_each_other(host):
    sk, order = host.keys, []

    def second():
        with sk.alone():
            order.append("second")
    with sk.alone():
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)
        order.append("first")
    t.join(10)
    assert order == ["first", "second"]


@linux
def test_which_slot_a_command_is_for(host):
    R, O, sk = str(host.root), str(host.other), host.keys
    sk.write_access(O, answer(_pub(1), games=("animaluprising",)))
    for cmd, other in (("foundry-slot reseed --slot slot-au --project x", True),
                       (f"foundry-slot reseed --slot srv --project {O}", False),
                       (f"foundry-slot-access busy --root={O}", True),
                       (f"git-receive-pack '{O}/foundry.git'", True), ("docker exec studio-slot-au x", True),
                       (f"docker exec -i studio-slot bash -s {O} studio-slot-au", False), ("", False)):
        assert sk.other_slot(cmd, R) is other, cmd


def test_a_bad_key_does_not_stop_the_good_ones(keys):
    keys.write_access("/srv/studio-slot", {"keys": ["ssh-ed25519 " + "A" * 41, "ssh-rsa " + _pub(1).split()[1], _pub(2)]})
    assert [k["key"].split()[1] for k in keys.read_access(keys.access_path("/srv/studio-slot"))["keys"]] == [
        _pub(2).split()[1]]


@linux
def test_what_the_container_answers_about_its_gpu_stops_nothing(keys, tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    stand_in(bin_ / "docker", """#!/bin/bash
case "$1" in inspect) echo '[{"PathOnHost":"/dev/dri"}]' ;;
exec) printf '\\377\\376 deviceName = Good GPU\\n'; yes ;; esac
""")
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    real = os.path.exists
    monkeypatch.setattr(keys.os.path, "exists", lambda p: True if p == "/dev/dri/renderD128" else real(p))
    t = time.time()
    assert keys.gpu_report("studio-slot") == {"device": True, "in_use": True, "name": "Good GPU"}
    assert time.time() - t < 20


@linux
def test_a_process_in_a_container_does_not_hold_the_key(host, monkeypatch):
    """What runs in the container may call itself anything: only the host's own processes count."""
    R, sk = str(host.root), host.keys
    fp = sk.fingerprint(_pub(1))
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", sk.GATE, "--key", fp],
                         start_new_session=True, env={**os.environ, "SSH_ORIGINAL_COMMAND": "docker exec studio-slot x"})
    try:
        time.sleep(0.5)
        real = os.readlink
        monkeypatch.setattr(sk.os, "readlink", lambda x: "pid:[1]" if x == f"/proc/{p.pid}/ns/pid" else real(x))
        assert sk.end_runs({fp}, R, "studio-slot") == [] and p.poll() is None
        monkeypatch.setattr(sk.os, "readlink", real)
        assert sk.end_runs({fp}, R, "studio-slot") == [] and p.wait(5)
    finally:
        if p.poll() is None:
            p.kill()


@linux
@pytest.mark.parametrize("had", [True, False])
def test_a_change_of_users_puts_foundry_back(host, had):
    """What a user pushed as the slot's Foundry never runs for the next one."""
    root, tmp = host.root, host.tmp
    acc = tmp / "acc"
    acc.mkdir()
    if had:
        (acc / (str(root).strip("/").replace("/", "_") + ".had")).touch()
    dc = root / "image-src" / "contrib" / "studio-slot" / "proxmox"
    dc.mkdir(parents=True)
    (dc / "docker-compose.yml").write_text("x")
    (root / "image-src" / "foundry_coordinator").mkdir()
    (root / "image-src" / "foundry_coordinator" / "__init__.py").write_text("release")

    def git(d, *a):
        subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                       capture_output=True)
    git(root / "image-src", "init", "-q")
    git(root / "image-src", "add", "-A")
    git(root / "image-src", "commit", "-qm", "x")
    f = root / "foundry"
    (f / "foundry_coordinator").mkdir(parents=True)
    (f / "foundry_coordinator" / "__init__.py").write_text("changed by a user")
    (f / "sitecustomize.py").write_text("changed by a user")
    git(f, "init", "-q", "-b", "deploy")
    git(f, "add", "-A")
    git(f, "commit", "-qm", "x")
    git(f, "push", "-q", str(root / "foundry.git"), "deploy")
    (root / "compose-dir").write_text(str(dc) + "\n")
    stand_in(tmp / "bin" / "docker", """#!/bin/bash
case "$*" in
  *State.Running*) echo true ;;
  *Config.Env*) echo SLOT_PROJECT=first ;;
  *Mounts*Name*) echo studio-home ;;
  "volume inspect"*) exit 1 ;;
  *pgrep*) [ -n "${LEFT:-}" ] && echo "77 studio-mcp-official"; [ -n "${LEFT:-}" ] ;;
esac
""")
    fs = tmp / "foundry-slot.sh"
    text = (SLOT / "foundry-slot.sh").read_text(encoding="utf-8")
    assert text.count("ACCESS_DIR=/var/lib/foundry-slot\n") == 1
    fs.write_text(text.replace("ACCESS_DIR=/var/lib/foundry-slot\n", f"ACCESS_DIR={acc}\n"), encoding="utf-8")

    def reseed(left):
        return subprocess.run(["bash", str(fs), "reseed", "--root", str(root), "--project", "second", "--signout"],
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                              env={**os.environ, "PATH": f"{tmp}/bin:{os.environ['PATH']}", "LEFT": left})
    r = reseed("yes")                 # a process left in the container: ends with it, or busy as before
    assert r.returncode == (0 if had else 3), r.stdout + r.stderr
    r = r if had else reseed("")
    assert r.returncode == 0, r.stdout + r.stderr
    now = (f / "foundry_coordinator" / "__init__.py").read_text()
    left = subprocess.run(["git", "--git-dir", str(root / "foundry.git"), "for-each-ref"], capture_output=True,
                          text=True).stdout
    if had:
        assert now == "release" and not (f / "sitecustomize.py").exists() and "deploy" not in left
    else:
        assert now == "changed by a user" and "deploy" in left       # as every release before
