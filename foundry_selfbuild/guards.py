"""The two guards on tests, as the coordinator's repair path has them (foundry_coordinator/
repair.py: test_expectation_changes, config_expectation_changes), written here again so that
this package imports nothing but the standard library. tests/test_selfbuild_v402.py holds the
two copies to the same answers.

A guard reads two texts of one file, the old and the new, and says why the change may weaken
what the tests ask for. It never imports or runs either text: it parses them.
"""
from __future__ import annotations

import ast
import collections
import configparser
import warnings
from typing import Optional

TEST_DIRS = ("test", "tests", "spec", "specs", "__tests__")
PYTEST_CONFIGS = ("conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
_SKIP_NAMES = ("skip", "skipif", "xfail", "skipTest")
_SUPPRESS_NAMES = ("suppress",)
SUBMODULE = "160000"                               # the mode git gives a repository inside a repository


def is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    base = parts[-1]
    return (any(d in TEST_DIRS for d in parts[:-1]) or base.startswith("test_")
            or base.endswith("_test.py") or base == "conftest.py")


def is_pytest_config(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    base = parts[-1]
    if base in PYTEST_CONFIGS:
        return True
    return base == "__init__.py" and any(d in TEST_DIRS for d in parts[:-1])


def _call_name(node: ast.AST) -> str:
    f = node.func if isinstance(node, ast.Call) else None
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _dump(n) -> str:
    return ast.dump(n, include_attributes=False)


def _asserts_skips(root) -> tuple:
    asserts, skips = collections.Counter(), collections.Counter()
    for n in ast.walk(root):
        if isinstance(n, ast.Assert):
            asserts[_dump(n)] += 1
        elif isinstance(n, ast.Call):
            name = _call_name(n)
            if name.startswith("assert") or name in ("raises", "warns", "fail"):
                asserts[_dump(n)] += 1
            if name in _SKIP_NAMES:
                skips[_dump(n)] += 1
        elif isinstance(n, ast.Attribute) and n.attr in _SKIP_NAMES:
            skips[_dump(n)] += 1
    return asserts, skips


def _test_defs(tree) -> tuple:
    defs = collections.defaultdict(list)
    classes = collections.Counter()

    def walk(body, prefix=""):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
                defs[prefix + n.name].append(n)
            elif isinstance(n, ast.ClassDef):
                classes[prefix + n.name] += 1
                walk(n.body, prefix + n.name + ".")

    walk(tree.body)
    return defs, classes


def _fn_profile(fn) -> dict:
    asserts, _ = _asserts_skips(fn)
    returns = sum(1 for n in ast.walk(fn) if isinstance(n, ast.Return))
    tries = sum(len(n.handlers) for n in ast.walk(fn) if isinstance(n, ast.Try))
    suppress = sum(1 for n in ast.walk(fn) if isinstance(n, ast.Call)
                   and _call_name(n) in _SUPPRESS_NAMES)
    return {"asserts": asserts, "returns": returns, "tries": tries, "suppress": suppress,
            "decorators": [_dump(d) for d in fn.decorator_list], "dump": _dump(fn)}


def _test_shape(src: str) -> dict:
    with warnings.catch_warnings():               # an old file's odd escape is not this check's news
        warnings.simplefilter("ignore")
        tree = ast.parse(src)
    defs, classes = _test_defs(tree)
    asserts, skips = _asserts_skips(tree)
    return {"funcs": set(defs), "defs": defs, "classes": classes, "asserts": asserts,
            "skips": skips}


def test_expectation_changes(path: str, old: Optional[str], new: Optional[str]) -> list:
    """Why a change to a test file that was there before changes what it asks for ([] when it
    only adds tests or assertions)."""
    if old is None:
        return []
    if new is None:
        return [f"{path}: existing test file deleted"]
    if not path.endswith(".py"):
        return [] if old == new else [f"{path}: existing test data/fixture file modified"]
    if old == new:
        return []
    try:
        a = _test_shape(old)
    except SyntaxError:
        return []
    try:
        b = _test_shape(new)
    except SyntaxError as e:
        return [f"{path}: no longer parses ({e.msg} line {e.lineno})"]
    out = []
    gone = sorted(a["funcs"] - b["funcs"])
    if gone:
        out.append(f"{path}: test function(s) removed or renamed: {', '.join(gone[:10])}")
    lost = sum((a["asserts"] - b["asserts"]).values())
    if lost:
        out.append(f"{path}: {lost} existing assertion(s) deleted or changed")
    added_skips = sum((b["skips"] - a["skips"]).values())
    if added_skips:
        out.append(f"{path}: {added_skips} skip/xfail marker(s) added")
    dups = sorted(n for n, ds in b["defs"].items() if len(ds) > len(a["defs"].get(n) or [1]))
    dups += sorted(n for n, k in b["classes"].items() if k > max(1, a["classes"].get(n, 0)))
    if dups:
        out.append(f"{path}: duplicate definition(s) shadow an existing test: "
                   f"{', '.join(dups[:10])}")
    for name in sorted(a["funcs"] & b["funcs"]):
        fa, fb = _fn_profile(a["defs"][name][-1]), _fn_profile(b["defs"][name][-1])
        if fa["dump"] == fb["dump"]:
            continue
        why = []
        if fa["asserts"] - fb["asserts"]:
            why.append("assertions removed")
        if fb["returns"] > fa["returns"]:
            why.append("early return added")
        if fb["tries"] > fa["tries"] or fb["suppress"] > fa["suppress"]:
            why.append("exception handling added around its checks")
        if fa["decorators"] != fb["decorators"]:
            why.append("decorators changed")
        if why:
            out.append(f"{path}: existing test {name} neutered: {', '.join(why)}")
    return out


def _pytest_sections(path: str, text: Optional[str]):
    if text is None:
        return None
    base = path.replace("\\", "/").split("/")[-1]
    try:
        if base == "pyproject.toml":
            import tomllib
            d = tomllib.loads(text)
            return {"tool.pytest": (d.get("tool") or {}).get("pytest"),
                    "pytest11": ((d.get("project") or {}).get("entry-points") or {}).get("pytest11")}
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(text)
        return {s: dict(cp.items(s)) for s in cp.sections() if "pytest" in s.lower()}
    except Exception as e:                                        # noqa: BLE001
        return {"unparsable": f"{type(e).__name__}"}


def config_expectation_changes(path: str, old: Optional[str], new: Optional[str]) -> list:
    """Why a change to a pytest configuration file may change which tests run or how they are
    judged ([] = it cannot)."""
    if old == new or not is_pytest_config(path):
        return []
    base = path.replace("\\", "/").split("/")[-1]
    if base in ("pyproject.toml", "setup.cfg", "tox.ini"):
        a, b = _pytest_sections(path, old), _pytest_sections(path, new)
        empty = (None, {}, {"tool.pytest": None, "pytest11": None})
        if a == b or (a in empty and b in empty):
            return []
        return [f"{path}: pytest configuration changed"]
    what = "added" if old is None else "deleted" if new is None else "modified"
    return [f"{path}: pytest configuration {what} (conftest/pytest.ini/test package)"]


def _reads(src: str) -> bool:
    try:
        _test_shape(src)
        return True
    except (SyntaxError, ValueError):
        return False


def _file_hits(path: str, old: Optional[str], new: Optional[str], other: bool) -> list:
    """What the two guards say about one file that was changed; `other`: its content differs.
    What cannot be read is said, never passed over."""
    # as the coordinator's repair path chooses (repair.py, expectation_changes): the
    # configuration guard for every file, the test guard for a test path but a conftest
    if None not in (old, new):
        # a mark at the start of the file is no part of what it says
        old, new = old.removeprefix("\ufeff"), new.removeprefix("\ufeff")
        if other and old == new:                      # bytes that are no text, or that mark
            return [f"{path}: changed in bytes that cannot be read as text"]
    out = config_expectation_changes(path, old, new)
    if not is_test_path(path) or path.endswith("conftest.py"):
        if not out and other and None not in (old, new) and is_pytest_config(path) and \
                "unparsable" in _pytest_sections(path, old) and "unparsable" in _pytest_sections(path, new):
            out.append(f"{path}: pytest configuration could not be read")
        return out
    if None not in (old, new) and path.endswith(".py"):
        if other and not _reads(old):
            return out + [f"{path}: the earlier version could not be read, so what it asked for is not known"]
    return out + test_expectation_changes(path, old, new)


def hits(repo: str, base: str, head: str, a: Optional[dict] = None, b: Optional[dict] = None) -> list:
    """Every guard sentence for the files that differ between two commits."""
    from . import git
    base, head = git.commit(repo, base), git.commit(repo, head)
    a = a if a is not None else git.tree(repo, base)
    b = b if b is not None else git.tree(repo, head)
    out = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) == b.get(path):
            continue
        # by its name without regard to upper and lower case: some systems see one file there
        low = path.casefold()
        if not (is_test_path(low) or is_pytest_config(low)):
            continue
        was, now = (t.get(path, " ").split(" ") for t in (a, b))
        if SUBMODULE in (was[0], now[0]):
            out.append(f"{path}: a repository inside a test folder was added, removed or changed")
            continue
        old = git.show(repo, base, path) if path in a else None
        new = git.show(repo, head, path) if path in b else None
        try:
            found = _file_hits(low, old, new, was[1] != now[1])
        except RecursionError:
            found = [f"{low}: too deeply nested to be read"]
        if not found and None not in (old, new) and was[1] != now[1] and "\ufffd" in old + new:
            found = [f"{low}: changed, and it holds bytes that cannot be read as text"]
        out += [path + h[len(low):] if h.startswith(low) else h for h in found]
    return out
