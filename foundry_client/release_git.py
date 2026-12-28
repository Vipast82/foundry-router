"""A release read with git from the release sources, compared and checked before anything uses it
(v0.181.361, phase 8 R4). Shared by the update (selfupdate.py) and the Setup wizard
(setup_api.py); they call `fetch` only when the list is more than one GitHub repository (Setup
also once a release key is pinned, so nothing unchecked is ever left in place).

    fetch(run, sources, tag)   each source's tag and main into refs/foundry/src/<id>/; every
                               source that answers must name the same commit (D39), on its main
    signed(...)                the release key's signature over SHA256SUMS names that commit

`run(args, env, timeout) -> (exit code, text)` runs git in the checkout; env is
release_source.git_env's changes or None. Nothing here moves HEAD, a branch or refs/tags.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from typing import Callable, Optional

import foundry_platform as _plat
from foundry_platform import sshsig

from . import release_source as RS
from .release_source import PinMismatch, Source, Unreachable

NAMESPACE = "refs/foundry/src"
_TAG_RE = re.compile(r"v\d+(\.\d+){1,3}")
_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$", re.M)
# git's certificate errors that can only mean another certificate than the pinned one, which is
# git's only CA here ("has expired" and a name that does not match are about the pinned one)
_OTHER_CERT = re.compile(r"self[- ]signed certificate|unable to get (?:local )?issuer|"
                         r"unable to verify the first certificate", re.I)
_SIGN_IN = re.compile(r"could not read (?:Username|Password)|Authentication failed", re.I)


class ReleaseError(RuntimeError):
    """The release cannot be used. `retry`: a network matter, worth another try later.
    `differs`: two sources name different commits for the tag."""

    def __init__(self, text: str, retry: bool = False, differs: bool = False):
        super().__init__(text)
        self.retry, self.differs = retry, differs


@dataclass
class Release:
    tag: str
    commit: str                                  # the tag's commit
    obj: str                                     # what the tag ref holds (a tag object, or it)
    main: str                                    # main of the first source that answered
    answered: list = field(default_factory=list)
    notes: list = field(default_factory=list)    # why a source was left out

    def read_from(self) -> str:
        return " and ".join(s.label for s in self.answered)


Run = Callable[[list, Optional[dict], float], tuple]


def merged_env(over: Optional[dict]) -> Optional[dict]:
    """This process's environment with git_env's changes (None removes a name)."""
    if not over:
        return None
    env = {**os.environ, **{k: v for k, v in over.items() if v is not None}}
    for k in [k for k, v in over.items() if v is None]:
        env.pop(k, None)
    return env


def _oid(run: Run, ref: str) -> str:
    code, out = run(["rev-parse", "--verify", "--quiet", ref], None, 60)
    m = _OID_RE.findall(out) if code == 0 else []
    return m[-1] if m else ""


def _fetch_one(run: Run, src: Source, tag: str, timeout: float) -> None:
    """One source's tag and main into its own namespace. Unreachable with the reason, or
    PinMismatch."""
    if src.local:                                # older git ignores git_env's settings
        code, out = run(["version"], None, 60)
        m = re.search(r"git version (\d+)\.(\d+)", out)
        if code or not m or (int(m[1]), int(m[2])) < (2, 31):
            raise Unreachable("this PC's git is older than 2.31, which the LAN copy needs")
    ns = f"{NAMESPACE}/{src.id}"
    for name in ("tag", "main"):                 # an old one is never read as an answer
        run(["update-ref", "-d", f"{ns}/{name}"], None, 60)
    with RS.git_env(src) as env:
        code, out = run(["fetch", "--quiet", "--no-tags", src.git_url(),
                         f"+refs/tags/{tag}:{ns}/tag", f"+refs/heads/main:{ns}/main"],
                        env, timeout)
    if code == 0:
        return
    out = RS.oneline(src.clean(out)) or f"git fetch exit {code}"
    if "find remote ref refs/tags/" in out:
        raise Unreachable(f"it has no tag {tag}")
    if src.local:
        said = 'git ended with "' + out.replace('"', "'") + '"'  # may hold the server's own words
        if _OTHER_CERT.search(out):
            raise PinMismatch(f"git was shown a certificate by {src.host} that is not the pinned "
                              f"one: {said}")
        RS.certificate(src)                      # changed meanwhile: PinMismatch, not unreachable
        if _SIGN_IN.search(out):
            raise Unreachable(RS.SIGN_IN)
        out = said
    raise Unreachable(out)


def fetch(run: Run, sources: list, tag: str, timeout: float = 300) -> Release:
    """Read the tag from every source. Raises ReleaseError or PinMismatch; the only refs it
    writes are its own."""
    if not _TAG_RE.fullmatch(tag):
        raise ReleaseError(f"{RS.oneline(tag, 40)!r} is not a release tag")
    got, notes = [], []
    for src in sources:
        try:
            _fetch_one(run, src, tag, timeout)
        except Unreachable as e:
            notes.append(f"{src.label} did not give {tag}: {e}")
            continue
        ns = f"{NAMESPACE}/{src.id}"
        rel = Release(tag, _oid(run, f"{ns}/tag^{{commit}}"), _oid(run, f"{ns}/tag"),
                      _oid(run, f"{ns}/main"))
        if not (rel.commit and rel.obj and rel.main):
            raise ReleaseError(f"the tag {tag} of {src.label} is not a commit")
        got.append((src, rel))
    if not got:
        raise ReleaseError("; ".join(notes), retry=True)
    if len({rel.commit for _, rel in got}) > 1:
        raise ReleaseError("the release sources name different commits for " + tag + ": "
                           + ", ".join(f"{s.label} {rel.commit}" for s, rel in got),
                           differs=True)
    for src, rel in got:
        if run(["merge-base", "--is-ancestor", rel.commit, rel.main], None, 120)[0]:
            raise ReleaseError(f"{tag} is not on main of {src.label}")
    first = got[0][1]
    # only what was compared goes on: GitHub's own main and tag object (it holds a name of its
    # own), or with the LAN copy alone the commit itself for both (v0.181.363)
    gh = next((rel for s, rel in got if not s.local), None)
    first.obj, first.main = (gh.obj, gh.main) if gh else (first.commit, first.commit)
    first.answered, first.notes = [s for s, _ in got], notes
    return first


# ----------------------------------------------------------------------------- the signature

def _version(v: str) -> tuple:
    nums = [int(n) for n in re.findall(r"\d+", v)[:4]]
    return tuple(nums + [0] * (4 - len(nums)))


def key_pinned() -> bool:
    return bool(sshsig.RELEASE_SIGNERS)


def _must_be_signed(release: str) -> bool:
    """A key is pinned: from SIGS_FROM on (or, with none named, always) a release is signed."""
    return not sshsig.SIGS_FROM or _version(release) >= _version(sshsig.SIGS_FROM)


def _at_lines(text: str) -> dict:
    """{name: [values]} of the "@name  value" lines of a SHA256SUMS."""
    out: dict = {}
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0].startswith("@"):
            out.setdefault(parts[0], []).append(parts[1])
    return out


def _signed_sums(answered: list, release: str) -> tuple:
    """(source, SHA256SUMS bytes, its .sig) of the first source that has both."""
    why = []
    for src in answered:
        try:
            files = []
            for name in ("SHA256SUMS", "SHA256SUMS.sig"):
                status, body = RS.read(src, src.asset_url(release, name))
                if status != 200:
                    raise Unreachable(f"no {name} yet" if status == 404 else
                                      f"HTTP {status} for {name}")
                files.append(body)
            return src, files[0], files[1]
        except Unreachable as e:
            why.append(f"{src.label}: {e}")
    raise ReleaseError(f"the signed SHA256SUMS of v{release} could not be read ("
                       + "; ".join(why) + ")", retry=True)


def signed(sources: list, answered: list, tag: str, commit: str) -> None:
    """The release key's signature binds `tag` to `commit`, or ReleaseError. A release older than
    sshsig.SIGS_FROM stops (R2b). While no key is pinned nothing is read and GitHub counts as
    before; the LAN copy alone is never enough without a signature."""
    release = tag.lstrip("v")
    if key_pinned() and not _must_be_signed(release):
        # as every installer: nothing says such a release is genuine, and it checks nothing itself
        raise ReleaseError(f"{tag} is older than v{sshsig.SIGS_FROM}, the first signed release: "
                           f"stopped. Update the router to v{sshsig.SIGS_FROM} or later first. To go "
                           "back to an older release by hand: docs/RELEASE_SIGNING.md, \"Going back\"")
    if not key_pinned():
        if all(s.local for s in answered):
            why = "GitHub did not answer, and " if any(not s.local for s in sources) else ""
            raise ReleaseError(f"{why}the LAN copy of {tag} has no signature this client can "
                               "check", retry=True)
        return
    src, sums, sig = _signed_sums(answered, release)
    v = sshsig.verify(sums, sig)
    if v["status"] != "valid":
        raise ReleaseError(f"the signature of {tag}'s SHA256SUMS from {src.label} is "
                           f"{v['status']}: {v['reason']}")
    at = _at_lines(sums.decode("utf-8", "replace"))
    if at.get("@release") != [release] or at.get("@file") != ["SHA256SUMS"]:
        raise ReleaseError(f"the SHA256SUMS of {tag} from {src.label} is signed for another "
                           "release or file")
    if at.get("@commit") != [commit]:
        named = RS.oneline(" ".join(at.get("@commit") or ["none"]), 100)
        raise ReleaseError(f"the signed SHA256SUMS of {tag} from {src.label} names commit "
                           f"{named}, but the tag is {commit}")


def _is_link(path: str) -> bool:
    junction = getattr(os.path, "isjunction", None)              # Python 3.12
    return os.path.islink(path) or bool(junction and junction(path))


def remove_tree(path: str) -> None:
    """Delete a checkout this client made (git's object files are read-only on Windows). A link
    or junction in its place is left alone, and so is what it points to."""
    if _is_link(path):
        return
    if _plat.is_windows():
        for d, dirs, files in os.walk(path):
            dirs[:] = [x for x in dirs if not _is_link(os.path.join(d, x))]
            for f in files:
                p = os.path.join(d, f)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, stat.S_IWRITE)
                    except OSError:
                        pass
    shutil.rmtree(path, ignore_errors=True)
