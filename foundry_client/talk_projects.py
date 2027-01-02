"""A new project that was agreed in the operator chat (v0.181.434): this machine's part.

The router files two orders here, a check and the making, each with the whole plan. Both go to the
coordinator's own command, `new-project --plan -` (foundry_coordinator/talk_project.py), which decides and
writes. This module adds what only this machine knows: where new projects go, which folders are taken, the
default project's settings file and agent file, and the OpenCode server's port.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

from foundry_platform import NO_WINDOW
from foundry_platform import keys as KEYS

from .components import expand, kilo_config_path, opencode_port, stack_argv

FEATURE = "project_by_talk"
CHECK, MAKE = KINDS = ("talk_project_check", "talk_project_make")
COMMAND_S = 120
STOPPED = ("The coordinator on this PC is stopped and was left so: the project is in the list when you start it (the "
           "Foundry Client's page, Start at the coordinator)")


def able(cfg: dict) -> bool:
    """This machine runs a coordinator, so a project can be made here."""
    return bool((cfg["components"].get("coordinator") or {}).get("enabled") and cfg["workspace"].get("profiles"))


def _profiles(cfg: dict) -> dict:
    """{project id: (its project.toml, its folder)} of the coordinator's profiles folder."""
    out, root = {}, Path(expand(cfg["workspace"]["profiles"]))
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        f = d / "project.toml"
        if f.is_file():
            try:
                raw = tomllib.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out[str(raw.get("id") or d.name)] = (str(f), str((raw.get("workspace") or {}).get("path") or ""))
    return out


def place(cfg: dict) -> dict:
    """What this machine is set to. ValueError with a sentence when something is missing."""
    ws = cfg["workspace"]
    game, known = expand(ws.get("game") or ""), _profiles(cfg)
    own = ws.get("project") or ""
    if own not in known:
        raise ValueError("this PC does not say which project is its own: on the Foundry Client's page, under "
                         "Settings, Workspace, set the coordinator project"
                         + (f" ({', '.join(sorted(known)[:5])})" if known else ""))
    base = expand(ws.get("new_projects") or "") or (
        os.path.join(os.path.dirname(os.path.abspath(game)), "foundry-projects") if game else "")
    agents = [p for p in (kilo_config_path(cfg), *(os.path.join(game or known[own][1], n)
                                                   for n in ("opencode.jsonc", "opencode.json"))) if p]
    oc = cfg["components"].get("opencode") or {}
    others = [expand(str(p.get("game") or "")) for p in (ws.get("projects") or {}).values()]
    return {"projects": base,
            "keep_out": [p for p in (game, *others, *(f for _, f in known.values()), expand(ws["profiles"]),
                                     expand(ws.get("deploy") or ""), expand(ws.get("venv") or ""),
                                     expand(cfg["client"]["state_dir"])) if p],
            "like": known[own][0], "provider_from": next((p for p in agents if os.path.isfile(p)), ""),
            "opencode_url": f"http://127.0.0.1:{opencode_port(cfg['components'])}" if oc.get("enabled") else ""}


def command(mgr, req: dict, live: bool) -> dict:
    """The coordinator's answer. One that was cut off is asked once more: a making then says what is there."""
    cfg = mgr.cfg
    argv = [*stack_argv(cfg), "coordinator", "--state", expand(cfg["client"]["state_dir"]), "--profiles",
            expand(cfg["workspace"]["profiles"]), "new-project", "--plan", "-", *(["--live"] if live else [])]
    why = ""
    for _ in range(2 if live else 1):
        try:
            r = mgr.run(argv, input=json.dumps(req).encode("utf-8"), capture_output=True, timeout=COMMAND_S,
                        env=KEYS.without(), cwd=expand(cfg["workspace"]["deploy"]) or None,
                        creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            why = f"no answer within {COMMAND_S} seconds"
            continue
        except OSError as e:
            return {"ok": False, "say": f"the coordinator's command could not be started: {type(e).__name__}"}
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        try:
            got = json.loads(out[out.index("{"):]) if "{" in out else {}
        except ValueError:
            got = {}
        if isinstance(got, dict) and "ok" in got:
            return got
        why = (r.stderr or b"").decode("utf-8", "replace").strip()[-300:] or f"exit code {r.returncode}"
    return {"ok": False, "say": f"the coordinator's command gave no answer ({why}). Is the release checkout on "
                                "this PC up to date?"}


def handle(mgr, action: dict) -> tuple:
    """(status, detail, result) of one order, or ("", ...) when it has to be offered again."""
    payload, live = action.get("payload") or {}, action.get("kind") == MAKE
    try:
        req = {"plan": payload.get("plan"), "place": place(mgr.cfg)}
    except ValueError as e:
        return "rejected", str(e), {"say": str(e)}
    if live:
        req.update(want=str(payload.get("made") or ""), order=str(action.get("action_id") or ""))
    got = command(mgr, req, live)
    if got.get("busy"):
        return "", "", {}
    say = str(got.get("say") or "")
    if not got["ok"]:
        return ("failed" if live else "rejected"), say, got
    if live:
        st = mgr.restart("coordinator", force=False, only_wanted=True)
        if st.get("want"):
            got["restart"] = str(st.get("detail") or st.get("state") or "")
        else:
            say = got["say"] = f"{say}. {STOPPED}"
            got["stopped"] = True
    return "applied", say or "checked: nothing was written", got


__all__ = ["FEATURE", "KINDS", "able", "place", "command", "handle"]
