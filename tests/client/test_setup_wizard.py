"""The Setup wizard and the Components tab (v0.181.300): the workstation's GUI installer in the
Foundry Client page. Routes through TestClient with a fake machine (tests/test_provision.py's
FakeRunner), a fake router connection and a fake elevation: nothing is installed, cloned or
elevated for real. Enrol -> components -> apply (progress events) -> doctor."""
import copy
import json
import sys

import pytest
from fastapi.testclient import TestClient

from foundry_client import api, config, secrets, setup_api as SA, workstation
from foundry_client import doctor as D
from foundry_client.manager import Manager
from foundry_client.provision.runner import Result
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from test_provision import FakeRunner, recorded  # noqa: E402

TOKEN = "t" * 40


class FakeProc:
    def __init__(self, argv, **kw):
        self.pid, self.argv, self.code = 4242, argv, None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, t=None):
        return self.code

    def kill(self):
        self.code = -9


class FakeResp:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def read(self):
        return json.dumps(self.body).encode()


class FakeConn:
    def __init__(self, answer, sent):
        self.answer, self.sent = answer, sent

    def request(self, method, path, body, headers):
        self.sent.append((method, path, json.loads(body)))

    def getresponse(self):
        return FakeResp(*self.answer)

    def close(self):
        pass


ENROL = {"kind": "workstation", "machine": "ws-2", "project": "animaluprising",
         "router_version": "0.181.300", "coding_clients": ["opencode"], "client_kind": "opencode",
         "keys": {"FOUNDRY_COORDINATOR_KEY": "k-coord-secret", "FOUNDRY_CLIENT_KEY": "k-client",
                  "FOUNDRY_KEY_KILO": "k-kilo", "FOUNDRY_KEY_OPENCODE": "k-oc", "FOUNDRY_KEY": "k"},
         "game": {"clone_url": "https://example.invalid/au.git", "branch": "main"}}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "cfg" / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # the file store in tmp_path (never the real OS keyring): set below through client.toml
    monkeypatch.setattr(secrets, "_os_keyring", lambda: None)
    # v0.181.312: the spec check reads a well-sized machine, never this PC's own hardware
    from foundry_client import specs as SPECS
    monkeypatch.setattr(SPECS, "measure", lambda root, router: {
        "cores": 16, "ram_gb": 64.0, "disk_free_gb": 900.0, "disk_path": root,
        "gpus": [{"name": "NVIDIA RTX 4070", "vram_gb": 12.0}],
        "os": {"name": "Windows 11", "supported": True, "text": ""}, "router": "",
        "rtt_ms": None, "link_mbps": 2500})
    monkeypatch.setattr(D, "platform_checks", lambda: {"ok": True, "facts": {"os": "Test"},
                                                       "checks": [{"id": "git", "label": "git", "status": "ok", "detail": "found"}]})
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"]["state_dir"] = str(tmp_path / "state")
    cfg["client"]["secret_store"] = "file"
    cfg["client"]["secrets_file"] = str(tmp_path / "secrets.json")
    for n in ("kilo", "opencode", "coordinator", "supervisor", "rojo"):
        if n in cfg["components"]:
            cfg["components"][n]["enabled"] = False
    config.save(cfg, tmp_path / "cfg" / "client.toml")      # the file store, not a keyring
    secrets.configure(cfg)
    mgr = Manager(cfg, popen=lambda argv, **kw: FakeProc(argv))
    machine = FakeRunner("windows")
    machine.program("git", "git version 2.56.1")
    machine.program("py", "Python 3.12.10")
    sent, answer, lifted = [], [200, dict(ENROL)], []

    def connect(router, fp):
        if router.startswith("https://") and not fp:         # as the client's own connection
            raise workstation.NotTrusted("self-signed certificate")
        return FakeConn(answer, sent)

    def elevate(ids, action, emit):
        lifted.append((list(ids), action))
        for i in ids:
            emit({"type": "step", "component": i, "label": i, "action": action, "state": "ok",
                  "detail": "installed (elevated helper)", "elevated": True})
        return {i: "ok" for i in ids}
    svc = SA.SetupService(mgr, cfg_path=tmp_path / "cfg" / "client.toml",
                          runner_factory=lambda: machine, connect=connect,
                          peer_fingerprint=lambda router: "AB:CD:EF", elevate=elevate,
                          background=False)
    client = TestClient(api.create_app(mgr, TOKEN, cfg_path=tmp_path / "cfg" / "client.toml",
                                       setup=svc), base_url="http://127.0.0.1")
    client.headers["X-Client-Token"] = TOKEN
    return {"c": client, "svc": svc, "mgr": mgr, "machine": machine, "sent": sent,
            "answer": answer, "lifted": lifted, "tmp": tmp_path}


def test_the_setup_routes_need_the_client_token(env):
    c = TestClient(api.create_app(env["mgr"], TOKEN, setup=env["svc"]), base_url="http://127.0.0.1")
    for path in ("/api/setup", "/api/provision/components", "/api/provision/job"):
        assert c.get(path).status_code == 401
    assert c.post("/api/setup/enrol", json={}).status_code == 401


def test_a_new_pc_opens_the_wizard_and_enrols_with_a_one_time_code(env):
    c = env["c"]
    st = c.get("/api/setup").json()
    assert st["show_wizard"] and not st["enrolled"] and st["root"] == "C:/Foundry"
    r = c.post("/api/setup/enrol", json={"router": "192.168.0.10:11435", "code": "FNDR-AAAA-BBBB",
                                          "root": str(env["tmp"] / "Foundry")})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["project"] == "animaluprising" and d["coding_clients"] == ["opencode"]
    # B7: the project's coding client is preselected, the other not
    assert "opencode" in d["preselected"] and "kilo" not in d["preselected"]
    method, path, body = env["sent"][0]
    assert (method, path, body["code"]) == ("POST", "/v1/foundry/enroll", "FNDR-AAAA-BBBB")
    # the keys went to the secret store; the copy the wizard keeps has none
    assert secrets.get("FOUNDRY_COORDINATOR_KEY") == "k-coord-secret"
    kept = (env["tmp"] / "cfg" / "setup" / "enrolment.json").read_text(encoding="utf-8")
    assert "k-coord-secret" not in kept and "FNDR-AAAA" not in kept
    st = c.get("/api/setup").json()
    assert st["enrolled"] and not st["show_wizard"]
    assert "k-coord" not in json.dumps(st)
    # nothing of the stack starts before the release, the venv and the game are there
    cfg = config.load(env["tmp"] / "cfg" / "client.toml")
    assert not cfg["components"]["coordinator"]["enabled"]
    assert not cfg["components"]["opencode"]["enabled"]


def test_an_https_router_asks_to_confirm_its_certificate_first(env):
    c = env["c"]
    r = c.post("/api/setup/enrol", json={"router": "https://10.0.0.1:11436", "code": "X"})
    assert r.status_code == 409 and r.json()["fingerprint_needed"] == "AB:CD:EF"
    assert env["sent"] == []                              # the code was not sent
    r = c.post("/api/setup/enrol", json={"router": "https://10.0.0.1:11436", "code": "X",
                                          "fingerprint": "AB:CD:EF", "root": str(env["tmp"] / "F")})
    assert r.status_code == 200 and env["sent"]


def test_a_refused_code_says_so(env):
    env["answer"][:] = [400, {"error": {"message": "code expired"}}]
    r = env["c"].post("/api/setup/enrol", json={"router": "http://r:1", "code": "X"})
    assert r.status_code == 400 and "code expired" in r.json()["error"]
    assert r.json()["error"].endswith("New code on Access -> Machines)")


def test_components_lists_what_is_installed_with_the_admin_steps_marked(env):
    d = env["c"].get("/api/provision/components?fresh=true").json()
    rows = {r["id"]: r for r in d["components"]}
    assert rows["git"]["state"] == "ok" and rows["node"]["state"] == "missing"
    assert rows["node"]["admin"] and not rows["kilo"]["admin"]
    assert rows["roblox-studio"]["kind"] == "detect_only" and rows["roblox-studio"]["link"]
    assert not rows["roblox-studio"]["removable"]
    p = env["c"].post("/api/provision/plan", json={"components": ["kilo"], "action": "install"}).json()
    assert [s["component"] for s in p["steps"]] == ["node", "kilo"] and p["elevation"]
    assert env["c"].post("/api/provision/plan", json={"components": ["nope"]}).status_code == 400


def test_components_install_runs_a_job_with_progress_events(env):
    m = env["machine"]
    m.program("node", "v22.21.0")
    m.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    from foundry_client.provision.manifest import load_manifest
    integ = load_manifest().get("kilo").recipe("windows")["integrity"]
    m.npm_integrity["@kilocode/cli@7.8.40"] = integ
    m.on_run.append(("@kilocode/cli@7.8.40", lambda argv: m.program(
        "kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd") if "install" in argv else None))
    r = env["c"].post("/api/provision/apply", json={"components": ["kilo"], "action": "install"})
    assert r.status_code == 200, r.text
    j = env["c"].get("/api/provision/job").json()
    assert j["job"]["state"] == "done" and j["job"]["kind"] == "components"
    states = [(e.get("component"), e.get("state")) for e in j["events"]]
    assert ("kilo", "running") in states and ("kilo", "ok") in states
    nxt = env["c"].get(f"/api/provision/job?offset={j['next']}").json()
    assert nxt["events"] == []
    assert env["c"].post("/api/provision/apply", json={"components": ["kilo"],
                                                       "action": "explode"}).status_code == 400


@pytest.mark.parametrize("recent,full", [(False, False), (True, False), (True, True)])
def test_the_whole_setup_enrol_apply_doctor(env, recent, full):
    c, m = env["c"], env["machine"]
    if recent:                                              # v0.181.379: another machine has the whole history
        env["answer"][:] = [200, {**ENROL, "game": {**ENROL["game"], "recent_only": True}}]
    root = env["tmp"] / "Foundry"
    assert c.post("/api/setup/enrol", json={"router": "http://r:11435", "code": "C1",
                                            "root": str(root)}).status_code == 200
    assert c.get("/api/setup").json()["enrolment"]["recent_only"] is recent       # the page then offers the tick
    lift = env["svc"].elevate

    def elevate(ids, action, emit):                     # the helper installs Node (and npm)
        m.program("node", "v22.21.0")
        m.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
        return lift(ids, action, emit)
    env["svc"].elevate = elevate
    from foundry_client.provision.manifest import load_manifest
    m.npm_integrity["@opencode/cli@2.5.1"] = load_manifest().get("opencode").recipe("windows")["integrity"]
    m.on_run.append(("@opencode/cli@2.5.1", lambda argv: m.program(
        "opencode", "2.5.1", "C:/Users/u/AppData/Roaming/npm/opencode.cmd") if "install" in argv else None))

    def clone(argv):
        dest = argv[-1]
        (__import__("pathlib").Path(dest) / ".git").mkdir(parents=True, exist_ok=True)
        if "--branch" in argv and argv[argv.index("--branch") + 1] == "v0.181.300":
            p = __import__("pathlib").Path(dest)
            (p / "foundry_coordinator" / "projects" / "_template").mkdir(parents=True)
            (p / "foundry_coordinator" / "projects" / "_template" / "project.example.toml").write_text(
                'schema_version = 1\nid = "x"\n', encoding="utf-8")
        return Result(0, "")
    m.on_run.append((" clone ", clone))
    r = c.post("/api/setup/apply", json={"components": ["git", "python", "node", "opencode"],
                                         "autostart": False, **({"full_copy": True} if full else {})})
    assert r.status_code == 200, r.text
    j = c.get("/api/provision/job").json()
    names = [e.get("component") for e in j["events"] if e.get("type") == "step"]
    for step in ("node", "opencode", "foundry:app", "foundry:venv", "foundry:game",
                 "foundry:profile"):
        assert step in names, (step, j["events"])
    # node is machine-wide: through the (fake) elevated helper, once
    assert env["lifted"] == [(["node"], "install")]
    clones = [cmd for cmd in m.calls if "clone" in cmd]
    assert any("v0.181.300" in cmd and "https://github.com/Vipast82/foundry-router.git" in cmd
               for cmd in clones)
    [game] = [cmd for cmd in clones if "https://example.invalid/au.git" in cmd]
    assert ("--filter=blob:none" in game) is (recent and not full)
    venv = [cmd for cmd in m.calls if "venv" in cmd]
    assert venv and venv[0][1:4] == ["-3.12", "-m", "venv"]
    assert j["doctor"] and "platform" in j["doctor"]
    assert j["job"]["state"] == "done", (j["job"], [e for e in j["events"] if e.get("state") in ("failed", "warning")])
    # setup/doctor answers on its own too
    d = c.get("/api/setup/doctor").json()
    assert d["platform"]["ok"] and isinstance(d["attention"], list)


def test_setup_needs_an_enrolment_and_one_job_at_a_time(env):
    r = env["c"].post("/api/setup/apply", json={"components": ["git"]})
    assert r.status_code == 409 and "enrol first" in r.json()["error"]
    assert env["c"].post("/api/provision/job/cancel").status_code == 409


def test_a_job_interrupted_by_a_client_restart_says_so(env):
    d = env["tmp"] / "cfg" / "setup"
    d.mkdir(parents=True)
    (d / "setup-job.json").write_text(json.dumps({"id": "x", "kind": "setup", "state": "running",
                                                  "events": [{"type": "step"}]}), encoding="utf-8")
    j = env["c"].get("/api/provision/job").json()
    assert j["job"]["state"] == "interrupted"


def test_run_setup_opens_the_wizard(monkeypatch):
    from foundry_client import __main__ as main
    src = open(main.__file__, encoding="utf-8").read()
    assert 'url += "&v=setup"' in src and 'r.add_argument("--setup"' in src
    html = open(api.__file__.replace("api.py", "static/client.html"), encoding="utf-8").read()
    assert 'data-v="setup"' in html and 'data-v="components"' in html
    assert 'api("setup/enrol", "POST"' in html and 'api("provision/apply", "POST"' in html


# ---------------------------------------------------------------------------- review fixes (v0.181.300)

@pytest.mark.parametrize("game", [{"clone_url": "x", "repo_key": "-----BEGIN KEY"}, None])
def test_the_enrolment_copy_keeps_no_secret(env, game):
    """The Studio slot's one-time code, its expiry and the game's deploy key never reach
    setup/enrolment.json; only the slot's name stays. "game": null does not break it."""
    env["answer"][:] = [200, {**ENROL, "game": game,
                              "studio": {"slot": "slot-4", "code": "FNDR-SLOT-CODE",
                                         "code_expires": "2026-12-12T10:00:00Z"}}]
    r = env["c"].post("/api/setup/enrol", json={"router": "http://r:11435", "code": "C1",
                                                 "root": str(env["tmp"] / "Foundry")})
    assert r.status_code == 200, r.text
    assert r.json()["studio_slot"] == "slot-4"
    kept = json.loads((env["tmp"] / "cfg" / "setup" / "enrolment.json").read_text(encoding="utf-8"))
    assert kept["studio"] == {"slot": "slot-4"} and kept["keys"] == {}
    assert "repo_key" not in kept["game"]
    raw = json.dumps(kept)
    assert "FNDR-SLOT-CODE" not in raw and "BEGIN KEY" not in raw and "k-coord" not in raw
    assert SA._strip_secrets({"studio": None, "game": None}) == {"studio": {}, "game": {}, "keys": {}}


def test_the_progress_cursor_survives_the_event_trim(env, monkeypatch):
    monkeypatch.setattr(SA, "MAX_EVENTS", 5)
    job = SA.Job("components", "install", ["kilo"], env["tmp"] / "job.json")
    env["svc"].job = job
    for i in range(3):
        job.emit({"type": "step", "n": i})
    first = env["svc"].job_view(0)
    assert [e["n"] for e in first["events"]] == [0, 1, 2] and first["next"] == 3
    for i in range(3, 12):
        job.emit({"type": "step", "n": i})
    v = env["svc"].job_view(first["next"])
    assert v["trimmed"] == 7 and v["next"] == 12
    assert [e["n"] for e in v["events"]] == [7, 8, 9, 10, 11]   # from the oldest kept
    job.emit({"type": "step", "n": 12})
    v2 = env["svc"].job_view(v["next"])
    assert [e["n"] for e in v2["events"]] == [12] and v2["next"] == 13
    assert env["svc"].job_view(v2["next"])["events"] == []
    assert SA._job_brief(job.d)["events"] == 13


def test_remove_is_offered_only_for_what_foundry_installed(env):
    m = env["machine"]
    m.program("node", "v22.21.0")
    m.program("npm", "", "C:/Program Files/nodejs/npm.cmd")
    m.program("kilo", "7.8.40", "C:/Users/u/AppData/Roaming/npm/kilo.cmd")
    recorded(m, "kilo")
    rows = {r["id"]: r for r in env["c"].get("/api/provision/components?fresh=true").json()["components"]}
    assert rows["kilo"]["removable"] and rows["kilo"]["installed_by_foundry"]
    assert not rows["node"]["removable"] and rows["node"]["remove_forceable"]
    assert "not installed by Foundry" in rows["node"]["remove_note"]
    assert not rows["git"]["removable"] and not rows["git"]["remove_forceable"]   # never
    p = env["c"].post("/api/provision/plan", json={"components": ["node"], "action": "uninstall"}).json()
    assert p["steps"][0]["action"] == "keep"
    p = env["c"].post("/api/provision/plan", json={"components": ["node"], "action": "uninstall",
                                                   "force": ["node"]}).json()
    assert p["steps"][0]["action"] == "uninstall"
    html = open(api.__file__.replace("api.py", "static/client.html"), encoding="utf-8").read()
    assert "Remove anyway" in html and "force: force ? [cid] : []" in html


def test_the_clones_end_their_options_before_the_url():
    src = open(SA.__file__, encoding="utf-8").read()
    assert '"clone", "-q", "--branch", tag,\n                         "--", repo' in src
    assert '"--", clone, game]' in src
