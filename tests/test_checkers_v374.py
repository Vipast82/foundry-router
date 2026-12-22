"""Every checker of the kit must fail a sample that is known to be bad: a checker that lets everything
pass looks exactly like a clean game."""
import importlib.util
import json
import re
import shutil
import subprocess
import sys

import pytest

from tests.test_roblox_kit_template import TEMPLATE, render
from tests.win_ps import SHELLS

LUNE = shutil.which("lune")
PWSH = SHELLS[0] if SHELLS else ""
FILE = "src/server/Services/SampleService.lua"


def _known_bad():
    spec = importlib.util.spec_from_file_location("kit_known_bad", TEMPLATE / "tools/guard/known_bad.py")
    m = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(TEMPLATE / "tools" / "guard"))
    try:
        spec.loader.exec_module(m)
    finally:
        sys.path.pop(0)
    return m


def test_every_python_checker_is_on_the_list():
    kb = _known_bad()
    have = {p.relative_to(TEMPLATE).as_posix() for d in ("guard", "hooks", "coord")
            for p in (TEMPLATE / "tools" / d).glob("*.py") if "def selftest" in p.read_text(encoding="utf-8")
            or "--selftest" in p.read_text(encoding="utf-8")}
    # a page of a file's functions refuses nothing
    assert have - {"tools/guard/outline.py", "tools/guard/known_bad.py"} == set(kb.SELFTESTS) - {"tools/hash_fnv.py"}
    hook = (TEMPLATE / "tools/hooks/precommit_check.py").read_text(encoding="utf-8")
    assert f"CHECKERS = {json.dumps(list(kb.CHECKERS))[1:-1]}" in hook.replace("CHECKERS = (", "CHECKERS = ")


def test_every_luau_checker_has_a_bad_sample():
    specs = "".join(p.read_text(encoding="utf-8") for p in (TEMPLATE / "tests/lune/specs").glob("*.luau"))
    for p in sorted((TEMPLATE / "tests" / "lib").glob("*.lua")):
        # the two harnesses drive Studio; what they conclude is VisDiff's
        assert p.stem in ("StoryHarness", "VisHarness") or p.stem in specs, p.name


def _git(root, *a):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *a],
                       cwd=root, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def game(tmp_path):
    root = render(tmp_path / "g", "rojo", False)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _py(root, *args):
    return subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300)


def test_a_blinded_checker_is_found_and_its_commit_is_blocked(game):
    r = _py(game, "tools/guard/known_bad.py")
    assert r.returncode == 0 and re.search(r"^KNOWN_BAD (\d+)/\1 PASS$", r.stdout, re.M), r.stdout + r.stderr
    hook = game / "tools/hooks/precommit_check.py"
    text = hook.read_text(encoding="utf-8")
    assert "if rx.search(line):" in text
    hook.write_text(text.replace("if rx.search(line):", "if False:"), encoding="utf-8", newline="\n")
    r = _py(game, "tools/guard/known_bad.py")
    assert r.returncode == 1 and "hook, a private key: MISSED" in r.stdout and "hook, broken JSON: ok" in r.stdout
    _git(game, "add", "-A")
    r = _py(game, "tools/hooks/precommit_check.py", "pre-commit")
    assert r.returncode == 1 and "a checker lets a known-bad sample pass" in r.stdout and "a private key" in r.stdout
    # a commit that touches no checker does not pay for it
    _git(game, "reset", "-q", "--hard")
    (game / "docs" / "note.md").write_text("one\n", encoding="utf-8")
    _git(game, "add", "-A")
    r = _py(game, "tools/hooks/precommit_check.py", "pre-commit")
    assert r.returncode == 0 and "KNOWN_BAD" not in r.stdout


def _uncommitted(g):
    (g / FILE).write_text((g / FILE).read_text(encoding="utf-8") + "-- x\n", encoding="utf-8", newline="\n")


def _no_row(g):
    (g / "tests/checks/Lost_check.lua").write_text("return {}\n", encoding="utf-8", newline="\n")
    _git(g, "add", "-A")
    _git(g, "commit", "-q", "-m", "a check without an index row", "--no-verify")


def _crlf(g):
    # the kit's .gitattributes would hide it: a file that rule does not cover
    (g / ".git/info/attributes").write_text("tests/GateData.lua -text\n", encoding="utf-8")
    p = g / "tests" / "GateData.lua"
    p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))


def _code(g):
    _uncommitted(g)
    _git(g, "commit", "-qam", "code")


def _red_spec(g):
    (g / "tests/lune/specs/Red.spec.luau").write_text(
        'return function(T)\n    T.test("wrong", function()\n        T.eq(1, 2)\n    end)\nend\n', encoding="utf-8", newline="\n")


def _green_negative(g):
    (g / "tests/lune/negative/Green.luau").write_text(
        'return function(T)\n    T.test("right", function()\n        T.eq(1, 1)\n    end)\nend\n', encoding="utf-8", newline="\n")


@pytest.mark.skipif(not PWSH, reason="no PowerShell on Windows")
@pytest.mark.parametrize("step,bad,files,extra", [
    ("clean tree", _uncommitted, FILE, ()),
    ("index suites", _no_row, "tests/checks/Lost_check.lua", ()),
    ("crlf", _crlf, FILE, ()),
    ("hash expect", None, "src/server/Nobody.lua", ()),
    ("no code", _code, FILE, ("-Tier", "C")),
    ("lune", _red_spec, FILE, ()),
    ("lune negative control", _green_negative, FILE, ()),
])
def test_each_step_of_the_gate_fails_its_bad_sample(game, step, bad, files, extra):
    if step.startswith("lune") and not LUNE:
        pytest.skip("lune is not on PATH")
    if bad:
        bad(game)
    subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "tools/gate.ps1", "-Sprint", "K-1",
                    "-Files", files, "-Suites", "SampleService", *extra], cwd=game, capture_output=True, timeout=400)
    v = json.loads((game / "docs/progress/K-1_gate_verdicts.json").read_text(encoding="utf-8"))
    assert v[step] is False, v
    # and only that one: the sample is bad in one way
    assert [k for k, x in v.items() if x is False and not k.startswith(("lune", "NEXT"))] == \
        ([] if step.startswith("lune") else [step]), v


PLACE = """local roblox = require("@lune/roblox")
local fs = require("@lune/fs")
local game = roblox.Instance.new("DataModel")
local function add(class, name, parent)
    local i = roblox.Instance.new(class)
    i.Name = name
    i.Parent = parent
    return i
end
local assets = add("Folder", "Assets", game:GetService("ReplicatedStorage"))
if fs.isDir("assets/roblox") then
    for _, n in fs.readDir("assets/roblox") do
        if fs.isDir("assets/roblox/" .. n) and n ~= "MaterialService" then
            add("Folder", n, assets)
        end
    end
end
local server = game:GetService("ServerScriptService")
%s
fs.writeFile("place.rbxl", roblox.serializePlace(game))
"""


@pytest.mark.skipif(not LUNE, reason="lune is not on PATH")
@pytest.mark.parametrize("bad,says", [
    ("", ""),
    ('add("Folder", "Checks", server)', "test or dev instances"),
    ('add("ModuleScript", "Boss_check", server)', "test or dev instances"),
    ('add("MaterialVariant", "Stray", server)', "MaterialVariants"),
    ('assets.Name = "Other"', "ReplicatedStorage.Assets is missing"),
    ('add("Script", "Main", server).Source = "require(script.Parent.TestLib)"', "TestLib"),
])
def test_the_release_check_refuses_a_bad_place(game, bad, says):
    (game / "make.luau").write_text(PLACE % bad, encoding="utf-8", newline="\n")
    r = subprocess.run([LUNE, "run", "make.luau"], cwd=game, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([LUNE, "run", "tools/release/check_build.luau", "place.rbxl"], cwd=game, capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    fails = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    if not says:
        assert r.returncode == 0 and "CHECK_BUILD PASS" in r.stdout and not fails, r.stdout + r.stderr
    else:
        assert r.returncode == 1 and len(fails) == 1 and says in fails[0], r.stdout + r.stderr
