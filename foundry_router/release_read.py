"""The read-only release account on the LAN git server (phase 8 R5a, v0.181.362; D69): a Forgejo
user that can read the release mirror and nothing else, whose token the router gives to the
machines that read the LAN copy, while that source is in effect (Both, from v0.181.363).

    make(svc, by, frm)     make the account, or a new token for it (rotate)
    check(svc, by, frm)    run the checks again with the stored token
    remove(svc, by, frm)   delete the token on the server and here; the Forgejo user stays
    hourly(svc, now)       the checks again after 24 hours (release_copy.auto calls it)
    view(svc)              the `read_account` part of GET /admin/api/releases (no token)
    handout(svc, request)  what a local source entry gains (release_source.describe)

The token's whole value is that it opens one repository. So it is made for that repository alone
(Forgejo's `repositories`), and every new token is tried against the real server before it is
stored: what must work and what must be refused. A check that cannot be decided counts as failed,
never as passed. Must be refused means HTTP 401, 403 or 404; anything else fails. Two probe
repositories of the git server's admin (one private, one public to signed-in users) are made once
and kept, so "another repository" is real.

A failed check shows something OPEN only when the answer proves it (_shows, _add's `opens`): then
the stored token is deleted on the server and here. Any other failure (429, 5xx, an answer that
cannot be read) is undecided: the token is kept, not handed out, and tried again each hour. No
finished check for 72 hours: not handed out either, and one alert names the cause.
Accepted by the owner (2026-12-19), so no check: the account can see the topic labels of every
repository on that server, and the user names shown on the release copy.

Who gets it: a caller with a Foundry key (not a model key), or an enrollment answer, over the router's own TLS.

The token is in the secret store (git_servers.ROUTER_GROUP, which no client key reads; nobody sets
it by hand, secrets_api.py). The account's state is in kv `release_read`, without the token. kv
`release_read_made` keeps, per git server, what this router made there: the user's id, the
certificate, the repositories it is a collaborator of, and `left`, the journal of token names that
may exist there and are not (or no longer) in use. A name is in `left` before its token is made or
replaced, so a router that stops half way finds and deletes it later. The token and the one-time
password never reach an answer, event, alert, log or kv: every text from the git server goes
through release_copy._Ctx.clean, which knows them. Forgejo 16 or newer is needed (an admin makes
another user's token through the API, and a token for one repository, only from there).
A failure is saved as not told yet (`told` False) before its alert, so a stop between the two is
told by the next hourly run.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import logging
import re
import secrets
import time
import types
import urllib.parse
from typing import Optional

from . import client_auth
from . import git_repos as GR
from . import git_servers as GS
from . import proxy_trust
from . import release_copy as RCP
from . import release_source as RS
from .git_servers import GitServerError
from .release_copy import CopyError, _q

log = logging.getLogger(__name__)

USER = "foundry-release-read"
EMAIL = USER + "@noreply.invalid"
SECRET = "RELEASE_READ_TOKEN"               # the store takes UPPER_SNAKE_CASE names only
SET_BY = "release read account "            # + token name: which token the secret holds (_store)
SCOPES = ["read:repository"]
KV = "release_read"
MADE_KV = "release_read_made"    # {server url: {"id", "fingerprint", "repos": [], "left": []}}
EV_MADE, EV_ROTATED = "release_read_made", "release_read_rotated"
EV_REMOVED, EV_FAILED = "release_read_removed", "release_read_check_failed"
ALERT_REFUSED = "release_read_refused"
ALERT_OPEN = "release_read_open"            # something was open: the token was deleted
ALERT_STALE = "release_read_stale"
ALERT_LEFT = "release_read_left:"           # + token name
PROBE = "foundry-read-check-"               # + private | public, under the server's admin
NOBODY = "foundry-read-check-nobody"        # no such user (_token_checks: adding a collaborator)
MIN_FORGEJO = 16                            # POST /admin/users/{u}/tokens exists from here
RECHECK_S = 24 * 3600
STALE_S = 72 * 3600                         # no finished check for this long: not handed out
TIMEOUT = 30.0
REFUSED = (401, 403, 404)
KEYS = ("server", "fingerprint", "repo", "user", "token_id", "token_name", "by", "made_at",
        "checked_at", "ok", "checks", "why", "stale", "told")
NOT_YET = ("not checked yet: the git server has no release with a SHA256SUMS to download. Copy "
           "the release, then Check")
BUSY = "a release copy or another account step runs: wait for it to end"
NO_SECRET = "the token is not in the secret store any more: press New token"


# ----------------------------------------------------------------------------- state

def _kv(svc, key: str) -> dict:
    """A kv's object ({} when there is none). A read that fails raises: "nothing is there" would
    drop a good token or the journal."""
    raw = svc.db.kv_get(key)
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def state(svc) -> dict:
    """kv `release_read` ({} when there is none). While a new token is stored (_store) it holds
    the new state as `next`: that one counts from the moment the secret holds its token."""
    st = _kv(svc, KV)
    nxt = st.pop("next", None)
    if isinstance(nxt, dict) and nxt.get("token_name") and \
            _stored_name(svc) == nxt["token_name"]:
        return nxt
    return st


def _save(svc, st: dict, nxt: Optional[dict] = None) -> None:
    out = {k: st.get(k) for k in KEYS} if st else {}
    if nxt:
        out["next"] = {k: nxt.get(k) for k in KEYS}
    svc.db.kv_set(KV, json.dumps(out))


def _settle(svc) -> None:
    """A router that stopped inside _store left `next` behind: the state that counts is saved."""
    if "next" in _kv(svc, KV):
        _save(svc, state(svc))


def _url(url) -> str:
    return str(url or "").rstrip("/").lower()


def _fp(row: dict) -> str:
    return GS.norm_fp(row.get("tls_fingerprint")).lower()


def _made_all(svc) -> dict:
    return {k: v for k, v in _kv(svc, MADE_KV).items() if isinstance(v, dict)}


def _made(svc, url: str) -> dict:
    return _made_all(svc).get(_url(url)) or {}


def _set_made(svc, url: str, **kw) -> None:
    allr = _made_all(svc)
    allr[_url(url)] = {**(allr.get(_url(url)) or {}), **kw}
    svc.db.kv_set(MADE_KV, json.dumps(allr))


def _note(svc, url: str, name: str) -> None:
    """The journal: a token of that name may be on that server and is not in use."""
    left = _made(svc, url).get("left") or []
    if name not in left:
        _set_made(svc, url, left=[*left, name])


def _forget(svc, url: str, name: str) -> None:
    """Only after a confirmed delete, or once the name is the stored state's own token."""
    left = _made(svc, url).get("left") or []
    if name in left:
        _set_made(svc, url, left=[n for n in left if n != name])


def _union(a, b) -> list:
    return list(dict.fromkeys([*(a or []), *(b or [])]))


def _claim(svc, ctx, uid=None) -> None:
    """The same git server under a new address: an entry with its certificate and the user id the
    server answers now is ours, and moves to the new address. Another certificate is not."""
    url, fp, allr = _url(ctx.row["url"]), _fp(ctx.row), _made_all(svc)
    own = allr.get(url) or {}
    olds = [k for k, v in allr.items() if k != url and fp and v.get("fingerprint") == fp]
    if not olds or own.get("id") is not None:
        return
    if uid is None:
        s, d = _call(ctx, "GET", f"/api/v1/users/{USER}")
        uid = d.get("id") if s == 200 and isinstance(d, dict) else None
    olds = [k for k in olds if uid is not None and allr[k].get("id") == uid]
    for k in olds:
        v = allr.pop(k)
        own = {**own, "id": uid, "fingerprint": fp, "left": _union(own.get("left"), v.get("left")),
               "repos": _union(own.get("repos"), v.get("repos"))}
    if olds:
        allr[url] = own
        svc.db.kv_set(MADE_KV, json.dumps(allr))


def _here(svc, ctx, st: dict) -> bool:
    """The state's token is on the server `ctx` talks to: the same address, or the same
    certificate once _claim moved its entry (no entry is left under the old address)."""
    url = _url(st.get("server"))
    return url == _url(ctx.row["url"]) or \
        (st.get("fingerprint") == _fp(ctx.row) and url not in _made_all(svc))


def _home(svc, st: dict) -> str:
    """The address whose entry holds what is known of the state's server: its own, or the newer
    one its entry moved to (_claim)."""
    url, allr = _url(st.get("server")), _made_all(svc)
    if url in allr:
        return url
    return next((k for k, v in allr.items() if st.get("fingerprint")
                 and v.get("fingerprint") == st["fingerprint"]), url)


def _bound(st: dict, lo) -> bool:
    """The account was made for this local source (git server, certificate, repository)."""
    return bool(st) and lo is not None and _url(st.get("server")) == _url(lo.host) and \
        st.get("fingerprint") == lo.cert_sha256 and \
        str(st.get("repo") or "").lower() == lo.repo.lower()


def _stale(st: dict, now: Optional[float] = None) -> bool:
    return (now or time.time()) - float(st.get("checked_at") or 0) > STALE_S


def _local(svc):
    return RS._local(RS.selected(svc.config_store.config))


def _stored(svc) -> str:
    """The stored value ("" when there is none). Raises SecretStoreError while locked."""
    got = svc.secret_store.bundle([GS.ROUTER_GROUP], [SECRET])
    return got[0]["value"] if got else ""


def _stored_name(svc) -> str:
    """The name of the token the secret holds ("" = none, or a value this module did not store).
    It is written in the same step as the value (_store)."""
    try:
        m = svc.secret_store.meta(GS.ROUTER_GROUP, SECRET)
    except Exception:                                            # noqa: BLE001
        return ""
    by = str(m.get("set_by") or "")
    return by[len(SET_BY):] if m.get("set") and by.startswith(SET_BY) else ""


def _has_token(svc, st: dict) -> bool:
    return bool(st.get("token_name")) and _stored_name(svc) == st["token_name"]


def _secret_row(svc) -> bool:
    try:
        return bool(svc.secret_store.meta(GS.ROUTER_GROUP, SECRET))
    except Exception:                                            # noqa: BLE001
        return False


def _drop_secret(svc) -> None:
    if _secret_row(svc):
        svc.secret_store.delete(GS.ROUTER_GROUP, SECRET)


# ----------------------------------------------------------------------------- calls

def _call(ctx, method: str, path: str, body: Optional[dict] = None,
          token: Optional[str] = None) -> tuple:
    """One API call over the pinned connection (the admin token unless `token` is given).
    (status, answer); CopyError only when the server gave no answer."""
    try:
        return GR.api(ctx.svc, ctx.row, method, path, body=body,
                      token=ctx.token if token is None else token, timeout=TIMEOUT)
    except GitServerError as e:
        raise CopyError(ctx.clean(str(e)), "unreachable") from None


def _raw(ctx, path: str, auth: str) -> tuple:
    """(status, content type, Location, body) of one web or git request; no redirect followed."""
    _u, c = ctx._conn(TIMEOUT)
    try:
        ctx._connect(c, "unreachable")
        c.request("GET", path, headers={"Authorization": auth, "Accept": "*/*",
                                        "User-Agent": "foundry-router"})
        r = c.getresponse()
        return (r.status, str(r.getheader("Content-Type") or ""),
                str(r.getheader("Location") or ""), r.read(RCP.SMALL_CAP))
    except (OSError, http.client.HTTPException) as e:
        raise CopyError(f"cannot reach {ctx.server} ({type(e).__name__})", "unreachable") from None
    finally:
        c.close()


def _why(ctx, st: int, data) -> str:
    """"HTTP <st>" and the server's own message, cleaned before it is cut."""
    msg = data.get("message") if isinstance(data, dict) else ""
    msg = RCP._show(ctx.clean(str(msg or "")), 200)
    return f"HTTP {st}" + (f": {msg}" if msg else "")


def _need(ctx, st: int, data, good: tuple, what: str) -> None:
    if st not in good:
        raise GitServerError(f"{ctx.server} did not {what} ({_why(ctx, st, data)})", "server",
                             502)


# ----------------------------------------------------------------------------- the checks

def _shows(st: int) -> bool:
    """A call that must be refused was let in: 2xx, 3xx, 409 (it exists already) or 422 (only the
    body was wrong). 429, 5xx and the rest prove nothing."""
    return 200 <= st < 400 or st in (409, 422)


def _add(out: list, name: str, ok: Optional[bool], status: int, opens: bool = False,
         say: str = "") -> None:
    """`opens`: the answer proves that the account may do more than read the mirror. `say`: more
    for the texts. Neither is kept in kv or an answer."""
    out.append({"name": name, "ok": ok, "status": int(status), "opens": opens and ok is False,
                "say": say})


def _plain(checks: list) -> list:
    return [{k: c[k] for k in ("name", "ok", "status")} for c in checks]


def _names(checks: list) -> list:
    return [c.get("name") for c in checks if c.get("ok") is False]


def _failed(checks: list) -> str:
    return "; ".join(f"{c['name']} (HTTP {c['status']})" + (f": {c['say']}" if c["say"] else "")
                     for c in checks if c["ok"] is False)


def _only(rows, repo: str) -> bool:
    """A list of repositories that holds nothing but `repo` (an empty list too)."""
    return isinstance(rows, list) and all(
        isinstance(r, dict) and str(r.get("full_name") or "").lower() == repo.lower()
        for r in rows)


def _found(d):
    """The rows of a repos/search answer (None when it is not one)."""
    return d.get("data") if isinstance(d, dict) and d.get("ok") is True else None


def _probe_checks(ctx, out: list) -> None:
    """The two probe repositories are there (made when missing, with the admin token) and have
    the visibility their name says; else "another repository is refused" would prove nothing."""
    owner = ctx.row["admin_user"]
    for kind in ("private", "public"):
        name, want = PROBE + kind, kind == "private"
        path = f"/api/v1/repos/{_q(owner)}/{name}"
        s, d = _call(ctx, "GET", path)
        if s == 404:
            s, d = _call(ctx, "POST", f"/api/v1/admin/users/{_q(owner)}/repos", {
                "name": name, "private": want, "auto_init": True, "default_branch": "main",
                "description": "Foundry's read check: the release read account must not see "
                               "this. Keep it."})
            if s in (200, 201):
                s, d = _call(ctx, "GET", path)
        _add(out, f"the probe repository {owner}/{name} is there and {kind}",
             s == 200 and _only([d], f"{owner}/{name}") and d.get("private") is want, s)


def _collabs(ctx, uid) -> tuple:
    """(status, whether the answer lists nothing but the mirror, the other repositories it
    names), with the admin token: what the account owns or is a collaborator of. Without the
    user's id nothing is asked (uid=0 would list every repository): undecided."""
    if not uid:
        return 0, False, []
    s, d = _call(ctx, "GET", f"/api/v1/repos/search?uid={int(uid)}&limit=50")
    rows, mirror = _found(d) if s == 200 else None, f"{ctx.owner}/{ctx.repo}"
    names = [str(r["full_name"]) for r in rows if isinstance(r, dict) and r.get("full_name")] \
        if isinstance(rows, list) else []
    return s, _only(rows, mirror), [n for n in names if n.lower() != mirror.lower()]


def _collab_check(ctx, uid, out: list) -> None:
    s, ok, others = _collabs(ctx, uid)
    say = ", ".join(RCP._show(ctx.clean(n), 100) for n in others[:5])
    _add(out, "the account is a collaborator of no other repository", ok, s, opens=bool(others),
         say=f"it is one of {say}; this router did not add it there, so take it off in Forgejo "
             "(the repository → Settings → Collaborators)" if others else "")


def _account_checks(ctx, uid, out: list) -> None:
    """With the admin token: the account as the server holds it."""
    s, d = _call(ctx, "GET", f"/api/v1/users/{USER}")
    d = d if s == 200 and isinstance(d, dict) else {}
    _add(out, "the account is active, private and restricted, and no admin",
         d.get("is_admin") is False and d.get("restricted") is True
         and uid is not None and d.get("id") == uid and d.get("active") is True
         and d.get("prohibit_login") is False and d.get("visibility") == "private", s,
         opens=d.get("is_admin") is True or d.get("restricted") is False)
    s, d = _call(ctx, "GET", f"{ctx.base}/collaborators/{USER}/permission")
    perm = d.get("permission") if s == 200 and isinstance(d, dict) else None
    _add(out, "the account's permission on the mirror is read", perm == "read", s,
         opens=perm in ("write", "admin", "owner"))
    _collab_check(ctx, uid, out)
    s, d = _call(ctx, "GET", f"/api/v1/users/{USER}/orgs")
    _add(out, "the account is in no organisation", s == 200 and d == [], s,
         opens=s == 200 and isinstance(d, list) and d != [])


def _git_advert(ctx, repo: str, service: str, auth: str) -> tuple:
    """(status, whether the answer is that service's ref advertisement)."""
    owner, name = repo.split("/", 1)
    s, ctype, _loc, body = _raw(ctx, f"/{_q(owner)}/{_q(name)}.git/info/refs?service={service}",
                                auth)
    return s, ctype.startswith(f"application/x-{service}-advertisement") and \
        f"# service={service}".encode() in body[:200]


def _release_tag(ctx) -> tuple:
    """(status, whether the LAN's releases were listed, the tag of one with SHA256SUMS or "")."""
    s, d = _call(ctx, "GET", f"{ctx.base}/releases?limit=50")
    listed = s == 200 and isinstance(d, list)
    for r in d if listed else []:
        if isinstance(r, dict) and r.get("draft") is not True \
                and isinstance(r.get("tag_name"), str) and "SHA256SUMS" in RCP._lan_assets(r):
            return s, True, r["tag_name"]
    return s, listed, ""


def _download(ctx, path: str, auth: str) -> tuple:
    """(status, body) of a release file; redirects on the same host and port only (any other
    redirect is the answer itself, so it fails)."""
    base = urllib.parse.urlsplit(ctx.row["url"])
    s = 0
    for _hop in range(RCP.MAX_REDIRECTS + 1):
        s, _ct, loc, body = _raw(ctx, path, auth)
        if s not in (301, 302, 303, 307, 308) or not loc:
            return s, body
        try:
            n = urllib.parse.urlsplit(urllib.parse.urljoin(ctx.row["url"] + path, loc))
            same = n.scheme == "https" and n.hostname == base.hostname and \
                (n.port or 443) == (base.port or 443)
        except ValueError:
            same = False
        if not same:
            return s, b""
        path = (n.path or "/") + (f"?{n.query}" if n.query else "")
    return s, b""


def _basic(tok: str) -> str:
    return "Basic " + base64.b64encode(f"{USER}:{tok}".encode()).decode("ascii")


def _token_checks(ctx, tok: str, out: list) -> None:
    """With the account's own token, against the real server."""
    mirror, admin = f"{ctx.owner}/{ctx.repo}", ctx.row["admin_user"]
    basic = _basic(tok)

    # -- must work
    s, d = _call(ctx, "GET", ctx.base, token=tok)
    p = d.get("permissions") if isinstance(d, dict) else None
    p = p if isinstance(p, dict) else {}
    shut = p.get("push") is False and p.get("admin") is False
    _add(out, "reads the mirror, and may not write it",
         s == 200 and _only([d], mirror) and p.get("pull") is True and shut, s,
         opens=s == 200 and (p.get("push") is True or p.get("admin") is True))
    s, ok = _git_advert(ctx, mirror, "git-upload-pack", basic)
    _add(out, "git can fetch the mirror", s == 200 and ok, s)
    s, listed, tag = _release_tag(ctx)
    if tag:
        s, body = _download(ctx, f"/{_q(ctx.owner)}/{_q(ctx.repo)}/releases/download/{_q(tag)}/"
                                 "SHA256SUMS", basic)
        _add(out, "downloads a release file",
             s == 200 and bool(RS.parse_sums(body.decode("utf-8", "replace"))), s)
    else:                                  # no release yet: not checked, so not usable yet
        _add(out, "downloads a release file", None if listed else False, s)

    # -- must be refused
    def refused(name: str, st: int) -> None:
        _add(out, name, st in REFUSED, st, opens=_shows(st))

    for kind in ("private", "public"):
        s, _d = _call(ctx, "GET", f"/api/v1/repos/{_q(admin)}/{PROBE}{kind}", token=tok)
        refused(f"another repository ({kind}): API read", s)
        s, _ok = _git_advert(ctx, f"{admin}/{PROBE}{kind}", "git-upload-pack", basic)
        refused(f"another repository ({kind}): git fetch", s)
    s, d = _call(ctx, "GET", "/api/v1/repos/search?limit=50", token=tok)
    _add(out, "the repository search shows only the mirror",
         s in REFUSED or (s == 200 and _only(_found(d), mirror)), s, opens=_shows(s))
    for name, path in (("the user search", "/api/v1/users/search"),
                       ("the account's own profile", "/api/v1/user"),
                       ("the admin's user list", "/api/v1/admin/users")):
        s, _d = _call(ctx, "GET", path, token=tok)
        refused(name, s)
    # Forgejo (v11 to v17) runs this route's handler before its token scope check, so it answers
    # 200 to any token: an exactly empty list shows nothing and passes. Only this check has that
    # rule; any row (the mirror's own organisation too) or any other body fails.
    s, d = _call(ctx, "GET", "/api/v1/orgs", token=tok)
    _add(out, "the organisation list", s in REFUSED or (s == 200 and d == []), s,
         opens=_shows(s))
    s, d = _call(ctx, "GET", "/api/v1/user/repos?limit=50", token=tok)
    _add(out, "the account's repository list shows only the mirror",
         s in REFUSED or (s == 200 and _only(d, mirror)), s, opens=_shows(s))
    s, _ok = _git_advert(ctx, mirror, "git-receive-pack", basic)
    refused("git push to the mirror", s)
    # the bodies are empty on purpose: a 422 says the permission passed, and nothing is made. An
    # empty body would add an existing user with write access, so the collaborator is nobody.
    for name, method, path in (
            ("making a release", "POST", f"{ctx.base}/releases"),
            ("making a repository", "POST", "/api/v1/user/repos"),
            ("making an organisation", "POST", "/api/v1/orgs"),
            ("adding a collaborator", "PUT", f"{ctx.base}/collaborators/{NOBODY}")):
        s, _d = _call(ctx, method, path, {}, token=tok)
        refused(name, s)


# ----------------------------------------------------------------------------- tokens on the server

def _drop(ctx, name: str) -> str:
    """Delete the account's token of that name (Forgejo takes the id or the name; a name never
    meets another token's id) and read the list back. "" or why it may still be there."""
    path = f"/api/v1/admin/users/{USER}/tokens"
    try:
        s, d = _call(ctx, "DELETE", f"{path}/{_q(name)}")
        if s not in (200, 204, 404):
            return _why(ctx, s, d)
        s, d = _call(ctx, "GET", f"{path}?limit=50")
    except CopyError as e:
        return str(e)
    if s == 404 or (s == 200 and isinstance(d, list) and
                    all(isinstance(t, dict) and t.get("name") != name for t in d)):
        return ""
    return "it is still listed after the delete" if s == 200 else _why(ctx, s, d)


def _left(svc, url: str, server: str, name: str, why: str, quiet: bool = False) -> str:
    """A token that could not be deleted: it stays in the journal, and is told (`quiet`: not
    again while its alert is there). Returns the warning."""
    _note(svc, url, name)
    text = (f"the token {name} of {USER} could not be deleted on {server} ({why}): it may still "
            "work there")
    if not (quiet and _told(svc, ALERT_LEFT + name)):
        RCP._raise(svc, ALERT_LEFT + name, f"A release read token is left on {server}",
                   text[0].upper() + text[1:] + ". The router tries again every hour while that "
                   f"git server is enrolled. By hand: delete the user {USER} there (Forgejo: Site "
                   "administration → User accounts).")
    return text


def _drop_or_tell(svc, ctx, name: str, quiet: bool = False) -> str:
    """Delete a token of the journal: "" (confirmed, the name leaves the journal) or the
    warning."""
    why = _drop(ctx, name)
    if why:
        return _left(svc, ctx.row["url"], ctx.server, name, why, quiet)
    _forget(svc, ctx.row["url"], name)
    RCP._resolve(svc, ALERT_LEFT + name, "the token was deleted on the git server")
    return ""


def _told(svc, key: str) -> bool:
    try:
        return bool(svc.db.query_one("SELECT 1 AS x FROM cc_alerts WHERE dedupe_key=? AND status "
                                     "IN ('new','acknowledged','dismissed')", (key,)))
    except Exception:                                            # noqa: BLE001
        return False


def _retry_left(svc, ctx) -> None:
    """The journal's names on this server, deleted now. Never the stored state's own token: that
    name is there when the router stopped after it was stored."""
    _claim(svc, ctx)
    cur = state(svc).get("token_name")
    for n in list(_made(svc, ctx.row["url"]).get("left") or []):
        if n == cur:
            _forget(svc, ctx.row["url"], n)
        else:
            _drop_or_tell(svc, ctx, n, quiet=True)
    if not cur and _stored_name(svc):                   # a Remove that stopped half way
        _drop_secret(svc)


def _row_with(svc, fp: str) -> Optional[dict]:
    """The enrolled git server with that certificate."""
    try:
        rows = GS.store_svc(svc).list()
    except Exception:                                            # noqa: BLE001
        return None
    return next((r for r in rows if fp and r.get("enrolled_ts") and _fp(r) == fp), None)


def _retry_elsewhere(svc, lo) -> None:
    """The journal's names on every git server that is not the saved local source."""
    cur = state(svc).get("token_name")
    for url, v in _made_all(svc).items():
        if lo is not None and (url == _url(lo.host) or v.get("fingerprint") == lo.cert_sha256):
            continue
        for n in list(v.get("left") or []):
            if n == cur:
                _forget(svc, url, n)
            else:
                _drop_old(svc, {"server": url, "fingerprint": v.get("fingerprint"),
                                "token_name": n}, quiet=True)


def _drop_old(svc, st: dict, ctx=None, tok: str = "", quiet: bool = False) -> str:
    """Delete the token of an earlier state on the server it was made on. "" or the warning.
    `tok`: its value, when the caller had it (never shown, whatever the server says)."""
    name = st.get("token_name")
    if not name:
        return ""
    url = _home(svc, st)
    if ctx is not None and _here(svc, ctx, st):
        return _drop_or_tell(svc, ctx, name)
    row = RCP._enrolled_row(svc, st["server"]) or _row_with(svc, st.get("fingerprint"))
    if row is None:
        return _left(svc, url, url, name, "that git server is not enrolled any more", quiet)
    other = None
    try:
        other = RCP._Ctx(svc, row, GR._admin_token(svc, row["name"]),
                         types.SimpleNamespace(repo=st.get("repo") or "/"), "")
        _hide(other, tok)
        _claim(svc, other)
        if not _here(svc, other, st):
            return _left(svc, url, url, name, "that git server is not enrolled any more", quiet)
        return _drop_or_tell(svc, other, name, quiet)
    except (GitServerError, CopyError) as e:
        return _left(svc, _home(svc, st), row["name"], name, str(e), quiet)
    finally:
        if other is not None:
            other.token = ""
            other.hide.clear()


# ----------------------------------------------------------------------------- one run

def _hide(ctx, tok: str) -> None:
    if tok:
        ctx.hide |= {tok, _basic(tok).split()[1]}


@contextlib.contextmanager
def _run(svc):
    """The copy's lock (one copy or one of these at a time) and its target, with the admin token
    and the stored token known to `clean`."""
    if not RCP._LOCK.acquire(blocking=False):
        raise GitServerError(BUSY, "busy", 409)
    ctx = None
    try:
        _settle(svc)
        try:
            ctx = RCP._prepare(svc)
        except CopyError as e:
            raise GitServerError(str(e), e.step, RCP.NOT_READY_STATUS.get(e.step, 409)) from None
        with contextlib.suppress(Exception):
            _hide(ctx, _stored(svc))
        try:
            yield ctx
        except CopyError as e:
            raise GitServerError(ctx.clean(str(e)), "unreachable", 502) from None
    finally:
        if ctx is not None:
            ctx.token = ""
            ctx.hide.clear()
        RCP._LOCK.release()


def _needs_version(ctx) -> None:
    """Before anything is made: the server can make another user's token through the API."""
    s, d = _call(ctx, "GET", "/api/v1/version")
    v = str(d.get("version") or "") if s == 200 and isinstance(d, dict) else ""
    m = re.match(r"([0-9]{1,4})\.", v)
    if not m:
        raise GitServerError(f"{ctx.server} did not say its Forgejo version "
                             f"({_why(ctx, s, d)}): nothing was changed there", "no_version", 502)
    if int(m.group(1)) < MIN_FORGEJO:
        raise GitServerError(f"{ctx.server} runs Forgejo {RCP._show(ctx.clean(v), 40)}, and the "
                             f"read account needs {MIN_FORGEJO} or newer: update Forgejo, then "
                             "try again. Nothing was changed there", "old_forgejo", 409)


def _needs_mirror(ctx) -> None:
    s, d = _call(ctx, "GET", ctx.base)
    if s == 404:
        raise GitServerError(f"there is no {ctx.owner}/{ctx.repo} on {ctx.server} yet: copy the "
                             "release first (Copy now)", "no_mirror", 409)
    _need(ctx, s, d, (200,), f"answer for {ctx.owner}/{ctx.repo}")
    if not isinstance(d, dict) or d.get("mirror") is not True or \
            not GR._same_remote(d.get("original_url"), ctx.gh_git):
        raise GitServerError(f"{ctx.owner}/{ctx.repo} on {ctx.server} is not a mirror of "
                             f"https://github.com/{ctx.gh_repo}: the account is made for the "
                             "copy of the public repository only", "not_mirror", 409)


def _user(ctx) -> int:
    """The account's user id: made now, or the one this router made before (the id the server
    answers is the recorded one)."""
    svc, url = ctx.svc, ctx.row["url"]
    s, d = _call(ctx, "GET", f"/api/v1/users/{USER}")
    if s == 200:
        uid = d.get("id") if isinstance(d, dict) else None
        if isinstance(uid, int):
            _claim(svc, ctx, uid)
        s2, repos = _call(ctx, "GET", f"/api/v1/users/{USER}/repos?limit=1")
        bad = "this router did not make it" if not isinstance(uid, int) \
            or uid != _made(svc, url).get("id") else \
            "it is an admin" if d.get("is_admin") is not False else \
            "it has repositories, or they cannot be read" if s2 != 200 or repos != [] else ""
        if bad:
            e = GitServerError(f"{ctx.server} already has a user {USER}, and {bad}: nothing "
                               "was changed. Delete or rename it in Forgejo (Site "
                               "administration → User accounts), then try again",
                               "foreign_user", 409)
            # our own user, proven to be more than a reader: make() deletes its token
            e.opens = bad if isinstance(uid, int) and uid == _made(svc, url).get("id") and (
                d.get("is_admin") is True or (s2 == 200 and isinstance(repos, list) and repos)) \
                else ""
            raise e
        _set_made(svc, url, fingerprint=_fp(ctx.row))
        return uid
    if s != 404:
        _need(ctx, s, d, (200,), f"look up {USER}")
    pw = secrets.token_urlsafe(48)
    ctx.hide.add(pw)
    err = None
    try:
        s, d = _call(ctx, "POST", "/api/v1/admin/users", {
            "username": USER, "email": EMAIL, "password": pw, "must_change_password": False,
            "restricted": True, "visibility": "private", "send_notify": False})
    except CopyError as e:
        s, d, err = 0, None, e
    finally:
        pw = ""
    # read back: the user may be there though the call broke (there was none a moment ago)
    s2, u = _call(ctx, "GET", f"/api/v1/users/{USER}")
    uid = u.get("id") if s2 == 200 and isinstance(u, dict) and u.get("email") == EMAIL else None
    if isinstance(uid, int):
        _set_made(svc, url, id=uid, fingerprint=_fp(ctx.row), repos=[])
    if err is not None:
        raise err
    _need(ctx, s, d, (200, 201), f"make the user {USER}")
    if not isinstance(uid, int):
        raise GitServerError(f"{ctx.server} said it made the user {USER}, but does not show it",
                             "server", 502)
    return uid


def _leave_old_repos(svc, ctx, uid) -> None:
    """The saved local repository changed: take the account off the repositories this router
    added it to before, and only off those. Nothing is taken away while the account is also a
    collaborator of another repository (the check after this refuses that).
    The old token stays valid until a new one is stored, but with its repository gone it opens
    nothing. A failure in between loses nothing that is in use: the old token was made for
    another source, so it is not handed out; its state is marked, so it is not after the source
    is changed back either."""
    url = ctx.row["url"]
    _s, _ok, others = _collabs(ctx, uid)
    ours = _made(svc, url).get("repos") or []
    if any(n.lower() not in [r.lower() for r in ours] for n in others):
        return
    for n in others:
        st = state(svc)
        if st.get("token_name") and st.get("ok") and _here(svc, ctx, st) \
                and str(st.get("repo") or "").lower() == n.lower():
            _save(svc, {**st, "ok": False, "why": f"its access to {n} was taken away for "
                                                  f"{ctx.owner}/{ctx.repo}: press New token"})
        path = "/api/v1/repos/" + "/".join(_q(p) for p in n.split("/", 1)) + \
            f"/collaborators/{USER}"
        s, d = _call(ctx, "DELETE", path)
        _need(ctx, s, d, (200, 204, 404), f"take {USER} off {n}")
        s, d = _call(ctx, "GET", path)
        _need(ctx, s, d, (404,), f"take {USER} off {n}")
        ours = [r for r in ours if r.lower() != n.lower()]
        _set_made(svc, url, repos=ours)


def _new_token(ctx, name: str) -> tuple:
    """(id, token), read back with the scope and the one repository it must have. A token that
    may be there after a failure is deleted, or told."""
    path = f"/api/v1/admin/users/{USER}/tokens"
    mirror = f"{ctx.owner}/{ctx.repo}"
    try:
        s, d = _call(ctx, "POST", path, {
            "name": name, "scopes": SCOPES,
            "repositories": [{"owner": ctx.owner, "name": ctx.repo}]})
        a = d if isinstance(d, dict) else {}
        tok, tid = a.get("sha1"), a.get("id")
        if isinstance(tok, str):
            _hide(ctx, tok)
        _need(ctx, s, d, (200, 201), "make the token")
        if not isinstance(tok, str) or not GS.TOKEN_RE.fullmatch(tok) \
                or not isinstance(tid, int):
            raise GitServerError(f"{ctx.server}'s answer for the new token has no token in it",
                                 "server", 502)
        s, rows = _call(ctx, "GET", f"{path}?limit=50")
        mine = [t for t in rows if isinstance(t, dict) and t.get("id") == tid] \
            if s == 200 and isinstance(rows, list) else []
        if len(mine) != 1 or mine[0].get("name") != name or mine[0].get("scopes") != SCOPES:
            raise GitServerError(f"{ctx.server} does not list the new token with the scope "
                                 f"{SCOPES[0]} alone (HTTP {s})", "server", 502)
        repos = mine[0].get("repositories")      # null: every repository
        if not repos or len(repos) != 1 or not _only(repos, mirror):
            raise GitServerError(f"{ctx.server} does not limit the new token to the one "
                                 f"repository {mirror}: the token was not kept", "server", 502)
    except BaseException:
        _drop_or_tell(ctx.svc, ctx, name)
        raise
    return tid, tok


def _store(svc, tok: str, name: str, st: dict) -> None:
    """The token into the secret store and the state into kv. The one step that changes over is
    the secret's write: it holds the value and the token's name together, and from then on
    state() reads `next`. So a router that stops anywhere in here has the old token with the old
    state, or the new token with the new one."""
    ss = svc.secret_store
    if not _secret_row(svc):
        ss.define(GS.ROUTER_GROUP, SECRET, "",
                  "the read-only release account's token (made and read only by the router)")
    _save(svc, state(svc), nxt=st)
    ss.set_value(GS.ROUTER_GROUP, SECRET, tok, SET_BY + name)
    _save(svc, st)


def _tell_failed(svc, ctx, checks: list, by: str, frm: str, note: str, what: str = "") -> None:
    """The event, and the alert: raised anew (also when an earlier one was dismissed), because
    this is only called for news. A deleted token has its own alert. Then the state is marked as
    told (_tell_pending)."""
    title = f"The read-only release account on {ctx.server} " + \
        ("cannot be checked any more" if what else "failed its checks")
    what = what or "Failed: " + _failed(checks)
    RCP._event(svc, "warning", EV_FAILED,
               f"{title[0].lower() + title[1:]} ({by}{frm}). {note} {what}",
               {"server": ctx.server, "failed": _names(checks), "actor": by})
    key = ALERT_OPEN if any(c["opens"] for c in checks) else ALERT_REFUSED
    RCP._resolve(svc, key, "told again")
    RCP._raise(svc, key, title, f"{note} The account must read the release mirror "
               f"{ctx.owner}/{ctx.repo} and nothing else. See Fleet → Setup → Releases "
               f"(Read-only account). {what}.")
    st = state(svc)
    if st.get("told") is False:
        _save(svc, {**st, "told": True})


def _tell_pending(svc) -> None:
    """A router that stopped between saving a failure and telling it: told now."""
    st = state(svc)
    if st.get("told") is not False:
        return
    title = f"The read-only release account on {st.get('server')} failed its checks"
    text = f"{str(st.get('why') or '')[:1500]} See Fleet → Setup → Releases (Read-only account)."
    RCP._event(svc, "warning", EV_FAILED, f"{title[0].lower() + title[1:]}. {text}",
               {"server": st.get("server"), "actor": "the hourly check"})
    key = ALERT_REFUSED if st.get("token_name") else ALERT_OPEN
    RCP._resolve(svc, key, "told again")
    RCP._raise(svc, key, title, text)
    _save(svc, {**st, "told": True})


def _burn(svc, ctx, st: dict, name: str) -> tuple:
    """Something is open to the account: its stored token goes, on the server and here. The state
    keeps the failed checks. (what to say, the warning or "")."""
    _note(svc, ctx.row["url"], name)
    st = {**st, "token_id": None, "token_name": "", "ok": False, "stale": ""}
    _save(svc, st)
    _drop_secret(svc)
    warning = _drop_or_tell(svc, ctx, name)
    said = ("The stored token is deleted here, but could not be deleted on the git server yet."
            if warning else "The token was deleted on the git server.")
    _save(svc, {**st, "why": f"{st['why']}. {said}"})
    return said, warning


def make(svc, by: str = "", frm: str = "") -> dict:
    """Make the account, or a new token for it. The new token is stored only after it passed
    every check; then the old one is deleted on the server."""
    with _run(svc) as ctx:
        _needs_version(ctx)
        _needs_mirror(ctx)
        lo, url, mirror = _local(svc), ctx.row["url"], f"{ctx.owner}/{ctx.repo}"
        st = {"server": lo.host, "fingerprint": lo.cert_sha256, "repo": lo.repo, "user": USER,
              "by": by}
        try:
            uid = _user(ctx)
        except GitServerError as e:
            old, checks = state(svc), []
            if not getattr(e, "opens", "") or not old.get("token_name") \
                    or not _here(svc, ctx, old):
                raise
            _add(checks, "the account is no admin and has no repositories of its own", False, 200,
                 opens=True, say=e.opens)
            raise _refused(svc, ctx, st, old, checks, "", by, frm) from None
        _retry_left(svc, ctx)
        _leave_old_repos(svc, ctx, uid)
        checks: list = []
        _collab_check(ctx, uid, checks)
        if not _failed(checks):
            checks.clear()
            s, d = _call(ctx, "PATCH", f"/api/v1/admin/users/{USER}", {
                "login_name": USER, "source_id": 0, "admin": False, "restricted": True,
                "active": True, "max_repo_creation": 0, "allow_create_organization": False})
            _need(ctx, s, d, (200,), f"set up the user {USER}")
            # recorded before it is there, so a later change of the repository finds it
            _set_made(svc, url, repos=_union(_made(svc, url).get("repos"), [mirror]))
            s, d = _call(ctx, "PUT", f"{ctx.base}/collaborators/{USER}", {"permission": "read"})
            _need(ctx, s, d, (200, 201, 204), f"add {USER} to {mirror}")
            _probe_checks(ctx, checks)
            _account_checks(ctx, uid, checks)
            if not _failed(checks):                  # it is a collaborator of the mirror alone
                _set_made(svc, url, repos=[mirror])
        old = state(svc)
        had = bool(old.get("token_name"))
        warning = name = ""
        if not _failed(checks):
            name = "foundry-release-read-" + time.strftime("%Y%m%d%H%M%S", time.gmtime())
            while name in (old.get("token_name"), *(_made(svc, url).get("left") or [])):
                name += "-2"
            _note(svc, url, name)
            tid, tok = _new_token(ctx, name)
            kept = ok = False
            try:
                _token_checks(ctx, tok, checks)
                if not _failed(checks):
                    now = time.time()
                    ok = all(c["ok"] is True for c in checks)
                    if had:
                        _note(svc, _home(svc, old), old["token_name"])
                    _store(svc, tok, name, {
                        **st, "token_id": tid, "token_name": name, "made_at": now,
                        "checked_at": now, "ok": ok, "checks": _plain(checks),
                        "why": "" if ok else NOT_YET, "stale": ""})
            finally:
                tok = ""
                kept = state(svc).get("token_name") == name
                if not kept:
                    warning = _drop_or_tell(svc, ctx, name)
        if _failed(checks):
            raise _refused(svc, ctx, st, old, checks, warning, by, frm)
        _forget(svc, url, name)
        warning = _drop_old(svc, old, ctx) if had else ""
        RCP._event(svc, "info", EV_ROTATED if had else EV_MADE,
                   f"the read-only release account on {ctx.server} got "
                   f"{'a new' if had else 'its'} token {name} ({by}{frm})",
                   {"server": ctx.server, "token_name": name, "actor": by})
        RCP._resolve(svc, ALERT_STALE, "a new token was made")
        for key in (ALERT_REFUSED, ALERT_OPEN):          # nothing failed, or it was not stored
            RCP._resolve(svc, key, "a new token was made and checked")
        return {"ok": True, "warning": warning}


def _refused(svc, ctx, st: dict, old: dict, checks: list, warning: str, by: str,
             frm: str) -> GitServerError:
    """A new token failed its checks (it is deleted, nothing was stored): the state, the event
    and the alert. The old token belongs to the same user, so what is open to the new one is open
    to it too: then it is deleted as well. An undecided failure leaves it in use."""
    had, opens = bool(old.get("token_name")), any(c["opens"] for c in checks)
    new = {**st, "checked_at": time.time(), "ok": False, "checks": _plain(checks),
           "why": "failed: " + _failed(checks), "told": False}
    note = "No new token was stored."
    if not had:
        _save(svc, new)
    elif opens and _here(svc, ctx, old):
        said, w = _burn(svc, ctx, new, old["token_name"])
        note += " The old token has the same rights. " + said
        warning = "; ".join(x for x in (warning, w) if x)
    elif not _bound(old, _local(svc)):
        note += " The old token is for another git server or repository and is not used."
    else:
        _save(svc, {**old, "why": f"a new token was not stored ({new['why']}); this one is "
                                  "unchanged"})
        note += " The old token is unchanged."
    _tell_failed(svc, ctx, checks, by, frm, note)
    e = GitServerError(f"the account did not pass its checks. {note} Failed: {_failed(checks)}"
                       + (f". And {warning}" if warning else ""), "refused", 502)
    e.checks = _plain(checks)
    return e


def check(svc, by: str = "", frm: str = "", hourly: bool = False) -> dict:
    """The checks again with the stored token. One that shows something open deletes the token,
    any other failure stops the hand-out. A check that could not be finished and found nothing
    leaves the last result as it was."""
    with _run(svc) as ctx:
        st = state(svc)
        if not st.get("token_name"):
            raise GitServerError("there is no read-only account yet: make it first",
                                 "no_account", 409)
        if not _bound(st, _local(svc)):
            raise GitServerError("the account was made for another git server or repository: "
                                 "press New token", "other_source", 409)
        if not _has_token(svc, st):
            raise GitServerError(NO_SECRET, "no_read_token", 409)
        with contextlib.suppress(Exception):
            _retry_left(svc, ctx)
        checks: list = []
        cut = None
        try:
            _probe_checks(ctx, checks)
            _account_checks(ctx, _made(svc, ctx.row["url"]).get("id"), checks)
            _token_checks(ctx, _stored(svc), checks)
        except CopyError as e:
            cut = e
        except Exception as e:                                   # noqa: BLE001
            # undecided too; the type alone, its text could hold what a call sent
            cut = GitServerError(f"the check broke ({type(e).__name__})", "undecided", 502)
        bad, opens = _failed(checks), any(c["opens"] for c in checks)
        if cut is not None and not bad:
            _save(svc, {**st, "why": f"the last check could not be finished: {cut}"[:500]})
            raise cut
        ok = not bad and all(c["ok"] is True for c in checks)
        before = _names([c for c in st.get("checks") or [] if isinstance(c, dict)])
        # the hourly check tells the same set of failures once
        news = bool(bad) and (opens or not hourly or set(_names(checks)) != set(before))
        gone = not bad and not ok and st.get("ok") is True
        new = {**st, "checked_at": time.time(), "ok": ok, "checks": _plain(checks), "stale": "",
               "why": "failed: " + bad if bad else "" if ok else NOT_YET,
               "told": False if news or gone else st.get("told") if bad else None}
        note = warning = ""
        if opens:
            note, warning = _burn(svc, ctx, new, st["token_name"])
        else:
            _save(svc, new)
        RCP._resolve(svc, ALERT_STALE, "a later check was finished")
        if bad:
            note = note or "Its token is not handed out until a later check passes."
            if news:
                _tell_failed(svc, ctx, checks, by, frm, note)
        elif ok:
            RCP._resolve(svc, ALERT_REFUSED, "a later check passed")
        elif st.get("ok") is True:
            note = "Its token is not handed out until a later check passes."
            _tell_failed(svc, ctx, checks, by, frm, note,
                         "The git server has no release with a SHA256SUMS to download any more: "
                         "copy the release")
        elif before:
            RCP._resolve(svc, ALERT_REFUSED, "what failed passes again; no release to download "
                                             "is there yet")
        return {"ok": ok, "note": note, "warning": warning}


def remove(svc, by: str = "", frm: str = "") -> dict:
    """Stop handing out, then delete the token here and on the server. Works whatever the saved
    local source says now; only a locked secret store stops it (the admin token is in there)."""
    if not RCP._LOCK.acquire(blocking=False):
        raise GitServerError(BUSY, "busy", 409)
    tok = ""
    try:
        _settle(svc)
        st = state(svc)
        if not st and not _secret_row(svc):
            raise GitServerError("there is no read-only account", "no_account", 409)
        if svc.secret_store.state() != "unlocked":
            raise GitServerError("the secret store is locked: unlock it on Access → Secrets (the "
                                 "git server's admin token is needed to delete the token there)",
                                 "secrets_locked", 503)
        if st.get("token_name"):
            _note(svc, _home(svc, st), st["token_name"])
        with contextlib.suppress(Exception):
            tok = _stored(svc)
        _save(svc, {})
        _drop_secret(svc)
        warning = _drop_old(svc, st, tok=tok)
        for key in (ALERT_REFUSED, ALERT_OPEN, ALERT_STALE):
            RCP._resolve(svc, key, "the account was removed")
        RCP._event(svc, "info", EV_REMOVED, f"the read-only release account was removed "
                   f"({by}{frm}); the Forgejo user {USER} stays on the git server",
                   {"server": st.get("server"), "token_name": st.get("token_name"),
                    "actor": by})
        return {"ok": True, "warning": warning,
                "note": f"The Forgejo user {USER} stays on the git server."}
    finally:
        tok = ""
        RCP._LOCK.release()


def hourly(svc, now: Optional[float] = None) -> str:
    """From the hourly release loop: the checks again when the last ones are 24 hours old (each
    hour while the account is not usable), and the journal's tokens. No finished check for 72
    hours, whatever the cause: told once. No account, or one of another source: nothing."""
    now = now or time.time()
    _catch_up(svc)
    st, lo = state(svc), _local(svc)
    if lo is not None and any(v.get("left") for k, v in _made_all(svc).items()
                              if k == _url(lo.host) or v.get("fingerprint") == lo.cert_sha256):
        with contextlib.suppress(Exception), _run(svc) as ctx:
            _retry_left(svc, ctx)
    if not st.get("token_name") or not _bound(st, lo):
        return "none"
    if st.get("ok") is True and now - float(st.get("checked_at") or 0) < RECHECK_S:
        return "fresh"
    try:
        return "ok" if check(svc, "the daily check", hourly=True)["ok"] else "not ok"
    except GitServerError as e:
        code, cause = e.code, str(e)
    except CopyError as e:
        code, cause = "unreachable", str(e)
    except Exception as e:                                       # noqa: BLE001
        code, cause = "failed", type(e).__name__
    _tell_stale(svc, lo, code, cause, now)
    return code


def _catch_up(svc) -> None:
    """What needs no saved local source: a failure not told yet, and the journal's tokens on
    other git servers. While a copy runs the next hour does it."""
    if not RCP._LOCK.acquire(blocking=False):
        return
    try:
        _settle(svc)
        _tell_pending(svc)
        _retry_elsewhere(svc, _local(svc))
    except Exception as e:                                       # noqa: BLE001
        log.error("release read account: %s", type(e).__name__)
    finally:
        RCP._LOCK.release()


def _tell_stale(svc, lo, code: str, cause: str, now: float) -> None:
    """No finished check for 72 hours: the reason in the state and one alert (again only when
    another cause takes over). While a copy runs the next hour does it."""
    if not RCP._LOCK.acquire(blocking=False):
        return
    try:
        st = state(svc)
        if st.get("ok") is not True or not _bound(st, lo) or not _stale(st, now) \
                or st.get("stale") == code:
            return
        why = f"no check was finished for 72 hours, so the token is not handed out: {cause}"
        _save(svc, {**st, "why": why[:500], "stale": code})
        RCP._raise(svc, ALERT_STALE, "The read-only release account is not handed out any more",
                   f"The account on {st.get('server')}: {why}. The router tries again every hour. "
                   "See Fleet → Setup → Releases (Read-only account).")
    finally:
        RCP._LOCK.release()


# ----------------------------------------------------------------------------- view, hand-out

def view(svc) -> dict:
    """The `read_account` part of GET /admin/api/releases: the kv state, and whether the account
    can be made (the copy's readiness). No token, and nothing read from the network."""
    st = state(svc)
    has, bound = bool(st.get("token_name")), _bound(st, _local(svc))
    ready, code, text = RCP.ready(svc, read_token=False)
    locked = svc.secret_store.state() == "locked"
    why = str(st.get("why") or "")
    if not st:
        stays = any(v.get("id") for v in _made_all(svc).values())
        s, t = "none", (f"no account: the Forgejo user {USER} stays on the git server" if stays
                        else "no account is made yet")
    elif not has:
        s, t = "refused", why
    elif not bound:
        s, t = "other_source", "made for another git server or repository: not used"
    elif not _has_token(svc, st):
        s, t = "no_token", NO_SECRET
    elif st.get("ok") is True and _stale(st):
        s, t = "stale", why if st.get("stale") else ("no check was finished for 72 hours, so the "
                                                     "token is not handed out")
    elif svc.secret_store.state() != "unlocked":
        s, t = "locked", ("not available: the secret store is locked (unlock it on Access → "
                          "Secrets)")
    elif st.get("ok") is True:
        s, t = "ok", why
    elif _names([c for c in st.get("checks") or [] if isinstance(c, dict)]):
        s, t = "refused", why
    else:
        s, t = "not_checked", why
    # when the router checks by itself: "" while it cannot
    again = "" if not ready or not bound or not _has_token(svc, st) else \
        "daily" if s == "ok" else "hourly"
    return {**{k: st[k] for k in KEYS if k in st}, "state": s, "text": t, "has_token": has,
            "usable": s == "ok", "recheck": again, "locked": locked, "ready": ready, "code": code,
            "ready_why": "" if ready else text}


def on_tls(request) -> bool:
    """The request came over the router's own TLS: the socket's scheme, and no forwarding header.
    With one, something stands between (or uvicorn took the scheme from it). The one exception is
    the trusted proxy that itself says https (proxy_trust.py): secrets and keys go that way too."""
    if request is None or not proxy_trust.is_https(request):
        return False
    if proxy_trust.via_proxy(request):
        return proxy_trust.said_https(request)
    return not proxy_trust.has_forwarding(request)


def _chat() -> bool:
    """The operator chat (and the router's own in-process calls): it never reads the token."""
    cur = client_auth.current()
    return bool(cur.get("internal") or cur.get("full_admin_chat"))


MODEL_SCOPES = {"inference", "media", "owner"}


def _has_key(svc) -> bool:
    """The caller came with an enabled Foundry key that may do more than use models (a machine's,
    a Foundry Client's, a coordinator's, an admin's). A model key (inference and media only: what
    Kilo, OpenCode and a slot's agents hold) needs no release. An open path's key is named by the
    middleware, but its owner is not checked there, so it is here. Not a key: an agent's caller
    token; a slot's lanes key reads its own bundle only."""
    cur = client_auth.current()
    cid = str(cur.get("client_id") or "")
    if not set(cur.get("scopes") or []) - MODEL_SCOPES:      # what the owner still may (admin)
        return False
    if cur.get("lanes_key") or cid in ("", "anonymous") or cid.startswith("agent:"):
        return False
    if not any(c.name == cid and c.enabled and set(c.scopes or []) - MODEL_SCOPES
               for c in svc.config_store.config.clients or []):
        return False
    try:
        from .owners import key_refused
        return key_refused(svc, cid) == ""
    except Exception:                                            # noqa: BLE001
        return False                               # an owner that cannot be read: refused


def own_auth(svc) -> tuple:
    """(Authorization header, [texts to hide]) for the router's own Check sources, or ("", []): only
    when the account was made for the saved local source and passed its last checks."""
    try:
        st, lo = state(svc), _local(svc)
        if st.get("ok") is not True or not _bound(st, lo) or not _has_token(svc, st):
            return "", []
        tok = _stored(svc)
    except Exception:                                            # noqa: BLE001
        return "", []
    if not tok:
        return "", []
    pair = base64.b64encode(f"{USER}:{tok}".encode()).decode()
    return "Basic " + pair, [pair, tok]


def handout(svc, request, known: bool = False) -> dict:
    """What the local source's entry gains: the account and its token for a caller with a Foundry
    key over the router's own TLS; {"read_account": "https_only"} over http, else
    {"read_account": "key_needed"} with no key or a model key. `known`: the route let the caller in itself (an
    enrollment code, or the machine's own key). {} when the local source is not in effect, the
    account is not usable for it (or no check was finished for 72 hours), or there is no request
    (the admin view)."""
    lo = next((s for s in RS.sources(svc.config_store.config) if s.id == "local"), None)
    if lo is None or request is None:
        return {}
    try:
        st = state(svc)
        if st.get("ok") is not True or not _bound(st, lo) or not _has_token(svc, st) \
                or _stale(st):
            return {}
        tok = _stored(svc)
    except Exception:                                            # noqa: BLE001
        return {}                                  # a locked store: not available
    if not tok:
        return {}
    if not on_tls(request):
        return {"read_account": "https_only"}
    if _chat() or not (known or _has_key(svc)):
        return {"read_account": "key_needed"}
    return {"read_user": USER, "read_token": tok}
