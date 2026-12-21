"""v0.181.357 (phase 8 R1): the fix round after the two reviews, through the routes (an app client),
the real pinned fetcher (a local TLS server or a stand-in connection class, no network) and the
card's own functions through node.

- release_source.REPO_READY is False: the repository in effect is always the default, and saving
  another is 409 not_ready (setting release_github_repo), after D67 and before D68's confirm;
  D68 applies once REPO_READY is on.
- mode() ignores a saved mode the save does not allow, even with READERS_READY on.
- Non-default values save only with admin protection on (or users); the defaults always save.
- The patterns use fullmatch (a trailing newline never passes); the GitHub repo is stripped.
- A config restore or import never changes releases: (releases_kept, no event); other sections
  are still restored.
- A save merges into the releases: table (keys a later release wrote stay).
- The change alert is a warning naming the caller's address; every check logs
  release_source_checked (warning on a pin mismatch or differing sums, with a warning alert).
- check: a tag lookup other than 200/404 is unreachable; latest_equal only with two tags;
  differing entries capped at 200 chars. pinned_get: a bad redirect port is unreachable, and all
  hops share one deadline (2 x timeout).
- spki_der: the certificate's own SubjectPublicKeyInfo bytes.
- GET /admin/api/releases: r1_note, selected_note's texts; the strict-admin 403 text;
  machines._release_sources == releases.effective(svc); the card's r1_note, headings and pin rule.
"""

import base64
import datetime
import hashlib
import json
import types

import pytest

from foundry_router import __version__
from foundry_router import release_source as RS
from foundry_router import releases as R
from tests.test_release_callers_r1_v357 import _add_slot, _deployed, _enrol
from tests.test_releases_card_r1_v357 import CHECK as CARD_CHECK
from tests.test_releases_card_r1_v357 import NODE, _answer, _run
from tests.test_releases_r1_v357 import (ADMIN, CFG, CHECK, FP_A, FP_B, GET, LATEST, LOCAL, OPEN,
                                         REPO, SUMS_A, SUMS_B, _alerts, _events, _github_urls,
                                         _inject, _keys, _local_urls, _protect, _save_local)
from tests.test_releases_r1_v357 import tls_server  # noqa: F401  (the fixture)
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

FORK = "someone/fork"
CHECKED = "release_source_checked"


def _svc(app):
    return app.state.services


def _set_releases(app, table):
    def put(raw):
        if table is None:
            raw.pop("releases", None)
        else:
            raw["releases"] = dict(table)
    _svc(app).config_store.save(put)


def _checked(app):
    rows = _svc(app).db.query("SELECT * FROM event_log WHERE source=? ORDER BY id", (CHECKED,))
    return [{**r, "d": json.loads(r["detail"])} for r in rows]


def _check_alerts(app):
    # one alert per set of problems: a different problem raises its own
    return _svc(app).db.query(
        "SELECT * FROM cc_alerts WHERE dedupe_key LIKE 'release_source_check:%'")


# ------------------------------------------------------------------------- another repository

def test_another_repo_is_409_not_ready_after_d67_and_before_d68(app, client):
    _keys(app)
    _protect(app)
    svc = _svc(app)
    for body in ({"release_github_repo": FORK},
                 {"release_github_repo": FORK, "confirm_github_repo": FORK}):
        r = client.post(CFG, headers=ADMIN, json=body)
        assert r.status_code == 409, r.text
        d = r.json()
        # not confirm_required: the repository rule runs before D68's typed confirm
        assert d["code"] == "not_ready" and d["setting"] == "release_github_repo"
        assert d["error"] == f"release_github_repo: {RS.NOT_READY_REPO} (keep {REPO} to save)"
        assert "mode" not in d
    # D67 first: local with another repository names the mode, not the repository
    r = client.post(CFG, headers=ADMIN, json={"release_source": "local", **LOCAL,
                                              "release_github_repo": FORK,
                                              "confirm_github_repo": FORK})
    assert r.status_code == 409 and r.json()["mode"] == "local" and "setting" not in r.json()
    assert "releases" not in svc.config_store.raw and not _events(app) and not _alerts(app)
    # the default repository typed with spaces and a newline is stripped: no change, no confirm
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": " " + REPO + "\n"})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["release_github_repo"] == REPO
    assert "releases" not in svc.config_store.raw and not _events(app)
    assert client.get(OPEN).json()["sources"][0]["repo"] == REPO


def test_d68_applies_once_repo_ready_and_comes_before_protection(app, client, monkeypatch):
    monkeypatch.setattr(RS, "REPO_READY", True)
    _keys(app)
    # protection off: without the confirm it is D68's 400; with it, protection_off
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": FORK})
    assert r.status_code == 400 and r.json()["code"] == "confirm_required"
    assert r.json()["error"] == R.CONFIRM_TEXT
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": FORK,
                                              "confirm_github_repo": FORK})
    assert r.status_code == 409 and r.json()["code"] == "protection_off"
    _protect(app)
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": FORK})
    assert r.status_code == 400 and r.json()["code"] == "confirm_required"
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": FORK,
                                              "confirm_github_repo": FORK})
    assert r.status_code == 200, r.text
    assert client.get(OPEN).json()["sources"][0]["repo"] == FORK
    assert client.get(GET, headers=ADMIN).json()["selected_note"] == ""


# ------------------------------------------------------------------------- protection off

def test_protection_off_refuses_non_defaults_and_saves_the_defaults(app, client):
    _keys(app)
    svc = _svc(app)
    for body in ({"release_order": "local"}, LOCAL):
        r = client.post(CFG, headers=ADMIN, json=body)
        assert r.status_code == 409, r.text
        d = r.json()
        assert d["code"] == "protection_off"
        assert d["error"].startswith("turn on admin protection (Access → Clients) or users first")
        assert "decides what code every machine runs" in d["error"]
    assert "releases" not in svc.config_store.raw and not _events(app)
    # the defaults save with it off (no table, nothing logged)
    defaults = client.get(GET).json()["defaults"]
    r = client.post(CFG, headers=ADMIN, json=defaults)
    assert r.status_code == 200 and "releases" not in svc.config_store.raw and not _events(app)
    # a table a hand edit left: going back to the defaults is allowed with protection off
    _set_releases(app, {"release_order": "local"})
    r = client.post(CFG, headers=ADMIN, json={"release_order": "github"})
    assert r.status_code == 200, r.text
    assert "releases" not in svc.config_store.raw
    ev = _events(app)
    assert len(ev) == 1 and ev[0]["d"]["new"] == {"release_order": "github"}
    # users on counts as protection (test_releases_r1_v357's users test); protect_admin here
    _protect(app)
    assert client.post(CFG, headers=ADMIN, json={"release_order": "local"}).status_code == 200


# ------------------------------------------------------------------------- mode

def test_mode_ignores_a_saved_mode_the_save_does_not_allow(app, client, monkeypatch):
    monkeypatch.setattr(RS, "SAVE_ALLOWED", ("github",))
    local = {**LOCAL, "release_local_fingerprint": FP_A}
    for saved in ("local", "both"):
        _set_releases(app, {"release_source": saved, "release_order": "local", **local})
        o = client.get(OPEN).json()
        assert o["selected"] == saved and o["mode"] == "github", saved
        assert [s["id"] for s in o["sources"]] == ["github"] and o["compare_sums"] is False
        assert RS.mode(_svc(app).config_store.config) == "github"
        assert client.get(GET).json()["selected_note"] == \
            f"selected {saved}, in effect github in this release"
    # once the save allows both, a saved both takes effect; local still does not
    monkeypatch.setattr(RS, "SAVE_ALLOWED", ("github", "both"))
    o = client.get(OPEN).json()
    assert o["mode"] == "both" and [s["id"] for s in o["sources"]] == ["local", "github"]
    _set_releases(app, {"release_source": "local", **local})
    assert client.get(OPEN).json()["mode"] == "github"


# ------------------------------------------------------------------------- fullmatch

def test_the_patterns_never_pass_a_trailing_newline(app, client, monkeypatch):
    assert RS.repo_ok("a/b") and not RS.repo_ok("a/b\n") and not RS.repo_ok("a/b\nc")
    assert RS._HOST_RE.fullmatch("git.lan") and RS._HOST_RE.fullmatch("git.lan\n") is None
    assert RS._FP_RE.fullmatch("ab" * 32) and RS._FP_RE.fullmatch("ab" * 32 + "\n") is None
    assert not RS.local_url_ok("https://git.lan\n") and not RS.local_url_ok("https://git.lan:3000\n")
    # validate strips the GitHub repo, and refuses a newline inside any value
    v, errs = RS.validate({**RS.selected(None), "release_github_repo": "  a/b\n"}, [])
    assert errs == [] and v["release_github_repo"] == "a/b"
    _keys(app)
    _protect(app)
    for body, key in (({"release_github_repo": "a/b\nc"}, "release_github_repo"),
                      ({**LOCAL, "release_local_repo": "o/r\nx"}, "release_local_repo"),
                      ({**LOCAL, "release_local_url": "https://git.lan\n:3000"},
                       "release_local_url"),
                      ({**LOCAL, "release_local_fingerprint": "ab" * 32 + "\nab"},
                       "release_local_fingerprint")):
        r = client.post(CFG, headers=ADMIN, json=body)
        assert r.status_code == 400 and key in r.json()["error"], (body, r.text)
    assert "releases" not in _svc(app).config_store.raw
    # a hand-edited repository with a trailing newline never reaches a command, even once
    # another repository is allowed
    monkeypatch.setattr(RS, "REPO_READY", True)
    _set_releases(app, {"release_github_repo": FORK + "\n"})
    assert client.get(OPEN).json()["sources"][0]["repo"] == REPO
    assert "(not an owner/repo)" in client.get(GET, headers=ADMIN).json()["selected_note"]


# ------------------------------------------------------------------------- restore and import

def test_a_restore_keeps_releases_and_restores_the_rest(app, client, monkeypatch):
    monkeypatch.setattr(RS, "REPO_READY", True)
    _keys(app)
    _protect(app)
    svc = _svc(app)
    v_default = svc.config_history.versions()[0]["id"]          # default releases, 5 steps
    assert client.post(CFG, headers=ADMIN, json={"release_github_repo": FORK,
                                                 "confirm_github_repo": FORK}).status_code == 200
    svc.config_store.save(lambda raw: raw["guardrails"].__setitem__("max_steps_per_request", 7))
    v_fork = svc.config_history.versions()[0]["id"]             # fork, 7 steps
    assert len(_events(app)) == 1
    r = client.post(f"/admin/api/config/versions/{v_default}/restore", headers=ADMIN)
    assert r.status_code == 200, r.text
    d = r.json()
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 5   # restored
    assert "guardrails" in d["sections"] and "releases" not in d["sections"]
    assert svc.config_store.raw["releases"] == {"release_github_repo": FORK}  # kept
    assert d["releases_kept"].startswith("releases: kept as it is")
    assert len(_events(app)) == 1                                # no release_source_changed
    # back to the default repository on the card, then a restore of the fork's version: the
    # table stays absent (kept as it is), the steps come back
    assert client.post(CFG, headers=ADMIN, json={"release_github_repo": REPO,
                                                 "confirm_github_repo": REPO}).status_code == 200
    assert len(_events(app)) == 2
    r = client.post(f"/admin/api/config/versions/{v_fork}/restore", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert "releases" not in svc.config_store.raw and "releases_kept" in r.json()
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 7
    assert RS.selected(svc.config_store.config)["release_github_repo"] == REPO
    assert len(_events(app)) == 2


def test_an_import_keeps_releases_and_imports_the_rest(app, client, monkeypatch):
    monkeypatch.setattr(RS, "REPO_READY", True)
    _keys(app)
    _protect(app)
    svc = _svc(app)
    assert client.post(CFG, headers=ADMIN, json={"release_order": "local"}).status_code == 200
    n = len(_events(app))
    bundle = client.get("/admin/api/export", headers=ADMIN).json()
    bundle["config"]["releases"] = {"release_github_repo": "evil/fork",
                                    "release_order": "github"}
    bundle["config"]["guardrails"]["max_steps_per_request"] = 9
    r = client.post("/admin/api/import", headers=ADMIN,
                    json={"bundle": bundle, "sections": ["config"]})
    assert r.status_code == 200, r.text
    rep = r.json()["config"]
    assert rep["releases_kept"].startswith("releases: kept as it is")
    assert svc.config_store.raw["guardrails"]["max_steps_per_request"] == 9
    assert svc.config_store.raw["releases"] == {"release_order": "local"}
    assert RS.selected(svc.config_store.config)["release_github_repo"] == REPO
    assert len(_events(app)) == n
    # a bundle with no releases: the current table still stays
    del bundle["config"]["releases"]
    r = client.post("/admin/api/import", headers=ADMIN,
                    json={"bundle": bundle, "sections": ["config"]})
    assert r.status_code == 200 and "releases_kept" in r.json()["config"]
    assert svc.config_store.raw["releases"] == {"release_order": "local"}
    assert len(_events(app)) == n


# ------------------------------------------------------------------------- a later release's keys

def test_a_save_keeps_keys_a_later_release_wrote(app, client):
    _keys(app)
    _protect(app)
    svc = _svc(app)
    _set_releases(app, {"release_order": "local", "release_signing_key": "ssh-ed25519 AAAA"})
    assert RS.selected(svc.config_store.config)["release_order"] == "local"    # it loads
    r = client.post(CFG, headers=ADMIN, json={"release_order": "github"})
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["releases"] == {"release_signing_key": "ssh-ed25519 AAAA"}
    r = client.post(CFG, headers=ADMIN, json=LOCAL)
    assert r.status_code == 200, r.text
    assert svc.config_store.raw["releases"] == {
        "release_signing_key": "ssh-ed25519 AAAA", "release_local_url": LOCAL["release_local_url"],
        "release_local_repo": LOCAL["release_local_repo"], "release_local_fingerprint": FP_A}
    defaults = client.get(GET, headers=ADMIN).json()["defaults"]
    assert client.post(CFG, headers=ADMIN, json=defaults).status_code == 200
    assert svc.config_store.raw["releases"] == {"release_signing_key": "ssh-ed25519 AAAA"}


# ------------------------------------------------------------------------- the change alert

def test_the_change_alert_is_a_warning_naming_the_callers_address(app, client):
    _keys(app)
    _protect(app)
    r = client.post(CFG, headers=ADMIN, json={"release_order": "local"})
    assert r.status_code == 200, r.text
    al = _alerts(app)
    assert len(al) == 1 and al[0]["severity"] == "warning"
    assert al[0]["title"] == "release source changed: release_order: github -> local"
    assert "changed by adm357 from testclient (Fleet → Setup → Releases)" in al[0]["detail"]
    assert "if you didn't do this, set it back on Fleet → Setup → Releases" in al[0]["detail"]
    ev = _events(app)
    assert ev[0]["level"] == "info" and ev[0]["d"]["actor"] == "adm357 from testclient"
    assert "by adm357 from testclient" in ev[0]["message"]


# ------------------------------------------------------------------------- the check's event

def test_every_check_logs_an_event_and_problems_raise_a_warning_alert(app, client, monkeypatch):
    _keys(app)
    gs, gt, gl = _github_urls()
    gh = {gs: {"status": 200, "text": SUMS_A}, gl: {"status": 200, "text": LATEST}}
    _inject(monkeypatch, gh, {})
    assert client.post(CHECK, headers=ADMIN).status_code == 200
    ev = _checked(app)
    assert len(ev) == 1 and ev[0]["level"] == "info"
    assert ev[0]["d"] == {"event": CHECKED, "results": ["github: ok"], "problems": []}
    assert ev[0]["message"] == (f"release sources checked by adm357 from testclient for v{__version__}: "
                                 "github: ok")
    assert not _check_alerts(app)
    # a pin mismatch on the local source: a warning event and a warning alert
    _save_local(app, client)
    ls, lt, ll = _local_urls()
    _inject(monkeypatch, gh, {ls: {"error": "pin_mismatch", "detail": "differs"}})
    assert client.post(CHECK, headers=ADMIN).status_code == 200
    ev = _checked(app)
    assert len(ev) == 2 and ev[1]["level"] == "warning"
    assert ev[1]["d"]["results"] == ["github: ok", "local: pin_mismatch"]
    assert ev[1]["d"]["problems"] == [
        "the local source's certificate differs from the saved fingerprint (differs)"]
    al = _check_alerts(app)
    assert len(al) == 1 and al[0]["severity"] == "warning" and al[0]["kind"] == "release_source"
    assert al[0]["title"] == ("release source check: the local source's certificate differs "
                              "from the saved fingerprint (differs)")
    assert "Compare the certificate with the git server's own record" in al[0]["detail"]
    # differing sums: a warning naming the paths
    _inject(monkeypatch, gh, {ls: {"status": 200, "text": SUMS_B},
                              ll: {"status": 200, "text": LATEST}})
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sums_equal"] is False
    ev = _checked(app)
    assert len(ev) == 3 and ev[2]["level"] == "warning"
    assert ev[2]["d"]["problems"] == ["the two sources' SHA256SUMS differ (install/pins.env)"]
    # equal sums: info again
    _inject(monkeypatch, gh, {ls: {"status": 200, "text": SUMS_A},
                              ll: {"status": 200, "text": LATEST}})
    client.post(CHECK, headers=ADMIN)
    ev = _checked(app)
    assert ev[3]["level"] == "info" and ev[3]["d"]["problems"] == []
    # the clean check resolved both check alerts
    assert {a["status"] for a in _check_alerts(app)} == {"resolved"}


def test_a_dismissed_mismatch_alerts_again_after_a_clean_check_and_names_the_certificate(
        app, client, monkeypatch):
    """A dismissed pin-mismatch alert never silences a later one: the certificate seen is in the
    alert's text (a new certificate, a new alert), and a clean check resolves dismissed ones."""
    _keys(app)
    gs, gt, gl = _github_urls()
    gh = {gs: {"status": 200, "text": SUMS_A}, gl: {"status": 200, "text": LATEST}}
    _save_local(app, client)
    ls, lt, ll = _local_urls()
    seen = "the server's certificate SHA-256 is " + "cd" * 32
    _inject(monkeypatch, gh, {ls: {"error": "pin_mismatch", "detail": seen}})
    client.post(CHECK, headers=ADMIN)
    al = _check_alerts(app)
    assert len(al) == 1 and seen[:100] in al[0]["title"] + al[0]["detail"]
    _svc(app).control._resolve(al[0]["dedupe_key"], "the operator", status="dismissed")
    # another certificate: its own alert, though the first is dismissed
    other = "the server's certificate SHA-256 is " + "ef" * 32
    _inject(monkeypatch, gh, {ls: {"error": "pin_mismatch", "detail": other}})
    client.post(CHECK, headers=ADMIN)
    assert sorted(a["status"] for a in _check_alerts(app)) == ["dismissed", "new"]
    # a clean check resolves both, so the first certificate alerts again afterwards
    _inject(monkeypatch, gh, {ls: {"status": 200, "text": SUMS_A},
                              ll: {"status": 200, "text": LATEST}})
    client.post(CHECK, headers=ADMIN)
    assert {a["status"] for a in _check_alerts(app)} == {"resolved"}
    _inject(monkeypatch, gh, {ls: {"error": "pin_mismatch", "detail": seen}})
    client.post(CHECK, headers=ADMIN)
    assert "new" in {a["status"] for a in _check_alerts(app)}


# ------------------------------------------------------------------------- release_source.check

@pytest.mark.parametrize("status", [403, 429, 500])
def test_a_tag_lookup_that_is_not_200_or_404_is_unreachable(app, client, monkeypatch, status):
    _keys(app)
    gs, gt, gl = _github_urls()
    calls = _inject(monkeypatch, {gs: {"status": 404, "text": "Not Found"},
                                  gt: {"status": status, "text": "rate limited"},
                                  gl: {"status": 200, "text": LATEST}}, {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "unreachable" and s["detail"] == f"HTTP {status} on the release lookup"
    assert s["latest"] == "" and calls["github"] == [gs, gt]          # no latest call after it


def test_latest_equal_only_when_both_sources_name_a_tag(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    gs, gt, gl = _github_urls()
    ls, lt, ll = _local_urls()
    gh = {gs: {"status": 200, "text": SUMS_A}, gl: {"status": 200, "text": LATEST}}
    for lo_latest in ({"status": 200, "text": json.dumps({"tag_name": ""})},
                      {"status": 404, "text": "{}"}, None):
        lo = {ls: {"status": 200, "text": SUMS_A}}
        if lo_latest is not None:
            lo[ll] = lo_latest
        _inject(monkeypatch, gh, lo)
        d = client.post(CHECK, headers=ADMIN).json()
        assert d["sums_equal"] is True and d["sources"][1]["latest"] == ""
        assert "latest_equal" not in d, lo_latest
    # GitHub without a tag, local with one: absent too
    _inject(monkeypatch, {gs: {"status": 200, "text": SUMS_A}},
            {ls: {"status": 200, "text": SUMS_A}, ll: {"status": 200, "text": LATEST}})
    assert "latest_equal" not in client.post(CHECK, headers=ADMIN).json()


def test_differing_paths_are_capped(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    gs, gt, gl = _github_urls()
    ls, lt, ll = _local_urls()
    long_path = "install/" + "x" * 292
    a = "".join(f"{'1' * 64}  p{i:03d}\n" for i in range(60)) + f"{'1' * 64}  {long_path}\n"
    b = a.replace("1" * 64, "2" * 64)
    _inject(monkeypatch, {gs: {"status": 200, "text": a}}, {ls: {"status": 200, "text": b}})
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sums_equal"] is False
    assert len(d["differing"]) == 50 and all(len(x) <= 200 for x in d["differing"])
    # the long path alone: cut to 200 characters
    a1, b1 = f"{'1' * 64}  {long_path}\n", f"{'2' * 64}  {long_path}\n"
    _inject(monkeypatch, {gs: {"status": 200, "text": a1}}, {ls: {"status": 200, "text": b1}})
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["differing"] == [long_path[:200]]


# ------------------------------------------------------------------------- pinned_get

def test_a_redirect_with_a_bad_port_is_unreachable(tls_server):  # noqa: F811
    s = tls_server
    s["pages"]["/badport"] = (302, s["url"].rsplit(":", 1)[0] + ":99999/x")
    s["pages"]["/badport2"] = (302, "https://127.0.0.1:abc/x")
    for p in ("/badport", "/badport2"):
        r = R.pinned_get(s["url"] + p, s["fp"])
        assert r == {"error": "unreachable", "detail": "a redirect to a bad address"}, (p, r)
    assert R.pinned_get("https://127.0.0.1:99999/x", s["fp"])["error"] == "unreachable"


def test_every_hop_shares_one_deadline(monkeypatch):
    """A stand-in connection class (no network) answers a redirect on every hop while a fake
    clock moves 12 s a hop: each hop gets what is left of 2 x timeout, then it stops."""
    now = [100.0]
    timeouts, paths = [], []

    class Conn:
        spki = ""

        def __init__(self, host, port, fp, timeout):
            assert (host, port) == ("git.lan", 3000)
            timeouts.append(timeout)

        def request(self, method, path, headers=None):
            paths.append(path)

        def getresponse(self):
            now[0] += 12.0
            n = len(paths)
            return types.SimpleNamespace(status=302, read=lambda k=None: b"",
                                         getheader=lambda h: f"/hop{n}")

        def close(self):
            pass
    monkeypatch.setattr(R, "_pinned_class", lambda: Conn)
    monkeypatch.setattr(R, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    r = R.pinned_get("https://git.lan:3000/start", FP_A, timeout=15.0)
    assert r == {"error": "unreachable", "detail": "no answer within the time allowed"}
    assert timeouts == [15.0, 15.0, 6.0] and paths == ["/start", "/hop1", "/hop2"]


# ------------------------------------------------------------------------- spki_der

def _built_cert(kind):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if kind == "rsa" \
        else ec.generate_private_key(ec.SECP384R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "git.lan"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Foundry test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("git.lan")]), False)
            .sign(key, hashes.SHA256()))
    der = cert.public_bytes(serialization.Encoding.DER)
    spki = cert.public_key().public_bytes(serialization.Encoding.DER,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
    return der, spki


@pytest.mark.parametrize("kind", ["rsa", "ec"])
def test_spki_der_is_the_certificates_own_subject_public_key_info(kind):
    der, spki = _built_cert(kind)
    assert R.spki_der(der) == spki
    assert R.spki_sha256(der) == base64.b64encode(hashlib.sha256(spki).digest()).decode()


def test_spki_of_garbage_is_empty():
    der, _ = _built_cert("ec")
    for bad in (b"", b"not a certificate", b"\x30\x05\x30\x03\x02\x01", der[:40],
                b"\x30\x89" + b"\x00" * 10):
        assert R.spki_sha256(bad) == "", bad
    with pytest.raises((ValueError, IndexError)):
        R.spki_der(der[:40])


# ------------------------------------------------------------------------- the admin view

def test_the_admin_view_carries_r1_note_and_readers(app, client):
    d = client.get(GET).json()
    assert d["r1_note"] == R.note_of(_svc(app).config_store.config)
    assert d["r1_note"].startswith(f"In effect: GitHub {REPO} only.")
    assert {x["reads"] for x in d["readers"]} == {"setting", "github"}


def test_selected_note_names_what_is_saved_but_not_in_effect(app, client):
    eff = f", in effect {REPO} in this release"
    for table, note in (
            ({"release_github_repo": FORK}, f"saved repository {FORK}{eff}"),
            ({"release_github_repo": "bad repo"},
             f"saved repository bad repo (not an owner/repo){eff}"),
            ({"release_local_url": "https://git.lan:3000"},
             "the local fields are incomplete, so the local source is not checked"),
            ({"release_source": "both", "release_github_repo": FORK,
              "release_local_repo": "o/r"},
             ("selected both, in effect github in this release; "
              f"saved repository {FORK}{eff}; "
              "the local fields are incomplete, so the local source is not checked")),
            ({"release_local_url": "http://git.lan", "release_local_repo": "o/r",
              "release_local_fingerprint": "ab" * 32},
             "the local fields do not pass the save's rules, so the local source is not checked")):
        _set_releases(app, table)
        assert client.get(GET).json()["selected_note"] == note, table
    _set_releases(app, None)
    assert client.get(GET).json()["selected_note"] == ""


def test_the_strict_admin_refusal_names_access_clients(app, client):
    for path in (CFG, CHECK):
        r = client.post(path, json={"release_order": "local"} if path == CFG else None)
        assert r.status_code == 403
        assert r.json()["error"].endswith(
            "needs an admin's sign-in or an admin-scoped key (with admin protection off, open "
            "Access → Clients and use an admin key in this browser)"), r.text


def test_release_sources_in_an_enrollment_answer_are_releases_effective(app, client,
                                                                       monkeypatch):
    """machines._release_sources is releases.effective(svc): with R5's shape monkeypatched and a
    last check of the saved certificate, the answer carries the SPKI pin describe() alone lacks."""
    monkeypatch.setattr(RS, "READERS_READY", True)
    monkeypatch.setattr(RS, "SAVE_ALLOWED", ("github", "both"))
    svc = _svc(app)
    _set_releases(app, {"release_source": "both", "release_order": "local", **LOCAL,
                        "release_local_fingerprint": FP_A})
    svc.db.kv_set(R.LAST_CHECK_KV, json.dumps({"local_cert_sha256": FP_A,
                                               "spki_sha256": "c3BraQ==", "sources": []}))
    _deployed(app)
    e = _enrol(client, _add_slot(client)["code"])
    assert e["release_sources"] == R.effective(svc) == client.get(OPEN).json()
    assert e["release_sources"]["sources"][0]["spki_sha256"] == "c3BraQ=="
    assert RS.describe(svc.config_store.config, __version__)["sources"][0]["spki_sha256"] == ""
    # a check of another certificate: no pin
    svc.db.kv_set(R.LAST_CHECK_KV, json.dumps({"local_cert_sha256": FP_B,
                                               "spki_sha256": "c3BraQ==", "sources": []}))
    e = _enrol(client, _add_slot_again(client)["code"])
    assert e["release_sources"] == R.effective(svc)
    assert e["release_sources"]["sources"][0]["spki_sha256"] == ""


def _add_slot_again(client):
    r = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                 "slot": "slot-4", "ip": "192.168.0.54"})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------- the card

@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_shows_r1_note_and_the_new_headings(tmp_path):
    from foundry_router.config import AppConfig
    text = R.note_of(AppConfig())
    d = _answer(r1_note=text + " <b>x</b>")
    out = _run(tmp_path, f"""
      const d = {json.dumps(d)}, d2 = {json.dumps(_answer())};
      process.stdout.write(JSON.stringify({{html: relCardHtml(d), plain: relCardHtml(d2)}}));""")
    html = out["html"]
    note = text.replace("'", "&#39;").replace('"', "&quot;")
    assert f'<div class="hint" id="rel-r1"><b>{note} &lt;b&gt;x&lt;/b&gt;</b></div>' in html
    assert 'id="rel-r1"' not in out["plain"]
    i = html.index("Follows this setting:")
    j = html.index("Reads GitHub only, whatever is saved here:")
    assert i < j
    assert "&lt;i&gt;install&lt;/i&gt;" in html[i:j]
    assert "installers &lt;script&gt;x()&lt;/script&gt;" in html[j:]
    assert "Still reads GitHub only" not in html and "Reads this setting in this release" not in html


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_shows_the_pin_only_for_the_saved_certificate(tmp_path):
    fp_colons = ":".join(["AB"] * 32)
    seen = {**CARD_CHECK, "local_cert_sha256": FP_A}
    other = {**CARD_CHECK, "local_cert_sha256": FP_B}
    none = {k: v for k, v in CARD_CHECK.items() if k != "local_cert_sha256"}
    d_seen = _answer(values={**_answer()["values"], "release_local_fingerprint": fp_colons},
                     check=seen)
    d_other = _answer(values={**_answer()["values"], "release_local_fingerprint": FP_A},
                      check=other)
    out = _run(tmp_path, f"""
      const seen = {json.dumps(seen)}, other = {json.dumps(other)}, none = {json.dumps(none)};
      process.stdout.write(JSON.stringify({{
        same: relCheckHtml(seen, "{FP_A}"), colons: relCheckHtml(seen, "{fp_colons}"),
        differs: relCheckHtml(seen, "{FP_B}"), empty: relCheckHtml(seen, ""),
        unsaved: relCheckHtml(none, "{FP_A}"), old: relCheckHtml(other),
        card_seen: relCardHtml({json.dumps(d_seen)}), card_other: relCardHtml({json.dumps(d_other)})}}));""")
    pin = "(SPKI SHA-256): <code>&lt;s&gt;pin&lt;/s&gt;</code>"
    assert pin in out["same"] and pin in out["colons"] and pin in out["card_seen"]
    for k in ("differs", "empty", "unsaved", "card_other"):
        assert "SPKI" not in out[k], k
        assert "certificate differs from the pin" in out[k]        # the rest still shown
    assert pin in out["old"]                    # no fingerprint passed: as before


def test_a_hand_edited_local_source_that_fails_the_rules_is_never_used(monkeypatch):
    """release_source._local re-checks the shapes the save checks (a hand edit, a later release)."""
    import types
    from foundry_router import release_source as RSM
    monkeypatch.setattr(RSM, "READERS_READY", True)
    monkeypatch.setattr(RSM, "SAVE_ALLOWED", ("github", "local", "both"))
    good = {"release_source": "both", "release_order": "local", "release_github_repo": REPO,
            "release_local_url": "https://git.lan:3000", "release_local_repo": "o/r",
            "release_local_fingerprint": "ab" * 32}
    cfg = lambda **kw: types.SimpleNamespace(releases=types.SimpleNamespace(**{**good, **kw}))
    assert [s.id for s in RSM.sources(cfg())] == ["local", "github"]
    for bad in ({"release_local_url": "http://git.lan"}, {"release_local_url": "https://git.lan/x;y"},
                {"release_local_repo": "o/r\n"}, {"release_local_repo": "o"},
                {"release_local_fingerprint": "ab" * 31}):
        assert [s.id for s in RSM.sources(cfg(**bad))] == ["github"], bad


# ------------------------------------------------------------------------- v0.181.357 last round

def test_the_change_alert_names_the_socket_peer_and_a_forwarding_header_as_claimed(app, client):
    """The caller is named by its socket's own address (never a forwarding header); a header is
    shown beside it as claimed."""
    _keys(app)
    _protect(app)
    r = client.post(CFG, headers={**ADMIN, "X-Forwarded-For": "10.9.9.9"},
                    json={"release_order": "local"})
    assert r.status_code == 200, r.text
    ev = _events(app)
    assert ev[-1]["d"]["actor"] == "adm357 from testclient (forwarded-for (claimed) 10.9.9.9)"
    assert "from testclient (forwarded-for (claimed) 10.9.9.9)" in _alerts(app)[-1]["detail"]
    r = client.post(CFG, headers=ADMIN, json={"release_order": "github"})
    assert _events(app)[-1]["d"]["actor"] == "adm357 from testclient"


def test_back_to_the_default_repo_from_a_hand_edit_needs_no_confirm(app, client):
    """A hand-edited repository (not in effect in R1) is put back to the default without D68's
    typed confirm: D68 guards leaving the default, not returning to it."""
    _keys(app)
    _protect(app)
    svc = _svc(app)

    def edit(raw):
        raw["releases"] = {"release_github_repo": FORK}
    svc.config_store.save(edit)
    r = client.post(CFG, headers=ADMIN, json={"release_github_repo": REPO})
    assert r.status_code == 200, r.text
    assert "releases" not in svc.config_store.raw


def test_the_deadline_covers_the_body_read(monkeypatch):
    """A server trickling its body past the deadline is cut off (one socket read at a time)."""
    now = [100.0]
    reads = []

    class Resp:
        status = 200

        def getheader(self, h):
            return None

        def read1(self, n):
            reads.append(n)
            now[0] += 10.0
            return b"x"

    class Conn:
        spki = ""

        def __init__(self, host, port, fp, timeout):
            pass

        def request(self, method, path, headers=None):
            pass

        def getresponse(self):
            return Resp()

        def close(self):
            pass
    monkeypatch.setattr(R, "_pinned_class", lambda: Conn)
    monkeypatch.setattr(R, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    r = R.pinned_get("https://git.lan:3000/x", FP_A, timeout=15.0)
    assert r == {"error": "unreachable", "detail": "no answer within the time allowed"}
    assert len(reads) == 4          # reads at 100, 110, 120, 130; at 140 the deadline (130) is past


def test_spki_der_keeps_each_element_inside_its_parent():
    """An element whose length runs past its parent's end (tbsCertificate) is refused even when
    the whole buffer is longer."""
    der, _ = _built_cert("ec")
    s, e = R._tlv(der, 0)
    ts, te = R._tlv(der, s, e)
    i = ts
    if der[i] == 0xA0:
        i = R._tlv(der, i, te)[1]
    for _ in range(5):              # to the SubjectPublicKeyInfo
        i = R._tlv(der, i, te)[1]
    spki_start = i
    assert R.spki_der(der) == der[spki_start:R._tlv(der, spki_start, te)[1]]
    with pytest.raises(ValueError):
        R._tlv(der, spki_start, spki_start + 3)
