"""What gets installed for a project's checks, and where it comes from.

Package lists and lock files are ordinary work: a sprint may add a package or raise a version, and
the review is told. A package that does not come from the usual index, but from a folder, an archive
or an address, can put any program in the place of a test runner. That needs a word in the sprint's
entry (`changes_checks`), however it is written. So the question is asked the other way round: a line
is ordinary only when it is a name and a version and nothing else.
"""

from __future__ import annotations

import json
import os
import re
from typing import Callable, Optional
from urllib.parse import unquote, urlsplit

ARCHIVE = re.compile(r"\.(tgz|tar|tar\.\w+|whl|zip|egg|gem|crate|jar|nupkg|phar|conda)$", re.I)
LISTS = re.compile(r"(.*[._-])?(requirements|constraints)([._-].*)?\.(txt|in)\Z", re.I)
MANIFESTS = {"package.json", "pyproject.toml", "setup.py", "setup.cfg", "cargo.toml", "composer.json", "go.mod",
             "pipfile", "gemfile"}
NPM_LOCKS = {"package-lock.json", "npm-shrinkwrap.json"}
LOCKS = {"yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "poetry.lock", "uv.lock", "pdm.lock",
         "pipfile.lock", "pylock.toml", "cargo.lock", "composer.lock", "gemfile", "gemfile.lock",
         "go.mod", "go.sum", "deno.lock", "packages.lock.json", "gradle.lockfile"}
# the usual indexes; any other address is one of its own, unless the lock file already used it
INDEXES = {"registry.npmjs.org", "registry.yarnpkg.com", "pypi.org", "files.pythonhosted.org", "crates.io",
           "index.crates.io", "static.crates.io", "rubygems.org", "index.rubygems.org", "repo.packagist.org",
           "packagist.org", "jsr.io", "npm.jsr.io", "repo.maven.apache.org", "api.nuget.org"}

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_ONE = r"(?:===|~=|==|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
_PIP = re.compile(rf"({_NAME})\s*(?:\[[\w\s,.-]*\])?\s*(?:\(\s*{_ONE}(?:\s*,\s*{_ONE})*\s*\)|"
                  rf"{_ONE}(?:\s*,\s*{_ONE})*\s*,?)?\s*(?:;.*)?\Z")
_INCLUDE = re.compile(r"(?:-r|-c|--requirement|--constraint)[\s=]*(\S.*)\Z")
_SEMVER = re.compile(r"[\w.+*^~<>=!|,\s-]*(?:@(?:dev|alpha|beta|RC|stable))?\Z")
_SAFE_KEYS = {"version", "features", "optional", "default-features", "default_features", "include-group",
              "workspace", "extras", "markers"}


def pip_ordinary(line: str) -> bool:
    """A name with extras, versions and a condition: nothing that pip reads as a path or an address."""
    m = _PIP.match(line.strip())
    return bool(m) and not ARCHIVE.search(m.group(1)) and not ARCHIVE.search(line.split(";")[0].strip())


def ordinary(v, pip: bool = False) -> bool:
    """A dependency that comes from the index by its own name."""
    if isinstance(v, bool):
        return True
    if isinstance(v, dict):
        return set(v) <= _SAFE_KEYS and all(ordinary(x) for k, x in v.items() if k == "version")
    if not isinstance(v, str):
        return False
    return pip_ordinary(v) if pip else \
        bool(_SEMVER.match(v)) and not v.strip().startswith(".") and not ARCHIVE.search(v.strip())


# ------------------------------------------------------------------ lists for pip

def _pip_lines(text: str) -> list:
    """The lines as pip reads them: continued ones joined, without remarks and hashes."""
    out, held = [], ""
    for raw in text.splitlines():
        if re.match(r"\s*#", raw):
            raw = ""
        if raw.endswith("\\"):
            held += raw[:-1] + " "
            continue
        line = re.sub(r"(^|\s+)#.*$", "", held + raw)
        held = ""
        line = re.sub(r"\s--hash[=\s]\s*[A-Za-z0-9]+:[A-Za-z0-9]+", "", " " + line).strip()
        if line:
            out.append(line)
    return out + ([held.strip()] if held.strip() else [])


def included(path: str, text: str) -> list:
    """The project's files that a list reads, as paths from the top of the project."""
    out = []
    for line in _pip_lines(text):
        m = _INCLUDE.match(line)
        if m and "://" not in m.group(1):
            f = m.group(1).strip("'\" ").replace("\\", "/")
            out.append(os.path.normpath(os.path.join(os.path.dirname(path), f)).replace("\\", "/"))
    return out


def _norm(path: str) -> str:
    return os.path.normpath(str(path).replace("\\", "/")).replace("\\", "/")


def _inside(path: str) -> bool:
    return path != "." and not path.startswith(("../", "/")) and path != ".." and ":" not in path


def _follow(read: Callable[[str], Optional[str]], todo: list, always: set) -> list:
    out: list = []
    while todo:
        if len(out) > 500:
            raise ValueError("more than 500 files include each other")
        f = _norm(todo.pop())
        if f in out or not _inside(f):
            continue
        text = read(f)
        if text is None and f not in always:
            continue
        out.append(f)
        todo += included(f, text or "")
    return sorted(out)


def _lists_in(command: list) -> list:
    """The files a command gives to pip as lists: -r x, -rx, --requirement=x."""
    out = []
    for i, w in enumerate(command):
        m = _INCLUDE.match(str(w))
        if m:
            out.append(m.group(1))
        elif str(w) in ("-r", "-c", "--requirement", "--constraint") and i + 1 < len(command):
            out.append(str(command[i + 1]))
    return out


def setup_inputs(read: Callable[[str], Optional[str]], command: list, files: list) -> list:
    """Every file of the project that the setup reads: those the settings name, those the command
    names, and what a list includes. `read(path)`: its text, or None when it is not there."""
    return _follow(read, [*files, *(str(w) for w in command), *_lists_in(command)], {_norm(f) for f in files})


def pip_lists(read: Callable[[str], Optional[str]], commands: list, files: list) -> list:
    """The files that pip reads as lists of packages."""
    return _follow(read, [*(f for f in files if str(f).lower().endswith((".txt", ".in"))),
                          *(f for c in commands for f in _lists_in(c))], set())


def installs_itself(commands: list, lines: list) -> bool:
    """Whether the setup installs the project itself, under the name its own file gives it."""
    here = re.compile(r"(?:-e|--editable)?[\s=]*(?:\.{1,2}(?:[\\/]|\[|\Z)|file:)")
    return any(here.match(str(w)) for c in commands for w in c[1:]) or any(here.match(x) for x in lines) or any(
        re.sub(r"\.exe\Z", "", os.path.basename(str(w)).lower()) in ("uv", "poetry", "pdm", "hatch", "tox", "nox", "pipenv")
        for c in commands for w in c)


def unusual_lines(path: str, text: str) -> list:
    """What in a list does not come from the index: paths, addresses, options that change where
    packages come from. A file it includes is looked at by itself."""
    out = []
    for line in _pip_lines(text):
        m = _INCLUDE.match(line)
        if m:
            f = included(path, line)
            if f and _inside(f[0]):
                continue
        elif pip_ordinary(line):
            continue
        out.append(line)
    return out


# ------------------------------------------------------------------ lock files

def _host(url) -> str:
    try:
        return (urlsplit(str(url)).hostname or "").lower()
    except ValueError:
        return "?"


def _hosts(text: str) -> set:
    return {_host(u) for u in re.findall(r"https?://[^\s\"'<>)},]+", text)}


def _no_twins(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a name is there twice")       # programs differ in which one they take
    return out


def read_json(text: str):
    return json.loads(text.lstrip("\ufeff") or "{}", object_pairs_hook=_no_twins)


def said_alias(name: str, real: str) -> bool:
    """One package under the name of another is ordinary when the name says so itself: the packages of
    the index do that among themselves (string-width-cjs is string-width, @jest/react-is-18 is react-is)."""
    return name == real or name.rsplit("/", 1)[-1].lower().startswith(real.rsplit("/", 1)[-1].lower() + "-")


def _address_ok(url, real: str, used: set) -> bool:
    """An address in an index (or in a registry the file already used) that is the package's own."""
    url = str(url)
    if not re.fullmatch(r"https://[!-~]+", url) or "\\" in url or _STEPS.search(url):
        return False                                   # `..` leads to another package's address
    path = unquote(urlsplit(url).path).lower()
    if _host(url) in INDEXES:
        return bool(re.fullmatch(re.escape(f"/{real}/-/".lower()) + r"[^/]+", path))
    return _host(url) in used and f"/{real}/".lower() in path


_STEPS = re.compile(r"(?:/|%2f)(?:\.|%2e){1,2}(?:/|%2f|[?#]|\Z)", re.I)
OLD_FORM = " (old form)"


def _npm_rows(text: str) -> dict:
    """{place in node_modules: entry} of a package-lock.json. A file can hold the packages twice, in
    the new and in the old form, and npm versions differ in which one they read: both count."""
    doc = read_json(text)
    if not isinstance(doc, dict):
        raise ValueError("not a table")
    out = {k: v for k, v in (doc.get("packages") or {}).items() if k}

    def old(rows, at: str) -> None:
        for k, v in rows.items():
            out[f"{at}node_modules/{k}{OLD_FORM}"] = v
            if isinstance(v, dict) and isinstance(v.get("dependencies"), dict):
                old(v["dependencies"], f"{at}node_modules/{k}/")
    old(doc.get("dependencies") or {}, "")
    return out


def _npm_unusual(place: str, v, used: set) -> bool:
    if not isinstance(v, dict):
        return True
    if "node_modules/" not in place:
        return False                                   # a package of this project: a link entry leads to it
    real = _npm_real(place, v)
    version = re.sub(r"\Anpm:.+@", "", str(v.get("version", "")))
    if v.get("link") or not said_alias(_npm_name(place), real) or not ordinary(version):
        return True
    url = v.get("resolved")
    return not (url is None or url is False) and not _address_ok(url, real, used)      # none: by its name


def _npm_name(place: str) -> str:
    return place.removesuffix(OLD_FORM).rsplit("node_modules/", 1)[-1]


def _npm_real(place: str, v: dict) -> str:
    """The package that is there, when it is not the one the folder is called after."""
    old = re.match(r"npm:(.+)@", str(v.get("version", "")))
    return str(v.get("name") or (old.group(1) if old else _npm_name(place)))


def _composer_rows(text: str) -> dict:
    doc = read_json(text)
    if not isinstance(doc, dict):
        raise ValueError("not a table")
    return {str(v["name"]): v for k in ("packages", "packages-dev") for v in doc.get(k) or []}


_COMPOSER = {"github.com", "api.github.com", "codeload.github.com", "gitlab.com", "bitbucket.org", "api.bitbucket.org"}


def _composer_from(v: dict) -> list:
    return [str((v.get(k) or {}).get(x)) for k in ("source", "dist") for x in ("type", "url") if v.get(k)]


def _composer_unusual(_name: str, v, used: set) -> bool:
    got = _composer_from(v)
    return not got or not all(x in ("git", "zip", "tar") for x in got[::2]) or not all(
        x.startswith("https://") and not _STEPS.search(x) and _host(x) in _COMPOSER | used for x in got[1::2])


# a line of another lock file (or a Gemfile, a go.mod) that names a folder, a file or an address. The
# file formats differ, so this looks for the words all of them use; "https://" is judged by its host.
_KEY = r"(?:path|directory|git|github|url|editable|virtual|tarball|registry|remote)"
_PLACE = re.compile(
    r"\b(?:file|link|portal|exec|git|github|gitlab|bitbucket|gist|ssh|http):[^\s\"']"
    r"|\bpatch:(?!.*builtin<)[^\s\"']|\bgit\+|\bgit@|\bworkspace:(?![*^~]|\.[\"',\s]|\.$)[^\s\"']"
    r"|^(?:GIT|PATH|SVN|PLUGIN SOURCE)$|^replace\b"
    rf"|\b{_KEY}\b[\"']?\s*(?:=>?|:)\s*[\"']?(?!\.[\"'\s]|\.$|https://|\d+\.\d|[\"'])[^\s{{\[]"
    r"|\btype[\"']?\s*[=:]\s*[\"']?(?:file|directory|git|url|path|artifact|vcs|project)\b"
    r"|(?:^|[\"'@ ])(?:\.{1,2}|~)[\\/]|(?:^|[\"'@ ])[A-Za-z]:[\\/]", re.I)
_NPM = r"@?[A-Za-z0-9_][\w./-]*"
_ALIAS = re.compile(r"\bnpm:@?[A-Za-z][\w./-]*@", re.I)
_PAIR = re.compile(rf"({_NPM})[\"']?(?:@|:?\s+)[\"']?npm:(@?[A-Za-z][\w./-]*)@", re.I)        # a@npm:b@1, "a": "npm:b@1"
_PNPM_PAIR = re.compile(rf"['\"]?({_NPM})['\"]?: ['\"]?/?(@?[A-Za-z][\w./-]*)@\d")             # a: b@1.0.0
_BUN_PAIR = re.compile(rf"\"({_NPM})\": \[\"(@?[\w./-]+)@(.*)")                               # "x/a": ["b@1.0.0", "address"
_TALK = re.compile(r"[\"']?(?:description|deprecated|summary|homepage|#)", re.I)
_CRATES = "registry+https://github.com/rust-lang/crates.io-index"
_GEM = re.compile(r"(?:gem\s*\(?\s*(['\"])[\w.-]+\1(?:\s*,\s*(['\"])[\w.\s~<>=!-]+\2)*\s*\)?|group\s+[:\w\s,]+\s+do|end|"
                  r"ruby\s+(['\"])[\w.\s~<>=!-]+\3|source\s+(['\"])https://rubygems\.org/?\4)(?:\s+#.*)?\Z")


def lock_changes(name: str, was: str, now: str) -> list:
    """What a changed lock file (or one of the other files in LOCKS) newly takes from somewhere else
    than the index, one line each. A registry of its own counts as usual once the file used it."""
    if name == "bun.lockb" or "\0" in now:
        return ["it cannot be read as text"]
    rows, odd = {"composer.lock": (_composer_rows, _composer_unusual)}.get(
        name, (_npm_rows, _npm_unusual) if name in NPM_LOCKS else (None, None))
    if rows:
        try:
            new = rows(now)
            try:
                old = rows(was)
            except (ValueError, AttributeError, TypeError, KeyError, RecursionError):
                old = {}
            used = {_host(v["resolved"]) for v in old.values() if isinstance(v, dict) and v.get("resolved")} \
                if name in NPM_LOCKS else {_host(x) for v in old.values() for x in _composer_from(v)[1::2]}
            return [f"{k}: {_short(v)}" for k, v in new.items() if v != old.get(k) and odd(k, v, used - {"", "?"})]
        except (ValueError, AttributeError, TypeError, KeyError, RecursionError) as e:
            return [f"it cannot be read ({e})"[:200]]
    if name == "yarn.lock" or name == "pnpm-lock.yaml":
        was, now = _with_names(was), _with_names(now)
    lines = {" ".join(y.split()) for x in was.splitlines() for y in (x, x.partition(_OF)[0])}
    usual = INDEXES | {"deno.land"} | _hosts("\n".join(x for x in lines if not _TALK.match(x)))
    out = []
    for raw in now.splitlines():
        raw, _, real = raw.partition(_OF)
        line = " ".join(raw.split())
        if real:
            # the address of a package, and the names it is for
            url = re.search(r"(?:resolved|tarball:)\s+[\"']?([^\s\"',}]+)", line)
            if " ".join((raw + _OF + real).split()) not in lines and url and not all(
                    _address_ok(url.group(1), x, usual) for x in real.split(" ")):
                out.append(f"{real}: {line}"[:300])
                continue
        if not line or line in lines or _TALK.match(line):
            continue
        if name == "gemfile":
            odd_line = not _GEM.match(line)
        elif name == "go.sum":
            odd_line = False
        else:
            rest = line.replace(_CRATES, "")
            odd_line = bool(_PLACE.search(rest) or _hosts(rest) - usual or name == "go.mod" and "=>" in line
                            or _STEPS.search(rest) and "https://" in rest or _other_name(name, rest, usual))
        if odd_line:
            out.append(line[:300])
    return out


_OF = "\0of "


def _with_names(text: str) -> str:
    """yarn.lock and pnpm-lock.yaml, each address with the names of its block behind it."""
    out, names = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if line.endswith(":") and not raw.startswith("    "):
            # left@^1.0.0, "a@npm:left@^1": / '@x/left@1.0.0(y@2)': / /left@1.0.0: / /left/1.0.0:
            names = re.findall(r"\A'?/((?:@[\w.-]+/)?[\w.-]+)/\d", line)
            for spec in re.split(r",\s*", line[:-1].replace('"', "").replace("'", "")):
                m = re.match(rf"/?({_NPM}?)@(?:npm:(@?[A-Za-z][\w./-]*)@)?", spec)
                names += [(m.group(2) or m.group(1))] if m else []
        elif names and re.match(r"resolved\s|.*\btarball:\s", line):
            raw += _OF + " ".join(sorted(set(names)))
        out.append(raw)
    return "\n".join(out)


def _other_name(name: str, line: str, usual: set) -> bool:
    """A package under a name that is not its own, or with the address of another."""
    if name == "deno.lock":
        return False
    pairs = _PAIR.findall(line)
    if len(_ALIAS.findall(line)) > len(pairs):
        return True
    if name == "pnpm-lock.yaml":
        pairs += _PNPM_PAIR.findall(line)
    if name == "bun.lock":
        for key, real, rest in _BUN_PAIR.findall(line):
            last = re.search(r"(?:@[^/]+/)?[^/]+\Z", key).group(0)
            pairs.append((last, real))
            url = re.search(r"https://[^\s\"]+", rest)
            if url and not _address_ok(url.group(0), real, usual):
                return True
    return not all(said_alias(a, real) for a, real in pairs)


def _short(v) -> str:
    if isinstance(v, dict):
        v = {k: v[k] for k in ("name", "version", "resolved", "link", "dist", "source") if v.get(k)}
    return json.dumps(v, default=str)[:300]


def lock_news(name: str, was: str, now: str) -> str:
    """What is new in a package-lock.json or composer.lock, as names and versions; "" for others."""
    rows = _npm_rows if name in NPM_LOCKS else _composer_rows if name == "composer.lock" else None
    if rows is None:
        return ""
    try:
        new = rows(now)
        old = rows(was) if was.strip() else {}
        got = [f"{_npm_name(k)} {v.get('version', '')}".strip()
               + (f" (the package {_npm_real(k, v)})" if name in NPM_LOCKS and _npm_real(k, v) != _npm_name(k) else "")
               for k, v in new.items() if v != old.get(k) and not (k.endswith(OLD_FORM) and k.removesuffix(OLD_FORM) in new)]
        gone = len([k for k in old if k not in new and not k.endswith(OLD_FORM)])
    except (ValueError, AttributeError, TypeError, KeyError, RecursionError):
        return ""
    return "; ".join(x for x in (", ".join(got[:20]) + (f" and {len(got) - 20} more" if len(got) > 20 else ""),
                                 f"{gone} taken out" if gone else "") if x)


def is_about(path: str) -> bool:
    """A file that says what gets installed, or is a package itself (an archive, a package's folder)."""
    name = path.replace("\\", "/").casefold().rsplit("/", 1)[-1]
    return name in MANIFESTS or name in LOCKS or name in NPM_LOCKS or bool(
        ARCHIVE.search(name) or LISTS.match(name) or name.endswith(".gemspec")) or \
        bool(re.search(r"(^|/)(node_modules|site-packages)/", path.casefold()))
