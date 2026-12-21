"""v0.181.363 (phase 8 R5b), router side: `both` can be saved and takes effect.

- The save of `both` needs the https listener and a clean Check sources of the running release for
  exactly these local fields; each cause is named. `local` stays refused (D67).
- Check sources reads a git server that asks for a sign-in with the read-only account, when that
  was made for this source; the token reaches no answer, event or stored check.
- With Both in effect the commands the router shows still name GitHub (no account goes into a
  command), but the router's https address with its certificate's fingerprint.
"""

import json
import re

import pytest

from foundry_router import __version__ as V
from foundry_router import release_source as RS
from foundry_router import releases as R
from tests.test_release_callers_r1_v357 import _all_install_strings
from tests.test_release_read_v362 import ADMIN as RA_ADMIN  # the key its fixture makes
from tests.test_release_read_v362 import _made, _stored, ra  # noqa: F401
from tests.test_releases_card_r1_v357 import NODE, UI, _answer, _run
from tests.test_releases_r1_v357 import (ADMIN, CFG, CHECK, FP_A, FP_B, GET, LATEST, LOCAL, OPEN,
                                         SUMS_A, SUMS_B, _events, _github_urls, _inject, _keys,
                                         _local_urls, _protect, _svc)
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

BOTH = {"release_source": "both"}


def _https(app, on=True, running=True):
    app.state.tls = {"port": 11436, "fingerprint": "AA:BB"} if on and running else None
    _svc(app).config_store.save(
        lambda raw: raw.setdefault("secrets", {}).__setitem__("https_enabled", on))


def _answers(monkeypatch, local=SUMS_A, **kw):
    ls, lt, ll = _local_urls()
    gs, gt, gl = _github_urls()
    ok = {"status": 200, "text": LATEST}
    _inject(monkeypatch, {gs: {"status": 200, "text": SUMS_A}, gl: ok},
            {ls: local if isinstance(local, dict) else {"status": 200, "text": local}, ll: ok},
            **kw)


@pytest.fixture()
def ready(app, client, monkeypatch):
    """The local fields saved, the https listener on, a clean check of the running release."""
    _keys(app)
    _protect(app)
    _https(app)
    assert client.post(CFG, headers=ADMIN, json=LOCAL).status_code == 200
    _answers(monkeypatch)
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sums_equal"] is True, d
    return client


def _refused(client, body=BOTH):
    r = client.post(CFG, headers=ADMIN, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "not_ready" and r.json()["mode"] == "both"
    return r.json()["error"]


def test_both_is_saved_after_a_clean_check_and_takes_effect(app, ready):
    n = len(_events(app))
    r = ready.post(CFG, headers=ADMIN, json={**BOTH, "release_order": "local"})
    assert r.status_code == 200, r.text
    assert len(_events(app)) == n + 1
    o = ready.get(OPEN).json()
    assert o["mode"] == "both" and [s["id"] for s in o["sources"]] == ["local", "github"]
    d = ready.get(GET, headers=ADMIN).json()
    assert d["selected_note"] == "" and d["save_allowed"] == ["github", "both"]
    assert d["r1_note"].startswith("Both is in effect")
    # another save while Both is on asks for no new check; back to GitHub always works
    assert ready.post(CFG, headers=ADMIN, json={"release_order": "github"}).status_code == 200
    assert ready.post(CFG, headers=ADMIN, json={"release_source": "github"}).status_code == 200
    d = ready.get(GET, headers=ADMIN).json()
    assert d["effective"]["mode"] == "github"
    assert d["r1_note"].startswith("In effect: GitHub Vipast82/foundry-router only")


def test_local_stays_refused(ready):
    r = ready.post(CFG, headers=ADMIN, json={"release_source": "local"})
    assert r.status_code == 409 and r.json()["mode"] == "local"
    assert RS.NOT_READY["local"] in r.json()["error"]


def test_both_needs_the_https_listener(app, ready):
    _https(app, False)
    assert "https listener" in _refused(ready)
    assert _svc(app).config_store.raw["releases"].get("release_source") is None


def test_both_needs_the_listener_running_not_only_switched_on(app, ready):
    _https(app, running=False)
    assert "restart the router" in _refused(ready)
    _https(app)
    assert ready.post(CFG, headers=ADMIN, json=BOTH).status_code == 200
    assert ready.get(GET, headers=ADMIN).json()["r1_note"].startswith("Both is in effect")
    _https(app, running=False)                   # switched off, or it did not start
    note = ready.get(GET, headers=ADMIN).json()["r1_note"]
    assert note.startswith("Both is saved, but") and "https listener is not running" in note


def test_both_after_an_old_check(app, ready):
    kv = _svc(app).db
    c = json.loads(kv.kv_get(R.LAST_CHECK_KV))
    for ts in (c["ts"] - R.CHECK_MAX_AGE_S - 1, 0, c["ts"] + 9999):
        kv.kv_set(R.LAST_CHECK_KV, json.dumps({**c, "ts": ts}))
        assert "older than a day" in _refused(ready)


def test_both_with_fields_no_check_saw(app, client):
    _keys(app)
    _protect(app)
    _https(app)
    assert "were not checked yet" in _refused(client, {**BOTH, **LOCAL})
    assert "releases" not in _svc(app).config_store.raw


@pytest.mark.parametrize("change", [{"release_local_url": "https://other.lan"},
                                    {"release_local_repo": "victor/other"},
                                    {"release_local_fingerprint": FP_B}])
def test_changed_local_fields_need_a_new_check(ready, change):
    assert "were not checked yet" in _refused(ready, {**BOTH, **change})
    # also while Both is already in effect
    assert ready.post(CFG, headers=ADMIN, json=BOTH).status_code == 200
    assert "were not checked yet" in _refused(ready, change)
    assert ready.get(OPEN).json()["mode"] == "both"


def test_both_after_a_check_of_another_release(app, ready):
    kv = _svc(app).db
    c = json.loads(kv.kv_get(R.LAST_CHECK_KV))
    kv.kv_set(R.LAST_CHECK_KV, json.dumps({**c, "release": "0.0.1"}))
    assert "the last check was for v0.0.1" in _refused(ready)


@pytest.mark.parametrize("local,why", [
    (SUMS_B, "two different SHA256SUMS"),
    ({"error": "pin_mismatch", "detail": "another certificate"}, "local: pin_mismatch"),
    ({"error": "unreachable", "detail": "no route"}, "local: unreachable (no route)"),
    ({"status": 401, "text": ""}, "make the read-only account"),
    ({"status": 403, "text": ""}, "make the read-only account")])
def test_both_after_a_check_that_was_not_clean(ready, monkeypatch, local, why):
    _answers(monkeypatch, local)
    ready.post(CHECK, headers=ADMIN)
    assert why in _refused(ready)


def test_both_after_a_bad_signature(app, ready):
    kv = _svc(app).db
    c = json.loads(kv.kv_get(R.LAST_CHECK_KV))
    c["sources"][1]["sig"] = "invalid"
    kv.kv_set(R.LAST_CHECK_KV, json.dumps(c))
    assert "does not verify (local: invalid)" in _refused(ready)


def test_protection_comes_before_the_readiness(app, client):
    _keys(app)
    r = client.post(CFG, headers=ADMIN, json={**BOTH, **LOCAL})
    assert r.status_code == 409 and r.json()["code"] == "protection_off"


# ------------------------------------------------------------------------- Check sources signs in

def _signs_in(e, monkeypatch):
    """The stand-in behind REQUIRE_SIGNIN_VIEW: a fetcher that records what it was given."""
    seen = []

    async def gh(url):
        return {"status": 200, "text": SUMS_A if url.endswith("SHA256SUMS") else LATEST}

    async def pinned(url, fp, auth=""):
        seen.append((url, auth))
        if not auth:
            return {"status": 401, "text": ""}
        return {"status": 200, "text": SUMS_A if url.endswith("SHA256SUMS") else
                LATEST + auth + _stored(e)}
    monkeypatch.setattr(R, "fetchers", lambda: (gh, pinned))
    return seen


def test_the_check_signs_in_with_the_read_only_account(ra, monkeypatch):      # noqa: F811
    e = ra
    seen = _signs_in(e, monkeypatch)
    r = e["c"].post(CHECK, headers=RA_ADMIN)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["sources"][1]["result"] == "unreachable" and not any(a for _, a in seen)
    assert "make the read-only account" in d["sources"][1]["detail"]
    _made(e)
    seen.clear()
    r = e["c"].post(CHECK, headers=RA_ADMIN)
    e["seen"].append(r.text)                       # the fixture looks for the token in it
    assert r.json()["sources"][1]["result"] == "ok"
    assert seen and all(a.startswith("Basic ") and u.startswith(e["url"] + "/") for u, a in seen)


def test_an_account_that_failed_or_is_for_another_source_is_not_used(ra, monkeypatch):  # noqa: F811
    from foundry_router import release_read as RR
    e = ra
    _made(e)
    assert RR.own_auth(e["svc"])[0]
    st = RR.state(e["svc"])
    RR._save(e["svc"], {**st, "ok": False})
    assert RR.own_auth(e["svc"]) == ("", [])
    RR._save(e["svc"], {**st, "ok": True})
    e["svc"].config_store.save(
        lambda raw: raw["releases"].__setitem__("release_local_repo", "victor/other"))
    assert RR.own_auth(e["svc"]) == ("", [])
    e["svc"].config_store.save(
        lambda raw: raw["releases"].__setitem__("release_local_repo", st["repo"]))
    assert RR.own_auth(e["svc"])[0]
    e["svc"].secret_store.lock()
    assert RR.own_auth(e["svc"]) == ("", [])


def test_the_sign_in_goes_only_after_the_pin_fits(tmp_path):
    from tests.test_release_read_v362 import _serve
    from http.server import BaseHTTPRequestHandler
    got = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            got.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass
    srv, c = _serve(H, tmp_path, "s")
    try:
        url = f"https://127.0.0.1:{srv.server_address[1]}/x"
        assert R.pinned_get(url, FP_B, auth="Basic eA==")["error"] == "pin_mismatch"
        assert got == []
        assert R.pinned_get(url, c["fp"], auth="Basic eA==")["status"] == 200
        assert R.pinned_get(url, c["fp"])["status"] == 200
        assert got == ["Basic eA==", None]
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------- the commands

def _set(app, https=True, **kw):
    def save(raw):
        raw["releases"] = {"release_source": "both", "release_order": "local", **LOCAL,
                           "release_local_fingerprint": FP_A, **kw}
        raw.setdefault("secrets", {}).update(https_enabled=https, https_port=11436)
    _svc(app).config_store.save(save)
    app.state.tls = {"port": 11436, "fingerprint": "AA:BB"} if https else None


def test_commands_name_github_and_the_pinned_https_address(app, client):
    from tests.test_release_callers_r1_v357 import GIT, SLOT, WS
    before = {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}
    _set(app)
    got = _all_install_strings(app, client)
    assert "git.lan" not in json.dumps(got) and got["git"] == before["git"]
    for k in ("ws", "slot", "winslot"):
        linux, win = got[k]["inside_lxc"], got[k]["windows"]
        assert got[k]["router_url"] == "https://testserver:11436"
        assert got[k]["router_fingerprint"] == "AA:BB"
        assert linux.endswith(" --router https://testserver:11436 --fingerprint AA:BB"), linux
        assert win.endswith(" -Router https://testserver:11436 -Fingerprint AA:BB"), win
        assert f"raw.githubusercontent.com/Vipast82/foundry-router/v{V}/" in linux
        assert linux.split(" --router")[0] == before[k]["inside_lxc"].split(" --router")[0]


def test_commands_stay_as_they_were_on_github_and_without_a_listener(app, client):
    from tests.test_release_callers_r1_v357 import GIT, SLOT, WS
    want = {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}
    _set(app, https=False)
    assert _all_install_strings(app, client) == want


def test_a_listener_alone_changes_no_command(app, client):
    from tests.test_release_callers_r1_v357 import GIT, SLOT, WS
    _set(app, release_source="github")
    assert _all_install_strings(app, client) == {"ws": WS, "slot": SLOT, "winslot": SLOT,
                                                 "git": GIT}


def test_a_listener_that_does_not_run_changes_no_command(app, client):
    from tests.test_release_callers_r1_v357 import GIT, SLOT, WS
    _set(app)
    app.state.tls = None
    got = _all_install_strings(app, client)
    for k, want in (("ws", WS), ("slot", SLOT), ("git", GIT)):
        assert {x: got[k][x] for x in ("inside_lxc", "router_url") if x in want} == \
            {x: want[x] for x in ("inside_lxc", "router_url") if x in want}


# ------------------------------------------------------------------------- the card

@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_code_card_shows_the_https_routers_certificate(tmp_path):
    i = {"router_url": "https://r:11436", "router_fingerprint": "AA:<b>", "proxmox_host": "x",
         "inside_lxc": "y", "windows": "z", "code": "c"}
    page = UI[UI.index("function copyBtn(text)"):UI.index("function showInstallCode(")]
    out = _run(tmp_path, page + f"""
      const r = {{install: {json.dumps(i)}, machine: {{kind: "slot"}}, code: "c"}};
      const old = {{...r, install: {{...r.install, router_fingerprint: undefined}}}};
      process.stdout.write(JSON.stringify({{w: installHtml(r, "windows"), l: installHtml(r, "linux"),
        o: installHtml(old, "linux")}}));""")
    for k in "wl":
        assert "to compare: <code>AA:&lt;b&gt;</code>" in out[k]
    assert "to compare" not in out["o"]

@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_offers_both_and_lists_who_reads_what(tmp_path, app, client):
    d = _answer(save_allowed=["github", "both"], not_ready=dict(RS.NOT_READY), readers=R.READERS,
                r1_note=R.note_of(_svc(app).config_store.config))
    html = _run(tmp_path, f"process.stdout.write(JSON.stringify({{html: relCardHtml("
                          f"{json.dumps(d)})}}));")["html"]
    assert "disabled" not in re.search(r'<option value="both"[^>]*>', html).group(0)
    assert "disabled" in re.search(r'<option value="local"[^>]*>', html).group(0)
    assert "Follows this setting:" in html and "Nothing hands it out yet" not in html
    assert "Nothing reads the copy yet" not in html
    follows, github = html.split("Follows this setting:")[1].split("Reads GitHub only")
    assert "workstation and slot installers" in follows and "foundry-slot update" in follows
    assert "router.sh" in github and "git server" in github


def test_the_note_names_what_both_does_without_a_pinned_key(app, client, monkeypatch):
    from foundry_platform import sshsig
    _set(app)
    cfg = _svc(app).config_store.config
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", ())
    assert "does not help yet while GitHub is down" in R.note_of(cfg)
    assert "the LAN copy alone is refused" in R.note_of(cfg)
    assert "The router itself is updated from GitHub only" in R.note_of(cfg)
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", ("ssh-ed25519 AAAA",))
    assert "when the release is signed by the release key" in R.note_of(cfg)
    assert "The router itself cannot be updated then" in R.note_of(cfg)
