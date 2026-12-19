"""Fleet → Setup → Releases: where Foundry-Router's own code and releases come from (phase 8 R1,
v0.181.357; plan rev 6, D66-D68). The values and their rules are in release_source.py.

    GET  /admin/api/releases           the values, the defaults, what is in effect, who reads it,
                                       the enrolled git servers (to fill the local source from)
                                       and the last check (admin)
    POST /admin/api/config/releases    a subset of the six keys (+ confirm_github_repo): strict
                                       admin; local and both are refused (409 not_ready, D67);
                                       a new GitHub repository needs it typed again (D68)
    POST /admin/api/releases/check     the D39 dry run against each source (strict admin);
                                       from R2a (v0.181.358) also each SHA256SUMS.sig
    POST /admin/api/releases/copy      R3 (v0.181.359): copy the router's own release and
                                       GitHub's newest to the local source's git server
                                       (strict admin; release_copy.py). The save route also
                                       takes release_copy_auto (a bool): the hourly copy
    POST /admin/api/releases/read-account           R5a (v0.181.362, release_read.py): make the
                                       read-only release account on that git server, or a new
                                       token for it (strict admin; no token in an answer)
    POST /admin/api/releases/read-account/check     run its checks again (strict admin)
    POST /admin/api/releases/read-account/remove    delete its token, there and here (strict
                                       admin)
    GET  /v1/foundry/release-source    what is in effect, open (no-store; the read account only
                                       over TLS with a key)

In this release nothing outside the router reads a non-github source (release_source.
READERS_READY is False): the router's install commands and the Client tab name the GitHub
repository saved here.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import time
import urllib.parse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import release_source as RS

log = logging.getLogger(__name__)
router = APIRouter()

CONFIRM_KEY = "confirm_github_repo"
AUTO_KEY = "release_copy_auto"              # R3 (v0.181.359): a bool, not a source setting
SAVE_KEYS = RS.KEYS + (AUTO_KEY,)
ALLOWED = SAVE_KEYS + (CONFIRM_KEY,)
EVENT = "release_source_changed"
LAST_CHECK_KV = "releases_last_check"      # the router's kv table: the last check (no sums text)
FETCH_TIMEOUT = 15.0
MAX_BODY = 2_000_000                        # a SHA256SUMS or a release's API answer is far smaller
CONFIRM_TEXT = ("type the repository name again (confirm_github_repo) to change the GitHub "
                "repository the router's install commands and the Client tab name")
DEFAULT_REPO = RS.DEFAULT_GITHUB_REPO
# what reads the setting in this release, and what still reads GitHub only (honest card text)
# "setting": follows the setting once it can be saved (in R1 only GitHub with the default repository
# is saved or in effect); "github": GitHub DEFAULT_REPO whatever is saved here.
READERS = [
    {"name": "the router's install commands for workstations and slots (Access → Machines)",
     "reads": "setting"},
    {"name": "the router's install commands for git servers (Access → Git servers; always a "
             "GitHub repository, never the local source)", "reads": "setting"},
    {"name": "the Client tab's links and release check", "reads": "setting"},
    {"name": f"the installers (workstation, slot and git server scripts) and what they download: "
             f"GitHub {DEFAULT_REPO}, written in the scripts", "reads": "github"},
    # R4 (v0.181.361): the client reads GET /v1/foundry/release-source (release_source.py there)
    {"name": "the Foundry Client's update check and Update now, from client v0.181.361 on (a "
             "client.update_repo of its own wins)", "reads": "setting"},
    {"name": "the Foundry Client's Setup wizard, from v0.181.361 on", "reads": "setting"},
    {"name": "the deploy's git fetch", "reads": "github"},
]
R1_NOTE = (f"In this release nothing a machine runs changes: the source in effect is GitHub "
           f"{DEFAULT_REPO}, whatever is saved here. Local, Both and another GitHub repository "
           "are refused until the installers follow them too.")


def _svc(request: Request):
    return request.app.state.services


def _err(msg: str, code: str, status: int, **extra) -> JSONResponse:
    return JSONResponse({"error": msg, "code": code, **extra}, status_code=status)


def defaults() -> dict:
    from .config import ReleasesConfig
    return ReleasesConfig().model_dump()


def values_of(cfg) -> dict:
    """The six source values and release_copy_auto, as saved (the card's values)."""
    from .release_copy import auto_on
    return {**RS.selected(cfg), AUTO_KEY: auto_on(cfg)}


def _shown(v) -> str:
    if isinstance(v, bool):
        return "on" if v else "off"
    return str(v or "") or "(empty)"


def _git_servers(svc) -> list:
    """[{name, url, tls_fingerprint}] of the enrolled git servers (the card's "Fill from git
    server", and validate's fingerprint rule)."""
    try:
        from .git_servers import show_fp, store_svc
        rows = store_svc(svc).list()
    except Exception:                                            # noqa: BLE001
        return []
    return [{"name": r["name"], "url": r.get("url") or "",
             "tls_fingerprint": show_fp(r.get("tls_fingerprint") or "")}
            for r in rows if r.get("url")]


def last_check(svc):
    try:
        raw = svc.db.kv_get(LAST_CHECK_KV)
        v = json.loads(raw) if raw else None
    except Exception:                                            # noqa: BLE001
        return None
    return v if isinstance(v, dict) else None


def _spki(svc, cfg) -> str:
    """The local source's SPKI pin from the last check, only while that check saw the
    certificate the saved fingerprint names."""
    c = last_check(svc) or {}
    fp = RS.norm_fp(RS.selected(cfg).get("release_local_fingerprint"))
    if fp and c.get("local_cert_sha256") == fp and isinstance(c.get("spki_sha256"), str):
        return c["spki_sha256"]
    return ""


def effective(svc, request: Request = None, known: bool = False) -> dict:
    """describe() for the router's own release (the open route and the enrollment answers).
    `request`: the one answered; the read-only account's token is in it only over the router's
    own TLS and for a caller with a Foundry key, or `known` (an enrollment or repair answer: its
    code or the machine's key let it in). Without `request` (the admin view) it never is
    (release_read.handout)."""
    from . import __version__, release_read
    cfg = svc.config_store.config
    return RS.describe(cfg, __version__, _spki(svc, cfg), release_read.handout(svc, request, known))


def selected_note(cfg) -> str:
    """What is saved but not in effect (a later release's config, a hand edit, a bad value)."""
    v = RS.selected(cfg)
    sel, m = v["release_source"], RS.mode(cfg)
    notes = [] if sel == m else [f"selected {sel}, in effect {m} in this release"]
    repo, eff = v["release_github_repo"], RS.github_source(cfg).repo
    if repo != eff:
        why = "" if RS.repo_ok(repo) else " (not an owner/repo)"
        notes.append(f"saved repository {repo}{why}, in effect {eff} in this release")
    have = [k for k in RS.LOCAL_KEYS if v.get(k)]
    if have and len(have) != len(RS.LOCAL_KEYS):
        notes.append("the local fields are incomplete, so the local source is not checked")
    elif have and RS._local(v) is None:
        notes.append("the local fields do not pass the save's rules, so the local source is not "
                     "checked")
    return "; ".join(notes)


def note_change(svc, old: dict, new: dict, via: str, request: Request = None) -> dict:
    """An event and a warning alert when any of the six values changed; nothing on a no-op.
    `old`/`new`: the six values (release_source.selected), with release_copy_auto when both
    carry it (R3: the save route; a restore or an import compares the six). A save that changes
    only release_copy_auto (it decides no machine's code source) is the event alone, no alert.
    Returns the changed keys' new values."""
    from .machines import _actor
    keys = RS.KEYS + ((AUTO_KEY,) if AUTO_KEY in old and AUTO_KEY in new else ())
    changed = {k: new.get(k) for k in keys if old.get(k) != new.get(k)}
    if not changed:
        return {}
    actor = _actor() + caller_from(request)
    was = {k: old.get(k) for k in changed}
    text = ", ".join(f"{k}: {_shown(was[k])} -> {_shown(changed[k])}" for k in changed)
    try:
        svc.db.log_event("info", EVENT, f"release source changed by {actor} ({via}): {text}",
                         json.dumps({"event": EVENT, "old": was, "new": changed,
                                     "actor": actor, "via": via}))
    except Exception:                                            # noqa: BLE001
        log.exception("release_source_changed event")
    if set(changed) == {AUTO_KEY}:
        return changed
    try:
        svc.control.raise_alert(
            f"{EVENT}:{time.time_ns()}", "release_source", "warning",
            f"release source changed: {text}"[:300],
            f"The release source (Fleet → Setup → Releases) was changed by {actor} ({via}): "
            f"{text}. It decides where every machine's code comes from; if you didn't do this, "
            "set it back on Fleet → Setup → Releases.", {})
    except Exception:                                            # noqa: BLE001
        pass
    return changed


def caller_from(request) -> str:
    """" from <socket peer>" (the socket's own address, as the .354 transport check reads it,
    never a forwarding header), plus a forwarding header beside it as claimed; "" without a
    request (a restore or an import)."""
    if request is None:
        return ""
    from .users import peer
    try:
        own = peer(request) or "?"
    except Exception:                                            # noqa: BLE001
        own = "?"
    fwd = (request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or "")
    fwd = "".join(ch for ch in fwd if ch.isprintable())[:120].strip()
    return f" from {own}" + (f" (forwarded-for (claimed) {fwd})" if fwd else "")


def _strict_admin(what: str):
    """An admin's sign-in or an admin-scoped key, whatever protect_admin says; never the
    operator chat's in-process admin (the machines._admin_caller rule). None or a 403."""
    from .machines import MachineError, _admin_caller
    try:
        _admin_caller(what)
    except MachineError as e:
        return _err(f"{e} (with admin protection off, open Access → Clients and use an admin "
                    "key in this browser)", "forbidden", 403)
    return None


def _protected(cfg) -> bool:
    """Admin protection on (or users on): every /admin call carries a session or an admin key."""
    ca, ua = getattr(cfg, "client_auth", None), getattr(cfg, "users_auth", None)
    return bool(getattr(ua, "enabled", False)) or bool(getattr(ca, "protect_admin", False))


# ----------------------------------------------------------------------------- fetchers

class PinMismatch(Exception):
    pass


def _tlv(b: bytes, i: int, limit: int = -1) -> tuple:
    """(content start, end) of the DER element at i, which must end by `limit` (its parent's
    end; the whole buffer by default)."""
    limit = len(b) if limit < 0 else limit
    n = b[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        if not 1 <= k <= 4:
            raise ValueError("bad DER length")
        n, i = int.from_bytes(b[i:i + k], "big"), i + k
    if i + n > limit:
        raise ValueError("short DER")
    return i, i + n


def spki_der(der: bytes) -> bytes:
    """The certificate's own SubjectPublicKeyInfo bytes (the 7th field of tbsCertificate counting
    the optional version), not a re-encoding of the key: what curl --pinnedpubkey hashes."""
    s, e = _tlv(der, 0)                     # Certificate
    ts, te = _tlv(der, s, e)                # tbsCertificate
    i, k = ts, 0
    if der[i] == 0xA0:                      # [0] version
        i = _tlv(der, i, te)[1]
    while i < te:
        cs, ce = _tlv(der, i, te)
        if k == 5:                          # serial, signature, issuer, validity, subject, spki
            if der[i] != 0x30:
                raise ValueError("no SubjectPublicKeyInfo")
            return der[i:ce]
        i, k = ce, k + 1
    raise ValueError("no SubjectPublicKeyInfo")


def spki_sha256(der: bytes) -> str:
    """base64 of the SHA-256 of a DER certificate's SubjectPublicKeyInfo (curl's
    --pinnedpubkey sha256// form); "" when the certificate does not parse."""
    try:
        pub = spki_der(der)
    except (ValueError, IndexError):
        return ""
    return base64.b64encode(hashlib.sha256(pub).digest()).decode("ascii")


def _pinned_class():
    from .git_servers import PinnedHTTPS

    class _Pinned(PinnedHTTPS):
        """git_servers.PinnedHTTPS (no CA check; the certificate's SHA-256 must match), telling a
        pin mismatch apart from an unreachable server and keeping the certificate's SPKI pin."""
        spki = ""

        def connect(self):
            http.client.HTTPSConnection.connect(self)
            der = self.sock.getpeercert(binary_form=True) or b""
            got = hashlib.sha256(der).hexdigest().upper()
            if not self.want or not hmac.compare_digest(got, self.want):
                self.sock.close()
                raise PinMismatch(f"the server's certificate SHA-256 is {got.lower()}, not the "
                                  "saved release_local_fingerprint")
            self.spki = spki_sha256(der)
    return _Pinned


def pinned_get(url: str, fingerprint: str, timeout: float = FETCH_TIMEOUT) -> dict:
    """GET over HTTPS with the certificate pinned; redirects only to the same host and port.
    {"status", "text", "spki_sha256"} or {"error": "unreachable" | "pin_mismatch", "detail"}."""
    from .git_servers import norm_fp
    cls = _pinned_class()
    base = urllib.parse.urlsplit(url)
    cur = url
    deadline = time.monotonic() + 2 * timeout              # all hops together
    for _ in range(6):
        left = deadline - time.monotonic()
        if left <= 0:
            return {"error": "unreachable", "detail": "no answer within the time allowed"}
        try:
            u = urllib.parse.urlsplit(cur)
            port = u.port or 443
        except ValueError:
            return {"error": "unreachable", "detail": "a redirect to a bad address"}
        if u.scheme != "https" or not u.hostname or u.hostname != base.hostname \
                or port != (base.port or 443):
            return {"error": "unreachable",
                    "detail": "a redirect to another host (only the pinned host is read)"}
        c = cls(u.hostname, port, norm_fp(fingerprint), min(timeout, left))
        try:
            c.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                      headers={"Accept": "*/*", "User-Agent": "foundry-router"})
            r = c.getresponse()
            loc = r.getheader("Location")
            if r.status in (301, 302, 303, 307, 308) and loc:
                cur = urllib.parse.urljoin(cur, loc)
                if urllib.parse.urlsplit(cur).path.rstrip("/").endswith("/user/login"):
                    # Forgejo's sign-in page (REQUIRE_SIGNIN_VIEW): a 401, never its HTML read
                    # as a release without SHA256SUMS
                    return {"status": 401, "text": "", "spki_sha256": c.spki}
                continue
            buf = bytearray()
            while len(buf) < MAX_BODY:                 # the deadline covers the body too
                if time.monotonic() > deadline:
                    return {"error": "unreachable",
                            "detail": "no answer within the time allowed"}
                chunk = r.read1(min(65536, MAX_BODY - len(buf)))   # one socket read
                if not chunk:
                    break
                buf += chunk
            raw = bytes(buf)
            return {"status": r.status, "text": raw.decode("utf-8", "replace"),
                    "spki_sha256": c.spki}
        except PinMismatch as e:
            return {"error": "pin_mismatch", "detail": str(e)}
        except (OSError, http.client.HTTPException, ValueError) as e:
            return {"error": "unreachable", "detail": f"{type(e).__name__}: {e}"[:300]}
        finally:
            c.close()
    return {"error": "unreachable", "detail": "too many redirects"}


async def github_get(url: str) -> dict:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True,
                                     headers={"User-Agent": "foundry-router"}) as c:
            async with c.stream("GET", url) as r:
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BODY:
                        break
                return {"status": r.status_code,
                        "text": bytes(buf[:MAX_BODY]).decode("utf-8", "replace")}
    except httpx.HTTPError as e:
        return {"error": "unreachable", "detail": f"{type(e).__name__}: {e}"[:300]}


def fetchers():
    """(fetch_github(url), fetch_pinned(url, fingerprint)) for release_source.check; tests
    replace this."""
    import asyncio

    async def fetch_pinned(url, fingerprint):
        return await asyncio.to_thread(pinned_get, url, fingerprint)
    return github_get, fetch_pinned


# ----------------------------------------------------------------------------- routes

@router.get("/admin/api/releases")
async def get_releases(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config
    from . import release_copy, release_read
    return {"values": values_of(cfg), "defaults": defaults(), "effective": effective(svc),
            "selected_note": selected_note(cfg), "readers": READERS, "r1_note": R1_NOTE,
            "git_servers": _git_servers(svc), "save_allowed": list(RS.SAVE_ALLOWED),
            "not_ready": dict(RS.NOT_READY), "check": last_check(svc),
            "copy": release_copy.view(svc), "read_account": release_read.view(svc)}


@router.post("/admin/api/config/releases")
async def set_releases(request: Request):
    """Where every machine's code comes from, only the fields given: {release_source?,
    release_github_repo?, confirm_github_repo? (the new repository typed again),
    release_local_url?, release_local_repo?, release_local_fingerprint?}."""
    svc = _svc(request)
    refused = _strict_admin("changing the release source")
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _err("send a JSON object", "invalid", 400)
    unknown = sorted(str(k) for k in body if k not in ALLOWED)
    if unknown:
        return _err(f"unknown setting: {', '.join(unknown)}", "invalid", 400)
    # release_copy_auto (R3) is a bool, exactly that key; every other value is a string
    bad = sorted(k for k, v in body.items() if k != AUTO_KEY and not isinstance(v, str))
    if bad:
        return _err(f"{', '.join(bad)}: a string", "invalid", 400)
    if AUTO_KEY in body and not isinstance(body[AUTO_KEY], bool):
        return _err(f"{AUTO_KEY}: true or false", "invalid", 400)
    old_all = values_of(svc.config_store.config)
    auto = body.get(AUTO_KEY, old_all[AUTO_KEY])
    old = RS.selected(svc.config_store.config)
    merged = {**old, **{k: v for k, v in body.items() if k in RS.KEYS}}
    values, errors = RS.validate(merged, _git_servers(svc))
    if errors:
        return _err("; ".join(errors), "invalid", 400, errors=errors)
    if values["release_source"] not in RS.SAVE_ALLOWED:              # D67
        m = values["release_source"]
        return _err(f"release_source {m}: {RS.NOT_READY.get(m, 'not in this release')} "
                    "(choose GitHub as the source to save)", "not_ready", 409, mode=m)
    if not RS.REPO_READY and values["release_github_repo"] != DEFAULT_REPO:
        return _err(f"release_github_repo: {RS.NOT_READY_REPO} (keep {DEFAULT_REPO} to save)",
                    "not_ready", 409, setting="release_github_repo")
    if values["release_github_repo"] not in (old["release_github_repo"], DEFAULT_REPO) \
            and body.get(CONFIRM_KEY) != values["release_github_repo"]:   # D68: away from
        # the default (going back to it, as from a hand edit, needs no confirm)
        return _err(CONFIRM_TEXT, "confirm_required", 400)
    d = defaults()
    if not _protected(svc.config_store.config) and (
            any(values[k] != d[k] for k in RS.KEYS) or auto != d[AUTO_KEY]):
        return _err("turn on admin protection (Access → Clients) or users first: with it off "
                    "anyone on the network could get an admin key, and the release source "
                    "decides what code every machine runs", "protection_off", 409)
    keep = {k: values[k] for k in RS.KEYS if values[k] != d[k]}
    if auto:
        keep[AUTO_KEY] = True              # config.yaml keeps it only when on

    def mutate(raw):
        cur = raw.get("releases")
        # keys a later release wrote stay (a roll-forward finds them)
        other = {k: v for k, v in cur.items() if k not in SAVE_KEYS} if isinstance(cur, dict) \
            else {}
        if keep or other:
            raw["releases"] = {**other, **keep}
        else:
            raw.pop("releases", None)      # the defaults: config.yaml keeps no releases table
    svc.config_store.save(mutate)
    note_change(svc, old_all, values_of(svc.config_store.config), "Fleet → Setup → Releases",
                request)
    return {"ok": True, "values": values_of(svc.config_store.config), "effective": effective(svc)}


@router.post("/admin/api/releases/check")
async def check_releases(request: Request):
    """The D39 dry run: SHA256SUMS and the latest tag from GitHub, and from the local source when
    its three fields are saved (whatever the mode). Stored as the last check (no sums text)."""
    from . import __version__
    svc = _svc(request)
    refused = _strict_admin("checking the release sources")
    if refused is not None:
        return refused
    cfg = svc.config_store.config
    fetch_github, fetch_pinned = fetchers()
    res = await RS.check(cfg, __version__, fetch_github, fetch_pinned)
    v = RS.selected(cfg)
    if all(v.get(k) for k in RS.LOCAL_KEYS):
        res["local_cert_sha256"] = RS.norm_fp(v["release_local_fingerprint"])
    res["ts"] = time.time()
    try:
        svc.db.kv_set(LAST_CHECK_KV, json.dumps(res))
    except Exception:                                            # noqa: BLE001
        log.exception("storing the release check")
    note_check(svc, res, request)
    return res


def note_check(svc, res: dict, request: Request = None) -> None:
    """An event for every check; a warning alert when the local certificate differs from the pin,
    the two sources' SHA256SUMS differ (a man in the middle, or a source out of step), or a
    source's SHA256SUMS.sig does not verify or is malformed (R2a, v0.181.358; an unreachable
    .sig is shown but is no problem)."""
    from .machines import _actor
    srcs = res.get("sources") or []
    # a source's signature is named when there is one (R2a); "none" (no .sig) stays quiet
    parts = [f"{s.get('id')}: {s.get('result')}"
             + (f" (signature {s.get('sig')})" if s.get("sig") and s.get("sig") != "none" else "")
             for s in srcs]
    bad = [f"the {s.get('id')} source's certificate differs from the saved fingerprint"
           + (f" ({s.get('detail')[:120]})" if s.get("detail") else "")
           for s in srcs if s.get("result") == "pin_mismatch"]
    if res.get("sums_equal") is False:
        bad.append("the two sources' SHA256SUMS differ ("
                   + ", ".join((res.get("differing") or [])[:5]) + ")")
    other = bool(bad)
    # R2a: a signature that does not verify or is malformed is a problem (unpinned is normal
    # until R2b pins the release key)
    sig_bad = [f"the {s.get('id')} source's SHA256SUMS signature is {s.get('sig')} ("
               + str(s.get("sig_reason") or "")[:120]
               + (f"; key {str(s.get('sig_key'))[:60]}" if s.get("sig_key") else "") + ")"
               for s in srcs if s.get("sig") in RS.SIG_PROBLEMS]
    bad += sig_bad
    hint = ("Compare the certificate with the git server's own record before trusting it. "
            if other else "")
    if sig_bad:
        hint += ("A signature that does not verify or is malformed means SHA256SUMS or its .sig "
                 "changed after signing: install nothing from that source until it is explained.")
    text = (f"release sources checked by {_actor()}{caller_from(request)} for "
            f"v{res.get('release')}: " + ", ".join(parts))
    try:
        svc.db.log_event("warning" if bad else "info", "release_source_checked", text[:500],
                         json.dumps({"event": "release_source_checked", "results": parts,
                                     "problems": bad}))
    except Exception:                                            # noqa: BLE001
        log.exception("release_source_checked event")
    if bad:
        try:
            svc.control.raise_alert(
                "release_source_check:" + hashlib.sha256("; ".join(bad).encode()).hexdigest()[:12],
                "release_source", "warning",
                ("release source check: " + "; ".join(bad))[:300],
                "Check sources on Fleet → Setup → Releases found: " + "; ".join(bad) + ". "
                + hint.strip(), {})
        except Exception:                                        # noqa: BLE001
            pass
    else:
        # a clean check clears earlier check alerts (dismissed ones too), so a later problem,
        # even the same certificate again, alerts afresh
        try:
            for row in svc.db.query(
                    "SELECT dedupe_key FROM cc_alerts WHERE dedupe_key LIKE "
                    "'release_source_check:%' AND status IN ('new','acknowledged','dismissed')"):
                svc.control._resolve(row["dedupe_key"], "a later check of the release sources "
                                                        "found no problem")
        except Exception:                                        # noqa: BLE001
            log.exception("resolving release check alerts")


@router.post("/admin/api/releases/copy")
async def copy_releases(request: Request):
    """R3 (v0.181.359): copy the router's own release and GitHub's newest to the local source's
    git server (release_copy.py). A body is ignored. 202 started, 409 running, or the reason
    the copy cannot run (409 or 503)."""
    import asyncio

    from . import release_copy
    from .machines import _actor
    svc = _svc(request)
    refused = _strict_admin("copying releases to the git server")
    if refused is not None:
        return refused
    out = await asyncio.to_thread(release_copy.start, svc, None, _actor())
    if out.get("started"):
        return JSONResponse({"started": True}, status_code=202)
    extra = {k: out.get(k) for k in ("since", "tag", "step")} if out.get("code") == "running" \
        else {}
    return _err(out.get("text") or "the copy cannot run", out.get("code") or "invalid",
                int(out.get("status") or 409), **extra)


async def _read_account(request: Request, what: str, step) -> JSONResponse:
    """One step of release_read.py for a strict admin. A body is ignored."""
    import asyncio

    from . import release_read
    from .git_servers import GitServerError
    from .machines import _actor
    svc = _svc(request)
    refused = _strict_admin(what)
    if refused is not None:
        return refused
    try:
        out = await asyncio.to_thread(step, svc, _actor(), caller_from(request))
    except GitServerError as e:
        extra = {"checks": e.checks} if getattr(e, "checks", None) else {}
        return _err(str(e), e.code, e.status, **extra,
                    read_account=await asyncio.to_thread(release_read.view, svc))
    except Exception as e:                                       # noqa: BLE001
        # the type alone: an unknown error's text could hold what a call sent
        log.error("%s: %s", what, type(e).__name__)
        return _err(f"{what} failed ({type(e).__name__})", "failed", 500)
    return JSONResponse({**out, "read_account": await asyncio.to_thread(release_read.view, svc)})


@router.post("/admin/api/releases/read-account")
async def make_read_account(request: Request):
    """R5a (v0.181.362): make the read-only release account on the local source's git server, or
    a new token for it. The token is stored only after every check passed (release_read.py)."""
    from . import release_read
    return await _read_account(request, "making the read-only release account",
                               release_read.make)


@router.post("/admin/api/releases/read-account/check")
async def check_read_account(request: Request):
    """R5a: run the read-only release account's checks again with its stored token."""
    from . import release_read
    return await _read_account(request, "checking the read-only release account",
                               release_read.check)


@router.post("/admin/api/releases/read-account/remove")
async def remove_read_account(request: Request):
    """R5a: delete the read-only release account's token on the git server and here. The Forgejo
    user stays."""
    from . import release_read
    return await _read_account(request, "removing the read-only release account",
                               release_read.remove)


@router.get("/v1/foundry/release-source")
async def release_source_open(request: Request):
    """Open (no key): what is in effect, contract foundry.release-source.v1. The read-only
    account's token only for a caller with a key over TLS (release_read.handout)."""
    return JSONResponse(effective(_svc(request), request), headers={"Cache-Control": "no-store"})
