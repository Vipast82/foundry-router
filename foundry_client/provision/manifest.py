"""install/components.toml: the workstation's components and their per-OS recipes."""
from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import foundry_platform as _plat

UNPINNED = "unpinned"
OSES = ("windows", "linux")
KINDS = ("winget", "apt", "download", "npm", "rokit", "plugin", "detect_only")
SCOPES = ("machine", "user")
GROUPS = ("basics", "coding", "roblox", "assets")
GROUP_LABELS = {"basics": "Basics", "coding": "Coding clients and language tools",
                "roblox": "Roblox Studio and the game's tools", "assets": "Asset tools"}
# v0.181.435: tested = the version this release was tested with (a newer one is fine with a note,
# an older one is a gap, except down to `oldest`); line = any patch of the same major.minor
MATCHES = ("exact", "minimum", "tested", "line", "any")
# v0.181.314: a default component the project may not use ("" = always)
WHENS = ("", "rojo", "assets")
ARCHIVES = ("zip", "tar.gz", "tar.xz", "file")
# recipe keys that may override the component's own
OVERRIDES = ("want", "detect", "match", "version_regex")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def current_os() -> str:
    return "windows" if _plat.is_windows() else "linux"


def manifest_path() -> Path:
    """Where the manifest is: FOUNDRY_COMPONENTS_MANIFEST, the bundle's copy (an installed
    client), or install/components.toml in this source checkout."""
    env = os.environ.get("FOUNDRY_COMPONENTS_MANIFEST")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        for p in (base / "install" / "components.toml",
                  Path(sys.executable).parent / "install" / "components.toml"):
            if p.is_file():
                return p
    return Path(__file__).resolve().parents[2] / "install" / "components.toml"


def read_pins(path) -> dict:
    """install/pins.env: KEY=value lines (the same reading as the installers')."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for ln in f:
            m = re.match(r"^([A-Z0-9_]+)=(.*)$", ln.rstrip("\r\n"))
            if m:
                out[m.group(1)] = m.group(2).strip()
    return out


@dataclass
class Component:
    id: str
    label: str
    about: str = ""
    group: str = "basics"
    default: bool = False
    optional: bool = False
    needs: list = field(default_factory=list)
    version: str = ""
    match: str = "any"
    oldest: str = ""                   # with match tested: still good from this version on
    without: str = ""                  # what does not work on a PC without it (the page says it)
    before_update: str = ""            # what to do before a newer version goes over an old one
    detect: list = field(default_factory=list)
    version_regex: str = r"(\d+\.\d+\.\d+)"
    needs_game: bool = False
    client: str = ""                   # kilo | opencode: the project's coding client picks it
    client_component: str = ""         # the Foundry Client component it feeds (a path)
    when: str = ""                     # rojo | assets: ticked only when the project uses it
    pins: dict = field(default_factory=dict)
    recipes: dict = field(default_factory=dict)

    def recipe(self, os_name: str) -> Optional[dict]:
        r = self.recipes.get(os_name)
        return dict(r) if isinstance(r, dict) else None

    def get(self, os_name: str, key: str, default=None):
        """A value for this OS: the recipe's own (OVERRIDES), else the component's."""
        r = self.recipes.get(os_name) or {}
        if key in OVERRIDES and key in r:
            return r[key]
        return getattr(self, key, default)

    def want(self, os_name: str) -> str:
        """The version Foundry wants on this system ('' = any)."""
        r = self.recipes.get(os_name) or {}
        return str(r["want"]) if "want" in r else self.version

    def scope(self, os_name: str) -> str:
        return str((self.recipes.get(os_name) or {}).get("scope") or "user")

    def unpinned(self, os_name: str) -> list[str]:
        r = self.recipes.get(os_name) or {}
        out = [k for k in ("version", "sha256", "integrity") if str(r.get(k, "")) == UNPINNED]
        if self.version == UNPINNED:
            out.append("version")
        return sorted(set(out))


class Manifest:
    def __init__(self, raw: dict, path: str = ""):
        self.raw = raw
        self.path = path
        self.schema = raw.get("schema")
        self.components: dict[str, Component] = {}
        for cid, c in (raw.get("components") or {}).items():
            if not isinstance(c, dict):
                continue
            known = {k: c[k] for k in ("label", "about", "group", "default", "optional", "needs",
                                       "version", "match", "detect", "version_regex",
                                       "needs_game", "client", "client_component", "pins",
                                       "when", "oldest", "without", "before_update")
                     if k in c}
            self.components[cid] = Component(id=cid, label=str(c.get("label") or cid),
                                             recipes={o: c[o] for o in OSES if isinstance(c.get(o), dict)},
                                             **{k: v for k, v in known.items() if k != "label"})

    def ids(self) -> list[str]:
        return list(self.components)

    def get(self, cid: str) -> Component:
        if cid not in self.components:
            raise KeyError(f"no component {cid!r} (known: {', '.join(self.components)})")
        return self.components[cid]

    # ------------------------------------------------------------------ checks
    def validate(self) -> list[str]:
        errs = []
        if self.schema != 1:
            errs.append(f"schema must be 1 (is {self.schema!r})")
        for cid, c in self.components.items():
            if c.group not in GROUPS:
                errs.append(f"{cid}: group {c.group!r} is not one of {', '.join(GROUPS)}")
            if c.match not in MATCHES:
                errs.append(f"{cid}: match {c.match!r} is not one of {', '.join(MATCHES)}")
            if c.when not in WHENS:
                errs.append(f"{cid}: when {c.when!r} is not one of {', '.join(w for w in WHENS if w)}")
            for n in c.needs:
                if n not in self.components:
                    errs.append(f"{cid}: needs unknown component {n!r}")
            if c.client and c.client not in ("kilo", "opencode"):
                errs.append(f"{cid}: client must be kilo or opencode")
            if not c.recipes:
                errs.append(f"{cid}: no recipe for any system")
            for o, r in c.recipes.items():
                errs += [f"{cid}.{o}: {e}" for e in _recipe_problems(r)]
                if c.get(o, "match") != "any" and not c.want(o):
                    errs.append(f"{cid}.{o}: match {c.get(o, 'match')} needs a version")
                if r.get("kind") not in ("detect_only", "plugin") and not c.get(o, "detect") \
                        and not r.get("bins"):
                    errs.append(f"{cid}.{o}: no detect command")
                # apply() lifts every machine step into one elevated batch: before the per-user
                # steps on install, after them on uninstall. That order holds only while a
                # machine component never needs a per-user one.
                if c.scope(o) == "machine":
                    for n in c.needs:
                        d = self.components.get(n)
                        if d and o in d.recipes and d.scope(o) != "machine":
                            errs.append(f"{cid}.{o}: a machine component cannot need the "
                                        f"per-user {n}")
        errs += self._cycles()
        return errs

    def _cycles(self) -> list[str]:
        state: dict[str, int] = {}
        errs: list[str] = []

        def visit(n, path):
            if state.get(n) == 2:
                return
            if state.get(n) == 1:
                errs.append("dependency cycle: " + " -> ".join(path + [n]))
                return
            state[n] = 1
            for m in self.components[n].needs:
                if m in self.components:
                    visit(m, path + [n])
            state[n] = 2
        for n in self.components:
            visit(n, [])
        return errs

    def pin_values(self) -> list[tuple[str, str, str]]:
        """(pins.env key, the manifest's value, where) for every `pins` mapping."""
        out = []
        for cid, c in self.components.items():
            for fld, key in (c.pins or {}).items():
                out.append((key, str(getattr(c, fld, "") or ""), f"{cid}.{fld}"))
            for o, r in c.recipes.items():
                for fld, key in (r.get("pins") or {}).items():
                    out.append((key, str(r.get(fld, "") or ""), f"{cid}.{o}.{fld}"))
        return out

    def check_pins(self, pins: dict) -> list[str]:
        """install/pins.env validated against the manifest: every pinned value equals its
        pins.env key; a value left "unpinned" must be empty or "unpinned" there."""
        errs = []
        for key, val, where in self.pin_values():
            if key not in pins:
                errs.append(f"{where}: install/pins.env has no {key}")
            elif val == UNPINNED:
                if pins[key] not in ("", UNPINNED):
                    errs.append(f"{where} is unpinned but pins.env {key}={pins[key]}")
            elif pins[key] != val:
                errs.append(f"{where} = {val!r} but pins.env {key} = {pins[key]!r}")
        return errs


def _recipe_problems(r: dict) -> list[str]:
    errs = []
    kind = r.get("kind")
    if kind not in KINDS:
        return [f"kind {kind!r} is not one of {', '.join(KINDS)}"]
    if r.get("scope", "user") not in SCOPES:
        errs.append(f"scope {r.get('scope')!r} is not machine or user")
    if kind == "winget" and not r.get("id"):
        errs.append("winget needs an id")
    if kind == "winget" and not r.get("version"):
        errs.append('winget needs a version (or "unpinned")')
    if kind == "apt" and not r.get("packages"):
        errs.append("apt needs packages")
    if kind == "npm":
        if not r.get("package"):
            errs.append("npm needs a package")
        integ = str(r.get("integrity") or "")
        if integ != UNPINNED and not integ.startswith("sha512-"):
            errs.append('npm needs an integrity (sha512-..., or "unpinned")')
    if kind in ("download", "plugin") and r.get("url"):
        sha = str(r.get("sha256") or "")
        if sha != UNPINNED and not _HEX64.match(sha):
            errs.append('a download needs a sha256 (64 hex digits, or "unpinned")')
    if kind == "download":
        if not r.get("url") or not r.get("dest"):
            errs.append("download needs url and dest")
        if r.get("archive", "file") not in ARCHIVES:
            errs.append(f"archive must be one of {', '.join(ARCHIVES)}")
    if kind == "plugin":
        if not r.get("dest") or not (r.get("source") or r.get("url")):
            errs.append("plugin needs dest and a source or url")
    if kind == "rokit" and not r.get("tool"):
        errs.append("rokit needs the tool name")
    if kind == "detect_only" and not (r.get("paths") or r.get("detect")):
        errs.append("detect_only needs paths or a detect command")
    if r.get("uninstall", "") not in ("", "keep"):
        errs.append('uninstall is "keep" or absent')
    return errs


def load_manifest(path=None) -> Manifest:
    p = Path(path or manifest_path())
    with open(p, "rb") as f:
        raw = tomllib.load(f)
    return Manifest(raw, str(p))
