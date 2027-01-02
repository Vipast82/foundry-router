"""Do the fast tests notice a wrong line? The Luau half of foundry_coordinator/broken_lines.py.

`try_lines` copies what the Lune suite reads at one commit into a scratch folder, runs the suite there
once (it must pass), then breaks one changed line after the other and runs it again. The runner's
result cache knows which files each spec read, so only the specs that read the broken file run. The
game's folder is only read."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time

from ... import procjob
from . import lune_cache

SOURCES = re.compile(r"^src/.+\.luau?$")
MAX_BYTES = 800 * 1024 * 1024                    # the scratch copy
ONE_S = 3600                                     # one run with a broken line, at most
SKIP = re.compile(r"^\s*(?:export\s+)?type\s|^\s*(?:print|warn|debug\.\w+)\(")
# (what is looked for in the code, what takes its place), the likeliest real mistakes first
SWAPS = ((" == ", " ~= "), (" ~= ", " == "), (" < ", " >= "), (" > ", " <= "), (" <= ", " > "),
         (" >= ", " < "), (" and ", " or "), (" or ", " and "), (" + ", " - "), (" - ", " + "),
         (" * ", " / "))
WORDS = ((re.compile(r"\btrue\b"), "false"), (re.compile(r"\bfalse\b"), "true"), (re.compile(r"\bnot "), ""))
NUMBER = re.compile(r"(?<![\w.])\d+(?![\w.])")


def code_only(text: str) -> str:
    """The text with every comment and string blanked, each character in its place."""
    out, i, n = list(text), 0, len(text)

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = "\0"
    while i < n:
        c = text[i]
        note = text.startswith("--", i)
        m = re.compile(r"\[(=*)\[").match(text, i + 2 if note else i)
        if m:
            end = text.find("]" + m[1] + "]", m.end())
            j = n if end < 0 else end + len(m[1]) + 2
        elif note:
            j = text.find("\n", i)
            j = n if j < 0 else j
        elif c in "\"'`":
            j = i + 1
            while j < n and text[j] != c and (text[j] != "\n" or c == "`"):
                j += 2 if text[j] == "\\" else 1
            j += 1
        else:
            i += 1
            continue
        blank(i, j)
        i = j
    return "".join(out)


def broken(text: str, numbers) -> list:
    """[(line number, the line, the line broken)]: one break for each of these lines that has one."""
    lines, code, out = text.split("\n"), code_only(text).split("\n"), []
    for no in sorted(set(numbers)):
        if not 1 <= no <= len(lines) or SKIP.match(lines[no - 1]):
            continue
        line, bare = lines[no - 1], code[no - 1]
        for a, b in SWAPS:
            k = bare.find(a)
            if k >= 0:
                out.append((no, line, line[:k] + b + line[k + len(a):]))
                break
        else:
            for rx, b in WORDS:
                m = rx.search(bare)
                if m:
                    out.append((no, line, line[:m.start()] + b + line[m.end():]))
                    break
            else:
                m = NUMBER.search(bare)
                if m:
                    out.append((no, line, line[:m.start()] + str(int(m[0]) + 1) + line[m.end():]))
    return out


def changed_lines(ws: str, base: str, head: str, path: str) -> list:
    """The numbers of the lines base..head added or changed, in the file as it is at head."""
    r = lune_cache._git(ws, "diff", "-U0", "--no-color", "--no-ext-diff", f"{base}..{head}", "--", path)
    out: list = []
    for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", r.stdout if r.returncode == 0 else "", re.M):
        out += range(int(m[1]), int(m[1]) + (1 if m[2] is None else int(m[2])))
    return out


def copy_inputs(ws: str, rev: str, dst: str, keep=None) -> None:
    """What the suite reads at `rev`, into dst: tracked files from git, packages from the folder.
    `keep`: only the paths it says yes to (fixed_tasks.py leaves the documents out)."""
    paths = {p: v for p, v in lune_cache.inputs(ws, rev).items() if keep is None or keep(p)}
    tracked = [p for p, v in paths.items() if not v.startswith(("disk:", "-"))]
    tracked += [p for p in ("game.toml", ".gitattributes") if p not in tracked and
                lune_cache._git(ws, "cat-file", "-e", f"{rev}:{p}").returncode == 0]
    r = lune_cache._git(ws, "ls-tree", "-r", "-l", rev, "--", *tracked)
    size = sum(int(x) for x in re.findall(r"^\S+ blob \S+\s+(\d+)\t", r.stdout, re.M))
    if r.returncode != 0 or size > MAX_BYTES:
        raise RuntimeError(f"the suite reads {size // 1048576} MB of files, too much for a copy" if size
                           else "git ls-tree failed")
    if not hasattr(tarfile, "data_filter"):      # Python 3.11.0 to 3.11.3
        raise RuntimeError("this Python cannot unpack safely: 3.11.4 or newer is needed")
    os.makedirs(dst, exist_ok=True)
    tar = dst + ".tar"
    try:
        with open(tar, "wb") as f:
            procjob.run(["git", "-c", "core.autocrlf=false", "-C", ws, "archive", "--format=tar", rev, "--",
                         *tracked], stdout=f, stderr=subprocess.DEVNULL, check=True, timeout=600)
        with tarfile.open(tar) as t:
            t.extractall(dst, filter="data")
    finally:
        if os.path.exists(tar):
            os.remove(tar)
    for p, v in paths.items():
        src, to = os.path.join(ws, p), os.path.join(dst, p)
        if v.startswith("disk:") and not os.path.exists(to):
            os.makedirs(os.path.dirname(to) or dst, exist_ok=True)
            # a link stays a link: what it points to was not counted
            shutil.copytree(src, to, symlinks=True) if os.path.isdir(src) else shutil.copyfile(src, to)


def reads(cache: str, at: str) -> set:
    """The files any spec of the copy `at` read in the runs so far (the runner's own record)."""
    out: set = set()
    for p in glob.glob(os.path.join(cache, "specs", "*.json")):
        spec = os.path.basename(p)[:-5]
        if not any(os.path.isfile(os.path.join(at, "tests", "lune", "specs", x)) for x in (spec, spec.replace("__", "/"))):
            continue                             # a spec that is gone
        try:
            with open(p, encoding="utf-8") as f:
                out |= {k[2:] for k in (json.load(f).get("deps") or {}) if k.startswith("f:")}
        except (OSError, ValueError, AttributeError):
            continue
    return out


def _suite(lune: str, at: str, env: dict, timeout: float) -> str:
    """"pass", "fail", "hang" (it never ended) or "?" (it said nothing that can be read)."""
    try:
        r = procjob.run([lune, "run", "tests/lune/run.luau", "--", "--quiet", "--bail"], cwd=at, env=env,
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return "hang"
    last = re.findall(r"^LUNE \d+/\d+ (PASS|FAIL)", r.stdout or "", re.M)
    if not last:
        return "?"
    return "pass" if last[-1] == "PASS" and r.returncode == 0 else "fail"


def try_lines(adapter, base: str, head: str, files: list, count: int) -> dict:
    """{rows: [{path, line, was, now, outcome}], why}. outcome: noticed, missed, hang (it did not end in
    time: not counted), or unread (no fast
    test reads the file at all: line 0). why: the reason when nothing could be tried."""
    ws = adapter.p.workspace
    todo = {}
    for path in files:
        if SOURCES.match(path):
            r = lune_cache._git(ws, "show", f"{head}:{path}")
            got = broken(r.stdout, changed_lines(ws, base, head, path)) if r.returncode == 0 else []
            if got:
                todo[path] = got
    if not todo:
        return {"rows": [], "why": "it changed no line of code that can be broken"}
    lune = adapter.cfg.get("lune") or shutil.which("lune")
    if not lune:
        return {"rows": [], "why": "lune is not on PATH"}
    top = os.path.join(adapter.state_dir, "broken-lines")
    cache = os.path.join(adapter.state_dir, "cache", "lune", "broken-" + re.sub(r"[^\w.-]", "_", adapter.p.id))
    shutil.rmtree(top, ignore_errors=True)
    try:
        at = os.path.join(top, "g")
        copy_inputs(ws, head, at)
        env = dict(os.environ)
        for name, v in (("LUNE_CACHE_DIR", cache), ("LUNE_WORKERS", "2"), ("LUNE_FULL", ""), ("LUNE_LOG", "")):
            env.update({k: v for k in adapter._env_names(name)})
        t0 = time.monotonic()
        first = _suite(lune, at, env, max(900, adapter._lune_timeout()))
        # the first run may read most answers from the specs' cache; a broken line runs them for real
        most = min(ONE_S, max(900, 120 + 3 * (time.monotonic() - t0)))
        if first != "pass":
            return {"rows": [], "why": "the suite does not pass in the copy, before anything is broken"
                    if first == "fail" else "the suite did not finish in the copy"}
        known = reads(cache, at)
        rows = [{"path": p, "line": 0, "was": "", "now": "", "outcome": "unread"} for p in todo if p not in known]
        lines = [(p, *x) for p, got in todo.items() if p in known for x in got]
        # the same sprint always gives the same lines, spread over what it changed
        # (another number last: a test need not know every constant)
        lines.sort(key=lambda x: (NUMBER.sub("", x[2]) == NUMBER.sub("", x[3]),
                                  hashlib.sha256(f"{head}:{x[0]}:{x[1]}".encode()).hexdigest()))
        for path, no, was, now in lines[:count]:
            full = os.path.join(at, path)
            with open(full, "rb") as f:
                whole = f.read()
            text = whole.decode("utf-8").split("\n")
            text[no - 1] = now
            with open(full, "wb") as f:
                f.write("\n".join(text).encode("utf-8"))
            try:
                got = _suite(lune, at, env, most)
                if got == "fail" and _suite(lune, at, env, most) != "fail":
                    got = "?"                    # a spec that fails now and then
            finally:
                with open(full, "wb") as f:
                    f.write(whole)
            if got != "?":
                rows.append({"path": path, "line": no, "was": was.strip()[:200], "now": now.strip()[:200],
                             "outcome": {"pass": "missed", "fail": "noticed"}.get(got, got)})
        return {"rows": rows, "why": "" if rows else "no run gave a result that counts"}
    except (OSError, subprocess.SubprocessError, RuntimeError, tarfile.TarError, UnicodeDecodeError) as e:
        return {"rows": [], "why": f"{type(e).__name__}: {e}"[:300]}
    finally:
        for _ in range(3):
            shutil.rmtree(top, ignore_errors=True)
            if not os.path.exists(top):
                break
            time.sleep(1)
