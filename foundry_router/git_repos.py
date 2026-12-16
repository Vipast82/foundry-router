"""Repos, deploy keys and mirrors on a LAN git server (Roblox game factory plan 12.2, 12.3;
D34, D36, D37; v0.181.333).

Everything here goes through the server's Forgejo API with the admin token the router keeps
(git_servers.py, the secret group router-only), over HTTPS with the server's certificate pinned.

- make_repo: the New Roblox game page makes the game's repo on the LAN server (D36): a private
  repo under a Forgejo user, and a deploy key with write access whose private half goes into the
  game's own secret group (GIT_DEPLOY_KEY), where the owner's workstation installer reads it.
  The repo, its key and the stored secret are taken away again when a later step fails.
- add_mirror: one primary plus a mirror the git server keeps (D37). Primary on the LAN, mirror on
  GitHub: a Forgejo push mirror (D34's "GitHub mirror when the owner ticks it"). Primary on
  GitHub, mirror on the LAN: a Forgejo pull mirror (how AU could get a LAN copy without moving).
  The other end is on a host of [git_servers] mirror_hosts only, and the token is a secret named
  *MIRROR_TOKEN in a real project's group (never the router's own, the shared or a lane group).
  The coordinator never pushes to the mirror (D40), and a failing mirror never blocks a sprint.
- check_mirrors: the hourly check reads each mirror's last sync and error; one more than
  [git_servers] mirror_lag_hours behind, or failing, raises an alert.
"""
from __future__ import annotations

import datetime
import email.utils
import re
import threading
import time
import urllib.parse
from typing import Optional

from . import git_servers as GS
from .git_servers import GitServerError

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
DEPLOY_KEY_SECRET = "GIT_DEPLOY_KEY"
# the only secrets a mirror may hand the git server: a token made for the mirror
MIRROR_TOKEN_RE = re.compile(r"^(?:[A-Z][A-Z0-9_]{0,48}_)?MIRROR_TOKEN$")
MIRROR_KINDS = ("push", "pull")
MAX_MIRRORS = 5                                   # per project
# a mirror's other end: an https URL with no user, password or port in it
REMOTE_RE = re.compile(r"^https://([A-Za-z0-9.-]{1,253})/[A-Za-z0-9._~/+-]{1,300}$")
PUSH_INTERVAL = "8h0m0s"
PULL_INTERVAL = "10m0s"
# reasons the check cannot see a mirror at all: not the mirror's fault, and alerted elsewhere
UNSEEN = ("secrets_locked", "no_token", "unreachable", "no_server")

SCHEMA = """
CREATE TABLE IF NOT EXISTS git_repos (
    project TEXT PRIMARY KEY, server TEXT NOT NULL, owner TEXT NOT NULL, repo TEXT NOT NULL,
    created_ts REAL NOT NULL, created_by TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS git_mirrors (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, server TEXT NOT NULL,
    kind TEXT NOT NULL, owner TEXT NOT NULL, repo TEXT NOT NULL, remote_url TEXT NOT NULL,
    token_secret TEXT NOT NULL DEFAULT '', created_ts REAL NOT NULL,
    created_by TEXT NOT NULL DEFAULT '', last_check_ts REAL, last_sync_ts REAL,
    last_error TEXT NOT NULL DEFAULT '', alert_kinds TEXT NOT NULL DEFAULT '',
    UNIQUE (project, kind, remote_url));
"""
_LOCKS_GUARD = threading.Lock()
_PROJECT_LOCKS: dict = {}


def _project_lock(project: str) -> threading.Lock:
    """One mirror change per project at a time (a pull mirror's copy can take many minutes,
    and other projects never wait for it)."""
    with _LOCKS_GUARD:
        return _PROJECT_LOCKS.setdefault(project, threading.Lock())


def ensure(db) -> None:
    """The tables, once per database object (marked on the object: an id() can be reused
    by a later object once the first is gone)."""
    if getattr(db, "_git_repos_ready", False):
        return
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)
    try:
        db._git_repos_ready = True
    except AttributeError:
        pass


def _settings(svc):
    return svc.config_store.config.git_servers


# ----------------------------------------------------------------------------- the server's API

def server_row(svc, name: str) -> dict:
    row = GS.store_svc(svc).get(name)
    if not row or not row.get("enrolled_ts"):
        raise GitServerError(f"no enrolled git server {name!r} (Access → Git servers)",
                             "no_server", 404)
    return row


def _admin_token(svc, name: str) -> str:
    try:
        token = GS.admin_token(svc, name)
    except Exception:                                            # noqa: BLE001
        raise GitServerError("the secret store could not give the git server's admin token: "
                             "unlock it on Access → Secrets", "secrets_locked", 503) from None
    if not token:
        raise GitServerError(f"no admin token is stored for {name}: enrol it again",
                             "no_token", 503)
    return token


def api(svc, row: dict, method: str, path: str, body: Optional[dict] = None,
        token: Optional[str] = None, timeout: float = 60.0) -> tuple[int, object]:
    """One admin call to the server (the router-held token, the pinned certificate)."""
    import http.client
    import socket
    import ssl
    if token is None:
        token = _admin_token(svc, row["name"])
    try:
        return GS.call(row["url"], row["tls_fingerprint"], method, path, token=token, body=body,
                       timeout=timeout)
    except ssl.SSLError:
        raise GitServerError(f"{row['name']}'s certificate is not the pinned one: enrol it "
                             "again if it was reinstalled", "unreachable", 502) from None
    except (OSError, socket.timeout, http.client.HTTPException) as e:
        raise GitServerError(f"cannot reach {row['name']} ({type(e).__name__})", "unreachable",
                             502) from None


def _why(st: int, data, hide: str = "") -> str:
    """The server's refusal in a few words; a value the call sent (a token) never comes back."""
    msg = f"HTTP {st}"
    if isinstance(data, dict) and data.get("message"):
        msg += ": " + str(data["message"])[:200]
    if hide and len(hide) >= 6:
        msg = msg.replace(hide, "[secret]")
    return msg


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def new_deploy_key(comment: str) -> tuple[str, str]:
    """(private key in OpenSSH format, public key line) of a new ed25519 key."""
    from cryptography.hazmat.primitives import serialization as S
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(S.Encoding.PEM, S.PrivateFormat.OpenSSH, S.NoEncryption()).decode()
    pub = k.public_key().public_bytes(S.Encoding.OpenSSH, S.PublicFormat.OpenSSH).decode()
    return priv, f"{pub} {comment}"


def lan_urls(row: dict, owner: str, repo: str) -> dict:
    """The clone URL, pinned ssh host keys (as ssh-keyscan prints them for that port) and web
    page of owner/repo on the server."""
    host = urllib.parse.urlsplit(row["url"]).hostname or ""
    h = f"[{host}]" if ":" in host else host
    port = int(row.get("ssh_port") or 22)
    keys = GS._j(row.get("host_keys"), [])
    pin = f"[{host}]:{port}" if port != 22 else host
    return {"clone_url": f"ssh://git@{h}:{port}/{owner}/{repo}.git",
            "ssh_host_key": [f"{pin} {k}" for k in keys if isinstance(k, str)],
            "web_url": f"{row['url'].rstrip('/')}/{owner}/{repo}"}


def check_names(owner: str, repo: str) -> None:
    if not GS.ADMIN_RE.match(owner or "") or owner.lower() in GS.RESERVED_USERS:
        raise GitServerError("the repo's owner: a Forgejo user name", "bad_owner")
    if not REPO_RE.match(repo or "") or repo.lower().endswith(".git") or repo in (".", ".."):
        raise GitServerError("the repo's name: letters, digits, _ . - (up to 100)", "bad_repo")


# ----------------------------------------------------------------------------- D36: make a repo

def make_repo(svc, server: str, owner: str, repo: str, project: str, actor: str) -> dict:
    """Make owner/repo (private, empty) on the server with a write deploy key, the key's
    private half stored as GIT_DEPLOY_KEY in the game's secret group. Returns the Git hosting
    settings for the game. Undoes everything it made when a step fails. The caller holds the
    id (new_game reserves it), so two makes of one id never run at once."""
    from .secret_store import check_group
    ensure(svc.db)
    check_names(owner, repo)
    row = server_row(svc, server)
    st = svc.secret_store
    if st.state() != "unlocked":
        raise GitServerError("the router's secret store is locked: unlock it on Access → "
                             "Secrets (the repo's deploy key goes there)", "secrets_locked", 503)
    try:
        check_group(project)
    except Exception:                                            # noqa: BLE001
        raise GitServerError(f"{project} cannot be a secret group (up to 40 characters)",
                             "bad_project") from None
    if repo_of(svc, project):
        raise GitServerError(f"a repo was already made for {project}: pick another id",
                             "key_exists", 409)
    try:
        held = [s for s in st.list() if s["group"] == project]
    except Exception:                                            # noqa: BLE001
        raise GitServerError("the secret store could not be read", "secrets_locked",
                             503) from None
    if held:
        raise GitServerError(f"{project}'s secret group already holds secrets (a game of that "
                             "id was made before): pick another id, or an admin removes them "
                             "on Access → Secrets", "key_exists", 409)
    token = _admin_token(svc, server)
    s, u = api(svc, row, "GET", f"/api/v1/users/{_q(owner)}", token=token)
    if s == 404:
        raise GitServerError(f"there is no user {owner} on {server}: make it in Forgejo first "
                             "(Site administration → User accounts)", "no_user", 400)
    if s != 200 or not isinstance(u, dict):
        raise GitServerError(f"{server} could not look up {owner} ({_why(s, u)})", "server", 502)
    s, r = api(svc, row, "POST", f"/api/v1/admin/users/{_q(owner)}/repos", token=token, body={
        "name": repo, "private": True, "auto_init": False, "default_branch": "main",
        "description": f"Foundry game {project}"[:250]})
    if s == 409:
        raise GitServerError(f"{owner} already has a repo named {repo} on {server}: pick another "
                             "name (Foundry never takes over a repo it did not make)", "exists",
                             409)
    if s not in (200, 201):
        raise GitServerError(f"{server} did not make the repo ({_why(s, r)})", "server", 502)
    stored = False
    try:
        priv, pub = new_deploy_key(f"foundry-{project}")
        s, k = api(svc, row, "POST", f"/api/v1/repos/{_q(owner)}/{_q(repo)}/keys", token=token,
                   body={"title": f"foundry-{project}", "key": pub, "read_only": False})
        if s not in (200, 201):
            raise GitServerError(f"{server} did not take the deploy key ({_why(s, k)})",
                                 "server", 502)
        st.define(project, DEPLOY_KEY_SECRET, "",
                  f"deploy key (write) of {owner}/{repo} on git server {server}")
        stored = True
        st.set_value(project, DEPLOY_KEY_SECRET, priv, actor or "new-game")
        priv = ""
        svc.db.execute("INSERT INTO git_repos (project, server, owner, repo, created_ts, "
                       "created_by) VALUES (?,?,?,?,?,?)",
                       (project, server, owner, repo, time.time(), actor[:80]))
    except BaseException:
        undo_repo(svc, server, owner, repo, project, stored, token=token)
        raise
    GS.store_svc(svc).event(server, "repo_made", "", f"{owner}/{repo} for {project}")
    return {"server": server, "owner": owner, "repo": repo, "secret": DEPLOY_KEY_SECRET,
            **lan_urls(row, owner, repo)}


def undo_repo(svc, server: str, owner: str, repo: str, project: str, stored: bool,
              token: Optional[str] = None) -> list:
    """Take away what make_repo made (the repo with its keys, the stored deploy key, the row).
    Returns what could not be taken away, in plain words."""
    left = []
    try:
        row = server_row(svc, server)
        s, _ = api(svc, row, "DELETE", f"/api/v1/repos/{_q(owner)}/{_q(repo)}", token=token)
        if s not in (200, 204, 404):
            left.append(f"the repo {owner}/{repo} on {server} (HTTP {s}): delete it in Forgejo")
    except GitServerError as e:
        left.append(f"the repo {owner}/{repo} on {server} ({e}): delete it in Forgejo")
    if stored:
        try:
            svc.secret_store.delete(project, DEPLOY_KEY_SECRET)
        except Exception as e:                                   # noqa: BLE001
            if getattr(e, "code", "") != "not_found":
                left.append(f"{project}/{DEPLOY_KEY_SECRET} on Access → Secrets")
    try:
        ensure(svc.db)
        svc.db.execute("DELETE FROM git_repos WHERE project=? AND server=? AND owner=? AND "
                       "repo=?", (project, server, owner, repo))
    except Exception:                                            # noqa: BLE001
        pass
    return left


def repo_of(svc, project: str) -> Optional[dict]:
    ensure(svc.db)
    return svc.db.query_one("SELECT * FROM git_repos WHERE project=?", (project,))


# ----------------------------------------------------------------------------- D34, D37: mirrors

def check_remote(svc, url: str) -> str:
    """An https URL on a host of [git_servers] mirror_hosts (or below one), with no user,
    password or port; anything else is refused (a LAN address can never be named)."""
    url = str(url or "").strip()
    m = REMOTE_RE.match(url)
    if not m or "@" in url or ".." in url or "%" in url:
        raise GitServerError("the mirror's other end: its https:// clone URL, with no user, "
                             "password or port in it (e.g. https://github.com/you/game.git)",
                             "bad_remote")
    host = m.group(1).lower()
    allowed = [h.lower() for h in (_settings(svc).mirror_hosts or [])]
    if not any(host == h or host.endswith("." + h) for h in allowed):
        raise GitServerError(f"{host} is not a mirror host: Access → Git servers → Mirror hosts "
                             f"lists where mirrors may go ({', '.join(allowed) or 'none'})",
                             "bad_remote")
    return url


def known_project(svc, project: str) -> bool:
    """A project the router keeps settings for (a draft or a revision), never the router's own
    group, the shared group or a lane group."""
    from foundry_automation import ROUTER_DOC
    from .secret_store import GROUP_RE
    if not GROUP_RE.match(project or "") or project in (GS.ROUTER_GROUP, "shared", ROUTER_DOC) \
            or project.startswith("lane-"):
        return False
    st = svc.automation
    try:
        return bool(st._draft_row(project) or st._latest(project))
    except Exception:                                            # noqa: BLE001
        return False


def _mirror_token(svc, project: str, token_secret: str, actor: str) -> str:
    """The mirror's token from the project's group, read as a pull (recorded)."""
    if not MIRROR_TOKEN_RE.fullmatch(token_secret):
        raise GitServerError("the token's secret is named like GITHUB_MIRROR_TOKEN (any name "
                             "ending in MIRROR_TOKEN): a token made for the mirror, never "
                             "another key", "bad_secret")
    st = svc.secret_store
    try:
        got = st.bundle([project], [token_secret])
    except Exception:                                            # noqa: BLE001
        raise GitServerError(f"the secret store could not give {project}/{token_secret}: "
                             "unlock it on Access → Secrets", "secrets_locked", 503) from None
    try:
        st.record_pull("router", "", "foundry-router", "local", project, "", got,
                       "ok" if got else "missing", f"git mirror ({actor[:40]})")
    except Exception:                                            # noqa: BLE001
        pass
    if not got:
        raise GitServerError(f"no value is set for {project}/{token_secret} on Access → "
                             "Secrets", "no_secret", 400)
    return got[0]["value"]


def add_mirror(svc, server: str, project: str, kind: str, owner: str, repo: str,
               remote_url: str, token_secret: str, actor: str, one_push: bool = False) -> dict:
    """Set up one mirror on the server. push: owner/repo (on the server) pushes to remote_url
    on every change and every 8 hours. pull: the server makes owner/repo as a mirror of
    remote_url, fetched every 10 minutes. The token (in the game's secret group) lets the server
    reach remote_url; a public remote may pull without one."""
    ensure(svc.db)
    if kind not in MIRROR_KINDS:
        raise GitServerError("kind: push (the LAN repo to GitHub) or pull (GitHub to the LAN)")
    if not known_project(svc, project):
        raise GitServerError(f"{project!r} is not a project here (a mirror belongs to a game "
                             "with settings)", "bad_project")
    check_names(owner, repo)
    remote_url = check_remote(svc, remote_url)
    row = server_row(svc, server)
    token_secret = str(token_secret or "")
    if kind == "push" and not token_secret:
        raise GitServerError("a push mirror needs a token that may push to the other end (a "
                             "GitHub fine-grained token with Contents: read and write), stored "
                             "in the game's secret group as e.g. GITHUB_MIRROR_TOKEN",
                             "no_secret")
    lock = _project_lock(project)
    if not lock.acquire(timeout=5):
        raise GitServerError(f"another mirror of {project} is being set up: try again when it "
                             "is done", "busy", 409)
    try:
        if svc.db.query_one("SELECT id FROM git_mirrors WHERE project=? AND kind=? AND "
                            "remote_url=?", (project, kind, remote_url)):
            raise GitServerError("that mirror is already set up", "exists", 409)
        if one_push and svc.db.query_one("SELECT id FROM git_mirrors WHERE project=? AND "
                                         "kind='push'", (project,)):
            raise GitServerError(f"{project} already has a GitHub mirror: stop it first",
                                 "exists", 409)
        n = svc.db.query_one("SELECT COUNT(*) AS n FROM git_mirrors WHERE project=?",
                             (project,))["n"]
        if n >= MAX_MIRRORS:
            raise GitServerError(f"{project} already has {n} mirrors (at most {MAX_MIRRORS})",
                                 "too_many", 429)
        token = _mirror_token(svc, project, token_secret, actor) if token_secret else ""
        try:
            s, r = _create_mirror(svc, row, kind, owner, repo, remote_url, project, token)
            why = _why(s, r, token)
        finally:
            token = ""
        if s == 409:
            raise GitServerError(f"{owner}/{repo} already exists on {server}", "exists", 409)
        if s not in (200, 201):
            raise GitServerError(f"{server} did not set up the mirror ({why})", "server", 502)
        mid = svc.db.execute("INSERT INTO git_mirrors (project, server, kind, owner, repo, "
                             "remote_url, token_secret, created_ts, created_by) VALUES "
                             "(?,?,?,?,?,?,?,?,?)", (project, server, kind, owner, repo,
                                                     remote_url, token_secret, time.time(),
                                                     actor[:80]))
    finally:
        lock.release()
    GS.store_svc(svc).event(server, "mirror_added", "",
                            f"{kind} {owner}/{repo} {'→' if kind == 'push' else '←'} "
                            f"{remote_url} for {project}")
    m = svc.db.query_one("SELECT * FROM git_mirrors WHERE id=?", (mid,))
    keys = mirror_settings(svc, m)
    where = note_in_draft(svc, m, keys, actor or "git-mirror")
    return {**mirror_view(svc, m), "settings": keys, "settings_written": where == "draft"}


def _create_mirror(svc, row, kind, owner, repo, remote_url, project, token):
    base = f"/api/v1/repos/{_q(owner)}/{_q(repo)}"
    if kind == "push":
        s, r = api(svc, row, "GET", base)
        if s == 404:
            raise GitServerError(f"{row['name']} has no repo {owner}/{repo}", "no_repo", 400)
        return api(svc, row, "POST", base + "/push_mirrors", body={
            "remote_address": remote_url, "remote_username": "foundry",
            "remote_password": token, "interval": PUSH_INTERVAL, "sync_on_commit": True})
    body = {"clone_addr": remote_url, "repo_owner": owner, "repo_name": repo,
            "mirror": True, "mirror_interval": PULL_INTERVAL, "private": True,
            "service": "git", "description": f"Foundry mirror of {project}"[:250]}
    if token:
        body.update({"auth_username": "foundry", "auth_password": token})
    try:
        # the server copies the whole repo before it answers (AU is several GB)
        return api(svc, row, "POST", "/api/v1/repos/migrate", body=body, timeout=1800)
    except GitServerError as e:
        if e.code != "unreachable":
            raise
        # the copy may have gone on after the wait ended: adopt the mirror it made
        s, r = api(svc, row, "GET", base)
        if s == 200 and isinstance(r, dict) and r.get("mirror") is True and \
                _same_remote(r.get("original_url"), remote_url):
            return 201, r
        raise


def mirror_settings(svc, m: dict) -> dict:
    """The Git hosting keys for `both` mode with this mirror (plan 12.2)."""
    row = server_row(svc, m["server"])
    lan = lan_urls(row, m["owner"], m["repo"])
    if m["kind"] == "push":                    # primary on the LAN, mirror on GitHub
        return {"git_hosting": "both", "git_primary": "lan", "git_provider": "forgejo",
                "clone_url": lan["clone_url"], "ssh_host_key": lan["ssh_host_key"],
                "web_url": lan["web_url"], "push_chunk_mb": 0,
                "mirror_url": m["remote_url"], "mirror_key_secret": m["token_secret"],
                "mirror_ssh_host_key": [],
                "mirror_web_url": m["remote_url"].removesuffix(".git")}
    return {"git_hosting": "both", "git_primary": "github", "mirror_url": lan["clone_url"],
            "mirror_key_secret": "", "mirror_ssh_host_key": lan["ssh_host_key"],
            "mirror_web_url": lan["web_url"]}


def note_in_draft(svc, m: dict, keys: dict, actor: str) -> str:
    """Write the keys into the draft of a game made on the New Roblox game page that nobody
    deployed yet, and only for its own repo (a push mirror of the repo Foundry made for it).
    Returns "draft" when written, "" when the owner sets them on Project settings (a deployed
    game's settings are never changed behind an admin's back)."""
    st = svc.automation
    project = m["project"]
    try:
        own = repo_of(svc, project)
        if m["kind"] != "push" or not own or (own["server"], own["owner"], own["repo"]) != \
                (m["server"], m["owner"], m["repo"]):
            return ""
        if not svc.db.query_one("SELECT project FROM new_games WHERE project=?", (project,)):
            return ""
        with st._lock:
            if st._latest(project):
                return ""
            cur = st.draft(project, actor)
            doc = cur["doc"]
            doc.setdefault("settings", {}).setdefault("workspace", {}).update(keys)
            st.save_draft(project, doc, cur["etag"], actor)
        return "draft"
    except Exception:                                            # noqa: BLE001
        return ""


def remove_mirror(svc, mid: int, actor: str, project: Optional[str] = None) -> dict:
    """Stop a mirror: a push mirror is taken off the repo first (refused while the server
    cannot confirm it); a pull mirror's repo stays on the server (it is a copy), only Foundry
    stops watching it. `project` limits it to one game's mirrors (the owner's route)."""
    ensure(svc.db)
    m = svc.db.query_one("SELECT * FROM git_mirrors WHERE id=?", (int(mid),))
    if not m or (project is not None and m["project"] != project):
        raise GitServerError("no such mirror", "not_found", 404)
    note = ""
    if m["kind"] == "push":
        try:
            row = server_row(svc, m["server"])
        except GitServerError:
            row = None
            note = (f"the git server {m['server']} is no longer enrolled: remove the push mirror "
                    "in Forgejo if the server still runs")
        if row:
            base = f"/api/v1/repos/{_q(m['owner'])}/{_q(m['repo'])}"
            s, lst = api(svc, row, "GET", base + "/push_mirrors")
            if s == 404:
                lst = []
            elif s != 200 or not isinstance(lst, list):
                raise GitServerError(f"{m['server']} did not list the push mirrors "
                                     f"({_why(s, lst)}): nothing was removed, try again",
                                     "server", 502)
            for pm in lst:
                if isinstance(pm, dict) and _same_remote(pm.get("remote_address"),
                                                         m["remote_url"]):
                    s2, r2 = api(svc, row, "DELETE",
                                 f"{base}/push_mirrors/{_q(str(pm.get('remote_name')))}")
                    if s2 not in (200, 204, 404):
                        raise GitServerError(f"{m['server']} did not remove the push mirror "
                                             f"({_why(s2, r2)}): nothing was removed, try "
                                             "again", "server", 502)
    else:
        note = f"{m['owner']}/{m['repo']} stays on {m['server']} as a copy"
        try:                                   # no more automatic syncs with the stored token
            row = server_row(svc, m["server"])
            s, r = api(svc, row, "PATCH", f"/api/v1/repos/{_q(m['owner'])}/{_q(m['repo'])}",
                       body={"mirror_interval": "0s"})
            if s in (200, 201):
                note += " and no longer syncs"
            elif s != 404:
                note += (f"; it could not be stopped from syncing ({_why(s, r)}): in Forgejo, "
                         "set its mirror interval to 0 or delete it (its token is stored there)")
        except GitServerError as e:
            note += (f"; it could not be stopped from syncing ({e}): in Forgejo, set its mirror "
                     "interval to 0 or delete it (its token is stored there)")
    svc.db.execute("DELETE FROM git_mirrors WHERE id=?", (int(mid),))
    try:
        GS.store_svc(svc).event(m["server"], "mirror_removed", "", f"{m['kind']} "
                                f"{m['owner']}/{m['repo']} ({actor[:40]})")
        svc.control._resolve(_alert_key(m), "the mirror was removed")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "note": note}


def forget_repo(svc, project: str, actor: str) -> dict:
    """An admin's "forget": the repo Foundry made for `project` is no longer the game's (the
    id can be used again). The repo stays on the server; its mirrors must be stopped first."""
    ensure(svc.db)
    row = repo_of(svc, project)
    if not row:
        raise GitServerError(f"no repo was made for {project}", "not_found", 404)
    lock = _project_lock(project)
    if not lock.acquire(timeout=5):
        raise GitServerError(f"a mirror of {project} is being set up: try again when it is done",
                             "busy", 409)
    try:
        if svc.db.query_one("SELECT id FROM git_mirrors WHERE project=?", (project,)):
            raise GitServerError(f"stop {project}'s mirrors first (Mirrors, above)",
                                 "has_mirrors", 409)
        svc.db.execute("DELETE FROM git_repos WHERE project=?", (project,))
    finally:
        lock.release()
    try:
        GS.store_svc(svc).event(row["server"], "repo_forgotten", "",
                                f"{row['owner']}/{row['repo']} of {project} ({actor[:40]})")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "note": f"{row['owner']}/{row['repo']} stays on {row['server']}; "
                                f"delete it in Forgejo if nobody wants it, and remove "
                                f"{project}/{DEPLOY_KEY_SECRET} on Access → Secrets"}


def forget_server(svc, server: str) -> None:
    """A removed git server's mirrors stop being watched (their alerts close); the repos it
    holds stay listed as made by Foundry."""
    try:
        ensure(svc.db)
        for m in svc.db.query("SELECT * FROM git_mirrors WHERE server=?", (server,)):
            svc.db.execute("DELETE FROM git_mirrors WHERE id=?", (m["id"],))
            try:
                svc.control._resolve(_alert_key(m), "the git server was removed")
            except Exception:                                    # noqa: BLE001
                pass
    except Exception:                                            # noqa: BLE001
        pass


def _same_remote(a, b) -> bool:
    def n(x):
        return str(x or "").strip().rstrip("/").removesuffix(".git").lower()
    return n(a) == n(b)


def _ts(v) -> Optional[float]:
    """A Forgejo time: RFC 3339 (current) or RFC 1123 with a zone (older); the zero time is
    never."""
    if not isinstance(v, str) or not v.strip() or v.startswith("0001-"):
        return None
    try:
        return datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        d = email.utils.parsedate_to_datetime(v.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if d is None or d.year < 1971:
        return None
    return d.timestamp()


def mirror_view(svc, m: dict, now: Optional[float] = None) -> dict:
    now = now or time.time()
    out = {k: m[k] for k in ("id", "project", "server", "kind", "owner", "repo", "remote_url",
                             "token_secret", "created_ts", "created_by", "last_check_ts",
                             "last_sync_ts", "last_error")}
    out["problems"] = [t for _k, t in mirror_problems(svc, m, now)]
    return out


def mirror_problems(svc, m: dict, now: float) -> list[tuple[str, str]]:
    """[(kind, text)]: the kinds decide when the alert is raised again, the text is shown."""
    lag = max(1, int(_settings(svc).mirror_lag_hours)) * 3600
    out = []
    if m.get("last_error"):
        out.append(("failed", f"the last sync failed: {str(m['last_error'])[:160]}"))
    last = m.get("last_sync_ts")
    since = float(m.get("created_ts") or now)
    if last:
        if now - float(last) > lag:
            out.append(("behind", f"the mirror is {(now - float(last)) / 3600:.0f} h behind"))
    elif m.get("last_check_ts") and now - since > lag:
        out.append(("never", "the mirror has never synced"))
    return out


def _alert_key(m: dict) -> str:
    return f"git_mirror:{m['project']}:{m['kind']}:{m['id']}"


def read_mirror(svc, m: dict) -> tuple[Optional[float], str]:
    """(last sync time, last error) of one mirror, read from the server."""
    row = server_row(svc, m["server"])
    base = f"/api/v1/repos/{_q(m['owner'])}/{_q(m['repo'])}"
    if m["kind"] == "push":
        s, lst = api(svc, row, "GET", base + "/push_mirrors", timeout=20)
        if s == 404:
            return None, "the repo is gone from the server"
        if s != 200 or not isinstance(lst, list):
            return None, f"the server did not list the push mirrors ({_why(s, lst)})"
        for pm in lst:
            if isinstance(pm, dict) and _same_remote(pm.get("remote_address"), m["remote_url"]):
                return _ts(pm.get("last_update")), str(pm.get("last_error") or "")[:300]
        return None, "the push mirror is gone from the repo (removed in Forgejo?)"
    s, r = api(svc, row, "GET", base, timeout=20)
    if s == 404:
        return None, "the mirror repo is gone from the server"
    if s != 200 or not isinstance(r, dict):
        return None, f"the server did not answer for the repo ({_why(s, r)})"
    if r.get("mirror") is not True:
        return None, "the repo is no longer a mirror (converted in Forgejo?)"
    return _ts(r.get("mirror_updated")), ""


SYNC_KINDS = ("failed", "behind", "never")   # v0.181.336: problems one sync may clear
# read_mirror's own errors (a repo or mirror gone, a server that did not answer): no sync
# clears them, so they alert at once
NO_SYNC_ERRORS = ("the repo is gone", "the push mirror is gone", "the mirror repo is gone",
                  "the repo is no longer a mirror", "the server did not")


def sync_mirror(svc, m: dict) -> str:
    """v0.181.336 (gap audit): ask the server to sync one mirror now (Forgejo's mirror-sync /
    push_mirrors-sync). '' when the server took the order, else why not. Never raises."""
    try:
        row = server_row(svc, m["server"])
        base = f"/api/v1/repos/{_q(m['owner'])}/{_q(m['repo'])}"
        path = base + ("/push_mirrors-sync" if m["kind"] == "push" else "/mirror-sync")
        s, r = api(svc, row, "POST", path, timeout=30)
        return "" if s in (200, 202, 204) else f"the server refused the sync ({_why(s, r)})"
    except Exception as e:                                       # noqa: BLE001
        return f"{type(e).__name__}: {e}"[:200]


def check_mirrors(svc, now: Optional[float] = None) -> int:
    """Read every mirror's state and raise (or clear) its alert. Returns how many alert. A
    server the check cannot reach or read (locked store, offline, removed) is skipped for this
    round: its own alert covers it, and its mirrors keep their last state."""
    now = now or time.time()
    try:
        ensure(svc.db)
        rows = svc.db.query("SELECT * FROM git_mirrors ORDER BY server, id")
    except Exception:                                            # noqa: BLE001
        return 0
    n = 0
    skip: set = set()
    for m in rows:
        if m["server"] in skip:
            continue
        try:
            try:
                last, err = read_mirror(svc, m)
            except GitServerError as e:
                if e.code in UNSEEN:
                    skip.add(m["server"])
                    if e.code == "secrets_locked":
                        # v0.181.336 (gap audit): skipped in silence before; the store's own
                        # alert (one key, cleared when it is unlocked) says what waits on it
                        svc.control.raise_alert(
                            "secrets_locked", "secrets_locked", "high",
                            "Secret store is locked: git mirrors are not checked",
                            "The hourly mirror check could not read the git server's token "
                            "because the secret store is locked (the router restarted). "
                            "Unlock it on Access → Secrets.", {})
                    continue
                last, err = None, str(e)[:300]
            last = last or m.get("last_sync_ts")     # a failed read keeps the last good sync
            svc.db.execute("UPDATE git_mirrors SET last_check_ts=?, last_sync_ts=?, "
                           "last_error=? WHERE id=?", (now, last, err, m["id"]))
            m = {**m, "last_check_ts": now, "last_sync_ts": last, "last_error": err}
            probs = mirror_problems(svc, m, now)
            kinds = ",".join(sorted(k for k, _t in probs))
            key = _alert_key(m)
            tried = svc.__dict__.setdefault("_mirror_sync_tried", {})
            if probs and not m.get("alert_kinds") and \
                    all(k in SYNC_KINDS for k, _t in probs) and tried.get(m["id"]) != kinds \
                    and not str(err or "").startswith(NO_SYNC_ERRORS):
                # v0.181.336: a mirror with no open alert gets one sync from the server first;
                # the next hourly check alerts only if it did not help (a repo or mirror that
                # is gone, or a server that did not answer, alerts at once; a mirror already
                # alerted gets its alert changed at once)
                tried[m["id"]] = kinds
                why = sync_mirror(svc, m)
                svc.db.log_event("info", "git_mirror", f"{m['kind']} mirror {m['id']} of "
                                 f"{m['project']}: {kinds}; " + (f"sync refused: {why}" if why
                                                                 else "asked the server to sync"))
                if not why:
                    continue
            elif not probs:
                tried.pop(m["id"], None)
            if not svc.db.query_one("SELECT 1 AS x FROM git_mirrors WHERE id=?", (m["id"],)):
                continue                       # stopped while it was being read
            if probs:
                n += 1
                detail = (f"{m['kind']} mirror of {m['project']} ({m['owner']}/{m['repo']} "
                          f"{'→' if m['kind'] == 'push' else '←'} {m['remote_url']}): "
                          + "; ".join(t for _k, t in probs)
                          + ". Sprints go on; see Access → Git servers.")
                if m.get("alert_kinds") and m["alert_kinds"] != kinds:
                    svc.control._resolve(key, "what needs attention changed")
                svc.control.raise_alert(key, "git_server", "warning",
                                        f"Git mirror of {m['project']} needs attention",
                                        detail, {"project_id": m["project"]})
            elif m.get("alert_kinds"):
                svc.control._resolve(key, "the mirror syncs again")
            if (m.get("alert_kinds") or "") != kinds:
                svc.db.execute("UPDATE git_mirrors SET alert_kinds=? WHERE id=?",
                               (kinds, m["id"]))
        except Exception:                                        # noqa: BLE001
            continue
    return n


def mirrors(svc, project: Optional[str] = None) -> list[dict]:
    ensure(svc.db)
    if project:
        rows = svc.db.query("SELECT * FROM git_mirrors WHERE project=? ORDER BY id", (project,))
    else:
        rows = svc.db.query("SELECT * FROM git_mirrors ORDER BY project, id")
    return [mirror_view(svc, r) for r in rows]


def repos(svc) -> list[dict]:
    ensure(svc.db)
    return svc.db.query("SELECT * FROM git_repos ORDER BY project")
