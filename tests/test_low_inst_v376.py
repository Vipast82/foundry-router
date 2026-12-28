"""v0.181.376: the Foundry Client, the installers and the slot scripts keep what is there when a
step fails, and say what did not happen."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import types
import zipfile
from pathlib import Path

import pytest

from foundry_client import api, autostart, components, config, lane, manager, move, relay, secrets
from foundry_client.provision.runner import Runner, RunnerError
from tests.client.test_windows_foundry_slot_w3a_v346 import BASH, _posix, needs_bash
from tests.stand_in import stand_in
from tests.test_workstation_client import _repo
from tests.win_ps import PS51, needs_ps

ROOT = Path(__file__).resolve().parents[1]
WIN = os.name == "nt"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


def _text(rel):
    return (ROOT / rel).read_bytes().decode("utf-8")


def _cut(t, start, end):
    assert t.count(start) == 1, start
    i = t.index(start)
    return t[i:t.index(end, i) + len(end)]


@pytest.fixture(autouse=True)
def _never_the_real_client(tmp_path, monkeypatch):
    """No test here reads or writes this PC's own client settings or keyring."""
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "guard" / "client.toml"))
    monkeypatch.setenv("FOUNDRY_CLIENT_SECRET_STORE", "file")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "guard" / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "guard" / "appdata"))
    secrets.configure({"client": {"secret_store": "file",
                                  "secrets_file": str(tmp_path / "guard" / "secrets.json")}})
    yield
    secrets.configure({"client": {}})


# ------------------------------------------------------------------ unpacking

def _zip(p, files):
    with zipfile.ZipFile(p, "w") as z:
        for n, body in files.items():
            z.writestr(n, body)
    return str(p)


def _files(d):
    return {p.relative_to(d).as_posix(): p.read_text() for p in Path(d).rglob("*") if p.is_file()}


@pytest.mark.parametrize("clean", [False, True])
def test_an_archive_that_cannot_be_unpacked_changes_nothing(tmp_path, clean):
    dest = tmp_path / "tool"
    dest.mkdir()
    (dest / "a.txt").write_text("old a")
    (dest / "b.txt").write_text("old b")
    arc = Path(_zip(tmp_path / "x.zip", {"a.txt": "new a", "b.txt": "damaged"}))
    arc.write_bytes(arc.read_bytes().replace(b"damaged", b"DAMAGED"))    # its checksum no longer fits
    with pytest.raises(zipfile.BadZipFile):
        Runner().extract(str(arc), str(dest), "zip", clean=clean)
    assert _files(dest) == {"a.txt": "old a", "b.txt": "old b"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tool", "x.zip"]


def test_unpacking_adds_to_a_shared_folder_and_swaps_a_clean_one(tmp_path):
    arc = _zip(tmp_path / "x.zip", {"top/a.txt": "new a", "top/sub/c.txt": "c"})
    dest = tmp_path / "tool"
    dest.mkdir()
    (dest / "a.txt").write_text("old")
    (dest / "mine.txt").write_text("mine")
    Runner().extract(arc, str(dest), "zip", strip=1)
    assert _files(dest) == {"a.txt": "new a", "sub/c.txt": "c", "mine.txt": "mine"}
    Runner().extract(arc, str(dest), "zip", strip=1, clean=True)
    assert _files(dest) == {"a.txt": "new a", "sub/c.txt": "c"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tool", "x.zip"]


def test_what_is_unpacked_keeps_the_rights_of_its_folder(tmp_path, monkeypatch):
    """mkdtemp's folder is closed to everybody else on Windows, and a moved file keeps that."""
    from foundry_client.provision import runner
    real, made = runner.tempfile.mkdtemp, []

    def mkdtemp(*a, **k):
        made.append(k.get("dir"))
        return real(*a, **k)
    monkeypatch.setattr(runner.tempfile, "mkdtemp", mkdtemp)
    dest = tmp_path / "tool"
    Runner().extract(_zip(tmp_path / "x.zip", {"a.txt": "a"}), str(dest), "zip")
    assert _files(dest) == {"a.txt": "a"} and str(dest) not in made


@pytest.mark.skipif(not WIN, reason="only Windows refuses to move a folder in use")
def test_a_clean_folder_in_use_is_left_as_it_was(tmp_path):
    arc = _zip(tmp_path / "x.zip", {"a.txt": "new a"})
    dest = tmp_path / "tool"
    dest.mkdir()
    (dest / "a.txt").write_text("old a")
    with open(dest / "a.txt"):
        with pytest.raises(RunnerError, match="in use"):
            Runner().extract(arc, str(dest), "zip", clean=True)
    assert _files(dest) == {"a.txt": "old a"} and not (tmp_path / "tool.foundry-new").exists()


# ------------------------------------------------------------------ the client's files

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("FOUNDRY_CLIENT_SECRET_STORE", raising=False)
    f = tmp_path / "secrets.json"
    secrets.configure({"client": {"secret_store": "file", "secrets_file": str(f)}})
    yield f
    secrets.configure({"client": {}})


def test_a_secrets_file_that_cannot_be_read_is_never_saved_over(store):
    secrets.set_secret("FOUNDRY_KEY", "value-a")
    broken = store.read_text(encoding="utf-8")[:-3]
    store.write_text(broken, encoding="utf-8")
    for value in ("value-b", ""):
        with pytest.raises(RuntimeError) as e:
            secrets.set_secret("FOUNDRY_KEY", value)
        assert "cannot be read" in str(e.value) and "value-a" not in str(e.value)
    assert store.read_text(encoding="utf-8") == broken
    store.write_text("", encoding="utf-8")                   # empty holds nothing to lose
    secrets.set_secret("FOUNDRY_KEY", "value-c")
    assert secrets.get("FOUNDRY_KEY") == "value-c"


@pytest.mark.skipif(WIN, reason="file modes")
def test_the_api_token_is_private_from_its_first_byte(tmp_path, monkeypatch):
    seen = []
    real = os.fdopen

    def fdopen(fd, *a, **k):
        seen.append(os.fstat(fd).st_mode & 0o777)
        return real(fd, *a, **k)
    monkeypatch.setattr(api.os, "fdopen", fdopen)
    monkeypatch.setattr(api, "token_path", lambda: tmp_path / "api.token")
    (tmp_path / "api.token").write_text("")                  # left open to everyone
    os.chmod(tmp_path / "api.token", 0o666)
    old = os.umask(0)
    try:
        t = api.load_token()
    finally:
        os.umask(old)
    p = tmp_path / "api.token"
    assert seen == [0o600] and p.stat().st_mode & 0o777 == 0o600 and p.read_text() == t


@pytest.mark.skipif(not WIN, reason="cmd.exe")
def test_the_sign_in_file_works_in_a_folder_beyond_ascii(tmp_path, monkeypatch):
    root = tmp_path / "J\u00f6rg \u017b"
    root.mkdir()
    monkeypatch.setattr(autostart, "_win_path", lambda: tmp_path / "s" / "f.cmd")
    monkeypatch.setattr(autostart, "_root", lambda: str(root))
    monkeypatch.setattr(autostart, "_launch_line", lambda *a: '"x"')
    p = autostart.enable()
    # what it would start is replaced: only the folder it goes to counts
    p.write_bytes(p.read_bytes().replace(b'start "" "x"', b"echo here> mark.txt"))
    r = subprocess.run(["cmd", "/d", "/c", f"chcp 437 >nul & {p}"], capture_output=True, timeout=60)
    assert (root / "mark.txt").is_file(), r.stderr
    monkeypatch.setattr(autostart, "_root", lambda: r"C:\plain")
    assert b"chcp" not in autostart.enable().read_bytes()


def test_the_import_passphrase_is_read_as_utf8(monkeypatch):
    for raw, enc in (("caf\u00e9 \u017b\r\n".encode(), "cp437"),
                     (b"\xef\xbb\xbf" + "caf\u00e9 \u017b\n".encode(), "ascii")):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding=enc))
        assert move._passphrase(True, False) == "caf\u00e9 \u017b"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"caf\x82\n"), encoding="cp437"))
    assert move._passphrase(True, False) == "caf\u00e9"                      # typed through an older console


@needs_ps
@pytest.mark.skipif(not Path(PS51).exists(), reason="no Windows PowerShell 5.1")
def test_the_installer_hands_a_passphrase_on_unchanged(tmp_path):
    line = next(x.strip() for x in _text("install/workstation.ps1").splitlines()
                if x.strip().startswith("$OutputEncoding ="))
    py = tmp_path / "r.py"
    py.write_text("import sys; print(sys.stdin.buffer.read().hex())", encoding="utf-8")
    f = tmp_path / "t.ps1"
    f.write_text(f"{line}\n$p = 'caf' + [char]0xE9\n$p | & '{sys.executable}' '{py}'\n",
                 encoding="utf-8")
    r = subprocess.run([PS51, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                       capture_output=True, text=True, timeout=90)
    assert bytes.fromhex(r.stdout.strip()).decode("utf-8-sig").strip() == "caf\u00e9", r.stderr


def test_an_import_is_refused_while_the_coordinator_runs(tmp_path, monkeypatch):
    _, game, _ = _repo(tmp_path)
    state, profiles = tmp_path / "old" / "state", tmp_path / "old" / "profiles"
    state.mkdir()
    (state / "a.txt").write_text("old")
    (profiles / "p1").mkdir(parents=True)
    (profiles / "p1" / "project.toml").write_text(
        f'id = "p1"\n[workspace]\npath = "{game.as_posix()}"\n', encoding="utf-8")
    cfg = config._merge(config.DEFAULTS, {
        "client": {"state_dir": str(state), "secret_store": "file", "secrets_file": str(tmp_path / "s.json")},
        "workspace": {"game": str(game), "profiles": str(profiles), "project": "p1"}})
    config.save(cfg, tmp_path / "c.toml")
    move.export(str(tmp_path / "m.fwx"), "a long passphrase", tmp_path / "c.toml", release=lambda p: {})
    new = tmp_path / "new"
    new.mkdir()
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(new / "game")], check=True,
                   capture_output=True)
    asked = []
    monkeypatch.setattr(components, "_hb_health", lambda s: asked.append(str(s)) or (True, "runs"))
    to = config._merge(cfg, {"client": {"state_dir": str(new / "state")},
                             "workspace": {"game": str(new / "game"), "profiles": str(new / "profiles")}})
    with pytest.raises(move.MoveError, match="is running: stop the Foundry Client"):
        move.import_(str(tmp_path / "m.fwx"), "a long passphrase", str(new), to)
    assert asked == [str(new / "state")] and sorted(p.name for p in new.iterdir()) == ["game"]


# ------------------------------------------------------------------ the manager and the relay

def test_a_big_component_log_starts_anew_and_the_last_one_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "LOG_MAX", 100)
    monkeypatch.setattr(manager.Manager, "_event", lambda *a: None)
    m = manager.Manager.__new__(manager.Manager)
    m.log_dir, m.clock, m._show = tmp_path, time.time, " ".join
    m.cfg = {}                                               # v0.181.398: read at a launch
    m.popen = lambda argv, **k: types.SimpleNamespace(pid=1)
    spec = types.SimpleNamespace(name="kilo", problem="", secrets=[], env={}, argv=["kilo"], cwd="")
    log = tmp_path / "kilo.log"
    log.write_text("short")
    m._launch(types.SimpleNamespace(spec=spec, fails=0))
    assert log.read_text().startswith("short") and [p.name for p in tmp_path.iterdir()] == ["kilo.log"]
    log.write_text("x" * 101)
    m._launch(types.SimpleNamespace(spec=spec, fails=0))
    assert (tmp_path / "kilo.log.1").read_text() == "x" * 101
    assert "start: kilo" in log.read_text() and "x" not in log.read_text()


def test_a_restart_never_says_done_for_a_process_it_cannot_find(monkeypatch):
    up = [True]
    monkeypatch.setattr(components, "port_open", lambda port, *a: up[0])
    m = manager.Manager.__new__(manager.Manager)
    m._event = lambda *a: None
    spec = types.SimpleNamespace(name="kilo", health=None, port=4096, owner_pid=lambda: None)
    pr = types.SimpleNamespace(spec=spec, p=None, adopted=True, state="running", detail="", restart_result="")
    assert m._kill(pr, "restart") is False and pr.state == "running" and pr.adopted
    assert "stop it by hand once" in pr.restart_result
    up[0] = False                                            # it is gone by itself
    assert m._kill(pr, "restart") is True and pr.state == "stopped"


def test_one_failed_report_does_not_drop_the_other_actions(monkeypatch):
    done, keys = [], ["key-new"]
    monkeypatch.setattr(relay, "router_key", lambda cfg: keys[0])
    mgr = types.SimpleNamespace(cfg={"client": {"backend_url": "http://new:1/"}})
    r = relay.Relay.__new__(relay.Relay)
    r.mgr, r.cfg, r.url = mgr, {"client": {"backend_url": "http://old:1"}}, "http://old:1"
    r.clock, r.last_beat, r.fails, r.last_error = (lambda: 100.0), 100.0, 0, ""
    r.key = "key-old"
    r.claim = lambda: [{"action_id": x} for x in "abc"]

    def handle(a):
        done.append(a["action_id"])
        if a["action_id"] == "a":
            raise relay.RelayError("HTTP 500")
    r.handle = handle
    with pytest.raises(relay.RelayError, match="HTTP 500"):
        r.tick()
    assert done == ["a", "b", "c"]
    assert (r.url, r.key) == ("http://new:1", "key-new")     # the settings and the key as saved since
    keys[0] = "key-3"
    r.claim = lambda: []
    r.tick()
    assert r.key == "key-new"                                # not read again without a reason
    r.last_error = "/v1/x: HTTP 401 unknown key"
    r.tick()
    assert r.key == "key-3"
    keys[0], mgr.cfg = "", {"client": {"backend_url": "http://third:1"}}
    r.tick()
    assert r.key == ""                                       # no other router gets it


# ------------------------------------------------------------------ the lane's git

REFUSED = {"grep": ["--open-files-in-pager=x", "--no-index"], "commit": ["--amend", "--no-verify",
           "--file=x", "--template=x"], "diff": ["--no-index", "--output=x", "--ext-diff"],
           "log": ["--output=x"], "ls-files": ["--exclude-from=x"]}


def test_every_shortened_form_of_a_refused_git_option_is_refused():
    for sub, opts in REFUSED.items():
        for o in opts:
            name, eq, val = o.partition("=")
            for n in range(4, len(name) + 1):
                if name[:n] in lane._LONG_OK:                # the whole name of a harmless one
                    continue
                with pytest.raises(lane.LaneError):
                    lane.check_git_argv([sub, name[:n] + eq + val, "a.txt"])
    for argv in (["grep", "-Ocat", "x"], ["grep", "-nOcat", "x"], ["commit", "-am", "x"],
                 ["commit", "-t", "x"], ["diff", "/dev/null", "../x"], ["diff", "--", "../x"]):
        with pytest.raises(lane.LaneError):
            lane.check_git_argv(argv)
    # what git takes as an option's value is never read as an option or as the end of the options
    for argv in (["commit", "--message", "-m", "--no-verify"], ["commit", "--message", "-m", "--amend"],
                 ["commit", "--message", "-m", "--pathspec-from-file=/x"], ["commit", "-m", "--", "--no-verify"],
                 ["grep", "-e", "--", "--open-files-in-pager=x"], ["commit", "--author", "--", "--amend"],
                 ["log", "--grep", "--", "--output=x"], ["log", "-S", "--", "--output=x"],
                 ["commit", "-C", "-m", "--amend"], ["for-each-ref", "--format", "--", "--exec=x"],
                 ["symbolic-ref", "--", "HEAD", "refs/heads/x"], ["symbolic-ref", "HEAD", "--", "refs/heads/x"],
                 ["log", "--message", "--output=x"], ["grep", "-m", "--open-files-in-pager=x", "a"]):
        with pytest.raises(lane.LaneError):
            lane.check_git_argv(argv)
    for argv in (["commit", "-m", "--", "--", "a.txt"], ["commit", "--message", "--amend", "--", "a"],
                 ["grep", "-n", "-e", "x", "--", "src"], ["commit-tree", "abc", "-p", "def", "-F", "-"],
                 ["log", "-n", "1", "--format=%H", "--", "a"], ["rev-list", "--count", "HEAD"],
                 ["diff", "--stat", "HEAD~1"], ["log", "-n", "5", "--oneline"], ["log", "-n5"],
                 ["commit", "-m", "--amend is a word here"], ["grep", "-n", "hello"]):
        lane.check_git_argv(argv)


def test_the_git_folder_is_outside_the_lane_by_any_of_its_names():
    for n in (".git", ".GIT", ".Git.", ".git ", ".git::$INDEX_ALLOCATION"):
        assert lane._is_git(n), n
    for n in (".gitignore", ".github", "git", "x.git"):
        assert not lane._is_git(n), n


def test_old_run_logs_go_and_a_running_jobs_stays(tmp_path):
    import threading
    old = time.time() - (lane.RUN_LOG_DAYS + 1) * 86400
    for n in ("old.log", "live.log", "keep.txt", "new.log"):
        (tmp_path / n).write_text("x")
        if n != "new.log":
            os.utime(tmp_path / n, (old, old))
    me = types.SimpleNamespace(_lock=threading.Lock(), _runs={
        "1": {"log": str(tmp_path / "live.log"), "state": "running"},
        "2": {"log": str(tmp_path / "old.log"), "state": "done"}})
    owner = next(c for c in vars(lane).values() if isinstance(c, type) and hasattr(c, "_drop_old_logs"))
    owner._drop_old_logs(me, str(tmp_path))
    assert sorted(_files(tmp_path)) == ["keep.txt", "live.log", "new.log"]


# ------------------------------------------------------------------ the media adapter

@pytest.fixture
def adapter(tmp_path, monkeypatch):
    import importlib.util
    f = ROOT / "contrib" / "media-adapter" / "foundry_media_mcp.py"
    spec = importlib.util.spec_from_file_location("foundry_media_mcp_v376", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_state_path", lambda: tmp_path / "saved.json")
    return mod


def test_a_state_file_that_cannot_be_written_costs_no_answer(adapter, tmp_path, monkeypatch):
    calls = []

    def refuse(a, b):
        calls.append(a)
        raise PermissionError("in use")
    monkeypatch.setattr(adapter.time, "sleep", lambda s: None)
    real = os.replace
    monkeypatch.setattr(adapter.os, "replace", refuse)
    adapter._save_state({"j": {"path": "x"}})
    assert len(calls) == 5 and str(os.getpid()) in calls[0] and not list(tmp_path.iterdir())
    monkeypatch.setattr(adapter.os, "replace", real)
    adapter._save_state({"j": {"path": "x"}})
    assert json.loads((tmp_path / "saved.json").read_text()) == {"j": {"path": "x"}}


def test_an_accepted_image_job_is_named_when_its_state_cannot_be_read(adapter, tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setenv("FOUNDRY_URL", "http://foundry.test")
    cfg = adapter.load_config(["--config", str(tmp_path / "none.json")])
    posts = []

    def http(cfg, method, path, body=None, timeout=90, raw=False):
        if method == "POST":
            posts.append(path)
            return {"job_id": "job-7", "status": "running"}
        raise adapter.FoundryError("the router is away", 503, "down")
    monkeypatch.setattr(adapter, "http", http)
    monkeypatch.setattr(adapter.time, "sleep", lambda s: None)
    res = adapter.call_tool(cfg, "generate_image", {"prompt": "x", "wait_seconds": 60})
    said = res["content"][0]["text"]
    assert res["isError"] is True and len(posts) == 1
    assert "job-7" in said and "do not order the image again" in said


# ------------------------------------------------------------------ the client's page

def _node(tmp_path, body):
    f = tmp_path / "t.mjs"
    f.write_text(body, encoding="utf-8")
    r = subprocess.run([NODE, str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_node
def test_the_page_keeps_edits_when_the_settings_changed_meanwhile(tmp_path):
    t = _text("foundry_client/static/client.html")
    code = _cut(t, "const edited = el =>", ": el.value !== el.defaultValue;") + "\n" \
        + _cut(t, "async function reloadSettings() {", "\n}\n")
    out = _node(tmp_path, """
let form = {url: {name: "url", type: "text", tagName: "INPUT", value: "mine", defaultValue: "old"},
  port: {name: "port", type: "text", tagName: "INPUT", value: "1", defaultValue: "1"},
  on: {name: "on", type: "checkbox", tagName: "INPUT", checked: true, defaultChecked: false}};
const S = {settings: {rev: 1}};
const api = async () => ({rev: 2});
const document = {querySelectorAll: () => Object.values(form), getElementsByName: n => [form[n]]};
function renderSettings() { form = {url: {name: "url", value: "theirs"}, port: {name: "port", value: "2"}, on: {name: "on", checked: false}}; }
""" + code + """
await reloadSettings();
console.log(JSON.stringify([S.settings.rev, form.url.value, form.port.value, form.on.checked]));
""")
    assert out == [2, "mine", "2", True]


@needs_node
def test_the_page_asks_again_after_a_failed_request_and_says_it_once(tmp_path):
    t = _text("foundry_client/static/client.html")
    out = _node(tmp_path, """
const W = {offset: 0, events: [], job: null}, S = {view: "setup"}, said = [], waits = [];
let n = 0, painted = 0;
const toast = m => said.push(m);
const api = async () => { n++; if (n < 3) throw new Error("away"); return {job: {id: "j", state: n < 4 ? "running" : "done"}, events: [n], next: n}; };
globalThis.clearTimeout = () => {};
let next = null;
globalThis.setTimeout = (f, ms) => { waits.push(ms); next = f; };
""" + _cut(t, "async function pollJob(paint) {", "\n}\n") + """
next = () => pollJob(() => painted++);
while (next) { const f = next; next = null; await f(); }
console.log(JSON.stringify({said, waits, state: W.job.state, painted}));
""")
    assert out == {"said": ["away"], "waits": [5000, 5000, 1500], "state": "done", "painted": 2}


# ------------------------------------------------------------------ shell scripts

def _bash(tmp_path, script, stdin="", bins=None, **env):
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    for name, body in (bins or {}).items():
        stand_in(b / name, "#!/usr/bin/env bash\n" + body)
    f = tmp_path / "run.sh"
    f.write_bytes(script.encode("utf-8"))
    path = f"{b}{os.pathsep}{Path(BASH).parent}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run([BASH, _posix(f)], input=stdin.encode(), capture_output=True, timeout=100,
                          env={**os.environ, "PATH": path, "LOG": _posix(tmp_path / "log"), **env})


def _log(tmp_path):
    p = tmp_path / "log"
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


DOCKER = """echo "docker $*" >> "$LOG"
case "$*" in
  *"compose build"*) echo "$NEW" > "$RUNS"; echo new > "$D/data/main.sqlite.new"; exit ${BUILD_RC:-0} ;;
  *"compose up"*) [ "$(cat "$RUNS" 2>/dev/null)" = old ] || echo changed > "$D/data/main.sqlite" ;;
  *"backup restore"*) cat > "$D/pass"; exit ${RESTORE_RC:-0} ;;
  *"compose ps"*) echo id ;;
  *"{{.Image}}"*) echo sha256:n ;;
  inspect*) echo "$STATE" ;;
  "tag foundry-router:previous"*) echo old > "$RUNS"; exit ${TAG_RC:-0} ;;
  *"compose stop"*) [ -z "${HANG:-}" ] || kill -TERM "$PPID" ;;
esac
exit 0
"""


def _router(tmp_path, *, upgrade=0, restore="", stdin="", **env):
    """router.sh from its build on, with stand-ins for Docker, curl and the wait."""
    d = tmp_path / "opt"
    for x in ("app", "data", "config"):
        (d / x).mkdir(parents=True, exist_ok=True)
    (d / "data" / "main.sqlite").write_text("before\n", encoding="utf-8", newline="\n")
    (d / "data").chmod(0o751)
    (d / "config" / "config.yaml").write_text("a: 1\n", encoding="utf-8", newline="\n")
    t = _text("install/router.sh")
    helpers = "\n".join(re.findall(r"^(?:bold|ok|warn|die)\(\)\s.*$", t, re.M))
    script = (f"set -euo pipefail\nDIR='{_posix(d)}'\nAPP=$DIR/app CONF=$DIR/config DATA=$DIR/data\n"
              f"VERSION=2.0.0 PORT=1 TLS_PORT=2 HTTPS=0 FRESH=0 HAVE_TTY=0 TTY=/dev/null INSTALLED=2.0.0\n"
              f"KEEP=$DIR/before-upgrade UPGRADE={upgrade} BACKUP={env.pop('BACKUP', 1)} RESTORE='{restore}' WAS_AT=abc WAS_IMG={env.pop('IMG', '')}\n{helpers}\n"
              + t[t.index('\ncd "$APP"\n'):])
    bins = {"docker": DOCKER, "sleep": '[ -z "${KILL:-}" ] || kill -KILL "$PPID"\n', "git": 'echo "git $*" >> "$LOG"\ncase "$*" in "rev-parse HEAD") echo "${AT:-new}" ;; esac\n',
            "cp": 'case "${NO_BACK:-} $*" in 1*before-upgrade/config/*) exit 1 ;; esac\nexec /usr/bin/cp "$@"\n',
            "hostname": "echo h\n", "df": "echo h; echo 'x 1 1 ${FREE:-9000000} 1% /'\n".replace("'", '"'),
            "install": 'for a; do last=$a; done\ncase " $* " in *" -d "*) while [ $# -gt 0 ]; do case "$1" '
                       'in -d) shift ;; -m|-o|-g) shift 2 ;; *) mkdir -p "$1"; shift ;; esac; done ;;\n'
                       '*) prev=; for a; do [ "$a" = "$last" ] || prev=$a; done; cp "$prev" "$last" ;; esac\n',
            "curl": 'case "$*" in */health*) [ "$(cat "$RUNS")" = old ] && echo \'{"version": "1.0.0"}\' '
                    '|| { [ "$(cat "$RUNS")" = bad ] && exit 7; [ "$(cat "$RUNS")" = slow ] && '
                    '{ echo x >> "$D/tries"; [ "$(wc -l < "$D/tries")" -gt 100 ] || exit 7; }; echo \'{"version": "2.0.0"}\'; } ;; *) exit 7 ;; esac\n'}
    env = {"NEW": "good", "STATE": "restarting:3", **env}
    r = _bash(tmp_path, script, stdin, bins, D=_posix(d), RUNS=_posix(tmp_path / "runs"), **env)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace"), _log(tmp_path), d


@needs_bash
def test_an_upgrade_that_does_not_start_goes_back_with_its_databases(tmp_path):
    rc, out, log, d = _router(tmp_path, upgrade=1, NEW="bad")
    assert rc == 1 and "the router runs v1.0.0 again, with its databases as they were" in out, out
    assert (d / "before-upgrade" / "data" / "main.sqlite").read_text() == "before\n"
    assert (d / "data" / "main.sqlite").read_text() == "before\n" and "data/training are not part" in out
    if not WIN:                                  # the router's own user must still get in
        assert (d / "data").stat().st_mode & 0o777 == 0o751
    assert not (d / "before-upgrade" / "needed").exists() and not (d / "runs-at").exists()
    assert "docker tag foundry-router:previous foundry-router:latest" in log
    assert any("checkout -q abc" in x for x in log)
    # the copy is made with the router stopped, before the new version first runs
    assert log.index("docker compose stop -t 30") < log.index("docker compose up -d")


@needs_bash
def test_an_upgrade_that_starts_keeps_the_copy_and_does_not_go_back(tmp_path):
    rc, out, log, d = _router(tmp_path, upgrade=1)
    assert rc == 0 and "router v2.0.0 answers" in out, out
    assert (d / "before-upgrade" / "config" / "config.yaml").read_text() == "a: 1\n"
    assert not any("previous foundry-router:latest" in x for x in log)
    assert not (d / "before-upgrade" / "needed").exists() and (d / "runs-at").read_text() == "new sha256:n\n"


@needs_bash
def test_a_slow_first_start_is_waited_for_and_a_crash_is_not(tmp_path):
    rc, out, log, _ = _router(tmp_path, upgrade=1, NEW="slow", STATE="running:0")
    assert rc == 0 and "still starting" in out and "router v2.0.0 answers" in out, out
    rc, out, log, _ = _router(tmp_path / "b", upgrade=1, NEW="slow", STATE="running:1")
    assert rc == 1 and "still starting" not in out and "runs v1.0.0 again" in out, out


@needs_bash
def test_the_copy_of_the_version_before_is_never_given_up_for_a_worse_one(tmp_path):
    kept = tmp_path / "opt" / "before-upgrade"
    kept.mkdir(parents=True)
    (kept / "mark").write_text("x")
    # no room for the new one, or the same version again: the one there stays
    rc, out, _, _ = _router(tmp_path, upgrade=1, FREE="1000")
    assert rc == 1 and (kept / "mark").exists(), out
    rc, out, log, _ = _router(tmp_path, upgrade=1, AT="abc")
    assert rc == 0 and (kept / "mark").exists() and "no copy of the databases is made" in out, out
    assert log.count("docker tag foundry-router:latest foundry-router:previous") == 1    # the first run's
    # going back failed: the copy is marked for the next run
    rc, out, _, d = _router(tmp_path, upgrade=1, NEW="bad", TAG_RC="1")
    assert rc == 1 and "going back did not work either" in out and (kept / "needed").read_text() == "", out
    # not all of it is back yet: whatever answers then, the copy is not given up
    rc, out, _, d = _router(tmp_path, upgrade=1, NEW="bad", NO_BACK="1")
    assert rc == 1 and "going back did not work either" in out and (kept / "needed").read_text() == "back\n", out


@needs_bash
def test_a_run_broken_off_while_the_new_version_starts_is_known_to_the_next(tmp_path):
    rc, out, log, d = _router(tmp_path, upgrade=1, NEW="slow", KILL="1", IMG="sha256:old")
    assert rc != 0 and (d / "before-upgrade" / "needed").exists(), out
    assert "docker tag sha256:old foundry-router:previous" in log           # the image that ran


def _what_runs(tmp_path, answers="", was="old sha256:o", needed=None, tags=""):
    """The step before the release is fetched: which version an upgrade can go back to."""
    d = tmp_path / "opt"
    (d / "app" / "foundry_router").mkdir(parents=True, exist_ok=True)
    (d / "app" / "foundry_router" / "__init__.py").write_text('__version__ = "2.0.0"\n')
    (d / "before-upgrade").mkdir(exist_ok=True)
    for f, x in ((d / "before-upgrade" / "needed", needed), (d / "runs-at", f"{was}\n" if was else None)):
        f.unlink(missing_ok=True)
        if x is not None:
            f.write_text(x, newline="\n")
    t = _text("install/router.sh")
    step = _cut(t, "# ---- what runs\n", "# ---- end what runs\n")
    helpers = "\n".join(re.findall(r"^(?:bold|ok|warn|die)\(\)\s.*$", t, re.M))
    r = _bash(tmp_path, f"set -euo pipefail\nDIR='{_posix(d)}'\nAPP=$DIR/app\n{helpers}\n{step}\necho \"AT=$WAS_AT $WAS_IMG\"\n",
              bins={"docker": "echo sha256:c\n",
                    "git": 'case "$*" in *refs/tags/v"$TAGS"^*) echo tag ;; *refs/tags*) exit 1 ;; *rev-parse*) echo head ;; *cat-file*old*) exit 0 ;; *) exit 1 ;; esac\n',
                    "curl": '[ -n "$ANS" ] || exit 7\necho "{\\"version\\": \\"$ANS\\"}"\n'}, ANS=answers, TAGS=tags or "none")
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace"), d


@needs_bash
def test_an_upgrade_goes_back_to_what_ran_not_to_what_was_checked_out(tmp_path):
    for kw, at in ((dict(answers="1.0.0", tags="1.0.0"), "tag sha256:c"),            # the checkout is ahead of it
                   (dict(answers="1.0.0", tags="1.0.0", was=""), "tag sha256:c"),   # an older installer broke off
                   (dict(answers="1.0.0"), "old sha256:o"),
                   ({}, "old sha256:o"),                      # the container is of a version that never answered
                   (dict(answers="2.0.0"), "head sha256:c"),                         # it answers itself
                   (dict(was=""), "head sha256:c"), (dict(was="gone x"), "head sha256:c")):  # nothing better known
        rc, out, d = _what_runs(tmp_path, **kw)
        assert rc == 0 and f"AT={at}\n" in out and (d / "runs-at").read_text() == at + "\n", (kw, out)
    rc, out, d = _what_runs(tmp_path, needed="")
    assert rc == 1 and "only good copy" in out and "Nothing was changed" in out, out
    rc, out, d = _what_runs(tmp_path, answers="2.0.0", needed="")       # it did start in the end
    assert rc == 0 and not (d / "before-upgrade" / "needed").exists(), out
    rc, out, d = _what_runs(tmp_path, answers="2.0.0", needed="back\n")   # it answers on emptied databases
    assert rc == 1 and (d / "before-upgrade" / "needed").exists(), out


@needs_bash
def test_an_upgrade_stopped_from_outside_leaves_the_router_running(tmp_path):
    rc, out, log, _ = _router(tmp_path, upgrade=1, HANG="1")
    assert rc == 1 and "stopped: nothing was upgraded" in out, out
    assert log[-1] == "docker compose start" and any("checkout -q abc" in x for x in log), log


@needs_bash
def test_an_upgrade_without_room_for_the_copy_changes_nothing(tmp_path):
    rc, out, log, d = _router(tmp_path, upgrade=1, FREE="1000")
    assert rc == 1 and "nothing was upgraded" in out and "--no-backup" in out, out
    assert "docker compose start" in log and "docker compose up -d" not in log
    assert (d / "data" / "main.sqlite").read_text() == "before\n"
    rc, out, log, d = _router(tmp_path, upgrade=1, FREE="1000", BACKUP=0)
    assert rc == 0 and "does not go back by itself" in out, out


@needs_bash
def test_a_restore_stops_the_router_only_when_there_is_something_to_restore(tmp_path):
    rc, out, log, _ = _router(tmp_path, restore="/nowhere/x.fbak")
    assert rc == 1 and "no such file" in out and not any("stop" in x for x in log), out
    f = tmp_path / "b.fbak"
    f.write_text("x")
    rc, out, log, _ = _router(tmp_path, restore=_posix(f), stdin="\n")
    assert rc == 1 and "no backup passphrase" in out and not any("stop" in x for x in log), out
    rc, out, log, d = _router(tmp_path, restore=_posix(f), stdin="right words\n", RESTORE_RC="2")
    assert rc == 1 and "the router was started again as it was" in out, out
    assert log.index("docker compose stop -t 30") < log.index("docker compose start")
    assert not (d / "data" / "restore" / "upload.fbak").exists()
    assert (d / "pass").read_text() == "right words\n"


@needs_bash
def test_a_release_list_that_cannot_be_read_is_said(tmp_path):
    t = _text("install/router.sh")
    helpers = "\n".join(re.findall(r"^(?:bold|ok|warn|die)\(\)\s.*$", t, re.M))
    step = _cut(t, 'if [ -z "$VERSION" ]; then\n    VERSION=$(git ls-remote', "\nfi\n")
    r = _bash(tmp_path, f"set -euo pipefail\nVERSION=''; REPO=https://x.invalid/r\n{helpers}\n{step}\necho ON\n",
              bins={"git": "exit 128\n"})
    assert r.returncode == 1 and b"cannot read the releases from https://x.invalid/r" in r.stderr
    assert b"ON" not in r.stdout


SERVICES = [("gateway-admin-service", "GATEWAY_INSPECT", "gateway_inspect_service.py", "8899"),
            ("meridian-auth-service", "MERIDIAN_AUTH", "meridian_auth_service.py", "8898")]


@needs_bash
@pytest.mark.parametrize("folder,pre,svc,port", SERVICES)
def test_a_root_services_token_is_in_a_private_file_and_a_new_run_keeps_its_settings(
        tmp_path, folder, pre, svc, port):
    units, dest = tmp_path / "units", tmp_path / "dest"
    units.mkdir()
    script = (ROOT / "contrib" / folder / "install.sh").read_bytes()
    here = tmp_path / "src" / "contrib" / folder
    here.mkdir(parents=True)
    (tmp_path / "src" / "foundry_router").mkdir()
    (tmp_path / "src" / "foundry_router" / "__init__.py").write_text("")
    (here / "install.sh").write_bytes(script)
    (here / svc).write_text("one", encoding="utf-8")
    bins = {"systemctl": "exit 0\n", "curl": 'echo "$*" >> "$LOG"\nwhile [ $# -gt 0 ]; do [ "$1" != -o ] || echo fetched > "$2"; shift; done\n', "python3": "exit 0\n", "sleep": "exit 0\n"}

    def run(**env):
        # a session of its own: nobody is there to be asked
        kw = {} if WIN else {"start_new_session": True}
        b = tmp_path / "bin"
        b.mkdir(exist_ok=True)
        for n, body in bins.items():
            stand_in(b / n, "#!/usr/bin/env bash\n" + body)
        path = f"{b}{os.pathsep}{Path(BASH).parent}{os.pathsep}{os.environ['PATH']}"
        r = subprocess.run([BASH, _posix(here / "install.sh")], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=60, env={**os.environ, "PATH": path, "LOG": _posix(tmp_path / "log"),
                                            "UNIT_DIR": _posix(units), "DEST": _posix(dest), **env}, **kw)
        assert r.returncode == 0 or env.get(f"{pre}_TOKEN"), r.stdout + r.stderr
        if r.returncode:
            return r.stdout.decode()
        unit, = units.iterdir()
        return unit.read_text(), dict(x.split("=", 1) for x in (dest / "service.env").read_text().splitlines())
    unit, e = run(**{f"{pre}_BIND": "127.0.0.1"})
    token = e[f"{pre}_TOKEN"]
    assert len(token) == 32 and token not in unit and "EnvironmentFile=" in unit
    assert e[f"{pre}_PORT"] == port and (dest / svc).read_text() == "one"     # the file beside it
    # a token that systemd would read as another one; a service file in a folder of anybody's
    assert "cannot carry" in run(**{f"{pre}_BIND": "127.0.0.1", f"{pre}_TOKEN": "ab\\cd"})
    (tmp_path / "src" / "foundry_router" / "__init__.py").unlink()
    (here / svc).write_text("planted", encoding="utf-8")
    run(**{f"{pre}_BIND": "127.0.0.1"})
    assert (dest / svc).read_text() != "planted" and svc in "".join(_log(tmp_path))
    (tmp_path / "src" / "foundry_router" / "__init__.py").write_text("")
    if not WIN:
        assert (dest / "service.env").stat().st_mode & 0o777 == 0o600
        shutil.rmtree(dest)
        next(units.iterdir()).unlink()
        assert run()[1][f"{pre}_BIND"] == "127.0.0.1"                         # nothing given
    # an install from before: its unit held the settings; they are kept
    shutil.rmtree(dest)
    next(units.iterdir(), units / "u.service").write_text(
        f"[Service]\nEnvironment={pre}_BIND=0.0.0.0\nEnvironment={pre}_PORT=9000\n"
        f"Environment={pre}_TOKEN=tok-before\n", newline="\n")
    unit, e = run()
    assert (e[f"{pre}_BIND"], e[f"{pre}_PORT"], e[f"{pre}_TOKEN"]) == ("0.0.0.0", "9000", "tok-before")
    assert "tok-before" not in unit


@needs_bash
def test_a_slot_option_without_its_value_is_refused():
    f = ROOT / "contrib" / "studio-slot" / "windows" / "foundry-slot"
    for o in ("--project", "--game", "--place-id", "--slot", "--root", "--sync"):
        r = subprocess.run([BASH, _posix(f), "status", o], capture_output=True, text=True, timeout=30,
                           encoding="utf-8")
        assert r.returncode == 2 and f"{o} needs a value" in r.stderr, (o, r.stdout, r.stderr)


@needs_bash
@pytest.mark.parametrize("rojo,reopen,want", [(0, 0, 0), (1, 0, 1), (1, 3, 3), (0, 3, 3)])
def test_a_reopen_says_when_rojo_did_not_restart(tmp_path, rojo, reopen, want):
    py = stand_in(tmp_path / "py", f'#!/usr/bin/env bash\necho "$*" >> "$LOG"\n'
                                   f'case "$*" in *"restart rojo"*) exit {rojo} ;; esac\necho reopened\nexit {reopen}\n')
    r = _bash(tmp_path, f"exec '{_posix(BASH)}' '{_posix(ROOT)}/contrib/studio-slot/windows/studio-reopen' --wait --rojo\n",
              FOUNDRY_PY=_posix(py), FOUNDRY_SLOT_ROOT=_posix(tmp_path), FOUNDRY_DIR=_posix(ROOT))
    out = r.stdout.decode().splitlines()
    assert r.returncode == want, (out, r.stderr)
    assert "reopened" in out and len(_log(tmp_path)) == 2             # Studio is reopened either way
    assert any(x.startswith("studio-reopen: Rojo did not restart") for x in out) is bool(rojo)
    assert (out[-1] == "reopened") is (not rojo or bool(reopen))      # why Studio is not back comes last


@needs_bash
def test_a_repair_keeps_the_slots_image_tag(tmp_path):
    t = _text("contrib/studio-slot/proxmox/setup-host.sh")
    lines = [x.strip() for x in t.splitlines() if re.match(r"\s*echo \"SLOT_IMAGE_(TAG|RELEASE)=", x)]
    assert lines and any("SLOT_IMAGE_TAG" in x for x in lines)
    for old, want in (("v0.9", "v0.9"), ("", "v1.0")):
        r = _bash(tmp_path, f"set -u\nVERSION=1.0 OLD_TAG='{old}' OLD_REL='{old}'\n" + "\n".join(
            x for x in lines if "SLOT_IMAGE_TAG" in x) + "\n")
        assert r.stdout.decode().strip() == f"SLOT_IMAGE_TAG={want}", r.stderr


# ------------------------------------------------------------------ slot.ps1

@needs_ps
def test_tasks_stopped_for_a_move_are_started_when_the_run_stops(tmp_path):
    t = _text("install/slot.ps1")
    fn = _cut(t, "$StoppedTasks = New-Object", "\n}\n")
    f = tmp_path / "t.ps1"
    f.write_text("$ErrorActionPreference = 'Stop'\n"
                 "function Start-ScheduledTask { param($TaskName, $ErrorAction) Write-Output \"start $TaskName\" }\n"
                 "function Warn($t) { Write-Output \"warn $t\" }\n" + fn +
                 "try { [void]$StoppedTasks.Add('lanes'); [void]$StoppedTasks.Add('studio')\n"
                 "  $StoppedTasks.Remove('studio'); throw 'x' } catch { } finally { Start-StoppedTasks }\n"
                 "Start-StoppedTasks\n", encoding="utf-8")
    from tests.win_ps import SHELLS
    for sh in SHELLS:
        r = subprocess.run([sh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                           capture_output=True, text=True, timeout=90)
        out = r.stdout.splitlines()
        assert out[0] == "start lanes" and len(out) == 2 and "was started again" in out[1], (r.stdout, r.stderr)
    # the run's own finally does it, before the slot is let go
    end = t[t.rindex("finally {"):]
    assert end.index("Start-StoppedTasks") < end.index("Exit-SlotLock")
