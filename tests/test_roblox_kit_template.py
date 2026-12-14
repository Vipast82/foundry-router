"""The Roblox game kit (kits/roblox): manifest, template hygiene and a rendered copy that runs.

No network. The Lune run is skipped when `lune` is not on PATH.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "kits" / "roblox"
TEMPLATE = KIT / "template"
AGENT_CONFIG = KIT / "agent_config.template.jsonc"
SKILLS = [REPO / "contrib" / "skills" / n for n in
          ("roblox-fast-lane", "roblox-runtime-gate", "roblox-sprint-resume", "roblox-blender-asset")]

TOKENS = {
    "GAME_NAME", "PROJECT_ID", "REPO_NAME", "PACKAGE_NAME", "ENV_PREFIX", "TEST_UNIVERSE_ID",
    "TEST_PLACE_ID", "LIVE_UNIVERSE_ID", "LIVE_PLACE_ID", "ROJO_PORT", "PUSH_BRIDGE_PORT",
    "STUDIO_SYNC", "KIT_VERSION",
}
AGENT_ONLY_TOKENS = {"ROUTER_URL", "AGENT_PREFIX"}
MARKER_KINDS = ("rojo-only", "rojo-pin", "assets")
MARKER_RE = re.compile(r"kit:([a-z-]+):(begin|end)")

# Words that must not survive from the source game (checked case-insensitively).
LEFTOVERS = [
    ("animaluprising", r"animaluprising"),
    ("animal uprising", r"animal\s+uprising"),
    ("victor", r"\bvictor\b"),
    ("test universe id", r"10756541570"),
    ("test place id", r"10772507751"),
    ("live place id", r"77417134434265"),
    ("live universe id", r"138024886323256"),
    ("C:/Roblox", r"c:/+roblox"),
    ("C:\\Roblox", r"c:\\+roblox"),
    ("_secrets", r"_secrets"),
    ("LAN IP", r"192\.168\."),
    ("AU_ prefix", r"\bau_"),
    ("S46", r"\bs46\b"),
    ("UI-v3", r"ui-v3"),
    ("au- skill/agent name", r"\bau-[a-z]"),
    ("Cline", r"\bcline\b"),
]
# The lock-dir helper computes Foundry's machine scratch default; only that literal is allowed, only there.
LEFTOVER_ALLOW = {"tools/coord/lock.py": ["C:/Roblox/_scratch"]}

TOKEN_VALUES = {
    "GAME_NAME": "Kit Test Game",
    "PROJECT_ID": "kit-test",
    "REPO_NAME": "KitTestGame",
    "PACKAGE_NAME": "foundry/kit-test",
    "ENV_PREFIX": "KITTEST",
    "TEST_UNIVERSE_ID": "0",
    "TEST_PLACE_ID": "0",
    "LIVE_UNIVERSE_ID": "0",
    "LIVE_PLACE_ID": "0",
    "ROJO_PORT": "34872",
    "PUSH_BRIDGE_PORT": "34873",
    "KIT_VERSION": "1.0.0",
}


def _kit():
    with open(KIT / "kit.toml", "rb") as f:
        return tomllib.load(f)


def _rel(p: Path, root: Path = TEMPLATE) -> str:
    return p.relative_to(root).as_posix()


def _all_files(root: Path = TEMPLATE) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def _matched(patterns) -> set[str]:
    out = set()
    for pat in patterns:
        out |= {_rel(p) for p in TEMPLATE.glob(pat) if p.is_file()}
    return out


def _is_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _text_files(root: Path, skip: set[str] = frozenset()):
    for p in _all_files(root):
        rel = _rel(p, root)
        if rel in skip:
            continue
        data = p.read_bytes()
        if _is_text(data):
            yield rel, data.decode("utf-8")


# ---------------------------------------------------------------------------- manifest

def test_kit_toml_parses_and_has_the_contract_shape():
    kit = _kit()
    assert kit["kit"]["name"] == "roblox"
    assert re.fullmatch(r"\d+\.\d+\.\d+", kit["kit"]["version"])
    for key in ("rojo_only", "asset_pack", "verbatim"):
        assert isinstance(kit["files"][key], list), key
        assert all(isinstance(g, str) for g in kit["files"][key]), key


def test_kit_version_file_matches_kit_toml():
    text = (KIT / "KIT_VERSION").read_text(encoding="utf-8")
    assert text.strip() == _kit()["kit"]["version"]
    assert len(text.strip().splitlines()) == 1


@pytest.mark.parametrize("group", ["rojo_only", "asset_pack", "verbatim"])
def test_every_glob_matches_a_file(group):
    missing = [g for g in _kit()["files"][group] if not any(p.is_file() for p in TEMPLATE.glob(g))]
    assert not missing, f"{group} globs match nothing: {missing}"


def test_kit_lock_is_not_in_the_template():
    assert not (TEMPLATE / ".foundry" / "kit.lock").exists()


# ---------------------------------------------------------------------------- hygiene

def _leftover_hits(root: Path, rel_prefix: str = ""):
    hits = []
    files = [(root.name, root.read_text(encoding="utf-8"))] if root.is_file() else _text_files(root)
    for rel, text in files:
        key = rel_prefix + rel
        scan = text
        for allowed in LEFTOVER_ALLOW.get(key, []):
            scan = scan.replace(allowed, "")
        for name, pat in LEFTOVERS:
            for m in re.finditer(pat, scan, re.IGNORECASE):
                line = scan.count("\n", 0, m.start()) + 1
                hits.append(f"{key}:{line}: {name}")
    return hits


def test_no_source_game_leftovers_in_the_template():
    assert not _leftover_hits(TEMPLATE)


def test_no_source_game_leftovers_in_agent_config_and_skills():
    hits = _leftover_hits(AGENT_CONFIG)
    for skill in SKILLS:
        assert skill.is_dir(), skill
        hits += _leftover_hits(skill, skill.name + "/")
    assert not hits


def test_lock_dir_literal_lives_only_in_the_lock_helper():
    for rel, text in _text_files(TEMPLATE):
        if "C:/Roblox/_scratch" in text:
            assert rel in LEFTOVER_ALLOW, rel


def _token_problems(rel: str, text: str, allowed: set[str]):
    problems = []
    for m in re.finditer(r"\{\{([^{}]*)\}\}", text):
        if m.group(1) not in allowed:
            problems.append(f"{rel}: unknown token {m.group(0)}")
    if "{{" in re.sub(r"\{\{[A-Z_]+\}\}", "", text):
        problems.append(f"{rel}: '{{{{' outside a token")
    return problems


def test_only_allowed_tokens_in_non_verbatim_template_files():
    verbatim = _matched(_kit()["files"]["verbatim"])
    problems = []
    for rel, text in _text_files(TEMPLATE, skip=verbatim):
        problems += _token_problems(rel, text, TOKENS)
    assert not problems


def test_agent_config_tokens_and_shape():
    text = AGENT_CONFIG.read_text(encoding="utf-8")
    assert not _token_problems(AGENT_CONFIG.name, text, TOKENS | AGENT_ONLY_TOKENS)
    assert "{{ROUTER_URL}}" in text and "{{AGENT_PREFIX}}builder" in text
    assert "@chrrxs/robloxstudio-mcp@3.6.0" in text
    for deny in ("set_script_source", "edit_script_lines", "insert_script_lines", "delete_script_lines"):
        assert f'"*{deny}": "deny"' in text
    # the two agent-only tokens appear nowhere in the template
    for rel, body in _text_files(TEMPLATE):
        for tok in AGENT_ONLY_TOKENS:
            assert "{{%s}}" % tok not in body, rel


def test_markers_pair_up_never_nest_and_never_sit_in_json():
    verbatim = _matched(_kit()["files"]["verbatim"])
    problems = []
    for rel, text in _text_files(TEMPLATE):
        open_kind = None
        for n, line in enumerate(text.splitlines(), 1):
            m = MARKER_RE.search(line)
            if not m:
                continue
            kind, edge = m.groups()
            if rel.endswith((".json", ".jsonc")):
                problems.append(f"{rel}:{n}: marker in a JSON file")
            if rel in verbatim:
                problems.append(f"{rel}:{n}: marker in a verbatim file")
            if kind not in MARKER_KINDS:
                problems.append(f"{rel}:{n}: unknown marker kind {kind}")
            if edge == "begin":
                if open_kind is not None:
                    problems.append(f"{rel}:{n}: nested marker inside {open_kind}")
                open_kind = kind
            else:
                if open_kind != kind:
                    problems.append(f"{rel}:{n}: end {kind} without its begin")
                open_kind = None
        if open_kind is not None:
            problems.append(f"{rel}: {open_kind} block never ends")
    assert not problems


def _rokit_tools(text: str) -> dict[str, str]:
    return tomllib.loads(text)["tools"]


def test_rokit_pins_agree_with_install_pins():
    pins = {}
    for line in (REPO / "install" / "pins.env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, _, v = line.partition("=")
            pins[k.strip()] = v.strip()
    tools = _rokit_tools((TEMPLATE / "rokit.toml").read_text(encoding="utf-8"))
    assert tools["rojo"] == "rojo-rbx/rojo@" + pins["ROJO_VERSION"]
    assert pins["ROJO_VERSION"] == "7.7.1"
    assert tools["lune"] == "lune-org/lune@0.11.2"
    assert tools["selene"] == "Kampfkarren/selene@0.33.0"
    assert tools["stylua"] == "JohnnyMorganz/stylua@2.6.0"
    assert tools["wally"] == "UpliftGames/wally@0.3.2"


def test_project_maps_are_json_without_markers():
    for name in ("default.project.json", "release.project.json"):
        data = json.loads((TEMPLATE / name).read_text(encoding="utf-8"))
        assert data["name"] == "{{REPO_NAME}}"
    release = (TEMPLATE / "release.project.json").read_text(encoding="utf-8")
    for test_mount in ("tests/checks", "GateRunner", "GateData", "RegressionIndex", "tests/lib"):
        assert test_mount not in release, test_mount


# ---------------------------------------------------------------------------- render

def render(dst: Path, studio_sync: str, assets: bool, rojo_fallback: bool = False) -> Path:
    """Write the template into dst with the seed's own renderer (foundry_coordinator.newgame,
    v0.181.305): drop excluded files, process markers in non-verbatim text files, replace
    tokens, keep each file's line endings."""
    from foundry_coordinator import newgame
    dst.mkdir(parents=True, exist_ok=True)
    newgame.render(dst, dict(TOKEN_VALUES, STUDIO_SYNC=studio_sync), studio_sync=studio_sync,
                   assets=assets, rojo_fallback=rojo_fallback)
    return dst


VARIANTS = [
    ("rojo", True, False),
    ("rojo", False, False),
    ("mcp_push", True, False),
    ("mcp_push", False, False),
    ("mcp_push", False, True),
]


@pytest.mark.parametrize("studio_sync,assets,rojo_fallback", VARIANTS)
def test_rendered_copy_is_clean(tmp_path, studio_sync, assets, rojo_fallback):
    root = render(tmp_path / "game", studio_sync, assets, rojo_fallback)
    for rel, text in _text_files(root):
        assert "{{" not in text, rel
        assert not MARKER_RE.search(text), rel
    rokit = (root / "rokit.toml").read_text(encoding="utf-8")
    tools = _rokit_tools(rokit)
    assert ("rojo" in tools) == (studio_sync == "rojo" or rojo_fallback)
    with open(root / "game.toml", "rb") as f:
        game = tomllib.load(f)
    assert game["game"]["studio_sync"] == studio_sync
    assert game["game"]["env_prefix"] == "KITTEST"
    assert game["ports"] == {"rojo": 34872, "push_bridge": 34873}
    assert (root / "tools" / "rojo_serve.ps1").exists() == (studio_sync == "rojo")
    assert (root / "tools" / "blender" / "export_fbx.py").exists() == assets
    for name in ("default.project.json", "release.project.json"):
        assert json.loads((root / name).read_text(encoding="utf-8"))["name"] == "KitTestGame"
    with open(root / "wally.toml", "rb") as f:
        assert tomllib.load(f)["package"]["name"] == "foundry/kit-test"


def test_rendered_python_tools_selftest(tmp_path):
    root = render(tmp_path / "game", "rojo", True)
    for script in ("tools/coord/lock.py", "tools/hooks/precommit_check.py"):
        r = subprocess.run([sys.executable, script, "--selftest"], cwd=root, capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
        assert r.returncode == 0, f"{script}\n{r.stdout}\n{r.stderr}"
    r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'tools'); import game_config as g; "
                        "print(g.env_prefix(), g.project_id(), g.studio_sync())"],
                       cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["KITTEST", "kit-test", "rojo"]


LUNE = shutil.which("lune")


@pytest.mark.skipif(LUNE is None, reason="lune is not on PATH")
@pytest.mark.parametrize("studio_sync,assets", [("rojo", True), ("mcp_push", False)])
def test_rendered_copy_runs_the_lune_specs(tmp_path, studio_sync, assets):
    root = render(tmp_path / "game", studio_sync, assets)
    for args in ([], ["--", "--negative"]):
        r = subprocess.run([LUNE, "run", "tests/lune/run.luau", *args], cwd=root, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
        assert r.returncode == 0, f"lune {args}\n{r.stdout[-4000:]}\n{r.stderr[-2000:]}"
