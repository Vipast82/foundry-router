"""Test fixtures: an app instance with background loops disabled, no real
backends, and a brain endpoint pointing at a guaranteed-refused port — which
is exactly what the brain-unreachable fallback tests need."""

import itertools
import json
import os
import re
import sys

os.environ["FOUNDRY_DISABLE_BACKGROUND"] = "1"  # before any app import
# no background training runs from coordinator tests (tests opt in explicitly)
os.environ["FOUNDRY_TRAINING_AUTO"] = "0"

import pytest

# A worker plus the git / pytest / fake-coordinator subprocesses its tests start
# peaks around this much memory (workers sit near 200 MB resident).
_WORKER_MB = 400


def pytest_xdist_auto_num_workers(config):
    """`-n auto` (the default in pyproject.toml): one worker per physical core,
    capped by the memory that is free now (this workstation also runs Studio,
    Kilo and the live stack), and no workers at all for a run of one named test
    (`pytest tests/x.py::test_y` stays a plain serial run). Running a handful of
    named tests gets at most one worker per test. PYTEST_XDIST_AUTO_NUM_WORKERS
    still overrides all of this; `-n 0` turns xdist off."""
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None                                   # xdist's own hook reads it
    try:
        import psutil
        cores = psutil.cpu_count(logical=False) or psutil.cpu_count() or 1
        by_memory = int(psutil.virtual_memory().available / 2**20 // _WORKER_MB)
    except ImportError:
        cores = max(1, (os.cpu_count() or 2) // 2)
        by_memory = cores
    n = max(1, min(cores, by_memory))
    args = [a for a in config.args if a.strip()]
    if args and all("::" in a for a in args):
        n = min(n, len(args))
    return n if n > 1 else 0

if os.name == "nt":
    # no test subprocess (git, pwsh, fake coordinators, venv launchers) may open
    # a console window and steal focus from the desktop
    import subprocess as _sp

    _NO_WINDOW = getattr(_sp, "CREATE_NO_WINDOW", 0x08000000)
    _DETACHED = getattr(_sp, "DETACHED_PROCESS", 0x00000008)
    _CREATE_NEW_CONSOLE = getattr(_sp, "CREATE_NEW_CONSOLE", 0x00000010)
    _real_popen_init = _sp.Popen.__init__

    def _hidden_popen_init(self, *a, **kw):
        flags = kw.get("creationflags", 0) or 0
        flags &= ~(_DETACHED | _CREATE_NEW_CONSOLE)
        kw["creationflags"] = flags | _NO_WINDOW
        _real_popen_init(self, *a, **kw)

    _sp.Popen.__init__ = _hidden_popen_init

# No test uses the network (0.146.2). A lookup of a name that isn't local fails at
# once with the gaierror a real failed lookup gives (it cost about 2.7 s each on
# Windows: router tests upsert MCP servers like http://x/mcp), and the "nothing
# listens here" endpoint 127.0.0.1:9 resolves to 0.0.0.0:9, which fails at once
# instead of after Windows' 2 s of SYN retries. FOUNDRY_TEST_NETWORK=1 turns it off.
if os.environ.get("FOUNDRY_TEST_NETWORK") != "1":
    import ipaddress as _ip
    import socket as _socket

    _real_getaddrinfo = _socket.getaddrinfo
    _LOCAL_NAMES = {"localhost", "testserver", ""}

    def _test_getaddrinfo(host, port, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else (host or "")
        try:
            _ip.ip_address(h.strip("[]"))
            numeric = True
        except ValueError:
            numeric = False
        if not numeric and h.lower() not in _LOCAL_NAMES and not h.lower().endswith(".localhost"):
            raise _socket.gaierror(11001, f"no network in tests: {h!r} is not resolved")
        if h == "127.0.0.1" and str(port) == "9":
            h = "0.0.0.0"
        return _real_getaddrinfo(h, port, *a, **kw)

    _socket.getaddrinfo = _test_getaddrinfo

# v0.181.358: no test may reach GitHub or the internet by accident, also from a subprocess
# (a test's missing stand-in once ran the real `gh`, which called api.github.com). Two parts:
# - in this process, a lookup of a GitHub name is recorded (it still fails as above);
# - every subprocess gets HTTP(S)_PROXY / ALL_PROXY pointing at a recording proxy on
#   127.0.0.1 that refuses everything (403), and git's ssh forms of github.com are rewritten
#   to https so they reach the proxy too. curl, git, gh, pwsh 7 and Python children follow it.
# A test that recorded a public host fails, unless it is marked @pytest.mark.network_ok.
# Not covered: a child started with its own proxy variables, Windows PowerShell 5.1 (it uses the
# system proxy), and raw sockets in a child. ssh-keygen opens no network connection at all.
import http.server as _hs
import ipaddress as _ipa
import threading as _th
import subprocess as _sp2

_NET_SEEN: list = []
_NET_LOCK = _th.Lock()
_GITHUB = ("github.com", "githubusercontent.com", "githubassets.com", "ghcr.io")
_DUMMY_TLDS = {"invalid", "test", "example", "localhost", "local", "lan", "internal", "home",
               "arpa", "corp"}


def _is_github(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == g or h.endswith("." + g) for g in _GITHUB)


def _is_public(host: str) -> bool:
    """A name or address that would leave this machine for the internet."""
    h = (host or "").lower().strip("[]").rstrip(".")
    if not h:
        return False
    try:
        ip = _ipa.ip_address(h)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
                    or ip.is_reserved or ip.is_multicast)
    except ValueError:
        pass
    if "." not in h:
        return False
    if h.rsplit(".", 1)[1] in _DUMMY_TLDS:
        return False
    return h not in ("example.com", "example.org", "example.net") and \
        not h.endswith((".example.com", ".example.org", ".example.net"))


def _net_note(host: str, how: str) -> None:
    with _NET_LOCK:
        _NET_SEEN.append(f"{how} {host}")


if os.environ.get("FOUNDRY_TEST_NETWORK") != "1":
    _gai_before = _socket.getaddrinfo

    def _guarded_getaddrinfo(host, port, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else (host or "")
        if _is_github(h):
            _net_note(h, "lookup")
        return _gai_before(host, port, *a, **kw)

    _socket.getaddrinfo = _guarded_getaddrinfo

    class _RefusingProxy(_hs.BaseHTTPRequestHandler):
        def _refuse(self):
            target = self.path
            if self.command == "CONNECT":
                host = target.rsplit(":", 1)[0]
            else:
                import urllib.parse as _up
                host = _up.urlsplit(target).hostname or self.headers.get("Host", "")
            if _is_public(host) or _is_github(host):
                _net_note(host, f"subprocess {self.command}")
            body = b"no network in tests (tests/conftest.py)\n"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_CONNECT = \
            do_OPTIONS = _refuse

        def log_message(self, *a):
            pass

    _PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                   "all_proxy")
    _NO_PROXY = "localhost,127.0.0.1,::1,.localhost,testserver"
    _GIT_REWRITE = ("'url.https://github.com/.insteadof'='git@github.com:' "
                    "'url.https://github.com/.insteadof'='ssh://git@github.com/'")

    def _drop_inherited(env: dict) -> dict:
        """A pytest worker (xdist) is itself a child of the guarded controller: it inherits the
        controller's proxy, which this process must not use, nor hand on to its children."""
        url = env.pop("NETGUARD_TEST_PROXY", "")
        if url:
            for k in _PROXY_KEYS:
                if env.get(k) == url:
                    env.pop(k)
            for k in ("NO_PROXY", "no_proxy"):
                if env.get(k) == _NO_PROXY:
                    env.pop(k)
            have = env.get("GIT_CONFIG_PARAMETERS", "").replace(_GIT_REWRITE, "").strip()
            if have:
                env["GIT_CONFIG_PARAMETERS"] = have
            else:
                env.pop("GIT_CONFIG_PARAMETERS", None)
        return env

    _drop_inherited(os.environ)

    _proxy = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _RefusingProxy)
    _proxy.daemon_threads = True
    _th.Thread(target=_proxy.serve_forever, name="test-refusing-proxy", daemon=True).start()
    _PROXY_URL = f"http://127.0.0.1:{_proxy.server_address[1]}"
    _CHILD_NET_ENV = {k: _PROXY_URL for k in _PROXY_KEYS}
    _CHILD_NET_ENV.update({k: _NO_PROXY for k in ("NO_PROXY", "no_proxy")})
    _CHILD_NET_ENV["NETGUARD_TEST_PROXY"] = _PROXY_URL

    def _child_env(env):
        if env is not None:
            env = _drop_inherited(dict(env))
            if any(k in env for k in _PROXY_KEYS):
                return env                  # the test set its own proxy: leave it alone
        base = dict(os.environ if env is None else env)
        base.update(_CHILD_NET_ENV)         # also over a proxy this machine itself sets
        have = base.get("GIT_CONFIG_PARAMETERS", "")
        if "insteadof'='git@github.com:" not in have:
            base["GIT_CONFIG_PARAMETERS"] = f"{have} {_GIT_REWRITE}".strip()
        return base

    _popen_before = _sp2.Popen.__init__

    def _net_popen_init(self, *a, **kw):
        if len(a) > 9:                      # env passed by position (never in this repo)
            return _popen_before(self, *a, **kw)
        kw["env"] = _child_env(kw.get("env"))
        _popen_before(self, *a, **kw)

    _sp2.Popen.__init__ = _net_popen_init


# v0.181.430: no test may use the folders a router has when nobody names others (/config and
# /data; C:\config and C:\data on Windows). Linux refused them by chance, for want of rights;
# on a workstation a test that forgot its own folders wrote there. Opening a file or a database,
# making a folder, moving and deleting there is refused in this process on both systems, and the
# test fails even when the program went on without it. Only naming such a path is fine.
_DEFAULTS_SEEN: list = []
_DEFAULTS = tuple(os.path.normcase(os.path.abspath(p)) for p in ("/config", "/data"))
_LONG = "\\\\?\\"                       # what Windows puts before a long path
_USES = {"open": 1, "sqlite3.connect": 1, "os.mkdir": 1, "os.remove": 1, "os.rmdir": 1, "os.rename": 2}


def _in_defaults(p) -> bool:
    if not isinstance(p, (str, bytes, os.PathLike)):
        return False
    p = os.fsdecode(p)
    if "config" not in p.lower() and "data" not in p.lower():
        return False
    if p.startswith("file:"):
        from urllib.parse import unquote
        p = re.sub(r"^//(?:localhost)?(?=/)", "", unquote(p[5:].split("?")[0].split("#")[0]))
        p = re.sub(r"^/+(?=[A-Za-z]:)", "", p) if os.name == "nt" else p
    p = os.path.normcase(os.path.abspath(re.sub(r"^//+", "/", p.removeprefix(_LONG))))
    return any(p == d or p.startswith(d + os.sep) for d in _DEFAULTS)


def _no_default_folders(event, args):
    for p in args[:_USES.get(event, 0)]:
        if _in_defaults(p):
            _DEFAULTS_SEEN.append(f"{event} {os.fsdecode(p)}")
            raise PermissionError(13, "a test uses the default folder of a router; give it folders of its own "
                                      "(tmp_path, FOUNDRY_CONFIG, FOUNDRY_DATA_DIR)", os.fsdecode(p))


sys.addaudithook(_no_default_folders)


@pytest.fixture(autouse=True)
def _folders_of_its_own():
    _DEFAULTS_SEEN.clear()
    yield
    seen = sorted(set(_DEFAULTS_SEEN))
    _DEFAULTS_SEEN.clear()
    if seen:
        pytest.fail("this test uses the default folder of a router, /config or /data; give it folders of its "
                    "own (tmp_path, FOUNDRY_CONFIG, FOUNDRY_DATA_DIR): " + "; ".join(seen[:5]), pytrace=False)


def missing_tools(want: str) -> list:
    import shutil
    return [t for t in want.replace(",", " ").split() if not shutil.which(t)]


def inside_the_defaults(config) -> str:
    """Why no test can run from here, or "": the checkout or the temporary folder is in one of them."""
    import tempfile
    for what, p in (("this checkout", __file__), ("the temporary folder", tempfile.gettempdir()),
                    ("--basetemp", getattr(getattr(config, "option", None), "basetemp", None))):
        if p and _in_defaults(p):
            return (f"{what} lies below /config or /data ({p}): the tests refuse every use of these two, the "
                    "default folders of a router; put it somewhere else")
    return ""


def pytest_configure(config):
    here = inside_the_defaults(config)
    if here:
        raise pytest.UsageError(here)
    # a test whose tool is missing skips; where the tools must be there (the release's run),
    # FOUNDRY_TESTS_NEED names them and the run does not start without one
    gone = missing_tools(os.environ.get("FOUNDRY_TESTS_NEED", ""))
    if gone:
        raise pytest.UsageError(f"not installed here: {', '.join(gone)} (FOUNDRY_TESTS_NEED)")
    config.addinivalue_line(
        "markers", "network_ok: the test may reach a public host (tests/conftest.py's guard)")


@pytest.fixture(autouse=True)
def _no_network_by_accident(request):
    with _NET_LOCK:
        _NET_SEEN.clear()
    yield
    with _NET_LOCK:
        seen = sorted(set(_NET_SEEN))
        _NET_SEEN.clear()
    if seen and request.node.get_closest_marker("network_ok") is None:
        pytest.fail("this test reached for the network (mark it network_ok if that is meant): "
                    + "; ".join(seen[:10]), pytrace=False)

# What the router remembers between requests, kept in module-level tables for the life of the
# process: (module, the table). A worker runs many tests in one process and, with --dist
# worksteal, in no fixed order, so a test must not find what another one left there.
_BETWEEN_REQUESTS = (
    ("foundry_router.context_guard", "_memos"),      # where a conversation was cut
    ("foundry_router.context_guard", "_ratio"),      # characters per token learned for a model
    ("foundry_router.client_compaction", "_logged"),  # warned once for a conversation
    ("foundry_router.client_gap", "_last"),          # when a conversation was last answered
    ("foundry_router.lanes", "_PINS"),               # the lane a conversation is pinned to
    ("foundry_router.perf_history", "_cold"),        # prefill rates read from a database once
    ("foundry_router.rate_limit", "_HITS"),          # who did what in the last minute
    ("foundry_router.my_usage", "_MINE"),            # a user's figures, kept for a minute
    ("foundry_router.tool_media", "_REFUSED"),       # what the media server refused
)


_NO_CONTEXT = None
_REQUEST_VARS = {"modules": -1, "vars": []}


def _request_vars() -> list:
    """Every context variable of the loaded foundry_* modules (what one request carries: its
    persona's settings, its client, its route). Looked for again when a module was loaded."""
    import contextvars
    import sys
    if len(sys.modules) != _REQUEST_VARS["modules"]:
        found = {}
        for name, mod in list(sys.modules.items()):
            if mod is not None and name.startswith("foundry_"):
                for v in list(vars(mod).values()):
                    if isinstance(v, contextvars.ContextVar):
                        found[id(v)] = v
        _REQUEST_VARS.update(modules=len(sys.modules), vars=list(found.values()))
    return _REQUEST_VARS["vars"]


@pytest.fixture(autouse=True)
def _keys_back_after_a_test(monkeypatch):
    """v0.181.398: a coordinator's `run` and `tick` move the keys of their process out of its
    environment (foundry_platform/keys.py). A test that ticks one does it to this worker: what
    was there comes back, and nothing stays in the module's memory."""
    from foundry_platform import keys as K
    monkeypatch.setattr(K, "_HELD", {})
    had = {k: v for k, v in os.environ.items() if K.is_key(k)}
    yield
    for k, v in had.items():
        os.environ.setdefault(k, v)


@pytest.fixture(autouse=True)
def _nothing_remembered_from_another_test():
    """v0.181.382. Two tests of tests/test_thinking_context.py send the same conversation to
    the same persona and model. The one that ran second in a worker found the cut the first
    had left (context_guard._memos), so the guard had nothing new to log and the test failed:
    once on GitHub, then in every repeat. Only modules that are loaded are touched.

    The same for what a request carries in context variables: a test that is no coroutine sets
    them in the worker's own context, where they stay (tests/test_reasoning_effort.py set a
    persona's thinking level, and the tests that ran after it in that worker read it). Each
    is put back to its default; one without a default is left alone."""
    import contextvars
    import sys
    global _NO_CONTEXT
    for mod, name in _BETWEEN_REQUESTS:
        m = sys.modules.get(mod)
        if m is not None:
            getattr(m, name).clear()
    if _NO_CONTEXT is None:
        _NO_CONTEXT = contextvars.Context()
    for v in _request_vars():
        try:
            default = _NO_CONTEXT.run(v.get)
        except LookupError:
            continue
        if v.get() is not default:
            v.set(default)
    yield


TEST_CONFIG = """
server: {host: 127.0.0.1, port: 11435}
agent_brain:
  provider: ollama
  endpoint: "http://127.0.0.1:9"   # nothing listens here — brain is unreachable
  model: "test-brain"
backend_pool:
  mode: internal
  failure_threshold: 3
  cooldown_seconds: 60
  internal:
    backends: []
guardrails:
  authority: internal
  max_steps_per_request: 5
  max_paid_calls_per_request: 2
registry:
  research:
    enabled: false
mcp_servers: []
"""


@pytest.fixture()
def app(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(TEST_CONFIG, encoding="utf-8")
    from foundry_router.main import create_app
    yield create_app(config_path=cfg_path, database_path=tmp_path / "test.sqlite")
    # v0.181.426: the next test in this worker may use a pool with no router around it
    from foundry_router import agent_guard
    agent_guard.install(None)


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        yield c


_REAL_APPDATA = os.environ.get("APPDATA")
_REAL_XDG = os.environ.get("XDG_CONFIG_HOME")


@pytest.fixture(scope="module", autouse=True)
def _nobody_is_asking_any_more():
    """v0.181.428. The router's access check (agent_guard, user_access) knows one router per
    process, and who is asking stands in context variables. A file that started a router of its own
    or set one of them leaves it to the next file in the same worker: a pool with no router around
    it was then asked for a caller that is long gone. After each file all of it is as at the start."""
    yield
    guard = sys.modules.get("foundry_router.agent_guard")
    if guard is not None:
        guard.install(None)
    for mod, var, empty in (("client_auth", "_client", None), ("request_context", "_backend_pin", None),
                            ("user_access", "_ASKED", "")):
        m = sys.modules.get("foundry_router." + mod)
        if m is not None:
            getattr(m, var).set(empty)
    # v0.181.429: and who was heard when, by name: a slot of the next file may have the same name
    keys = sys.modules.get("foundry_router.client_keys")
    if keys is not None:
        for known in (keys.activity.seen, keys.activity.rejected, keys.activity._keyless):
            known.clear()


@pytest.fixture(autouse=True)
def _no_live_foundry_client(tmp_path_factory, monkeypatch):
    """No test may reach the Foundry Client running on this machine (0.145.0: its
    API can restart Rojo and reopen Studio). The coordinator's client discovery
    looks in an empty folder unless a test points APPDATA / XDG_CONFIG_HOME
    somewhere itself."""
    from foundry_coordinator import client_api
    real = client_api.config_dir
    empty = tmp_path_factory.mktemp("no-client")

    def guarded():
        if os.environ.get("APPDATA") == _REAL_APPDATA and \
                os.environ.get("XDG_CONFIG_HOME") == _REAL_XDG:
            return empty / "FoundryClient"
        return real()
    monkeypatch.setattr(client_api, "config_dir", guarded)


_REAL_HOME = os.path.realpath(os.path.expanduser("~"))


def _is_the_real_home(home) -> bool:
    """`home` is the home folder of the user who runs the suite, however it is spelled: none
    given, "~", another case, a trailing separator, a short name, a link to it."""
    path = os.path.expanduser(str(home or "~"))
    try:
        if os.path.samefile(path, _REAL_HOME):
            return True
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(path)) == os.path.normcase(_REAL_HOME)


class _HomeGuard:
    """Stands in for a function that writes under `home` (its second argument): the real home
    becomes an empty folder, made when first needed; any other home is passed on as it is."""

    def __init__(self, real, empty):
        self.real, self.empty = real, empty

    def __call__(self, enr, home, *a, **kw):
        if _is_the_real_home(home):
            home = self.empty()
        return self.real(enr, home, *a, **kw)


@pytest.fixture(scope="session", autouse=True)
def _guards_before_any_fixture(tmp_path_factory):
    """v0.181.390: a module- or session-scoped fixture is set up before the function-scoped
    guards below exist, and two such fixtures tick a real coordinator. The guards that are plain
    values are therefore also set once for the whole run, with a patcher of their own."""
    mp = pytest.MonkeyPatch()
    base = tmp_path_factory.mktemp("run-guards")
    (base / "coordinator-state").mkdir()
    mp.setenv("FOUNDRY_COORD_STATE", str(base / "coordinator-state"))
    from foundry_coordinator import client_api
    real = client_api.config_dir

    def guarded():
        if os.environ.get("APPDATA") == _REAL_APPDATA and \
                os.environ.get("XDG_CONFIG_HOME") == _REAL_XDG:
            return base / "FoundryClient"
        return real()
    mp.setattr(client_api, "config_dir", guarded)
    from foundry_automation import agent_backends as AB
    from foundry_automation import service_map as SM
    from foundry_coordinator import full_copy, slot_clean
    mp.setattr(AB, "client_opencode_port", lambda path=None: 0)
    mp.setattr(SM, "global_kilo_paths", lambda: [])
    mp.setattr(slot_clean, "_on", lambda P: False)
    mp.setattr(full_copy, "_days", lambda P: 0.0)
    _more_guards(mp, base / "run")                # v0.181.392
    yield base
    mp.undo()        # (this patcher's own patches; not a test's `monkeypatch`)


@pytest.fixture(autouse=True)
def _no_real_home_for_the_repo_key(tmp_path_factory, monkeypatch):
    """v0.181.390: the workstation enrolment writes the game's repo key and the pinned host
    key where git finds them (~/.git-credentials, ~/.ssh) and takes the user's own home when
    it is given none. Here the two functions that write them get an empty folder in place of
    the real home; a test that passes a home of its own keeps it."""
    try:
        from foundry_client import workstation as WS
    except ImportError:              # the client's extra is not installed: nothing to guard
        return
    made = []

    def empty() -> str:
        if not made:
            made.append(str(tmp_path_factory.mktemp("no-home")))
        return made[0]
    for name in ("_repo_key", "known_hosts"):
        monkeypatch.setattr(WS, name, _HomeGuard(getattr(WS, name), empty))


@pytest.fixture(autouse=True)
def _no_probe_of_this_machines_ports(monkeypatch):
    """v0.181.390: a fresh workstation set-up asks which of the client's and Kilo's usual ports
    are taken, by connecting to them. With a Foundry running on the test machine the answer, and
    the ports it then writes, differed. Here every port is free, unless a test says otherwise
    (tests/test_ports_v314.py)."""
    try:
        from foundry_client import ports
    except ImportError:              # the client's extra is not installed: nothing to guard
        return
    monkeypatch.setattr(ports, "busy_for_us", lambda port: False)


@pytest.fixture(autouse=True)
def _no_live_coordinator_state(tmp_path_factory, monkeypatch):
    """v0.181.390: the coordinator's command line, its slot keys and its Blender runs look in
    $FOUNDRY_COORD_STATE, else in ~/.foundry-coordinator: the state folder of the coordinator
    that runs on this machine (its heartbeat, its database, its keys). A test that calls the
    command line with no --state read that heartbeat. Here the variable names an empty folder,
    unless a test sets it itself."""
    monkeypatch.setenv("FOUNDRY_COORD_STATE", str(tmp_path_factory.mktemp("no-coordinator-state")))


# ---- v0.181.392: seven more places of the machine the suite runs on -------------------------

_PLACES = ("FOUNDRY_DATA_DIR", "FOUNDRY_BLENDER_DIR", "AU_LOCK_DIR", "GAME_LOCK_DIR")
_LAUNCHERS = ("FOUNDRY_MCP_OFFICIAL", "FOUNDRY_MCP_COMMUNITY")
_NO_LAUNCHER = json.dumps([sys.executable, "-c", "raise SystemExit(1)"])
_TEST_NO = itertools.count(1)
# the ports a Foundry on the machine listens on by default: the client, Kilo and the range its
# console scans, OpenCode, Rojo and the push bridge, the router (http and https), a local
# model, Blender
_USUAL_PORTS = {47811, 4096, 4120, 34872, 34873, 11435, 11436, 8080, 9876} | set(range(4097, 4117))
_REAL: dict = {}        # what the guards stand in for, as it was when the run began
# v0.181.394: set here, as a shell that starts the run might; the run-wide guards take it away
# with the others (_no_winners), and a test looks that it is gone
os.environ["FOUNDRY_CLIENT_SECRET_GUARD_CANARY"] = "set before the run's guards"


def _reals() -> dict:
    """Taken once, before a guard is set: the run-wide fixture asks first."""
    if not _REAL:
        import urllib.request
        from foundry_coordinator import infra, slot_ssh
        from foundry_coordinator.projects.roblox import adapter as RA
        from foundry_coordinator.projects.roblox import studio_gate as SG
        try:
            from pathlib import Path
            from foundry_client import config as CC
            # the user's own config folder in every form it can take: as the variables are
            # set now, and under the real home as each system spells it (a test may take
            # the variable away, or stand in for the other system)
            own = {CC.config_dir(), Path.home() / "AppData" / "Roaming" / "FoundryClient",
                   Path.home() / ".config" / CC.APP_ID}
            _REAL.update(config_dir=CC.config_dir,
                         users_config={os.path.normcase(str(p)) for p in own})
        except ImportError:          # the client's extra is not installed: no client store
            _REAL.update(config_dir=None, users_config=set())
        _REAL.update(
                     ssh_options=slot_ssh.ssh_options, check_endpoint=infra.check_endpoint,
                     run_doctor=SG.run_doctor,
                     rojo_check=RA.RobloxGameAdapter._rojo_check, rojo_answers=SG.rojo_answers,
                     urlopen=urllib.request.urlopen)
    return _REAL


def _places(mp, base) -> None:
    """The variables that name a folder or a program, pointed away from the machine's own:
    the router's data folder (else /data on the current drive), the Blender drop-ins (else
    ~/.foundry-blender, with the locks live Blender jobs share), the folder of the game's
    studio.lock (else the game's own scratch folder), and the coordinator's two Studio MCP
    servers (else Studio's own mcp.bat and an npx download). The folders are not made here:
    what needs one makes it. The program is one that ends at once with an error."""
    for name in _PLACES:
        mp.setenv(name, str(base / name.lower()))
    for name in _LAUNCHERS:
        mp.setenv(name, _NO_LAUNCHER)


def _no_winners(mp) -> None:
    """Variables of the shell the run was started from that would win over a guard: another
    game's <PREFIX>_LOCK_DIR, the client's config file, a client secret."""
    for name in list(os.environ):
        if (name.endswith("_LOCK_DIR") and name not in _PLACES) or \
                name == "FOUNDRY_CLIENT_CONFIG" or name.startswith("FOUNDRY_CLIENT_SECRET_"):
            mp.delenv(name, raising=False)


def _guard_secret_store(mp, folder) -> None:
    """The Foundry Client keeps its keys in the operating system's keyring when there is one
    (client.secret_store = auto), else in secrets.json beside client.toml. No test may read
    or write either of the user's own: there is no keyring, the store is the file, and a
    config folder that would be the user's own is `folder`. A test of the keyring gives its
    own stand-in (secrets._kr or secrets._os_keyring)."""
    real = _reals()
    if real["config_dir"] is None:
        return
    from foundry_client import config as CC
    from foundry_client import secrets as CS
    mp.setattr(CS, "_os_keyring", lambda: None)
    mp.setitem(CS._mode, "store", "auto")
    mp.setitem(CS._mode, "file", "")

    def guarded():
        got = real["config_dir"]()
        return folder / "FoundryClient" if os.path.normcase(str(got)) in real["users_config"] else got
    mp.setattr(CC, "config_dir", guarded)


def _under_the_real_ssh_folder(path: str) -> bool:
    mine = os.path.join(os.path.expanduser("~"), ".ssh").replace("\\", "/").rstrip("/") + "/"
    path = str(path).replace("\\", "/")
    if os.name == "nt":
        mine, path = mine.lower(), path.lower()
    return path.startswith(mine)


def _guard_ssh_keys(mp) -> None:
    """The ssh options for a slot offer the user's own keys (~/.ssh/id_*) after Foundry's. No
    test may hand a real private key to an ssh command: the options leave out every key under
    the real ~/.ssh. A test that makes a home of its own keeps its keys."""
    from foundry_coordinator import slot_ssh
    real = _reals()["ssh_options"]

    def guarded(host, *a, **kw):
        out = list(real(host, *a, **kw))
        if not _is_the_real_home(os.path.expanduser("~")):
            return out
        kept, i = [], 0
        while i < len(out):
            if out[i] == "-i" and i + 1 < len(out) and _under_the_real_ssh_folder(out[i + 1]):
                i += 2
                continue
            kept.append(out[i])
            i += 1
        return kept
    mp.setattr(slot_ssh, "ssh_options", guarded)


def _may_be_asked(host, port) -> bool:
    """On this machine and off Foundry's usual ports: where a test's own stand-in listens."""
    try:
        port = int(port or 0)
    except (TypeError, ValueError):
        return False
    return str(host or "").lower() in ("127.0.0.1", "localhost", "::1") and \
        port > 0 and port not in _USUAL_PORTS


def _guard_endpoints(mp) -> None:
    """The endpoints a project lists in [automation] preflight_endpoints and the router's
    health address (infra.check_endpoint), and a Roblox project's own question whether Rojo
    answers, asked in three places: the adapter's check, the gate runner's rojo_answers and
    its doctor. No test may depend on a Rojo, a Kilo, a local model or a router that runs
    on this machine or on the network: an endpoint is asked only where a test's own
    stand-in can be (_may_be_asked); any other counts as not reachable. The Rojo questions
    are also asked when the test has put its own stand-in in place of urlopen."""
    import urllib.request
    from urllib.parse import urlparse
    from foundry_coordinator import infra
    from foundry_coordinator.projects.roblox import adapter as RA
    from foundry_coordinator.projects.roblox import studio_gate as SG
    real = _reals()

    def check_endpoint(url, *a, **kw):
        try:
            u = urlparse(str(url))
            host, port = u.hostname, u.port
        except ValueError:
            host, port = "", 0
        if _may_be_asked(host, port):
            return real["check_endpoint"](url, *a, **kw)
        return "no live services in tests"

    def rojo_may_be_asked(repo) -> bool:
        if urllib.request.urlopen is not real["urlopen"]:
            return True
        try:
            return _may_be_asked("127.0.0.1", SG.rojo_port(repo))
        except Exception:                                         # noqa: BLE001
            return False

    def rojo_check(self):
        if rojo_may_be_asked(self.p.workspace):
            return real["rojo_check"](self)
        return {"name": "rojo", "ok": False,
                "detail": "rojo serve not reachable: no live services in tests"}

    def rojo_answers(repo):
        return real["rojo_answers"](repo) if rojo_may_be_asked(repo) else False

    def run_doctor(repo, *a, **kw):
        if rojo_may_be_asked(repo):
            return real["run_doctor"](repo, *a, **kw)

        def refused(*x, **y):
            raise OSError("no live services in tests")
        with pytest.MonkeyPatch.context() as m:       # for this one run of the doctor
            m.setattr(urllib.request, "urlopen", refused)
            return real["run_doctor"](repo, *a, **kw)
    mp.setattr(infra, "check_endpoint", check_endpoint)
    mp.setattr(RA.RobloxGameAdapter, "_rojo_check", rojo_check)
    mp.setattr(SG, "rojo_answers", rojo_answers)
    mp.setattr(SG, "run_doctor", run_doctor)


def _more_guards(mp, base) -> None:
    """All of them for the whole run (a module fixture runs before a test's own guards)."""
    _reals()
    _no_winners(mp)
    _places(mp, base)
    _guard_secret_store(mp, base)
    _guard_ssh_keys(mp)
    _guard_endpoints(mp)
    _guard_ssh_starts(mp, base)                   # v0.181.394


@pytest.fixture(autouse=True)
def _no_real_folders_or_launchers(_guards_before_any_fixture, monkeypatch):
    """v0.181.392: see _places. Every test gets folders of its own, so a lock one test leaves
    is not the next test's. A test that wants one of the defaults takes the variable away
    (monkeypatch.delenv), and one that wants its own sets it."""
    _places(monkeypatch, _guards_before_any_fixture / f"t{next(_TEST_NO)}")


@pytest.fixture(autouse=True)
def _no_real_secret_store(_guards_before_any_fixture, monkeypatch):
    """v0.181.392: see _guard_secret_store. Every test starts with the store on auto, no
    secrets file named, and an empty config folder of its own."""
    _guard_secret_store(monkeypatch, _guards_before_any_fixture / f"client{next(_TEST_NO)}")


@pytest.fixture(autouse=True)
def _no_real_ssh_keys(monkeypatch):
    """v0.181.392: see _guard_ssh_keys."""
    _guard_ssh_keys(monkeypatch)


@pytest.fixture(autouse=True)
def _no_probe_of_live_endpoints(monkeypatch):
    """v0.181.392: see _guard_endpoints."""
    _guard_endpoints(monkeypatch)


# ---- v0.181.394: no test starts ssh towards a real host --------------------------------------

# the options of each program that take a value (ssh(1), scp(1), sftp(1))
_SSH_OPTIONS = {"ssh": set("BbcDEeFIiJLlmOoPpQRSWw"), "scp": set("cDFiJloPSX"),
                "sftp": set("BbcDFiJloPRSsX")}
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
# [user@]host:path as scp and sftp write a remote file
_REMOTE_FILE = re.compile(r"^(?:[^@/\\:]+@)?(\[[^\]]+\]|[^:/\\\[\]]+):")
_REFUSED: list = []                                   # what was refused since the last look
_SSH = {"roots": [], "gate": ""}

# What git gets as its ssh for the run: a program that starts the stand-in the test has set for
# git (the repository's core.sshCommand, or GIT_SSH) and refuses anything else.
_SSH_GATE = r"""
import json, os, shlex, subprocess, sys
ROOTS = json.loads(%(roots)r)
def under(p):
    p = os.path.normcase(os.path.realpath(p))
    me = os.path.normcase(os.path.realpath(__file__))              # never this program itself
    return p != me and os.path.isfile(p) and any(p.startswith(r) for r in ROOTS)
def stand_in(words):
    if not words:
        return False
    if os.path.dirname(words[0]) and under(words[0]):
        return True
    name = os.path.basename(words[0].replace("\\", "/")).lower()
    rest = [w for w in words[1:] if not w.startswith("-")]
    return name.startswith(("python", "sh", "bash")) and name.split(".")[0] != "ssh" and \
        bool(rest) and under(rest[0])
def main():
    wants = [[os.environ["GIT_SSH"]]] if os.environ.get("GIT_SSH") else []
    r = subprocess.run(["git", "config", "--get", "core.sshCommand"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        wants.insert(0, shlex.split(r.stdout.strip()))
    for words in wants[:1]:
        if stand_in(words):
            return subprocess.call(words + sys.argv[1:])
    sys.stderr.write("no ssh towards another machine in tests\n")
    return 255
if __name__ == "__main__":
    sys.exit(main())
"""


def _program_name(word) -> str:
    name = os.path.basename(str(word or "").replace("\\", "/")).lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            name = name[:-len(ext)]
    return name


def _a_tests_own_file(path) -> bool:
    real = os.path.normcase(os.path.realpath(str(path)))
    return os.path.isfile(real) and any(real.startswith(root) for root in _SSH["roots"])


def _is_a_stand_in(words, env=None) -> bool:
    """The command is a program a test made, under the run's own temp folders, or an
    interpreter given such a file. A bare name is looked up on the child's PATH, except on
    Windows, which starts what it finds itself (the system folders come first there)."""
    import shutil
    if not words:
        return False
    first = str(words[0])
    if os.path.dirname(first):
        if _a_tests_own_file(first):
            return True
    elif os.name != "nt":
        found = shutil.which(first, path=(os.environ if env is None else env).get("PATH", os.defpath))
        if found and _a_tests_own_file(found):
            return True
    if _program_name(first).startswith("python") or _program_name(first) in ("sh", "bash"):
        rest = [str(w) for w in words[1:] if not str(w).startswith("-")]
        return bool(rest) and _a_tests_own_file(rest[0])
    return False


def _host_of(word: str) -> str:
    """[user@]host[:port], or [user@][v6 address][:port], without user and port."""
    host = word.rsplit("@", 1)[-1]
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.lower()


def _ssh_hosts(name: str, args: list) -> list:
    """The hosts an ssh, scp or sftp command line names: its own, a jump host, and one that
    an option puts in its place."""
    words, out, i = [], [], 0
    while i < len(args):
        a = str(args[i])
        i += 1
        if name == "ssh" and words and not a.startswith("-"):
            break                                       # the rest is the remote command
        if a == "--":
            words += [str(x) for x in args[i:]]
            break
        if not a.startswith("-") or len(a) < 2:
            words.append(a)
            continue
        for at, letter in enumerate(a[1:], 1):
            if letter in _SSH_OPTIONS[name]:            # its value: the rest, or the next word
                value = a[at + 1:]
                if not value and i < len(args):
                    value = str(args[i])
                    i += 1
                key, val = (re.split(r"\s*=\s*|\s+", value.strip(), maxsplit=1) + [""])[:2]
                key, val = key.lower(), val.strip().strip('"')
                if letter == "J" or (letter == "o" and key == "proxyjump"):
                    out += [_host_of(h) for h in (value if letter == "J" else val).split(",")
                            if h.strip().lower() != "none"]
                elif letter == "o" and key == "hostname":
                    out.append(_host_of(val.strip()))
                elif letter == "o" and key == "proxycommand" and val.strip().lower() != "none":
                    out.append("(a proxy command)")
                break
    if name == "ssh":
        for w in words[:1]:
            out.append(_host_of(w.split("://", 1)[1].split("/", 1)[0] if w.startswith("ssh://") else w))
        return out
    for w in words:
        if w.startswith(("scp://", "sftp://")):
            out.append(_host_of(w.split("://", 1)[1].split("/", 1)[0]))
        elif os.name == "nt" and len(w) > 1 and w[1] == ":" and w[0].isalpha():
            continue                                    # C:\a.txt, a local file
        elif (m := _REMOTE_FILE.match(w)):
            out.append(_host_of(w[:m.end() - 1]))
        elif name == "sftp" and "/" not in w and "\\" not in w:
            out.append(_host_of(w))                     # sftp [user@]host
    return out


def _words(args) -> list:
    """A command as Popen takes it, as words; [] for one this guard does not read."""
    import shlex
    if isinstance(args, (str, bytes, os.PathLike)):
        try:
            args = [w.strip('"') for w in shlex.split(os.fsdecode(args), posix=os.name != "nt")]
        except ValueError:
            return []
    if not isinstance(args, (list, tuple)):
        return []
    return [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in args]


def _ssh_refusal(args, env=None) -> str:
    """Why this command may not be started from a test, or "": an ssh, scp or sftp that is no
    test's own program and names a host other than this machine, installed here or not."""
    words = _words(args)
    name = _program_name(words[0]) if words else ""
    if name not in _SSH_OPTIONS or _is_a_stand_in(words, env):
        return ""
    far = [h for h in _ssh_hosts(name, words[1:]) if h not in _LOOPBACK]
    if not far:
        return ""
    return (f"a test started {name} towards {', '.join(far)}: no test may reach another machine. "
            f"Give the product a stand-in for the call (tests/test_suite_guards_v394.py says how).")


def _git_env(args, env):
    """The environment a git command gets. A GIT_SSH_COMMAND that names a stand-in, in the
    environment or as `-c core.sshCommand=`, is kept; in every other case it is the gate
    (_SSH_GATE). The environment as it came when nothing changes."""
    import shlex
    words = _words(args)
    if not words or _program_name(words[0]) != "git":
        return env
    base = dict(os.environ if env is None else env)

    def is_ours(cmd) -> bool:
        try:
            return _is_a_stand_in(shlex.split(str(cmd)), base)
        except ValueError:
            return False
    have = base.get("GIT_SSH_COMMAND") or ""
    if have and have != _SSH["gate"] and is_ours(have):
        return env
    given = [w.partition("=")[2] for flag, w in zip(words, words[1:])
             if flag == "-c" and w.lower().startswith("core.sshcommand=")]
    want = given[-1] if given and is_ours(given[-1]) else _SSH["gate"]
    if have == want:
        return env
    base["GIT_SSH_COMMAND"] = want
    return base


def _the_callers() -> str:
    """The last places of this repository on the way to a start, the nearest first."""
    import traceback
    root = os.path.normcase(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    here = [f"{os.path.relpath(f.filename, root)}:{f.lineno}" for f in traceback.extract_stack()
            if os.path.normcase(os.path.abspath(f.filename)).startswith(root + os.sep)
            and os.path.basename(f.filename) != "conftest.py"]
    return ", ".join(x.replace(os.sep, "/") for x in here[:-6:-1])


def _guard_ssh_starts(mp, base) -> None:
    """Every process the suite's own Python starts through subprocess (asyncio's too) goes past
    this: an ssh, scp or sftp towards another machine is not started (AssertionError, and the
    test fails even when the product swallows that), and git gets an ssh that refuses unless a
    test has set a stand-in for it. What a shell command line, a started script or another
    program starts itself is not seen here; git started that way has the refusing ssh when it
    was handed the environment of the run."""
    import subprocess
    import tempfile
    # base is <this worker's temp folder>/run-guards0/run
    _SSH["roots"] = sorted({os.path.normcase(os.path.realpath(str(p))) + os.sep
                            for p in (base.parent.parent, tempfile.gettempdir())})
    script = base / "ssh_gate.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(_SSH_GATE % {"roots": json.dumps(_SSH["roots"])}, encoding="utf-8")
    _SSH["gate"] = '"{}" "{}"'.format(sys.executable.replace("\\", "/"),
                                      str(script).replace("\\", "/"))
    mp.setenv("GIT_SSH_COMMAND", _SSH["gate"])
    mp.delenv("GIT_SSH", raising=False)
    real = subprocess.Popen.__init__

    def _ssh_popen_init(self, args, *a, **kw):
        why = _ssh_refusal(args, kw.get("env"))
        if why:
            _REFUSED.append(f"{why} [{os.environ.get('PYTEST_CURRENT_TEST') or 'outside a test'}; "
                            f"started at {_the_callers()}]")
            raise AssertionError(why)
        if len(a) < 10:                                  # (env is the 11th positional)
            kw["env"] = _git_env(args, kw.get("env"))
        real(self, args, *a, **kw)
    mp.setattr(subprocess.Popen, "__init__", _ssh_popen_init)


def _refusals_fail() -> None:
    if _REFUSED:
        why = "; ".join(dict.fromkeys(_REFUSED))
        del _REFUSED[:]
        pytest.fail(why)


@pytest.fixture(autouse=True)
def _no_ssh_towards_a_real_host():
    """v0.181.394: see _guard_ssh_starts (set for the whole run). A refusal the product
    swallowed fails the test at its end; one from between two tests fails the next one, and
    its text names where it was."""
    _refusals_fail()
    yield
    _refusals_fail()


@pytest.fixture(autouse=True)
def _no_real_kilo_or_opencode_config(tmp_path_factory, monkeypatch):
    """v0.181.383: the Owner agent writer edits the user's own Kilo and OpenCode config
    (~/.config/kilo, ~/.config/opencode). No test may read or change the real ones: unless a
    test points XDG_CONFIG_HOME somewhere itself, the writer looks in an empty folder."""
    from foundry_automation import owner_agent as OA
    real = OA.config_dir
    empty = tmp_path_factory.mktemp("no-agent-config")

    def guarded(kind, env=None, home=None):
        e = os.environ if env is None else env
        if home is None and str(e.get("XDG_CONFIG_HOME") or "").strip() in ("", (_REAL_XDG or "").strip()):
            return empty / kind
        return real(kind, env, home)
    monkeypatch.setattr(OA, "config_dir", guarded)


@pytest.fixture(autouse=True)
def _no_live_client_toml(monkeypatch):
    """v0.181.303: a coordinator with no FOUNDRY_OPENCODE_PORT reads this machine's
    client.toml for the OpenCode port (agent_backends.client_opencode_port). No test may
    depend on the real one: here there is none (0), unless a test patches it back."""
    from foundry_automation import agent_backends as AB
    monkeypatch.setattr(AB, "client_opencode_port", lambda path=None: 0)


@pytest.fixture(autouse=True)
def _no_slot_clean_up(monkeypatch):
    """v0.181.378: slot_cleanup is on by default, and a test that moves its clock a day on would
    clean up whatever slot its settings name. tests/coordinator/test_slot_clean_v378.py turns it
    on for its own make-believe slot."""
    from foundry_coordinator import full_copy, slot_clean
    monkeypatch.setattr(slot_clean, "_on", lambda P: False)
    monkeypatch.setattr(full_copy, "_days", lambda P: 0.0)          # v0.181.379: the weekly check too


@pytest.fixture(autouse=True)
def _no_live_services(monkeypatch):
    """No test may depend on which services happen to run on this machine. The
    coordinator's service probe (a sprint's `needs`) read the real global Kilo
    config and probed real ports and LAN hosts, so a track sprint needing Blender
    passed while Blender was open and waited forever once it was closed. Here
    the global Kilo config is empty, an unconfigured port check is "cannot
    tell" (never blocks) and an http check is unreachable. Tests that exercise
    the probe pass their own port_fn / http_fn / mcp (tests/coordinator/
    test_services.py); tests/client/conftest.py adds its own guards."""
    from foundry_automation import service_map as SM
    from foundry_coordinator import services as SV
    monkeypatch.setattr(SM, "global_kilo_paths", lambda: [])
    real = SV.make_probe

    def hermetic_probe(*a, **kw):
        kw.setdefault("port_fn", lambda host, port, *x, **y: None)
        kw.setdefault("http_fn", lambda url: "no live services in tests")
        return real(*a, **kw)
    monkeypatch.setattr(SV, "make_probe", hermetic_probe)
