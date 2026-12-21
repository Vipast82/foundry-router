"""B1 (v0.181.300): an installed (PyInstaller) Foundry Client is a manager only. Whenever the
release checkout (workspace.deploy) has a venv, the coordinator, the upgrade supervisor and the
kilo.jsonc generator run that checkout's code from it with cwd = the checkout, so Update now
really moves them; without one, Update now refuses with a clear message; heartbeats name the
checkout's version."""
import copy
import os
import sys

import pytest

from foundry_client import components as C
from foundry_client import config, relay, selfupdate as U
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")


def _layout(tmp_path, venv=True, version="0.181.300"):
    root = tmp_path / "Foundry"
    app = root / "app"
    (app / "foundry_client").mkdir(parents=True)
    (app / ".git").mkdir()
    (app / "foundry_router").mkdir()
    (app / "foundry_router" / "__init__.py").write_text(f'__version__ = "{version}"\n',
                                                         encoding="utf-8")
    py = ""
    if venv:
        rel = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
        p = root / "venv" / rel[0]
        p.mkdir(parents=True)
        (p / rel[1]).write_bytes(b"")
        py = str(p / rel[1])
    (root / "profiles").mkdir()
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"]["state_dir"] = str(root / "state")
    cfg["workspace"].update(deploy=str(app), profiles=str(root / "profiles"), game=str(root))
    return cfg, str(app), py


@pytest.fixture()
def frozen(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    exe = bundle / ("FoundryClient.exe" if os.name == "nt" else "FoundryClient")
    con = bundle / ("foundry-client.exe" if os.name == "nt" else "foundry-client")
    exe.write_bytes(b"")
    con.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return str(con)


def test_a_frozen_client_runs_the_coordinator_and_supervisor_from_the_deploy_venv(tmp_path, frozen):
    cfg, app, py = _layout(tmp_path)
    specs = C.build(cfg)
    co, sup = specs["coordinator"], specs["supervisor"]
    assert co.argv[:4] == [C.console_python(py), "-m", "foundry_client", "coordinator"]
    assert co.cwd == app
    assert sup.argv[:4] == [C.console_python(py), "-m", "foundry_client", "supervisor"]
    assert sup.argv[sup.argv.index("--python") + 1] == py
    assert sup.cwd == app
    # restarting the coordinator still goes through this client (the manager)
    assert frozen in sup.argv[sup.argv.index("--coordinator-cmd") + 1]
    assert C.reported_version(cfg, "0.181.299") == "0.181.300"


def test_workspace_venv_names_the_venv_outright(tmp_path, frozen):
    cfg, app, _ = _layout(tmp_path, venv=False)
    other = tmp_path / "elsewhere"
    rel = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    (other / rel[0]).mkdir(parents=True)
    (other / rel[0] / rel[1]).write_bytes(b"")
    cfg["workspace"]["venv"] = str(other)
    assert C.manager_python(cfg) == str(other / rel[0] / rel[1])
    assert C.build(cfg)["coordinator"].argv[0] == C.console_python(str(other / rel[0] / rel[1]))


def test_without_a_venv_the_frozen_client_runs_its_bundle_and_update_now_refuses(tmp_path, frozen):
    cfg, app, _ = _layout(tmp_path, venv=False)
    specs = C.build(cfg)
    assert specs["coordinator"].argv[:2] == [frozen, "coordinator"]
    assert "--python" not in specs["supervisor"].argv
    assert C.reported_version(cfg, "0.181.299") == "0.181.299"

    class Mgr:
        def __init__(self):
            self.cfg = cfg
            self.events = []

        def _event(self, n, t):
            self.events.append(t)

    class Ops:
        def frozen(self):
            return True
    res = U.Updater(Mgr(), ops=Ops()).start("v0.181.301")
    assert "installed build" in res["error"] and "venv" in res["error"] and app in res["error"]


def test_a_source_client_keeps_running_itself(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    cfg, app, py = _layout(tmp_path)
    co = C.build(cfg)["coordinator"]
    assert co.argv[:3] == [C.console_python(sys.executable), "-m", "foundry_client"]
    assert C.manager_python(cfg) == ""


def test_the_heartbeat_names_the_deploy_checkouts_version(tmp_path, frozen):
    cfg, app, py = _layout(tmp_path, version="0.181.305")

    class Mgr:
        def __init__(self):
            self.cfg = cfg

        def status(self):
            return {"overall": "ok", "components": [], "config_problems": [], "events": []}

        def mcp_status(self):
            return {}
    r = relay.Relay.__new__(relay.Relay)
    r.mgr, r.source_id, r.clock = Mgr(), "ws-1", lambda: 1.0
    p = r.beat_payload()
    assert p["client_version"] == "0.181.305" and p["source"]["version"] == "0.181.305"
    assert p["manager_version"] == relay.__version__


def test_apply_kilo_config_runs_the_deploy_checkouts_generator(tmp_path, frozen, monkeypatch):
    cfg, app, py = _layout(tmp_path)
    assert C.stack_argv(cfg) == [C.console_python(py), "-m", "foundry_client"]
    src = open(os.path.join(os.path.dirname(C.__file__), "manager.py"), encoding="utf-8").read()
    assert "*stack_argv(cfg), \"coordinator\"" in src


# ---------------------------------------------------------------------------- review fixes (v0.181.300)

def test_frozen_linux_children_get_the_original_library_path(tmp_path, frozen, monkeypatch):
    """PyInstaller puts the bundle first on LD_LIBRARY_PATH (the original in
    LD_LIBRARY_PATH_ORIG): the venv's python, Kilo and OpenCode get the original back."""
    env = {"LD_LIBRARY_PATH": "/opt/bundle:/usr/lib/x", "LD_LIBRARY_PATH_ORIG": "/usr/lib/x"}
    assert C.library_env(env, True, "linux") == {"LD_LIBRARY_PATH": "/usr/lib/x"}
    assert C.library_env({"LD_LIBRARY_PATH": "/opt/bundle"}, True, "linux") == {}
    e = {"LD_LIBRARY_PATH": "/opt/bundle"}
    assert C.restore_library_path(e, True, "linux") and "LD_LIBRARY_PATH" not in e
    assert C.library_env(env, False, "linux") == {} and C.library_env(env, True, "windows") == {}
    cfg, app, py = _layout(tmp_path)
    monkeypatch.setattr(C._plat, "is_windows", lambda *a: False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/bundle:/usr/lib/x")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/x")
    specs = C.build(cfg)
    for n in ("coordinator", "supervisor", "kilo"):
        assert specs[n].env.get("LD_LIBRARY_PATH") == "/usr/lib/x", n
    src = open(os.path.join(os.path.dirname(C.__file__), "__main__.py"), encoding="utf-8").read()
    assert 'os.environ.get("LD_LIBRARY_PATH_ORIG")' in src


def test_the_router_keeps_the_managers_own_version_from_the_heartbeat(app):
    """relay.beat_payload sends manager_version (the installed client's own version beside the
    release checkout's); the router's heartbeat whitelist keeps it for Fleet."""
    app.state.services.control.heartbeat(
        {"source": {"id": "client:ws", "kind": "client", "version": "0.181.300"},
         "contract": "foundry.cc.v1", "client_version": "0.181.300",
         "manager_version": "0.181.299", "components": []}, {"client_id": "victor"})
    src = [s for s in app.state.services.control.sources() if s["source_id"] == "client:ws"][0]
    assert src["detail"]["manager_version"] == "0.181.299"
    rsrc = open(relay.__file__, encoding="utf-8").read()
    assert '"manager_version": __version__' in rsrc


def _update_env():
    sys.path.insert(0, os.path.dirname(__file__))
    import test_selfupdate_v257 as T
    return T


class _PipOps:
    def __init__(self, base, err=""):
        self.base, self.err, self.pip = base, err, []

    def __getattr__(self, name):
        return getattr(self.base, name)

    def venv_python(self):
        return "/venv/bin/python"

    def pip_install(self, py, deploy):
        self.pip.append((py, deploy))
        return self.err if len(self.pip) == 1 else ""


def test_update_now_installs_changed_requirements_into_the_venv(tmp_path, monkeypatch):
    T = _update_env()
    origin, deploy = _repos(T, tmp_path)
    cfg = _update_cfg(T, tmp_path, monkeypatch, deploy)
    T.release(origin, "0.1.2", {"pyproject.toml": "[project]\ndependencies = ['x']\n"})
    ops = _PipOps(T.FakeOps(cfg, deploy))
    up, _ = T.updater(cfg, ops)
    job = T.run(up)
    assert job["phase"] == "verifying_client", job
    assert ops.pip == [("/venv/bin/python", str(deploy))]
    assert "requirements installed in the venv" in " | ".join(x["text"] for x in job["log"])


def test_a_release_with_the_same_requirements_runs_no_pip(tmp_path, monkeypatch):
    T = _update_env()
    origin, deploy = _repos(T, tmp_path)
    cfg = _update_cfg(T, tmp_path, monkeypatch, deploy)
    T.release(origin, "0.1.2", {"app.py": "two\n"})
    ops = _PipOps(T.FakeOps(cfg, deploy))
    up, _ = T.updater(cfg, ops)
    assert T.run(up)["phase"] == "verifying_client"
    assert ops.pip == []


def test_a_failed_pip_install_rolls_back_with_the_old_requirements(tmp_path, monkeypatch):
    T = _update_env()
    origin, deploy = _repos(T, tmp_path)
    cfg = _update_cfg(T, tmp_path, monkeypatch, deploy)
    prior = T.g(deploy, "rev-parse", "HEAD")
    T.release(origin, "0.1.2", {"requirements.txt": "x==1\n"})
    ops = _PipOps(T.FakeOps(cfg, deploy), err="No matching distribution for x==1")
    up, _ = T.updater(cfg, ops)
    job = T.run(up)
    assert job["status"] == "rolled_back" and "pip install" in job["error"]
    assert T.g(deploy, "rev-parse", "HEAD") == prior
    assert len(ops.pip) == 2                                 # the release's, then the old one's
    assert "old release's requirements installed again" in job["log"][-1]["text"]


def _repos(T, tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    T.g(origin, "init", "-q", "-b", "main")
    T.commit(origin, {"app.py": "one\n", "kept.py": "a\n", "pyproject.toml": "[project]\n",
                      "requirements.txt": "\n"}, "base")
    T.release(origin, "0.1.0")
    T.release(origin, "0.1.1")
    deploy = tmp_path / "deploy"
    import subprocess
    subprocess.run(["git", "clone", "-q", str(origin), str(deploy)], check=True)
    T.g(deploy, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", "v0.1.1")
    return origin, deploy


def _update_cfg(T, tmp_path, monkeypatch, deploy):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from foundry_client import secrets
    monkeypatch.setattr(secrets, "_kr", lambda: None, raising=False)
    cfg = copy.deepcopy(config.DEFAULTS)
    state = tmp_path / "state"
    state.mkdir()
    cfg["client"]["state_dir"] = str(state)
    cfg["workspace"]["deploy"] = str(deploy)
    s = T.Store(str(state / "coordinator.sqlite"))
    s.register_project("au", "AU", "p", "h", "1", str(tmp_path))
    s.conn.close()
    return cfg
