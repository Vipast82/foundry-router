"""The Studio import (Roblox game factory plan 11 R2, D24; v0.181.328).

A game that lives only in Studio (the son's game today) has no files. `studio_gate import`
runs once on the owner's own workstation, with the owner's place open in their Studio:

  * it lists every script under the services a game keeps code in (through the official
    Studio MCP's execute_luau, Edit DataModel; nothing in Studio is changed);
  * it reads their sources, and writes them as files in the project-map layout under
    `src/studio/<service>/` (Rojo's naming: `*.server.luau` Script, `*.client.luau`
    LocalScript, `*.luau` ModuleScript, `init.*` for a script that holds scripts, folders
    for Folders), plus a `$path` for each service in `default.project.json`;
  * it lists what it did not take (scripts inside a Model, a ScreenGui or any other
    non-Folder instance, names a file cannot carry, names already used by the project map,
    and every model and non-script instance: those stay in the place, R3);
  * it commits all that with git plumbing on an `import/<date>-<id>` branch on top of HEAD
    (the working tree is untouched) and records an open item; the owner approves it in the
    Inbox (it lands through Repo changes) or discards it.

Nothing is tagged in Studio by the import: after the import lands, the push's adopt step tags
the scripts that equal HEAD (so an import nobody approved can never make a push delete them).

The import commit also holds `.foundry/studio-import.json`: every imported script's names and
hash at import time. It is in git, so any clone knows the import landed (readiness), and the
push keeps a script changed in Studio since the import (it has no tag yet) instead of
overwriting it. Added map nodes ignore unknown instances (the place's models stay), and a
root the map already mounts on its own src/studio folder or on an empty folder (the
template's src/first) is filled in place.

`import --compare` reads Studio again and compares it with the waiting import branch (or HEAD
once it landed): what was added, changed or removed in Studio since. It writes nothing. A
plain second run, while an import waits or after one landed, compares too.

Run it in the checkout the project's coordinator uses (the record and the branch live in that
clone until the import lands).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Optional

from foundry_platform import no_window_kw

# the services a game keeps code in, and the folder each one's scripts go to
ROOTS = (
    (("ServerScriptService",), "src/studio/ServerScriptService"),
    (("ReplicatedStorage",), "src/studio/ReplicatedStorage"),
    (("ReplicatedFirst",), "src/studio/ReplicatedFirst"),
    (("ServerStorage",), "src/studio/ServerStorage"),
    (("StarterPlayer", "StarterPlayerScripts"), "src/studio/StarterPlayerScripts"),
    (("StarterPlayer", "StarterCharacterScripts"), "src/studio/StarterCharacterScripts"),
    (("StarterGui",), "src/studio/StarterGui"),
    (("StarterPack",), "src/studio/StarterPack"),
    (("Workspace",), "src/studio/Workspace"),
)
# v0.181.337 (gap audit): services that can hold scripts the import does not take; each one
# found is reported as staying in the place (never silently left out)
OTHER_SERVICES = ("Lighting", "SoundService", "Teams", "Chat", "TextChatService",
                  "MaterialService", "LocalizationService", "TestService")
SCRIPT_CLASSES = ("Script", "LocalScript", "ModuleScript")
SUFFIX = {"Script": ".server.luau", "LocalScript": ".client.luau", "ModuleScript": ".luau"}
INIT = {"Script": "init.server.luau", "LocalScript": "init.client.luau",
        "ModuleScript": "init.luau"}
BRANCH_PREFIX = "import/"
MAX_SCRIPTS = 5000
READ_CHUNK = 20
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}
# what the kit's pre-commit hook refuses as a credential (tools/hooks/precommit_check.py):
# a script holding one is refused up front, never found out as a failed landing
SECRETS = [
    (re.compile(r"_\|WARNING:-DO-NOT-SHARE-THIS"), "Roblox .ROBLOSECURITY cookie"),
    (re.compile(r"\.ROBLOSECURITY\s*[=:]\s*\S{20,}"), "Roblox cookie assignment"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"), "private key"),
    (re.compile(r"(?i)(x-api-key|api[_-]?key|open[_-]?cloud[_-]?key|secret|token)\s*[=:]\s*"
                r"['\"][A-Za-z0-9+/_\-]{24,}['\"]"), "API key/token literal"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "API secret key"),
]
MAX_NAME = 80                     # one path component
MAX_PATH = 200                    # a repo path (Windows checkouts stay under MAX_PATH)
IMPORT_FILE = ".foundry/studio-import.json"     # every imported script's hash, in git

# every script under the roots, with the classes of what holds it; and the non-script
# instances directly under each root (what stays in the place)
SYNC_LIST = r'''-- foundry-sync:list
local HS = game:GetService("HttpService")
local roots = HS:JSONDecode(__ITEMS__)
local MAX = __MAX__
local out = {s = {}, o = {}, on = 0, more = false}
local n, seen = 0, 0
local MAX_OTHER = 500
-- names shared with another instance beside it (also by case): FindFirstChild cannot tell
-- them apart, and Rojo and a Windows folder merge them
local counts = {}
local function shared(inst)
    local par = inst.Parent
    if par == nil then return false end
    local c = counts[par]
    if c == nil then
        c = {}
        for _, ch in ipairs(par:GetChildren()) do
            local k = string.lower(ch.Name)
            c[k] = (c[k] or 0) + 1
        end
        counts[par] = c
    end
    return (c[string.lower(inst.Name)] or 0) > 1
end
local function rootOf(names)
    local ok, inst = pcall(function() return game:GetService(names[1]) end)
    if not ok then return nil end
    for i = 2, #names do
        if inst == nil then return nil end
        inst = inst:FindFirstChild(names[i])
    end
    return inst
end
local function fnv1a32(s)
    local h = 2166136261
    for i = 1, #s do
        h = bit32.bxor(h, s:byte(i))
        local lo = h % 65536
        local hi = (h - lo) / 65536
        h = (((hi * 16777619) % 65536) * 65536 + (lo * 16777619) % 4294967296) % 4294967296
    end
    return h
end
for r, names in ipairs(roots) do
    local root = rootOf(names)
    if root ~= nil then
        for _, ch in ipairs(root:GetChildren()) do
            if not ch:IsA("LuaSourceContainer") and not ch:IsA("Folder") then
                out.on = out.on + 1
                if #out.o < MAX_OTHER then
                    table.insert(out.o, {r = r, n = ch.Name, c = ch.ClassName,
                                         k = #ch:GetDescendants()})
                end
            end
        end
        for _, d in ipairs(root:GetDescendants()) do
            if d:IsA("LuaSourceContainer") and (d.ClassName == "Script" or
                    d.ClassName == "LocalScript" or d.ClassName == "ModuleScript") then
                n = n + 1
                if n > MAX then out.more = true break end
                local path, chain, p, dup = {}, {}, d, false
                while p ~= nil and p ~= root do
                    table.insert(path, 1, p.Name)
                    if p ~= d then table.insert(chain, 1, p.ClassName) end
                    if shared(p) then dup = true end
                    p = p.Parent
                end
                local okE, en = pcall(function() return d.Enabled end)
                local okR, rc = false, ""
                if d:IsA("Script") then     -- v0.181.337: a LocalScript is a Script too
                    okR, rc = pcall(function() return d.RunContext.Name end)
                end
                local other = 0
                for _, ch in ipairs(d:GetChildren()) do
                    if not ch:IsA("LuaSourceContainer") and not ch:IsA("Folder") then
                        other = other + 1
                    end
                end
                table.insert(out.s, {r = r, n = path, a = chain, c = d.ClassName, x = other,
                                     d = dup, e = (not okE) or en ~= false,
                                     rc = okR and rc or "",
                                     h = string.format("%08x", fnv1a32(d.Source))})
            end
            seen = seen + 1
            if seen % 2000 == 0 then task.wait() end
        end
    end
    if out.more then break end
end
-- v0.181.337: scripts under the services the import does not take (they stay in the place)
out.x, out.xn = {}, 0
for _, sname in ipairs(HS:JSONDecode(__OTHER__)) do
    local okS, svc = pcall(function() return game:GetService(sname) end)
    if okS and svc ~= nil then
        for _, d in ipairs(svc:GetDescendants()) do
            if d:IsA("LuaSourceContainer") then
                out.xn = out.xn + 1
                if #out.x < 200 then table.insert(out.x, d:GetFullName()) end
            end
        end
    end
end
return HS:JSONEncode(out)
'''


class ImportError_(Exception):
    pass


def _bad_name(name: str) -> str:
    """Why a file cannot carry this instance name ('' = it can)."""
    if not name or name != name.strip() or name.endswith(".") or name.startswith("."):
        return "a name with spaces or a dot at its start or end, or no name"
    if len(name) > MAX_NAME:
        return f"a name longer than {MAX_NAME} characters"
    if _BAD_NAME.search(name):
        return "a name with a character a file name cannot hold"
    if name.split(".")[0].lower() in _RESERVED:
        return "a name Windows reserves"
    if name.lower().startswith("init.") or name.lower() == "init":
        return "a name Rojo reads as an init script"
    if re.search(r"\.(server|client|luau?|json|txt|csv|toml|ya?ml|rbxmx?|meta)$", name, re.I):
        return "a name that ends like a Rojo file type"
    return ""


def _mapped_children(project: Optional[dict], root: tuple) -> set:
    """Names the project map already uses directly under a root (they cannot be imported
    there: two sources for one instance)."""
    node = (project or {}).get("tree") or {}
    for k in root:
        node = node.get(k) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return set()
    return {k for k in node if not k.startswith("$")}


def plan(listing: dict, project: Optional[dict], reuse: Optional[dict] = None) -> dict:
    """{files: {repo path: {names, cls, hash, kept, r}}, not_taken: [{path, why}], other:
    [{path, class, descendants}], other_count, roots: [root index], more} from the
    SYNC_LIST answer. reuse: {root index: folder} for a root the project map already mounts
    on a folder the import may fill (its own src/studio folder, or one with no Luau yet).
    Pure: no Studio, no git."""
    reuse = dict(reuse or {})
    rows = []
    for s in listing.get("s") or []:
        if not isinstance(s, dict):
            continue
        try:
            r = int(s.get("r") or 0)
        except (TypeError, ValueError):
            continue
        names = [str(x) for x in s.get("n") or []] if isinstance(s.get("n"), list) else []
        cls = str(s.get("c") or "")
        chain = [str(x) for x in s.get("a") or []] if isinstance(s.get("a"), list) else []
        if 1 <= r <= len(ROOTS) and names and cls in SCRIPT_CLASSES:
            rows.append((r, names, cls, chain, s))
    rows.sort(key=lambda x: (x[0], len(x[1]), x[1]))     # parents before children
    by_parent: dict = {}
    for r, names, *_ in rows:
        by_parent.setdefault((r, tuple(names[:-1])), []).append(names[-1])
    clash: set = set()                    # siblings that collide, also by case
    for (r, parent), kids in by_parent.items():
        low: dict = {}
        for k in kids:
            low.setdefault(k.lower(), []).append(k)
        for v in low.values():
            if len(v) > 1:
                clash.update((r, parent + (k,)) for k in v)
    # a script that holds a script anywhere below it is a folder with an init file
    holders = {(r, tuple(names[:k])) for r, names, *_ in rows for k in range(1, len(names))}
    whole = mapped_root_paths(project) - set(reuse)
    files: dict = {}
    not_taken: list = []
    refused: set = set()
    taken_paths: set = set()
    for r, names, cls, chain, s in rows:
        root, base = ROOTS[r - 1]
        base = reuse.get(r) or base
        where = ".".join(root + tuple(names))
        why = ""
        if s.get("d") is True:
            why = "another instance beside it (or beside a folder it is in) has the same name"
        elif s.get("e") is False:
            why = "a disabled script (stays in the place)"
        elif str(s.get("rc") or "") not in ("", "Legacy"):
            why = f"RunContext {str(s.get('rc'))[:20]} (stays in the place)"
        elif r in whole:
            why = f"the project map already maps {'.'.join(root)} as a whole"
        elif names[0] in _mapped_children(project, root):
            why = f"the project map already uses {'.'.join(root + (names[0],))}"
        else:
            for k, c in enumerate(chain):
                if c not in ("Folder", *SCRIPT_CLASSES):
                    why = f"inside a {c} (stays in the place)"
                    break
                if c in SCRIPT_CLASSES and (r, tuple(names[:k + 1])) in refused:
                    why = "a script it lives in was not taken"
                    break
        if not why:
            for k in range(len(names)):
                b = _bad_name(names[k])
                if b:
                    why = f"{b}: {names[k]!r}"
                    break
                if (r, tuple(names[:k + 1])) in clash:
                    why = f"two instances named {names[k]!r} in one place"
                    break
        if why:
            refused.add((r, tuple(names)))
            not_taken.append({"path": where, "why": why,
                              "mapped": "the project map already" in why})
            continue
        if (r, tuple(names)) in holders:              # it holds scripts: a folder + init
            rel = "/".join(names) + "/" + INIT[cls]
        else:
            rel = "/".join(names[:-1] + [names[-1] + SUFFIX[cls]])
        path = f"{base}/{rel}"
        if len(path) > MAX_PATH:
            refused.add((r, tuple(names)))
            not_taken.append({"path": where, "why": f"its file path is longer than {MAX_PATH} "
                                                    "characters"})
            continue
        if path.lower() in taken_paths:
            refused.add((r, tuple(names)))
            not_taken.append({"path": where, "why": "its file name is already taken"})
            continue
        taken_paths.add(path.lower())
        files[path] = {"names": list(root) + names, "cls": cls, "hash": str(s.get("h") or ""),
                       "kept": int(s.get("x") or 0) if str(s.get("x") or "0").isdigit() else 0,
                       "r": r, "base": base}
    other = []
    for o in listing.get("o") or []:
        try:
            r = int(o.get("r") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if 1 <= r <= len(ROOTS):
            try:
                k = int(o.get("k") or 0)
            except (TypeError, ValueError):
                k = 0
            other.append({"path": ".".join(ROOTS[r - 1][0] + (str(o.get("n")),)),
                          "class": str(o.get("c") or ""), "descendants": k})
    try:
        on = int(listing.get("on") or len(other))
    except (TypeError, ValueError):
        on = len(other)
    # v0.181.337: scripts under services the import does not take
    xs = [str(x)[:300] for x in (listing.get("x") or []) if isinstance(x, str)][:200]
    try:
        xn = max(int(listing.get("xn") or 0), len(xs))
    except (TypeError, ValueError):
        xn = len(xs)
    for x in xs:
        not_taken.append({"path": x, "why": "under a service the import does not take "
                                            "(stays in the place)"})
    return {"files": files, "not_taken": not_taken, "other": other, "other_count": on,
            "elsewhere_count": xn,
            "mapped_skips": [x for x in not_taken if x.get("mapped")],
            "roots": sorted({f["r"] for f in files.values()}), "more": bool(listing.get("more"))}


def project_with_roots(project: Optional[dict], roots: list, name: str = "game",
                       reuse: Optional[dict] = None) -> dict:
    """default.project.json with a $path for every root that got files. A root node that
    already has its own $path is left alone (reused, or its scripts were refused by
    plan()). Each node it adds ignores unknown instances: the place's models, parts and UI
    are not in git, and Rojo would delete them otherwise."""
    proj = json.loads(json.dumps(project)) if isinstance(project, dict) else \
        {"name": name, "tree": {"$className": "DataModel"}}
    tree = proj.setdefault("tree", {"$className": "DataModel"})
    for r in roots:
        names, base = ROOTS[r - 1]
        node = tree
        for k in names:
            node = node.setdefault(k, {})
        if "$path" not in node:
            node["$path"] = base
        elif r in (reuse or {}):
            node["$path"] = reuse[r]          # {"optional": p} -> p: the push maps plain paths
        node.setdefault("$ignoreUnknownInstances", True)
    return proj


def _node_path(project: Optional[dict], names: tuple) -> str:
    node = (project or {}).get("tree") or {}
    for k in names:
        node = node.get(k) if isinstance(node, dict) else None
    p = node.get("$path") if isinstance(node, dict) else None
    if isinstance(p, dict):
        p = p.get("optional")
    return str(p).replace("\\", "/").strip("/") if isinstance(p, str) else ""


def reusable_roots(repo: str, project: Optional[dict], rev: str = "HEAD") -> dict:
    """{root index: folder} of roots the map mounts on a folder the import may fill: the
    import's own src/studio/<root> (a compare after it landed), or a folder that holds no
    Luau at `rev` yet (the template's optional src/first)."""
    out = {}
    mine = set()                       # the landed import's own files
    h = _git(repo, "show", f"{rev}:{IMPORT_FILE}")
    if h.returncode == 0:
        try:
            mine = {str(s.get("path") or "") for s in json.loads(h.stdout.decode("utf-8"))
                    .get("scripts") or [] if isinstance(s, dict)}
        except (ValueError, AttributeError):
            mine = set()
    for i, (names, base) in enumerate(ROOTS, 1):
        p = _node_path(project, names)
        if not p:
            continue
        if p == base:
            out[i] = p
            continue
        t = _git(repo, "cat-file", "-t", f"{rev}:{p}")
        if t.returncode == 0 and t.stdout.decode().strip() != "tree":
            continue                   # a file mount, never a folder to fill
        r = _git(repo, "ls-tree", "-r", "--name-only", rev, "--", p + "/")
        luau = [x for x in r.stdout.decode("utf-8", "replace").split("\n")
                if x.endswith((".lua", ".luau"))]
        if r.returncode == 0 and all(x in mine for x in luau):
            out[i] = p
    return out


def mapped_root_paths(project: Optional[dict]) -> set:
    """Roots whose node already has its own $path in the project map (refused wholesale)."""
    out = set()
    for i, (names, _base) in enumerate(ROOTS, 1):
        node = (project or {}).get("tree") or {}
        for k in names:
            node = node.get(k) if isinstance(node, dict) else None
        if isinstance(node, dict) and "$path" in node:
            out.add(i)
    return out


def _git(repo, *args, env=None, inp=None, timeout=300):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, input=inp, env=env,
                          timeout=timeout, **no_window_kw())


def _ok(r, what):
    if r.returncode != 0:
        raise ImportError_(f"git {what} failed: " + r.stderr.decode("utf-8", "replace")[:300])
    return r.stdout.decode("utf-8", "replace").strip()


def hashes_doc(branch: str, files: dict) -> dict:
    """The tracked .foundry/studio-import.json: every imported script's names and hash at
    import time. In git, so the landed import (and what Studio held then) survives a fresh
    clone or another machine."""
    return {"branch": branch, "scripts": [
        {"path": path, "names": f["names"], "hash": f["hash"]}
        for path, f in sorted(files.items())]}


def release_project(repo: str) -> Optional[dict]:
    """v0.181.337 (gap audit): release.project.json at HEAD (the kit's release build map),
    None when HEAD has none. One that does not parse stops the import (its mounts would be
    lost)."""
    if not _has_head(repo):
        return None
    r = _git(repo, "show", "HEAD:release.project.json")
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        d = None
    if not isinstance(d, dict):
        raise ImportError_("release.project.json at HEAD is not plain JSON (comments or "
                           "trailing commas?); fix it first, nothing was written")
    return d


def commit(repo: str, files: dict, project: dict, message: str, hashes: dict,
           release: Optional[dict] = None) -> tuple:
    """(branch, sha, base): an import/<date>-<id> branch on top of HEAD (or a root commit in
    an empty repository) holding `files` {path: text}, default.project.json and the hashes
    file. The working tree and the index are untouched. Two batched git calls write every
    blob and the tree, whatever the number of files."""
    from foundry_coordinator import studio_edits as SE
    iid = uuid.uuid4().hex[:8]
    branch = f"{BRANCH_PREFIX}{time.strftime('%Y-%m-%d', time.gmtime())}-{iid}"
    r = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    base = r.stdout.decode().strip() if r.returncode == 0 else ""
    work = os.path.join(os.path.dirname(SE.record_path(repo)), f"import-{iid}")
    os.makedirs(work, exist_ok=True)
    idx = os.path.join(work, "index")
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    try:
        _ok(_git(repo, "read-tree", base, env=env) if base else
            _git(repo, "read-tree", "--empty", env=env), "read-tree")
        blobs = dict(files)
        blobs["default.project.json"] = json.dumps(project, indent=2, ensure_ascii=False) + "\n"
        if release is not None:      # v0.181.337: the release build mounts the same folders
            blobs["release.project.json"] = json.dumps(release, indent=2,
                                                       ensure_ascii=False) + "\n"
        blobs[IMPORT_FILE] = json.dumps({**hashes, "branch": branch}, indent=1,
                                        ensure_ascii=False) + "\n"
        paths = sorted(blobs)
        tmp = []
        for k, path in enumerate(paths):
            t = os.path.join(work, f"{k}.blob")
            with open(t, "wb") as f:
                f.write(blobs[path].encode("utf-8"))
            tmp.append(t)
        out = _ok(_git(repo, "hash-object", "-w", "--no-filters", "--stdin-paths",
                       inp=("\n".join(tmp) + "\n").encode("utf-8")), "hash-object")
        shas = out.split()
        if len(shas) != len(paths):
            raise ImportError_(f"git hash-object returned {len(shas)} hashes for {len(paths)} "
                               "files")
        info = "".join(f"100644 {h}\t{p}\n" for h, p in zip(shas, paths))
        _ok(_git(repo, "update-index", "--add", "--index-info", env=env,
                 inp=info.encode("utf-8")), "update-index")
        tree = _ok(_git(repo, "write-tree", env=env), "write-tree")
        args = ["-c", "user.name=Foundry", "-c", "user.email=foundry@localhost", "commit-tree",
                tree, "-m", message]
        if base:
            args += ["-p", base]
        sha = _ok(_git(repo, *args), "commit-tree")
        _ok(_git(repo, "update-ref", f"refs/heads/{branch}", sha, ""), "update-ref")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return branch, sha, base


def read_tree_files(repo: str, rev: str, prefixes=("src/studio/",)) -> dict:
    """{path: text} of the Luau files under `prefixes` at `rev` (for --compare), read with
    one cat-file --batch."""
    r = _git(repo, "ls-tree", "-r", "-z", rev, "--", *prefixes)
    if r.returncode != 0:
        return {}
    rows = []
    for ent in r.stdout.decode("utf-8", "replace").split("\0"):
        if "\t" in ent:
            meta, path = ent.split("\t", 1)
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob" and path.endswith((".lua", ".luau")):
                rows.append((path, parts[2]))
    if not rows:
        return {}
    b = _git(repo, "cat-file", "--batch", inp=("\n".join(s for _, s in rows) + "\n").encode())
    if b.returncode != 0:
        return {}
    out, data, pos = {}, b.stdout, 0
    for path, _sha in rows:
        nl = data.find(b"\n", pos)
        if nl < 0:
            break
        head = data[pos:nl].split()
        if len(head) != 3:             # "<sha> missing"
            pos = nl + 1
            continue
        size = int(head[2])
        out[path] = data[nl + 1:nl + 1 + size].decode("utf-8", "replace")
        pos = nl + 1 + size + 1
    return out


# ---- the command -----------------------------------------------------------------------
def _read_sources(g, files: dict) -> dict:
    """{path: source} read through SYNC_READ, each checked against the listing's hash."""
    from foundry_coordinator.projects.roblox import studio_gate as G
    paths = sorted(files)
    out: dict = {}
    for i in range(0, len(paths), READ_CHUNK):
        chunk = paths[i:i + READ_CHUNK]
        try:
            r = G._sync_call(g, G.SYNC_READ, [files[p]["names"] for p in chunk],
                             f"import read {i + 1}-{i + len(chunk)} of {len(paths)}")
        except G.GateTooling as e:
            raise ImportError_(str(e).replace("Studio push: ", "", 1)) from None
        got = r.get("r")
        if not isinstance(got, list) or len(got) != len(chunk):
            raise ImportError_(f"reading the scripts returned {len(got or [])} result(s) for "
                               f"{len(chunk)}")
        for p, x in zip(chunk, got):
            src = x.get("s") if isinstance(x, dict) else None
            if not isinstance(src, str):
                raise ImportError_(f"{p} could not be read from Studio")
            if G.fnv1a32_hex(src.encode("utf-8")) != files[p]["hash"]:
                raise ImportError_(f"{p} changed in Studio while it was read; nothing was "
                                   "written, run it again")
            out[p] = src
        if hasattr(g, "beat"):
            g.beat(f"import read {i + len(chunk)}/{len(paths)}")
    return out


def _project(repo: str):
    """(project map at HEAD or None, reusable roots). A map HEAD has but that does not parse
    stops the import: replacing it would drop every mount the game has."""
    from foundry_coordinator.projects.roblox import studio_gate as G
    if not _has_head(repo):
        return None, {}
    project = G.project_at(repo, "HEAD")
    if project is None and _git(repo, "cat-file", "-e", "HEAD:default.project.json"
                                ).returncode == 0:
        raise ImportError_("default.project.json at HEAD is not plain JSON (comments or "
                           "trailing commas?); fix it first, nothing was written")
    return project, reusable_roots(repo, project)


def scan(g) -> tuple:
    """(plan, sources, project) from the open place."""
    from foundry_coordinator.projects.roblox import studio_gate as G
    project, reuse = _project(g.repo)
    code = G.fill(SYNC_LIST, max=str(MAX_SCRIPTS),
                  other=G.luau_long(json.dumps(list(OTHER_SERVICES))))
    code = G.fill(code, items=G.luau_long(json.dumps([list(r) for r, _ in ROOTS])))
    text, err = g.edit(code, "import list", max(float(getattr(g, "call_timeout", 120) or 120),
                                                 300.0))
    listing = None if err else G.extract_json(text)
    if not isinstance(listing, dict):
        raise ImportError_(f"listing the scripts failed: {G.one_line(text, 300)}")
    p = plan(listing, project, reuse)
    if p["more"]:
        raise ImportError_(f"the place holds more than {MAX_SCRIPTS} scripts; nothing was "
                           "written")
    return p, _read_sources(g, p["files"]), project


def secrets_in(sources: dict) -> list:
    """[(path, what)] of sources that hold what looks like a credential."""
    out = []
    for path, src in sorted(sources.items()):
        for rx, what in SECRETS:
            if rx.search(src):
                out.append((path, what))
                break
    return out


def _has_head(repo: str) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode == 0


def compare(repo: str, rev: str, sources: dict, bases=()) -> dict:
    """{added, changed, removed} between the Luau files of `rev` under the import's folders
    (each root's own) and Studio."""
    tops = sorted({b.rstrip("/") + "/" for b in bases} | {"src/studio/"})
    have = read_tree_files(repo, rev, tuple(tops))
    return {"added": sorted(p for p in sources if p not in have),
            "changed": sorted(p for p in sources if p in have and have[p] != sources[p]),
            "removed": sorted(p for p in have if p not in sources)}


def report(p: dict, out) -> None:
    out(f"IMPORT TAKES {len(p['files'])} script(s)")
    for x in p["not_taken"][:500]:
        out(f"NOT TAKEN {x['path']}: {x['why']}")
    for x in p["other"][:500]:
        out(f"STAYS IN THE PLACE {x['path']} ({x['class']}, {x['descendants']} inside)")
    if p.get("elsewhere_count", 0) > 200:
        out(f"NOT TAKEN ... {p['elsewhere_count'] - 200} more script(s) under services the "
            "import does not take")
    if p.get("other_count", 0) > len(p["other"][:500]):
        out(f"STAYS IN THE PLACE ... {p['other_count'] - len(p['other'][:500])} more")
    kept = [path for path, f in p["files"].items() if f.get("kept")]
    for path in kept[:200]:
        out(f"KEPT IN THE PLACE the non-script children of {path}")


def waiting_import(repo: str) -> Optional[dict]:
    """The import item still waiting for the owner's answer (open or queued), if any."""
    from foundry_coordinator import studio_edits as SE
    for i in SE.open_items(SE.load(repo)):
        if i.get("kind") == "import":
            return i
    return None


def record(repo: str, branch: str, sha: str, base: str, p: dict) -> dict:
    from foundry_coordinator import studio_edits as SE
    item = {"id": branch.rsplit("-", 1)[-1], "kind": "import", "branch": branch, "base": base,
            "head": sha, "based": True, "state": "open", "created": time.time(),
            "scripts": [{"path": path, "names": f["names"], "hash": f["hash"]}
                        for path, f in sorted(p["files"].items())][:SE.MAX_PER_ITEM],
            "taken": len(p["files"]), "not_taken": p["not_taken"][:200],
            "other": p["other"][:200]}

    def add(rec):
        rec["items"].append(item)
    SE.update(repo, add)
    return item


def run(a, out=print, official=None, community=None, run_cmd=None) -> int:
    """`studio_gate import [--compare]`: exit 0 done (or compared), 2 not done (the reason
    printed). Under the runner lock and studio.lock (never beside a gate or a push). A run
    while an import waits, or after one landed, compares instead of writing (plan: "a second
    run compares and reports")."""
    from foundry_coordinator import studio_edits as SE
    from foundry_coordinator.projects.roblox import studio_gate as G
    from foundry_coordinator.mcp_stdio import McpError
    if G.sync_mode(a) == "rojo":
        out("IMPORT NOT DONE: the import is for a game Foundry pushes into Studio (studio_sync "
            "mcp_push or manual); Rojo would replace the place's scripts. Pass --sync mcp_push "
            "(or manual), as the project's settings say")
        return 2
    busy = G.acquire_lock(a.repo, "import", "import")
    if busy:
        out(f"IMPORT BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        try:
            waiting = waiting_import(a.repo)
            landed = SE.import_landed(SE.load(a.repo)) or SE.import_in_head(a.repo)
        except (OSError, ValueError) as e:
            out(f"IMPORT NOT DONE: the import record cannot be read ({e})")
            return 2
        comparing = bool(a.compare or waiting or landed)
        if comparing and not a.compare:
            out("IMPORT COMPARES: " + (f"import {waiting['branch']} is waiting for the owner's "
                                        "answer in the Inbox" if waiting else
                                        "the Studio import already landed")
                + "; nothing is written (discard a waiting import in the Inbox to import again)")
        held = G.studio_lock_acquire("import", "studio_gate import")
        if held:
            out(f"IMPORT BUSY: studio.lock is held: {held}")
            return 2
        g = None
        try:
            g = G.Gate(a.repo, "import", "import", place=a.place, official=official,
                       community=community, run_cmd=run_cmd or G.default_run_cmd,
                       call_timeout=a.timeout, out=out, sync="manual", create_dir=False)
            g.official.resolve()
            p, sources, project = scan(g)
        except (G.GateTooling, McpError, ImportError_, OSError, ValueError, TypeError,
                KeyError, AttributeError, subprocess.TimeoutExpired) as e:
            out(f"IMPORT NOT DONE: {e}")
            return 2
        finally:
            if g is not None:
                g.close()
            G.studio_lock_release("import")
        report(p, out)
        if comparing:
            rev = waiting["branch"] if waiting else "HEAD"
            try:
                d = compare(a.repo, rev, sources, {f["base"] for f in p["files"].values()})
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                out(f"IMPORT NOT DONE: comparing with {rev} failed ({e})")
                return 2
            for k in ("added", "changed", "removed"):
                for path in d[k][:500]:
                    out(f"{k.upper()} {path}")
            out(f"IMPORT COMPARED with {rev}: {len(d['added'])} added, {len(d['changed'])} "
                f"changed, {len(d['removed'])} removed in Studio")
            return 0
        if not p["files"]:
            out("IMPORT NOT DONE: no script the import can take (see NOT TAKEN above)")
            return 2
        hits = secrets_in(sources)
        if hits:
            for path, what in hits[:50]:
                out(f"CREDENTIAL {path}: looks like a {what}")
            out(f"IMPORT NOT DONE: {len(hits)} script(s) hold what looks like a credential, "
                "which the game repo's commit hook refuses; move it out of the script in "
                "Studio (a secret belongs in the game's secret store), then import again")
            return 2
        if p["mapped_skips"] and not getattr(a, "skip_mapped", False):
            out(f"IMPORT NOT DONE: {len(p['mapped_skips'])} script(s) sit where the game's "
                "project map already has the template's own folders (see NOT TAKEN above), so "
                "the game's code there would be left out and the template's pushed beside it. "
                "Rename those folders in Studio (for example Shared to GameShared) and import "
                "again, or pass --skip-mapped to leave them in the place")
            return 2
        reuse = {f["r"]: f["base"] for f in p["files"].values()
                 if not f["base"].startswith("src/studio/")}
        proj = project_with_roots(project, [r for r in p["roots"]], name=os.path.basename(
            os.path.abspath(a.repo)), reuse=reuse)
        try:
            rel = release_project(a.repo)
            if rel is not None:
                rel = project_with_roots(rel, [r for r in p["roots"]], reuse=reuse)
            branch, sha, base = commit(a.repo, sources, proj, (
                f"Studio import: {len(p['files'])} script(s) from the place\n\n"
                f"Not taken: {len(p['not_taken'])}; staying in the place: "
                f"{p.get('other_count', len(p['other']))}.\n"
                "Approve it in the Inbox (it lands through Repo changes)."),
                hashes_doc("", p["files"]), release=rel)
            item = record(a.repo, branch, sha, base, p)
        except (ImportError_, OSError, ValueError, TimeoutError,
                subprocess.TimeoutExpired) as e:
            out(f"IMPORT NOT DONE: {e}")
            return 2
        out(f"IMPORT DONE: branch {branch} ({len(p['files'])} script(s)); approve it in the "
            f"Inbox (item {item['id']})")
        return 0
    finally:
        G.release_lock(a.repo)
