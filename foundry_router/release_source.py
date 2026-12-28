"""Where Foundry-Router's own code and releases come from (phase 8, R1; plan rev 6, D66-D68).

Pure functions over the router's config (`releases:`, config.ReleasesConfig). Nothing here does
I/O except `check`, whose two fetchers are passed in (tests inject them).

From R5b (v0.181.363) `both` can be saved and takes effect: the Foundry Client and the installers
read the list. `local` stays refused with 409 `not_ready` until local publishing is built (D67). A
saved mode no save of this release accepts never takes effect (GitHub instead).

    selected(cfg)           the six values as saved
    sources(cfg)            the effective sources, in order
    github_source(cfg)      the GitHub entry: what every command the router shows names
    describe(cfg, release)  the open GET /v1/foundry/release-source answer
    validate(values, git_servers) -> (normalized values, errors)
    parse_sums(text)        SHA256SUMS -> {path: lowercase hex}
    compare_sums(a, b)      (equal, differing paths)
    check(cfg, release, fetch_github, fetch_pinned)   the D39 dry run (async); from R2a
                            (v0.181.358) it also checks each source's SHA256SUMS.sig
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

CONTRACT = "foundry.release-source.v1"
DEFAULT_GITHUB_REPO = "Vipast82/foundry-router"
MODES = ("github", "local", "both")
ORDERS = ("github", "local")
KEYS = ("release_source", "release_order", "release_github_repo", "release_local_url",
        "release_local_repo", "release_local_fingerprint")
LOCAL_KEYS = ("release_local_url", "release_local_repo", "release_local_fingerprint")
READERS_READY = True           # R5b (v0.181.363); while False the effective mode is github
REPO_READY = False             # a release whose installers follow release_github_repo from their
                               # first script on flips it; until then the effective repo is the
                               # default and saving another one is 409 not_ready
SAVE_ALLOWED = ("github", "both")      # "local" only with local publishing (D67)
NOT_READY = {
    "local": ("needs local publishing (Forgejo Actions and a Windows runner), which is not built: "
              "selecting it is a request to build it (D67)"),
}
NOT_READY_REPO = ("another GitHub repository needs the installers to follow "
                  "it (a later phase 8 release); until then every machine's code comes from "
                  + DEFAULT_GITHUB_REPO + ", so the router refuses a repository the installers "
                  "would not follow (half from one repository, half from the other)")

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_HOST_RE = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)$")
_FP_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::?[0-9A-Fa-f]{2}){31}$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def norm_fp(fp: str) -> str:
    """A certificate SHA-256 as 64 lowercase hex (colons and case dropped); "" when empty."""
    return re.sub(r"[^0-9a-fA-F]", "", str(fp or "")).lower()


def repo_ok(repo: str) -> bool:
    r = str(repo or "")
    return bool(_REPO_RE.fullmatch(r)) and not r.endswith(".git") and ".." not in r.split("/")[1] \
        and r.split("/")[1] not in (".", "..")


def local_url_ok(url: str) -> bool:
    """https://<host>[:<port>] only: no path (a single trailing slash is dropped by validate), no
    query, fragment or userinfo; never http (the pinned fingerprint is the trust)."""
    m = re.fullmatch(r"https://([^/?#@\s]+?)(?::(\d{1,5}))?", str(url or ""))
    if not m or not _HOST_RE.fullmatch(m.group(1)):
        return False
    return m.group(2) is None or 1 <= int(m.group(2)) <= 65535


@dataclass(frozen=True)
class Source:
    id: str                    # "github" | "local"
    kind: str                  # "github" | "forgejo"
    repo: str                  # owner/repo
    host: str = ""             # forgejo: https://host[:port]
    cert_sha256: str = ""
    spki_sha256: str = ""

    def _web(self) -> str:
        return f"https://github.com/{self.repo}" if self.kind == "github" \
            else f"{self.host}/{self.repo}"

    def git_url(self) -> str:
        return self._web() + ".git"

    def raw_base(self, release: str) -> str:
        if self.kind == "github":
            return f"https://raw.githubusercontent.com/{self.repo}/v{release}/"
        return f"{self.host}/{self.repo}/raw/tag/v{release}/"

    def raw_url(self, release: str, path: str) -> str:
        return self.raw_base(release) + str(path).lstrip("/")

    def asset_url(self, release: str, name: str) -> str:
        return f"{self._web()}/releases/download/v{release}/{name}"

    def sums_url(self, release: str) -> str:
        return self.asset_url(release, "SHA256SUMS")

    def sig_url(self, release: str) -> str:
        return self.asset_url(release, "SHA256SUMS.sig")

    def latest_api(self) -> str:
        if self.kind == "github":
            return f"https://api.github.com/repos/{self.repo}/releases/latest"
        return f"{self.host}/api/v1/repos/{self.repo}/releases/latest"

    def tag_api(self, tag: str) -> str:
        if self.kind == "github":
            return f"https://api.github.com/repos/{self.repo}/releases/tags/{tag}"
        return f"{self.host}/api/v1/repos/{self.repo}/releases/tags/{tag}"

    def releases_page(self) -> str:
        return f"{self._web()}/releases"

    def release_page(self, tag: str) -> str:
        return f"{self._web()}/releases/tag/{tag}"

    def as_dict(self, release: str) -> dict:
        return {"id": self.id, "kind": self.kind, "repo": self.repo,
                "git_url": self.git_url(), "raw_base": self.raw_base(release),
                "sums_url": self.sums_url(release), "latest_api": self.latest_api(),
                "releases_page": self.releases_page(),
                "cert_sha256": self.cert_sha256, "spki_sha256": self.spki_sha256}


def _rel(cfg):
    return getattr(cfg, "releases", None)


def selected(cfg) -> dict:
    """The six values as saved (the defaults where nothing is set)."""
    r = _rel(cfg)
    if r is None:
        from .config import ReleasesConfig
        r = ReleasesConfig()
    return {k: getattr(r, k) for k in KEYS}


def _github(v: dict) -> Source:
    repo = v.get("release_github_repo") or DEFAULT_GITHUB_REPO
    if not REPO_READY or not repo_ok(repo):       # never half from one repository, half from another
        repo = DEFAULT_GITHUB_REPO
    return Source("github", "github", repo)


def _local(v: dict, spki: str = "") -> Optional[Source]:
    if not all(v.get(k) for k in LOCAL_KEYS):
        return None
    # a hand-edited value is never used as a source (the save checks the same rules)
    if not local_url_ok(v["release_local_url"]) or not repo_ok(v["release_local_repo"]) \
            or len(norm_fp(v["release_local_fingerprint"])) != 64:
        return None
    return Source("local", "forgejo", v["release_local_repo"], host=v["release_local_url"],
                  cert_sha256=norm_fp(v["release_local_fingerprint"]), spki_sha256=spki)


def mode(cfg) -> str:
    """The effective mode: the saved one when this release can save it, else github."""
    v = selected(cfg)
    if not READERS_READY or v["release_source"] not in SAVE_ALLOWED:
        return "github"           # a mode no save of this release accepts never takes effect
    if v["release_source"] != "github" and _local(v) is None:
        return "github"
    return v["release_source"]


def sources(cfg, spki: str = "") -> list:
    v = selected(cfg)
    m = mode(cfg)
    gh, lo = _github(v), _local(v, spki)
    if m == "github" or lo is None:
        return [gh]
    if m == "local":
        return [lo]
    return [lo, gh] if v["release_order"] == "local" else [gh, lo]


def github_source(cfg) -> Source:
    """The GitHub entry whatever the mode: the commands the router shows and the Client tab. The LAN
    copy needs a sign-in, and an account never goes into a command someone copies."""
    return _github(selected(cfg))


def describe(cfg, release: str, spki: str = "", read: Optional[dict] = None) -> dict:
    """The open GET /v1/foundry/release-source answer (and the enrollment answers'
    `release_sources`): concrete URLs for `release`, so shell readers only append a path.
    `read` (R5a, release_read.handout): what the local source's entry gains, read_user and
    read_token for a caller with a key over the router's own TLS, else read_account
    ("https_only" or "key_needed")."""
    m = mode(cfg)
    return {"contract": CONTRACT, "release": release,
            "selected": selected(cfg)["release_source"], "mode": m,
            "compare_sums": m == "both",
            "sources": [{**s.as_dict(release), **((read or {}) if s.id == "local" else {})}
                        for s in sources(cfg, spki)]}


def validate(values: dict, git_servers: list) -> tuple:
    """(normalized values, errors) for the six keys as they would be saved. Every error is named
    (all at once). `git_servers`: [{name, url, tls_fingerprint}] of the enrolled git servers."""
    v = dict(values)
    errs = []
    if isinstance(v.get("release_github_repo"), str):
        v["release_github_repo"] = v["release_github_repo"].strip()
    if v.get("release_source") not in MODES:
        errs.append("release_source: one of github, local, both")
    if v.get("release_order") not in ORDERS:
        errs.append("release_order: one of github, local")
    if not repo_ok(v.get("release_github_repo")):
        errs.append("release_github_repo: owner/repo (letters, digits, '-', '.', '_'; no .git)")
    url = str(v.get("release_local_url") or "").strip()
    if url.endswith("/") and url.count("/") == 3:
        url = url[:-1]
    v["release_local_url"] = url
    if url and not local_url_ok(url):
        errs.append("release_local_url: https://<host>[:<port>] only (no path, query, user or http)")
    repo = str(v.get("release_local_repo") or "").strip()
    v["release_local_repo"] = repo
    if repo and not repo_ok(repo):
        errs.append("release_local_repo: owner/repo (letters, digits, '-', '.', '_'; no .git)")
    fp = str(v.get("release_local_fingerprint") or "").strip()
    if fp and not _FP_RE.fullmatch(fp):
        errs.append("release_local_fingerprint: a certificate SHA-256 (64 hex, colons allowed)")
    v["release_local_fingerprint"] = norm_fp(fp) if fp and _FP_RE.fullmatch(fp) else fp
    have = [k for k in LOCAL_KEYS if v.get(k)]
    if have and len(have) != len(LOCAL_KEYS):
        errs.append("release_local_url, release_local_repo, release_local_fingerprint: all three "
                    "or none (missing: " + ", ".join(k for k in LOCAL_KEYS if not v.get(k)) + ")")
    if v.get("release_source") in ("local", "both") and len(have) != len(LOCAL_KEYS):
        errs.append(f"release_source {v.get('release_source')}: needs the three local fields")
    if url and v.get("release_local_fingerprint") and not errs:
        for g in git_servers or []:
            gu = str(g.get("url") or "").rstrip("/")
            if gu and gu.lower() == url.lower():
                if norm_fp(g.get("tls_fingerprint")) != v["release_local_fingerprint"]:
                    errs.append(f"release_local_fingerprint: differs from the record of git server "
                                f"{g.get('name')} ({gu})")
    return v, errs


def parse_sums(text: str) -> dict:
    """SHA256SUMS ("<hex>  <path>" or "<hex> *<path>", CRLF allowed) -> {path: lowercase hex}.
    Other lines (an "@commit" line from R2 on) are kept as "@<name>" -> value."""
    out = {}
    for ln in str(text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        if ln.startswith("@"):
            parts = ln.split()
            if len(parts) == 2:
                out[parts[0]] = parts[1].lower()
            continue
        parts = ln.split(None, 1)
        if len(parts) == 2 and _HEX64.match(parts[0]):
            out[parts[1].lstrip("*").strip()] = parts[0].lower()
    return out


def compare_sums(a: str, b: str) -> tuple:
    """(equal, differing paths sorted) of two SHA256SUMS texts, compared parsed."""
    pa, pb = parse_sums(a), parse_sums(b)
    diff = sorted(k for k in set(pa) | set(pb) if pa.get(k) != pb.get(k))
    return (not diff and bool(pa)), diff


Fetch = Callable[[str], Awaitable[dict]]
# A fetcher answers {"status": int, "text": str} or {"error": "unreachable" | "pin_mismatch",
# "detail": str, "spki_sha256"?: str}. fetch_pinned(url, fingerprint) for the local source.


SIG_STATES = ("none", "missing", "unreachable", "valid", "unpinned", "invalid", "bad_format")
SIG_PROBLEMS = ("missing", "invalid", "bad_format")     # a warning event and alert, as differing sums


SIGNED_FOR_OTHER = "signed for another release or file"


def _at_lines(text: str) -> dict:
    """{name: [values]} of the "@name  value" lines of a SHA256SUMS, exact (not lowercased)."""
    out = {}
    for ln in str(text or "").splitlines():
        parts = ln.strip().split()
        if len(parts) == 2 and parts[0].startswith("@"):
            out.setdefault(parts[0], []).append(parts[1])
    return out


def must_be_signed(release: str) -> bool:
    """A release key is pinned and `release` (n.n.n) is at or after sshsig.SIGS_FROM."""
    from foundry_platform import sshsig

    def ver(v):
        m = re.fullmatch(r"v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})", str(v or ""))
        return tuple(int(x) for x in m.groups()) if m else None
    since, have = ver(sshsig.SIGS_FROM), ver(release)
    return bool(sshsig.RELEASE_SIGNERS) and bool(since and have) and have >= since


def _sig(sums: dict, sig: dict, release: str) -> dict:
    """{sig, sig_key, sig_reason} of a source's SHA256SUMS.sig answer, checked over the bytes of
    its SHA256SUMS answer: the text as UTF-8 (both fetchers decode UTF-8 and keep line ends, and
    SHA256SUMS is ASCII, so these are the bytes served). `unpinned` is a good signature while no
    release key is pinned (sshsig.verify). From sshsig.SIGS_FROM on, no .sig is `missing`. A good signature counts only when the signed
    text names this release and file ("@release  <release>", "@file  SHA256SUMS", once each):
    else it is `invalid` (a signed SHA256SUMS of another release or file served in its place)."""
    from foundry_platform import sshsig
    if sig.get("error"):
        return {"sig": "unreachable", "sig_key": "",
                "sig_reason": str(sig.get("detail") or "")[:300]}
    st = int(sig.get("status") or 0)
    if st == 404:
        if must_be_signed(release):                # R2b: every installer refuses it
            return {"sig": "missing", "sig_key": "",
                    "sig_reason": f"no SHA256SUMS.sig, and releases from v{sshsig.SIGS_FROM} on "
                                  "must be signed"}
        return {"sig": "none", "sig_key": "", "sig_reason": "no SHA256SUMS.sig in the release"}
    if st != 200:
        return {"sig": "unreachable", "sig_key": "", "sig_reason": f"HTTP {st}"}
    text = str(sums.get("text") or "")
    v = sshsig.verify(text.encode("utf-8"), str(sig.get("text") or ""))
    if v["status"] in ("valid", "unpinned"):
        at = _at_lines(text)
        if at.get("@release") != [str(release)] or at.get("@file") != ["SHA256SUMS"]:
            return {"sig": "invalid", "sig_key": v["key"], "sig_reason": SIGNED_FOR_OTHER}
    return {"sig": v["status"], "sig_key": v["key"], "sig_reason": v["reason"][:300]}


async def _one(fetch, src: Source, release: str) -> dict:
    """One source: its SHA256SUMS for `release` (ok, no_sums, no_release, unreachable,
    pin_mismatch), when ok its SHA256SUMS.sig (`sig`: SIG_STATES, `sig_key`, `sig_reason`; R2a,
    v0.181.358) and its latest release tag."""
    out = {"id": src.id, "kind": src.kind, "repo": src.repo, "release": release, "latest": ""}

    def bad(r) -> str:
        return "pin_mismatch" if r.get("error") == "pin_mismatch" else "unreachable"
    r = await fetch(src.sums_url(release))
    if r.get("spki_sha256"):
        out["spki_sha256"] = r["spki_sha256"]
    if r.get("error"):
        out["result"], out["detail"] = bad(r), str(r.get("detail") or "")[:300]
        return out                      # a pin mismatch is never folded into unreachable
    st = int(r.get("status") or 0)
    if st == 200 and parse_sums(r.get("text")):
        out["result"] = "ok"
        out["sums_text"] = str(r.get("text") or "")
        out["paths"] = len([k for k in parse_sums(r.get("text")) if not k.startswith("@")])
        # R2a: its signature, over the exact bytes served (a pin mismatch ends the source's check)
        s = await fetch(src.sig_url(release))
        if s.get("error") == "pin_mismatch":
            out["result"], out["detail"] = "pin_mismatch", str(s.get("detail") or "")[:300]
            out.pop("sums_text", None)
            return out
        out.update(_sig(r, s, release))
    elif st in (200, 404):
        t = await fetch(src.tag_api(f"v{release}"))
        if t.get("error"):
            out["result"], out["detail"] = bad(t), str(t.get("detail") or "")[:300]
            return out
        ts = int(t.get("status") or 0)
        if ts not in (200, 404):          # a rate limit, a sign-in page, a server error
            out["result"], out["detail"] = "unreachable", f"HTTP {ts} on the release lookup"
            return out
        out["result"] = "no_release" if ts == 404 else "no_sums"
    else:
        out["result"], out["detail"] = "unreachable", f"HTTP {st}"
        return out
    lt = await fetch(src.latest_api())
    if lt.get("error") == "pin_mismatch":
        out["result"], out["detail"] = "pin_mismatch", str(lt.get("detail") or "")[:300]
        out.pop("sums_text", None)
    elif not lt.get("error") and int(lt.get("status") or 0) == 200:
        m = re.search(r'"tag_name"\s*:\s*"([^"]{1,64})"', str(lt.get("text") or ""))
        out["latest"] = m.group(1) if m else ""
    return out


async def check(cfg, release: str, fetch_github: Fetch,
                fetch_pinned: Callable[[str, str], Awaitable[dict]]) -> dict:
    """The D39 dry run: for `release`, from GitHub always and from the local source when its three
    fields are set (whatever the mode): SHA256SUMS and the latest tag; then whether the parsed sums
    and the latest tags are equal. A pin mismatch is reported as such, never as unreachable."""
    v = selected(cfg)
    gh = _github(v)
    res = {"release": release, "sources": [await _one(fetch_github, gh, release)]}
    lo = _local(v)
    if lo is not None:
        async def pinned(url):
            return await fetch_pinned(url, lo.cert_sha256)
        res["sources"].append(await _one(pinned, lo, release))
    if len(res["sources"]) == 2:
        a, b = res["sources"]
        if a.get("result") == b.get("result") == "ok":
            eq, diff = compare_sums(a.get("sums_text", ""), b.get("sums_text", ""))
            res["sums_equal"], res["differing"] = eq, [d[:200] for d in diff[:50]]
        if a.get("latest") and b.get("latest"):      # only when both sides named a tag
            res["latest_equal"] = a.get("latest") == b.get("latest")
        if b.get("spki_sha256"):
            res["spki_sha256"] = b["spki_sha256"]
    for s in res["sources"]:
        s.pop("sums_text", None)
    return res
