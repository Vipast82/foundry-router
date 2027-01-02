"""Gives the coding sessions their search (session_search.py): [automation] session_search.

The project's agent config gets the server, and every agent in it, and the top level for the agents
that are not in it, a deny for it in the same write: nobody has it by the config alone. Only a new
session that builds, repairs or closes a sprint is allowed it, by a rule of its own session (engine.
_session_rules), so a reviewer, a planner, a helper and a session already running stay as they are.
No prompt says anything about it. Switched off, the config gets its old text back.

A config that cannot be read, or that has another form than expected, is left as it is, and the
status says so. Foundry Client reloads the agent server at its next safe point (client_requests);
what is still to do (the reload, the tracks' configs) is kept in the database before the file is
written, and asked for again until it is done. Only then may a new session call the search.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import uuid
from typing import Optional

import foundry_platform as _plat
from foundry_automation import jsonc
from foundry_automation import role_rules as RR

from .session_search import NAME, SERVER

DENY = f"{SERVER}_*"
EVERY_S = 60.0
AGAIN_S, AGAIN_MOST_S = 1800.0, 7200.0     # a reload that did not happen is asked for again
SERVERS = {"reload_kilo": "Kilo", "reload_opencode": "OpenCode"}


class Refused(RuntimeError):
    """This config is not touched; the text says why."""


def enabled(P) -> bool:
    from .automation import get
    try:
        return bool(get(P, "session_search"))
    except Exception:                                             # noqa: BLE001 - an older schema
        return False


def block(db: str, project: str, workspace: str) -> dict:
    """The server as the agent config starts it: the same program the coordinator runs in."""
    if getattr(sys, "frozen", False):
        d = os.path.dirname(sys.executable)
        con = os.path.join(d, "foundry-client.exe" if _plat.is_windows() else "foundry-client")
        return {"type": "local", "enabled": True,
                "command": [con if os.path.isfile(con) else sys.executable, "coordinator", "--state",
                            os.path.dirname(os.path.abspath(db)), "find", project, "--serve", "--workspace", workspace]}
    exe = sys.executable
    con = os.path.join(os.path.dirname(exe), "python.exe")
    if os.path.basename(exe).lower() == "pythonw.exe" and os.path.isfile(con):
        exe = con
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return {"type": "local", "enabled": True,
            "command": [exe, "-P", "-m", "foundry_coordinator.session_search", "--db", os.path.abspath(db),
                        "--project", project, "--workspace", workspace],
            "environment": {"PYTHONPATH": here, "PYTHONIOENCODING": "utf-8"}}


# ---- the text ---------------------------------------------------------------------------------------

def _read(text: str) -> dict:
    try:
        data = jsonc.parse(text)
    except jsonc.JsoncError as e:
        raise Refused(f"it is not valid: {e}"[:200]) from None
    if not isinstance(data, dict):
        raise Refused("it is not an object")
    return data


def _put(text: str, path: tuple, value) -> str:
    """jsonc.replace_value, but a new member of an object on one line stays on that line: `_cut`
    then gives the text back as it was."""
    data, spans = jsonc.parse_with_spans(text)
    have = jsonc.get(data, path[:-1])
    a, b = spans.get(path[:-1], (0, 0))
    last = spans[(*path[:-1], list(have)[-1])][1] if isinstance(have, dict) and have else a
    if not isinstance(have, dict) or path[-1] in have or "\n" in text[a:b] or "/" in text[last:b]:      # (a comment)
        return jsonc.replace_value(text, path, value, keep_trailing_comma=True)
    at = a + len(text[a:b - 1].rstrip())
    new = f"{json.dumps(path[-1])}: {json.dumps(value)}"
    return text[:at] + (new if not have else f" {new}," if text[at - 1] == "," else f", {new}") + text[at:]


def _cut(text: str, path: tuple) -> str:
    data, spans = jsonc.parse_with_spans(text)
    a, b = spans[path[:-1]]
    new = f"{json.dumps(path[-1])}: {json.dumps(jsonc.get(data, path))}"
    if "\n" not in text[a:b]:
        for was in (f" {new},", f", {new}", new):
            if text[a:b - 1].rstrip().endswith(was):
                at = text.rindex(was, a, b)
                return text[:at] + text[at + len(was):]
    return jsonc.remove_key(text, path)


def added(text: str, server: dict, implementer: str) -> str:
    """The config with the server and the denies; the same text when it has them."""
    data = _read(text)
    agents, mcp, top = data.get("agent"), data.get("mcp"), data.get("permission")
    if any(k in data and data[k] is None for k in ("mcp", "permission")):
        raise Refused("its servers or permissions have a form this version does not know")
    if not isinstance(agents, dict) or not isinstance(agents.get(implementer), dict):
        raise Refused(f"the agent {implementer!r} is not in it")
    if mcp is not None and (not isinstance(mcp, dict) or isinstance(mcp.get("servers"), dict)):
        raise Refused("its list of servers has a form this version does not know")
    for name, a in agents.items():
        if not isinstance(a, dict) or not isinstance(a.get("permission", {}), dict):
            raise Refused(f"the permissions of the agent {name!r} have a form this version does not know")
    if top is not None and not isinstance(top, dict):
        raise Refused("its permissions have a form this version does not know")
    if mcp is None:
        text = _put(text, ("mcp",), {SERVER: server})
    elif mcp.get(SERVER) != server:
        text = _put(text, ("mcp", SERVER), server)
    for path, perm in [(("permission",), top), *((("agent", n, "permission"), a.get("permission"))
                                                 for n, a in agents.items())]:
        if perm is None:
            text = _put(text, path, {DENY: "deny"})
        elif perm.get(DENY) != "deny":
            text = _put(text, (*path, DENY), "deny")
    return text


def removed(text: str, made: Optional[list] = None) -> str:
    """The config without them, as it was before. `made`: the objects Foundry added itself (new_ones);
    one that was there stays, empty or not. None: an object left empty goes."""
    data = _read(text)
    agents = data.get("agent") if isinstance(data.get("agent"), dict) else {}
    for path in [("mcp",), ("permission",), *(("agent", n, "permission") for n in agents)]:
        have = jsonc.get(data, path)
        key = SERVER if path == ("mcp",) else DENY
        if isinstance(have, dict) and key in have:
            text = _cut(text, path if len(have) == 1 and (made is None or list(path) in made) else (*path, key))
    return text


def new_ones(text: str) -> list:
    """The objects `added` has to make, because the config has none there yet."""
    data = _read(text)
    agents = data.get("agent") if isinstance(data.get("agent"), dict) else {}
    return [[k] for k in ("mcp", "permission") if k not in data] + [
        ["agent", n, "permission"] for n, a in agents.items() if isinstance(a, dict) and "permission" not in a]


def checked(old: str, new: str, server: Optional[dict], made: list) -> str:
    """`new`, when it reads as `old` with exactly our entries added (`server` None: taken out), the
    order included; Refused otherwise. This looks at the result, whatever form the text has."""
    want = _read(old)
    agents = want.get("agent") if isinstance(want.get("agent"), dict) else {}
    for path in [("mcp",), ("permission",), *(("agent", n, "permission") for n in agents)]:
        box = want if len(path) == 1 else agents[path[1]]
        key, value = (SERVER, server) if path == ("mcp",) else (DENY, "deny")
        if server is not None:
            box.setdefault(path[-1], {})[key] = value
        elif isinstance(box, dict) and isinstance(box.get(path[-1]), dict) and key in box[path[-1]]:
            del box[path[-1]][key]
            if not box[path[-1]] and list(path) in made:
                del box[path[-1]]
    try:
        same = json.dumps(jsonc.parse(new)) == json.dumps(want)
    except jsonc.JsoncError:
        same = False
    if not same:
        raise Refused("Foundry cannot change it without changing more than its own entries "
                      "(a comment or a comma in an unusual place)")
    return new


def with_deny(text: str, role_rules: Optional[dict]) -> Optional[dict]:
    """The role rules, with the deny where the config has the server: an agent that is written
    whole from them keeps it."""
    if f'"{SERVER}"' not in text or not isinstance(jsonc.get(jsonc.parse(text), ("mcp", SERVER)), dict):
        return role_rules
    from .kilo_config import with_extra
    return with_extra(role_rules, [{"permission": DENY, "pattern": "*", "action": "deny"}])


def for_track(text: str, role_rules: Optional[dict], workspace: str, lane: bool = False) -> tuple:
    """(text, role rules) for a track's own config, made from the main one: where that has the
    server, the track's compares with the track's folder, and its rewritten agents keep the deny.
    A lane on another computer gets none of it."""
    if f'"{SERVER}"' not in text:
        return text, role_rules
    if lane:
        return removed(text), role_rules
    data = jsonc.parse(text)
    cmd = jsonc.get(data, ("mcp", SERVER, "command"))
    if not isinstance(cmd, list) or "--workspace" not in cmd[:-1]:
        return text, role_rules
    at = cmd.index("--workspace") + 1
    return (jsonc.replace_value(text, ("mcp", SERVER, "command"), [*cmd[:at], workspace, *cmd[at + 1:]]),
            with_deny(text, role_rules))


def _text(path: str) -> str:
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _write(path: str, old: str, new: str, now: float) -> None:
    """`new` in place of `old`, in the file a link points to, with that file's rights; not when
    somebody else has changed it since it was read."""
    path = os.path.realpath(path)
    backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}"
    tmp = f"{path}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with open(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        was, mine = os.stat(path), os.stat(tmp)
        if hasattr(os, "chown") and (was.st_uid, was.st_gid) != (mine.st_uid, mine.st_gid):
            os.chown(tmp, was.st_uid, was.st_gid)
        shutil.copymode(path, tmp)
        shutil.copy2(path, backup)
        if _text(path) != old:
            os.remove(backup)
            raise Refused("something else changed it just now; Foundry tries again in a minute")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    if _text(path) != new:
        shutil.copy2(backup, path)
        raise Refused("the written file reads back differently; the old one was put back")


# ---- in the running coordinator -----------------------------------------------------------------------

def status(c, P) -> dict:
    """{"on", "why", "waits", "files", "made", "owed", "tracks", "kinds", "ready", "never", "ts"}; {} for a
    project that never had it. Of the agent servers (kinds of reload): those with a config here, those
    that have read it, and those Foundry Client does not manage."""
    kept = c.__dict__.setdefault("_session_search", {"at": {}, "state": {}})["state"]
    if P.id not in kept:
        try:
            got = json.loads(c.store.meta(f"session_search:{P.id}") or "{}")
        except ValueError:
            got = {}
        kept[P.id] = got if isinstance(got, dict) else {}
    return kept[P.id]


def _keep(c, P, **now) -> None:
    old = status(c, P)
    new = {**old, **json.loads(json.dumps(now))}
    if new != old:
        c._session_search["state"][P.id] = new = {**new, "ts": c.clock()}
        c.store.set_meta(f"session_search:{P.id}", json.dumps(new))


def _say(c, P, **now) -> None:
    old = status(c, P)
    _keep(c, P, **now)
    if (old.get("on"), old.get("why")) != (now["on"], now["why"]):
        c.store.event(P.id, "", "session_search", detail={k: now[k] for k in ("on", "why")})
        c.log(f"{P.id}: the search for sessions is {'on' if now['on'] else 'off'}" + (f": {now['why']}" if now["why"] else ""))


def _implementer(c, P) -> str:
    rules = None
    try:
        from .config_pull import ConfigPuller
        rules = ((ConfigPuller(c).cached(P.id) or {}).get("doc") or {}).get("role_rules")
    except Exception:                                             # noqa: BLE001
        pass
    rules = rules or (getattr(P.profile, "raw", None) or {}).get("role_rules")
    if not rules:
        raise Refused("this project has no role rules yet (deploy them on the Roles page)")
    return str(RR.normalize("implementer", rules.get("implementer")).get("agent") or "")


def tick(c, P) -> None:
    """Once a minute: the config as the setting asks for it. Nothing for a project that never had it on."""
    on = enabled(P)
    if not on and not status(c, P):
        return
    st = c.__dict__.setdefault("_session_search", {"at": {}, "state": {}})
    now = time.time()
    last = st["at"].get(P.id)
    if last and last[0] == on and now - last[1] < EVERY_S:
        return
    st["at"][P.id] = (on, now)
    kept = json.loads(json.dumps(status(c, P)))
    made, owed, tracks = (dict(kept.get(k) or {}) for k in ("made", "owed", "tracks"))
    never, kinds = set(kept.get("never") or []), []
    if not on and not (kept.get("files") or owed or tracks):
        # never written, or taken out already
        _say(c, P, on=False, why="", waits="", files=[])
        return
    from . import client_requests
    from .kilo_config import agent_config_paths
    wrote, files, why = set(), [], ""
    try:
        name = _implementer(c, P) if on else ""
        server = block(c.store.path, P.id, P.profile.workspace) if on else None
        plan = []
        paths = agent_config_paths(P.profile)
        if not on:                                         # one that left the settings meanwhile, too
            paths += [x for x in kept.get("files") or [] if x not in paths]
        for path in paths:
            if not on and not os.path.exists(path):
                continue                                   # nothing to take out
            try:
                old = _text(path)
                mine = made.get(path) or []
                if on:
                    new = added(old, server, name)
                    mine = mine + [x for x in new_ones(old) if x not in mine]
                else:
                    new = removed(old, mine)
                plan.append((path, old, new if new == old else checked(old, new, server, mine), mine))
            except (OSError, UnicodeDecodeError) as e:
                raise Refused(f"{os.path.basename(path)} cannot be read ({type(e).__name__}); it was left as it is") from None
            except (Refused, jsonc.JsoncError) as e:
                raise Refused(f"{os.path.basename(path)} was left as it is: {e}") from None
        kinds = sorted({client_requests.reload_kind(P.profile, x[0]) for x in plan})
        if on:
            owed = {k: o for k, o in owed.items() if k in kinds}
            never &= set(kinds)
        todo = [x for x in plan if x[1] != x[2]]
        if todo:
            # first what follows from it, then the file: a stop between the two loses nothing
            for path, _, _, mine in todo:
                owed[client_requests.reload_kind(P.profile, path)] = {"file": path, "at": 0, "n": 0}
                made[path] = mine
            never -= set(owed)
            tracks = {r["name"]: {"n": 0, "at": 0} for r in _live(c, P)}
            _keep(c, P, files=sorted({*(kept.get("files") or []), *(x[0] for x in plan)}), made=made, owed=owed,
                  tracks=tracks, ready=[k for k in kept.get("ready") or [] if k not in owed])
        for path, old, new, _ in plan:          # all of them can be changed, or none is
            if new != old:
                try:
                    _write(path, old, new, c.clock())
                except (Refused, OSError) as e:
                    raise Refused(f"{os.path.basename(path)} was left as it is: {e}") from None
                wrote.add(client_requests.reload_kind(P.profile, path))
            files.append(path)
    except (Refused, OSError, jsonc.JsoncError, RR.RuleError) as e:
        why = str(e)[:300]
    if not why:
        tracks = _tracks(c, P, tracks, on)
    waits, no = _reloads(c, P, owed, {k for k, o in owed.items() if not why or o["at"] or k in wrote}, on)
    never = (never | no) if on else set()
    ready = [k for k in kinds if k not in owed and k not in never] if on and not why else []
    if not why:
        said = [] if ready or not (owed or tracks or never) else ["it is written" if on else "it is taken out"]
        if owed:
            said.append("it waits for a quiet moment to reload the agent server"
                        + (f" {' and '.join(SERVERS[k] for k in sorted(owed))}" if ready else ""))
        if never:
            said.append(f"Foundry Client does not manage {' and '.join(SERVERS[k] for k in sorted(never))}, so sessions "
                        "there do not get it (when it does, switch the setting off and on again)")
        if tracks:
            said.append(f"the config of a track is still to be changed ({', '.join(sorted(tracks))})")
        why = "; ".join(said)[:300]
    had = status(c, P).get("files") or []
    done = not on and not why
    _say(c, P, on=bool(ready), why=why, waits=waits, files=[] if done else sorted({*had, *files}), owed=owed,
         tracks=tracks, made={} if done else made, kinds=kinds, ready=ready, never=sorted(never))


def _reloads(c, P, owed: dict, which: set, on: bool) -> tuple:
    """Asks for the reloads still owed, again after a while when Foundry Client gave one up; takes
    out of `owed` what it reports as done, and what it does not manage. (What one waits for, without
    the client's numbers: each change of it sends the Memory page's state again; those not managed.)"""
    from . import client_requests
    waits, never = "", set()
    for kind in sorted(which):
        o = owed[kind]
        state, said = client_requests.answer(c.state_dir, kind, P.id, o["at"]) if o["at"] else ("", "")
        if state in ("done", "never"):
            del owed[kind]
            never |= {kind} if state == "never" else set()
            continue
        if not state and c.clock() - o["at"] >= (min(AGAIN_S * 2 ** (o["n"] - 1), AGAIN_MOST_S) if o["n"] else 0):
            o.update(at=c.clock(), n=min(o["n"] + 1, 9))
            client_requests.request(c.state_dir, kind, P.id, f"the search for sessions was switched {'on' if on else 'off'}",
                                    detail={"file": o["file"]}, store=c.store, clock=c.clock)
        waits = waits or ("Foundry Client waits until no session works" if said.startswith("waiting") else
                          re.sub(r"\s*\d+", "", said))
    return waits[:200], never


def _live(c, P) -> list:
    """The live tracks on this machine: each has a config of its own, made from the main one."""
    if getattr(c, "tracks", None) is None:
        return []
    out = []
    for r in c.store.q("SELECT name FROM tracks WHERE project_id=? AND state IN ('planned','running','merging')", (P.id,)):
        row = c.store.track(P.id, r["name"]) or {}
        if row and not (row.get("data") or {}).get("host"):       # a lane on another computer has no such search
            out.append(row)
    return out


def _tracks(c, P, names: dict, on: bool) -> dict:
    """The configs of these tracks are written again; {name: {"n": tries, "at"}} of those that could not be.
    A track manager that cannot write one says so in an event only, so the file is looked at."""
    left = {}
    for row in _live(c, P) if names else ():
        name = row["name"]
        if name not in names:
            continue
        n, at = names[name]["n"], names[name]["at"]
        if n and c.clock() - at < min(EVERY_S * 2 ** (n - 1), AGAIN_MOST_S):
            left[name] = names[name]
            continue
        try:
            new = c.tracks.config_again(c.tracks.main_of(P), row)
            path = str((new.get("data") or {}).get("kilo_config") or "")
            have = jsonc.get(jsonc.parse(_text(path)), ("mcp", SERVER)) if path else None
            if have != (block(c.store.path, P.id, str(new.get("worktree") or "")) if on else None):
                raise OSError("its config was not written")
        except Exception as e:                                    # noqa: BLE001
            c.log(f"{P.id}: track {name}: {type(e).__name__}: {e}"[:300])
            left[name] = {"n": min(n + 1, 9), "at": c.clock()}
    return left


def _ready(c, P, st: dict) -> bool:
    """Has the server this project's builders run on read its config, and this track got its own?"""
    of = getattr(P.client, "for_role", None)
    name = str(getattr(of("implementer") if callable(of) else P.client, "name", ""))
    kind = "reload_opencode" if name.startswith("opencode") else "reload_kilo"
    kinds = st.get("kinds") or []
    kind = kind if kind in kinds or len(kinds) != 1 else kinds[0]
    tm = getattr(c, "tracks", None)
    return kind in (st.get("ready") or []) and not (tm and tm.track_name(P) in (st.get("tracks") or {}))


def rules(c, P, role: str, builds: bool) -> list:
    """What a new session's own rules say of it, last of all its rules; [] while the project has no
    such search. Everybody is denied it by name while a config has it, and until the reload is done."""
    on, st = enabled(P), status(c, P)
    if not on and not (st.get("files") or st.get("owed")):
        return []
    from .adapters.laneclient import lane_host_meta
    if role == "implementer" and builds and on and not lane_host_meta(P) and _ready(c, P, st):
        return [{"permission": NAME, "pattern": "*", "action": "allow"}]
    return [{"permission": DENY, "pattern": "*", "action": "deny"}]
