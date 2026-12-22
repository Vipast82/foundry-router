"""v0.181.295 "every setting in the GUI", Foundry Client side: the settings page
(foundry_client/static/client.html, FIELDS) against client.toml's defaults
(foundry_client.config.DEFAULTS), in both directions, and the relay switch fix.

- every default has a control on the page, or an entry in EXEMPT with its reason;
- every control writes a key that exists in DEFAULTS and that client code reads (the page
  wrote `client.relay`, which nothing obeyed, while the relay's switch,
  `client.relay_enabled`, had no control: this check catches that);
- a control's type matches its default, and a save of every control through
  PUT /api/settings stores every value (with bad values refused by name);
- relay: unticking stops the running relay, an old client.toml with `client.relay` keeps
  the meaning it had, and `foundry-client run` starts the relay once, with no
  AttributeError from the removed `relay.start` call.
"""
import copy
import os
import fnmatch
import re
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest
import tomli_w
from fastapi.testclient import TestClient

from foundry_client import api, config, relay, secrets
from foundry_client.manager import Manager

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "foundry_client" / "static" / "client.html"
PKG = ROOT / "foundry_client"

# leaves with no control on purpose; keep this short, every entry needs its reason
EXEMPT = {
    "client.update_repo": "the release source the self-update installs from; a page that "
                          "can change it can point updates at any repository",
    "components.*.secrets": "which keyring secrets go into a component's environment: a code "
                            "contract (the secret values are set on the Secrets tab)",
    "components.*.after": "start order between components: a code contract, not a preference",
}

_TYPE_OF_CONTROL = {"bool": (bool,), "number": (int, float), "text": (str,), "select": (str,),
                    "list": (list,), "intlist": (list,), "json": (dict,)}


def _flat(d, prefix=""):
    """Dotted leaves; a user-keyed table (env, workspace.projects, any empty {}) is one leaf."""
    out = {}
    for k, v in d.items():
        p = f"{prefix}{k}"
        if isinstance(v, dict) and v and p != "workspace.projects" and not p.endswith(".env"):
            out.update(_flat(v, p + "."))
        else:
            out[p] = v
    return out


def _controls():
    """[(path, label, type)] of the page's FIELDS array."""
    s = PAGE.read_text(encoding="utf-8")
    block = s[s.index("const FIELDS = ["):s.index("];\nconst get")]
    rx = re.compile(r'\["([a-z][a-z0-9_\-]*(?:\.[a-z0-9_\-]+)+)", "((?:[^"\\]|\\.)*)", "(\w+)"')
    return rx.findall(block)


def _exempt(path):
    return next((pat for pat in EXEMPT if fnmatch.fnmatchcase(path, pat)), None)


DEFAULT_LEAVES = _flat(config.DEFAULTS)


def _reader_source():
    """Every client module except config.py (DEFAULTS and validate() only name the keys)."""
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(PKG.glob("*.py"))
                     if p.name != "config.py")


# ------------------------------------------------------------------ parity, both ways

def test_every_client_setting_has_a_control_or_a_reason():
    paths = {p for p, _, _ in _controls()}
    missing = sorted(p for p in DEFAULT_LEAVES if p not in paths and not _exempt(p))
    assert not missing, "client.toml settings with no control on the settings page: " + \
        ", ".join(missing)


def test_every_control_writes_a_key_the_client_reads():
    src = _reader_source()
    controls = _controls()
    unknown = sorted(p for p, _, _ in controls if p not in DEFAULT_LEAVES)
    assert not unknown, "controls writing a key that is not a client setting: " + ", ".join(unknown)
    assert len(controls) > 100                       # the parse found the whole array
    unread = sorted(p for p, _, _ in controls
                    if f'"{p.rsplit(".", 1)[1]}"' not in src and f"'{p.rsplit('.', 1)[1]}'" not in src)
    assert not unread, "controls writing a key no client code reads: " + ", ".join(unread)
    dup = sorted({p for p, _, _ in controls if [c[0] for c in controls].count(p) > 1})
    assert not dup, "a setting with two controls: " + ", ".join(dup)


def test_the_old_relay_key_would_have_failed_the_reverse_check():
    """The check above, on the control the page had before v0.181.295."""
    assert "client.relay" not in DEFAULT_LEAVES
    assert "client.relay_enabled" in {p for p, _, _ in _controls()}
    assert '"client.relay"' not in PAGE.read_text(encoding="utf-8")


def test_the_exemptions_are_still_needed():
    paths = {p for p, _, _ in _controls()}
    for pat, why in EXEMPT.items():
        hits = [p for p in DEFAULT_LEAVES if fnmatch.fnmatchcase(p, pat)]
        assert hits, f"exempt {pat} matches no setting any more; take it off the list"
        assert not [p for p in hits if p in paths], f"{pat} has a control now; unexempt it"
        assert len(why) > 20


def test_each_control_type_matches_its_default_and_labels_are_plain():
    bad = []
    for p, label, t in _controls():
        d = DEFAULT_LEAVES[p]
        if t not in _TYPE_OF_CONTROL or not isinstance(d, _TYPE_OF_CONTROL[t]) or \
                (t == "number" and isinstance(d, bool)):
            bad.append(f"{p}: control {t}, default {d!r}")
        if len(label) < 4 or label.lower() == p.lower():
            bad.append(f"{p}: label {label!r}")
    assert not bad, bad
    s = PAGE.read_text(encoding="utf-8")
    # the default is shown beside every control (GET /api/settings "defaults")
    assert "defaultText(get(defs, p), t)" in s and "(default: ${esc(dt)})" in s


# ------------------------------------------------------------------ the save route

@pytest.fixture()
def capi(tmp_path, monkeypatch):
    from tests.client.test_client import FakeProc
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)               # never the real keyring
    monkeypatch.setattr(secrets, "_mode", dict(secrets._mode))      # a save reconfigures it
    monkeypatch.setattr(relay.secrets, "get", lambda n: None)       # no router key: no relay
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    c["components"]["kilo"]["path"] = sys.executable
    c["components"]["supervisor"]["enabled"] = False
    m = Manager(c, popen=lambda argv, **kw: FakeProc(argv))
    tc = TestClient(api.create_app(m, "t" * 40, cfg_path=tmp_path / "client.toml"),
                    base_url="http://127.0.0.1")
    return tc, {"X-Client-Token": "t" * 40}, m, tmp_path


# a valid value other than the default, for the controls the generic rule cannot pick
_OTHER = {"client.router_https": "https://r.lan:11436",     # v0.181.361: checked, only together
          "client.router_fingerprint": ":".join(["AB"] * 32),
          "client.backend_url": "http://127.0.0.1:1", "client.router_key": "OTHER_KEY",
          "client.secret_store": "file", "lane.listen": "0.0.0.0",
          "components.kilo.hostname": "::1", "components.opencode.hostname": "::1",
          "studio.title_match": "[TEST]", "workspace.projects": {"p2": {"game": "g",
                                                                        "kilo_config": ""}}}


def _other(path, default, t):
    if path in _OTHER:
        return _OTHER[path]
    if path == "studio.mcp_relay_reader":       # v0.181.345: an account SID (this one's, so
        from foundry_client import mcp_relay    # the relay file can be locked for it)
        return (mcp_relay._own_sid() if os.name == "nt" else "") or "S-1-5-21-1-2-3-1001"
    if t == "bool":
        return not default
    if t == "number":
        return default + 1
    if t == "list":
        return ["--x"]
    if t == "intlist":
        return [123]
    if t == "json":
        return {"X_EXTRA": "1"}
    return "x"


def _put(d, path, v):
    ks = path.split(".")
    for k in ks[:-1]:
        d = d.setdefault(k, {})
    d[ks[-1]] = v


def test_a_save_of_every_control_stores_every_value(capi):
    """What the page's Save sends (every control), each with a value other than its
    default: all of it is stored and read back (no control is dropped on the way)."""
    tc, h, m, tmp = capi
    body, sent = {}, {}
    for p, _, t in _controls():
        v = _other(p, DEFAULT_LEAVES[p], t)
        _put(body, p, v)
        sent[p] = v
    rev = tc.get("/api/settings", headers=h).json()["rev"]
    r = tc.put("/api/settings", headers=h, json={"settings": body, "rev": rev})
    assert r.status_code == 200, r.json()
    got = _flat(tc.get("/api/settings", headers=h).json()["settings"])
    with open(tmp / "client.toml", "rb") as f:
        on_disk = _flat(tomllib.load(f))
    wrong = [p for p, v in sent.items() if got.get(p) != v or on_disk.get(p) != v]
    assert not wrong, wrong


def test_the_settings_answer_carries_the_defaults(capi):
    tc, h, _, _ = capi
    d = tc.get("/api/settings", headers=h).json()
    assert d["defaults"] == config.DEFAULTS


@pytest.mark.parametrize("path,value,words", [
    ("client.open_settings_on_start", "yes", "client.open_settings_on_start must be true or false"),
    ("components.kilo.port", None, "components.kilo.port must be a whole number"),
    ("components.kilo.port", 4096.5, "components.kilo.port must be a whole number"),
    ("components.kilo.port", 0, "components.kilo.port must be a port number (1-65535)"),
    ("components.rojo.port", 70000, "components.rojo.port must be a port number (1-65535)"),
    ("components.coordinator.poll_seconds", 0, "poll_seconds must be a whole number, 1 or more"),
    ("components.kilo.safe_restart", 1, "components.kilo.safe_restart must be true or false"),
    ("components.blender.cwd", 5, "components.blender.cwd must be text"),
    ("components.kilo.env", "{not json", "components.kilo.env must be a table"),
    ("workspace.projects", "[1]", "workspace.projects must be a table"),
    ("client.router_key", "has space", "client.router_key must be a keyring entry name"),
    ("client.state_dir", "  ", "client.state_dir must not be empty"),
    ("client.router_https", "http://r.lan:11435", "client.router_https must be https://"),
    ("client.router_https", "https://r.lan:11436", "go together: set both, or neither"),
    ("client.router_fingerprint", "ab:cd", "client.router_fingerprint must be the certificate's"),
    ("client.secret_store", "vault", "client.secret_store must be auto, keyring or file"),
    ("studio.place_id", "abc", "studio.place_id must be a whole number"),
    ("studio.never_place_ids", ["live"], "studio.never_place_ids must be a list of place ids"),
    ("studio.max_per_hour", -1, "studio.max_per_hour must be a whole number, 0 or more"),
    ("resources.low_ram_gb", "two", "resources.low_ram_gb must be a number"),
    ("components.kilo.hostname", "1.2.3.4", "components.kilo.hostname must be one of"),
])
def test_a_bad_value_is_refused_by_name_and_nothing_is_saved(capi, path, value, words):
    tc, h, m, tmp = capi
    before = copy.deepcopy(m.cfg)
    body = {}
    _put(body, path, value)
    r = tc.put("/api/settings", headers=h, json={"settings": body})
    assert r.status_code == 400 and words in r.json()["error"], r.json()
    assert m.cfg == before and not (tmp / "client.toml").exists()


def test_a_fractional_resource_limit_is_still_accepted(capi):
    tc, h, m, _ = capi
    r = tc.put("/api/settings", headers=h, json={"settings": {"resources": {
        "low_ram_gb": 1.5, "limits": {"pytest": {"gb": 3.5}}}}})
    assert r.status_code == 200 and m.cfg["resources"]["limits"]["pytest"]["gb"] == 3.5


def test_an_env_name_taken_out_on_the_page_is_really_gone(capi):
    """env and workspace.projects are tables the user keys: a save replaces them whole
    (a plain merge kept every old name)."""
    tc, h, m, _ = capi
    assert m.cfg["components"]["kilo"]["env"] == {"KILO_DISABLE_EXTERNAL_SKILLS": "true"}
    r = tc.put("/api/settings", headers=h, json={"settings": {
        "components": {"kilo": {"env": {"OTHER": "1"}}},
        "workspace": {"projects": {"b": {"game": "g"}}}}})
    assert r.status_code == 200
    assert m.cfg["components"]["kilo"]["env"] == {"OTHER": "1"}
    r = tc.put("/api/settings", headers=h, json={"settings": {"workspace": {"projects": {}}}})
    assert r.status_code == 200 and m.cfg["workspace"]["projects"] == {}
    # a partial save that does not name env leaves it alone
    tc.put("/api/settings", headers=h, json={"settings": {"components": {"kilo": {"port": 4100}}}})
    assert m.cfg["components"]["kilo"]["env"] == {"OTHER": "1"}


def test_the_hostname_default_is_the_address_the_client_always_used():
    from foundry_client import components as C
    assert config.DEFAULTS["components"]["kilo"]["hostname"] == "127.0.0.1"
    assert config.DEFAULTS["components"]["opencode"]["hostname"] == "127.0.0.1"
    src = Path(C.__file__).read_text(encoding="utf-8")
    assert src.count('get("hostname") or "127.0.0.1"') == 2


# ------------------------------------------------------------------ the relay switch

class _Router:
    def __init__(self):
        self.posts = []

    def __call__(self, path, body):
        self.posts.append(path)
        return {"actions": []} if path.endswith("/claim") else {"ok": True}


def test_unticking_the_relay_stops_it_and_ticking_starts_it_again(capi, monkeypatch):
    tc, h, m, _ = capi
    monkeypatch.setattr(relay, "CLAIM_S", 0.05)
    stop = threading.Event()
    m.relay_stop = stop                                   # as `foundry-client run` sets it
    rt = _Router()
    m.relay = relay.Relay(m, m.cfg, "k", source_id="client:t", post=rt, log=lambda s: None)
    m.relay.start_thread(stop)
    running = m.relay
    deadline = time.time() + 5
    while not rt.posts and time.time() < deadline:
        time.sleep(0.02)
    assert rt.posts, "the relay never ran"
    r = tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay_enabled": False}}})
    assert r.status_code == 200
    assert m.relay is None and running.halted
    running.thread.join(5)
    assert not running.thread.is_alive()                  # the loop ended
    n = len(rt.posts)
    time.sleep(0.2)
    assert len(rt.posts) == n                             # no heartbeat or claim after it
    assert m.cfg["client"]["relay_enabled"] is False
    assert any("router relay stopped" in e["text"] for e in m.events)
    # ticked again: a relay starts at once (with a key), owned by the client's run loop
    monkeypatch.setattr(relay.secrets, "get", lambda n: "op" if n == "FOUNDRY_CLIENT_KEY" else None)
    started = []
    monkeypatch.setattr(relay.Relay, "start_thread", lambda self, s: started.append((self, s)))
    r = tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay_enabled": True}}})
    assert r.status_code == 200 and m.relay is not None and m.relay.key == "op"
    assert started == [(m.relay, stop)]
    # saving again with it on does not start a second one
    tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay_enabled": True}}})
    assert len(started) == 1
    stop.set()


def test_a_manager_outside_the_run_loop_never_starts_a_relay(capi, monkeypatch):
    tc, h, m, _ = capi
    monkeypatch.setattr(relay.secrets, "get", lambda n: "op")
    started = []
    monkeypatch.setattr(relay.Relay, "start_thread", lambda self, s: started.append(self))
    tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay_enabled": False}}})
    tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay_enabled": True}}})
    assert started == [] and getattr(m, "relay", None) is None


def test_an_old_page_sending_client_relay_changes_nothing(capi):
    """A page opened before the update still sends `client.relay` (always false: it drew the
    box from a default that did not exist). It is dropped, never stored."""
    tc, h, m, tmp = capi
    r = tc.put("/api/settings", headers=h, json={"settings": {"client": {"relay": False}}})
    assert r.status_code == 200
    assert "relay" not in m.cfg["client"] and m.cfg["client"]["relay_enabled"] is True
    with open(tmp / "client.toml", "rb") as f:
        assert "relay" not in tomllib.load(f)["client"]


def _old_file(tmp_path, client):
    p = tmp_path / "client.toml"
    p.write_bytes(tomli_w.dumps({"client": client}).encode("utf-8"))
    return p


@pytest.mark.parametrize("client,on", [
    ({"relay": False}, True),                         # relay = false never stopped the relay
    ({"relay": True}, True),
    ({"relay": False, "relay_enabled": False}, False),  # the real switch keeps its value
    ({"relay": True, "relay_enabled": False}, False),
    ({"relay_enabled": False}, False),
])
def test_an_old_client_toml_keeps_the_meaning_it_had(tmp_path, monkeypatch, client, on):
    p = _old_file(tmp_path, client)
    cfg = config.load(p)
    assert "relay" not in cfg["client"]
    assert cfg["client"]["relay_enabled"] is on
    with open(p, "rb") as f:                          # the file is cleaned once, a copy kept
        assert "relay" not in tomllib.load(f)["client"]
    assert (tmp_path / "client.toml.before-migration").is_file() is ("relay" in client)
    assert not [e for e in config.validate(cfg) if "relay" in e]
    monkeypatch.setattr(relay.secrets, "get", lambda n: "op")
    started = []
    monkeypatch.setattr(relay.Relay, "start_thread", lambda self, s: started.append(self))
    r = relay.start_if_enabled(object(), cfg, threading.Event(), log=lambda s: None)
    assert (r is not None) is on and len(started) == int(on)


def test_client_run_starts_the_relay_once_with_no_attribute_error(tmp_path, monkeypatch):
    """The entry point: `foundry-client run` used to call a missing relay.start as well, and
    logged "router relay did not start: AttributeError" at every start."""
    import uvicorn
    import foundry_client.__main__ as main
    import foundry_client.manager as M
    import foundry_client.tray as T

    assert not hasattr(main, "_start_relay") and not hasattr(relay, "start")
    p = tmp_path / "client.toml"
    p.write_bytes(b"")
    monkeypatch.setattr(config, "config_path", lambda: p)       # not a first run
    monkeypatch.setattr(main, "_running", lambda cfg: False)

    class FakeMgr:
        def __init__(self, cfg):
            self.cfg, self.events = cfg, []

        def start_all(self):
            pass

        def start_thread(self):
            pass

        def _event(self, name, text):
            self.events.append(text)

        def shutdown(self, stop_components=True):
            self.shut = stop_components

    made = []
    monkeypatch.setattr(M, "Manager", lambda cfg: made.append(FakeMgr(cfg)) or made[-1])
    monkeypatch.setattr(T, "run_tray", lambda mgr, url, stop: True)    # the tray closed
    monkeypatch.setattr(api, "create_app", lambda *a, **k: None)
    monkeypatch.setattr(api, "load_token", lambda: "t")

    class FakeServer:
        should_exit = False

        def __init__(self, conf):
            pass

        def run(self, sockets=None):
            for s in sockets or ():
                s.close()

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)
    monkeypatch.setattr(main.webbrowser, "open", lambda url: None)
    calls = []
    monkeypatch.setattr(relay, "start_if_enabled",
                        lambda mgr, cfg, stop, log=print: calls.append((mgr, stop)) or "R")
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"]["api_port"] = 0                                # any free port
    assert main.cmd_run(cfg, headless=False, no_start=True) == 0
    mgr = made[0]
    assert calls == [(mgr, mgr.relay_stop)] and mgr.relay == "R"
    assert mgr.relay_stop.is_set()                               # the client's own stop event
    assert not [e for e in mgr.events if "AttributeError" in e or "relay did not start" in e]
