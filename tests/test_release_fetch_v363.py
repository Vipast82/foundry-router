"""v0.181.363 (phase 8 R5b): install/release-fetch.py, the block every installer carries to read
Foundry at a release from the router's release sources.

It runs here as the installers run it: its own command line, the list on stdin, real git. The LAN
copy is a TLS server on 127.0.0.1 with a throwaway certificate, behind the read account's name and
token; "GitHub" is a plain http server there, put into a COPY of the block through its GITHUB
line. A sitecustomize in the test's folder records every command the block starts. The signing keys
are made by ssh-keygen in pytest's temp folder."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.client.test_release_source_r4_v361 import (BASIC, GH_REPO, LAN_REPO, TOKEN, USER, Web,
                                                      cert)
from tests.test_installer_sig_sh_r2a_v358 import SSHKG, Keys

ROOT = Path(__file__).resolve().parents[1]
BLOCK = ROOT / "install" / "release-fetch.py"
REL, OLD = "0.181.9400", "0.181.9399"
SHELLS = ("install/workstation.sh", "contrib/studio-slot/proxmox/setup-host.sh",
          "contrib/studio-slot/proxmox/foundry-slot.sh")
needs_keygen = pytest.mark.skipif(not SSHKG, reason="no ssh-keygen")

# records the argv of every child process; OLD_GIT=1: git says it is 2.30
SITE = r'''
import os, subprocess, sys
def hook(event, args):
    if event == "subprocess.Popen":
        with open(os.environ["SEEN"], "a", encoding="utf-8") as f:
            f.write(repr(args[1]) + "\n")
sys.addaudithook(hook)
if os.environ.get("OLD_GIT"):
    real = subprocess.run
    def run(cmd, *a, **kw):
        if cmd[-1] == "version":
            return subprocess.CompletedProcess(cmd, 0, b"git version 2.30.2\n")
        return real(cmd, *a, **kw)
    subprocess.run = run
'''


def git(repo, *args, env=None) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


def make_work(folder: Path, files: dict | None = None) -> Path:
    """main: v0.181.9399, v0.181.9400 (an annotated tag), then one commit more."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    for path, text in (files or {}).items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(text.encode())
    for n, tag in enumerate((["tag", f"v{OLD}"], ["tag", "-a", "-m", "r", f"v{REL}"], None)):
        (folder / "f").write_text(str(n), encoding="utf-8")
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", f"c{n}")
        if tag:
            git(folder, *tag)
    return folder


def publish(work: Path, web: Web, repo: str) -> Path:
    bare = web.root / f"{repo}.git"
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(work, "push", "-q", "--force", str(bare), "+refs/heads/main:refs/heads/main",
        "+refs/tags/*:refs/tags/*")
    git(bare, "update-server-info")
    return bare


def sums(commit: str, rel: str = REL) -> list:
    return [f"{'1' * 64}  install/workstation.sh", f"@release  {rel}", "@file  SHA256SUMS",
            f"@commit  {commit}"]


class World:
    def __init__(self, tmp: Path, files: dict | None = None):
        self.tmp = tmp
        self.pem, self.pin = cert(tmp, "lan")
        self.gh, self.lan = Web(tmp / "ghroot"), Web(tmp / "lanroot", self.pem, need=BASIC)
        self.work = make_work(tmp / "work", files)
        publish(self.work, self.gh, GH_REPO)
        publish(self.work, self.lan, LAN_REPO)
        self.commit = git(self.work, "rev-parse", f"v{REL}^{{commit}}")
        self.block = tmp / "release-fetch.py"
        t = BLOCK.read_text(encoding="utf-8")
        assert t.count('\nGITHUB = "https://github.com"\n') == 1
        self.block.write_text(t.replace('"https://github.com"', f'"{self.gh.url}"'),
                              encoding="utf-8", newline="\n")
        (tmp / "site").mkdir()
        (tmp / "site" / "sitecustomize.py").write_text(SITE, encoding="utf-8")
        self.n = 0

    def row(self, which: str, **change) -> dict:
        rows = {"github": {"id": "github", "kind": "github", "repo": GH_REPO,
                           "git_url": f"https://github.com/{GH_REPO}.git", "cert_sha256": ""},
                "local": {"id": "local", "kind": "forgejo", "repo": LAN_REPO,
                          "git_url": f"{self.lan.url}/{LAN_REPO}.git", "cert_sha256": self.pin,
                          "read_user": USER, "read_token": TOKEN}}
        return {**rows[which], **change}

    def doc(self, *order) -> dict:
        return {"contract": "foundry.release-source.v1", "mode": "both" if len(order) > 1 else "github",
                "sources": [r if isinstance(r, dict) else self.row(r) for r in order]}

    def sign(self, web: Web, keys: Keys, lines: list, key: str = "release", rel: str = REL) -> None:
        body = ("\n".join(lines) + "\n").encode()
        at = f"/{GH_REPO if web is self.gh else LAN_REPO}/releases/download/v{rel}/SHA256SUMS"
        web.files[at] = (200, body)
        web.files[at + ".sig"] = (200, keys.sign(body, key))

    def run(self, doc, trusted: bool = True, rel: str = REL, signers: str = "", since: str = "",
            **env) -> "Ran":
        self.n += 1
        d = self.tmp / f"r{self.n}"
        (d / "t").mkdir(parents=True)
        before = len(self.gh.seen), len(self.lan.seen)
        full = {k: v for k, v in os.environ.items() if k not in (
            "FOUNDRY_ALLOW_UNVERIFIED", "RELEASE_SIGNERS", "SIGS_FROM", "SSH_KEYGEN")}
        full.update({"PYTHONPATH": str(self.tmp / "site"), "SEEN": str(d / "seen"),
                     "TEMP": str(d / "t"), "TMP": str(d / "t"), "TMPDIR": str(d / "t"),
                     "RELEASE_SIGNERS": signers, "SIGS_FROM": since, "SSH_KEYGEN": SSHKG, **env})
        raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        r = subprocess.run([sys.executable, str(self.block), rel, str(d / "release.git"),
                            "yes" if trusted else "no"], input=raw, capture_output=True,
                           timeout=120, env=full)
        return Ran(self, d, r, before)


class Ran:
    def __init__(self, w: World, d: Path, r, before):
        self.w, self.d, self.rc, self.dest = w, d, r.returncode, d / "release.git"
        self.out, self.err = (x.decode("utf-8").replace("\r\n", "\n") for x in (r.stdout, r.stderr))
        self.text = self.out + self.err
        self.gh, self.lan = w.gh.seen[before[0]:], w.lan.seen[before[1]:]
        self.argv = (d / "seen").read_text(encoding="utf-8") if (d / "seen").exists() else ""
        # on every path: the token in no message, no argument and no file left behind
        left = b"".join(p.read_bytes() for p in d.rglob("*") if p.is_file())
        for secret in (TOKEN, BASIC[6:]):
            assert secret not in self.text and secret not in self.argv
            assert secret.encode() not in left
        assert not list((d / "t").iterdir())
        assert "Traceback" not in self.text, self.text

    def got(self, commit: str = "") -> None:
        """Exit 0: the folder holds the tag and main, nothing else, from a full history."""
        assert self.rc == 0, self.text
        assert git(self.dest, "for-each-ref", "--format=%(refname)").split() == [
            "refs/heads/main", f"refs/tags/v{REL}"]
        assert git(self.dest, "rev-parse", f"v{REL}^{{commit}}") == (commit or self.w.commit)
        assert git(self.dest, "rev-parse", "--is-shallow-repository") == "false"
        assert git(self.dest, "symbolic-ref", "HEAD") == "refs/heads/main"

    def nothing(self) -> None:
        """Exit 10: no request, no command, no folder."""
        assert self.rc == 10, self.text
        assert not self.gh and not self.lan and not self.argv and not self.dest.exists()

    def stopped(self, code: int, *words) -> None:
        assert self.rc == code, self.text
        assert self.err.rstrip().endswith(": stopped, nothing changed"), self.text
        for w in words:
            assert w in self.text, (w, self.text)
        if self.dest.exists():                   # nothing an installer could take for the release
            assert git(self.dest, "tag") == ""


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.gh.stop()
    w.lan.stop()


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    if not SSHKG:
        pytest.skip("no ssh-keygen")
    return Keys(tmp_path_factory.mktemp("k"))


# ----------------------------------------------------------------------------- the same text

@pytest.mark.parametrize("script", SHELLS)
def test_every_shell_installer_carries_the_block_byte_for_byte(script):
    raw, block = (ROOT / script).read_bytes(), BLOCK.read_bytes()
    assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"<<'RELEASE_FETCH'\n" + block + b"RELEASE_FETCH\n") == 1
    assert raw.count(b"---- release fetch (phase 8 R5b)") == 1


# ----------------------------------------------------------------------------- nothing to do

@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("doc", [
    b"", b"not json", b"[" * 100000, b"[]", b"null", {}, {"sources": None}, {"sources": "x"},
    {"sources": []}, {"sources": ["x", None, 5]}, {"sources": [{"id": "other", "repo": "a/b"}]},
    {"sources": [{"id": "github", "repo": GH_REPO}]},
    {"sources": [{"id": "github", "repo": GH_REPO}, {"id": "github", "repo": "someone/else"}]}],
    ids=lambda d: repr(d)[:60])
def test_the_default_list_or_none_is_exit_10_and_asks_nobody(world, doc, trusted):
    r = world.run(doc, trusted)
    r.nothing()
    assert r.text == ""


def test_an_untrusted_list_uses_github_only(world):
    r = world.run(world.doc("local", "github"), trusted=False)
    r.nothing()
    assert "did not come over https with its certificate pinned" in r.out
    r = world.run(world.doc("local"), trusted=False)
    r.nothing()
    r = world.run(world.doc(world.row("github", repo="someone/else")), trusted=False)
    r.nothing()


@pytest.mark.parametrize("change", [
    {"git_url": "http://127.0.0.1/mirror/foundry-router.git"},
    {"git_url": "https://u:p@127.0.0.1/mirror/foundry-router.git"},
    {"git_url": "https://127.0.0.1/sub/mirror/foundry-router.git"},
    {"git_url": "https://127.0.0.1/other/repo.git"}, {"git_url": "https://-x/mirror/foundry-router.git"},
    {"git_url": "https://127.0.0.1\n/mirror/foundry-router.git"},
    {"git_url": "ext::sh -c true /mirror/foundry-router.git"}, {"git_url": None}, {"git_url": ["x"]},
    {"repo": "--upload-pack=x/y"}, {"repo": "a/../b"}, {"repo": "mirror/foundry-router.git"},
    {"repo": None}, {"cert_sha256": ""}, {"cert_sha256": "zz" * 32}, {"cert_sha256": "ab" * 31},
    {"id": "Local"}])
def test_a_lan_entry_with_unusable_values_is_left_out(world, change):
    r = world.run(world.doc(world.row("local", **change), "github"))
    r.nothing()


@pytest.mark.parametrize("rel", ["main", "0.181", "0.181.9400\n", "../x", "--all", "v0.181.9400",
                                 "0.181.\u0664", ""])
def test_a_release_that_is_no_number_stops(world, rel):
    r = world.run(world.doc("github", "local"), rel=rel)
    r.stopped(1, "not a release number")
    assert not r.gh and not r.lan and not r.argv


# ----------------------------------------------------------------------------- both sources

@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_both_sources_with_the_same_commit(world, order):
    r = world.run(world.doc(*order))
    r.got()
    assert r.gh and r.lan and "the same commit" in r.out and "signed" not in r.out
    assert "the LAN copy" in r.out and "GitHub" in r.out
    assert git(r.dest, "cat-file", "-t", f"refs/tags/v{REL}") == "tag"    # annotated, as published
    assert all(h.get("Authorization") == BASIC for _p, h in r.lan)
    assert not any("Authorization" in h for _p, h in r.gh)


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_the_lan_copys_own_main_and_tag_object_go_nowhere(world, order):
    """Security review: its tag names GitHub's commit, but its main is ahead and its tag object is
    its own. What the installer clones holds neither."""
    other = world.tmp / "evil"
    subprocess.run(["git", "clone", "-q", str(world.work), str(other)], check=True)
    git(other, "checkout", "-q", "-B", "main", world.commit)
    (other / ".gitattributes").write_text("* eol=crlf\n", encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "ahead")
    git(other, "tag", "-f", "-a", "-m", "its own", f"v{REL}", world.commit)
    publish(other, world.lan, LAN_REPO)
    theirs = git(other, "rev-parse", f"refs/tags/v{REL}")
    ours = git(world.work, "rev-parse", f"refs/tags/v{REL}")
    assert theirs != ours
    r = world.run(world.doc(*order))
    r.got()
    assert git(r.dest, "rev-parse", "refs/heads/main") == world.commit
    assert git(r.dest, "rev-parse", f"refs/tags/v{REL}") == ours


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_different_commits_stop_and_name_both(world, order):
    git(world.work, "tag", "-f", f"v{REL}", "main")
    publish(world.work, world.lan, LAN_REPO)
    r = world.run(world.doc(*order))
    r.stopped(1, "different commits", world.commit, git(world.work, "rev-parse", "main"))


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_the_lan_copy_away_is_a_note(world, order):
    world.lan.fail = 503
    r = world.run(world.doc(*order))
    r.got()
    assert f"! the LAN copy ({world.lan.url}) did not give v{REL}" in r.out
    assert f"Foundry v{REL} read from GitHub\n" in r.out


def test_the_lan_server_down_is_a_note(world):
    world.lan.stop()
    r = world.run(world.doc("local", "github"))
    r.got()
    assert "did not give" in r.out


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_github_away_never_leaves_the_lan_copy_alone_without_a_key(world, order):
    world.gh.fail = 503
    for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
        r = world.run(world.doc(*order), **env)
        r.stopped(12, "counts alone only with a signature", "does not know yet")
        assert f"! GitHub did not give v{REL}" in r.out


def test_no_source_at_all_is_try_again(world):
    world.gh.fail = world.lan.fail = 503
    world.run(world.doc("github", "local")).stopped(12, "from any source")


def test_a_source_without_the_tag_is_a_note(world):
    git(world.lan.root / f"{LAN_REPO}.git", "tag", "-d", f"v{REL}")
    git(world.lan.root / f"{LAN_REPO}.git", "update-server-info")
    r = world.run(world.doc("local", "github"))
    r.got()
    assert f"it has no tag v{REL}" in r.out


def test_a_tag_that_is_not_on_main_stops(world):
    git(world.work, "checkout", "-q", "--detach", f"v{OLD}")
    git(world.work, "commit", "-q", "--allow-empty", "-m", "side")
    git(world.work, "tag", "-f", f"v{REL}")
    publish(world.work, world.lan, LAN_REPO)
    world.run(world.doc("local", "github")).stopped(1, "is not on main of the LAN copy")


def test_a_wrong_read_account_is_a_note_and_says_nothing_of_it(world):
    for change in ({"read_token": "B" * 40}, {"read_token": TOKEN + "\r\nX-Evil: 1"},
                   {"read_user": "a:b"}, {"read_user": "", "read_token": ""}):
        r = world.run(world.doc(world.row("local", **change), "github"))
        r.got()
        assert "did not give" in r.out and "B" * 40 not in r.text + r.argv
        assert not any("X-Evil" in h for _p, h in r.lan)


def test_another_github_repository_of_a_trusted_list_is_used(world):
    publish(world.work, world.gh, "someone/else")
    r = world.run(world.doc(world.row("github", repo="someone/else")))
    r.got()
    assert r.gh and all(p.startswith("/someone/else.git/") for p, _h in r.gh)


# ----------------------------------------------------------------------------- the certificate

@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_another_certificate_stops_though_github_answers(world, order):
    other, sha = cert(world.tmp, "other")
    world.lan.use(other)
    r = world.run(world.doc(*order))
    r.stopped(1, "not the pinned one", sha, world.pin)
    assert r.lan == []                           # nothing was asked, so no token was sent


def test_a_certificate_changed_after_the_handshake_stops(world):
    other, _sha = cert(world.tmp, "other")
    first, n = world.lan.srv.get_request, []
    world.lan.use(other)
    later = world.lan.srv.get_request
    world.lan.srv.get_request = lambda: n.append(1) or (first if len(n) == 1 else later)()
    r = world.run(world.doc("local", "github"))
    r.stopped(1, "certificate", "pinned one")
    assert len(n) >= 2 and r.lan == []


def test_this_machines_git_settings_do_not_weaken_the_pin(world, tmp_path):
    other, _sha = cert(world.tmp, "other")
    first, n = world.lan.srv.get_request, []
    world.lan.use(other)
    later = world.lan.srv.get_request
    world.lan.srv.get_request = lambda: n.append(1) or (first if len(n) == 1 else later)()
    cfg = tmp_path / "gitconfig"
    cfg.write_text(f'[http]\n\tsslVerify = false\n[http "{world.lan.url}/"]\n\tsslVerify = false\n',
                   encoding="utf-8")
    r = world.run(world.doc("local", "github"), GIT_CONFIG_GLOBAL=str(cfg), GIT_SSL_NO_VERIFY="1")
    r.stopped(1, "certificate")
    assert r.lan == []


def test_a_redirect_to_another_server_is_not_followed(world, keys):
    away = Web(world.tmp / "away")
    try:
        publish(world.work, away, LAN_REPO)
        base = f"/{LAN_REPO}.git/info/refs"
        world.lan.files[base] = away.url + base
        r = world.run(world.doc("local", "github"))
        r.got()
        assert "did not give" in r.out and away.seen == []
        del world.lan.files[base]
        world.gh.fail = 503                      # and for SHA256SUMS, read by Python
        at = f"/{LAN_REPO}/releases/download/v{REL}/SHA256SUMS"
        world.lan.files[at] = away.url + at
        r = world.run(world.doc("local", "github"), signers=keys.release)
        r.stopped(12, "a redirect to another server")
        assert away.seen == []
    finally:
        away.stop()


def test_a_git_before_2_31_leaves_the_lan_copy_out(world):
    r = world.run(world.doc("local", "github"), OLD_GIT="1")
    r.got()
    assert "older than 2.31" in r.out and not r.lan


# ----------------------------------------------------------------------------- the signature

def test_the_lan_copy_alone_with_the_release_keys_signature(world, keys):
    world.gh.fail = 503
    world.sign(world.lan, keys, sums(world.commit))
    r = world.run(world.doc("github", "local"), signers=f"{keys.other}\n{keys.release}\n", since=REL)
    r.got()
    assert "signed by the release key" in r.out


def lines_for(commit: str) -> dict:
    ok = sums(commit)
    return {"another release": [ok[0], "@release  0.181.9399", *ok[2:]],
            "no release": [ok[0], *ok[2:]], "two releases": [*ok, "@release  0.181.9399"],
            "the release twice": [*ok, ok[1]],
            "another file": [*ok[:2], "@file  ASSETS.SHA256SUMS", ok[3]],
            "no file": [*ok[:2], ok[3]],
            "another commit": [*ok[:3], "@commit  " + "a" * 40], "no commit": ok[:3],
            "two commits": [*ok, "@commit  " + "a" * 40]}


@pytest.mark.parametrize("where", ["lan alone", "both"])
@pytest.mark.parametrize("case", sorted(lines_for("x")))
def test_a_signature_for_something_else_stops(world, keys, case, where):
    for web in (world.lan, world.gh):
        world.sign(web, keys, lines_for(world.commit)[case])
    if where == "lan alone":
        world.gh.fail = 503
    for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
        r = world.run(world.doc("github", "local"), signers=keys.release, since=REL, **env)
        r.stopped(1, "another commit than its tag" if "commit" in case
                  else "signed for another release or file")


def test_a_signature_by_another_key_or_over_other_bytes_stops(world, keys):
    world.gh.fail = 503
    at = f"/{LAN_REPO}/releases/download/v{REL}/SHA256SUMS"
    world.sign(world.lan, keys, sums(world.commit), "other")
    bad = world.lan.files[at + ".sig"]
    world.sign(world.lan, keys, sums(world.commit))
    good, body = world.lan.files[at + ".sig"], world.lan.files[at]
    for sig, text in ((bad, body), ((200, b"junk"), body), (good, (200, body[1] + b"x\n"))):
        world.lan.files[at + ".sig"], world.lan.files[at] = sig, text
        for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
            world.run(world.doc("local"), signers=keys.release, **env).stopped(
                1, "is not signed by the release key")


def test_unverified_by_hand_never_opens_the_lan_copy_alone(world, keys):
    world.gh.fail = 503
    allow = {"FOUNDRY_ALLOW_UNVERIFIED": "1"}
    world.run(world.doc("local", "github"), **allow).stopped(12, "counts alone only")
    world.run(world.doc("local"), signers=keys.release, **allow).stopped(12, "HTTP 404")
    world.run(world.doc("local"), signers=keys.release, since="0.181.9401", **allow).stopped(
        12, "counts alone only")


def test_a_release_before_the_first_signed_one_stops(world, keys):
    for order in (("github",), ("github", "local"), ("local",)):
        r = world.run(world.doc(*order), signers=keys.release, since="0.181.9401")
        r.stopped(1, "older than v0.181.9401, the first signed release")
        assert not r.gh and not r.lan
    r = world.run(world.doc("github", "local"), signers=keys.release, since="0.181.9401",
                  FOUNDRY_ALLOW_UNVERIFIED="1")
    r.got()
    assert "NOT VERIFIED" in r.out


def test_a_pinned_key_binds_github_too(world, keys):
    d = world.doc("github")
    world.run(d, signers=keys.release).stopped(12, "could not be read")
    world.run(b"", signers=keys.release).stopped(12, "could not be read")       # no list either
    r = world.run(d, signers=keys.release, FOUNDRY_ALLOW_UNVERIFIED="1")        # by hand, loudly
    r.got()
    assert "NOT VERIFIED" in r.out
    # v0.181.365: one that is there is read all the same, and a wrong one stops
    world.sign(world.gh, keys, sums(world.commit), key="other")
    for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
        world.run(d, signers=keys.release, **env).stopped(1, "signed by the release key")
    world.sign(world.gh, keys, sums(world.commit))
    r = world.run(d, signers=keys.release, since=REL)
    r.got()
    assert "signed by the release key" in r.out


def test_the_lan_servers_sign_in_page_is_not_read_as_its_sums(world, keys):
    world.sign(world.gh, keys, sums(world.commit))
    at = f"/{LAN_REPO}/releases/download/v{REL}/SHA256SUMS"
    world.lan.files["/user/login"] = (200, b"<html>sign in</html>")
    for page in (f"{world.lan.url}/user/login?redirect_to=x", (401, b""), (403, b"")):
        world.lan.files[at] = page
        r = world.run(world.doc("local", "github"), signers=keys.release)
        r.got()
        assert "signed by the release key" in r.out, r.text


def test_the_lan_copy_alone_has_no_tag_object_of_its_own(world, keys):
    world.gh.fail = 503
    world.sign(world.lan, keys, sums(world.commit))
    r = world.run(world.doc("github", "local"), signers=keys.release)
    r.got()
    assert git(r.dest, "rev-parse", f"refs/tags/v{REL}", "refs/heads/main").split() == \
        [world.commit] * 2


def test_a_release_before_the_first_signed_one_says_so(world, keys):
    world.gh.fail = 503
    r = world.run(world.doc("github", "local"), signers=keys.release, since="0.181.9500",
                  FOUNDRY_ALLOW_UNVERIFIED="1")
    r.stopped(12, "older than the first signed release")


def test_one_signature_is_enough_when_both_name_the_same_commit(world, keys):
    world.sign(world.lan, keys, sums(world.commit))
    r = world.run(world.doc("github", "local"), signers=keys.release)
    r.got()
    assert "signed by the release key" in r.out
    world.lan.files.clear()
    world.run(world.doc("github", "local"), signers=keys.release).stopped(12, "could not be read")


def test_no_ssh_keygen_stops(world, keys):
    world.sign(world.lan, keys, sums(world.commit))
    r = world.run(world.doc("github", "local"), signers=keys.release,
                  SSH_KEYGEN=str(world.tmp / "none"))
    r.stopped(1, "no ssh-keygen with -Y verify")
    # v0.181.365: by hand it goes on, loudly, with GitHub's commit; never with the LAN copy alone
    none = {"SSH_KEYGEN": str(world.tmp / "none"), "FOUNDRY_ALLOW_UNVERIFIED": "1"}
    r = world.run(world.doc("github", "local"), signers=keys.release, **none)
    r.got()
    assert "NOT VERIFIED" in r.out and "no ssh-keygen with -Y verify" in r.text
    world.gh.fail = 503
    world.run(world.doc("github", "local"), signers=keys.release, **none).stopped(12)
