"""`python -m foundry_coordinator new-game`: seed a new Roblox game from the kit (v0.181.305,
Roblox game factory plan 1.8 and 7.1).

    python -m foundry_coordinator new-game --id crashmageddon --name Crashmageddon \\
        --repo https://github.com/<owner>/Crashmageddon.git --sync mcp_push \\
        --client opencode --assets on [--push]

What it does, in order:
1. Clones the repo (or opens a local folder) and REFUSES a repo that already has commits, on
   either side: the seed only ever starts a game, it never writes into one.
2. Renders kits/roblox/template/ into it: files of the rojo-only list only for studio_sync
   rojo, the asset pack only with --assets on, marker blocks kept or dropped the same way
   (kit:rojo-pin blocks also with --rojo-fallback), {{TOKENS}} filled in, verbatim files copied
   byte for byte, every file's line endings kept.
3. Writes .foundry/kit.lock (kit name and version, the seed options, every file's sha256: what
   kit upkeep later compares against).
4. Commits `kit: initial v<kit version>` on the work branch. Hooks run (never --no-verify).
5. Pushes once, only with --push, and only after an explicit OK: it shows where it will push
   and asks for "yes" (or --yes on the command line).
6. Writes the project's first settings draft from projects/roblox/project.example.toml as
   <profiles>/<id>/project.draft.toml. The coordinator does not load a draft: review it, then
   rename it project.toml (or paste it into Automation -> Settings) and deploy.

No secret is read or written. The Open Cloud key and the deploy key stay names in the secret
store (game.toml [secrets], [workspace] repo_key_secret).
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable, Optional

ROUTER_ROOT = Path(__file__).resolve().parents[1]
KIT_DIR = ROUTER_ROOT / "kits" / "roblox"
EXAMPLE = Path(__file__).resolve().parent / "projects" / "roblox" / "project.example.toml"
PROFILES = Path(__file__).resolve().parent / "projects"
LOCK_REL = ".foundry/kit.lock"
MARKER_RE = re.compile(r"kit:([a-z-]+):(begin|end)")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
# ids new-game never takes: AU's, and the kit adapter's own folder
RESERVED_IDS = ("animaluprising", "roblox")
SYNC_MODES = ("rojo", "mcp_push", "manual")
CLIENTS = ("opencode", "kilo")
DEFAULT_ROJO_PORT = 34872
DEFAULT_PUSH_BRIDGE_PORT = 34873


class SeedError(Exception):
    pass


# ----------------------------------------------------------------------------- the kit

def kit_manifest(kit_dir: Path = KIT_DIR) -> dict:
    with open(kit_dir / "kit.toml", "rb") as f:
        return tomllib.load(f)


def kit_version(kit_dir: Path = KIT_DIR) -> str:
    return str(kit_manifest(kit_dir)["kit"]["version"])


def _rel(p: Path, root: Path) -> str:
    return p.relative_to(root).as_posix()


def _files(root: Path) -> list:
    return sorted(p for p in root.rglob("*") if p.is_file())


def _match(rel: str, globs) -> bool:
    """fnmatch with '**/' also matching at the top (kit.toml's verbatim "**/.gitkeep")."""
    for g in globs or []:
        if fnmatch.fnmatchcase(rel, g):
            return True
        if g.startswith("**/") and fnmatch.fnmatchcase(rel, g[3:]):
            return True
    return False


def _is_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def default_env_prefix(project_id: str) -> str:
    p = re.sub(r"[^A-Z0-9]", "", project_id.upper())[:12]
    if not p or p[0].isdigit():
        p = "G" + p
    return p if p not in ("AU", "GAME") else p + "X"


def repo_name_of(repo: str, name: str) -> str:
    base = re.sub(r"\.git$", "", str(repo or "").rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
                  .rsplit(":", 1)[-1])
    return base or re.sub(r"[^A-Za-z0-9_-]", "", name) or "Game"


def token_values(*, project_id: str, name: str, repo_name: str, env_prefix: str,
                 studio_sync: str, ids: Optional[dict] = None, rojo_port: int = DEFAULT_ROJO_PORT,
                 push_bridge_port: int = DEFAULT_PUSH_BRIDGE_PORT, version: str = "",
                 package_name: str = "") -> dict:
    ids = ids or {}
    return {
        "GAME_NAME": name, "PROJECT_ID": project_id, "REPO_NAME": repo_name,
        "PACKAGE_NAME": package_name or f"foundry/{project_id}",
        "ENV_PREFIX": env_prefix,
        "TEST_UNIVERSE_ID": str(int(ids.get("test_universe") or 0)),
        "TEST_PLACE_ID": str(int(ids.get("test_place") or 0)),
        "LIVE_UNIVERSE_ID": str(int(ids.get("live_universe") or 0)),
        "LIVE_PLACE_ID": str(int(ids.get("live_place") or 0)),
        "ROJO_PORT": str(int(rojo_port)), "PUSH_BRIDGE_PORT": str(int(push_bridge_port)),
        "STUDIO_SYNC": studio_sync, "KIT_VERSION": version or kit_version(),
    }


def keep_flags(studio_sync: str, assets: bool, rojo_fallback: bool = False) -> dict:
    return {"rojo-only": studio_sync == "rojo",
            "rojo-pin": studio_sync == "rojo" or bool(rojo_fallback),
            "assets": bool(assets)}


def selected(rel: str, files: dict, studio_sync: str, assets: bool) -> bool:
    """Whether the seed takes template file `rel` for these options."""
    if rel == LOCK_REL:
        return False
    if _match(rel, files.get("rojo_only")) and studio_sync != "rojo":
        return False
    if _match(rel, files.get("asset_pack")) and not assets:
        return False
    return True


def render_one(rel: str, data: bytes, values: dict, keep: dict, files: dict) -> bytes:
    """One template file as the seed writes it: verbatim and binary files byte for byte,
    text files with marker blocks kept or dropped and {{TOKENS}} filled in."""
    if _match(rel, files.get("verbatim")) or not _is_text(data):
        return data
    lines, block = [], None
    for line in data.decode("utf-8").splitlines(keepends=True):
        m = MARKER_RE.search(line)
        if m:
            kind, edge = m.groups()
            if kind not in keep:
                raise SeedError(f"{rel}: unknown kit marker {kind}")
            block = kind if edge == "begin" else None
            continue
        if block is not None and not keep[block]:
            continue
        lines.append(line)
    text = "".join(lines)
    for k, v in values.items():
        text = text.replace("{{%s}}" % k, str(v))
    left = re.findall(r"\{\{([A-Z_]+)\}\}", text)
    if left:
        raise SeedError(f"{rel}: no value for {', '.join(sorted(set(left)))}")
    return text.encode("utf-8")


def render_files(values: dict, *, studio_sync: str, assets: bool, rojo_fallback: bool = False,
                 kit_dir: Path = KIT_DIR) -> dict:
    """{rel: bytes}: the template rendered for these options (nothing written)."""
    if studio_sync not in SYNC_MODES:
        raise SeedError(f"studio_sync must be one of {', '.join(SYNC_MODES)}")
    tdir = kit_dir / "template"
    files = kit_manifest(kit_dir).get("files") or {}
    keep = keep_flags(studio_sync, assets, rojo_fallback)
    return {rel: render_one(rel, src.read_bytes(), values, keep, files)
            for src in _files(tdir)
            for rel in [_rel(src, tdir)] if selected(rel, files, studio_sync, assets)}


def render(dst: Path, values: dict, *, studio_sync: str, assets: bool, rojo_fallback: bool = False,
           kit_dir: Path = KIT_DIR) -> dict:
    """Write the template into `dst` (which must not hold any of its files). Returns
    {rel: sha256} of every file written."""
    if studio_sync not in SYNC_MODES:
        raise SeedError(f"studio_sync must be one of {', '.join(SYNC_MODES)}")
    tdir = kit_dir / "template"
    files = kit_manifest(kit_dir).get("files") or {}
    for src in _files(tdir):
        rel = _rel(src, tdir)
        if selected(rel, files, studio_sync, assets) and (dst / rel).exists():
            raise SeedError(f"{rel} already exists in {dst}: the seed never overwrites a file")
    out = {}
    for rel, data in render_files(values, studio_sync=studio_sync, assets=assets,
                                  rojo_fallback=rojo_fallback, kit_dir=kit_dir).items():
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        out[rel] = hashlib.sha256(data).hexdigest()
    return out


def lock_doc(values: dict, options: dict, hashes: dict, kit_dir: Path = KIT_DIR) -> dict:
    return {"kit": str(kit_manifest(kit_dir)["kit"]["name"]), "version": values["KIT_VERSION"],
            "seeded": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "options": options,
            "values": {k: v for k, v in values.items() if k != "KIT_VERSION"},
            "files": dict(sorted(hashes.items()))}


# ----------------------------------------------------------------------------- git

def _git(cwd, *args, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if check and r.returncode != 0:
        raise SeedError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:400]}")
    return r


def _is_url(repo: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", repo) or re.match(r"^[^/\\:]+@[^:]+:", repo))


def remote_has_commits(url: str) -> bool:
    r = _git(None, "ls-remote", "--heads", "--tags", url, check=False, timeout=120)
    if r.returncode != 0:
        raise SeedError(f"cannot read {url}: {(r.stderr or r.stdout).strip()[:300]}")
    return bool(r.stdout.strip())


def has_commits(path: Path) -> bool:
    return _git(path, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0


def prepare_checkout(repo: str, dest: Optional[str], branch: str) -> tuple:
    """(checkout path, remote url or ''). Refuses anything that already has commits."""
    if _is_url(repo):
        if remote_has_commits(repo):
            raise SeedError(f"{repo} already has commits: new-game only starts a new game")
        path = Path(dest) if dest else None
        if path is None:
            from foundry_automation.roblox_settings import source_root
            path = Path(source_root()) / repo_name_of(repo, "")
        if path.exists() and any(path.iterdir()):
            raise SeedError(f"{path} exists and is not empty")
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(None, "clone", "-q", repo, str(path), timeout=600)
        url = repo
    else:
        path = Path(repo)
        if not path.exists():
            path.mkdir(parents=True)
        if not (path / ".git").exists():
            if any(path.iterdir()):
                raise SeedError(f"{path} is not empty and not a git repo")
            _git(path, "init", "-q")
        url = _git(path, "remote", "get-url", "origin", check=False).stdout.strip()
        if url and remote_has_commits(url):
            raise SeedError(f"{url} already has commits: new-game only starts a new game")
    if has_commits(path):
        raise SeedError(f"{path} already has commits: new-game only starts a new game")
    others = [p.name for p in path.iterdir() if p.name != ".git"]
    if others:
        raise SeedError(f"{path} already holds files ({', '.join(sorted(others)[:5])})")
    _git(path, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    return path, url


def _undo_render(path: Path, keep=frozenset(), drop_git: bool = False) -> None:
    """Take a failed seed back: the entries it added (never what was there before) and the
    index (no commit was made). drop_git: the clone was this command's own, from a URL into
    an empty folder; its .git goes too."""
    import shutil
    import stat

    def _writable(fn, p, _exc):                  # git's pack files are read-only (Windows)
        os.chmod(p, stat.S_IWRITE)
        fn(p)
    if has_commits(path):
        return                                   # never touch a repo with history
    if drop_git:
        for p in path.iterdir():
            if p.is_dir() and not p.is_symlink():
                if sys.version_info >= (3, 12):
                    shutil.rmtree(p, onexc=_writable)
                else:
                    shutil.rmtree(p, onerror=_writable)
            else:
                p.unlink()
        return
    for p in path.iterdir():
        if p.name == ".git" or p.name in keep:
            continue
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError:
            pass
    _git(path, "read-tree", "--empty", check=False)


# ----------------------------------------------------------------------------- the profile

def project_draft(*, example: Path = EXAMPLE, **kw) -> str:
    import tomli_w
    raw = project_raw(example=example, **kw)
    return ("# written by `python -m foundry_coordinator new-game` from "
            "projects/roblox/project.example.toml.\n# A draft: the coordinator does not load it. "
            "Review it, then rename it project.toml (or paste\n# it into Automation -> Settings) "
            "and deploy.\n" + tomli_w.dumps(raw))


def project_raw(*, project_id: str, name: str, workspace: str, branch: str, url: str,
                push_url: str, studio_sync: str, client: str, assets: bool, env_prefix: str,
                ids: dict, rojo_port: int, push_bridge_port: int,
                git_hosting: str = "github", git_provider: str = "github",
                ssh_host_key: str = "", web_url: str = "", studio_only: bool = False,
                example: Path = EXAMPLE) -> dict:
    """The first settings draft as a parsed profile (v0.181.321: the router's New Roblox game
    page builds the same draft without tomli_w)."""
    with open(example, "rb") as f:
        raw = tomllib.load(f)
    raw["id"], raw["name"] = project_id, name
    ws = raw.setdefault("workspace", {})
    ws.update({"path": workspace.replace("\\", "/"), "branch": branch})
    if url:
        ws["clone_url"] = url
    if push_url and push_url != url:
        ws["push_url"] = push_url
    # the Git hosting card (12.2): written only when not the defaults
    if git_hosting != "github":
        ws["git_hosting"] = git_hosting
    if git_provider != "github":
        ws["git_provider"] = git_provider
    if git_hosting == "both" and git_provider != "github":
        ws["git_primary"] = "lan"           # the primary is the LAN server (it keeps the mirror)
    pins = [x.strip() for x in str(ssh_host_key or "").splitlines() if x.strip()]
    if pins:
        ws["ssh_host_key"] = pins
    if web_url.strip():
        ws["web_url"] = web_url.strip()
    rb = raw.setdefault("roblox", {})
    rb.update({"env_prefix": env_prefix, "studio_sync": studio_sync,
               "asset_pipeline": bool(assets),
               "test_universe_id": int(ids.get("test_universe") or 0),
               "test_place_id": int(ids.get("test_place") or 0),
               "live_universe_id": int(ids.get("live_universe") or 0)})
    if ids.get("live_place"):
        rb["never_publish_place_ids"] = [int(ids["live_place"])]
    if studio_only:
        # v0.181.328 (D24): the game lives in Studio; no sprint before its import lands
        rb["studio_import"] = True
    if studio_sync == "rojo" or int(rojo_port) != DEFAULT_ROJO_PORT:
        # v0.181.340: a picked port is recorded whatever the sync mode (game.toml has it)
        rb["rojo_port"] = int(rojo_port)
    if int(push_bridge_port) != DEFAULT_PUSH_BRIDGE_PORT:
        rb["push_bridge_port"] = int(push_bridge_port)
    raw.setdefault("publish", {})["branch"] = branch
    cl = raw.setdefault("client", {})
    if client == "kilo":
        cl.update({"kind": "kilo", "url": "http://127.0.0.1:4096",
                   "password_env": "KILO_SERVER_PASSWORD", "agent": "code"})
        cl.pop("api", None)
        raw.setdefault("helpers", {})["worker_client"] = "kilo"
        raw.setdefault("lead_manager", {})["kilo_client"] = "kilo"
    return raw


# ----------------------------------------------------------------------------- the command

def add_parser(sub) -> None:
    x = sub.add_parser("new-game", help="seed a new Roblox game repo from the kit (refuses a repo "
                                        "with commits; pushes only with --push and an OK)")
    x.add_argument("--id", required=True, dest="project_id")
    x.add_argument("--name", default="")
    x.add_argument("--repo", required=True, help="the empty game repo: a clone URL or a local folder")
    x.add_argument("--dest", default="", help="where to clone a URL (default: <source root>/<repo name>)")
    x.add_argument("--branch", default="main")
    x.add_argument("--sync", required=True, choices=list(SYNC_MODES), dest="studio_sync")
    x.add_argument("--rojo-fallback", action="store_true",
                   help="keep the Rojo pin and helpers in a non-Rojo game (switch back later)")
    x.add_argument("--client", default="opencode", choices=list(CLIENTS))
    x.add_argument("--assets", default="on", choices=["on", "off"])
    x.add_argument("--env-prefix", default="")
    x.add_argument("--package-name", default="")
    for k in ("test-universe", "test-place", "live-universe", "live-place"):
        x.add_argument(f"--{k}", type=int, default=0)
    x.add_argument("--rojo-port", type=int, default=DEFAULT_ROJO_PORT)
    x.add_argument("--push-bridge-port", type=int, default=DEFAULT_PUSH_BRIDGE_PORT)
    x.add_argument("--push-url", default="", help="where the first push goes (default: the clone URL)")
    x.add_argument("--git-hosting", default="github", choices=["github", "lan", "both"],
                   help="[workspace] git_hosting in the settings draft")
    x.add_argument("--git-provider", default="github", choices=["github", "forgejo", "plain"],
                   help="[workspace] git_provider in the settings draft")
    x.add_argument("--ssh-host-key", default="", help="the git server's pinned ssh host key "
                                                      "([workspace] ssh_host_key)")
    x.add_argument("--web-url", default="", help="the repo's web page ([workspace] web_url)")
    x.add_argument("--studio-only", dest="studio_only", action="store_true",
                   help="the game lives only in Studio: its settings wait for the Studio import "
                        "([roblox] studio_import; not with --sync rojo)")
    x.add_argument("--push", action="store_true", help="push the first commit (asks for an OK)")
    x.add_argument("--yes", action="store_true", help="the OK for --push, given up front")
    x.add_argument("--draft-dir", default="", help="where <id>/project.draft.toml goes "
                                                   "(default: foundry_coordinator/projects)")


def seed(a, *, say: Callable[[str], None] = print, ask: Callable[[str], str] = input,
         kit_dir: Path = KIT_DIR) -> dict:
    pid = str(a.project_id).strip()
    if not ID_RE.match(pid):
        raise SeedError("--id: lower-case letters, digits, . _ - (start with a letter or digit)")
    if pid in RESERVED_IDS:
        raise SeedError(f"--id {pid} is taken (AnimalUprising's or the kit adapter's)")
    name = a.name.strip() or pid
    if re.search(r'["\\\x00-\x1f]', name):
        raise SeedError('--name: no quotes, backslashes or control characters')
    # v0.181.334: the same rule for every value the template fills in (kit upgrade checks
    # the lock's values the same way), and a length cap
    for label, v in (("--name", name), ("--package-name", a.package_name or ""),
                     ("the repo name", repo_name_of(a.repo, name))):
        if re.search(r'["\\\x00-\x1f]', v) or len(v) > 400:
            raise SeedError(f"{label}: no quotes, backslashes or control characters, at most "
                            "400 characters")
    env = (a.env_prefix or default_env_prefix(pid)).strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,15}", env):
        raise SeedError("--env-prefix: A-Z, 0-9 and _, starting with a letter")
    if env == "AU":
        raise SeedError("--env-prefix AU belongs to AnimalUprising")
    for port in (a.rojo_port, a.push_bridge_port):
        if not 1024 <= int(port) <= 65535:
            raise SeedError("ports must be 1024-65535")
    if getattr(a, "studio_only", False) and a.studio_sync == "rojo":
        raise SeedError("--studio-only needs --sync mcp_push or manual (the Studio import "
                        "takes the place's scripts; Rojo would replace them)")
    draft_root = Path(a.draft_dir) if a.draft_dir else PROFILES
    draft = draft_root / pid / "project.draft.toml"
    if (draft_root / pid / "project.toml").exists() or draft.exists():
        raise SeedError(f"a profile for {pid} already exists in {draft_root / pid}")
    ids = {"test_universe": a.test_universe, "test_place": a.test_place,
           "live_universe": a.live_universe, "live_place": a.live_place}
    path, url = prepare_checkout(a.repo, a.dest or None, a.branch)
    if a.push and not (a.push_url or url):
        raise SeedError("--push needs a remote: --repo as a URL, an origin, or --push-url")
    version = kit_version(kit_dir)
    values = token_values(project_id=pid, name=name, repo_name=repo_name_of(a.repo, name),
                          env_prefix=env, studio_sync=a.studio_sync, ids=ids,
                          rojo_port=a.rojo_port, push_bridge_port=a.push_bridge_port,
                          version=version, package_name=a.package_name)
    options = {"studio_sync": a.studio_sync, "assets": a.assets == "on",
               "rojo_fallback": bool(a.rojo_fallback), "client": a.client}
    before = {p.name for p in path.iterdir()}
    try:
        hashes = render(path, values, studio_sync=a.studio_sync, assets=a.assets == "on",
                        rojo_fallback=a.rojo_fallback, kit_dir=kit_dir)
        lock = path / LOCK_REL
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps(lock_doc(values, options, hashes, kit_dir), indent=1) + "\n",
                        encoding="utf-8", newline="\n")
        say(f"rendered kit v{version} into {path} ({len(hashes)} files)")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", f"kit: initial v{version}",
             "-m", f"Seeded by `python -m foundry_coordinator new-game` from kits/roblox "
                   f"v{version} (studio_sync {a.studio_sync}, assets {a.assets}"
                   + (", rojo fallback" if a.rojo_fallback else "") + f", client {a.client}).")
    except Exception as e:                                         # noqa: BLE001
        # v0.181.335: nothing half-made. The repo held only .git before (prepare refuses any
        # other file), so the rendered files go and the index is emptied: a rerun works
        try:
            # a clone this command made (from a URL into an empty folder) goes too: the
            # folder must be empty again for the rerun's clone
            _undo_render(path, keep=before, drop_git=_is_url(a.repo))
        except Exception:                                         # noqa: BLE001
            raise SeedError(f"{e}; the files it rendered in {path} could not all be taken "
                            f"back: remove them before running it again") from e
        raise SeedError(f"{e}; nothing was kept in {path}, so the command can be run again")
    sha = _git(path, "rev-parse", "HEAD").stdout.strip()
    say(f"committed {sha[:12]} kit: initial v{version} on {a.branch}")
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text(project_draft(
        project_id=pid, name=name, workspace=str(path.resolve()), branch=a.branch, url=url,
        push_url=a.push_url, studio_sync=a.studio_sync, client=a.client,
        assets=a.assets == "on", env_prefix=env, ids=ids, rojo_port=a.rojo_port,
        push_bridge_port=a.push_bridge_port,
        git_hosting=getattr(a, "git_hosting", "github") or "github",
        git_provider=getattr(a, "git_provider", "github") or "github",
        ssh_host_key=getattr(a, "ssh_host_key", "") or "",
        web_url=getattr(a, "web_url", "") or "",
        studio_only=bool(getattr(a, "studio_only", False))),
        encoding="utf-8", newline="\n")
    pushed = False
    target = a.push_url or url
    if a.push:
        say(f"About to push {a.branch} ({sha[:12]}) to {target}.")
        ok = "yes" if a.yes else ask("Type yes to push: ").strip().lower()
        if ok != "yes":
            say("not pushed (no OK); push later with: git push -u origin " + a.branch)
        else:
            try:
                if a.push_url and a.push_url != url:
                    _git(path, "push", "-u", a.push_url, f"HEAD:refs/heads/{a.branch}",
                         timeout=900)
                else:
                    _git(path, "push", "-u", "origin", a.branch, timeout=900)
                pushed = True
                say(f"pushed {a.branch} to {target}")
            except SeedError as e:
                say(f"the push failed ({e}); the commit and the draft are kept: push later "
                    f"with: git -C {path} push -u origin {a.branch}")
    else:
        say("not pushed (no --push)")
    say(f"wrote the settings draft {draft}: review it, rename it project.toml (or paste it into "
        "Automation -> Settings) and deploy")
    return {"path": str(path), "sha": sha, "pushed": pushed, "draft": str(draft),
            "files": len(hashes), "version": version, "env_prefix": env}


def main(a) -> int:
    try:
        seed(a)
    except SeedError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0
