"""v0.181.358 (phase 8 R2a, D66): Fleet → Setup → Releases → Check sources reads each source's
SHA256SUMS.sig.

Through POST /admin/api/releases/check with stand-in fetchers (and the real pinned fetcher against
a local TLS server): each source's check fetches SHA256SUMS.sig beside SHA256SUMS (GitHub through
the GitHub fetcher, the local source through the pinned one) and reports `sig` (none, unreachable,
valid, unpinned, invalid, bad_format), `sig_key` and `sig_reason`. invalid and bad_format are
problems (a warning event and a warning alert naming the source); unpinned, none and unreachable
are not in R2a. A pin mismatch on the .sig fetch is the source's pin mismatch. No .sig is fetched
when there is no SHA256SUMS. A SHA256SUMS with an `@commit` line is parsed and compared like the
other entries. The card's check table shows a Signature row per source, escaped (through node).
"""
import json
import re

import pytest

from foundry_platform import sshsig
from foundry_router import __version__
from foundry_router import release_source as RS
from foundry_router import releases as R
from tests.test_releases_card_r1_v357 import NODE, _run
from tests.test_releases_r1_v357 import (ADMIN, CHECK, FP_A, GET, LATEST, _github_urls, _inject,
                                         _keys, _local_urls, _protect, _save_local)
from tests.test_releases_r1_v357 import tls_server  # noqa: F401  (the fixture)
from tests.test_sshsig_r2a_v358 import py_key, py_sign
from tests.release_key import no_release_key  # noqa: F401  (a fixture)

# what came before v0.181.365: no release key pinned
pytestmark = pytest.mark.usefixtures("no_release_key")

COMMIT = "c0ffee" + "0" * 34
SUMS = (f"{'1' * 64}  install/slot.ps1\n{'2' * 64}  install/pins.env\n"
        f"{'3' * 64}  install/router.sh\n@release  {__version__}\n@file  SHA256SUMS\n"
        f"@commit  {COMMIT}\n")
CHECKED = "release_source_checked"


def _svc(app):
    return app.state.services


def _checked(app):
    rows = _svc(app).db.query("SELECT * FROM event_log WHERE source=? ORDER BY id", (CHECKED,))
    return [{**r, "d": json.loads(r["detail"])} for r in rows]


def _check_alerts(app):
    return _svc(app).db.query("SELECT * FROM cc_alerts WHERE dedupe_key LIKE "
                              "'release_source_check:%' ORDER BY created_ts")


def _sig_url(url: str) -> str:
    assert url.endswith("/SHA256SUMS")
    return url + ".sig"


def _gh(sig=None, sums=SUMS):
    gs, gt, gl = _github_urls()
    routes = {gs: {"status": 200, "text": sums}, gl: {"status": 200, "text": LATEST}}
    if sig is not None:
        routes[_sig_url(gs)] = sig
    return routes


KEY = py_key()
OTHER = py_key()


def _signed(text=SUMS, key=KEY, **kw):
    return {"status": 200, "text": py_sign(key[0], key[1], text.encode("utf-8"), **kw)}


# ------------------------------------------------------------------------- the sig states

def test_the_sig_url_sits_beside_sha256sums():
    g = RS.Source("github", "github", "Vipast82/foundry-router")
    assert g.sig_url("1.2.3") == ("https://github.com/Vipast82/foundry-router/releases/download/"
                                  "v1.2.3/SHA256SUMS.sig")
    lo = RS.Source("local", "forgejo", "o/r", host="https://git.lan:3000")
    assert lo.sig_url("1.2.3") == "https://git.lan:3000/o/r/releases/download/v1.2.3/SHA256SUMS.sig"
    assert RS.SIG_STATES == ("none", "missing", "unreachable", "valid", "unpinned", "invalid",
                             "bad_format")
    assert RS.SIG_PROBLEMS == ("missing", "invalid", "bad_format")


def test_a_good_signature_reads_unpinned_with_its_key_and_is_no_problem(app, client, monkeypatch):
    _keys(app)
    gs, gt, gl = _github_urls()
    calls = _inject(monkeypatch, _gh(_signed()), {})
    d = client.post(CHECK, headers=ADMIN).json()
    s = d["sources"][0]
    assert s["result"] == "ok" and s["paths"] == 3                # @commit is not a path
    assert s["sig"] == "unpinned" and s["sig_key"] == sshsig.fingerprint(KEY[1])
    assert s["sig_reason"] == "the signature verifies, but no release key is pinned"
    assert calls["github"] == [gs, _sig_url(gs), gl]
    ev = _checked(app)
    assert ev[-1]["level"] == "info"
    assert ev[-1]["d"]["results"] == ["github: ok (signature unpinned)"]
    assert ev[-1]["d"]["problems"] == []
    assert not _check_alerts(app)
    # stored with the last check, and shown by the admin view
    assert R.last_check(_svc(app))["sources"][0]["sig_key"] == s["sig_key"]
    assert client.get(GET, headers=ADMIN).json()["check"]["sources"][0]["sig"] == "unpinned"


def test_a_pinned_key_reads_valid_and_another_pinned_key_invalid(app, client, monkeypatch):
    _keys(app)
    _inject(monkeypatch, _gh(_signed()), {})
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", (KEY[2],))
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["sig"], s["sig_reason"]) == ("valid", "signed by the release key")
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", (OTHER[2],))
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["sig"] == "invalid" and s["sig_key"] == sshsig.fingerprint(KEY[1])
    assert _checked(app)[-1]["level"] == "warning"


@pytest.mark.parametrize("sig,want,reason", [
    (None, "none", "no SHA256SUMS.sig in the release"),
    ({"status": 404, "text": "Not Found"}, "none", "no SHA256SUMS.sig in the release"),
    ({"error": "unreachable", "detail": "ConnectError: refused"}, "unreachable",
     "ConnectError: refused"),
    ({"status": 500, "text": "oops"}, "unreachable", "HTTP 500"),
    ({"status": 429, "text": "rate limited"}, "unreachable", "HTTP 429"),
])
def test_no_sig_or_an_unreadable_one_is_no_problem_in_r2a(app, client, monkeypatch, sig, want,
                                                          reason):
    _keys(app)
    _inject(monkeypatch, _gh(sig), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["result"], s["sig"], s["sig_key"], s["sig_reason"]) == ("ok", want, "", reason)
    ev = _checked(app)[-1]
    assert ev["level"] == "info" and ev["d"]["problems"] == []
    assert ev["d"]["results"] == (["github: ok"] if want == "none"
                                  else ["github: ok (signature unreachable)"])
    assert not _check_alerts(app)


def test_a_signature_that_does_not_verify_is_a_warning_and_an_alert(app, client, monkeypatch):
    _keys(app)
    # signed over other bytes (here: the same lines with CRLF; the exact bytes count)
    _inject(monkeypatch, _gh(_signed(SUMS.replace("\n", "\r\n"))), {})
    d = client.post(CHECK, headers=ADMIN).json()
    s = d["sources"][0]
    fp = sshsig.fingerprint(KEY[1])
    assert (s["sig"], s["sig_key"], s["sig_reason"]) == ("invalid", fp,
                                                         "the signature does not verify")
    ev = _checked(app)[-1]
    assert ev["level"] == "warning"
    want = (f"the github source's SHA256SUMS signature is invalid (the signature does not "
            f"verify; key {fp})")
    assert ev["d"]["problems"] == [want]
    assert ev["d"]["results"] == ["github: ok (signature invalid)"]
    al = _check_alerts(app)
    assert len(al) == 1 and al[0]["severity"] == "warning" and al[0]["kind"] == "release_source"
    assert al[0]["title"] == ("release source check: " + want)[:300]
    assert "install nothing from that source until it is explained" in al[0]["detail"]
    assert "Compare the certificate" not in al[0]["detail"]
    # another namespace: invalid too
    _inject(monkeypatch, _gh(_signed(ns="file")), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["sig"] == "invalid" and "namespace 'file'" in s["sig_reason"]
    # a clean check (a good signature, unpinned) resolves the check alerts
    _inject(monkeypatch, _gh(_signed()), {})
    client.post(CHECK, headers=ADMIN)
    assert {a["status"] for a in _check_alerts(app)} == {"resolved"}


def test_an_unreadable_signature_is_bad_format_and_a_problem(app, client, monkeypatch):
    _keys(app)
    for text in ("<html>not a signature</html>", sshsig.BEGIN + "\nAAAA\n" + sshsig.END,
                 "x" * 20000):
        _inject(monkeypatch, _gh({"status": 200, "text": text}), {})
        s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
        assert s["sig"] == "bad_format" and s["sig_key"] == "" and s["sig_reason"]
        ev = _checked(app)[-1]
        assert ev["level"] == "warning"
        assert ev["d"]["problems"] == [
            f"the github source's SHA256SUMS signature is bad_format ({s['sig_reason']})"]
    assert _check_alerts(app)


def test_no_sig_is_fetched_without_sha256sums(app, client, monkeypatch):
    _keys(app)
    gs, gt, gl = _github_urls()
    calls = _inject(monkeypatch, {gs: {"status": 404, "text": "Not Found"},
                                  gt: {"status": 200, "text": "{}"},
                                  gl: {"status": 200, "text": LATEST}}, {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "no_sums" and "sig" not in s
    assert _sig_url(gs) not in calls["github"]


@pytest.mark.parametrize("change", [
    lambda t: t.replace(f"@release  {__version__}\n", ""),
    lambda t: t.replace("@file  SHA256SUMS\n", ""),
    lambda t: t.replace(f"@release  {__version__}", "@release  0.181.1"),
    lambda t: t.replace("@file  SHA256SUMS", "@file  ASSETS.SHA256SUMS"),
    lambda t: t.replace("@file  SHA256SUMS", "@file  sha256sums"),
    lambda t: t + f"@release  {__version__}\n",                 # twice
    lambda t: t.replace(f"@release  {__version__}\n", "@release  0.181.1\n")
               + f"@release  {__version__}\n",
])
def test_a_signature_counts_only_for_this_release_and_file(app, client, monkeypatch, change):
    """A good signature over a SHA256SUMS that does not name this release and SHA256SUMS (once
    each) reads invalid: a signed file of another release or of the assets served in its place."""
    _keys(app)
    text = change(SUMS)
    _inject(monkeypatch, _gh(_signed(text), sums=text), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["result"], s["sig"], s["sig_reason"]) == ("ok", "invalid", RS.SIGNED_FOR_OTHER)
    assert s["sig_key"] == sshsig.fingerprint(KEY[1])
    ev = _checked(app)[-1]
    assert ev["level"] == "warning" and RS.SIGNED_FOR_OTHER in ev["d"]["problems"][0]
    # also with the release key pinned: never valid
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", (KEY[2],))
    assert client.post(CHECK, headers=ADMIN).json()["sources"][0]["sig"] == "invalid"


def test_a_sha256sums_without_the_lines_and_without_a_sig_is_unaffected(app, client, monkeypatch):
    _keys(app)
    old = SUMS.replace(f"@release  {__version__}\n@file  SHA256SUMS\n", "")
    _inject(monkeypatch, _gh(None, sums=old), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["result"], s["sig"]) == ("ok", "none")
    assert _checked(app)[-1]["level"] == "info" and not _check_alerts(app)
    # a signature that does not verify still says so (not "another release")
    _inject(monkeypatch, _gh(_signed(old + "x"), sums=old), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["sig"], s["sig_reason"]) == ("invalid", "the signature does not verify")


# ------------------------------------------------------------------------- the local source

def test_the_local_source_reads_its_sig_through_the_pinned_fetch(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    ls, lt, ll = _local_urls()
    lo = {ls: {"status": 200, "text": SUMS}, _sig_url(ls): {"status": 200, "text": "garbage"},
          ll: {"status": 200, "text": LATEST}}
    calls = _inject(monkeypatch, _gh(_signed()), lo)
    d = client.post(CHECK, headers=ADMIN).json()
    g, lc = d["sources"]
    assert (g["sig"], lc["sig"]) == ("unpinned", "bad_format")
    assert calls["local"] == [ls, _sig_url(ls), ll] and set(calls["fps"]) == {FP_A}
    assert d["sums_equal"] is True and d["latest_equal"] is True
    ev = _checked(app)[-1]
    assert ev["level"] == "warning"
    assert ev["d"]["results"] == ["github: ok (signature unpinned)",
                                  "local: ok (signature bad_format)"]
    assert [p.split(" source's")[0] for p in ev["d"]["problems"]] == ["the local"]
    # a pin mismatch on the .sig fetch is the source's pin mismatch (nothing compared)
    lo[_sig_url(ls)] = {"error": "pin_mismatch", "detail": "the certificate changed mid-check"}
    d = client.post(CHECK, headers=ADMIN).json()
    lc = d["sources"][1]
    assert lc["result"] == "pin_mismatch" and lc["detail"] == "the certificate changed mid-check"
    assert "sig" not in lc and "sums_equal" not in d
    assert "the local source's certificate differs" in _checked(app)[-1]["d"]["problems"][0]


def test_the_check_through_the_real_pinned_fetcher_reads_the_sig(app, client, monkeypatch,
                                                                 tls_server):  # noqa: F811
    _keys(app)
    s = tls_server
    repo = "victor/foundry"
    base = f"/{repo}/releases/download/v{__version__}/"
    s["pages"][base + "SHA256SUMS"] = SUMS
    s["pages"][base + "SHA256SUMS.sig"] = _signed()["text"]
    s["pages"][f"/api/v1/repos/{repo}/releases/latest"] = LATEST
    # GitHub: a stand-in with no .sig; the local source: the real pinned fetcher
    monkeypatch.setattr(R, "fetchers", lambda: (_gh_fetch(_gh()), _real_pinned))
    _protect(app)
    r = client.post("/admin/api/config/releases", headers=ADMIN, json={
        "release_local_url": s["url"], "release_local_repo": repo,
        "release_local_fingerprint": s["fp"]})
    assert r.status_code == 200, r.text
    d = client.post(CHECK, headers=ADMIN).json()
    g, lc = d["sources"]
    assert (g["result"], lc["result"]) == ("ok", "ok")
    assert g["sig"] == "none"
    assert lc["sig"] == "unpinned" and lc["sig_key"] == sshsig.fingerprint(KEY[1])
    # the local server serves a signature over other bytes: invalid, a warning
    s["pages"][base + "SHA256SUMS.sig"] = _signed(SUMS + "\n")["text"]
    d = client.post(CHECK, headers=ADMIN).json()
    assert d["sources"][1]["sig"] == "invalid" and _checked(app)[-1]["level"] == "warning"


def _gh_fetch(routes):
    async def fetch(url):
        return routes.get(url) or {"status": 404, "text": "not found"}
    return fetch


async def _real_pinned(url, fp):
    import asyncio
    return await asyncio.to_thread(R.pinned_get, url, fp)


# ------------------------------------------------------------------------- the @commit line

def test_an_at_commit_line_is_parsed_and_compared():
    parsed = RS.parse_sums(SUMS)
    assert parsed["@commit"] == COMMIT and parsed["install/router.sh"] == "3" * 64
    assert parsed["@release"] == __version__ and len(parsed) == 6
    # CRLF, the binary star and upper-case hex read the same
    assert RS.parse_sums(SUMS.replace("\n", "\r\n").replace("  i", " *i")
                         .replace(COMMIT, COMMIT.upper())) == parsed
    assert RS.compare_sums(SUMS, SUMS.replace("\n", "\r\n")) == (True, [])
    other = SUMS.replace(COMMIT, "d" * 40)
    assert RS.compare_sums(SUMS, other) == (False, ["@commit"])
    assert RS.compare_sums(SUMS, SUMS.replace(f"@commit  {COMMIT}\n", "")) == (False, ["@commit"])


def test_two_sources_with_different_commits_differ(app, client, monkeypatch):
    _keys(app)
    _save_local(app, client)
    ls, lt, ll = _local_urls()
    other = SUMS.replace(COMMIT, "d" * 40)
    _inject(monkeypatch, _gh(_signed()), {ls: {"status": 200, "text": other},
                                          _sig_url(ls): _signed(other),
                                          ll: {"status": 200, "text": LATEST}})
    d = client.post(CHECK, headers=ADMIN).json()
    assert [x["sig"] for x in d["sources"]] == ["unpinned", "unpinned"]
    assert d["sums_equal"] is False and d["differing"] == ["@commit"]
    assert _checked(app)[-1]["d"]["problems"] == ["the two sources' SHA256SUMS differ (@commit)"]


# ------------------------------------------------------------------------- the card

HOSTILE = '"><img src=x onerror=alert(9)>'


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_shows_a_signature_row_per_source_escaped(tmp_path):
    base = {"id": "github", "kind": "github", "repo": "Vipast82/foundry-router",
            "release": "0.181.358", "latest": "v0.181.358", "result": "ok", "paths": 12}
    states = {
        "valid": {"sig": "valid", "sig_key": "SHA256:" + HOSTILE, "sig_reason": "signed by the release key"},
        "unpinned": {"sig": "unpinned", "sig_key": "SHA256:abc<b>", "sig_reason": "no key <i>pinned</i>"},
        "invalid": {"sig": "invalid", "sig_key": "SHA256:" + HOSTILE, "sig_reason": "does not verify " + HOSTILE},
        "bad_format": {"sig": "bad_format", "sig_key": "", "sig_reason": "<script>x()</script>"},
        "unreachable": {"sig": "unreachable", "sig_key": "", "sig_reason": "HTTP 500"},
        "none": {"sig": "none", "sig_key": "", "sig_reason": "no SHA256SUMS.sig in the release"},
        "odd": {"sig": HOSTILE, "sig_key": "", "sig_reason": ""},
        "nosig": {},
    }
    checks = {k: {"ts": 1797595200, "release": "0.181.358",
                  "sources": [{**base, **v}, {**base, "id": "local", **v}]}
              for k, v in states.items()}
    out = _run(tmp_path, f"""
      const checks = {json.dumps(checks)};
      const res = {{}};
      for (const [k, c] of Object.entries(checks)) res[k] = relCheckHtml(c);
      process.stdout.write(JSON.stringify(res));""")
    for k, html in out.items():
        for raw in ("<img", "<script", "abc<b>", "<i>"):
            assert raw not in html, (k, raw)
        rows = re.findall(r'<tr class="rel-sig">(.*?)</tr>', html, re.S)
        assert len(rows) == (0 if k == "nosig" else 2), k
        assert len(re.findall(r"<tr><td.*?</tr>", html, re.S)) == 2           # the source rows
        for r in rows:
            assert r.startswith('<td class="nw">Signature</td><td colspan="4">'), r
    esc_h = "&quot;&gt;&lt;img src=x onerror=alert(9)&gt;"
    assert f'<span class="pill ok">signed by the release key (SHA256:{esc_h})</span>' in out["valid"]
    assert ('<span class="pill warn">signed by SHA256:abc&lt;b&gt; (no key pinned yet)</span> '
            'no key &lt;i&gt;pinned&lt;/i&gt;') in out["unpinned"]
    assert '<span class="pill bad">signature does not verify</span>' in out["invalid"]
    assert f"does not verify {esc_h}; key SHA256:{esc_h}" in out["invalid"]
    assert ('<span class="pill bad">signature unreadable</span> '
            '&lt;script&gt;x()&lt;/script&gt;') in out["bad_format"]
    assert '<span class="pill warn">could not be read</span> HTTP 500' in out["unreachable"]
    assert '<span class="pill warn">not signed</span>' in out["none"]
    assert f'<span class="pill warn">{esc_h}</span>' in out["odd"]
    # the signature row follows its source's row
    h = out["invalid"]
    assert h.index("<b>github</b>") < h.index('class="rel-sig"') < h.index("<b>local</b>")
