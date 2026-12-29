"""A session model's context window, and the thresholds relative to it (2026-10-27).

Victor: "we are allowing 262k context and output reserve is currently at 32768". Every
context threshold is a share of the session model's USABLE window (context minus the
output reserve), read from the Kilo config the session runs with
(provider.<id>.models.<persona>.limit {context, output}):

  coordinator handoff   [automation] context_ceiling_pct (95)
  handoff lane          [lanes.handoff] context_pct (90)
  session zones         Amber 0.75, Red 0.90 (written for the project's checkpoint tool)
  running-session stop  min(Red, usable - 24k): the coordinator stops a BUSY session there,
                        asks it to commit and report, then hands off (engine _context_guard)

The file is what the coding client itself runs with, so the thresholds are read from the
file. The file follows the router (`follow_router`, v0.181.388): before a session starts, the
persona's `limit` in the project's config is set to what the router serves when the two
differ. Nothing else writes that value, so an older one is never put back. (A config that said
200,000 while the router served far more made sessions hand off every few minutes.)

A fixed number (context_ceiling_tokens, context_threshold) is used only when the window
is unknown. The local Qwen persona (262,144 / 32,768) has 229,376 usable tokens: handoff
~217.9k, Amber ~172k, Red ~206k. A 200k Claude persona (200,000 / 8,192): 191,808 usable,
handoff ~182k, Amber ~144k, Red ~173k.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

AMBER = 0.75
RED = 0.90
FILE = os.path.join(".plan", "tmp", "context_window.json")


def model_limits(P, persona: str) -> Optional[tuple[int, int]]:
    """(context, output) of `persona` in the project's Kilo config (then the global one),
    or None when no config names it."""
    if not persona:
        return None
    from foundry_automation import jsonc
    from foundry_automation import service_map as SM
    from .kilo_config import kilo_path
    paths = []
    try:
        paths.append(kilo_path(P.profile))
    except Exception:                                             # noqa: BLE001
        pass
    paths += list(SM.global_kilo_paths())
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                data = jsonc.parse(f.read())
        except (OSError, ValueError, jsonc.JsoncError):
            continue
        for prov in ((data or {}).get("provider") or {}).values():
            m = ((prov or {}).get("models") or {}).get(persona) if isinstance(prov, dict) else None
            lim = (m or {}).get("limit") if isinstance(m, dict) else None
            if isinstance(lim, dict) and lim.get("context"):
                try:
                    return int(lim["context"]), int(lim.get("output") or 0)
                except (TypeError, ValueError):
                    return None
    return None


ROUTER_CACHE_S = 600.0
_ROUTER: dict = {}             # (project id, persona) -> (asked at, limits or None)


def router_limits(P, persona: str, clock=time.time) -> Optional[dict]:
    """{context, output} of `persona` as the router serves it, asked at most every ten
    minutes. None: no router, an older router, or it knows no window."""
    foundry = getattr(P, "foundry", None)
    fn = getattr(foundry, "persona_limits", None)
    if not persona or not callable(fn):
        return None
    key, now = (getattr(P, "id", ""), persona), clock()
    hit = _ROUTER.get(key)
    if hit and now - hit[0] < ROUTER_CACHE_S:
        return hit[1]
    try:
        lim = fn(persona)
    except Exception:                                             # noqa: BLE001 (the file stands)
        return hit[1] if hit else None
    lim = lim if isinstance(lim, dict) and int(lim.get("context") or 0) > 0 else None
    _ROUTER[key] = (now, lim)
    return lim


def follow_router(P, persona: str, clock=time.time) -> Optional[dict]:
    """Set the persona's `limit` in the project's coding-client config to what the router
    serves, when the file names the persona and the two differ. Returns {"path", "context":
    [old, new], "output": [old, new]} when the file was written, else None. Everything
    outside that `limit` stays as it is, comments included. The output cap is changed only
    when the router gives one."""
    lim = router_limits(P, persona, clock)
    if not lim:
        return None
    from foundry_automation import jsonc
    from .kilo_config import kilo_path
    try:
        path = kilo_path(P.profile)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        data = jsonc.parse(text)
    except (OSError, ValueError, jsonc.JsoncError):
        return None
    new, was = text, None
    for prov, block in ((data or {}).get("provider") or {}).items():
        m = ((block or {}).get("models") or {}).get(persona) if isinstance(block, dict) else None
        old = (m or {}).get("limit") if isinstance(m, dict) else None
        if not isinstance(old, dict):
            continue                                # the file sets no limit here: none is added
        want = {**old, "context": int(lim["context"])}
        if int(lim.get("output") or 0) > 0:
            want["output"] = int(lim["output"])
        if want == old:
            continue
        new = jsonc.replace_value(new, ("provider", prov, "models", persona, "limit"), want)
        was = was or {"path": path, "context": [old.get("context"), want["context"]],
                      "output": [old.get("output"), want.get("output")]}
    if was is None or new == text:
        return None
    jsonc.parse(new)                                # never write a file that does not read back
    tmp = path + ".limits.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):                     # the replace did not happen: leave nothing
            try:
                os.remove(tmp)
            except OSError:
                pass
    return was


def usable(P, persona: str, moved: Optional[dict] = None) -> Optional[int]:
    """`moved`: the model a session was passed on to while its own provider is stopped
    (usage_hold.moved); `holds` = how long a conversation that one can go on with. The smaller of
    the two counts: a session that went on with a smaller model is asked to finish in time."""
    lim = model_limits(P, persona)
    holds = int((moved or {}).get("holds") or 0)
    if not lim:
        return holds or None
    ctx, out = lim
    own = max(0, ctx - out)
    return (min(own, holds) if holds and own else own or holds) or None


def ceiling(P, persona: str, moved: Optional[dict] = None) -> int:
    """The handoff ceiling for a session of `persona`: context_ceiling_pct of its usable
    window, else the fixed context_ceiling_tokens (0 = off)."""
    from .automation import get as auto_get
    fixed = int(auto_get(P, "context_ceiling_tokens") or 0)
    if not fixed:
        return 0                                   # handoff turned off
    try:
        ratio = int(auto_get(P, "context_ceiling_pct") or 0) / 100.0
    except (KeyError, TypeError, ValueError):
        ratio = 0.0
    u = usable(P, persona, moved) if ratio > 0 else None
    return int(u * ratio) if u else fixed


WRAPUP_MARGIN = 24000      # one large tool result (a Studio call returned ~22k tokens)
HARD_MARGIN = 6000         # past this, a still-running session is stopped outright


_GUARD_NOTE = re.compile(r"context guard: ~(\d+(?:\.\d+)?)k tokens would overflow")


def guard_size(transcript: list) -> Optional[int]:
    """The real history size the router's context guard reported in a recent message
    ("context guard: ~203k tokens would overflow ..."), or None. 2026-11-09 NW-1a: the
    router trimmed every turn and reported only the trimmed size, so the token counts
    never reached the handoff line while the real history was ~203k."""
    best = None
    for m in transcript or []:
        for p in (m or {}).get("parts") or []:
            t = (p or {}).get("text") or ""
            if "context guard" not in t:
                continue
            for hit in _GUARD_NOTE.finditer(t):
                n = int(float(hit.group(1)) * 1000)
                best = n if best is None else max(best, n)
    return best


def context_of(transcript: list, guard_notes: bool = True) -> Optional[int]:
    """The context of the session's latest assistant turn (input + cache read/write),
    from a Kilo transcript (GET /session/{id}/message), or None. A router context-guard
    note in the same messages (the real size before its trim) wins when it is larger;
    guard_notes=False reads the reported counts only (the wrap-up's hard stop)."""
    guard = guard_size(transcript) if guard_notes else None
    seen = _reported_context(transcript)
    if guard and (seen is None or guard > seen):
        return guard
    return seen


def _reported(transcript: list) -> list[int]:
    """The reported sizes of the assistant turns, the newest first."""
    out = []
    for m in reversed(transcript or []):
        info = (m or {}).get("info") or {}
        if info.get("role") != "assistant":
            continue
        tk = info.get("tokens") or {}
        cache = tk.get("cache") or {}
        n = int(tk.get("input") or 0) + int(cache.get("read") or 0) + int(cache.get("write") or 0)
        if n:
            out.append(n)
    return out


def _reported_context(transcript: list) -> Optional[int]:
    return next(iter(_reported(transcript)), None)


SUDDEN = 1.5


def sudden(transcript: list, whole=None) -> bool:
    """Is the newest reading far above the turn before it (v0.181.406)? A server that makes two
    calls inside one reports their sum, and that one figure must not stop a session. The next
    turn's reading decides: a conversation that really grew is as big there. The router's own
    context guard measures by itself, so its word counts at once. `whole` = where the turn
    before is looked up when the newest messages do not hold it."""
    seen = _reported(transcript)
    if len(seen) == 1 and whole is not None:
        try:
            seen = _reported(whole())
        except Exception:                                         # noqa: BLE001
            return False
    if len(seen) < 2 or seen[0] <= SUDDEN * seen[1]:
        return False
    return (guard_size(transcript) or 0) <= SUDDEN * seen[1]


def wrapup(P, persona: str, moved: Optional[dict] = None) -> int:
    """Where a RUNNING session is stopped and asked to commit and report (0 = unknown
    window): the Red zone, but never closer than WRAPUP_MARGIN to the usable window.
    The idle-only ceiling alone let GF-GATE1 (2026-10-27) go 207k -> 230k in one Studio
    call and die in Kilo's compaction with two hours of uncommitted work."""
    u = usable(P, persona, moved)
    if not u:
        return 0
    try:
        margin = int(P.profile.limit("context_wrapup_margin_tokens", WRAPUP_MARGIN))
    except (AttributeError, TypeError, ValueError):
        margin = WRAPUP_MARGIN
    return max(1, min(int(u * RED), u - margin))


def hard_stop(P, persona: str, moved: Optional[dict] = None) -> int:
    u = usable(P, persona, moved)
    return max(1, u - HARD_MARGIN) if u else 0


# How the message starts that asks a working session to finish (v0.181.415), and how long
# the step it is in may still take before the session is stopped after all.
ASK = "The coordinator asks this session to finish now:"
STEP_S = 10 * 60


def _reply(m) -> bool:
    """A reply of the model that works: the server's own summary of the conversation is none."""
    from .adapters.oc1 import _is_compaction
    return ((m or {}).get("info") or {}).get("role") == "assistant" and not _is_compaction(m)


def taken(client, session_id: str, directory: str) -> bool:
    """Has the session begun a step that read the ASK message? Sent while a step runs, it
    joins the conversation at once and is read when that step has ended (measured on Kilo
    7.8 and OpenCode 2.3): an assistant message after it means it was read."""
    def after(msgs) -> Optional[bool]:
        for i in range(len(msgs or []) - 1, -1, -1):
            m = msgs[i] or {}
            if (m.get("info") or {}).get("role") == "user" and any(
                    ASK in str(p.get("text") or "") for p in m.get("parts") or []):
                return any(_reply(x) for x in msgs[i + 1:])
        return None
    recent = getattr(client, "recent", None)
    got = after(recent(session_id, directory=directory, n=8)) if callable(recent) else None
    if got is None:
        got = after(client.transcript(session_id, directory=directory))
    return bool(got)


def running_model(client, session_id: str, directory: str) -> str:
    """The model a working session's newest reply names ('' = it does not say)."""
    recent = getattr(client, "recent", None)
    try:
        msgs = recent(session_id, directory=directory, n=8) if callable(recent) \
            else client.transcript(session_id, directory=directory)
    except Exception:                                             # noqa: BLE001
        return ""
    return next((str(m["info"]["modelID"]) for m in reversed(msgs or [])
                 if _reply(m) and m["info"].get("modelID")), "")


def lane_threshold(P, persona: str, lane: dict) -> int:
    """The handoff lane's threshold: lane context_pct of the usable window, else its
    fixed context_threshold."""
    fixed = int(lane.get("context_threshold") or 0)
    try:
        ratio = int(lane.get("context_pct") or 0) / 100.0
    except (TypeError, ValueError):
        ratio = 0.0
    u = usable(P, persona) if ratio > 0 else None
    return int(u * ratio) if u else fixed


def _ignored(root: str, rel: str) -> bool:
    """True when git ignores `rel` in `root` (AU ignores tmp/); a project that doesn't
    would see the file as an unrelated untracked change and fail its clean checks."""
    import subprocess
    try:
        r = subprocess.run(["git", "-C", root, "check-ignore", "-q", rel.replace(os.sep, "/")],
                           capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def write_file(P, persona: str, session_id: str = "", workspace: str = "") -> Optional[dict]:
    """<workspace>/.plan/tmp/context_window.json for the project's checkpoint tool (AU
    tools/guard/checkpoint.py): the session's window and its Amber/Red zones."""
    lim = model_limits(P, persona)
    if not lim:
        return None
    ctx, out = lim
    u = max(0, ctx - out)
    doc = {"persona": persona, "session_id": session_id, "context": ctx, "output": out,
           "usable": u, "amber": int(u * AMBER), "red": int(u * RED),
           "handoff": ceiling(P, persona), "ts": time.time()}
    root = workspace or P.profile.workspace
    path = os.path.join(root, FILE)
    if not _ignored(root, FILE):
        return None                    # never leave an untracked file in a project's tree
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
        os.replace(tmp, path)
    except OSError:
        return None
    return doc
