"""v0.181.365 (phase 8 R2b, D66): the release key is pinned.

The shipped constants: the same key and the same first signed release in every installer, in the router's update helper and in
foundry_platform/sshsig.py, the fingerprint Victor's public line has, and scripts that differ from
the tested ones (tests with throwaway keys pinned in a copy) in nothing but those two lines. Then the
shipped installers, the client and the router's Check sources with a release that is not signed, is
signed by another key, or is older: none goes on. No test can make a good signature by the real key
(its private half is not here), so the good path is tested with throwaway keys in the other files."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from foundry_client import release_git as RG
from foundry_client import release_source as CS
from foundry_platform import sshsig
from foundry_router import __version__
from foundry_router import release_source as RS
from foundry_router import releases as R
from tests.release_key import FINGERPRINT, KEY, PS1, SH, SINCE, unpinned
from tests.test_installer_sig_sh_r2a_v358 import (BASH, KINDS, OK_LINE, SCRIPTS, _stopped, _went_on, keys,
                                                  needs_bash, run, sums_for)
from tests.test_releases_r1_v357 import ADMIN, CHECK, GET, _github_urls, _inject, _keys
from tests.test_releases_sig_r2a_v358 import (SUMS, _check_alerts, _checked, _gh, _signed)

ROOT = Path(__file__).resolve().parents[1]
assert keys                                                       # the fixture


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def _shipped(rel: str) -> str:
    return (ROOT / rel).read_bytes().decode("utf-8")


# ----------------------------------------------------------------------------- the constants

def test_the_key_is_the_one_victor_was_given():
    assert sshsig.RELEASE_SIGNERS == (KEY,) and sshsig.SIGS_FROM == SINCE
    assert sshsig.fingerprint(sshsig.signer_blob(KEY)) == FINGERPRINT
    assert _ver(SINCE) <= _ver(__version__)                       # this release is signed itself
    doc = (ROOT / "docs" / "RELEASE_SIGNING.md").read_text(encoding="utf-8")
    assert " ".join(KEY.split()[:2]) in doc and FINGERPRINT in doc


@pytest.mark.parametrize("rel", sorted(SH.values()))
def test_every_sh_installer_pins_it(rel):
    t = _shipped(rel)
    assert re.findall(r"^RELEASE_SIGNERS=.*$", t, re.M) == [f"RELEASE_SIGNERS='{KEY}'"]
    assert re.findall(r"^SIGS_FROM=.*$", t, re.M) == [f"SIGS_FROM='{SINCE}'"]
    # the tested text with the key put in is the shipped text, byte for byte
    assert unpinned(t).replace("\nRELEASE_SIGNERS=''\nSIGS_FROM=''\n",
                               f"\nRELEASE_SIGNERS='{KEY}'\nSIGS_FROM='{SINCE}'\n") == t


@pytest.mark.parametrize("rel", sorted(PS1.values()))
def test_both_ps1_installers_pin_it(rel):
    t = _shipped(rel)
    assert re.findall(r"^\$ReleaseSigners = .*$", t, re.M) == [f'$ReleaseSigners = @("{KEY}")']
    assert re.findall(r"^\$SigsFrom = .*$", t, re.M) == [f'$SigsFrom = "{SINCE}"']
    assert unpinned(t).replace('\n$ReleaseSigners = @()\n$SigsFrom = ""\n',
                               f'\n$ReleaseSigners = @("{KEY}")\n$SigsFrom = "{SINCE}"\n') == t


def test_no_other_file_has_a_key_list_of_its_own():
    found = set()
    for top in ("install", "contrib", "packaging", "foundry_client", "foundry_router",
                "foundry_coordinator", "foundry_platform"):
        for p in (ROOT / top).rglob("*"):
            if p.suffix in (".sh", ".ps1", ".py") and p.is_file() and re.search(
                    r"^(RELEASE_SIGNERS|\$ReleaseSigners)\b.*=", p.read_text(encoding="utf-8", errors="replace"),
                    re.M):
                found.add(p.relative_to(ROOT).as_posix())
    assert found == set(SH.values()) | set(PS1.values()) | {"foundry_platform/sshsig.py"}


# ----------------------------------------------------------------------------- the shipped installers

@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_the_shipped_installers_take_only_the_release_keys_signature(tmp_path, keys, kind):
    text, rv = _shipped(SCRIPTS[kind]), "0.181.999"     # a later release (git-server.sh: not its own)
    sums = sums_for(kind, rv=rv)
    # signed by another key, also one the environment names
    for env in ({}, {"RELEASE_SIGNERS": keys.release, "SIGS_FROM": "9.9.9"}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
        r = run(tmp_path, kind, text=text, rv=rv, sums=sums, sig=keys.sign(sums), **env)
        _stopped(r, f"v{rv}'s SHA256SUMS is not signed by the release key")
        assert r.sig_fetches == 1
    # not signed
    r = run(tmp_path, kind, text=text, rv=rv, sums=sums)
    _stopped(r, f"v{rv}'s SHA256SUMS is not signed, or its signature could not be read")
    # a router at the release before
    r = run(tmp_path, kind, text=text, rv="0.181.363", sums=sums_for(kind, rv="0.181.363"))
    _stopped(r, f"v0.181.363 is older than v{SINCE}, the first signed release")
    assert r.sig_fetches == 0
    r = run(tmp_path, kind, text=text, rv="0.181.363", sums=sums_for(kind, rv="0.181.363"),
            FOUNDRY_ALLOW_UNVERIFIED="1")
    _went_on(r)
    assert OK_LINE.format(rv="0.181.363") not in r.text and "NOT VERIFIED" in r.text


# ----------------------------------------------------------------------------- the client

GITHUB = CS.Source("github", "github", CS.DEFAULT_REPO)
LAN = CS.Source("local", "forgejo", "o/r", host="https://git.lan", cert_sha256="ab" * 32)
SHA = "c0ffee" + "0" * 34


def _client_reads(monkeypatch, files: dict) -> list:
    seen = []

    def read(src, url, *a, **kw):
        seen.append(url)
        body = files.get(url.rsplit("/", 1)[1])
        return (404, b"") if body is None else (200, body)
    monkeypatch.setattr(CS, "read", read)
    return seen


@pytest.mark.parametrize("who", [(GITHUB,), (GITHUB, LAN), (LAN,)])
def test_the_client_needs_the_release_keys_signature(monkeypatch, who):
    text = f"{'1' * 64}  install/slot.ps1\n@release  {SINCE}\n@file  SHA256SUMS\n@commit  {SHA}\n"
    sig = _signed(text)["text"].encode()
    _client_reads(monkeypatch, {"SHA256SUMS": text.encode(), "SHA256SUMS.sig": sig})
    with pytest.raises(RG.ReleaseError, match="signed by a key that is not the pinned release key"):
        RG.signed(list(who), list(who), f"v{SINCE}", SHA)
    _client_reads(monkeypatch, {"SHA256SUMS": text.encode()})
    with pytest.raises(RG.ReleaseError, match="no SHA256SUMS.sig yet") as e:
        RG.signed(list(who), list(who), f"v{SINCE}", SHA)
    assert e.value.retry                                          # the .sig may still be coming


def test_the_client_before_the_first_signed_release(monkeypatch):
    seen = _client_reads(monkeypatch, {})
    for who in ([GITHUB], [LAN], [GITHUB, LAN]):
        with pytest.raises(RG.ReleaseError, match=f"v0.181.363 is older than v{SINCE}") as e:
            RG.signed([GITHUB, LAN], who, "v0.181.363", SHA)
        assert not e.value.retry
    assert seen == []


# ----------------------------------------------------------------------------- the router

def _svc(app):
    return app.state.services


def test_check_sources_says_a_release_that_must_be_signed_is_not(app, client, monkeypatch):
    _keys(app)
    _inject(monkeypatch, _gh(None), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["result"], s["sig"]) == ("ok", "missing")
    assert s["sig_reason"] == f"no SHA256SUMS.sig, and releases from v{SINCE} on must be signed"
    ev = _checked(app)[-1]
    assert ev["level"] == "warning" and "signature is missing" in ev["d"]["problems"][0]
    a, = _check_alerts(app)
    assert "Every installer refuses a release without a signed SHA256SUMS" in json.dumps(dict(a), default=str)
    assert "changed after signing" not in json.dumps(dict(a), default=str)
    assert client.get(GET, headers=ADMIN).json()["check"]["sources"][0]["sig"] == "missing"


def test_check_sources_without_the_sums_file_is_a_problem_too(app, client, monkeypatch):
    """A release whose signing failed publishes neither SHA256SUMS nor the .sig."""
    _keys(app)
    gs, gt, _ = _github_urls()
    _inject(monkeypatch, {**_gh(None), gs: {"status": 404, "text": "Not Found"}, gt: {"status": 200, "text": "{}"}}, {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert s["result"] == "no_sums"
    ev = _checked(app)[-1]
    assert ev["level"] == "warning" and "has no SHA256SUMS for v" in ev["d"]["problems"][0]
    a, = _check_alerts(app)
    a = json.dumps(dict(a), default=str)
    assert "release workflow's tests and sums jobs" in a and "changed after signing" not in a


def test_check_sources_without_a_release_page_on_github_is_a_problem_too(app, client, monkeypatch):
    """The workflow stopped before it made the release page: the tag is there, the release is not."""
    _keys(app)
    gs, gt, _ = _github_urls()
    gone = {"status": 404, "text": "Not Found"}
    _inject(monkeypatch, {**_gh(None), gs: gone, gt: gone}, {})
    assert client.post(CHECK, headers=ADMIN).json()["sources"][0]["result"] == "no_release"
    ev = _checked(app)[-1]
    assert ev["level"] == "warning" and "the github source has no release v" in ev["d"]["problems"][0]
    a, = _check_alerts(app)
    assert "release workflow's tests and sums jobs" in json.dumps(dict(a), default=str)


def test_a_release_the_lan_copy_does_not_have_yet_is_no_problem(app):
    """Copy now has not run for it: the machines use GitHub then."""
    srcs = [{"id": "github", "kind": "github", "result": "ok", "sig": "valid"},
            {"id": "local", "kind": "forgejo", "result": "no_release"}]
    # GitHub's own problem is told, and goes once GitHub is right again, copy or no copy
    bad = [{"id": "github", "kind": "github", "result": "ok", "sig": "missing"}, srcs[1]]
    R.note_check(_svc(app), {"release": SINCE, "sources": bad})
    a, = _check_alerts(app)
    assert a["status"] == "new"
    R.note_check(_svc(app), {"release": SINCE, "sources": srcs})
    assert _checked(app)[-1]["level"] == "info"
    assert [x["status"] for x in _check_alerts(app)] == ["resolved"]


def test_a_check_that_read_nothing_clears_no_alert(app, client, monkeypatch):
    _keys(app)
    _inject(monkeypatch, _gh(None), {})
    client.post(CHECK, headers=ADMIN)
    a, = _check_alerts(app)
    assert dict(a)["status"] == "new"
    for routes in ({k: {"status": 503, "text": ""} for k in _gh(None)}, _gh({"status": 503, "text": ""})):
        _inject(monkeypatch, routes, {})                          # GitHub away; then only its .sig
        s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
        assert s["result"] == "unreachable" or s["sig"] == "unreachable"
        assert [dict(x)["status"] for x in _check_alerts(app)] == ["new"]


def test_check_sources_refuses_another_keys_signature(app, client, monkeypatch):
    _keys(app)
    _inject(monkeypatch, _gh(_signed(SUMS)), {})
    s = client.post(CHECK, headers=ADMIN).json()["sources"][0]
    assert (s["sig"], s["sig_reason"]) == ("invalid", "signed by a key that is not the pinned release key")


@pytest.mark.parametrize("release,must", [(SINCE, True), ("0.181.363", False), ("0.182.0", True), ("1.0.0", True),
                                          ("0.99.999", False), ("main", False), ("", False)])
def test_which_releases_must_be_signed(release, must):
    assert RS.must_be_signed(release) is must


def test_the_card_says_what_both_does_now(app):
    _keys(app)
    note = R.note_of(_svc(app).config_store.config)
    assert "an enrolled machine can update from the LAN copy when the release is signed" in note
    assert "does not help yet" not in note


# ----------------------------------------------------------------------------- the signing script

@needs_bash
def test_the_signing_script_finds_the_pinned_key_in_the_shipped_file():
    """Its own two lines, with the real public key: the one key the release job may sign with."""
    src = _shipped("packaging/sign-sums.sh")
    line, = re.findall(r"^if ! (sed -n .*) > /dev/null; then$", src, re.M)
    pub = " ".join(KEY.split()[:2])
    for p, rc in ((pub, 0), (pub[:-1] + "W", 1), ("foundry-release", 1)):
        r = subprocess.run([BASH, "-c", "set -euo pipefail; " + line], capture_output=True, cwd=ROOT, timeout=60,
                           env={**os.environ, "pub": p, "pins": "foundry_platform/sshsig.py"})
        assert r.returncode == rc, (p, r.stderr)
