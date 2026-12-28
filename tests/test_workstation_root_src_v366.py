"""v0.181.366: workstation.sh never runs, as root, a file the foundry user can change.

Before, root ran the foundry user's venv Python (the machine-wide `provision`, its uninstall, the
JSON reads), api.py with the enrolment code from a folder that user owns, setup-host.sh from that
user's checkout, and copied that checkout's scripts into /usr/local, where root runs them later.
The foundry user is the account the coding agents run as.

Now root clones its own copy of the release (ROOT_SRC), checks its commit against the @commit
line of the release's signed SHA256SUMS, and takes all of that from there, on the system Python
from / without a user site. With no such copy, those steps are skipped with a warning.

The whole script runs here under Git Bash, with the harness of the R5b tests (recording stand-ins,
a local "GitHub", a router on 127.0.0.1); the synthetic release carries a foundry_client that
writes down how it was started, and a setup-host.sh that does the same."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import sys

import pytest

import tests.test_release_fetch_sh_v363 as H
from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import BASH, SSHKG
from tests.test_release_fetch_v363 import REL, git, sums
from tests.test_release_fetch_sh_v363 import (LOGGED, SLOT_KEY, WEB, WS, keys, posix,  # noqa: F401
                                              wipe)

pytestmark = H.pytestmark

# the release root clones: a foundry_client and a setup-host.sh that record how root ran them
RECORD = '''import json, os, sys
with open(os.path.join(os.environ["STUB_DIR"], "rootpy.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "file": __file__,
                        "no_user_site": sys.flags.no_user_site}) + "\\n")
'''
SETUP_HOST = '''#!/bin/bash
{ echo "script=$0"; echo "args=$*"; echo "code=$(cat)"; } > "$STUB_DIR/setuphost.txt"
'''
EXTRA = {"foundry_client/__init__.py": "",
         "foundry_client/__main__.py": RECORD,
         "foundry_client/provision/__init__.py": "",
         "foundry_client/provision/cli.py": "",
         "install/foundry-workstation.sh": "# foundry-workstation from the release\n",
         "install/workstation.sh": "# workstation.sh from the release\n",
         "contrib/studio-slot/proxmox/setup-host.sh": SETUP_HOST}


@pytest.fixture()
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "IMAGE", {**H.IMAGE, **EXTRA})
    h = H.Host(tmp_path)
    h.put(h.bin / "curl", LOGGED + WEB)
    h.put(h.bin / "ssh-keygen", f'#!/usr/bin/bash\nexec "{posix(SSHKG)}" "$@"\n')
    h.put(h.bin / "sha256sum", '#!/usr/bin/bash\nexec /usr/bin/sha256sum "$@"\n')
    h.put(h.bin / "realpath", '#!/usr/bin/bash\nexec /usr/bin/realpath "$@"\n')
    yield h
    h.stop()


def publish_sums(h, keys, commit: str) -> None:
    """The release's SHA256SUMS and its signature, as the installer's curl reads them."""
    body = ("\n".join(sums(commit)) + "\n").encode()
    (h.stub / "health").write_text(json.dumps({"version": REL}))
    (h.stub / "SUMS").write_bytes(body)
    (h.stub / "SIG").write_bytes(keys.sign(body))
    h.sign(h.gh, keys, sums(h.commit))           # the R5b block reads GitHub's own copy


def install(h, keys, *more, studio: bool = True, **env):
    """A new install with the tools on, and the router naming a Studio slot."""
    h.answer("workstation", h.doc("github"), studio={"slot": "slot-9", "code": "SCODE-7"})
    game = h.root / "game" / "game1"
    if not game.exists():
        game.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(game)], check=True)
        git(game, "commit", "-q", "--allow-empty", "-m", "g")
    args = ["--router", h.http.url, "--root", posix(h.root), "--no-start", "--code-stdin", *more]
    if not studio:
        args.append("--no-studio")
    return h.sh(WS, *args, code="FNDR-1", signers=keys.release, since=REL, **env)


def root_src(h) -> Path:
    return h.tmp / "local" / "lib" / "foundry-workstation" / "src"


def ran_as_root(h) -> list:
    p = h.stub / "rootpy.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def slash() -> str:
    """Where `cd /` puts the shell, as this Python sees it (Git Bash: its own folder)."""
    if os.name != "nt":
        return "/"
    r = subprocess.run([BASH, "-c", "cd / && pwd -W"], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def enrolled(h, router: str) -> None:
    """The foundry user's client says this machine is enrolled, with that router."""
    (h.stub / "enrolled").write_text(json.dumps({"enrolled": True, "projects": ["game1"],
                                                 "backend_url": router}))


def again(h, keys, *more, code: str = "", router=True, **env):
    """The installer once more on an installed machine: a repair (no code) or another code."""
    args = ([] if router is None else ["--router", router if isinstance(router, str) else h.http.url])
    args += ["--root", posix(h.root), "--no-start", *more]
    if code:
        args.append("--code-stdin")
    else:
        args.append("--repair")
    return h.sh(WS, *args, code=code, signers=keys.release, since=REL, **env)


def record(h) -> Path:
    return h.tmp / "local" / "lib" / "foundry-workstation" / "router.env"


def enrolls(h, n: int) -> int:
    return sum(1 for p, _ in h.http.seen[n:] if p == "/v1/foundry/enroll")


def same(a: str, b: str) -> bool:
    return Path(a).resolve() == Path(b).resolve()


def no_root_run_of_the_users_files(h, r) -> None:
    """In the log: root ran no venv Python and nothing in a folder the foundry user owns."""
    venv = posix(h.root / "venv")
    for ln in r.log.splitlines():
        if ln.startswith("as=root ") and ln.split(" ")[1] != "runuser":   # runuser: as the user
            assert " fpy " not in f"{ln} " and venv not in ln, ln
    api = [ln for ln in r.log.splitlines() if "api.py]" in ln and " python3 " in ln]
    assert api, r.log
    for ln in api:
        root = ln.startswith("as=root ")
        assert ("foundry-ws-root." in ln) is root, ln     # root's own api.py, in its own folder


def test_root_runs_only_its_own_signed_copy_of_the_release(host, keys):
    publish_sums(host, keys, host.commit)
    r = install(host, keys).ok()
    src = root_src(host)
    assert git(src, "rev-parse", "HEAD") == host.commit
    assert "root's own copy of v0.181.9400 in" in r.out and "(the commit its SHA256SUMS names)" in r.out
    assert not (src.parent / "src.new").exists()
    # the machine-wide tools: root's copy of foundry_client, from /, no user site, no game
    runs = ran_as_root(host)
    assert [x["argv"][:3] for x in runs] == [["provision", "--apply", "--machine-only"]], runs
    run = runs[0]
    assert same(run["file"], str(src / "foundry_client" / "__main__.py"))
    assert same(run["cwd"], slash()) and run["no_user_site"] == 1
    assert "--game" not in run["argv"] and "--enrollment" in run["argv"]
    # the game's own tools: the foundry user's Python, as that user
    assert any(ln.startswith("as=foundry fpy ") and "[--user-only]" in ln for ln in r.log.splitlines())
    # the Studio slot installer: from root's copy, with the code on stdin
    rec = (host.stub / "setuphost.txt").read_text(encoding="utf-8").splitlines()
    assert same(rec[0].split("=", 1)[1], str(src / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh"))
    assert rec[2] == "code=SCODE-7"
    # foundry-workstation: root-owned copies of root's copy
    lib = host.tmp / "local" / "lib" / "foundry-workstation"
    for name in ("foundry-workstation.sh", "workstation.sh"):
        assert (lib / name).read_bytes() == (src / "install" / name).read_bytes()
    assert "written by install/workstation.sh" in (host.tmp / "local" / "bin" / "foundry-workstation").read_text()
    no_root_run_of_the_users_files(host, r)


def test_another_commit_than_the_signed_one_stops_before_the_code_and_runs_nothing_as_root(host, keys):
    """The release's tag on GitHub names another commit than its signed SHA256SUMS. A new install
    stops before the code is used; a repair skips what root would run from it, and says so."""
    publish_sums(host, keys, host.old)
    n = len(host.http.seen)
    r = install(host, keys)
    assert r.rc == 1 and "stopped before the enrolment, the code is not used" in r.err, r.text
    assert f"not the signed {host.old}" in r.out and enrolls(host, n) == 0
    assert not root_src(host).exists() and ran_as_root(host) == []
    # installed with a good release, then a repair while GitHub's tag and the signed commit differ
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    enrolled(host, host.http.url)
    (host.stub / "rootpy.jsonl").unlink()
    (host.tmp / "local" / "bin" / "foundry-workstation").unlink()
    publish_sums(host, keys, host.old)
    host.answer("workstation", host.doc("github"), studio={"slot": "slot-9", "code": "SCODE-7"})
    r = again(host, keys).ok()
    assert f"not the signed {host.old}" in r.out
    assert git(root_src(host), "rev-parse", "HEAD") == host.commit      # the old copy is kept, unused
    assert not (root_src(host).parent / "src.new").exists()
    assert ran_as_root(host) == [] and not (host.stub / "setuphost.txt").exists()
    for says in ("the machine-wide tools were not installed or checked (root has no copy of v0.181.9400)",
                 "the Studio slot installer did not run (root has no copy of v0.181.9400)",
                 "foundry-workstation not written or updated (root has no copy of v0.181.9400)",
                 "NOT DONE: root had no checked copy of v0.181.9400"):
        assert says in r.out, r.out
    assert not (host.tmp / "local" / "bin" / "foundry-workstation").exists()
    # the foundry user's own steps go on
    assert any(ln.startswith("as=foundry fpy ") and "[--user-only]" in ln for ln in r.log.splitlines())
    no_root_run_of_the_users_files(host, r)


def test_root_keeps_its_copy_while_it_is_the_signed_commit_and_replaces_a_changed_one(host, keys):
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    src = root_src(host)

    def cloned(r) -> bool:
        return any(ln.startswith("as=root git ") and "[clone]" in ln for ln in r.log.splitlines())
    r = install(host, keys, studio=False).ok()
    assert not cloned(r) and git(src, "rev-parse", "HEAD") == host.commit
    # someone moved root's copy to another commit: it is cloned again
    (src / "planted.txt").write_text("x")
    git(src, "add", "planted.txt")
    git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "planted")
    r = install(host, keys, studio=False).ok()
    assert cloned(r) and git(src, "rev-parse", "HEAD") == host.commit and not (src / "planted.txt").exists()


def test_the_uninstall_removes_the_machine_tools_only_with_roots_own_copy(host, keys):
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    (host.stub / "rootpy.jsonl").unlink()
    un = ["--uninstall", "--keep-state", "--keep-game", "--yes", "--root", posix(host.root)]
    r = host.sh(WS, *un).ok()
    runs = ran_as_root(host)
    assert [x["argv"][:3] for x in runs] == [["provision", "--uninstall", "--machine-only"]], runs
    assert same(runs[0]["cwd"], slash()) and runs[0]["no_user_site"] == 1
    assert any(ln.startswith("as=foundry fpy ") and "[--user-only]" in ln for ln in r.log.splitlines())
    # foundry-workstation and root's copy go with it
    assert not (host.tmp / "local" / "bin" / "foundry-workstation").exists() and not root_src(host).exists()
    # an install from before v0.181.366: no root copy, so the checkout's code is not run as root
    install(host, keys, studio=False).ok()
    wipe(root_src(host))
    (host.stub / "rootpy.jsonl").unlink()
    r = host.sh(WS, *un).ok()
    assert ran_as_root(host) == []
    assert "the machine-wide tools stay (no root-owned copy of Foundry in" in r.out
    for ln in r.log.splitlines():
        assert not (ln.startswith("as=root ") and " fpy " in f"{ln} "), ln


def test_root_src_takes_only_a_release_number(tmp_path):
    """The release number comes from the enrolment file, which the foundry user's code writes on a
    repair: anything but n.n.n is refused before it reaches a URL or git."""
    t = H.text_of(WS)
    fn = t[t.index("root_src() {"):t.index("\n}\n", t.index("root_src() {")) + 3]
    # "" too: it once matched the empty marker of a copy already checked
    for bad in ("0.181.9400;id", "0.181", "../0.181.9400", "0.181.9400 x", "v0.181.9400", "0.181.400x", "1.2.3.4", ""):
        r = subprocess.run([BASH, "-c", 'warn() { echo "! $*"; }; ok() { echo "ok $*"; }\n'
                            'sums_load() { echo LOADED; }\n' + fn + '\nROOT_SRC_OK=""; root_src "$1"; echo "rc=$?"',
                            "x", bad], capture_output=True, text=True, timeout=60)
        assert "rc=1" in r.stdout and "is not a release number (n.n.n)" in r.stdout, (bad, r.stdout)
        assert "LOADED" not in r.stdout


def test_root_never_names_the_users_python_or_checkout_as_a_program():
    """Every Python root starts is the system python3 (rpy, src_py); the venv's runs as the user."""
    t = H.text_of(WS)
    for ln in t.splitlines():
        s = ln.strip().replace('[ -x "$FPY" ]', "")
        if s.startswith("#") or '"$FPY"' not in s:
            continue
        assert "as_user" in s or "uctl" in s or s.startswith("echo"), s
    assert "python3 -I" not in t and t.count('rpy() { (cd / && python3 -s "$@"); }') == 1
    assert 'bash "$ROOT/app/' not in t and '"$ROOT/app/install/' not in t
    assert 'API="$RWORK/api.py"' in t and 'as_user tee "$WORK/api.py" >/dev/null < "$API"' in t
    # root writes in the foundry user's folders only as that user: no chown, cp or > there
    assert 'chown "$USER_NAME" "$ENROLL"' not in t and 'cp "$IMPORT"' not in t and '> "$WORK/' not in t
    assert 'ENROLL="$RWORK/enroll.json"' in t and '"$ROOT/game" "$ROOT/state"' not in t.split("as_user mkdir -p")[0]


def test_root_keeps_its_own_record_of_the_router_and_a_repair_uses_it(host, keys):
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    assert record(host).read_text() == f"ROUTER={host.http.url}\nFINGERPRINT=\n"
    # the foundry user's client names another router: a repair with no --router uses root's record
    enrolled(host, "http://127.0.0.1:9/elsewhere")
    host.answer("workstation", host.doc("github"), studio={"slot": "slot-9", "code": "SCODE-7"})
    r = again(host, keys, router=None).ok()
    assert f"[--router] [{host.http.url}]" in r.log and "elsewhere" not in r.log
    assert "root keeps no record" not in r.out and (host.stub / "setuphost.txt").exists()
    # a code for another project, with no --router: to root's record too
    n = len(host.http.seen)
    r = again(host, keys, "--no-studio", code="FNDR-2", router=None).ok()
    assert enrolls(host, n) == 1


def test_without_roots_record_the_users_address_gets_no_code_and_no_studio_installer(host, keys):
    """A machine installed before v0.181.366: root has no record, and the address in the foundry
    user's settings is that user's to change."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    record(host).unlink()
    (host.stub / "setuphost.txt").unlink(missing_ok=True)
    enrolled(host, host.http.url)
    host.answer("workstation", host.doc("github"), studio={"slot": "slot-9", "code": "SCODE-7"})
    r = again(host, keys, router=None).ok()               # a repair goes on, without those two
    assert "the Studio slot installer did not run: the router address comes from the foundry user's settings" in r.out
    assert not (host.stub / "setuphost.txt").exists() and not record(host).exists()
    assert "root keeps no record of this machine's router" in r.out
    n = len(host.http.seen)
    r = again(host, keys, code="FNDR-2", router=None)
    assert r.rc == 1 and "which root does not send a code to" in r.err and "the code is not used" in r.err
    assert enrolls(host, n) == 0
    # handed over by an installer before v0.181.366 (it names no origin): the same on this machine
    r = again(host, keys, code="FNDR-2", FOUNDRY_ROUTER_FROM="")
    assert r.rc == 1 and "which root does not send a code to" in r.err and enrolls(host, n) == 0
    # ... but not when it is root's own record, or the operator gives --router to this installer
    r = again(host, keys, "--no-studio", code="FNDR-2").ok()
    assert enrolls(host, n) == 1 and record(host).exists()
    r = again(host, keys, "--no-studio", code="FNDR-3", FOUNDRY_ROUTER_FROM="").ok()
    assert enrolls(host, n) == 2


def test_root_runs_no_release_before_the_root_fix(host, keys):
    """v0.181.365's scripts still run the foundry user's Python as root. On a machine that has
    that user's checkout there is no hand-over to one, and root's own copy never is one (its
    release number comes from the enrolment answer, which that user's code writes)."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    record(host).unlink()
    enrolled(host, host.http.url)
    (host.stub / "health").write_text(json.dumps({"version": "0.181.365"}))
    r = again(host, keys, router=None, FOUNDRY_SETUP_MATCHED="")
    assert r.rc == 1 and "the router runs v0.181.365, older than v0.181.366" in r.err, r.text
    assert "update the router first. Stopped, nothing changed" in r.err
    assert "raw.githubusercontent.com" not in r.log, r.log      # no older installer fetched
    # that user empties $ROOT for a moment (its checkout and venv moved away): $ROOT itself,
    # which that user cannot remove, decides (with --router and a code, as on a new machine)
    moved = [d for d in ("app", "venv") if (host.root / d).exists()]
    for d in moved:
        (host.root / d).rename(host.root / f".{d}")
    n = len(host.http.seen)
    r = again(host, keys, code="FNDR-2", FOUNDRY_SETUP_MATCHED="")
    for d in moved:
        (host.root / f".{d}").rename(host.root / d)
    assert r.rc == 1 and "the router runs v0.181.365, older than v0.181.366" in r.err, r.text
    assert "raw.githubusercontent.com" not in r.log and enrolls(host, n) == 0, r.log
    t = H.text_of(WS)
    fn = t[t.index("rel_ge() {"):t.index("\n}\n", t.index("rel_ge() {")) + 3]
    fn += t[t.index("root_src() {"):t.index("\n}\n", t.index("root_src() {")) + 3]
    r = subprocess.run([BASH, "-c", 'warn() { echo "! $*"; }; ok() { echo "ok $*"; }; die() { echo "DIE $*"; exit 1; }\n'
                        'sums_load() { echo LOADED; }\nROOT_SAFE_FROM=0.181.366; USER_NAME=foundry\n' + fn
                        + '\nROOT_SRC_OK=""; root_src 0.181.365; echo "rc=$?"'], capture_output=True, text=True, timeout=60)
    assert "rc=1" in r.stdout and "v0.181.365 is older than v0.181.366" in r.stdout and "LOADED" not in r.stdout


def test_the_foundry_users_copy_of_the_enrolment_has_no_studio_code(host, keys):
    """Root keeps its copy in its own folder; the foundry user's commands get theirs, without the
    Studio slot's one-time code (only root's setup-host.sh uses it)."""
    publish_sums(host, keys, host.commit)
    r = install(host, keys).ok()
    applied = json.loads((host.stub / "applied.json").read_text())     # what `workstation apply` read
    assert applied["studio"] == {"slot": "slot-9"} and applied["key"] == SLOT_KEY
    assert (host.stub / "setuphost.txt").read_text(encoding="utf-8").splitlines()[2] == "code=SCODE-7"
    for ln in r.log.splitlines():      # the fresh work folder itself, yes; nothing in it
        if ln.startswith("as=root chown") and "foundry-ws." in ln:
            assert "/" not in ln.split("foundry-ws.", 1)[1], ln


def test_roots_read_of_the_owner_file_follows_no_link(tmp_path):
    """api.py runs as root and reads machine-owner and client.toml in the foundry user's folder."""
    t = H.text_of(WS)
    fn = t[t.index("def _owner_fields():"):t.index("cmd = sys.argv[1]")]
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("root:$6$verysecret")
    try:
        os.symlink(secret, cfg / "machine-owner")
        os.symlink(secret, cfg / "client.toml")
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    prog = "import os, sys\n" + fn + "\nprint(_owner_fields())"
    env = {**os.environ, "FOUNDRY_CLIENT_CONFIG": str(cfg / "client.toml")}
    r = subprocess.run([sys.executable, "-c", prog], capture_output=True, text=True, env=env, timeout=60)
    assert "verysecret" not in r.stdout and "'machine_owner': ''" in r.stdout, r.stdout + r.stderr
    for p in (cfg / "machine-owner", cfg / "client.toml"):
        p.unlink()
    (cfg / "machine-owner").write_text("victor\n")
    (cfg / "client.toml").write_text('[workspace]\nproject = "game1"\n')
    r = subprocess.run([sys.executable, "-c", prog], capture_output=True, text=True, env=env, timeout=60)
    assert "'machine_owner': 'victor'" in r.stdout and "'has_client': True" in r.stdout, r.stdout + r.stderr


def test_help_shows_the_whole_header():
    r = subprocess.run([BASH, str(Path(H.ROOT) / WS), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "the running\n# client is restarted so it keeps none of the old ones)." in r.stdout
    assert "set -euo pipefail" not in r.stdout and "v0.181.366" in r.stdout


def test_foundry_workstation_status_never_runs_the_venv_as_root(tmp_path):
    """`foundry-workstation status` as root with no foundry user any more: the venv is that
    user's, so root does not run it (before, it ran it directly)."""
    fw = H.text_of("install/foundry-workstation.sh")
    bins = tmp_path / "bin"
    bins.mkdir()
    for name, body in (("id", 'if [ "$1" = -u ] && [ -z "$2" ]; then echo 0; exit 0; fi; exit 1'),
                       ("getent", "exit 2"), ("runuser", 'echo "RUNUSER $*"')):
        stand_in(bins / name, "#!/bin/sh\n" + body + "\n")
    root = tmp_path / "srv"
    (root / "venv" / "bin").mkdir(parents=True)
    stand_in(root / "venv" / "bin" / "python", '#!/bin/sh\necho "VENV RAN $*"\n')
    script = tmp_path / "fw.sh"
    script.write_text(fw, encoding="utf-8", newline="\n")
    r = subprocess.run([BASH, posix(script), "status", "--root", posix(root)], capture_output=True,
                       text=True, timeout=60, env={**os.environ, "PATH": posix(bins) + ":" + os.environ.get("PATH", "")})
    assert "VENV RAN" not in r.stdout + r.stderr and "RUNUSER" not in r.stdout, r.stdout + r.stderr
    assert "no foundry user: root does not run" in r.stderr and r.returncode != 0


def test_roots_record_counts_only_on_a_machine_that_is_enrolled(host, keys):
    """A record left from an earlier install never picks the router for a new enrolment."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    assert record(host).exists() and not (host.stub / "enrolled").exists()
    n = len(host.http.seen)
    r = again(host, keys, code="FNDR-2", router=None)
    assert r.rc != 0 and "no router address" in r.err, r.text
    assert enrolls(host, n) == 0


def test_a_reenrolment_handed_over_by_an_older_installer_is_not_refused(host, keys):
    """An installer before v0.181.366 in --reenrol mode reads no settings: its --router is the
    operator's, also on a machine in service with no record of root's."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    record(host).unlink()
    enrolled(host, host.http.url)
    n = len(host.http.seen)
    again(host, keys, "--reenrol", "--no-studio", code="FNDR-2", FOUNDRY_ROUTER_FROM="").ok()
    assert enrolls(host, n) == 1 and record(host).exists()


def test_a_bad_signature_on_a_repair_skips_roots_steps_and_says_so(host, keys):
    """After the enrolment a signature that does not verify is no stop with "nothing changed"
    (the repair has changed things by then): root runs nothing of the release, and the run says
    NOT DONE."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    enrolled(host, host.http.url)
    (host.stub / "SIG").write_bytes(keys.sign((host.stub / "SUMS").read_bytes(), "other"))
    (host.stub / "rootpy.jsonl").unlink()
    r = again(host, keys).ok()
    assert "v0.181.9400's SHA256SUMS did not pass its signature check" in r.out, r.text
    assert "NOT DONE: root had no checked copy of v0.181.9400" in r.out
    assert "nothing changed" not in r.out + r.err and "verify): stopped" not in r.out + r.err
    assert "its signature does not verify)" in r.out + r.err and ran_as_root(host) == []


def test_a_repair_with_the_game_folder_gone_fetches_the_repo_key_as_the_foundry_user(host, keys):
    """The repo key is fetched once more into the foundry user's copy of the enrolment (root's own
    copy lies in a folder that user cannot write), and applied from there."""
    publish_sums(host, keys, host.commit)
    install(host, keys, studio=False).ok()
    enrolled(host, host.http.url)
    wipe(host.root / "game" / "game1")
    r = again(host, keys)
    lines = r.log.splitlines()
    fetch = [ln for ln in lines if "[--repo-key]" in ln and " fpy " in ln]
    assert fetch and fetch[0].startswith("as=foundry fpy "), r.log
    out = fetch[0].split("[--out] [", 1)[1].split("]", 1)[0]
    assert "foundry-ws." in out and "foundry-ws-root." not in out, out
    after = lines[lines.index(fetch[0]):]
    assert any("[apply]" in ln and f"[--enrollment] [{out}]" in ln for ln in after), r.log
