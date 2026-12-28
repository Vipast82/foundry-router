"""v0.181.303: every copy of the Kilo, OpenCode and robloxstudio-mcp pins is the same version.

Victor: "Keep every config sharing the Studio connection on the same robloxstudio-mcp
version (HTTP 426)". Since robloxstudio-mcp 3.4.4 Studio refuses servers of different
versions on one port (plugin_version_mismatch), so the installer / pin files, the slot
image, its smoke test, the gate's own client and the tested-version table must never drift
apart. The same holds for the two coding clients across the installers and the slot image.
"""

from __future__ import annotations

import os
import re
import tomllib

from foundry_automation import agent_backends as AB
from foundry_coordinator import mcp_stdio
from foundry_client import mcp_relay

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _pins() -> dict:
    return dict(re.findall(r"^(\w+)=(\S*)", _read("install/pins.env"), re.M))


def _manifest() -> dict:
    return tomllib.loads(_read("install/components.toml"))["components"]


def _one(rx: str, text: str, where: str) -> str:
    got = re.findall(rx, text, re.M)
    assert len(got) == 1, f"{where}: expected one match of {rx!r}, got {got}"
    return got[0]


def test_every_robloxstudio_mcp_version_literal_is_the_same():
    comps = _manifest()
    df = _read("contrib/studio-slot/Dockerfile")
    copies = {
        "components.toml studio-mcp": comps["studio-mcp"]["version"],
        "components.toml studio-mcp-plugin": comps["studio-mcp-plugin"]["version"],
        "pins.env MCP_VERSION": _pins()["MCP_VERSION"],
        "Dockerfile ARG MCP_VERSION": _one(r"^ARG MCP_VERSION=(\S+)$", df, "Dockerfile"),
        "mcp-smoke.js": _one(r'"@chrrxs/robloxstudio-mcp@([\d.]+)"',
                             _read("contrib/studio-slot/mcp-smoke.js"), "mcp-smoke.js"),
        "mcp_stdio.COMMUNITY_PACKAGE": mcp_stdio.COMMUNITY_PACKAGE.rsplit("@", 1)[1],
        # v0.181.344 (D58): the Foundry Client's relay starts its own copy on a Windows slot
        "mcp_relay.COMMUNITY_PACKAGE": mcp_relay.COMMUNITY_PACKAGE.rsplit("@", 1)[1],
        "agent_backends tested (low)": AB.TESTED_VERSIONS["robloxstudio-mcp"][0],
        "agent_backends tested (high)": AB.TESTED_VERSIONS["robloxstudio-mcp"][1],
    }
    # slot.ps1 installs no robloxstudio-mcp of its own; if it ever names one, it must agree
    for m in re.findall(r"robloxstudio-mcp@([\d.]+)", _read("install/slot.ps1")):
        copies["slot.ps1"] = m
    assert len(set(copies.values())) == 1, copies
    assert copies["pins.env MCP_VERSION"] == "3.6.0"
    # the gate's community command is exactly the pinned package
    assert mcp_stdio.COMMUNITY_PACKAGE == "@chrrxs/robloxstudio-mcp@3.6.0"
    # integrity: the manifest's recipes and pins.env carry the same value
    integ = _pins()["MCP_INTEGRITY"]
    for os_name in ("windows", "linux"):
        assert comps["studio-mcp"][os_name]["integrity"] == integ, os_name
    assert integ == ("sha512-Fm3nrjh/7/nMLxTVzN1XtsYycI00sYub773P+i0wnNR1kgRkvwtUf81wH/ZYt9mEKUh3"
                     "DXWT1Sb5mWND5zNwdQ==")


def test_kilo_and_opencode_pins_agree_everywhere():
    comps, pins = _manifest(), _pins()
    df = _read("contrib/studio-slot/Dockerfile")
    ps = _read("install/slot.ps1")
    for key, comp, label, want in (("KILO", "kilo", "kilo", "7.8.40"),
                                   ("OPENCODE", "opencode", "opencode", "2.5.1")):
        ver, integ = pins[f"{key}_VERSION"], pins[f"{key}_INTEGRITY"]
        copies = {
            "pins.env": ver,
            "components.toml": comps[comp]["version"],
            "Dockerfile ARG": _one(rf"^ARG {key}_VERSION=(\S+)$", df, "Dockerfile"),
            "slot.ps1": _one(rf'^\s*{key}_VERSION = "([^"]+)"', ps, "slot.ps1"),
            "agent_backends tested (low)": AB.TESTED_VERSIONS[label][0],
            "agent_backends tested (high)": AB.TESTED_VERSIONS[label][1],
        }
        assert set(copies.values()) == {want}, (key, copies)
        integs = {
            "components.toml windows": comps[comp]["windows"]["integrity"],
            "components.toml linux": comps[comp]["linux"]["integrity"],
            "Dockerfile ARG": _one(rf"^ARG {key}_INTEGRITY=(\S+)$", df, "Dockerfile"),
            "slot.ps1": _one(rf'^\s*{key}_INTEGRITY = "([^"]+)"', ps, "slot.ps1"),
        }
        assert set(integs.values()) == {integ}, (key, integs)
    assert pins["KILO_INTEGRITY"] == ("sha512-7Q2tfZfJoqrW2VcN7SdRTEO76z/n1qJYEtJKP5s4jH66YX5/"
                                      "ovp5e2v72JTgPBk0Hk0hyAVI8PAWrV+gMfgOVQ==")
    assert pins["OPENCODE_INTEGRITY"] == ("sha512-vUWsKoDm+5NhctiJazpIweiMuGL0qRq/i5L7Q+/JZfYK0GOv"
                                          "1TFG63FlkSfbd2/gnM8F9CennMkUQ/aDo8XaMw==")


def test_the_pinned_versions_pass_the_tested_check_and_others_warn():
    pins = _pins()
    for product, ver, newer in (("kilo", pins["KILO_VERSION"], "7.8.44"),
                                ("opencode", pins["OPENCODE_VERSION"], "2.6.0"),
                                ("robloxstudio-mcp", pins["MCP_VERSION"], "3.6.2")):
        assert AB.tested_version_check(product, ver)[0] == "PASS", product
        st, _, detail = AB.tested_version_check(product, newer)
        assert st == "WARN" and "newer" in detail, product


def test_no_old_pin_is_left_in_the_installers_or_the_slot_image():
    for rel in ("install/components.toml", "install/pins.env", "install/slot.ps1",
                "contrib/studio-slot/Dockerfile", "contrib/studio-slot/mcp-smoke.js",
                "contrib/studio-slot/README.md", "install/junction/README.md",
                "foundry_coordinator/mcp_stdio.py"):
        text = _read(rel)
        for old in ("7.8.32", "@opencode/cli@2.3.2", "OPENCODE_VERSION=2.3.2",
                    'OPENCODE_VERSION = "2.3.2"', "robloxstudio-mcp@3.4.2", "MCP_VERSION=3.4.2",
                    'version = "3.4.2"', 'version = "2.3.2"'):
            assert old not in text, (rel, old)
