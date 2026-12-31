"""v0.181.342 (gap audit item 35): paths that were covered only by helpers or source greps,
now driven through the entry point a real caller hits: the owner settings read routes, the
client's specs route and status command, the strict chat refusal on a closed backend, the
router's hourly git checks, the client's provision dispatch, the router backup CLI, a grep of
the core packages for AU names, and a wrong pinned host key stopping a push.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_owner_settings_v318 import C, _put, _son
from tests.test_owner_settings_v318 import env as osenv  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ owner settings reads

def test_the_owner_reads_revisions_diff_audit_applied_and_validates(osenv):  # noqa: F811
    c, h = _son(osenv)
    revs = c.get(C + "sonsgame/revisions").json()["revisions"]
    assert revs and all("rev" in r for r in revs)
    one = c.get(C + f"sonsgame/revisions/{revs[0]['rev']}").json()
    assert one["rev"] == revs[0]["rev"] and isinstance(one["doc"], dict)
    assert c.get(C + "sonsgame/revisions/99999").status_code == 404
    assert c.get(C + "sonsgame/diff").json()["changes"] == []        # draft == deployed
    r = _put(c, h, "sonsgame", lambda st: st.setdefault("limits", {}).update(max_attempts=5))
    assert r.status_code == 200, r.text
    ch = c.get(C + "sonsgame/diff").json()["changes"]
    assert any("limits.max_attempts" in json.dumps(x) for x in ch)
    audit = c.get(C + "sonsgame/audit").json()["audit"]
    assert audit and {"ts", "actor", "action"} <= set(audit[0])
    assert (audit[0]["actor"], audit[0]["action"]) == ("user:son", "draft_saved")  # his save
    assert isinstance(c.get(C + "sonsgame/applied").json()["applied"], list)
    d = c.get(C + "sonsgame/draft").json()["doc"]
    v = c.post(C + "sonsgame/validate", headers=h, json={"doc": d})
    assert v.status_code == 200 and v.json()["errors"] == []
    bad = dict(d, settings={**d["settings"], "limits": {"max_attempts": "lots"}})
    assert c.post(C + "sonsgame/validate", headers=h, json={"doc": bad}).json()["errors"]
    # never another owner's project
    for path in ("revisions", "revisions/1", "diff", "audit", "applied"):
        assert c.get(C + "animaluprising/" + path).status_code == 404, path
    assert c.post(C + "animaluprising/validate", headers=h, json={"doc": d}).status_code == 404


# ------------------------------------------------------------------ strict chat, closed backend

from tests.test_strict_routing import HITS, _ask  # noqa: E402
from tests.test_strict_routing import strict  # noqa: E402,F401
from tests.stand_in import stand_in  # noqa: E402


def test_a_strict_chat_on_a_closed_backend_is_refused_through_api_chat(strict, client,  # noqa: F811
                                                                       monkeypatch):
    from foundry_router import agent_guard as AG
    strict.personas.upsert("Kilo-GPT", execution_mode="direct", routing="strict",
                           backend="cliproxy", model_allowlist=["gpt-5.5"], pinned_models=[])
    assert _ask(client, "Kilo-GPT").status_code == 200 and HITS == ["cpa-host"]
    HITS.clear()
    monkeypatch.setattr(AG, "leased_closed", lambda: {"cliproxy"})
    monkeypatch.setattr(AG, "current_project", lambda: "sonsgame")
    monkeypatch.setattr(AG, "current_user", lambda: "")
    r = _ask(client, "Kilo-GPT")
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["code"] == "agent_backend_closed"
    assert "no assigned backend can serve Kilo-GPT for sonsgame" in body["error"]
    assert HITS == []                                   # never a silent switch elsewhere
    # a chain that is unreachable anyway is the plain route refusal, not "closed"
    strict.personas.upsert("Kilo-Gone", execution_mode="direct", routing="strict",
                           backend="cliproxy", model_allowlist=["gpt-9"], pinned_models=[])
    r = _ask(client, "Kilo-Gone")
    assert r.status_code == 503 and r.json()["code"] == "route_unavailable"
    assert HITS == []


# ------------------------------------------------------------------ the hourly git checks

from tests.test_git_servers_v332 import _enrolled, _report  # noqa: E402
from tests.test_git_servers_v332 import probed  # noqa: E402,F401


class _Stop(Exception):
    pass


def test_the_retention_loop_runs_the_git_server_and_mirror_checks(app, client, probed,  # noqa: F811
                                                                   monkeypatch):
    import asyncio
    import time
    from foundry_router import git_repos, main
    svc = app.state.services
    e = _enrolled(client, probed)
    _report(client, e["report_token"], last_ts=time.time() - 50 * 3600, ok=True, dest="/mnt/nas")
    mirrors = []
    real_mirrors = git_repos.check_mirrors
    monkeypatch.setattr(git_repos, "check_mirrors",
                        lambda s, *a, **k: mirrors.append(s) or real_mirrors(s, *a, **k))
    monkeypatch.setattr(main, "FIRST_PRUNE_SECONDS", 0)
    import threading
    sleeps, me, real_sleep = [], threading.get_ident(), asyncio.sleep

    async def sleep(s, *a, **k):
        if threading.get_ident() != me:      # the app's own loop (loopwatch): as it was
            return await real_sleep(s, *a, **k)
        sleeps.append(s)
        if len(sleeps) > 1:                  # the first pass is done: stop at its wait
            raise _Stop()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(_Stop):
        asyncio.run(svc._retention_loop())
    assert sleeps[0] == 0 and mirrors == [svc]
    rows = svc.db.query("SELECT * FROM cc_alerts WHERE dedupe_key='git_server:git-lan'")
    assert rows and rows[0]["status"] == "new"


# ------------------------------------------------------------------ provision --enrollment

def test_foundry_client_provision_with_an_enrollment_goes_to_the_provisioner(tmp_path,
                                                                             monkeypatch,
                                                                             capsys):
    """`foundry-client provision ... --enrollment FILE` (what workstation.sh and .ps1 run)
    reaches the provisioner through the client's main, with the enrolment's coding client."""
    from foundry_client import __main__ as client_main
    from foundry_client.provision import cli as PC
    from tests.test_provision import windows_machine, winget_installs
    enr = tmp_path / "enroll.json"
    enr.write_text(json.dumps({"coding_clients": ["opencode"]}), encoding="utf-8")
    r = windows_machine(admin=True)
    winget_installs(r, "OpenJS.NodeJS.22", "node", "v22.21.0")
    real, got = PC.main, []

    def with_fake_machine(argv, runner=None, **kw):
        got.append(list(argv))
        return real(argv, runner=r, **kw)
    monkeypatch.setattr(PC, "main", with_fake_machine)
    monkeypatch.setattr(client_main, "_windowless_streams", lambda: None)
    argv = ["provision", "--plan", "--dry-run", "--json", "--components",
            "default,-blender,-luau-lsp,-rokit,-studio-mcp,-studio-mcp-plugin,-rojo-plugin,"
            "-roblox-studio", "--enrollment", str(enr)]
    rc = client_main.main(argv)
    assert got == [argv[1:]] and rc == 0
    plan = json.loads(capsys.readouterr().out)               # --plan --json: one object
    ids = [s.get("component") for s in plan["steps"]]
    assert "opencode" in ids and "kilo" not in ids            # the enrolment's coding client
    assert not [c for c in r.calls if "install" in c]          # a dry run installs nothing


# ------------------------------------------------------------------ backup CLI round trip

def test_the_backup_cli_creates_reads_and_stages_a_restore(tmp_path, monkeypatch, capsys):
    """`python -m foundry_router.backup create|info|restore`, on test folders only."""
    from foundry_router import backup as B
    from tests.test_backup import PW, _router_dirs
    data, config = _router_dirs(tmp_path, "a")
    monkeypatch.setenv("FOUNDRY_DATA_DIR", str(data))
    monkeypatch.setenv("FOUNDRY_CONFIG", str(config / "config.yaml"))
    monkeypatch.setattr(B, "_read_passphrase", lambda prompt: PW)
    f = tmp_path / "out.fbk"
    assert B.main(["create", str(f)]) == 0
    assert "backup written" in capsys.readouterr().out
    raw = f.read_bytes()
    assert b"tag: a" not in raw and b"test-a" not in raw              # encrypted
    assert B.main(["info", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["router_version"]
    tdata, tconfig = _router_dirs(tmp_path, "b")
    monkeypatch.setenv("FOUNDRY_DATA_DIR", str(tdata))
    monkeypatch.setenv("FOUNDRY_CONFIG", str(tconfig / "config.yaml"))
    assert B.main(["restore", str(f)]) == 0
    assert "restore staged" in capsys.readouterr().out
    assert (tconfig / "config.yaml").read_text() == "tag: b\n"        # applied only at start
    B.apply_pending(tdata, tconfig)
    assert (tconfig / "config.yaml").read_text() == "tag: a\n"
    monkeypatch.setattr(B, "_read_passphrase", lambda prompt: "wrong passphrase here")
    assert B.main(["restore", str(f)]) == 2
    assert "error:" in capsys.readouterr().err


# ------------------------------------------------------------------ AU names in core packages

# v0.181.342 (plan test item): AU-only names (AU_* settings, au-* skills, branches and
# agents) in the shared packages, counted when this test was written. Each one is AU's own
# default, a compatibility read or a test double; projects/animaluprising is AU's adapter and
# is not counted. A new file, or more names in a file, fails: a new game's code must not grow
# AU names (put them in AU's adapter or settings instead), and a file that drops some lowers
# its number here.
AU_NAMES = re.compile(r"\bAU_[A-Z_]+|\bau-[a-z][a-z0-9-]*")
AU_KNOWN = {
    "foundry_coordinator/adapters/remote_git.py": 1, "foundry_coordinator/advisory.py": 2,
    "foundry_coordinator/agent_names.py": 12, "foundry_coordinator/bookkeeping.py": 1,
    "foundry_coordinator/builder.py": 3, "foundry_coordinator/devtools/control_fixture.py": 9,
    "foundry_coordinator/devtools/fake_kilo.py": 2,
    "foundry_coordinator/devtools/fake_opencode.py": 1, "foundry_coordinator/fast_lane.py": 1,
    "foundry_coordinator/kilo_config.py": 1, "foundry_coordinator/lanes.py": 7,
    "foundry_coordinator/memory/manager.py": 2, "foundry_coordinator/proactive.py": 2,
    "foundry_coordinator/profile.py": 2, "foundry_coordinator/projects/roblox/adapter.py": 6,
    "foundry_coordinator/projects/roblox/reference_render.py": 5,
    "foundry_coordinator/projects/roblox/review_sheet.py": 1,
    "foundry_coordinator/projects/roblox/studio_gate.py": 5, "foundry_coordinator/scope.py": 1,
    "foundry_coordinator/services.py": 1, "foundry_coordinator/skills_preload.py": 1,
    "foundry_coordinator/slot_blender.py": 4, "foundry_coordinator/slots.py": 6,
    "foundry_coordinator/studio_calls.py": 2, "foundry_client/lane.py": 3,
    "foundry_automation/role_rules.py": 6, "foundry_automation/schema.py": 16,
    "foundry_training/adapters/git.py": 1, "foundry_training/labels.py": 2,
}
CORE = ("foundry_router", "foundry_coordinator", "foundry_client", "foundry_automation",
        "foundry_training", "foundry_platform")


def test_no_new_au_names_in_the_core_packages():
    seen = {}
    for pkg in CORE:
        for f in sorted((ROOT / pkg).rglob("*.py")):
            rel = f.relative_to(ROOT).as_posix()
            if "/projects/animaluprising/" in rel:
                continue
            n = len(AU_NAMES.findall(f.read_text(encoding="utf-8")))
            if n:
                seen[rel] = n
    grew = {k: (AU_KNOWN.get(k, 0), n) for k, n in seen.items() if n > AU_KNOWN.get(k, 0)}
    assert not grew, f"AU names grew (known, now): {grew}"
    dropped = {k: (n, seen.get(k, 0)) for k, n in AU_KNOWN.items() if seen.get(k, 0) < n}
    assert not dropped, f"fewer AU names now: lower AU_KNOWN (known, now): {dropped}"


# ------------------------------------------------------------------ a wrong pinned host key

STUB_SSH = r'''
import os, sys
args, host, opts, i = sys.argv[1:], "", {}, 0
if "-G" in args:                    # git's OpenSSH probe: prints the config, never connects
    sys.exit(0)
while i < len(args):
    a = args[i]
    if a in ("-o", "-i", "-p", "-F", "-l"):
        if a == "-o":
            k, _, v = args[i + 1].partition("=")
            opts[k] = v.strip('"')
        i += 2
        continue
    if a.startswith("-"):
        i += 1
        continue
    host = a.split("@")[-1]
    break
server = os.environ["STUB_SERVER_KEY"]
if opts.get("StrictHostKeyChecking") == "yes":
    path = os.path.expanduser(opts.get("UserKnownHostsFile", ""))
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    if f"{host} {server}" not in lines:
        sys.stderr.write("Host key verification failed.\n")
        sys.exit(255)
open(os.environ["STUB_MARK"], "a", encoding="utf-8").write(host + "\n")
sys.stderr.write("stub server: connected, no git here\n")
sys.exit(128)
'''


def _push_with(tmp_path, pin, name):
    """`git push` in a checkout set up as the installer does (workstation.known_hosts and
    git_commands' core.sshCommand), through a stand-in ssh that checks host keys as OpenSSH
    does with StrictHostKeyChecking=yes."""
    from foundry_client import workstation as W
    home = tmp_path / name
    home.mkdir()
    enr = {"project": "crash", "game": {"clone_url": "git@git.example:me/crash.git",
                                        "ssh_host_key": pin}}
    known = W.known_hosts(enr, str(home))
    cmd = W.git_commands({"kind": "none"}, known, "")["core_ssh"]
    assert cmd.startswith("ssh ") and "StrictHostKeyChecking=yes" in cmd
    stub = tmp_path / "stub_ssh.py"
    stub.write_text(STUB_SSH, encoding="utf-8")
    prog = f'"{sys.executable.replace(os.sep, "/")}" "{stub.as_posix()}"'
    repo = tmp_path / f"repo-{name}"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    g = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-q", "-m", "a"], check=True)
    subprocess.run(g + ["remote", "add", "origin", "git@git.example:me/crash.git"], check=True)
    # the client's command, with its program pointed at the stand-in (the options are its own)
    subprocess.run(g + ["config", "core.sshCommand", prog + cmd[len("ssh"):]], check=True)
    mark = tmp_path / f"mark-{name}"
    env = {**os.environ, "STUB_SERVER_KEY": "ssh-ed25519 AAAAC3RIGHTKEY",
           "STUB_MARK": str(mark), "GIT_TERMINAL_PROMPT": "0"}
    env.pop("GIT_SSH_COMMAND", None)
    env.pop("GIT_SSH", None)
    r = subprocess.run(g + ["push", "origin", "HEAD:main"], capture_output=True, text=True,
                       env=env, timeout=60)
    return r, mark


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_a_wrong_pinned_host_key_stops_the_push(tmp_path):
    r, mark = _push_with(tmp_path, "ssh-ed25519 AAAAC3WRONGKEY", "wrong")
    assert r.returncode != 0
    assert "Host key verification failed" in r.stderr
    assert not mark.exists()                       # it never reached the server
    r, mark = _push_with(tmp_path, "ssh-ed25519 AAAAC3RIGHTKEY", "right")
    assert "Host key verification failed" not in r.stderr
    assert mark.read_text(encoding="utf-8").split() == ["git.example"]


# ------------------------------------------------------------------ installer scripts under bash

def _gnu_bash():
    cands = [r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"] \
        if os.name == "nt" else []
    for b in cands + [shutil.which("bash") or ""]:
        if not b or not os.path.exists(b):
            continue
        try:
            v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            continue
        if "GNU bash" in v.stdout:
            return b
    return ""


BASH = _gnu_bash()
needs_bash = pytest.mark.skipif(not BASH, reason="no GNU bash")


def _sh(script, *args, env=None, cwd=None):
    e = {**os.environ, **(env or {})}
    return subprocess.run([BASH, Path(script).as_posix(), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120, env=e, cwd=cwd)


def _stub(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    return stand_in(path, "#!/bin/bash\n" + body + "\n")


@needs_bash
def test_foundry_workstation_verbs_reach_the_installer_and_the_client(tmp_path):
    """foundry-workstation.sh as it ships, next to a stand-in workstation.sh (the installer)
    and a stand-in venv python (the client): each verb's call and exit code."""
    app = tmp_path / "root" / "app" / "install"
    app.mkdir(parents=True)
    shutil.copy(ROOT / "install" / "foundry-workstation.sh", app / "foundry-workstation.sh")
    _stub(app / "workstation.sh", 'echo "INSTALLER $*"; exit 0')
    root = tmp_path / "root"
    _stub(root / "venv" / "bin" / "python",
          'echo "CLIENT $*"; case "$3" in status) exit 1 ;; *) exit 0 ;; esac')
    s = app / "foundry-workstation.sh"
    for verb, want in (("install", "INSTALLER --router https://r"),
                       ("update", "INSTALLER --repair --skip-tools --router https://r"),
                       ("repair", "INSTALLER --repair --router https://r"),
                       ("uninstall", "INSTALLER --uninstall --router https://r")):
        r = _sh(s, verb, "--router", "https://r")
        assert r.returncode == 0 and r.stdout.strip() == want, (verb, r.stdout, r.stderr)
    r = _sh(s, "update", env={"FOUNDRY_WS_ROOT": "/srv/x"})
    assert r.stdout.strip() == "INSTALLER --repair --skip-tools --root /srv/x"
    # status: the client's status (failing here) and the platform check, both run
    r = _sh(s, "status", "--root", root.as_posix())
    assert "CLIENT -m foundry_client status" in r.stdout
    assert "CLIENT -m foundry_client doctor --platform" in r.stdout
    assert r.returncode == 1
    r = _sh(s, "status", "--root", (tmp_path / "nowhere").as_posix())
    assert r.returncode == 1 and "Foundry is not installed in" in r.stdout
    r = _sh(s, "frobnicate")
    assert r.returncode == 2 and "unknown command 'frobnicate'" in r.stderr


def _git_server_copy(tmp_path):
    """install/git-server.sh with its fixed folders moved under tmp_path (the verbs' code is
    the script's own) and stand-ins for forgejo and systemctl."""
    d = tmp_path / "gs"
    paths = {"STATE": d / "etc", "WORK": d / "work", "CONF": d / "app.ini",
             "BIN": d / "bin" / "forgejo", "RUNDIR": d / "run"}
    for k in ("STATE", "WORK", "RUNDIR"):
        paths[k].mkdir(parents=True)
    src = (ROOT / "install" / "git-server.sh").read_text(encoding="utf-8")
    for k, p in paths.items():
        src, n = re.subn(rf"^{k}=\S+", f"{k}={p.as_posix()}", src, count=1, flags=re.M)
        assert n == 1, k
    s = d / "git-server.sh"
    s.write_bytes(src.encode("utf-8"))
    _stub(paths["BIN"], 'echo "Forgejo version 13.0.1 built with GNU Make"')
    bin_ = d / "path"
    _stub(bin_ / "systemctl", 'echo active')
    env = {"PATH": bin_.as_posix() + os.pathsep + os.environ.get("PATH", "")}
    return s, paths, env


@needs_bash
def test_git_server_status_report_and_refusals(tmp_path):
    s, p, env = _git_server_copy(tmp_path)
    (p["STATE"] / "git.env").write_bytes(           # LF, as the installer writes it
        b"FJ_URL=https://git.lan:3000\nFJ_SSH_PORT=2222\nBACKUP_DIR=/mnt/nas/git\n")
    r = _sh(s, "status", env=env)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "Foundry git server (installer v" in out
    assert "Forgejo:   Forgejo version 13.0.1" in out and "service:   active" in out
    assert "address:   https://git.lan:3000  (ssh port 2222)" in out
    assert "backups:   /mnt/nas/git" in out and "router:    not enrolled" in out
    (p["STATE"] / "router.env").write_bytes(
        b"FOUNDRY_URL=https://router.lan\nFOUNDRY_GIT_SERVER=git-lan\n")
    assert "router:    https://router.lan as git-lan" in _sh(s, "status", env=env).stdout
    (p["STATE"] / "router.env").unlink()
    r = _sh(s, "report", env=env)
    assert r.returncode == 0 and "not enrolled: nothing to report" in r.stdout
    r = _sh(s, "frobnicate", env=env)
    assert r.returncode == 2 and "unknown command frobnicate" in r.stderr
    r = _sh(s, "status", "--mirror-domains", "github.io", env=env)
    assert r.returncode == 2 and "--mirror-domains" in r.stderr
    if os.name == "nt":                     # Git bash's id -u is never 0: the root check holds
        r = _sh(s, "restore", "--from", "x.zip", "--yes-replace-everything", env=env)
        assert r.returncode == 1 and "run this as root" in r.stderr
