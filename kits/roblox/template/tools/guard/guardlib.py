"""guardlib.py - shared helpers for tools/guard (AGENT_RULES §34, PB9).

Stdlib only, Python 3.11+. Works on Windows and Linux.
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys

# how a printed hint calls Python: the Windows launcher, or a Linux slot's python3
PY = "py -3" if os.name == "nt" else "python3"
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

# Track files that hold sprint blocks: docs/SPRINTS*.md and docs/design/SPRINTS*.md (a game may add
# more track files; any file matching these globs is searched, in sorted order).
TRACK_GLOBS = ["docs/SPRINTS*.md", "docs/design/SPRINTS*.md"]


def track_files():
    out = []
    for g in TRACK_GLOBS:
        out += sorted(rel(p) for p in glob.glob(os.path.join(ROOT, g)))
    return out


def force_utf8_stdout():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def rel(path):
    """Repo-relative forward-slash path (case kept); paths outside the repo come back absolute."""
    p = os.path.abspath(path)
    try:
        r = os.path.relpath(p, ROOT)
    except ValueError:
        return p.replace("\\", "/")
    if r.startswith(".."):
        return p.replace("\\", "/")
    return r.replace("\\", "/")


def norm_key(path):
    """Comparable key for a path as a session wrote it (c:\\ vs C:\\, slashes)."""
    return rel(path).lower()


def read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def sha_short(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:10]


def git(*args, check=False):
    r = subprocess.run(["git", "-C", ROOT] + list(args), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r


def sprint_file_id(sprint):
    """UI-1 -> UI_1 (tests/checks/<id>_check.lua naming)."""
    return re.sub(r"[^A-Za-z0-9]", "_", sprint)


def find_sprint_block(sprint):
    """Return (track_file, heading_line_no, block_text) or (None, None, None)."""
    pat = re.compile(r"^#{2,4}\s+" + re.escape(sprint) + r"(\s|$|[^\w-])")
    for tf in track_files():
        p = os.path.join(ROOT, tf)
        if not os.path.isfile(p):
            continue
        lines = read_text(p).splitlines()
        for i, line in enumerate(lines):
            if pat.match(line):
                level = len(line) - len(line.lstrip("#"))
                out = [line]
                for nxt in lines[i + 1:]:
                    m = re.match(r"^(#{1,4})\s", nxt)
                    if m and len(m.group(1)) <= level:
                        break
                    out.append(nxt)
                return tf, i + 1, "\n".join(out).rstrip() + "\n"
    return None, None, None


# ---------------------------------------------------------------- session transcripts
# A transcript folder holds one folder per session: <id>/<id>.json (meta: status, cwd) and
# <id>/<id>.messages.json (the messages). The folder comes from --sessions or the env setting
# <ENV_PREFIX>_SESSIONS / GAME_SESSIONS (game.toml names the prefix).
def env_setting(name):
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    try:
        import game_config
        return game_config.env(name, None, ROOT)
    except Exception:
        return os.environ.get("GAME_" + name) or None


def sessions_dir(override=None):
    for cand in [override, env_setting("SESSIONS")]:
        if cand and os.path.isdir(cand):
            return cand
    return None


def find_session(sdir, session_id=None):
    """Pick the running session whose cwd is this repo; else the newest session for this repo."""
    if session_id:
        d = os.path.join(sdir, session_id)
        return d if os.path.isdir(d) else None
    best = None
    for d in glob.glob(os.path.join(sdir, "*")):
        meta = os.path.join(d, os.path.basename(d) + ".json")
        msgs = os.path.join(d, os.path.basename(d) + ".messages.json")
        if not (os.path.isfile(meta) and os.path.isfile(msgs)):
            continue
        try:
            m = json.load(open(meta, encoding="utf-8"))
        except Exception:
            continue
        cwd = (m.get("cwd") or m.get("workspace_root") or "")
        if cwd and os.path.normcase(os.path.abspath(cwd)) != os.path.normcase(ROOT):
            # different repo (compare by folder name too, for self-tests / mapped drives)
            if re.split(r"[\\/]", cwd.rstrip("\\/"))[-1].lower() != os.path.basename(ROOT).lower():
                continue
        running = 1 if m.get("status") == "running" else 0
        key = (running, os.path.getmtime(msgs))
        if best is None or key > best[0]:
            best = (key, d)
    return best[1] if best else None


def load_session(d):
    base = os.path.basename(d)
    meta = json.load(open(os.path.join(d, base + ".json"), encoding="utf-8"))
    raw = json.load(open(os.path.join(d, base + ".messages.json"), encoding="utf-8"))
    msgs = raw.get("messages", raw) if isinstance(raw, dict) else raw
    return meta, msgs


def iter_calls(msgs):
    """Yield dicts: idx, ts, name, input, result(str), is_error(bool), input_tokens."""
    pending = {}
    order = []
    for i, m in enumerate(msgs):
        content = m.get("content")
        if not isinstance(content, list):
            continue
        if m.get("role") == "assistant":
            tok = (m.get("metrics") or {}).get("inputTokens")
            for x in content:
                if isinstance(x, dict) and x.get("type") == "tool_use":
                    c = {"idx": i, "ts": m.get("ts"), "name": x.get("name", "?"),
                         "input": x.get("input") or {}, "result": "", "is_error": False,
                         "input_tokens": tok, "id": x.get("id")}
                    pending[x.get("id")] = c
                    order.append(c)
        else:
            for x in content:
                if isinstance(x, dict) and x.get("type") == "tool_result":
                    c = pending.get(x.get("tool_use_id"))
                    if c is None:
                        continue
                    body = x.get("content")
                    s = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                    c["result"] = s[:6000]
                    c["is_error"] = bool(x.get("is_error")) or result_is_error(s)
    return order


_ERR_PATTERNS = [
    r'"success":\s*false', r'"isError":\s*true', r"\\\"isError\\\":\s*true",
    r"text not found", r"No replacement performed", r"is not recognized as",
    r"CommandNotFoundException", r"Traceback \(most recent call last\)",
    r"not connected", r"timed out", r"ECONNREFUSED",
]
_ERR_RE = re.compile("|".join(_ERR_PATTERNS), re.I)


def result_is_error(s):
    return bool(_ERR_RE.search(s[:3000]))


UNOBSERVED_RE = re.compile(r"could not be (observed|captured)", re.I)


def call_key(c):
    return c["name"] + " " + json.dumps(c["input"], sort_keys=True, ensure_ascii=False)


def short_call(c, n=110):
    inp = c["input"]
    if c["name"] == "run_commands":
        s = " ; ".join(inp.get("commands") or [])
    elif c["name"] == "read_files":
        s = ", ".join("%s%s" % (rel(f.get("path", "?")),
                                 (":%s-%s" % (f.get("start_line", ""), f.get("end_line", "")))
                                 if ("start_line" in f or "end_line" in f) else "")
                      for f in inp.get("files") or [])
    elif c["name"] == "editor":
        s = rel(inp.get("path", "?"))
    else:
        s = json.dumps(inp, ensure_ascii=False)
    s = s.replace("\n", " ")
    return (c["name"] + ": " + s)[:n]
