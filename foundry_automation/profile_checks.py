"""Checks of the settings that hold rows or name each other: [workspace] allowed_dirs,
[[verify.checks]], [approval], [clients] and [client_roles] (v0.181.372).

The router runs them when settings are saved and the coordinator when it loads a profile, so
both refuse the same things. They were in the coordinator only: the router called a deploy
valid that the coordinator then could not take, and nobody was told. Each raises SettingsError
with the setting's dotted path."""

from __future__ import annotations

import os
import re
from typing import Any

from .schema import SettingsError

CLIENT_APIS = ("auto", "oc1", "oc2")
CLIENT_ROLES = ("implementer", "helper", "lead")


def _table(path: str, raw: dict, name: str) -> dict:
    t = raw.get(name)
    if t is None:
        return {}
    if not isinstance(t, dict):
        raise SettingsError(f"{path}: [{name}] must be a table", name)
    return t


def _rows(path: str, table: dict, where: str) -> list:
    rows = table.get(where.rsplit(".", 1)[-1])
    if not rows:
        return []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise SettingsError(f"{path}: {where} must be a list of tables", where)
    return rows


def allowed_dirs(path: str, raw: dict) -> list[str]:
    where = "workspace.allowed_dirs"
    given = _table(path, raw, "workspace").get("allowed_dirs") or []
    if not isinstance(given, list):
        raise SettingsError(f"{path}: {where} must be a list of folders", where)
    out = [str(a).replace("\\", "/").strip("/") for a in given]
    if not out:
        raise SettingsError(f"{path}: {where} must list where sessions may write", where)
    for a in out:
        if a.startswith("..") or "/../" in f"/{a}/" or os.path.isabs(a) or \
                re.match(r"^[A-Za-z]:", a):
            raise SettingsError(f"{path}: allowed_dirs entry {a!r} leaves the workspace", where)
    return out


def verify_checks(path: str, raw: dict) -> list[dict]:
    """[[verify.checks]] with defaults filled in, as profile.Check takes them."""
    where, out = "verify.checks", []
    for c in _rows(path, _table(path, raw, "verify"), where):
        if not c.get("name") or not c.get("command"):
            raise SettingsError(f"{path}: every verify.checks entry needs name and command", where)
        name = str(c["name"])
        if c.get("phase", "verify") not in ("verify", "closeout"):
            raise SettingsError(f"{path}: check {name}: phase must be verify or closeout", where)
        t = c.get("timeout_seconds") or 900
        try:
            timeout = int(t)
        except (TypeError, ValueError, OverflowError):
            timeout = 0
        if isinstance(t, bool) or timeout < 1:
            raise SettingsError(f"{path}: check {name}: timeout_seconds must be a whole number "
                                f"of seconds, not {t!r}", where)
        cmd = c["command"] if isinstance(c["command"], list) else [str(c["command"])]
        out.append({"name": name, "command": [str(x) for x in cmd],
                    "phase": c.get("phase", "verify"), "required": bool(c.get("required", True)),
                    "pass_regex": str(c.get("pass_regex") or ""),
                    "fail_regex": str(c.get("fail_regex") or ""), "timeout_seconds": timeout,
                    "evidence": str(c.get("evidence") or "")})
    return out


def bad_patterns(raw: dict) -> list[tuple[str, str]]:
    """(check, why) for a check pattern that is no regular expression: the check cannot pass."""
    out = []
    for c in ((raw.get("verify") or {}).get("checks") or []):
        for k in ("pass_regex", "fail_regex"):
            try:
                re.compile(str(c.get(k) or ""))
            except re.error as e:
                out.append((str(c.get("name")), f"{k}: {e}"))
    return out


def approval_rules(path: str, raw: dict) -> list[dict]:
    """[[approval.rules]] with defaults filled in, and [approval]'s switches checked."""
    appr = _table(path, raw, "approval")
    if "visual_model" in appr and not isinstance(appr["visual_model"], bool):
        raise SettingsError(f"{path}: approval.visual_model must be true or false",
                            "approval.visual_model")
    where, out = "approval.rules", []
    for r in _rows(path, appr, where):
        for k in ("match", "kind"):
            if not str(r.get(k) or "").strip():
                raise SettingsError(f"{path}: every approval.rules entry needs match and kind",
                                    where)
        if r.get("stage", "after_close") not in ("before_close", "after_close"):
            raise SettingsError(f"{path}: approval stage must be before_close or after_close",
                                where)
        rubric = str(r.get("rubric") or "").strip().lower()
        if rubric not in ("", "screen", "asset"):
            raise SettingsError(f"{path}: approval rubric must be screen or asset", where)
        lists = {}
        for k in ("references", "notes", "scope_any", "asset_from", "candidates"):
            v = r.get(k) or []
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise SettingsError(f"{path}: approval {k} must be a list of strings", where)
            lists[k] = list(v)
        arts = r.get("artifacts") or []
        if not isinstance(arts, list):
            raise SettingsError(f"{path}: approval artifacts must be a list of globs", where)
        for rx in lists["asset_from"]:
            try:
                groups = re.compile(rx).groups
            except re.error as e:
                raise SettingsError(f"{path}: approval asset_from {rx!r}: {e}", where) from None
            if groups < 1:
                raise SettingsError(f"{path}: approval asset_from {rx!r} needs a (group)", where)
        mf = r.get("max_frames", 0)
        if not isinstance(mf, int) or isinstance(mf, bool) or mf < 0:
            raise SettingsError(f"{path}: approval max_frames must be a whole number >= 0", where)
        out.append({"match": str(r["match"]), "kind": str(r["kind"]),
                    "stage": r.get("stage", "after_close"), "artifacts": [str(x) for x in arts],
                    "rubric": rubric, "max_frames": mf, **lists})
    if "asset_judge" in appr and not isinstance(appr["asset_judge"], bool):
        raise SettingsError(f"{path}: approval.asset_judge must be true or false",
                            "approval.asset_judge")
    return out


def client_tables(path: str, raw: dict) -> None:
    """[client].api, [clients.<name>] and [client_roles] (v0.181.247, OpenCode beside Kilo)."""
    if str(_table(path, raw, "client").get("api") or "auto") not in CLIENT_APIS:
        raise SettingsError(f"{path}: client.api must be auto, oc1 or oc2", "client.api")
    extra = raw.get("clients")
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise SettingsError(f"{path}: [clients] must be a table of named client tables", "clients")
    for name, t in extra.items():
        at = f"clients.{name}"
        if name == "default" or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(name)):
            raise SettingsError(f"{path}: {at}: a name of letters, digits, - or _ "
                                f"(not 'default')", at)
        if not isinstance(t, dict):
            raise SettingsError(f"{path}: {at} must be a table", at)
        if t.get("kind") not in ("kilo", "opencode"):
            raise SettingsError(f"{path}: {at}.kind must be kilo or opencode", f"{at}.kind")
        if str(t.get("api") or "auto") not in CLIENT_APIS:
            raise SettingsError(f"{path}: {at}.api must be auto, oc1 or oc2", f"{at}.api")
        if "agents" in t and not (isinstance(t["agents"], dict) and all(
                isinstance(v, str) for v in t["agents"].values())):
            raise SettingsError(f"{path}: {at}.agents must map agent names to names",
                                f"{at}.agents")
    roles = raw.get("client_roles") or {}
    if not isinstance(roles, dict):
        raise SettingsError(f"{path}: [client_roles] must be a table", "client_roles")
    for role, name in roles.items():
        if role not in CLIENT_ROLES:
            raise SettingsError(f"{path}: client_roles.{role}: roles are "
                                f"{', '.join(CLIENT_ROLES)}", f"client_roles.{role}")
        if name not in ("default", "") and name not in extra:
            raise SettingsError(f"{path}: client_roles.{role} = {name!r} names no [clients] "
                                f"table", f"client_roles.{role}")


# tables the profile reads as a table: another value there stops the coordinator's load
PLAIN_TABLES = ("workspace", "tasks", "client", "foundry", "verify", "review", "approval",
                "publish", "limits", "resources", "closeout", "prompts", "artifacts", "commit",
                "adapter")


def plain_tables(path: str, raw: Any) -> None:
    for name in PLAIN_TABLES:
        _table(path, raw, name)
    pub = _table(path, raw, "publish")
    if pub.get("mode", "none") not in ("none", "push", "verify_only"):
        raise SettingsError(f"{path}: publish.mode must be none, push or verify_only",
                            "publish.mode")
    for t, k in (("approval", "deps_accept_pending"), ("resources", "exclusive")):
        v = _table(path, raw, t).get(k)
        if v is not None and not isinstance(v, list):
            raise SettingsError(f"{path}: {t}.{k} must be a list", f"{t}.{k}")
