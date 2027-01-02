"""Which files of a project decide what its checks do, and what a sprint changed in them.

The commands are in the project's settings, but a command like `npm test` or `make check` reads what
it runs from the repository. Such a file is one of the judges: a sprint may change it only when its
entry in the task file said so before it started (`changes_checks`), and the review is then told
what changed.

- **Whole files**: the names in `[software] locked_files`, and every program or settings file that a
  check's command names.
- **Parts of a file**: package.json, pyproject.toml, composer.json and Cargo.toml hold other things
  too. Only what is neither a description of the project nor an ordinary dependency counts.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib

from .packages import ordinary, read_json, unusual_lines

PLAN_KEY = "changes_checks"                 # a task entry's list of the judges it may change

_ABOUT_JS = {"name", "version", "description", "keywords", "homepage", "bugs", "license", "author",
             "contributors", "funding", "files", "repository", "private", "main", "module", "types",
             "typings", "exports", "browser", "sideEffects", "type", "engines"}
_ABOUT_PY = {f"project.{k}" for k in (
    "name", "version", "description", "readme", "requires-python", "license", "license-files",
    "authors", "maintainers", "keywords", "classifiers", "urls")}
_ABOUT_RS = {f"package.{k}" for k in (
    "name", "version", "description", "authors", "edition", "license", "license-file", "readme",
    "homepage", "repository", "documentation", "keywords", "categories", "rust-version")}
# file name: (what only describes the project, where its dependencies are)
PARTS = {
    "package.json": (_ABOUT_JS, {"dependencies", "devDependencies", "peerDependencies",
                                 "optionalDependencies", "peerDependenciesMeta"}),
    "composer.json": ({"name", "description", "version", "type", "keywords", "homepage", "license",
                       "authors", "support", "funding"}, {"require", "require-dev"}),
    "pyproject.toml": (_ABOUT_PY, {"project.dependencies", "project.optional-dependencies",
                                   "dependency-groups"}),
    "pipfile": ({"requires"}, {"packages", "dev-packages"}),
    "cargo.toml": (_ABOUT_RS, {"dependencies", "dev-dependencies", "build-dependencies"}),
}


def plain(path: str) -> str:
    """A path as Windows reads it: case does not count, nor a dot or a space at the end of a name."""
    return "/".join(p if p in (".", "..") else p.rstrip(". ")
                    for p in path.replace("\\", "/").casefold().split("/"))


def is_one(path: str, patterns: list) -> bool:
    """Whether `path` is one of `patterns`: a folder (ends with /), a path with wildcards, or a name
    without a folder = that file in any folder."""
    p = plain(path)
    for raw in patterns:
        q = str(raw).replace("\\", "/").casefold()
        while q.startswith("./"):
            q = q[2:]
        if q.endswith("/"):
            if p.startswith(q):
                return True
        elif fnmatch.fnmatchcase(p if "/" in q else p.rsplit("/", 1)[-1], q):
            return True
    return False


# ------------------------------------------------------------------ files a command names

_STARTS = {"python", "python3", "py", "{python}", "node", "nodejs", "deno", "bun", "tsx", "ts-node", "ruby",
           "perl", "php", "sh", "bash", "dash", "zsh", "pwsh", "powershell", "cmd", "lua", "luajit", "run", "source"}
_LOADED = {"-r", "--require", "--import", "--loader", "--experimental-loader"}   # node: a program too
_CODE = re.compile(r"\.(py|pyw|js|cjs|mjs|jsx|ts|cts|mts|tsx|vue|svelte|rb|pl|php|lua|go|rs|c|h|cc|cpp|hpp|cs|java|kt|"
                   r"scala|swift|css|scss|less|html?|md|txt|sql)\Z", re.I)


def _path(word: str) -> str:
    """A word of a command as a plain path in the project, or ""."""
    w = plain(re.sub(r"^\{workspace\}[\\/]", "", word))
    while w.startswith("./"):
        w = w[2:]
    return "" if not w or w.startswith(("-", "/", "{")) or ".." in w.split("/") else w


def _read_command(words: list) -> tuple:
    """(files it runs or takes its settings from, files it only reads) of one command. A program is
    the first word, and the script after an interpreter. Source code and texts that are only named
    are what the command works on; anything else that is named can hold its settings."""
    runs, reads, script = set(), set(), False
    for i, w in enumerate(words):
        before = words[i - 1] if i else ""
        base = re.sub(r"\.(exe|cmd|bat)\Z", "", plain(w).rsplit("/", 1)[-1])
        if before == "-m" and re.fullmatch(r"[\w.]+", w):
            rel = plain(w.replace(".", "/"))
            runs |= {f"{r}{rel}{end}" for r in ("", "src/") for end in (".py", "/__main__.py")}
            script = False
            continue
        if base in _STARTS or re.fullmatch(r"python[\d.]+", base):
            script = True
        opt, eq, value = w.partition("=")
        p = _path(value if eq and (w.startswith("-") or value) else w)
        if not p:
            continue
        if i == 0 or before in _LOADED or eq and opt in _LOADED:
            runs.add(p)
        elif _CODE.search(p):
            (runs if script or re.search(r"(^|/)[^/]*(config|conf)[^/]*\Z|rc\.\w+\Z", p) else reads).add(p)
            script = False
        else:
            (reads if p.startswith("src/") else runs).add(p)
            if base not in _STARTS and not before.startswith("-"):
                script = False                          # `npm run lint x.js`: lint is what runs
    return runs, reads - runs


def _scripts(text: str) -> dict:
    try:
        s = json.loads(text.lstrip("\ufeff")).get("scripts")
        return {str(k): str(v) for k, v in s.items()} if isinstance(s, dict) else {}
    except (ValueError, AttributeError):
        return {}


def named_files(commands: list, package_jsons: list) -> tuple:
    """(files the commands run or take settings from, files they only read), and the same of the
    package.json scripts they start. `package_jsons`: that file's texts, before and after the sprint."""
    todo = [[str(w) for w in c] for c in commands if c]
    runs, reads, seen = set(), set(), set()
    scripts = [_scripts(t) for t in package_jsons]
    while todo:
        words = todo.pop()
        a, b = _read_command(words)
        runs |= a
        reads |= b
        for w in {*words, *(["test"] if {"t", "tst"} & set(words) else [])}:
            for n, table in enumerate(scripts):
                for k in (w, f"pre{w}", f"post{w}"):
                    if k in table and (n, k) not in seen:
                        seen.add((n, k))
                        todo += [[x for x in re.split(r"[\s'\"`()]+", part) if x]
                                 for part in re.split(r"[;&|<>\n]+", table[k])]
        todo = [x for x in todo if x]
    return runs, reads - runs


# ------------------------------------------------------------------ parts of a file

def deciding(name: str, text: str, by_name: bool = False) -> dict:
    """{key: value as text} of what in this file can decide how a check runs. ValueError when the
    file cannot be read as what it should be. `by_name`: the project installs itself, so that its own
    name can take the place of a tool's."""
    about, deps = PARTS[name]
    doc = tomllib.loads(text) if not name.endswith(".json") else \
        read_json(text)
    if not isinstance(doc, dict):
        raise ValueError("not a table")
    out: dict = {}

    def add(key: str, v) -> None:
        if key in about and not (by_name and key.rsplit(".", 1)[-1] == "name"):
            return
        if key in deps:
            rows = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else [("", v)]
            for k, x in rows:
                for one in (x if isinstance(x, list) else [x]):
                    if not ordinary(one, pip=name == "pyproject.toml"):
                        out[f"{key}.{k}" if isinstance(v, dict) else key] = json.dumps(x, default=str)
        elif isinstance(v, dict) and "." not in key:
            for k, x in v.items():
                add(f"{key}.{k}", x)
        else:
            out[key] = json.dumps(v, sort_keys=True, default=str)
    for k, v in doc.items():
        add(str(k), v)
    return out


def list_changes(path: str, was: str, now: str) -> list:
    """The same for a list of packages for pip."""
    a, b = unusual_lines(path, was), unusual_lines(path, now)
    return [f"{x[:200]} (new)" for x in b if x not in a] + [f"{x[:200]} (taken out)" for x in a if x not in b]


def part_changes(name: str, was: str, now: str, by_name: bool = False) -> list:
    """What changed in the part that decides, one line each; [] = only other things changed."""
    try:
        a, b = deciding(name, was, by_name), deciding(name, now, by_name)
    except (ValueError, RecursionError) as e:
        return [f"it cannot be read ({e})"[:200]]
    none = "(not there)"
    return [f"{k}: {a.get(k, none)[:200]} -> {b.get(k, none)[:200]}"
            for k in sorted({*a, *b}) if a.get(k) != b.get(k)]
