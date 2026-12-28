"""v0.181.363 (phase 8 R5b), client side: the router key goes with the release source list only over
the pinned https address, and an enrolment read over pinned https sets where the list is read."""

import json

import pytest

from foundry_client import release_source as RS
from foundry_client import workstation as W
from tests.client.test_release_source_r4_v361 import Web, cert
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

KEY = "fnd_client_key_363"
DOC = {"contract": RS.CONTRACT, "sources": [
    {"id": "github", "kind": "github", "repo": RS.DEFAULT_REPO,
     "git_url": f"https://github.com/{RS.DEFAULT_REPO}.git"}]}
PIN = "ab" * 32


def _cfg(url="", pin="", backend="http://router.lan:11435"):
    return {"client": {"backend_url": backend, "router_https": url, "router_fingerprint": pin}}


@pytest.fixture()
def web(tmp_path):
    pem, fp = cert(tmp_path, "router")
    w = Web(tmp_path, pem)
    w.files[RS.ROUTE] = (200, json.dumps(DOC).encode())
    yield w, fp
    w.stop()


def _auth(w):
    return [h.get("Authorization") for _, h in w.seen]


def _list(cfg, tmp_path, **kw):
    return RS.SourceList(lambda: cfg, lambda: str(tmp_path), key_fn=lambda: KEY, **kw)


def test_the_key_goes_over_the_pinned_address(web, tmp_path):
    w, fp = web
    _list(_cfg(w.url, fp), tmp_path).refresh()
    assert _auth(w) == ["Bearer " + KEY]


def test_another_certificate_never_sees_the_key(web, tmp_path):
    w, _fp = web
    sl = _list(_cfg(w.url, PIN), tmp_path)
    sl.refresh()
    assert w.seen == [] and "not the one in client.router_fingerprint" in sl.note


def test_without_a_pin_no_key_is_sent(tmp_path):
    w = Web(tmp_path)
    try:
        w.files[RS.ROUTE] = (200, json.dumps(DOC).encode())
        _list(_cfg(backend=w.url), tmp_path).refresh()
        assert _auth(w) == [None]
    finally:
        w.stop()


def test_a_key_the_router_does_not_know_is_left_out(tmp_path):
    calls = []

    def get(url, pin="", key=""):
        calls.append((pin, key))
        return (401, None, "HTTP 401") if key else (200, DOC, "")
    sl = _list(_cfg("https://router.lan:11436", PIN), tmp_path, get=get)
    assert [s.id for s in sl.refresh()] == ["github"]
    assert calls == [(PIN, KEY), (PIN, "")] and sl.note == ""


@pytest.mark.parametrize("key", ["", "two\r\nX-Evil: 1", "sp ace", None])
def test_a_key_that_fits_no_header_is_left_out(tmp_path, key):
    calls = []
    sl = RS.SourceList(lambda: _cfg("https://router.lan:11436", PIN), lambda: str(tmp_path),
                       get=lambda *a: calls.append(a) or (200, DOC, ""), key_fn=lambda: key)
    sl.refresh()
    assert calls == [("https://router.lan:11436" + RS.ROUTE, PIN)]


def test_a_locked_keyring_still_reads_the_list(tmp_path):
    def locked():
        raise RuntimeError("locked")
    sl = RS.SourceList(lambda: _cfg("https://router.lan:11436", PIN), lambda: str(tmp_path),
                       get=lambda *a: (200, DOC, "") if len(a) == 2 else 1 / 0, key_fn=locked)
    assert [s.id for s in sl.refresh()] == ["github"]


def test_the_manager_gives_its_router_key(tmp_path, monkeypatch):
    from foundry_client import relay
    from foundry_client.manager import Manager
    monkeypatch.setattr(relay, "router_key", lambda cfg: KEY)
    m = Manager.__new__(Manager)
    m.cfg = _cfg()
    assert m._router_key() == KEY


# ------------------------------------------------------------------------- the enrolment

def _enr(router="https://router.lan:11436", pin=":".join(["AB"] * 32)):
    return {"router": router, "tls_pinned": pin}


def test_https_router_needs_https_and_a_pin():
    assert W.https_router(_enr()) == {"router_https": "https://router.lan:11436",
                                      "router_fingerprint": PIN}
    for bad in (_enr(pin=""), _enr(pin="abcd"), _enr("http://router.lan:11435"), {},
                {"router": "https://router.lan:11436"}, _enr("https://u@router.lan")):
        assert W.https_router(bad) == {}


def test_the_client_follows_the_router_that_answered():
    cfg = _cfg("https://old.lan:11436", "cd" * 32)
    W.follow_router(cfg, _enr())                             # another router, pinned
    assert cfg["client"]["router_https"] == "https://router.lan:11436"
    assert cfg["client"]["router_fingerprint"] == PIN
    W.follow_router(cfg, _enr("http://router.lan:11435", ""))     # the same one over http: kept
    assert cfg["client"]["router_fingerprint"] == PIN
    W.follow_router(cfg, _enr(pin="cd" * 32))                # its certificate was made again
    assert cfg["client"]["router_fingerprint"] == "cd" * 32
    W.follow_router(cfg, _enr("http://192.168.0.10:11435", ""))   # a repair: maybe its other name
    assert cfg["client"]["router_https"] == "https://router.lan:11436"
    W.follow_router(cfg, {**_enr("http://other.lan:11435", ""), "keys": {"A": "b"},
                          "keys_kept": ["B"]})                    # another project, one key made new
    assert cfg["client"]["router_https"] == "https://router.lan:11436"
    W.follow_router(cfg, {**_enr("http://other.lan:11435", ""), "keys": {"A": "b"}})  # enrolled there
    assert cfg["client"]["router_https"] == cfg["client"]["router_fingerprint"] == ""
    W.follow_router(cfg, {})
    assert cfg["client"]["router_https"] == ""


def test_the_repair_answer_names_the_certificate_it_was_read_over(web, tmp_path, monkeypatch):
    from foundry_client import secrets
    w, fp = web
    path = "/v1/foundry/control/workstation-enrollment"
    w.files[path] = (200, json.dumps({"machine": "m", "project": "p"}).encode())
    monkeypatch.setattr(W, "enrolled", lambda p=None: {"enrolled": True, "project": "p",
                                                       "projects": ["p"], "backend_url": ""})
    monkeypatch.setattr(secrets, "get", lambda n: KEY)
    out = tmp_path / "enr.json"
    W.fetch(str(out), w.url, fp, "p")
    d = json.loads(out.read_text(encoding="utf-8"))
    assert d["tls_pinned"] == fp and W.https_router(d)["router_https"] == w.url
    with pytest.raises(OSError):
        W.fetch(str(out), w.url, PIN, "p")


def test_the_check_names_the_pinned_router_only_while_it_answers(web, place_cfg, tmp_path,
                                                                 monkeypatch, capsys):
    from foundry_client import config, secrets
    w, fp = web
    p = tmp_path / "client.toml"
    config.save(config.merge_settings(config.load(p), {"client": {
        "backend_url": "http://router.lan:11435", "router_https": w.url,
        "router_fingerprint": fp}}), p)
    monkeypatch.setattr(config, "config_path", lambda: p)
    monkeypatch.setattr(secrets, "get", lambda n: KEY)
    monkeypatch.setattr(secrets, "configure", lambda c: None)
    assert W.main(["fetch", "--check"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["router_https"] == w.url and d["router_fingerprint"] == fp
    assert d["backend_url"] == "http://router.lan:11435" and KEY not in json.dumps(d)
    cfg = config.load(p)
    cfg["client"]["router_fingerprint"] = PIN                 # another certificate there
    config.save(cfg, p)
    assert W.main(["fetch", "--check"]) == 0
    assert "router_https" not in json.loads(capsys.readouterr().out)


def test_a_repairs_pin_reaches_the_running_client_and_survives_a_save(place_cfg, tmp_path):
    from threading import RLock
    from foundry_client import config
    from foundry_client.manager import Manager
    p = tmp_path / "client.toml"
    m = Manager.__new__(Manager)
    m.cfg, m.cfg_path, m.lock = config.load(p), p, RLock()
    disk = config.load(p)
    disk["client"].update(router_https="https://router.lan:11436", router_fingerprint=PIN)
    config.save(disk, p)                                      # the installer, behind the client
    new = config.load(p)
    new["client"].update(router_https="", router_fingerprint="")       # built from old memory
    m.router_from_disk(new, {"client": {"log_level": "info"}})
    assert new["client"]["router_https"] == "https://router.lan:11436"
    assert m._cfg_with_router()["client"]["router_fingerprint"] == PIN
    # a save that changes one of them wins
    new["client"].update(router_https="https://b.lan", router_fingerprint="cd" * 32)
    m.router_from_disk(new, {"client": {"router_https": "https://b.lan"}})
    assert new["client"]["router_https"] == "https://b.lan"
    # a missing or damaged file changes nothing
    bad = tmp_path / "bad.toml"
    bad.write_text("[client\n", encoding="utf-8")
    for q in (tmp_path / "none.toml", bad):
        m.cfg_path = q
        assert m._cfg_with_router()["client"]["router_fingerprint"] == PIN


def test_only_githubs_main_and_tag_object_go_on(monkeypatch):
    """The LAN copy's main and tag object were never compared (security review)."""
    from foundry_client import release_git as RG
    refs = {"local": ("c" * 40, "a" * 40, "b" * 40), "github": ("c" * 40, "d" * 40, "e" * 40)}
    monkeypatch.setattr(RG, "_fetch_one", lambda run, src, tag, t: None)

    def run(args, env, timeout):
        if args[0] == "merge-base":
            return 0, ""
        sid, what = args[-1].split("/")[-2:]
        c, o, m = refs[sid]
        return 0, (m if what == "main" else c if what.endswith("^{commit}") else o) + "\n"
    lan = RS.Source("local", "forgejo", "o/r", host="https://git.lan", cert_sha256=PIN)
    for order in ([lan, RS.github()], [RS.github(), lan]):
        rel = RG.fetch(run, order, "v0.1.2")
        assert (rel.commit, rel.obj, rel.main) == refs["github"]
    rel = RG.fetch(run, [lan], "v0.1.2")
    assert rel.commit == rel.obj == rel.main == "c" * 40


def test_the_block_and_the_client_know_the_same_certificate_errors():
    """"has expired" is about the pinned certificate itself: no answer, not another server."""
    import re
    from pathlib import Path
    from foundry_client import release_git as RG
    text = Path(__file__).resolve().parents[2].joinpath("install", "release-fetch.py").read_text("utf-8")
    m = re.search(r"if re\.search\(r\"(.+?)\"\n\s+r\"(.+?)\", out,\s*re\.I\)", text)
    assert m and m[1] + m[2] == RG._OTHER_CERT.pattern
    assert not RG._OTHER_CERT.search("SSL certificate problem: certificate has expired")
    assert not RG._OTHER_CERT.search("certificate verify failed")
    assert RG._OTHER_CERT.search("SSL certificate problem: self-signed certificate")


@pytest.fixture()
def place_cfg(tmp_path, monkeypatch):
    """The client of test_settings_fix354_place.py: a real client.toml, API and manager."""
    from tests.client import test_settings_fix354_place as P
    yield P.cfg.__wrapped__(tmp_path, monkeypatch) if hasattr(P.cfg, "__wrapped__") else \
        P.cfg._get_wrapped_function()(tmp_path, monkeypatch)


def _repaired():
    from foundry_client import config
    disk = config.load()
    disk["client"].update(router_https="https://router.lan:11436", router_fingerprint=PIN)
    config.save(disk)


@pytest.mark.parametrize("whole", [True, False])
def test_a_settings_page_loaded_before_a_repair_keeps_its_pin(place_cfg, whole):
    from foundry_client import config
    from tests.client.test_settings_fix354_place import H, _client
    m, c = _client()
    g = c.get("/api/settings", headers=H).json()
    _repaired()
    doc = g["settings"] if whole else {"client": {}}
    doc["client"]["update_check_minutes"] = 45
    r = c.put("/api/settings", headers=H, json={"settings": doc, "rev": g["rev"]})
    assert r.status_code == 200, r.text
    cl = config.load()["client"]
    assert (cl["router_https"], cl["update_check_minutes"]) == ("https://router.lan:11436", 45)
    assert m.cfg["client"]["router_fingerprint"] == PIN


def test_the_router_switching_a_component_keeps_a_repairs_pin(place_cfg):
    from foundry_client import config
    from foundry_client import relay as RL
    from foundry_client.manager import Manager
    from tests.client.test_settings_fix354_place import NoProc, Router
    m = Manager(config.load(), popen=NoProc)
    rt = Router([{"action_id": "a1", "kind": "client_service_enable",
                  "payload": {"component": "rojo", "enabled": False}}])
    r = RL.Relay(m, m.cfg, "k", source_id="client:t", post=rt, clock=lambda: 1.0, log=lambda s: None)
    _repaired()
    for a in r.claim():
        r.handle(a)
    assert rt.reports[0][1]["status"] == "applied", rt.reports
    assert config.load()["client"]["router_https"] == "https://router.lan:11436"
