"""`studio_gate walk`: a play session driven one input at a time (v0.181.373).

The player walk's hands and eyes. The coordinator (walk.py) holds the list of steps and asks a
model what to do; this runner knows neither. It checks the place and the sources as a gate does,
empties the test player's saved profile, starts a play session, and then takes one input per line
on its stdin and answers each with one line on stdout, with a picture of the screen:

    FOUNDRY-WALK <run id> {"ok": true, "image": "<base64 jpeg>", "size": [1920, 1080]}

Inputs: {"do": "begin", "device": "desktop" | "phone"} (stops a session that runs, empties the
profile, starts a new one), "look", "click", "drag", "move", "scroll", "key", "text", "wait",
"end". Only what a player can do: no Luau of the caller ever runs. A closed stdin, `end`, no
input for IDLE_S or the time limit end the session, so a coordinator that is gone leaves no
playtest behind.

The profile is emptied by the game's own script (`--reset`, a Luau file read at HEAD, run in Edit
before each session): it must answer a line that starts with PROFILE EMPTY. Without it there is
no walk: a returning player's saved progress would hide what a new one sees.

On a Studio slot the same command runs inside the slot (`slots run` hands the stdin on).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import re
import sys
import threading
import time

MARK = "FOUNDRY-WALK"
SIZES = {"desktop": None, "phone": (844, 390)}       # None: the gate's own play viewport
IDLE_S = 2700.0                                      # a slow model call is no lost coordinator
KEYS = frozenset([chr(x) for x in range(65, 91)] + (       # the Enum.KeyCode names of a keyboard
    "Zero One Two Three Four Five Six Seven Eight Nine Space Return Escape Tab Backspace Delete Up Down "
    "Left Right LeftShift RightShift LeftControl RightControl LeftAlt RightAlt Comma Period Slash Minus "
    "Equals Semicolon Quote LeftBracket RightBracket BackSlash Backquote Home End PageUp PageDown Insert "
    "F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 F11 F12").split())
HOLD_S = 10.0
SETTLE_S = 0.8                                       # the screen answers an input
JPEG_QUALITY = 70
RESET_OK = "PROFILE EMPTY"


class ToolFault(ValueError):
    """Studio did not take the input or give the picture: says nothing of the game."""


def say(out, run_id: str, **kw) -> None:
    out(f"{MARK} {run_id} " + json.dumps(kw, separators=(",", ":")))


def _lines(stream) -> "queue.Queue":
    """Each stdin line, then None when it closed (read on a thread: a read cannot time out)."""
    q: queue.Queue = queue.Queue()

    def read():
        try:
            for ln in stream:
                q.put(ln)
        except (OSError, ValueError):
            pass
        q.put(None)
    threading.Thread(target=read, name="walk-stdin", daemon=True).start()
    return q


def _num(v, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not v == v:
        raise ValueError(f"{v!r} is not a number")
    return float(max(lo, min(hi, v)))


def picture(g) -> dict:
    r = g.community.call_tool("capture_screenshot", {"format": "jpeg", "quality": JPEG_QUALITY},
                              timeout=g.call_timeout)
    img = None if r["is_error"] else next((b for mime, b in r["images"] if "image" in mime), None)
    if not img:
        raise ToolFault("no picture: " + " ".join(str(r.get("text") or "").split())[:200])
    return {"image": base64.b64encode(img).decode("ascii")}


def _tool(g, name: str, args: dict) -> None:
    r = g.community.call_tool(name, args, timeout=g.call_timeout)
    bad = r["is_error"] or '"success":false' in r["text"].replace(" ", "")
    # never the input or the tool's words, which may repeat it: this log is in the checkout
    g.raw(f"walk {name}", "", "failed" if bad else "ok")
    if bad:
        raise ToolFault(f"{name}: " + ("the text was not taken" if "text" in args else
                                        " ".join(r["text"].split())[:200]))


def act(g, cmd: dict, size: tuple) -> None:
    """One input of a player."""
    do, (w, h) = cmd.get("do"), size

    def at(px="x", py="y") -> dict:
        return {"x": round(_num(cmd.get(px), 0, w - 1)), "y": round(_num(cmd.get(py), 0, h - 1))}
    if do == "look":
        return
    if do == "click":
        _tool(g, "simulate_mouse_input", {"action": "click", **at(),
                                          "button": "Right" if cmd.get("button") == "right" else "Left"})
    elif do == "move":
        _tool(g, "simulate_mouse_input", {"action": "move", **at()})
    elif do == "drag":
        b, start, stop = "Right" if cmd.get("button") == "right" else "Left", at(), at("to_x", "to_y")
        _tool(g, "simulate_mouse_input", {"action": "mouseDown", **start, "button": b})
        try:
            _tool(g, "simulate_mouse_input", {"action": "move", **stop})
        finally:
            _tool(g, "simulate_mouse_input", {"action": "mouseUp", **stop, "button": b})
    elif do == "scroll":
        _tool(g, "simulate_mouse_input", {"action": "scroll", **at(),
                                          "wheel": _num(cmd.get("amount"), -10, 10)})
    elif do == "key":
        k = str(cmd.get("key") or "")
        if k not in KEYS:
            raise ValueError(f"{k[:40]!r} is no key name (W, Space, E, Escape ...)")
        _tool(g, "simulate_keyboard_input", {"action": "tap", "keyCode": k,
                                             "duration": _num(cmd.get("seconds", 0.1), 0.05, HOLD_S)})
    elif do == "text":
        _tool(g, "simulate_keyboard_input", {"text": str(cmd.get("text") or "")[:200]})
    elif do == "wait":
        time.sleep(_num(cmd.get("seconds", 2), 0, 60))
    else:
        raise ValueError(f"unknown input {str(do)[:40]!r}")


def empty_profile(G, g, code: str) -> None:
    text, err = g.vm("edit", code, "walk: empty the profile", 90)    # never a cached module
    text = G.flatten_value(text) or ""
    if err or RESET_OK not in text:
        raise G.GateTooling("the walk's profile script did not say " + RESET_OK + ": "
                            + G.one_line(text, 300))


def begin(G, g, cmd: dict, code: str) -> tuple:
    """A fresh play session of an empty profile on this device; its viewport's size."""
    dev = cmd.get("device") if cmd.get("device") in SIZES else "desktop"
    if g._playing:
        g.stop_playtest()
    empty_profile(G, g, code)
    same = g.verify_all("walk.verify_all")           # the script ran in Edit: it changed no source
    if same["result"] != "PASS":
        raise G.stale_studio(g, same, "no walk ran")
    sink: list = []
    if not g.start_playtest(sink=sink):
        raise G.GateTooling("no play session: " + G.one_line((sink or [{}])[-1].get("detail"), 300))
    why = g.set_play_viewport(f"walk {dev}", sink, SIZES[dev])
    if why:
        raise G.GateTooling(why)
    return SIZES[dev] or G.PLAY_VIEWPORT


def loop(G, g, a, code: str, out, stdin) -> None:
    lines, end, size = _lines(stdin), time.monotonic() + max(1.0, a.max_min) * 60, None
    say(out, a.run_id, ok=True, ready=True, head=g.head)
    while True:
        left = end - time.monotonic()
        if left <= 0:
            raise G.GateTooling(f"the walk's time limit ({a.max_min:g} min) is over")
        try:
            ln = lines.get(timeout=min(IDLE_S, left))
        except queue.Empty:
            raise G.GateTooling("no input came any more") from None
        if ln is None:
            raise G.GateTooling("the coordinator is gone")
        try:
            cmd = json.loads(ln)
        except ValueError:
            cmd = {}
        if not isinstance(cmd, dict) or cmd.get("do") == "end":
            return
        g.status("walk", str(cmd.get("do") or "")[:20])     # the watchdog's sign of life
        try:
            if cmd.get("do") == "begin":
                size = begin(G, g, cmd, code)
            elif size is None:
                raise ValueError("no play session yet")
            else:
                act(g, cmd, size)
                if cmd.get("do") not in ("look", "wait"):
                    time.sleep(SETTLE_S)
            say(out, a.run_id, ok=True, size=list(size), **picture(g))
        except (ValueError, G.M.McpError) as e:
            say(out, a.run_id, ok=False, error=f"{type(e).__name__}: {e}"[:300],
                fault=isinstance(e, (ToolFault, G.M.McpError)))


def run(G, a, out=print, stdin=None, official=None, community=None, run_cmd=None) -> int:
    """G: the running studio_gate module (its globals hold the game's profile)."""
    run_cmd = run_cmd or G.default_run_cmd
    busy = G.acquire_lock(a.repo, a.sprint, "walk")
    if busy:
        say(out, a.run_id, ok=False, end=True, error=f"another runner drives Studio ({busy})")
        return 2
    held = G.studio_lock_acquire(a.sprint, f"studio_gate walk {a.run_id}")
    if held:
        G.release_lock(a.repo)
        say(out, a.run_id, ok=False, end=True, error=f"studio.lock is held: {held}")
        return 2
    g = G.Gate(a.repo, a.sprint, "walk", place=a.place, official=official, community=community,
               run_cmd=run_cmd, call_timeout=a.timeout, out=lambda *x, **k: None, run_id=a.run_id,
               sync=G.sync_mode(a))
    error = ""
    try:
        g.status("starting", "")
        g.mcp_fail_limit = 3
        rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
        g.head = (head or "").strip()
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", g.head):
            raise G.GateTooling("git rev-parse HEAD failed")
        code = G.show_at(g.repo, g.head, a.reset) if a.reset else None
        if not code:
            raise G.GateTooling(f"the walk's profile script {a.reset or '(none set)'} is not in the "
                                "game's repository at HEAD")
        g.preflight()
        st = g.official.call("get_studio_state", {}, timeout=min(g.call_timeout, 60))
        if not st.get("is_error") and G._state_mode(st.get("text") or "") == "play":
            raise G.GateTooling("Studio is in Play already: nothing was stopped")
        G.push_studio(g, g.sync)
        g.status("verify", "")
        every = g.verify_all("walk.verify_all")
        if every["result"] != "PASS":
            raise G.stale_studio(g, every, "no walk ran")
        loop(G, g, a, code, out, stdin or sys.stdin)
    except G.M.McpError as e:
        error = f"tooling: McpError: {e}"
    except Exception as e:                                        # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    finally:
        if g._playing:
            with contextlib.suppress(Exception):
                g.stop_playtest()
        with contextlib.suppress(OSError):
            with open(os.path.join(g.gate_dir, "walk.raw.log"), "w", encoding="utf-8") as f:
                f.write("".join(g._raw))
        with contextlib.suppress(Exception):
            g.status("done", "")
        g.close()
        G.studio_lock_release(a.sprint)
        G.release_lock(a.repo)
    say(out, a.run_id, ok=not error, end=True, error=error[:600])
    return 2 if error else 0
