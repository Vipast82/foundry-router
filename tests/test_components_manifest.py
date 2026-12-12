"""install/components.toml (v0.181.300): the workstation component manifest the Setup wizard,
`foundry-client provision` and the workstation installers use, and its agreement with
install/pins.env, the slot image's ARG pins and the coordinator's Studio MCP package."""
from __future__ import annotations

import pathlib
import re

from foundry_client.provision.manifest import UNPINNED, load_manifest, read_pins

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "install" / "components.toml"
PINS = ROOT / "install" / "pins.env"


def text(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


def test_the_manifest_is_valid_and_names_every_tool_the_owner_asked_for():
    m = load_manifest(MANIFEST)
    assert m.validate() == []
    want = {"git", "python", "node", "pwsh", "kilo", "opencode", "studio-mcp", "studio-mcp-plugin",
            "luau-lsp", "roblox-studio", "rokit", "rojo", "selene", "stylua", "rojo-plugin",
            "blender"}
    assert want <= set(m.ids())
    for cid in want:                       # Windows and Linux, every one
        c = m.get(cid)
        assert c.recipe("windows") is not None and c.recipe("linux") is not None, cid
    # Kilo and OpenCode are picked by the project's coding client, Rojo is optional
    assert m.get("kilo").client == "kilo" and m.get("opencode").client == "opencode"
    assert m.get("rojo").optional
    # Roblox Studio is detected and linked, never installed
    for o in ("windows", "linux"):
        assert m.get("roblox-studio").recipe(o)["kind"] == "detect_only"
        assert m.get("roblox-studio").recipe(o).get("link", "").startswith("https://")


def test_pins_env_agrees_with_the_manifest():
    m = load_manifest(MANIFEST)
    pins = read_pins(PINS)
    assert m.check_pins(pins) == []
    keys = {k for k, _, _ in m.pin_values()}
    for k in ("NODE_VERSION", "NODE_SHA256", "NODE_WINDOWS_SHA256", "KILO_VERSION", "KILO_INTEGRITY", "OPENCODE_VERSION",
              "OPENCODE_INTEGRITY", "PWSH_VERSION", "PWSH_SHA256", "ROKIT_VERSION", "ROKIT_SHA256",
              "ROKIT_WINDOWS_SHA256", "BLENDER_VERSION", "BLENDER_SHA256", "BLENDER_WINDOWS_SHA256",
              "MCP_VERSION", "MCP_INTEGRITY", "ROJO_VERSION", "ROJO_PLUGIN_SHA256",
              "LUAU_LSP_VERSION", "LUAU_LSP_SHA256", "LUAU_LSP_WINDOWS_SHA256", "VINEGAR_VERSION",
              "PYTHON_WINDOWS_VERSION", "GIT_WINDOWS_VERSION"):
        assert k in keys, k
    # the Windows zip's pin (install/slot.ps1) is the nodejs.org line for that zip, not the
    # Linux tarball's
    assert pins["NODE_WINDOWS_SHA256"] != pins["NODE_SHA256"]
    assert re.fullmatch(r"[0-9a-f]{64}", pins["NODE_WINDOWS_SHA256"])
    # a changed pins.env value is caught
    bad = dict(pins, KILO_VERSION="0.0.1")
    assert any("KILO_VERSION" in e for e in m.check_pins(bad))
    assert any("no NODE_SHA256" in e for e in m.check_pins({k: v for k, v in pins.items()
                                                             if k != "NODE_SHA256"}))


def test_no_hash_is_invented_every_check_is_pinned_or_says_unpinned():
    m = load_manifest(MANIFEST)
    for cid, c in m.components.items():
        for o, r in c.recipes.items():
            sha = str(r.get("sha256", ""))
            if r.get("url"):
                assert sha == UNPINNED or re.fullmatch(r"[0-9a-f]{64}", sha), f"{cid}.{o}"
            integ = str(r.get("integrity", ""))
            if r.get("kind") == "npm":
                assert integ == UNPINNED or integ.startswith("sha512-"), f"{cid}.{o}"
    pins = read_pins(PINS)
    for k, v in pins.items():
        if k.endswith("_SHA256") and v:
            assert re.fullmatch(r"[0-9a-f]{64}", v), k


def test_the_slot_image_pins_the_same_mcp_rojo_and_vinegar():
    """B17: MCP_VERSION, ROJO_VERSION and Vinegar in pins.env equal the slot Dockerfile's ARGs."""
    df = text(ROOT / "contrib" / "studio-slot" / "Dockerfile")
    pins = read_pins(PINS)
    for name in ("MCP_VERSION", "ROJO_VERSION", "VINEGAR_VERSION", "VINEGAR_SHA256",
                 "NODE_VERSION", "KILO_VERSION", "OPENCODE_VERSION", "BLENDER_VERSION"):
        m = re.search(rf"^ARG {name}=(\S+)", df, re.M)
        assert m, name
        assert pins[name] == m.group(1), name


def test_the_coordinators_studio_mcp_package_is_the_pinned_one():
    from foundry_coordinator import mcp_stdio
    pins = read_pins(PINS)
    assert mcp_stdio.COMMUNITY_PACKAGE == f"@chrrxs/robloxstudio-mcp@{pins['MCP_VERSION']}"
    m = load_manifest(MANIFEST)
    assert m.get("studio-mcp").version == pins["MCP_VERSION"]
    assert m.get("studio-mcp").recipe("windows")["package"] == "@chrrxs/robloxstudio-mcp"


def test_windows_recipes_avoid_winget_ids_that_lost_the_pinned_version():
    """winget OpenJS.NodeJS.LTS offers only the current LTS (26.x), not 22.21.0; PowerShell's
    winget versions are four-part; Blender 4.5.12 is not in winget (the zip is used)."""
    m = load_manifest(MANIFEST)
    node = m.get("node").recipe("windows")
    assert node["kind"] == "winget" and node["id"] == "OpenJS.NodeJS.22" and node["version"] == "22.21.0"
    pw = m.get("pwsh").recipe("windows")
    assert pw["id"] == "Microsoft.PowerShell" and pw["version"].count(".") == 3
    bl = m.get("blender").recipe("windows")
    assert bl["kind"] == "download" and bl["url"].startswith("https://download.blender.org/")
    # machine-wide only where the installer needs it; the coding clients install per user (B12)
    assert m.get("kilo").scope("windows") == "user" and m.get("opencode").scope("windows") == "user"
    assert m.get("node").scope("windows") == "machine"


def test_pins_env_stays_lf_and_ascii():
    raw = PINS.read_bytes()
    assert b"\r\n" not in raw
    raw.decode("ascii")
    assert b"\r\n" not in MANIFEST.read_bytes()


def test_check_pins_cli(capsys):
    from foundry_client.provision.cli import main
    assert main(["--check-pins", "--manifest", str(MANIFEST)]) == 0
    assert "agree" in capsys.readouterr().out
