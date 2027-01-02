"""What kind of project this is, and the settings of a project that is not a game.

A project is a game unless its settings have a `[software]` table: then `[software] kind` says
which of the other kinds it is ("python", or "blank" = the owner names the commands). The table
comes with the project's first settings (`new-project`) and stays: neither a page nor a deploy can
turn a game into something else, or back.

`[software]` and the adapter that reads it (ADAPTER) belong together. The adapter line stays on
the workstation, so the coordinator checks that pair (`pair_problem`); everything else is checked
by both sides with `validate`.
"""

from __future__ import annotations

import re
from string import Formatter
from typing import Any, Optional

from .schema import (SOFTWARE_BOUNDS, SOFTWARE_CHOICES, SOFTWARE_DEFAULTS, SettingsError,
                     _typed_table)

TABLE = "software"
GAME = "game"
KINDS = PYTHON, BLANK = SOFTWARE_CHOICES["kind"]
LABELS = {GAME: "Game", PYTHON: "Python project", BLANK: "Project with its own commands"}
ADAPTER = "foundry_coordinator.projects.software.adapter:SoftwareAdapter"

# what a check command and a setup command may hold in braces
PLACEHOLDERS = ("task", "sha", "base", "workspace", "python")

DEFAULTS = SOFTWARE_DEFAULTS
CHOICES = SOFTWARE_CHOICES
BOUNDS = SOFTWARE_BOUNDS

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_()]{0,127}\Z")
# a variable that holds a key, or that is Foundry's or an agent server's own: never for a check
_NOT_FOR_A_CHECK = re.compile(
    r"^(FOUNDRY|KILO|OPENCODE|ANTHROPIC|OPENAI|CLAUDE)(_|$)|"
    r"(^|_)(KEY|KEYS|TOKEN|TOKENS|PASSWORD|PASSWD|PASS|SECRET|SECRETS|CREDENTIAL|CREDENTIALS|AUTH|PAT)(_|$)|"
    r"(APIKEY|PASSPHRASE|ACCESSKEY)", re.I)


def _raw(x: Any) -> dict:
    """The settings of a Project, a Profile or a parsed profile/document."""
    if isinstance(x, dict):
        return x
    prof = getattr(x, "profile", None)
    raw = getattr(prof if prof is not None else x, "raw", None)
    return raw if isinstance(raw, dict) else {}


def kind_of(x: Any) -> str:
    """"game" (every project without `[software]`, as before), "python" or "blank"."""
    t = _raw(x).get(TABLE)
    if not isinstance(t, dict):
        return GAME
    k = str(t.get("kind") or DEFAULTS["kind"])
    return k if k in KINDS else BLANK


def is_software(x: Any) -> bool:
    return kind_of(x) != GAME


def label(x: Any) -> str:
    return LABELS[kind_of(x)]


def settings(x: Any) -> dict:
    """`[software]` with its defaults filled in (a new dict; never raises)."""
    t = _raw(x).get(TABLE)
    t = t if isinstance(t, dict) else {}
    return {k: (list(v) if isinstance(v, list) else v)
            for k, v in {**DEFAULTS, **{k: v for k, v in t.items() if k in DEFAULTS}}.items()}


def _bad(path: str, key: str, why: str) -> SettingsError:
    return SettingsError(f"{path}: {key} {why}", key)


def placeholder_problem(text: str) -> str:
    """Why a command's or evidence file's braces cannot be filled ("" = they can)."""
    try:
        for _, name, spec, conv in Formatter().parse(text):
            if name is not None and (name not in PLACEHOLDERS or spec or conv):
                return (f"has {{{name}}}: only " + " ".join("{%s}" % p for p in PLACEHOLDERS)
                        + " are filled in (write {{ and }} for a brace)")
    except ValueError as e:
        return f"has a brace that does not close ({e}); write {{{{ and }}}} for a brace"
    return ""


def path_problem(text: str) -> str:
    """Why a folder, file or pattern does not stay inside the project ("" = it does)."""
    p = str(text).replace("\\", "/")
    if not p.strip("/ ") or p.startswith("/") or ":" in p or ".." in p.split("/") or \
            any(ord(ch) < 32 for ch in p):
        return "must be a path inside the project, like tests/acceptance"
    if any(x in ("", ".") for x in p.removesuffix("/").split("/")):
        return "must be written the short way, without // and ./ (it would match no file)"
    return ""


def env_name_problem(name: str) -> str:
    """Why a check may not see the variable `name` ("" = it may)."""
    n = str(name)
    if not _NAME.match(n):
        return "is not the name of a variable"
    if _NOT_FOR_A_CHECK.search(n):
        return ("looks like a key or belongs to Foundry or an agent server: a check runs code a "
                "model wrote, and never sees those")
    return ""


def validate(path: str, raw: dict) -> Optional[dict]:
    """`[software]` with defaults, or None when the project has no such table. SettingsError for
    what cannot be used. Also the rules such a project's [[verify.checks]] must keep."""
    if TABLE not in raw:
        return None
    for other in ("roblox", "animaluprising"):
        if other in raw:
            raise _bad(path, TABLE, f"and [{other}] are both set: a project is a game or it is not")
    out = _typed_table(TABLE, raw.get(TABLE), DEFAULTS, path, nonempty_str=False)
    for k, allowed in CHOICES.items():
        if out[k] not in allowed:
            raise _bad(path, f"{TABLE}.{k}", f"must be one of {', '.join(allowed)}")
    for k, (lo, hi) in BOUNDS.items():
        if not lo <= out[k] <= hi:
            raise _bad(path, f"{TABLE}.{k}", f"must be {lo} to {hi}")
    for x in out["setup_command"]:
        why = placeholder_problem(x)
        if why:
            raise _bad(path, f"{TABLE}.setup_command", why)
    for k in ("setup_files", "locked_files"):
        for x in out[k]:
            why = path_problem(x)
            if why:
                raise _bad(path, f"{TABLE}.{k}", f"{x!r} {why}")
    why = path_problem(out["acceptance_dir"])
    if why:
        raise _bad(path, f"{TABLE}.acceptance_dir", why)
    for x in out["check_env"]:
        why = env_name_problem(x)
        if why:
            raise _bad(path, f"{TABLE}.check_env", f"{x!r} {why}")
    ver = raw.get("verify")
    for c in (ver.get("checks") if isinstance(ver, dict) else None) or []:
        if not isinstance(c, dict):
            continue                                   # profile_checks.verify_checks says so
        cmd = c.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise _bad(path, "verify.checks", f"check {c.get('name')}: the command must be a list, "
                       'like ["npm", "test"]: one word per entry')
        for x in [*cmd, str(c.get("evidence") or "")]:
            why = placeholder_problem(x)
            if why:
                raise _bad(path, "verify.checks", f"check {c.get('name')}: {x!r} {why}")
    return out


def pair_problem(raw: dict) -> str:
    """Workstation only: the table without its adapter, or the adapter without its table."""
    mod = str((raw.get("adapter") or {}).get("module") or "") if isinstance(
        raw.get("adapter"), dict) else ""
    if TABLE in raw and mod != ADAPTER:
        return f"[{TABLE}] needs [adapter] module = \"{ADAPTER}\""
    if mod == ADAPTER and TABLE not in raw:
        return f"the adapter {ADAPTER} needs a [{TABLE}] table with the project's kind"
    return ""


def change_problem(was: Optional[dict], now: dict) -> str:
    """Why settings `now` may not replace `was` ("" = they may): a project keeps its kind. `was`
    without any settings is a project that is being set up."""
    if not isinstance(was, dict) or not was:
        return ""
    a, b = kind_of(was), kind_of(now)
    if a == b:
        return ""
    return (f"this project is a {LABELS[a].lower() if a == GAME else LABELS[a]}: these settings "
            f"would make it a {LABELS[b].lower() if b == GAME else LABELS[b]}. A project keeps its "
            "kind; make a new one with new-project")


__all__ = ["ADAPTER", "BLANK", "DEFAULTS", "GAME", "KINDS", "LABELS", "PYTHON", "TABLE",
           "change_problem", "env_name_problem", "is_software", "kind_of", "label", "pair_problem",
           "path_problem", "placeholder_problem", "settings", "validate"]
