"""The Roblox kit's studio gate runner (UI-T0; plan AU_UI_REWORK_PLAN.md section 6; moved
out of the AnimalUprising package into the Roblox kit in v0.181.304).

Game profile (Roblox game factory plan 3.4): the env prefix, the device names, the run-last
suites, the evidence folder and the lock dir come from apply_profile(). Imported as
foundry_coordinator.projects.roblox.studio_gate it uses the generic profile (GAME_*); the old
path foundry_coordinator.projects.animaluprising.studio_gate is the same module with AU's
profile applied (AU_*, S46 last, docs/evidence/UI-v3/<ID>). A game.toml in --repo, then the
--env-prefix / --devices / --run-last / --evidence-folder / --lock-dir flags, override it.


One command per sprint replaces the printed CALL plan a model used to execute by
hand: host checks (ported from tools/gate.ps1), Edit-mode story captures at the
five AU_* device sizes with UiLayoutCheck lines, wiring/focus/touch checks the
sprint plan declares, the affected regression (GateRunner.run's CALL plan executed
by this script, bridge + DYNARG + tightBefore handled), GateRunner.tally, a console
error check, then one verdict JSON and one evidence summary block.

Usage (any cwd; --repo is the game's checkout):
  py -m foundry_coordinator.projects.animaluprising.studio_gate --repo C:\\Roblox\\AnimalUprising <cmd>
    doctor                                   preflight; exit 0 ready / 2 not ready (prints fixes)
    stories  --sprint ID [--story NAME ...]  Edit-mode stories only (fast loop)
    sprint   --sprint ID --files a,b [--selection SEL] [--tier B] [--background]
    regression --selection ui|full|S45,S46 [--sprint ID] [--background]
    calls    --sprint ID --suites a,b --regression none|full|subset:ui|S45,S46 [--tier A]
             [--rerun failed|affected|all] [--budget-min N] [--group-min 10] [--background]
             [--dry-run]   the session gate's Studio half (needs gate.ps1's host half PASS at
             HEAD): writes docs/progress/<ID>_studio_lines.txt for gate.ps1 -Finish
    bots     --sprint ID --runs-file runs.json [--run-min 75] [--block-min N] [--poll-s 45]
             a block of bot matches (BotRunner.RunMatch), each in a fresh play session:
             reports to docs/progress/PT_REPORTS/, one line per run in
             docs/progress/<ID>_bot_matches.txt (docs/STUDIO_GATE.md "Bot matches")
    status   --sprint ID [--wait MINUTES]    read status.json / latest.json (--wait blocks <= 9 min)
    push     [--dry-run] [--adopt-clean]     studio_sync = mcp_push by hand: push the scripts
                                             committed at HEAD into Studio (only what differs);
                                             --adopt-clean (once, after leaving Rojo) also
                                             deletes untagged scripts HEAD no longer maps
  --sync rojo|mcp_push|manual (before the command; default rojo, never from the environment):
    how Studio gets HEAD. mcp_push pushes before every Studio step and its pre-play verify;
    manual and mcp_push never wait for or point at Rojo (docs/STUDIO_GATE.md "Studio sync modes")
Exit codes: 0 PASS, 1 FAIL, 2 not ready / tooling error / still running. The last
printed line is `GATE <ID> PASS|FAIL` (status while running: `GATE <ID> RUNNING ...`).

Outputs (AU repo, git-ignored under tmp/): .plan/tmp/gate/<ID>/<head12>.<mode>.json (+
<head12>.<mode>.raw.log with every payload and raw output), latest.json, latest/<mode>.json,
status.json; .plan/tmp/gate/runner.lock while a runner drives Studio (a second one exits 2);
captures under docs/evidence/UI-v3/<ID>/; sprint mode appends ONE block to
docs/progress/<ID>_EVIDENCE_RAW.log in the gate.ps1 -Finish shape (GATE RUN, PASS: GATE HEAD,
=== GATE FINISH ===, VERDICT lines, 'GATE <ID> PASS|FAIL'). --run-id (or env
FOUNDRY_GATE_RUN_ID) is written into the verdict so a caller can tell its own run.

Regression: every suite runs in its OWN fresh solo playtest (boot CALL 1-2 re-run and
required PASS in each), bridge suites always alone; RegressionIndex entry fields read here:
isolation = "shared" (opt out), setup = {"server.<expr>", ...} (after the boot gate),
waits = {[stepIdx] = seconds}, rerunAfter = {"S48"}, runLast = true (S46 always last); a
suite whose run hit only tool errors is retried once in a fresh playtest. Results stay keyed
by the original CALL numbers for GateRunner.tally.

Sprint plan file docs/progress/<ID>_gate.json, read from HEAD (all keys optional):
  {"schema": 1,
   "stories":  [{"name": "Hud.normal", "module": "ReplicatedStorage.TestLib.SampleStory",
                 "fixture": {...}, "sizes": ["1920x1080", ...]}],
   "wiring":   [{"id": "hud.snapshot", "vm": "server|client|edit", "code": "return ...",
                 "expect": "PASS: W1", "tightBefore": false}],
   "touch":    [same shape as wiring],
   "focus":    ["PanelName" | {"id": "x", "story": "Hud.normal"} | {"id": "x", "panel": "HudV3"}],
   "files":    ["src/client/UI/v3/Hud.lua"],
   "selection": "ui"}
Fail closed everywhere: UNKNOWN (tool error, timeout, unparsable output) never counts as PASS.
"""

from __future__ import annotations
import foundry_platform as _plat

import argparse
import base64
import collections
import contextlib
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Callable, Optional

from ... import evidence_images
from ... import gate_results as GR
from ... import mcp_stdio as M
from . import place_rule as PR

MODULE = "foundry_coordinator.projects.roblox.studio_gate"
GENERIC_MODULE = MODULE
AU_MODULE = "foundry_coordinator.projects.animaluprising.studio_gate"
DEVICE_SIZES = ((1920, 1080), (1366, 768), (1024, 768), (844, 390), (390, 844))
ENV_PREFIX = "GAME"
DEVICES = [(f"{ENV_PREFIX}_{w}x{h}", w, h) for w, h in DEVICE_SIZES]
SIZE_NAMES = [f"{w}x{h}" for _, w, h in DEVICES]
DESKTOP_DEVICE = DEVICES[0][0]
EVIDENCE_FOLDER = "docs/evidence/{task}"
PICTURE_EXT = ".png"              # a story's picture; game.toml [gate] picture_format = "webp" (new games have it)
LOCK_ENV = ("GAME_LOCK_DIR",)
LOCK_DEFAULT = ""                 # "" = <source root>/_scratch/<project id> (game.toml)
PROJECT_ID = ""
PLACE_WORD = "the game's"
# v0.181.367: which places the gate may write to and play (place_rule.py)
PLACE_TEST_ONLY = True            # AU: False (restored place files; only LIVE is refused)
PLACE_IDS = ""                    # --place-ids: the project's TEST, LIVE and never ids
PLACE_RETRY_S = 2.0               # Studio busy (a play transition): asked once more after this
PLACE_WAIT_S = 30.0               # ... and before a playtest for this long (a play still ending)
UI_SHARED_FILES = {"src/shared/Config/Strings.lua", "src/shared/Config/Ui.lua"}
REMOTES_FILE = "src/shared/Net/Remotes.lua"
# Bridges that must NOT get the runner's ServiceLoader re-boot. S11_5_boot_check: the boot
# gate itself, never manufacture a boot (§21). S20_check: its runbook runs it against the
# eval thread's never-booted require cache (it never boots itself; GF-FX3b baseline 7/0); a
# re-booted service set has no generated map, so EnemyService:Spawn dies in
# MapService:GetBackbone ("call Generate first", GF-GATE1 full run 2026-10-28).
NO_REBOOT_BRIDGE = {"S11_5_boot_check", "S20_check"}
# Values a bridge suite's runbook says the runner hands over on _G in the SAME Server VM right
# before requiring it, read from HEAD (stem -> {_G key: repo path}). S33 W3 scans
# AbilityService's source, which a Server VM may not read (RegressionIndex S33 notes).
BRIDGE_HANDOFFS = {"S33_check": {"S33_ABILITY_SOURCE": "src/server/Services/AbilityService.lua"}}
BRIDGE_LIMIT = "UNKNOWN: GATE bridge not runner-executable"
# The regression lane's play viewport (UI_01 c21a-c25a, GF_UI1 fixtures("1920x1080")) and
# AU's recipe for it (RegressionIndex GF_UI1 notes, ENVIRONMENT.md "The five sizes"): the
# device-simulator resolution override on the PLAY client, settle >= 1.2 s, re-read.
PLAY_VIEWPORT = (1920, 1080)
VIEWPORT_TOLERANCE_PX = 2
# set_device_simulator devices tried in order (Studio builds list different ones)
PLAY_DEVICES = ("average_laptop", "average_windows", "hd_1080")
VIEWPORT_SETTLE_S = 1.2
DEFAULT_ROJO_PORT = 34872
PUSH_BRIDGE_PORT = 34873
WAIT_MAX_MINUTES = 9.0
WAIT_DEFAULT_MINUTES = 8.0
RESULTS = ("PASS", "FAIL", "SKIP", "UNKNOWN")
SETTLE_S = 1.5                   # after a playtest has a player (triage 2026-10-20, item 7)
TIGHT_GAP_MS = 500               # a tightBefore pair further apart than this is UNKNOWN
RUN_LAST: set = set()            # AU: {"S46"} (no teardown: quiesces the match; run it last)
LOCK_NAME = "runner.lock"        # .plan/tmp/gate/runner.lock: one runner drives Studio
SAFE_PATH_RE = re.compile(r"[A-Za-z0-9_./\-]+")
STORY_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
CREATE_NO_WINDOW = M.CREATE_NO_WINDOW
_NO_WINDOW = _plat.no_window_kw()

# The edit VM keeps a required ModuleScript's result for the Studio session, so a step
# that requires a check module after its source changed ran the old code (2026-11-08:
# VR-AS16's gate kept the old vulture target after the check was updated; a renamed copy
# passed). Edit-VM steps get a `require` that loads a fresh clone whenever the module's
# Source has changed, and keeps the loaded result while it has not (state shared between
# steps still works). Modules those modules require use the normal require.
FRESH_REQUIRE_PRELUDE = """local __au_require = require
local __au_fresh = _G.__au_gate_fresh or {}
_G.__au_gate_fresh = __au_fresh
local function require(m)
\tif typeof(m) == "Instance" and m:IsA("ModuleScript") then
\t\tlocal ok, src = pcall(function() return m.Source end)
\t\tif ok then
\t\t\tlocal hit = __au_fresh[m]
\t\t\tif hit and hit.src == src then return hit.result end
\t\t\tif hit and hit.clone then pcall(function() hit.clone:Destroy() end) end
\t\t\tlocal c = m:Clone()
\t\t\tc.Archivable = false
\t\t\tc.Name = m.Name .. "__gatefresh"
\t\t\tc.Parent = m.Parent
\t\t\tlocal result = __au_require(c)
\t\t\t__au_fresh[m] = {src = src, clone = c, result = result}
\t\t\treturn result
\t\tend
\tend
\treturn __au_require(m)
end
"""
_REQUIRE_RE = re.compile(r"\brequire\s*\(")


def fresh_require(code: str) -> str:
    """Edit-VM step code with the fresh-require prelude (code without `require(` as is)."""
    if not _REQUIRE_RE.search(code or ""):
        return code
    return FRESH_REQUIRE_PRELUDE + "do\n" + code + "\nend"


CALL_RE = re.compile(r"^CALL (\d+) \[vm=(\w+)\] (.*?) :: (.*)$")
NOTE_TIGHT_RE = re.compile(r"^NOTE (\S+): CALL (\d+) must be issued back-to-back with CALL (\d+)")
NOTE_DYN_RE = re.compile(r"^NOTE (\S+): CALL (\d+) is DYNARG")
TOKEN_RE = re.compile(r"<([A-Za-z0-9_]+)>")
SUITE_RE = re.compile(r"^SUITE (\S+) pass=(\d+) fail=(\d+) expect=(\S+) designedFails=(\d+) VERDICT (PASS|FAIL|SKIP)")
VERIFY_RE = re.compile(r"VERIFY matched=(\d+)/(\d+) mismatched=(\d+) unresolved=(\d+)")
HASH_RE = re.compile(r"^HASH_FNV (\d+) files at [0-9a-f]+ PASS$")
CONSOLE_ERR_RE = re.compile(
    r"(Stack Begin|^\s*\[?(?:error|ERROR)\]?[:\s]|^\s*\S+:\d+: |attempt to (?:index|call|perform|compare|concatenate)"
    r"|is not a valid member of|Requested module experienced an error)")
# A suite's own FAIL line saying the leg needs a session shape the runner did not give it
# (S03 C4/C5, S06 C5, S09 C6 in the Edit VM, S43 without a 2nd client): not a product FAIL.
CAPABILITY_RE = re.compile(
    r"needs? an? \d-(?:client|player) playtest|needs? an? (?:Studio )?PLAY session"
    r"|run in a Studio PLAY session|verified in (?:a )?play session|needs a live client", re.I)
# A step's own Luau raised inside a live eval (robloxstudio-mcp envelope `error`, e.g.
# "ERROR: ServerScriptService.Server.Services.MatchService:437: ..."): the step RAN and
# crashed - a suite/product FAIL, not a tool error (UI_03a/04a/05a/V1, 2026-10-28).
LUAU_RAISE_RE = re.compile(r"^ERROR: (?!.*no player in world)[^\n:]+:\d+: ", re.M)


# ---- small pure helpers ----------------------------------------------------------
def host_port_open(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


STUDIO_MODAL_TITLE = "Lighting Technology Migration"
XDOTOOL_TIMEOUT_S = 5.0
MODAL_SETTLE_S = 0.5


def hide_studio_modal() -> tuple:
    """(windows hidden, "" or why the modal may still cover the viewport). Studio's native
    Lighting Technology Migration window sits over the game view in a slot's screenshots. Only
    on Linux with xdotool (the slot container); elsewhere a no-op. Unmapped, never closed:
    closing a window of Studio's process could close Studio."""
    tool = shutil.which("xdotool") if _plat.is_linux(sys) else None
    if not tool:
        return 0, ""

    def run(*args):
        return subprocess.run([tool, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=XDOTOOL_TIMEOUT_S, **_NO_WINDOW)

    def search() -> list:
        p = run("search", "--onlyvisible", "--name", f"^{STUDIO_MODAL_TITLE}$")
        ids, err = (p.stdout or "").split(), (p.stderr or "").strip()
        if p.returncode == 1 and not ids and not err:
            return []                             # xdotool's "no window matches"
        if p.returncode or not all(re.fullmatch(r"[0-9]+", i) for i in ids):
            raise RuntimeError(f"xdotool search exit {p.returncode}: {one_line(err or p.stdout)}")
        return ids

    try:
        ids = search()
        if not ids:
            return 0, ""
        for wid in ids:
            p = run("windowunmap", wid)
            if p.returncode:
                raise RuntimeError(f"xdotool windowunmap {wid} exit {p.returncode}: "
                                   f"{one_line(p.stderr)}")
        time.sleep(MODAL_SETTLE_S)
        left = search()
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return 0, one_line(f"{type(e).__name__}: {e}", 300)
    if left:
        return 0, f"still visible after xdotool windowunmap: {' '.join(left)}"
    return len(ids), ""


def strip_luau_comments(src: str) -> str:
    src = re.sub(r"--\[(=*)\[.*?\]\1\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


def bridge_limits(src: str, port_open: Optional[Callable] = None) -> Optional[str]:
    """Why the runner cannot run this bridge suite as its header runbook says, or None.
    Never a FAIL: these become UNKNOWN with the reason (GF-GATE1 full run 2026-10-28)."""
    port_open = port_open or host_port_open
    code = strip_luau_comments(src)
    if re.search(r"\bio\.(?:read|open|file)\s*\(", code):
        return ("it reads the host filesystem through io.* - Studio has no io library and the "
                "runner sends only the check file from HEAD (run it with its host io shim per its header)")
    tool = re.search(r"tools[/\\][\w./\\-]+\.py", src)
    for p in sorted({int(x) for x in re.findall(r"127\.0\.0\.1:(\d{2,5})", code)}):
        if not port_open(p):
            return (f"it needs a host runner on 127.0.0.1:{p} "
                    f"({tool.group(0) if tool else 'named in its header'}) and nothing listens there")
    return None


def capability_gaps(text: str) -> list:
    """The suite's FAIL lines when EVERY one of them says the leg needs a session shape the
    runner did not give it (a 2nd client, a play session with an armed relay); else []."""
    fails = [ln.strip() for ln in str(text or "").splitlines()
             if ln.strip().startswith("FAIL: ") and not ln.strip().startswith("FAIL: GATE")]
    return fails if fails and all(CAPABILITY_RE.search(ln) for ln in fails) else []


def luau_long(s: str) -> str:
    """A Luau long-bracket literal holding s exactly (leading newline protected)."""
    s = str(s)
    n = 0
    while ("]" + "=" * n + "]") in s or s.endswith("]" + "=" * n):
        n += 1
    eq = "=" * n
    return f"[{eq}[\n{s}]{eq}]"


def luau_value(v) -> str:
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and v != v or v in (float("inf"), float("-inf")):
            raise ValueError("no Luau literal for a non-finite number")     # nan/inf -> nil
        return repr(v)
    if isinstance(v, str):
        return luau_long(v)
    if isinstance(v, (list, tuple)):
        return "{" + ", ".join(luau_value(x) for x in v) + "}"
    if isinstance(v, dict):
        parts = []
        for k, x in v.items():
            key = f"[{k}]" if isinstance(k, int) else f"[ {luau_long(str(k))} ]"   # "[ [[" never lexes as "[[["
            parts.append(f"{key} = {luau_value(x)}")
        return "{" + ", ".join(parts) + "}"
    raise TypeError(f"no Luau literal for {type(v).__name__}")


CAPTURE_SIZE_MIN, CAPTURE_SIZE_MAX = 320, 3840


def capture_size(relp: str, rest: str = "") -> Optional[tuple]:
    """The size a CAPTURE_READY frame asks for: `viewport=WxH` on its line, else a `_WxH`
    file-name suffix (lunchbox_390x844.png); None when it names none or an absurd one."""
    m = re.search(r"\bviewport=(\d{3,4})x(\d{3,4})\b", rest or "", re.I) or \
        re.search(r"_(\d{3,4})x(\d{3,4})\.(?:png|jpe?g|webp)$", relp or "", re.I)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    ok = all(CAPTURE_SIZE_MIN <= v <= CAPTURE_SIZE_MAX for v in (w, h))
    return (w, h) if ok else None


def plan_files(plan_text: str) -> list:
    """The backticked paths of a plan's `## Files this sprint may change` section, parsed as
    AnimalUprising's tools/guard/done_check.py plan_files does: the bullet's leading run of
    backticked paths counts, later backticks are prose."""
    entries, on = [], False
    for line in (plan_text or "").splitlines():
        s = line.strip()
        if re.match(r"^#{2,4}\s+Files this sprint may change", s, re.I):
            on = True
            continue
        if on and s.startswith("#"):
            break
        if on:
            m = re.match(r"^[-*]\s+((?:`[^`]+`\s*(?:,|\+|&|and)?\s*)+)", s)
            if m:
                for p in re.findall(r"`([^`]+)`", m.group(1)):
                    entries.append(p.strip())
    return entries


def glob_regex(pat: str):
    """A path glob as a regex: `**` any depth (`**/` also none), `*` and `?` within one part."""
    out, i = [], 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def plan_capture_glob(plan_text: str, relp: str) -> Optional[str]:
    """2026-11-30 FIN-6s2: the image glob of the sprint's own plan (`## Files this sprint may
    change`, under docs/evidence/, ending .png/.jpg/.jpeg/.webp) that a capture path matches, or
    None; a `*.png` glob also takes .webp frames, as an approval rule's does (profile._frame_globs). A sprint that re-shoots another sprint's frames (VIS-1a/b/c, whose paths the test
    library fixes) lists those folders' images; only those are let through."""
    parts = relp.split("/")
    if ".." in parts or "." in parts or not relp.startswith("docs/evidence/") \
            or not re.search(r"\.(?:png|jpe?g|webp)$", relp, re.I):
        return None
    for g in plan_files(plan_text):
        g = g.replace("\\", "/")
        if (not g.startswith("docs/evidence/") or ".." in g.split("/")
                or not re.search(r"\.(?:png|jpe?g|webp)$", g, re.I)):
            continue
        if glob_regex(g).match(relp) or (g.lower().endswith("*.png") and relp.lower().endswith(".webp")
                                         and glob_regex(g[:-4] + relp[-5:]).match(relp)):
            return g
    return None


def png_size(data: bytes) -> Optional[tuple]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return None


def extract_json(text: str):
    """The JSON object a Luau snippet returned (tolerates prints/prefixes around it)."""
    text = text or ""
    for cand in [text.strip()] + [ln.strip() for ln in reversed(text.splitlines())]:
        if cand.startswith("{") or cand.startswith("["):
            try:
                return json.loads(cand)
            except ValueError:
                pass
    a, b = text.find("{"), text.rfind("}")
    if 0 <= a < b:
        try:
            return json.loads(text[a:b + 1])
        except ValueError:
            pass
    return None


def safe_id(s: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", s or ""):
        raise SystemExit(f"bad sprint id {s!r} (letters, digits, . _ - only)")
    return s


def check(cid: str, result: str, detail: str = "", *, required: bool = True, artifacts=None) -> dict:
    assert result in RESULTS, result
    return {"id": cid, "result": result, "required": bool(required), "detail": str(detail)[:500],
            "artifacts": list(artifacts or [])}


def overall(checks: list, error: Optional[str] = None) -> str:
    """PASS only if every required check is PASS (UNKNOWN/SKIP on a required check fail)."""
    if error:
        return "ERROR"
    req = [c for c in checks if c.get("required")]
    if not req:
        return "FAIL"
    return "PASS" if all(c.get("result") == "PASS" for c in req) else "FAIL"


def lines_result(text: str, expect: str, tool_error: bool) -> tuple:
    """(result, detail) for a snippet check: expected PASS-line prefix present and no FAIL line."""
    if tool_error:
        return "UNKNOWN", "tool error: " + (text or "")[:200]
    lines = [ln.strip() for ln in (text or "").splitlines()]
    fails = [ln for ln in lines if ln.startswith("FAIL:")]
    if fails:
        return "FAIL", fails[0][:200]
    if expect and any(ln.startswith(expect) for ln in lines):
        return "PASS", next(ln for ln in lines if ln.startswith(expect))[:200]
    return "FAIL", f"expected line starting {expect!r} missing"


# ---- CALL plan -------------------------------------------------------------------
def parse_plan(text: str) -> dict:
    """GateRunner.run output -> {calls:[{n, vm, kind, tool, payload, tight, dynarg, file}], error, notes}.
    kind: server|client|edit (executable), bridge, skip (offstudio), manual (not executable)."""
    calls, notes, error = {}, [], None
    tight, dyn = set(), set()
    for raw in (text or "").splitlines():
        ln = raw.strip()
        if ln.startswith("FAIL: GATE regression"):
            error = ln
        m = NOTE_TIGHT_RE.match(ln)
        if m:
            tight.add(int(m.group(2)))
        m2 = NOTE_DYN_RE.match(ln)
        if m2:
            dyn.add(int(m2.group(2)))
        if ln.startswith("NOTE"):
            notes.append(ln)
            continue
        m = CALL_RE.match(ln)
        if not m:
            continue
        n, vm, tool, payload = int(m.group(1)), m.group(2), m.group(3), m.group(4)
        c = {"n": n, "vm": vm, "tool": tool, "payload": payload, "file": None, "line": ln}
        if tool.startswith("SKIP"):
            c["kind"] = "skip"
        elif tool.startswith("MANUAL (bridge)"):
            c["kind"] = "bridge"
            fm = re.search(r"\btests/([\w.\-/]+?\.luau?)\b", payload)
            c["file"] = fm.group(1) if fm else None
        elif tool.startswith("MANUAL"):
            c["kind"] = "manual"
        elif vm in ("server", "client", "edit"):
            c["kind"] = vm
        else:
            c["kind"] = "manual"
        calls[n] = c
    out = []
    for n in sorted(calls):
        c = calls[n]
        c["tight"] = n in tight
        c["dynarg"] = n in dyn
        c["tokens"] = TOKEN_RE.findall(c["payload"]) if c["dynarg"] else []
        out.append(c)
    if error is None and not out:
        error = "no CALL lines in GateRunner.run output"
    return {"calls": out, "notes": notes, "error": error}


def flatten_value(v) -> str:
    """A returned value -> raw lines. Suites return a table of lines, which arrives as a
    JSON array (community `result`/`returnValue`, often JSON-ENCODED inside a string) or,
    from the official execute_luau, as an object keyed "1","2",...; GateRunner.tally only
    counts column-0 `PASS: ` lines, so join them one per line (live run 2026-10-20: S45,
    S46 and AS_C16 tallied 0-5 of 12-23 real PASS lines without this)."""
    if v is None:
        return ""
    if isinstance(v, str):
        s = v.strip()
        if s[:1] in ("[", "{"):
            try:
                d = json.loads(s)
            except ValueError:
                return v
            if isinstance(d, list) or (isinstance(d, dict) and d and all(
                    re.fullmatch(r"\d+", str(k)) for k in d)):
                return flatten_value(d)
        return v
    if isinstance(v, list):
        return "\n".join(x if isinstance(x, str) else json.dumps(x) for x in v)
    if isinstance(v, dict):
        if v and all(re.fullmatch(r"\d+", str(k)) for k in v):
            return "\n".join(x if isinstance(x, str) else json.dumps(x)
                             for _, x in sorted(v.items(), key=lambda kv: int(kv[0])))
        return json.dumps(v)
    return json.dumps(v)


def lune_passed(rc: int, text: str, pattern: str) -> tuple:
    """(passed, its line) of a run.luau run: exit code 0 AND the runner's own summary, which is
    the last line of that form (a spec can print one too). v0.181.370: any such line passed."""
    lines = [ln for ln in str(text or "").splitlines() if re.match(pattern, ln)]
    last = lines[-1] if lines else ""
    good = bool(last) and re.match(pattern, last).group(1) == "PASS"
    if good and rc != 0:
        return False, f"exit code {rc} after: {last}"
    return good, last


def one_line(text, cap: int = 200) -> str:
    """A tool error's text as ONE line (so its printed PASS: lines can never be counted)."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:cap]


def count_lines(text: str) -> tuple:
    """GateRunner.tally's countLines: (pass, fail, captured) over column-0 lines."""
    p = f = c = 0
    for line in (str(text or "") + "\n").split("\n")[:-1]:
        line = line.rstrip("\r")
        if line.startswith("PASS: "):
            p += 1
        elif line.startswith("FAIL: "):
            f += 1
        if line[:1] and not line[:1].isspace():
            c += 1
    return p, f, c


def mirror_verdict(entry: dict, texts: list, offstudio: bool = False) -> tuple:
    """GateRunner.tally's per-suite verdict for one run of a suite -> (verdict, detail)."""
    if offstudio:
        return "SKIP", "offstudio"
    p = f = c = 0
    for t in texts:
        a, b, d = count_lines(t)
        p, f, c = p + a, f + b, c + d
    want, dfail = entry.get("expectPass"), int(entry.get("designedFails") or 0)
    if c == 0:
        return "FAIL", "no captured lines"
    if want is None:
        return "FAIL", f"expect UNKNOWN (pass={p} fail={f})"
    if p == want and f == dfail:
        return "PASS", f"pass={p} fail={f}"
    return "FAIL", f"pass={p} (want {want}), fail={f} (want {dfail})"


def _dyn_value(tok: str, raw: str) -> Optional[str]:
    """The last `tok=value` / `tok: value` / JSON `"tok": value` in raw (2026-10-27: a
    suite that returns a JSON object printed `"unitId": 77`, which the plain form
    missed). *Json tokens take a balanced JSON value up to the end of the line (or a
    JSON string holding one); scalars must be [\\w.-]+ (no trailing , or )), quoted or not."""
    val = None
    isjson = tok.lower().endswith("json")
    for m in re.finditer(r'(?<![\w"])"?' + re.escape(tok) + r'"?\s*[=:]\s*', raw or ""):
        rest = raw[m.end():].split("\n", 1)[0]
        if rest[:1] in ("{", "["):
            try:
                _, end = json.JSONDecoder().raw_decode(rest)
                val = rest[:end]
                continue
            except ValueError:
                pass
        if rest[:1] == '"':
            try:
                s, _ = json.JSONDecoder().raw_decode(rest)
            except ValueError:
                s = None
            if isinstance(s, str):
                if isjson and s.strip()[:1] in ("{", "["):
                    try:
                        json.loads(s)
                        val = s.strip()
                    except ValueError:
                        pass
                elif not isjson and re.fullmatch(r"[\w.\-]+", s):
                    val = s
            continue
        sm = re.match(r"[\w.\-]+", rest)
        if sm and not isjson:
            val = sm.group(0)
    return val


def resolve_dynarg(payload: str, tokens: list, earlier: list) -> tuple:
    """Substitute each <token> from the most recent earlier raw output (the caller
    passes only the same suite's successful earlier CALLs). A JSON value - or any
    value sitting in a quoted placeholder '<tok>' / "<tok>" - is inserted as a Luau
    long string, so quotes and \\u escapes can't break the code. Returns
    (payload, missing_tokens)."""
    missing = []
    for tok in dict.fromkeys(tokens):
        val = None
        for raw in reversed(earlier):
            val = _dyn_value(tok, raw)
            if val is not None:
                break
        if val is None:
            missing.append(tok)
            continue
        lit = luau_long(val)
        for q in ("'", '"'):
            payload = payload.replace(f"{q}<{tok}>{q}", lit)
        payload = payload.replace(f"<{tok}>", lit if val[:1] in ("{", "[") else val)
    return payload, missing


def parse_tally(text: str) -> dict:
    suites = {}
    for ln in (text or "").splitlines():
        m = SUITE_RE.match(ln.strip())
        if m:
            suites[m.group(1)] = {"verdict": m.group(6), "line": ln.strip()}
    lines = [ln.strip() for ln in (text or "").splitlines()]
    verdict = "UNKNOWN"
    if any(ln.startswith("PASS: GATE regression") for ln in lines):
        verdict = "PASS"
    if any(ln.startswith("FAIL: GATE regression") for ln in lines):
        verdict = "FAIL"
    if verdict == "UNKNOWN" and any(ln.startswith("SKIP: GATE regression") for ln in lines):
        verdict = "SKIP"                      # v0.181.376: only off-Studio suites; none ran here
    return {"suites": suites, "verdict": verdict}


# ---- RegressionIndex (pure-data Luau) -> Python -----------------------------------
class _LuauData:
    """Tiny parser for the pure-data Luau table literals RegressionIndex.lua holds."""
    # matched at a position: a slice per token copied the rest of a 1.2 MB index each time
    LONG, COMMENT = re.compile(r"\[(=*)\["), re.compile(r"--\[(=*)\[")
    NUMBER = re.compile(r"-?(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")
    NAME, KEY = re.compile(r"[A-Za-z_]\w*"), re.compile(r"([A-Za-z_]\w*)\s*=(?!=)")

    def __init__(self, s: str, pos: int = 0):
        self.s, self.i = s, pos

    def ws(self):
        s = self.s
        while self.i < len(s):
            if s[self.i].isspace():
                self.i += 1
            elif s.startswith("--", self.i):
                m = self.COMMENT.match(s, self.i)
                if m:
                    end = s.find("]" + m.group(1) + "]", self.i)
                    self.i = len(s) if end < 0 else end + len(m.group(1)) + 2
                else:
                    nl = s.find("\n", self.i)
                    self.i = len(s) if nl < 0 else nl + 1
            else:
                break

    def value(self):
        self.ws()
        s, i = self.s, self.i
        c = s[i]
        if c == "{":
            return self.table()
        if c in "\"'":
            return self.string()
        m = self.LONG.match(s, i)
        if m:
            close = "]" + m.group(1) + "]"
            end = s.find(close, i)
            if end < 0:
                raise ValueError(f"a long string is not closed at {i}")
            body = s[i + len(m.group(0)):end]
            self.i = end + len(close)
            return body[1:] if body.startswith("\n") else body
        m = self.NUMBER.match(s, i)
        if m:
            self.i += len(m.group(0))
            t = m.group(0)
            return int(t, 16) if "x" in t.lower() else (float(t) if any(x in t for x in ".eE") else int(t))
        m = self.NAME.match(s, i)
        if m:
            self.i += len(m.group(0))
            return {"true": True, "false": False, "nil": None}.get(m.group(0), m.group(0))
        raise ValueError(f"unexpected {s[i:i + 20]!r} at {i}")

    def string(self):
        s, q = self.s, self.s[self.i]
        self.i += 1
        out = []
        while s[self.i] != q:
            ch = s[self.i]
            if ch == "\\":
                nxt = s[self.i + 1]
                out.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}.get(nxt, nxt))
                self.i += 2
            else:
                out.append(ch)
                self.i += 1
        self.i += 1
        return "".join(out)

    def table(self):
        self.i += 1
        arr, obj = [], {}
        while True:
            self.ws()
            if self.s[self.i] == "}":
                self.i += 1
                break
            m = self.KEY.match(self.s, self.i)
            if m:
                self.i += len(m.group(0))
                obj[m.group(1)] = self.value()
            elif self.s[self.i] == "[" and not self.LONG.match(self.s, self.i):
                self.i += 1
                k = self.value()
                self.ws()
                self.i += 1                                    # ]
                self.ws()
                self.i += 1                                    # =
                obj[k] = self.value()
            else:
                arr.append(self.value())
            self.ws()
            if self.s[self.i] in ",;":
                self.i += 1
        return obj if obj else arr


def parse_regression_index(text: str, beside: Optional[list] = None) -> dict:
    """`beside` gets the file's other code (without its comment lines)."""
    out, spans = {"entries": [], "subsets": {}}, []
    for name in ("entries", "subsets"):
        m = re.search(r"local\s+" + name + r"\s*=\s*", text)
        if m:
            p = _LuauData(text, m.end())
            v = p.value()
            spans.append((m.end(), p.i))
            out[name] = v if v else ([] if name == "entries" else {})
    if DECLARED_RE.search(text):
        out["declared"] = True           # every check names its own PASS lines (M.EXPECTS)
    if beside is not None:
        at = 0
        for a, b in [*sorted(spans), (len(text), len(text))]:
            beside.append("\n".join(x.strip() for x in text[at:a].splitlines()
                                    if x.strip() and not x.strip().startswith("--")) + "\n")
            at = max(at, b)
    return out


DECLARED_RE = re.compile(r"^local\s+declaredLists\s*=\s*true\b", re.M)
EXPECTS_RE = re.compile(r"^\s*(?:\w+\.|local\s+)?EXPECTS\s*=\s*(?=\{)", re.M)


def expects_list(text) -> Optional[list]:
    """The PASS lines a check file says it prints: EXPECTS = { "name", ... }. None = no list."""
    m = EXPECTS_RE.search(text or "")
    if not m:
        return None
    try:
        v = _LuauData(text, m.end()).value()
    except (ValueError, IndexError):
        return None
    v = v or []
    return v if isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v) else None


def declared_problems(repo: str, rev: str, index: dict, rows: list) -> list:
    """In a game whose index says `declaredLists = true`, expectPass is the length of the check's
    own list, never what the first run happened to print. Notes the list on each row
    (`declares`). [] for a game without that line (AU)."""
    out = []
    for e in rows if index.get("declared") else []:
        if e.get("vm") == "offstudio":           # its runner prints no lines here
            continue
        path = f"tests/{e.get('file')}.lua"
        names = expects_list(show_at(repo, rev, path))
        if names is None:
            out.append(f"FAIL: GATE index suites - {e['id']}: {path} has no EXPECTS list of the "
                       f"PASS lines it prints")
        elif len(set(names)) != len(names):
            out.append(f"FAIL: GATE index suites - {e['id']}: EXPECTS in {path} names a line twice")
        elif e.get("expectPass") is not None and len(names) != e["expectPass"]:
            out.append(f"FAIL: GATE index suites - {e['id']}: expectPass is {e['expectPass']}, but "
                       f"EXPECTS in {path} names {len(names)} lines")
        else:
            e["declares"] = names
    return out


def not_printed(names: list, texts: list) -> list:
    """The declared lines a run did not print as PASS."""
    got = [ln.rstrip("\r")[len("PASS: "):] for t in texts for ln in str(t or "").split("\n")
           if ln.startswith("PASS: ")]
    out = []
    for n in sorted(names, key=len, reverse=True):       # one line answers one name
        hit = next((g for g in got if g == n), None) or next((g for g in got if g.startswith(n + " ")), None)
        if hit is None:
            out.append(n)
        else:
            got.remove(hit)
    return [n for n in names if n in out]


def _git(repo: str, *args, timeout: float = 60.0) -> tuple:
    try:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, **_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 99, str(e)


def comment_only_change(repo: str, path: str, base: str = "HEAD~1") -> bool:
    rc, out = _git(repo, "diff", "-U0", base, "HEAD", "--", path)
    if rc != 0:
        return False
    for ln in out.splitlines():
        if ln.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if ln.startswith(("+", "-")):
            body = ln[1:].strip()
            if body and not body.startswith("--"):
                return False
    return True


def affected_selection(files: list, index: dict, *, suite_text: Optional[Callable] = None,
                       comment_only: Optional[Callable] = None) -> str:
    """Changed files -> GateRunner selection ("ui", "S45,S46", or "" for none).
    A suite is hit when a changed file is its tests/<file>.lua, is listed in its optional
    `files`, is a mount leaf of the same name, or (src/ files) its module stem appears in the
    suite's source (suite_text(file) -> str). Config/Strings.lua, Config/Ui.lua, comment-only
    Remotes.lua edits and unmapped src/ files map to the `ui` subset."""
    entries = index.get("entries") or []
    ui = False
    hit = set()
    for f in files or []:
        f = f.replace("\\", "/").strip().removeprefix("./")
        if not f:
            continue
        if f in UI_SHARED_FILES or (f == REMOTES_FILE and comment_only and comment_only(f)):
            ui = True
            continue
        stem = os.path.splitext(os.path.basename(f))[0]
        if stem == "init":
            stem = os.path.basename(os.path.dirname(f))
        mine = []
        for e in entries:
            efile = e.get("file") or ""
            leafs = {str(p).split(".")[-1] for p in (e.get("mounts") or {}).values()}
            if f == f"tests/{efile}.lua" or f in (e.get("files") or []) or (
                    f.startswith("tests/") and stem in leafs):
                mine.append(e["id"])
            elif f.startswith("src/") and suite_text is not None and len(stem) >= 4:
                if re.search(r"\b" + re.escape(stem) + r"\b", suite_text(efile) or ""):
                    mine.append(e["id"])
        if not mine and f.startswith("src/"):
            ui = True            # unmapped src/ (UI or shared/server): never zero regression (M11)
        hit.update(mine)
    ui_members = list((index.get("subsets") or {}).get("ui") or [])
    if ui and hit <= set(ui_members):
        return "ui"
    ids = set(hit) | (set(ui_members) if ui else set())
    return ",".join(e["id"] for e in entries if e.get("id") in ids)


# ---- what a suite's result depends on (v0.181.368) -----------------------------------------
# A suite's PASS carries to a later commit only when nothing it runs changed. Its own text
# names the services it calls, not the helpers those use, so the changed files are looked up in
# the graph of the modules: the ones the suite names, and what they require, to the end. Code
# that requires modules it does not name (over a folder's children) counts as requiring every
# module of its side of the game. The boot loaders the GateRunner itself names are the one
# exception: every suite runs in a game they booted, and names what it takes from them.

_LUA_TOKEN = re.compile(r"--\[(=*)\[.*?\]\1\]|--[^\n]*|\[(=*)\[.*?\]\2\]|`(?:\\.|[^`\\])*`"
                        r"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.S)
_CHILD = r"(?:WaitForChild|FindFirstChild)\(\s*"
_NAMED = re.compile(_CHILD + r"[\"'](\w+)[\"'][^()]*\)$|\.\s*(\w+)$|\[\s*[\"'](\w+)[\"']\s*\]$")
_BY_VALUE = re.compile(_CHILD + r"(\w+)\s*[,)]|\[\s*(\w+)\s*\]$")
# `require` reached another way than by its own name, or code made from text
_OTHER_REQUIRE = re.compile(r"[.:]\s*require\b|\[\s*[\"']require[\"']\s*\]|\b(?:getfenv|loadstring)\b")


def module_name(path: str) -> str:
    """The Instance name of a source file: `init.lua` is its folder."""
    stem = os.path.basename(path).split(".")[0]
    return os.path.basename(os.path.dirname(path)) if stem == "init" else stem


def _require_args(text: str) -> list:
    """The argument of every require in `text` (without comments), `pcall(require, x)`
    included; "" for a `require` handed on as a value."""
    out = []
    # what a string holds is no code: the same text with every string blanked, for the search
    bare = _LUA_TOKEN.sub(lambda m: "\1" * len(m.group(0)), text)
    for m in re.finditer(r"(?<![\w.:])(?:require\b|\w+[Rr]equire\b|require\w+)\s*(\(|,|)", bare):
        if m.group(0)[:7] != "require" or m.group(0)[7:8].isalnum():
            if m.group(1) != "(" or re.search(r"\bfunction\s+$", bare[:m.start()][-20:]):
                continue                          # a wrapper of it (SafeRequire): its calls
        if not m.group(1):
            if bare[m.end():m.end() + 1] != "\1":
                out.append("")
            continue                              # require"@lune/fs": no module of the game
        i, depth = m.end(), 1
        while i < len(bare):
            depth += {"(": 1, ")": -1}.get(bare[i], 0)
            if not depth or (depth == 1 and bare[i] == ","):
                break
            i += 1
        out.append(text[m.end():i].strip())
    return out


def _named_in(text: str) -> set:
    """The names `text` could mean a module by: a string that is a name or a path
    ("Server.Services.WaveService", "./Rng", "@game/Shared/Util/Rng"), `.Name`, and the same
    inside a string of code. Not every word: "Lobby" in a sentence is not the module Lobby."""
    out = set(re.findall(r"\.\s*([A-Z]\w*)", _LUA_TOKEN.sub(" ", text)))
    for m in _LUA_TOKEN.finditer(text):
        tok = m.group(0)
        if tok.startswith("--"):
            continue
        body = tok[1:-1] if tok[0] in "\"'`" else re.sub(r"^\[=*\[|\]=*\]$", "", tok)
        if re.fullmatch(r"[\w./@]+", body):
            parts = [x for x in re.split(r"[./@]+", body) if x]
            out |= set(parts[-2:] if parts[-1:] == ["init"] else parts[-1:])
        elif len(body) < len(text) and (tok[0] == "`" or "require" in body
                                        or "WaitForChild" in body or "GetService" in body):
            out |= _named_in(body.replace('\\"', '"').replace("\\'", "'"))
    return out


def _mentions(text: str, by_name: dict) -> set:
    """The modules the game's own code names outside a plain require: by a string, or as a child
    of the folder it lies in (`Util.Rng`, `services.WaveService`, `U.Rng` with U set to
    Shared.Util). A field that only shares a module's name (`theme.Colors`) is not one."""
    bare = _LUA_TOKEN.sub(" ", text)
    out = {f for w in _named_in("\n".join(m.group(0) for m in _LUA_TOKEN.finditer(text)
                                          if not m.group(0).startswith("--")) + "\n")
           for f in by_name.get(w, ())}
    alias: dict = {}
    for var, x in re.findall(r"\blocal\s+(\w+)\s*(?::[^=\n]+)?=(?!=)\s*([^\n]+)", text):
        n = _NAMED.search(x.strip().rstrip(";").strip())
        name = next((g for g in n.groups() if g), "") if n else ""
        if name:
            alias.setdefault(var, set()).add(name.lower())
    for m in re.finditer(r"(?=(?<!\w)(\w+)\s*\.\s*([A-Z]\w*))", bare):
        folders = {m.group(1).lower()} | alias.get(m.group(1), set())
        out |= {f for f in by_name.get(m.group(2), ()) if _folder(f).lower() in folders}
    return out


def _folder(path: str) -> str:
    """The name of what a source file's instance is a child of."""
    at = os.path.dirname(path)
    return os.path.basename(os.path.dirname(at) if os.path.basename(path).startswith("init.") else at)


def _known_value(text: str, expr: str, var: str) -> bool:
    """Can `var`, the module name in `expr` that is worked out at run time, only be a name that
    `text` itself writes: a string it is set to, or the parameter of a local function that is
    called with strings (`svc("LootService")`)? The nearest one before `expr` says."""
    v = re.escape(var)
    where = re.compile(r"(?P<set>(?<![\w.])" + v + r"\s*(?::[^=\n]+)?=(?!=)\s*(?P<to>[^\n]+))"
                       r"|(?P<loop>\bfor\b[^\n]*?\b" + v + r"\b[^\n]*?\bin\b)"
                       r"|(?P<local>\blocal\s+)?\bfunction\s*(?P<name>[\w.:]*)\s*\([^)]*(?<![\w.])"
                       + v + r"\b[^)]*\)")
    at = text.find(expr)
    if at < 0:
        return False
    while at >= 0:
        near = None
        for near in where.finditer(text, 0, at):
            pass
        if near is None or near.group("loop"):
            return False
        if near.group("set"):
            if not re.match(r"[\"'][\w.]+[\"']\s*;?\s*$", near.group("to")):
                return False
        else:
            if not near.group("local") or not near.group("name"):
                return False
            calls = re.findall(r"(?<![\w.:])" + re.escape(near.group("name"))
                               + r"\b\s*([(,]\s*[\"']?|[\"'])?", text)     # pcall(svc, "X") too
            # its own line is one of them; every other use must be a call with a string
            if sum(1 for c in calls if c[-1:] not in ("\"", "'")) > 1:
                return False
        at = text.find(expr, at + 1)
    return True


def _strings(v) -> list:
    if isinstance(v, str):
        return [v]
    return [x for y in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else ())
            for x in _strings(y)]


def _module_edges(path: str, text: str, by_name: dict) -> tuple:
    """(the module files `path` requires, True when it requires modules it does not name)."""
    # whatever loads it (a registry, a safe require, a helper), a module it names is one it may use
    out: set = _mentions(text, by_name) if path.startswith("src/") else \
        {f for w in _named_in(text) for f in by_name.get(w, ())}
    named: Optional[set] = None
    unnamed = bool(_OTHER_REQUIRE.search(text))
    for arg in _require_args(text):
        if re.fullmatch(r"[\"'][^\"']*[\"']", arg):
            continue                              # a string: _named_in has the module it names
        m = re.fullmatch(r"script((?:\s*\.\s*Parent)*)", arg)
        if m:
            at = os.path.dirname(path) if os.path.basename(path).startswith("init.") else path
            for _ in range(m.group(1).count("Parent")):
                at = os.path.dirname(at)
            out |= {f for f in by_name.get(os.path.basename(at), ()) if os.path.dirname(f) == at}
            continue
        exprs, loop = [arg], not arg
        if re.fullmatch(r"\w+", arg):
            exprs = [x.strip().rstrip(";").strip() for x in re.findall(
                r"(?<![\w.])" + re.escape(arg) + r"\s*(?::[^=\n]+)?=(?!=)\s*([^\n]+)", text)]
            loop = bool(re.search(r"\bfor\b[^\n]*?\b" + re.escape(arg) + r"\b[^\n]*?\bin\b", text))
        unnamed |= loop                           # a folder's children, one after the other
        for x in exprs or [""]:
            n = _NAMED.search(x)
            name = next((g for g in n.groups() if g), "") if n else ""
            if name and name != "Parent" and (name in by_name or name[:1].isupper()):
                out |= set(by_name.get(name, ()))        # none: a package, not the game's code
                continue
            v = _BY_VALUE.search(x)
            if (name or v) and path.startswith("src/"):
                # a field of some table, or a name worked out. (A check writes its names itself:
                # it is a script of its own, and what calls a tests/lib helper names the module)
                unnamed |= name != "Parent" and not (
                    v and _known_value(text, x, v.group(1) or v.group(2)))
            # from a helper, a table or a parameter (`svc("LootService")`): every module the
            # text names
            if named is None:
                named = {f for w in set(re.findall(r"\w+", text)) for f in by_name.get(w, ())
                         if f != path}
            out |= named
            unnamed |= not named
    out.discard(path)
    return out, unnamed


def _tree_texts(repo: str, rev: str, paths: tuple) -> Optional[dict]:
    """{path: text} of every Luau file of `paths` at `rev`, comments removed (other files: ""),
    or None when git cannot say."""
    try:
        ls = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", rev, "--", *paths],
                            capture_output=True, timeout=60, **_NO_WINDOW)
        if ls.returncode:
            return None
        rows = []
        for row in ls.stdout.split(b"\0"):
            meta, _, name = row.partition(b"\t")
            if name and meta.split()[1] == b"blob":
                rows.append((name.decode("utf-8", "replace"), meta.split()[2]))
        code = [(n, sha) for n, sha in rows if n.endswith((".lua", ".luau"))]
        out = {n: "" for n, _ in rows}
        got = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], capture_output=True,
                             input=b"".join(sha + b"\n" for _, sha in code), timeout=120,
                             **_NO_WINDOW)
        if got.returncode:
            return None
        buf, i = got.stdout, 0
        for name, _ in code:
            j = buf.index(b"\n", i)
            size = int(buf[i:j].split()[2])
            text = buf[j + 1:j + 1 + size].decode("utf-8", "replace")
            out[name] = _LUA_TOKEN.sub(lambda m: " " if m.group(0).startswith("--")
                                       else m.group(0), text)
            i = j + 1 + size + 1
        return out
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _side(f: str) -> str:
    """The part of the game a src/ file runs in ("" = both, or not known)."""
    return next((x for x in ("src/server/", "src/client/") if f.startswith(x)), "")


def suite_inputs(repo: str, rev: str, index: dict, changed: list = ()) -> Optional[tuple]:
    """({suite id: the src/ and tests/ files its result depends on} at `rev`, the files some
    suite reaches by name), or None when the code cannot be read. `changed`: paths that may be
    gone at `rev` (a deleted module is still what a suite that names it depends on)."""
    texts = _tree_texts(repo, rev, ("src", "tests"))
    if texts is None:
        return None
    for f in changed:
        texts.setdefault(f, "")
    runner = set(re.findall(r"\w+", texts.get("tests/GateRunner.lua") or ""))
    for f in Gate.CARRY_INVALIDATORS:
        texts.pop(f, None)                        # a change there carries nothing anyway
    src: dict = {}
    every: dict = {}
    for f in texts:
        every.setdefault(module_name(f), []).append(f)
        if f.startswith("src/"):
            src.setdefault(module_name(f), []).append(f)

    def names(text: str) -> set:
        found = {text.split(".")[-1]} if re.fullmatch(r"[\w.]+", text) else _named_in(text)
        return {f for w in found for f in src.get(w, ())}

    def can_use(f: str) -> set:
        """The src/ files that code in `f` can get at: its own side and the shared
        folders. The other side is not there where it runs, unless it names the container."""
        here = _side(f)
        skip = [x for x, words in (("src/server/", ("ServerScriptService", "ServerStorage")),
                                   ("src/client/", ("StarterPlayer", "PlayerScripts",
                                                    "StarterGui", "PlayerGui")))
                if x != here and not any(w in texts[f] for w in words)]
        return {g for g in texts if g.startswith("src/") and not g.startswith(tuple(skip) or "-")}
    edges: dict = {}

    def needs(f: str) -> tuple:
        if f not in edges:
            got, unnamed = _module_edges(f, texts[f], src if f.startswith("src/") else every)
            if f.startswith("tests/"):
                got |= names(texts[f])            # a suite reaches the game by name
            more: set = set()
            near = can_use(f) if unnamed or f.startswith("src/") else set()
            if f.startswith("src/"):
                got &= near
            if unnamed and not (f.startswith("src/") and module_name(f) in runner):
                more = near
            edges[f] = (got, more)
        return edges[f]

    def reach(todo: list, unnamed: bool) -> set:
        seen: set = set()
        while todo:
            f = todo.pop()
            if f not in seen:
                seen.add(f)
                if f in texts:
                    got, more = needs(f)
                    todo.extend((got | more if unnamed else got) - seen)
        return seen
    out: dict = {}
    known: set = set()
    for e in index.get("entries") or []:
        if not isinstance(e, dict) or not e.get("id"):
            continue
        leafs = {str(p).split(".")[-1] for p in (e.get("mounts") or {}).values()}
        listed = set(e.get("files") or [])
        # its own steps in the index name modules too
        steps = _strings({k: v for k, v in e.items() if k not in ("id", "file", "mounts", "files")})
        todo = [f for s in steps for f in names(s)] + [
            f for f in texts if f == f"tests/{e.get('file') or ''}.lua" or f in listed
            or (f.startswith("tests/") and module_name(f) in leafs)]
        todo += listed
        known |= reach(list(todo), False)
        out[e["id"]] = reach(todo, True)
    return out, known


def carry_hits(code: list, index: dict, reader: Callable,
               inputs: Optional[tuple]) -> Optional[set]:
    """The suites whose stored PASS says nothing any more after the change of `code`, or None
    = nothing carries: the code could not be read (`inputs`: suite_inputs), or no suite names a
    changed file that both sides of the game use. The game boots a file no suite names all the
    same, so one of the server or of the client counts for every suite that uses its side, and
    for the suites that name no code at all."""
    if not code:
        return set()
    if inputs is None:
        return None
    hit = affected_selection(code, index, suite_text=reader)
    out = set((index.get("subsets") or {}).get("ui") or []) if hit == "ui" else \
        {x for x in hit.split(",") if x}
    for f in code:
        if f.startswith("src/") and f not in inputs[1]:
            side = _side(f)
            if not side:
                return None
            for sid, files in inputs[0].items():
                src = {_side(g) for g in files if g.startswith("src/")}
                if side in src or not src:
                    out.add(sid)
        out |= {sid for sid, files in inputs[0].items() if f in files}
    return out


def past_use(changed: list, index: dict, reader: Callable, inputs: Callable, plan_file: str = "") -> Optional[tuple]:
    """What a stored PASS is still worth after `changed`: (the changed code files, the suites it says
    nothing for any more, None = all), or None: the harness itself changed since, nothing carries. The
    one rule of the gate and of checks_done.py. `inputs(code)`: suite_inputs at HEAD."""
    if any(f in Gate.CARRY_INVALIDATORS or f.startswith(Gate.CARRY_FOLDERS) or (plan_file and f == plan_file)
           for f in changed):
        return None
    code = [f for f in changed if f.startswith(("src/", "tests/"))]
    return code, carry_hits(code, index, reader, inputs(code) if code else None)


def merge_regression(repo: str, files: list, rev: str = "HEAD") -> str:
    """The regression a track's merge Studio batch runs for its suite-less sprints: the rows
    the merged files map to directly (their tests/<file>.lua, `files`, mount leaf or module
    name), not the `ui` fallback for unmapped src/ and not the full index. 2026-10-29: the
    full regression of assets-local failed 20 legacy rows (bridge/profile harness faults,
    balance rows S57a moved) none of which its VFX files touch. Falls back to the affected
    selection when no row maps directly; "" when nothing maps at all."""
    index = load_index(repo, rev)
    reader = suite_reader(repo, rev)
    direct: set = set()
    for f in files or []:
        f = f.replace("\\", "/").strip().removeprefix("./")
        if f:
            direct |= _direct_hits(f, index, reader)
    if direct:
        return ",".join(e["id"] for e in index.get("entries") or [] if e.get("id") in direct)
    return affected_selection(files, index, suite_text=reader)


def _direct_hits(f: str, index: dict, reader) -> set:
    stem = os.path.splitext(os.path.basename(f))[0]
    if stem == "init":
        stem = os.path.basename(os.path.dirname(f))
    out = set()
    for e in index.get("entries") or []:
        efile = e.get("file") or ""
        leafs = {str(p).split(".")[-1] for p in (e.get("mounts") or {}).values()}
        if f == f"tests/{efile}.lua" or f in (e.get("files") or []) or (
                f.startswith("tests/") and stem in leafs):
            out.add(e["id"])
        elif f.startswith("src/") and len(stem) >= 4 and re.search(
                r"\b" + re.escape(stem) + r"\b", reader(efile) or ""):
            out.add(e["id"])
    return out


# ---- CALL -> suite mapping (mirror of GateRunner selectEntries/buildPlan/stepVm) ----
def select_entries(index: dict, selection: str) -> Optional[list]:
    entries = [e for e in index.get("entries") or [] if isinstance(e, dict)]
    if selection == "full":
        return entries
    sub = (index.get("subsets") or {}).get(selection)
    if sub is not None:
        members = set(sub)
        return [e for e in entries if e.get("id") in members]
    by = {e.get("id"): e for e in entries}
    out = []
    for part in re.findall(r"[^,\s]+", selection or ""):
        if part not in by:
            return None
        out.append(by[part])
    return out


def step_vm(step: str, entry: dict) -> str:
    if step != "main":
        m = re.match(r"^(\w+)\.", step)
        if m:
            return m.group(1)
    return str(entry.get("vm") or "")


def is_bridge_entry(e: dict) -> bool:
    return e.get("loader") == "bridge" or (
        "main" in (e.get("steps") or []) and e.get("vm") not in ("offstudio", "edit"))


def map_calls(plan: dict, index: dict, selection: str) -> Optional[dict]:
    """{call n: (entry, stepIdx)} when the CALL plan is exactly what buildPlan would emit
    for this index + selection (count, numbering and VMs); None otherwise (fail closed:
    the caller then cannot isolate suites and records an UNKNOWN)."""
    entries = select_entries(index, selection)
    if not entries:
        return None
    rows, n = {}, 2
    for e in entries:
        for si, step in enumerate(e.get("steps") or [], 1):
            n += 1
            rows[n] = (e, si, str(step))
    calls = {c["n"]: c for c in plan.get("calls") or []}
    if set(calls) != {1, 2} | set(rows):
        return None
    for k, (e, si, step) in rows.items():
        vm = step_vm(step, e)
        want = "host" if vm == "offstudio" else vm
        if calls[k]["vm"] != want:
            return None
    return {k: (e, si) for k, (e, si, _) in rows.items()}


def mount_require(dm_path: str) -> str:
    """GateRunner.mountRequireExpr."""
    top, _, rest = (dm_path or "").partition(".")
    if top == "ServerScriptService" and rest:
        return f'require(game:GetService("ServerScriptService"):WaitForChild("{rest}"))'
    if top == "StarterPlayer" and "." in rest:
        mid, leaf = rest.split(".", 1)
        return f'require(game:GetService("StarterPlayer"):WaitForChild("{mid}"):WaitForChild("{leaf}"))'
    return f'error("unknown mount path {dm_path}")'


def step_payload(entry: dict, step: str) -> Optional[tuple]:
    """(vm, payload) for a `vm.expr` step string, built like GateRunner.emitCall; None
    when the VM is not runner-executable."""
    vm = step_vm(step, entry)
    expr = step[len(vm) + 1:] if step.startswith(vm + ".") else step
    mounts = entry.get("mounts") or {}
    if vm == "server":
        return vm, (f"local S = {mount_require(mounts.get('server') or '')}; local P1 = "
                    f'(game:GetService("Players"):GetPlayers()[1] or error("no player in world")); '
                    f"return ({expr})")
    if vm == "client":
        return vm, (f"local S = {mount_require(mounts.get('client') or '')}; local P1 = "
                    f'game:GetService("Players").LocalPlayer; return ({expr})')
    if vm == "edit":
        return vm, f"return ({expr})"
    return None


def entry_waits(entry: dict) -> dict:
    """waits = {[stepIdx] = seconds} -> {int: float} (a plain list counts from 1)."""
    w = entry.get("waits") or {}
    items = enumerate(w, 1) if isinstance(w, list) else w.items()
    out = {}
    for k, v in items:
        try:
            out[int(k)] = max(0.0, min(float(v), 120.0))
        except (TypeError, ValueError):
            pass
    return out


# ---- Rojo mounts (default.project.json) -> datamodel paths -------------------------
# v0.181.299 (audit L3): Rojo names an instance after the file without its type suffix for
# every type it syncs (.lua/.luau with .server/.client, .model.json, .json, .txt, .csv,
# .toml, .rbxm, .rbxmx), and every init script form makes the folder itself the script
_ROJO_SUFFIX_RE = re.compile(r"(?:\.(?:server|client))?\.luau?$|\.model\.json$|"
                             r"\.(?:json|txt|csv|toml|rbxmx?)$")
ROJO_INIT_NAMES = ("init.lua", "init.luau", "init.server.lua", "init.server.luau",
                   "init.client.lua", "init.client.luau")


def _rojo_base(name: str) -> str:
    return _ROJO_SUFFIX_RE.sub("", name)


def rojo_class(repo_path: str) -> Optional[str]:
    """The instance class Rojo makes from a file, for the types mcp_push writes: Script
    (*.server.lua/.luau), LocalScript (*.client.lua/.luau), ModuleScript (other .lua/.luau),
    StringValue (.txt). None for every other type (not pushed)."""
    name = repo_path.replace("\\", "/").rsplit("/", 1)[-1]
    if name.endswith((".server.lua", ".server.luau")):
        return "Script"
    if name.endswith((".client.lua", ".client.luau")):
        return "LocalScript"
    if name.endswith((".lua", ".luau")):
        return "ModuleScript"
    if name.endswith(".txt"):
        return "StringValue"
    return None


def rojo_mounts(project: dict, optional: bool = False) -> list:
    """[(repo $path, datamodel path list)] for every node of a Rojo project tree. `optional`:
    also the mounts that may be absent ({"optional": path})."""
    out = []

    def walk(node, dm):
        if not isinstance(node, dict):
            return
        p = node.get("$path")
        if optional and isinstance(p, dict):
            p = p.get("optional")
        if isinstance(p, str) and dm:
            out.append((p.replace("\\", "/").rstrip("/"), list(dm)))
        for k, v in node.items():
            if not k.startswith("$"):
                walk(v, dm + [k])
    walk((project or {}).get("tree") or {}, [])
    return out


# file types Rojo turns into instances; anything else in a mounted folder (README.md, ...)
# never reaches Studio (2026-10-28 GF-GATE1 14:18: tests/checks/README.md counted as
# "unresolved" and failed PRE-PLAY verify as stale sync, though every script matched)
ROJO_SYNCED = (".lua", ".luau", ".json", ".txt", ".csv", ".toml", ".rbxm", ".rbxmx")


MAX_ARGS = 16000                  # characters of file names on one command line (Windows: 32767)


def in_batches(files: list, limit: int = MAX_ARGS) -> list:
    """`files` in lists that fit on a command line each (v0.181.368)."""
    out: list = []
    size = limit
    for f in files:
        if size + len(f) + 8 > limit:
            out.append([])
            size = 0
        out[-1].append(f)
        size += len(f) + 8
    return out


def _absent_at(repo: str, rev: str, files: list) -> list:
    """The files that do not exist at `rev` (deleted by the sprint). [] when git cannot say."""
    have: set = set()
    for some in in_batches(files):
        try:
            r = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", "--name-only", rev, "--",
                                *some], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError):
            return []
        if r.returncode != 0:
            return []
        have |= set(r.stdout.split("\0"))
    return [f for f in files if f not in have]


def rojo_synced(repo_path: str) -> bool:
    f = repo_path.replace("\\", "/").lower()
    return f.endswith(ROJO_SYNCED) and not f.endswith(".meta.json")


def rojo_targets(mounts: list, repo_path: str) -> list:
    """[(datamodel name list, class or None)] for every place a repo file is mounted; [] for
    a file type Rojo does not sync. The name list keeps names that hold dots (a wally
    folder "roblox_react@17.3.13") whole."""
    f = repo_path.replace("\\", "/")
    out = []
    if not rojo_synced(f):
        return out
    cls = rojo_class(f)
    for src, dm in mounts:
        if f == src:
            out.append((list(dm), cls))
        elif f.startswith(src + "/"):
            parts = f[len(src) + 1:].split("/")
            if parts[-1] in ROJO_INIT_NAMES:
                parts = parts[:-1]
            else:
                parts[-1] = _rojo_base(parts[-1])
            out.append((list(dm) + parts, cls))
    return out


def rojo_resolve(mounts: list, repo_path: str) -> list:
    """Datamodel paths ("Service.A.B") a repo file is mounted at (all of them); none for a
    file type Rojo does not sync."""
    return [".".join(names) for names, _ in rojo_targets(mounts, repo_path)]


# ---- Luau snippets ---------------------------------------------------------------
DEVICE_HELPER = r'''
local SDS = game:GetService("StudioDeviceSimulatorService")
local function idOf(d) if type(d) == "table" then return d.Id or d.id or d.DeviceId or d.Name or d.name end return d end
local function nameOf(id, d)
    if type(d) == "table" and (d.Name or d.name) then return d.Name or d.name end
    local ok, info = pcall(function() return SDS:GetDeviceInfoAsync(id) end)
    if ok and type(info) == "table" then return info.Name or info.name end
    return tostring(id)
end
-- Studio keeps the simulated orientation apart from the device: a Portrait left by a phone
-- check rotated every later desktop run to 1080x1920 (2026-11-02). The AU devices'
-- Width/Height are the intended viewport in landscape space, so every switch pins landscape.
local function pinLandscape()
    local ok = pcall(function() SDS:SetOrientationAsync(Enum.ScreenOrientation.LandscapeRight) end)
    task.wait(0.35)
    return ok
end
local function findDevice(name)
    for _, d in ipairs(SDS:GetDeviceListAsync()) do
        local id = idOf(d)
        if nameOf(id, d) == name then return id end
    end
    return nil
end
'''

_FRESH_LIB_T = r"""
-- The Edit VM caches require() per ModuleScript instance, so a Rojo edit to TestLib would
-- never be seen (KNOWN_ISSUES 42). Keep one clone of the whole TestLib folder (so
-- script.Parent lookups inside it still resolve) and rebuild it when any source changes.
local function __freshLib()
    local lib = game:GetService("ReplicatedStorage"):WaitForChild("TestLib")
    local parts = {}
    for _, m in ipairs(lib:GetChildren()) do
        if m:IsA("ModuleScript") then
            table.insert(parts, m.Name .. "\0" .. m.Source)
        end
    end
    table.sort(parts)
    local key = table.concat(parts, "\1")
    local e = _G.__@P@_TESTLIB
    if e and e.key == key and e.folder and e.folder.Parent then
        return e
    end
    if e and e.folder then
        pcall(function() e.folder:Destroy() end)
    end
    local folder = lib:Clone()
    folder.Name = "__@P@_TestLib_fresh"
    folder.Archivable = false  -- never saved with the place
    folder.Parent = game:GetService("ServerStorage")
    e = { key = key, folder = folder, mods = {} }
    _G.__@P@_TESTLIB = e
    return e
end
local function __freshRequire(name)
    local e = __freshLib()
    if e.mods[name] == nil then
        e.mods[name] = require(e.folder:WaitForChild(name))
    end
    return e.mods[name]
end
"""

# GateRunner (and the RegressionIndex it requires) live in ServerScriptService and are
# cached by the Edit VM's require exactly like TestLib (live run 2026-10-20: Studio planned
# 61 CALLs from a stale index while HEAD had 62). Load a fresh GateRunner clone whose index
# lookup points at a fresh index clone; rebuilt whenever either source changes.
_FRESH_GATE_T = r"""
local function __freshGate()
    local SSS = game:GetService("ServerScriptService")
    local gr, ri = SSS:WaitForChild("GateRunner"), SSS:WaitForChild("RegressionIndex")
    local key = gr.Source .. "\0" .. ri.Source
    local e = _G.__@P@_GATERUNNER
    if e and e.key == key and e.folder and e.folder.Parent then
        return e.mod
    end
    if e and e.folder then
        pcall(function() e.folder:Destroy() end)
    end
    local folder = Instance.new("Folder")
    folder.Name = "__@P@_GateRunner_fresh"
    folder.Archivable = false  -- never saved with the place
    folder.Parent = game:GetService("ServerStorage")
    local g = gr:Clone()
    local src, n = g.Source:gsub('ServerScriptService:FindFirstChild%("RegressionIndex"%)', 'script:FindFirstChild("RegressionIndex")')
    if n < 1 then
        error("GateRunner: RegressionIndex lookup not found for the fresh clone")
    end
    g.Source = src
    g.Parent = folder
    ri:Clone().Parent = g
    local mod = require(g)
    _G.__@P@_GATERUNNER = { key = key, folder = folder, mod = mod }
    return mod
end
"""

_SWITCH_AND_MOUNT_TAIL = r'''
local HS = game:GetService("HttpService")
local id = findDevice(__NAME__)
if id == nil then id = SDS:CreateDeviceAsync({Name = __NAME__, Width = __W__, Height = __H__, PixelDensity = 96}) end
SDS:SetDeviceAsync(id); task.wait(0.35)
pinLandscape()
SDS:SetScalingModeAsync(Enum.DeviceSimulatorScalingMode.ActualResolution); task.wait(0.35)
local H = __freshRequire("StoryHarness")
local ok, res = pcall(H.mountAndCheck, __MODULE__, __FIXTURE__, {size = __SIZE__, story = __STORY__})
if not ok then res = {ok = false, error = tostring(res)} end
return HS:JSONEncode(res)
'''

_UNMOUNT_TAIL = r'''
local H = __freshRequire("StoryHarness")
H.unmount()
return "UNMOUNTED"
'''

STOP_SIM = r'''
local SDS = game:GetService("StudioDeviceSimulatorService")
local ok, err = pcall(function() SDS:StopSimulationAsync() end)
return ok and "SIM STOPPED" or ("SIM STOP FAILED " .. tostring(err))
'''

# Regression suites assume a 1920x1080 viewport (UI_01 c21a-c25a). With the simulator
# stopped, Studio uses its window size (2531x1128 on a big monitor, UI-02a 2026-10-20), so
# the regression lane starts on the AU_1920x1080 device at actual resolution.
_SET_DESKTOP_DEVICE_T = DEVICE_HELPER + r'''
local id = findDevice("@DESK@")
if id == nil then id = SDS:CreateDeviceAsync({Name = "@DESK@", Width = 1920, Height = 1080, PixelDensity = 96}) end
SDS:SetDeviceAsync(id); task.wait(0.35)
pinLandscape()
SDS:SetScalingModeAsync(Enum.DeviceSimulatorScalingMode.ActualResolution); task.wait(0.35)
local oOk, o = pcall(function() return SDS:GetOrientationAsync() end)
local rOk, r = pcall(function() return SDS:GetResolutionAsync() end)
return string.format("DEVICE @DESK@ orientation=%s resolution=%s",
    oOk and tostring(o and o.Name or o) or "?",
    rOk and r and string.format("%dx%d", math.floor(r.X + 0.5), math.floor(r.Y + 0.5)) or "?")
'''

VIEWPORT_READ = ('local cam = workspace.CurrentCamera; '
                 'if cam == nil then return "VIEWPORT none" end; '
                 'return string.format("VIEWPORT %dx%d", math.floor(cam.ViewportSize.X + 0.5), '
                 'math.floor(cam.ViewportSize.Y + 0.5))')

_FOCUS_STORY_TAIL = r'''
local H = __freshRequire("StoryHarness")
local F = __freshRequire("FocusWalk")
local ok, res = pcall(H.mount, __MODULE__, __FIXTURE__)
if not ok then return "FAIL: FOCUS " .. __ID__ .. " mount error " .. tostring(res) end
local ok2, out = pcall(F.walk, res.root, {name = __ID__})
H.unmount()
return ok2 and out or ("FAIL: FOCUS " .. __ID__ .. " walk error " .. tostring(out))
'''


def _build_snippets() -> None:
    """The Luau snippets that carry the env prefix (_G.__<PREFIX>_TESTLIB ...) or the desktop
    device name, rebuilt from the profile (AU's profile gives the v0.181.303 text exactly)."""
    g = globals()
    g["FRESH_LIB"] = _FRESH_LIB_T.replace("@P@", ENV_PREFIX)
    g["FRESH_GATE"] = _FRESH_GATE_T.replace("@P@", ENV_PREFIX)
    g["SWITCH_AND_MOUNT"] = DEVICE_HELPER + g["FRESH_LIB"] + _SWITCH_AND_MOUNT_TAIL
    g["UNMOUNT"] = g["FRESH_LIB"] + _UNMOUNT_TAIL
    g["SET_DESKTOP_DEVICE"] = _SET_DESKTOP_DEVICE_T.replace("@DESK@", DESKTOP_DEVICE)
    g["FOCUS_STORY"] = g["FRESH_LIB"] + _FOCUS_STORY_TAIL


_build_snippets()


def apply_profile(*, module: Optional[str] = None, env_prefix: Optional[str] = None,
                  devices=None, run_last=None, evidence_folder: Optional[str] = None, picture_ext: str = "",
                  lock_env=None, lock_default: Optional[str] = None,
                  project_id: Optional[str] = None, place_word: Optional[str] = None,
                  place_test_only: Optional[bool] = None) -> None:
    """Set this runner's game profile (one per process: the runner is a CLI). Only the
    arguments given change. devices: [(name, w, h)] or names "<ANY>_<W>x<H>"; empty = the five
    default sizes named <env prefix>_<W>x<H>."""
    g = globals()
    if module:
        g["MODULE"] = str(module)
    if env_prefix:
        g["ENV_PREFIX"] = str(env_prefix).strip().upper()
        if lock_env is None and g["LOCK_ENV"] and g["LOCK_DEFAULT"] == "":
            g["LOCK_ENV"] = tuple(dict.fromkeys((f"{g['ENV_PREFIX']}_LOCK_DIR", "GAME_LOCK_DIR")))
    if devices is not None or env_prefix:
        devs = []
        for d in devices or []:
            if isinstance(d, (list, tuple)) and len(d) == 3:
                devs.append((str(d[0]), int(d[1]), int(d[2])))
            else:
                try:
                    w, h = (int(v) for v in str(d).rsplit("_", 1)[-1].lower().split("x", 1))
                    devs.append((str(d), w, h))
                except ValueError:
                    continue
        g["DEVICES"] = devs or [(f"{g['ENV_PREFIX']}_{w}x{h}", w, h) for w, h in DEVICE_SIZES]
        g["SIZE_NAMES"] = [f"{w}x{h}" for _, w, h in g["DEVICES"]]
        g["DESKTOP_DEVICE"] = next((n for n, w, h in g["DEVICES"] if (w, h) == PLAY_VIEWPORT),
                                   g["DEVICES"][0][0])
    if run_last is not None:
        g["RUN_LAST"] = {str(x) for x in run_last if str(x).strip()}
    if evidence_folder:
        g["EVIDENCE_FOLDER"] = str(evidence_folder).strip().strip("/")
    if picture_ext:
        g["PICTURE_EXT"] = str(picture_ext)
    if lock_env is not None:
        g["LOCK_ENV"] = tuple(lock_env)
    if lock_default is not None:
        g["LOCK_DEFAULT"] = str(lock_default)
    if project_id is not None:
        g["PROJECT_ID"] = str(project_id)
    if place_word is not None:
        g["PLACE_WORD"] = str(place_word)
    if place_test_only is not None:
        g["PLACE_TEST_ONLY"] = bool(place_test_only)
    _build_snippets()


AU_PROFILE = dict(module=AU_MODULE, env_prefix="AU", devices=None, run_last=["S46"],
                  evidence_folder="docs/evidence/UI-v3/{task}", picture_ext=".png", lock_env=("AU_LOCK_DIR",),
                  lock_default="C:/Roblox/_scratch", project_id="animaluprising",
                  place_word="AU", place_test_only=False)


def evidence_dir(repo: str, sprint: str) -> str:
    """The sprint's capture folder (EVIDENCE_FOLDER with {task})."""
    rel = EVIDENCE_FOLDER.replace("{task}", sprint)
    return os.path.join(repo, *[p for p in rel.split("/") if p])


def lock_dir() -> str:
    """Where the shared studio.lock lives: the first set LOCK_ENV variable, else LOCK_DEFAULT,
    else <source root>/_scratch/<project id> (the kit template's tools/coord/lock.py agrees)."""
    for name in LOCK_ENV:
        v = os.environ.get(name)
        if v:
            return v
    if LOCK_DEFAULT:
        return LOCK_DEFAULT
    from foundry_automation.roblox_settings import default_lock_dir
    return default_lock_dir(PROJECT_ID)


def read_game_toml(repo: str) -> dict:
    """The game repo's game.toml (kit template), {} when there is none or it does not parse."""
    try:
        import tomllib
        with open(os.path.join(repo, "game.toml"), "rb") as f:
            d = tomllib.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def picture_ext(repo: str) -> str:
    """The game's own choice for new story pictures: ".webp" or ".png". A game that says nothing keeps
    PNG, since its rules and tests may name such files."""
    gate = read_game_toml(repo).get("gate")
    return ".webp" if isinstance(gate, dict) and str(gate.get("picture_format")).lower() == "webp" else ".png"


def configure_from(repo: str, a=None) -> None:
    """The profile for this run: game.toml in the repo, then the command line flags."""
    gt = read_game_toml(repo)
    game, gate = gt.get("game") or {}, gt.get("gate") or {}
    kw: dict = {}
    if game.get("env_prefix"):
        kw["env_prefix"] = game["env_prefix"]
    if game.get("project_id"):
        kw["project_id"] = game["project_id"]
    if game.get("name"):
        kw["place_word"] = str(game["name"])
    if gate.get("devices"):
        kw["devices"] = gate["devices"]
    if isinstance(gate.get("run_last_suites"), list):
        kw["run_last"] = gate["run_last_suites"]
    if gate.get("evidence_folder"):
        kw["evidence_folder"] = gate["evidence_folder"]
    kw["picture_ext"] = picture_ext(repo)
    port = (gt.get("ports") or {}).get("push_bridge")
    if port and not os.environ.get("FOUNDRY_GATE_BRIDGE_PORT"):
        os.environ["FOUNDRY_GATE_BRIDGE_PORT"] = str(int(port))
    if a is not None:
        globals()["PLACE_IDS"] = str(getattr(a, "place_ids", None) or "")
        if getattr(a, "env_prefix", None):
            kw["env_prefix"] = a.env_prefix
        if getattr(a, "devices", None):
            kw["devices"] = [x for x in a.devices.split(",") if x.strip()]
        if getattr(a, "run_last", None) is not None:
            kw["run_last"] = [x for x in a.run_last.split(",") if x.strip()]
        if getattr(a, "evidence_folder", None):
            kw["evidence_folder"] = a.evidence_folder
        if getattr(a, "lock_dir", None):
            kw["lock_default"], kw["lock_env"] = a.lock_dir, ()
    if kw:
        apply_profile(**kw)

FOCUS_PANEL = r'''
-- runs in the play VM (fresh require cache per playtest; no ServerStorage on a client)
local F = require(game:GetService("ReplicatedStorage"):WaitForChild("TestLib"):WaitForChild("FocusWalk"))
return F.run(__PANEL__, {name = __ID__})
'''

DOCTOR = DEVICE_HELPER + r'''
local HS = game:GetService("HttpService")
local RS = game:GetService("ReplicatedStorage")
local SSS = game:GetService("ServerScriptService")
local out = {placeName = game.Name, devices = {}, created = {}}
out.showDev = game:GetService("StarterGui").ShowDevelopmentGui
out.http = HS.HttpEnabled
local tl = RS:FindFirstChild("TestLib")
out.testLib = tl ~= nil
out.harness = tl ~= nil and tl:FindFirstChild("StoryHarness") ~= nil
out.focusWalk = tl ~= nil and tl:FindFirstChild("FocusWalk") ~= nil
out.layoutCheck = tl ~= nil and tl:FindFirstChild("UiLayoutCheck") ~= nil
out.gateRunner = SSS:FindFirstChild("GateRunner") ~= nil
out.regressionIndex = SSS:FindFirstChild("RegressionIndex") ~= nil
local okList, errList = pcall(function()
    for _, d in ipairs(__DEVICES__) do
        local id = findDevice(d[1])
        if id == nil then
            local ok, newId = pcall(function() return SDS:CreateDeviceAsync({Name = d[1], Width = d[2], Height = d[3], PixelDensity = 96}) end)
            if ok and newId ~= nil then table.insert(out.created, d[1]); id = newId end
        end
        out.devices[d[1]] = id ~= nil
    end
end)
if not okList then out.deviceError = tostring(errList) end
return HS:JSONEncode(out)
'''

_HASH_LUA = r'''
local function fnv1a32(s)
    local h = 2166136261
    for i = 1, #s do
        h = bit32.bxor(h, s:byte(i))
        local lo = h % 65536
        local hi = (h - lo) / 65536
        h = (((hi * 16777619) % 65536) * 65536 + (lo * 16777619) % 4294967296) % 4294967296
    end
    return h
end
'''
LIVE_HASH = _HASH_LUA + r'''
-- GateRunner.verifyLive's fnv1a32 for files its MOUNTED_TESTS table does not know
-- (e.g. tests/lib/* -> ReplicatedStorage.TestLib.*), resolved from default.project.json
local HS = game:GetService("HttpService")
local out = {}
for _, p in ipairs(__PATHS__) do
    local names = string.split(p, ".")
    local ok, inst = pcall(function() return game:GetService(names[1]) end)
    if not ok then inst = nil end
    for i = 2, #names do
        if inst == nil then break end
        inst = inst:FindFirstChild(names[i])
    end
    if inst ~= nil and inst:IsA("LuaSourceContainer") then
        out[p] = string.format("%08x", fnv1a32(inst.Source))
    else
        out[p] = "missing"
    end
end
return HS:JSONEncode(out)
'''

# Every script of the game by its place (a list of names: a name may hold a dot), hashed by the
# runner's own code (v0.181.370). Two scripts of one name in one place are both reported.
VERIFY_ALL = _HASH_LUA + r'''
local out = {}
for i, names in ipairs(__ITEMS__) do
    local ok, node = pcall(function() return game:GetService(names[1]) end)
    if not ok then node = nil end
    for k = 2, #names - 1 do
        if node == nil then break end
        node = node:FindFirstChild(names[k])
    end
    local got = {}
    for _, c in ipairs(if node ~= nil then node:GetChildren() else {}) do
        if c.Name == names[#names] and c:IsA("LuaSourceContainer") then
            table.insert(got, string.format("%08x", fnv1a32(c.Source)))
        end
    end
    out[i] = if #got == 0 then "missing" else table.concat(got, "/")
end
return game:GetService("HttpService"):JSONEncode({live = out})
'''

# The bridge runs a suite file the way its header runbook does, whatever its shape (GF-GATE1
# full run 2026-10-28: 10 of 48 bridges died in the old plain `require`): the source is
# wrapped as the body of a function inside the throwaway ModuleScript (a Server VM has no
# loadstring; ENVIRONMENT.md "Running tests in the Server VM"), with `print` captured, so
#   * a SCRIPT that prints its PASS/FAIL lines and returns nothing (S00-S03) yields its
#     printed lines instead of "Module code did not return exactly one value";
#   * a module that RETURNS A FUNCTION (S44: "call it for the report") is called;
#   * a runtime error keeps the lines printed before it and names the error + traceback
#     instead of "Requested module experienced an error while loading".
# Prefix and suffix stay on one line each, so the suite's line numbers are unchanged.
BRIDGE_PREFIX = (
    'local __gateLines = {}; local print = function(...) local __n = select("#", ...); '
    'local __s = {}; for __i = 1, __n do __s[__i] = tostring((select(__i, ...))) end; '
    'table.insert(__gateLines, table.concat(__s, " ")) end; '
    'local __gateTrace = function(e) return {msg = tostring(e), trace = debug.traceback("", 2)} end; '
    'local __gateOk, __gateRet = xpcall(function(...) ')
BRIDGE_SUFFIX = (
    '\nend, __gateTrace); if __gateOk and type(__gateRet) == "function" then '
    '__gateOk, __gateRet = xpcall(__gateRet, __gateTrace) end; '
    'return {gateBridge = true, ok = __gateOk, ret = __gateRet, lines = __gateLines}')
# Turns the wrapper's {ok, ret, lines} into the CALL's text: the returned report when it holds
# PASS/FAIL lines (unchanged for every suite that already worked), else the printed lines.
BRIDGE_FORMAT = r'''
local function __gateFormat(file, res)
    local function asText(v)
        if type(v) == "table" then
            local parts = {}
            for _, x in ipairs(v) do parts[#parts + 1] = tostring(x) end
            return table.concat(parts, "\n")
        elseif v == nil then
            return ""
        end
        return tostring(v)
    end
    local function hasVerdict(s)
        return s:find("^PASS: ") ~= nil or s:find("\nPASS: ") ~= nil
            or s:find("^FAIL: ") ~= nil or s:find("\nFAIL: ") ~= nil
    end
    if type(res) ~= "table" or res.gateBridge ~= true then
        return asText(res)
    end
    local ret = res.ok and asText(res.ret) or ""
    local printed = table.concat(res.lines, "\n")
    local out
    if hasVerdict(ret) then
        out = ret
    elseif hasVerdict(printed) then
        out = printed
    elseif ret ~= "" then
        out = ret
    else
        out = printed
    end
    if not res.ok then
        local e = res.ret
        local msg = type(e) == "table" and tostring(e.msg) or tostring(e)
        local trace = type(e) == "table" and tostring(e.trace or "") or ""
        trace = string.sub((trace:gsub("%s*\n%s*", " | ")), 1, 400)
        out = out .. (out ~= "" and "\n" or "") .. "FAIL: GATE bridge " .. file .. " — error: " .. msg
            .. ((trace ~= "" and trace ~= " | ") and (" [" .. trace .. "]") or "")
    end
    return out
end
'''

# 2026-12-23: the check file's source rides in the call (__SRC__, filled by Gate.run_bridge).
# Studio 0.751 refused the HttpService request a bridge suite made to 127.0.0.1 from MCP-run
# code ("Request to private/reserved IP addresses is not allowed"; a host name needs the MCP
# HTTP allowlist), so every bridge suite failed pass=0 fail=1 (S08, S11, S26, S33, S37, S38).
BRIDGE = BRIDGE_FORMAT + r'''
local file = __FILE__
local src = __SRC__
if __REBOOT__ then
    local okSL, SL = pcall(function() return require(game:GetService("ServerScriptService"):WaitForChild("Server"):WaitForChild("ServiceLoader")) end)
    if okSL and type(SL) == "table" and SL.HeartbeatConn == nil and SL.Boot then SL:Boot() end
end
local mod = Instance.new("ModuleScript")
mod.Name = "__GateBridge_" .. file:gsub("%W", "_")
mod.Source = __PREFIX__ .. src .. __SUFFIX__
mod.Parent = game:GetService("ServerStorage")
__HANDOFF__
local ok, res = pcall(require, mod)
mod:Destroy()
__HANDOFF_CLEAR__
if not ok then return "FAIL: GATE bridge " .. file .. " — " .. tostring(res) end
return __gateFormat(file, res)
'''


def fill(tpl: str, **kw) -> str:
    for k, v in kw.items():
        tpl = tpl.replace(f"__{k.upper()}__", v)
    return tpl


# ---- repo bridge (http.server on a free 127.0.0.1 port) ---------------------------
BRIDGE_FILE_RE = re.compile(r"[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*\.luau?")


class RepoBridge:
    """Serves ONLY GET /tests/<file>.lua(u), with the content committed at `rev`
    (git show), never the working tree and never anything else in the repo (M8).
    v0.181.299 (studio_sync = mcp_push): also GET /f/<repo path> for exactly the files
    sync_head handed it with serve(): every mounted file's content committed at HEAD
    (git cat-file, read once), plus the wally-installed Packages/ServerPackages files,
    which are not committed and come from the working tree (read-only). Any other path
    is a 404. GET /b/<id> answers one push chunk at once: a JSON map {path: source} of
    paths registered with bundle(), all of them from that same handed file map."""

    def __init__(self, root: str, rev: Optional[Callable] = None):
        self.root = root
        self.rev = rev or (lambda: "HEAD")
        self.httpd = None
        self.files: dict = {}
        self.bundles: dict = {}

    def serve(self, files: dict) -> None:
        """{repo path: bytes} the /f/ and /b/ routes answer from (replaces the earlier set
        and every bundle)."""
        self.files = dict(files or {})
        self.bundles = {}

    def bundle(self, paths: list) -> str:
        """Register a bundle of handed files; returns its id ('' when a path was not
        handed: nothing outside the file map is ever served)."""
        paths = list(paths)
        if not paths or any(p not in self.files for p in paths):
            return ""
        bid = f"{len(self.bundles) + 1}-{os.urandom(4).hex()}"
        self.bundles[bid] = paths
        return bid

    def content(self, path: str) -> Optional[bytes]:
        p = path.split("?", 1)[0]
        if p.startswith("/f/"):
            return self.files.get(urllib.parse.unquote(p[3:]))
        if p.startswith("/b/"):
            paths = self.bundles.get(p[3:])
            if paths is None:
                return None
            try:
                body = {q: self.files[q].decode("utf-8") for q in paths}
            except (KeyError, UnicodeDecodeError):
                return None
            return json.dumps(body, ensure_ascii=False).encode("utf-8")
        m = re.fullmatch(r"/tests/(.+)", p)
        if not m or not BRIDGE_FILE_RE.fullmatch(m.group(1)):
            return None
        try:
            p = subprocess.run(["git", "-C", self.root, "show", f"{self.rev()}:tests/{m.group(1)}"],
                               capture_output=True, timeout=30, **_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return p.stdout if p.returncode == 0 else None

    def start(self) -> int:
        if self.httpd is None:
            bridge = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = bridge.content(self.path)
                    if body is None:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *a):
                    pass
            # A fixed port first (FOUNDRY_GATE_BRIDGE_PORT, default 34873): Studio's Assistant
            # HTTP allow list matches host:port, so a random port is always denied
            # (TT-1, 2026-11-12). A busy port falls back to a free one.
            self.httpd = None
            for port in (int(os.environ.get("FOUNDRY_GATE_BRIDGE_PORT", str(PUSH_BRIDGE_PORT)) or 0), 0):
                try:
                    self.httpd = socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)
                    break
                except OSError:
                    if port == 0:
                        raise
            self.httpd.daemon_threads = True
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.httpd.server_address[1]

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


# ---- studio_sync = "mcp_push" (v0.181.299, "Rojo optional") -----------------------
# Without Rojo the runner itself puts HEAD into Studio before a Studio step: the files
# default.project.json mounts are listed at HEAD (git ls-tree; wally's Packages folders,
# which are never committed, from the working tree), ONE fnv1a32 hash scan of Studio
# (chunked) finds what is missing or different, only those are written (Edit DM,
# execute_luau, chunks of SYNC_PUSH_CHUNK with task.wait()), every written instance is
# tagged FoundrySync=<head12>, and tagged instances whose file is gone at HEAD are removed.
# An untagged instance is never deleted or replaced. The existing pre-play verify then
# proves the result; a push failure is a tooling stop, never a pass. save_place is never
# called: a Studio restart reverts to the saved place and the next push is a hash diff.
SYNC_MODES = ("rojo", "mcp_push", "manual")
SYNC_TAG = "FoundrySync"
SYNC_SCAN_CHUNK = 250
SYNC_PUSH_CHUNK = 50
# one bridge GET per push chunk (a JSON bundle of its files), at most this many bytes of
# source in one bundle: a first push of ~1700 files is ~40 HttpService requests, far under
# Studio's ~500 a minute (a file over the cap is fetched alone, as are non-UTF-8 files)
SYNC_BUNDLE_BYTES = 512 * 1024
# wally-installed folders: not committed, served from the working tree (read-only)
WALLY_DIRS = ("Packages", "ServerPackages", "DevPackages")
SYNC_NOT_PUSHED_MODEL = ("model file (.rbxm/.rbxmx): mcp_push does not write models; import "
                         "it in Studio by hand, or use studio_sync = rojo for this sprint")
SYNC_NOT_PUSHED_TYPE = ("Rojo makes a non-script instance of this file type (.json, .csv, "
                        ".toml, .model.json); mcp_push does not write it")


def sync_mode(a=None) -> str:
    """The run's studio_sync: --sync, else rojo. Never read from the environment: an
    inherited variable must not switch a rojo project (the coordinator passes --sync only
    outside rojo mode)."""
    v = str(getattr(a, "sync", None) or "rojo").strip().lower()
    return v if v in SYNC_MODES else "rojo"


def fnv1a32_hex(data: bytes) -> str:
    """LIVE_HASH's / GateRunner's fnv1a32 of a file's bytes, as Studio reports it."""
    h = 2166136261
    for b in data:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return "%08x" % h


_SYNC_FNV = r'''
local function fnv1a32(s)
    local h = 2166136261
    for i = 1, #s do
        h = bit32.bxor(h, s:byte(i))
        local lo = h % 65536
        local hi = (h - lo) / 65536
        h = (((hi * 16777619) % 65536) * 65536 + (lo * 16777619) % 4294967296) % 4294967296
    end
    return h
end
local function find(names)
    local ok, inst = pcall(function() return game:GetService(names[1]) end)
    if not ok then return nil end
    for i = 2, #names do
        if inst == nil then return nil end
        inst = inst:FindFirstChild(names[i])
    end
    return inst
end
'''

# what Studio holds at each target: {r = [{c = ClassName | "", h = fnv | "missing" | ""}]}
SYNC_SCAN = r'''-- foundry-sync:scan
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local out = {}
for i, names in ipairs(items) do
    local inst = find(names)
    if inst == nil then
        out[i] = {c = "", h = "missing"}
    elseif inst:IsA("LuaSourceContainer") then
        out[i] = {c = inst.ClassName, h = string.format("%08x", fnv1a32(inst.Source))}
    elseif inst:IsA("StringValue") then
        out[i] = {c = inst.ClassName, h = string.format("%08x", fnv1a32(inst.Value))}
    else
        out[i] = {c = inst.ClassName, h = ""}
    end
    if inst ~= nil then
        out[i].t = inst:GetAttribute("__TAG__") ~= nil
        local g = inst:GetAttribute("__TAG__")
        if type(g) == "string" then out[i].g = g end
        local p = inst:GetAttribute("FoundrySyncHash")
        if type(p) == "string" then out[i].p = p end
    end
    if i % 50 == 0 then task.wait() end
end
return HS:JSONEncode({r = out})
'''

# v0.181.327: FoundrySyncHash on tagged scripts that already hold HEAD: [{n, h}]; set only
# while the script's source still hashes as h (never stamps a hand edit as pushed)
SYNC_STAMP = r'''-- foundry-sync:stamp
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local res = {stamped = {}}
for i, it in ipairs(items) do
    local inst = find(it.n)
    if inst ~= nil and inst:IsA("LuaSourceContainer") and inst:GetAttribute("__TAG__") ~= nil
            and string.format("%08x", fnv1a32(inst.Source)) == it.h then
        inst:SetAttribute("FoundrySyncHash", it.h)
        table.insert(res.stamped, i)
    end
    if i % 50 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''

# v0.181.327: the sources of scripts the push found edited by hand (exported, never written)
SYNC_READ = r'''-- foundry-sync:read
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local out = {}
for i, names in ipairs(items) do
    local inst = find(names)
    if inst ~= nil and inst:IsA("LuaSourceContainer") then
        out[i] = {s = inst.Source}
    elseif inst ~= nil and inst:IsA("StringValue") then
        out[i] = {s = inst.Value}
    else
        out[i] = {}
    end
end
return HS:JSONEncode({r = out})
'''

# every instance carrying the FoundrySync attribute under the mounted services
SYNC_TAGGED = r'''-- foundry-sync:tagged
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local roots = HS:JSONDecode(__ITEMS__)
local out = {}
local n = 0
for _, r in ipairs(roots) do
    local ok, svc = pcall(function() return game:GetService(r) end)
    if ok and svc ~= nil then
        for _, d in ipairs(svc:GetDescendants()) do
            n = n + 1
            if n % 2000 == 0 then task.wait() end
            if d:GetAttribute("__TAG__") ~= nil then
                local names = {}
                local x = d
                while x ~= nil and x ~= game do
                    table.insert(names, 1, x.Name)
                    x = x.Parent
                end
                local row = {n = names, c = d.ClassName}
                -- v0.181.327: a script's Studio hash, what was pushed last and from where
                if d:IsA("LuaSourceContainer") then
                    row.h = string.format("%08x", fnv1a32(d.Source))
                    local p = d:GetAttribute("FoundrySyncHash")
                    if type(p) == "string" then row.p = p end
                    local g = d:GetAttribute("__TAG__")
                    if type(g) == "string" then row.g = g end
                end
                table.insert(out, row)
            end
        end
    end
end
return HS:JSONEncode({tagged = out})
'''

# untagged scripts at or under the directory mounts (Rojo-made, hand-made): {u = [{n, c, k}]}
SYNC_UNTRACKED = r'''-- foundry-sync:untracked
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local roots = HS:JSONDecode(__ITEMS__)
local out = {}
local n = 0
local function path(x)
    local names = {}
    while x ~= nil and x ~= game do
        table.insert(names, 1, x.Name)
        x = x.Parent
    end
    return names
end
local function look(d)
    if d:IsA("LuaSourceContainer") and d:GetAttribute("__TAG__") == nil then
        table.insert(out, {n = path(d), c = d.ClassName, k = #d:GetChildren()})
    end
end
for _, names in ipairs(roots) do
    local root = find(names)
    if root ~= nil then
        look(root)
        for _, d in ipairs(root:GetDescendants()) do
            n = n + 1
            if n % 2000 == 0 then task.wait() end
            look(d)
        end
    end
end
return HS:JSONEncode({u = out})
'''

# tag untagged instances that already equal HEAD (same class, same hash): {adopted = {i...}}
SYNC_ADOPT = r'''-- foundry-sync:adopt
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local TAG = __HEAD__
local items = HS:JSONDecode(__ITEMS__)
local res = {adopted = {}}
for i, names in ipairs(items) do
    local inst = find(names)
    if inst ~= nil and inst:GetAttribute("__TAG__") == nil then
        inst:SetAttribute("__TAG__", TAG)
        local s = nil
        if inst:IsA("LuaSourceContainer") then s = inst.Source
        elseif inst:IsA("StringValue") then s = inst.Value end
        if s ~= nil then inst:SetAttribute("FoundrySyncHash", string.format("%08x", fnv1a32(s))) end
        table.insert(res.adopted, i)
    end
    if i % 50 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''

# --adopt-clean only: delete UNTAGGED scripts with no children: {deleted = {i}, kept = {i}}
SYNC_CLEAN = r'''-- foundry-sync:clean
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local res = {deleted = {}, kept = {}}
for i, names in ipairs(items) do
    local inst = find(names)
    if inst ~= nil and inst:GetAttribute("__TAG__") == nil and inst:IsA("LuaSourceContainer")
            and #inst:GetChildren() == 0 then
        inst:Destroy()
        table.insert(res.deleted, i)
    elseif inst ~= nil then
        table.insert(res.kept, i)
    end
    if i % 25 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''

# v0.181.328: an imported script HEAD dropped before its first push: deleted only while it is
# untagged, holds nothing and still hashes as it did at the import {deleted = {i}, kept = {i}}
SYNC_DELETE_IMPORTED = r'''-- foundry-sync:delimport
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local res = {deleted = {}, kept = {}}
for i, it in ipairs(items) do
    local inst = find(it.n)
    if inst ~= nil and inst:GetAttribute("__TAG__") == nil and inst:IsA("LuaSourceContainer")
            and #inst:GetChildren() == 0
            and string.format("%08x", fnv1a32(inst.Source)) == it.h then
        inst:Destroy()
        table.insert(res.deleted, i)
    elseif inst ~= nil then
        table.insert(res.kept, i)
    end
    if i % 25 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''

# write a chunk: {ok = {i...}, fail = {{i, e}...}}. Folders it creates are tagged too; an
# instance of the wrong class is replaced only when Foundry made it (tagged)
SYNC_PUSH = r'''-- foundry-sync:push
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local okSES, SES = pcall(function() return game:GetService("ScriptEditorService") end)
local TAG = __HEAD__
local BUNDLE = __BUNDLE__
local items = HS:JSONDecode(__ITEMS__)
local res = {ok = {}, fail = {}}
-- one GET for the whole chunk (a JSON map path -> committed source); a failed fetch fails
-- the call, which the runner reports as a tooling stop
local bundle = {}
if BUNDLE ~= "" then bundle = HS:JSONDecode(HS:GetAsync(BUNDLE, true)) end
local function parentOf(names)
    local okS, inst = pcall(function() return game:GetService(names[1]) end)
    if not okS or inst == nil then error("no service " .. tostring(names[1])) end
    for i = 2, #names - 1 do
        local nxt = inst:FindFirstChild(names[i])
        if nxt == nil then
            nxt = Instance.new("Folder")
            nxt.Name = names[i]
            nxt:SetAttribute("__TAG__", TAG)
            nxt.Parent = inst
        end
        inst = nxt
    end
    return inst
end
for i, it in ipairs(items) do
    local ok, err = pcall(function()
        local names = it.n
        if #names < 2 then error("a whole service cannot be a script") end
        local parent = parentOf(names)
        local src
        if it.k ~= nil then
            src = bundle[it.k]
            if type(src) ~= "string" then error("not in the bundle: " .. tostring(it.k)) end
        else
            src = HS:GetAsync(it.u, true)
        end
        local inst = parent:FindFirstChild(names[#names])
        -- v0.181.337: the source as the scan read it (it.h); one changed since is a hand
        -- edit made during the push: left alone, and the next push asks about it
        local check = it.h ~= nil and inst ~= nil and inst.ClassName == it.c
        local function edited(cur)
            return check and string.format("%08x", fnv1a32(cur)) ~= it.h
        end
        if inst ~= nil and inst.ClassName ~= it.c then
            if inst:GetAttribute("__TAG__") == nil then
                error("class conflict: " .. inst:GetFullName() .. " is a " .. inst.ClassName
                    .. " Foundry did not make (left alone); HEAD needs a " .. it.c)
            end
            local new = Instance.new(it.c)
            new.Name = inst.Name
            for _, ch in ipairs(inst:GetChildren()) do ch.Parent = new end
            new.Parent = parent
            inst:Destroy()
            inst = new
        elseif inst == nil then
            inst = Instance.new(it.c)
            inst.Name = names[#names]
            inst.Parent = parent
        end
        local during = "changed in Studio during the push (left alone; the next push asks "
            .. "about it): " .. inst:GetFullName()
        if it.c == "StringValue" then
            if edited(inst.Value) then error(during) end
            inst.Value = src
        else
            if edited(inst.Source) then error(during) end
            local done, changed = false, false
            if okSES and SES ~= nil then
                done = pcall(function() SES:UpdateSourceAsync(inst, function(old)
                    if type(old) == "string" and edited(old) then
                        changed = true
                        return old
                    end
                    return src
                end) end)
            end
            if changed then error(during) end
            if not done then inst.Source = src end
        end
        inst:SetAttribute("__TAG__", TAG)
        -- v0.181.327: what was written, so a later push can tell a hand edit from HEAD's change
        local held = src
        if it.c == "StringValue" then held = inst.Value else held = inst.Source end
        inst:SetAttribute("FoundrySyncHash", string.format("%08x", fnv1a32(held)))
    end)
    if ok then table.insert(res.ok, i) else table.insert(res.fail, {i = i, e = tostring(err)}) end
    if i % 10 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''

# remove tagged instances whose file is gone at HEAD (deepest first); one that still has
# children afterwards (something Foundry did not make, or a file still at HEAD) is kept
SYNC_DELETE = r'''-- foundry-sync:delete
local HS = game:GetService("HttpService")
''' + _SYNC_FNV + r'''
local items = HS:JSONDecode(__ITEMS__)
local res = {deleted = {}, kept = {}}
for i, names in ipairs(items) do
    local inst = find(names)
    if inst ~= nil and inst:GetAttribute("__TAG__") ~= nil then
        if #inst:GetChildren() == 0 then
            inst:Destroy()
            table.insert(res.deleted, i)
        else
            table.insert(res.kept, i)
        end
    end
    if i % 25 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''


def _sync_luau(tpl: str, items, head: str = "", bundle: str = "") -> str:
    # the data last, so a path can never be read as a placeholder
    code = fill(tpl, tag=SYNC_TAG, head=luau_long(head[:12]), bundle=luau_long(bundle))
    return fill(code, items=luau_long(json.dumps(items, ensure_ascii=False)))


def _ls_tree(repo: str, rev: str, paths: list) -> list:
    if not paths:
        return []
    try:
        r = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", "--name-only", rev, "--",
                            *paths], capture_output=True, timeout=120, **_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        raise GateTooling(f"Studio push: git ls-tree failed: {e}") from None
    if r.returncode != 0:
        raise GateTooling("Studio push: git ls-tree failed: "
                          + r.stderr.decode("utf-8", "replace")[:300])
    return [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]


def _blobs(repo: str, rev: str, paths: list) -> dict:
    """{path: committed bytes at rev} in one `git cat-file --batch` (git show for many)."""
    if not paths:
        return {}
    inp = "".join(f"{rev}:{p}\n" for p in paths).encode("utf-8")
    try:
        r = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input=inp,
                           capture_output=True, timeout=300, **_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        raise GateTooling(f"Studio push: git cat-file failed: {e}") from None
    if r.returncode != 0:
        raise GateTooling("Studio push: git cat-file failed: "
                          + r.stderr.decode("utf-8", "replace")[:300])
    out, buf, i = {}, r.stdout, 0
    for p in paths:
        nl = buf.find(b"\n", i)
        if nl < 0:
            break
        head = buf[i:nl].decode("utf-8", "replace").split()
        i = nl + 1
        if len(head) == 3 and head[2].isdigit():
            n = int(head[2])
            if head[1] == "blob":
                out[p] = buf[i:i + n]
            i += n + 1
    return out


def _cat(repo: str, specs: list) -> list:
    """The bytes of each `rev:path` in `specs` (None = not a blob there), one `git cat-file`."""
    if not specs:
        return []
    try:
        r = subprocess.run(["git", "-C", repo, "cat-file", "--batch"],
                           input="".join(s + "\n" for s in specs).encode("utf-8"),
                           capture_output=True, timeout=300, **_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return [None] * len(specs)
    if r.returncode != 0:
        return [None] * len(specs)
    out, buf, i = [], r.stdout, 0
    for _ in specs:
        nl = buf.find(b"\n", i)
        if nl < 0:
            out.append(None)
            continue
        head = buf[i:nl].decode("utf-8", "replace").split()
        i = nl + 1
        got = None
        if len(head) == 3 and head[2].isdigit():
            n = int(head[2])
            if head[1] == "blob":
                got = buf[i:i + n]
            i += n + 1
        out.append(got)
    return out


def _tree_mounts(tree: dict) -> list:
    """rojo_mounts for a nested project (wally's package layout): the root's own $path
    counts (dm [])."""
    out = []

    def walk(node, dm):
        if not isinstance(node, dict):
            return
        p = node.get("$path")
        if isinstance(p, str):
            out.append((p.replace("\\", "/").rstrip("/"), list(dm)))
        for k, v in node.items():
            if not k.startswith("$"):
                walk(v, dm + [k])
    walk(tree or {}, [])
    return out


def _wally_entries(repo: str, src: str, dm: list) -> list:
    """[(repo path, names, class)] of a wally-installed folder, read from the working tree.
    A folder holding default.project.json is a nested Rojo project (every wally package
    is one): its tree decides what is synced, as Rojo does. Links are not followed."""
    base = os.path.realpath(repo)
    out: list = []

    def full(rel):
        return os.path.join(repo, *rel.split("/"))

    def inside(rel):
        rp = os.path.realpath(full(rel))
        return rp == base or rp.startswith(base + os.sep)

    def linked(f):
        # a symlink, or a Windows junction (islink is False for those on Python 3.12)
        return os.path.islink(f) or bool(getattr(os.path, "isjunction", lambda _: False)(f))

    def walk_path(rel, names, depth):
        f = full(rel)
        if depth > 40 or linked(f) or not inside(rel):
            return
        if os.path.isdir(f):
            walk_dir(rel, names, depth)
        elif os.path.isfile(f) and rojo_synced(rel):
            out.append((rel, list(names), rojo_class(rel)))

    def walk_dir(rel, names, depth):
        try:
            entries = sorted(os.listdir(full(rel)))
        except OSError:
            return
        if "default.project.json" in entries:
            try:
                with open(os.path.join(full(rel), "default.project.json"), encoding="utf-8-sig") as fh:
                    proj = json.load(fh)
            except (OSError, ValueError):
                proj = None
            if isinstance(proj, dict):
                for sub, sdm in _tree_mounts(proj.get("tree") or {}):
                    j = posix_join(rel, sub)
                    if j == rel or j.startswith(rel + "/"):     # never outside the package
                        walk_path(j, names + sdm, depth + 1)
                return
        for e in entries:
            if e in ROJO_INIT_NAMES and not linked(full(f"{rel}/{e}")) \
                    and inside(f"{rel}/{e}"):
                out.append((f"{rel}/{e}", list(names), rojo_class(e)))
        for e in entries:
            if e in ROJO_INIT_NAMES:
                continue
            child = f"{rel}/{e}"
            fc = full(child)
            # every child resolved: nothing outside the repo root is read (links, junctions)
            if linked(fc) or not inside(child):
                continue
            if os.path.isdir(fc):
                walk_dir(child, names + [e], depth + 1)
            elif rojo_synced(child):
                out.append((child, names + [_rojo_base(e)], rojo_class(e)))
    walk_path(src, list(dm), 0)
    return out


def posix_join(a: str, b: str) -> str:
    parts: list = []
    for seg in (a.rstrip("/") + "/" + b).split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


def script_map(repo: str, rev: str = "HEAD") -> dict:
    """{path: names tuple} of the Luau files mcp_push writes from git at rev: git mounts only,
    never a wally folder (Packages, ...) or the working tree. v0.181.329: what a slot's hand-back
    is checked against. Raises GateTooling when the project file cannot say."""
    project = project_at(repo, rev)
    if not isinstance(project, dict):
        raise GateTooling(f"default.project.json is not readable at {rev[:12]}")
    mounts = [m for m in rojo_mounts(project) if m[0].split("/", 1)[0] not in WALLY_DIRS]
    out: dict = {}
    for f in _ls_tree(repo, rev, sorted({src for src, _ in mounts})):
        if not f.endswith((".lua", ".luau")):
            continue
        for names, cls in rojo_targets(mounts, f):
            if cls is not None:
                out[f] = tuple(names)
    return out


def sync_plan(repo: str, rev: str = "HEAD") -> dict:
    """What mcp_push writes for `rev`: {targets: [{path, names, cls, src}], files: {path:
    bytes}, not_pushed: [{path, why}], roots: [service], keep: {names tuple}, wally: n}.
    Raises GateTooling when the project file or git cannot say (never guesses)."""
    project = project_at(repo, rev)
    if not isinstance(project, dict):
        raise GateTooling(f"Studio push: default.project.json is not readable at {rev[:12]}")
    mounts = rojo_mounts(project)
    if not mounts:
        raise GateTooling("Studio push: default.project.json mounts nothing")
    committed = _ls_tree(repo, rev, sorted({src for src, _ in mounts}))
    has = set(committed)
    wally = [(src, dm) for src, dm in mounts if src.split("/", 1)[0] in WALLY_DIRS
             and not any(f == src or f.startswith(src + "/") for f in has)]
    git_mounts = [m for m in mounts if m not in wally]
    entries: list = []
    for f in committed:
        for names, cls in rojo_targets(git_mounts, f):
            entries.append((f, names, cls, "head"))
    for src, dm in wally:
        if not os.path.isdir(os.path.join(repo, *src.split("/"))):
            raise GateTooling(f"Studio push: {src}/ is mounted but not installed (run `wally "
                              f"install` in the game checkout); nothing was pushed or deleted")
        for f, names, cls in _wally_entries(repo, src, dm):
            entries.append((f, names, cls, "worktree"))
    targets, not_pushed, seen = [], [], set()
    keep: set = set()
    for _, dm in mounts:
        for k in range(1, len(dm) + 1):
            keep.add(tuple(dm[:k]))
    for f, names, cls, src in entries:
        for k in range(1, len(names) + 1):
            keep.add(tuple(names[:k]))
        if cls is None:
            if f not in seen:
                seen.add(f)
                not_pushed.append({"path": f, "why": SYNC_NOT_PUSHED_MODEL
                                   if f.lower().endswith((".rbxm", ".rbxmx"))
                                   else SYNC_NOT_PUSHED_TYPE, "names": list(names)})
            continue
        targets.append({"path": f, "names": list(names), "cls": cls, "src": src})
    files = _blobs(repo, rev, sorted({t["path"] for t in targets if t["src"] == "head"}))
    for t in targets:
        if t["src"] == "worktree" and t["path"] not in files:
            try:
                with open(os.path.join(repo, *t["path"].split("/")), "rb") as fh:
                    files[t["path"]] = fh.read()
            except OSError as e:
                raise GateTooling(f"Studio push: cannot read {t['path']}: {e}") from None
    lost = [t["path"] for t in targets if t["path"] not in files]
    if lost:
        raise GateTooling(f"Studio push: {len(lost)} mapped file(s) not readable at "
                          f"{rev[:12]}: " + ", ".join(lost[:5]))
    if not targets:
        raise GateTooling("Studio push: no script is mapped by default.project.json at "
                          f"{rev[:12]}; nothing was pushed or deleted")
    # parents before children (an init script is its folder: it must exist first)
    targets.sort(key=lambda t: (len(t["names"]), t["names"]))
    # the folder mounts (a mount whose $path is a file is one target, not a folder): where
    # an untagged script HEAD does not map can hide (the adopt step looks there)
    leaf = {f for f, _, _, _ in entries}
    dir_roots = sorted({tuple(dm) for src, dm in mounts if dm and src not in leaf})
    return {"targets": targets, "files": files, "not_pushed": not_pushed,
            "roots": sorted({dm[0] for _, dm in mounts if dm}), "keep": keep,
            "dir_roots": [list(r) for r in dir_roots],
            "wally": sum(1 for t in targets if t["src"] == "worktree")}


def _sync_call(g, tpl: str, items, label: str, head: str = "", bundle: str = "") -> dict:
    text, err = g.edit(_sync_luau(tpl, items, head, bundle), label,
                       max(float(getattr(g, "call_timeout", 120) or 120), 120.0))
    got = None if err else extract_json(text)
    if not isinstance(got, dict):
        raise GateTooling(f"Studio push: {label} failed: {one_line(text, 300)}")
    return got


def _sync_scan(g, targets: list) -> list:
    out: list = []
    for i in range(0, len(targets), SYNC_SCAN_CHUNK):
        chunk = targets[i:i + SYNC_SCAN_CHUNK]
        got = _sync_call(g, SYNC_SCAN, [t["names"] for t in chunk],
                         f"sync scan {i + 1}-{i + len(chunk)} of {len(targets)}")
        r = got.get("r")
        if not isinstance(r, list) or len(r) != len(chunk):
            raise GateTooling(f"Studio push: the hash scan returned {len(r or [])} result(s) "
                              f"for {len(chunk)} path(s)")
        out += [x if isinstance(x, dict) else {} for x in r]
        if hasattr(g, "beat"):
            g.beat(f"push scan {i + len(chunk)}/{len(targets)}")
    return out


def _push_chunks(ks: list, targets: list, files: dict) -> list:
    """Push chunks: at most SYNC_PUSH_CHUNK files and SYNC_BUNDLE_BYTES of source each (a
    larger file goes alone)."""
    out, cur, size = [], [], 0
    for k in ks:
        n = len(files[targets[k]["path"]])
        if cur and (len(cur) >= SYNC_PUSH_CHUNK or size + n > SYNC_BUNDLE_BYTES):
            out.append(cur)
            cur, size = [], 0
        cur.append(k)
        size += n
    if cur:
        out.append(cur)
    return out


def _names(x) -> str:
    return ".".join(str(n) for n in x)


def sync_head(g, *, dry_run: bool = False, under_test=(), emit=None,
              adopt_clean: bool = False) -> dict:
    """studio_sync = mcp_push: put the scripts committed at HEAD into Studio (only what
    differs) and remove tagged instances whose file is gone. Returns the summary; raises
    GateTooling (a tooling stop with the reason) on anything it could not do, including a
    model file under test it cannot write. dry_run: scan only, nothing written.

    Adopt (after leaving Rojo, whose instances carry no tag): an untagged instance at a
    mapped path that already equals HEAD (same class, same hash) gets the tag, so a later
    deletion at HEAD removes it. Untagged scripts HEAD no longer maps ("untracked") and
    untagged instances of the wrong class ("conflicts") are never touched silently: they are
    listed by name; a conflict stops the push. adopt_clean (push --adopt-clean, asked for by
    the operator) deletes both kinds when they are scripts with no children."""
    say = emit or (lambda s: None)
    # v0.181.367: before anything is written; a dry run only reads (run_push says it there)
    if not dry_run and hasattr(g, "check_place"):
        g.check_place()
    head = g.head
    if not head:
        rc, out = g.run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
        head = (out or "").strip()
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
            raise GateTooling("Studio push: git rev-parse HEAD failed: " + head[:200])
    plan = sync_plan(g.repo, head)
    targets, files = plan["targets"], plan["files"]
    want = [fnv1a32_hex(files[t["path"]]) for t in targets]
    live = _sync_scan(g, targets)
    todo = [k for k, (t, x) in enumerate(zip(targets, live))
            if x.get("h") != want[k] or x.get("c") != t["cls"]]
    # v0.181.327 (D25): a script Foundry made whose Studio source differs from both what was
    # pushed last (FoundrySyncHash) and HEAD is a hand edit: left alone, exported, asked about
    from ... import studio_edits as SE
    record_error = ""
    try:
        rec = SE.load(g.repo)
    except (OSError, ValueError) as e:
        if not dry_run:
            raise GateTooling(f"Studio push: the Studio hand-edit record cannot be read ({e}); "
                              "nothing was pushed") from None
        rec, record_error = {"items": [], "discard": []}, str(e)[:200]
    allowed = SE.discards(rec)
    drift = [k for k in todo
             if live[k].get("t") is True and live[k].get("h") not in ("missing", "")
             and isinstance(live[k].get("p"), str) and live[k].get("p")
             and live[k].get("h") != live[k].get("p")
             and (tuple(targets[k]["names"]), live[k].get("h")) not in allowed]
    # v0.181.328: a script the Studio import took has no tag until its first push: one
    # Studio changed since the import (its hash then) is a hand edit too, never overwritten
    try:
        imp_hash, imp_sha, imp_paths = SE.imported(g.repo, rec)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        if not dry_run:
            raise GateTooling(f"Studio push: the Studio import's hashes cannot be read ({e}); "
                              "nothing was pushed") from None
        imp_hash, imp_sha, imp_paths = {}, "", {}
    if adopt_clean and imp_hash:
        raise GateTooling("Studio push: this game's scripts were imported from Studio, and "
                          "--adopt-clean would delete scripts that live only in the place (in "
                          "models, UI, or not taken by the import). Nothing was pushed; delete "
                          "a script you no longer want in Studio by hand")
    dset = set(drift)
    idrift = [k for k in todo if k not in dset and imp_hash
              and live[k].get("t") is False and live[k].get("h") not in ("missing", "", None)
              and live[k].get("c") == targets[k]["cls"]
              and tuple(targets[k]["names"]) in imp_hash
              and live[k].get("h") != imp_hash[tuple(targets[k]["names"])]
              and (tuple(targets[k]["names"]), live[k].get("h")) not in allowed]
    # in an imported game, an untagged script the import did not take (it stayed in the
    # place) where HEAD now maps a file is the owner's too: kept and asked, never overwritten
    odrift = [k for k in todo if k not in dset and imp_hash
              and k not in set(idrift)
              and live[k].get("t") is False and live[k].get("h") not in ("missing", "", None)
              and live[k].get("c") == targets[k]["cls"]
              and tuple(targets[k]["names"]) not in imp_hash
              and (tuple(targets[k]["names"]), live[k].get("h")) not in allowed]
    drift += idrift + odrift
    if drift:
        dset = set(drift)
        todo = [k for k in todo if k not in dset]
    missing = sum(1 for k in todo if live[k].get("h") == "missing")
    todo_set = set(todo)
    # (a kept hand edit is never adopted: the tag would mark Studio's version as pushed)
    adopt = [k for k, x in enumerate(live) if k not in todo_set and k not in dset
             and x.get("t") is False]
    conflicts = [k for k in todo if live[k].get("h") != "missing" and live[k].get("c")
                 and live[k].get("c") != targets[k]["cls"] and live[k].get("t") is False]
    got = _sync_call(g, SYNC_TAGGED, plan["roots"], "sync tagged scan")
    tagged = [x for x in got.get("tagged") or [] if isinstance(x, dict)
              and isinstance(x.get("n"), list)]
    gone = sorted({tuple(x["n"]) for x in tagged} - plan["keep"], key=lambda n: (-len(n), n))
    # v0.181.327: a script HEAD deleted that was edited by hand in Studio is kept, not deleted
    by_names = {tuple(x["n"]): x for x in tagged}
    gone_drift = [n for n in gone
                  if isinstance(by_names[n].get("p"), str) and by_names[n].get("p")
                  and isinstance(by_names[n].get("h"), str)
                  and by_names[n]["h"] != by_names[n]["p"]
                  and (n, by_names[n]["h"]) not in allowed]
    if gone_drift:
        gd = set(gone_drift)
        gone = [n for n in gone if n not in gd]
    # pushed before .327 (no hash) or left stale by an accepted edit, and equal to HEAD: stamp
    stamp = [k for k, (t, x) in enumerate(zip(targets, live))
             if x.get("t") is True and x.get("h") == want[k] and x.get("c") == t["cls"]
             and x.get("p") != want[k] and t["cls"] != "StringValue"]
    # untagged scripts under the folder mounts that HEAD does not map (models' insides and
    # other non-pushed files are Rojo's/the owner's, never counted)
    mapped = {tuple(t["names"]) for t in targets}
    foreign = [tuple(x["names"]) for x in plan["not_pushed"] if x.get("names")]
    untracked: list = []
    if plan.get("dir_roots"):
        got = _sync_call(g, SYNC_UNTRACKED, plan["dir_roots"], "sync untracked scan")
        seen: set = set()
        for x in got.get("u") or []:
            if not isinstance(x, dict) or not isinstance(x.get("n"), list):
                continue
            n = tuple(x["n"])
            if n in seen or n in mapped or any(n[:len(f)] == f for f in foreign):
                continue
            seen.add(n)
            untracked.append({"names": list(n), "cls": str(x.get("c") or ""),
                              "children": int(x.get("k") or 0)})
    # v0.181.328: an imported script whose file HEAD no longer has (renamed or deleted before
    # its first push gave it a tag) is deleted when Studio still holds it unchanged since the
    # import (checked again at the delete); changed since, it is a hand edit, kept and asked
    imp_gone: list = []
    imp_gone_drift: list = []
    if imp_hash:
        tree = set()
        rc_t, out_t = g.run_cmd(["git", "ls-tree", "-r", "--name-only", head], g.repo, 120)
        if rc_t != 0:
            raise GateTooling("Studio push: git ls-tree HEAD failed: " + (out_t or "")[:200])
        tree = {x.strip() for x in (out_t or "").splitlines() if x.strip()}
        cand = [list(n) for n in imp_hash if n not in mapped and imp_paths.get(n)
                and imp_paths[n] not in tree]
        if cand:
            sc = _sync_scan(g, [{"names": n} for n in cand])
            for n, x in zip(cand, sc):
                if x.get("t") is not False or x.get("h") in ("missing", "", None):
                    continue
                if x.get("h") == imp_hash[tuple(n)]:
                    imp_gone.append(n)
                elif (tuple(n), x.get("h")) not in allowed:
                    imp_gone_drift.append({"path": imp_paths[tuple(n)], "names": list(n),
                                           "hash": x.get("h"), "tag": imp_sha, "gone": True})
            ig = {tuple(n) for n in imp_gone} | {tuple(d["names"]) for d in imp_gone_drift}
            untracked = [u for u in untracked if tuple(u["names"]) not in ig]
    untracked.sort(key=lambda u: (-len(u["names"]), u["names"]))
    under = set(under_test or ())
    models = [x["path"] for x in plan["not_pushed"] if x["path"] in under]
    iset, oset = set(idrift), set(odrift)
    drift_rows = [{"path": targets[k]["path"], "names": list(targets[k]["names"]),
                   "hash": live[k].get("h"),
                   # an imported script's base is the commit the import landed as; a script
                   # that stayed in the place has none (only discard is offered)
                   "tag": imp_sha if k in iset else "" if k in oset
                   else str(live[k].get("g") or ""),
                   "was": str(live[k].get("p") or "")}
                  for k in drift]
    drift_rows += imp_gone_drift
    unmapped: list = []
    if gone_drift:
        found = _gone_paths(g, [by_names[n] for n in gone_drift], head)
        for n in gone_drift:
            x = by_names[n]
            if n in found:
                drift_rows.append({"path": found[n], "names": list(n), "hash": x["h"],
                                   "tag": str(x.get("g") or ""), "gone": True,
                                   "was": str(x.get("p") or "")})
            else:
                unmapped.append(_names(list(n)))
    res = {"head": head, "targets": len(targets), "differ": len(todo), "missing": missing,
           "changed": len(todo) - missing, "unchanged": len(targets) - len(todo),
           "gone": len(gone), "pushed": 0, "deleted": 0, "kept": [], "failed": [],
           "not_pushed": plan["not_pushed"], "wally": plan["wally"], "dry_run": dry_run,
           "models_under_test": models, "adopted": 0, "to_adopt": len(adopt),
           "untracked": [_names(u["names"]) for u in untracked],
           "conflicts": [f"{_names(targets[k]['names'])} ({live[k].get('c')}, HEAD needs a "
                         f"{targets[k]['cls']})" for k in conflicts],
           "cleaned": [], "clean_kept": [], "requests": 0,
           "hand_edits": [d["path"] for d in drift_rows], "hand_edits_branch": "",
           "hand_edits_unmapped": unmapped, "stamped": 0, "record_error": record_error,
           "imported": bool(imp_hash), "import_gone": [_names(n) for n in imp_gone],
           "import_deleted": 0}
    if dry_run:
        return res
    # items whose scripts Studio no longer holds at the recorded hash are superseded
    current = {targets[k]["path"]: live[k].get("h") for k in range(len(targets))}
    current.update({d["path"]: d["hash"] for d in drift_rows})
    try:
        SE.reconcile(g.repo, current)
    except (OSError, ValueError, TimeoutError) as e:
        raise GateTooling(f"Studio push: the Studio hand-edit record cannot be written ({e}); "
                          "nothing was pushed") from None
    if drift_rows:
        items = _export_hand_edits(g, drift_rows, head)
        res["hand_edits_branch"] = ", ".join(i["branch"] for i in items) or \
            "already recorded"
        hit = [d["path"] for d in drift_rows if d["path"] in under]
        if hit:
            raise GateTooling(
                f"Studio push: {len(hit)} script(s) this sprint changes were edited by hand in "
                f"Studio and left alone: {', '.join(hit[:6])} (branch {res['hand_edits_branch']}). "
                "The owner accepts, merges or discards them in the Inbox; the sprint waits")
    if models:
        raise GateTooling("Studio push (mcp_push) cannot write model files, and these are "
                          "under test: " + ", ".join(models[:6]) + ". Models live in the place: "
                          "change the model in Studio (the plan says the sprint changes models), "
                          "keep a .rbxm only as a snapshot under assets/models/ (not in the "
                          "project map), and list what the tests need in "
                          + PLACE_INSTANCES_FILE + "; or set [roblox] studio_sync = rojo")
    if conflicts and imp_hash:
        raise GateTooling(f"Studio push: {len(conflicts)} instance(s) Foundry did not make have "
                          "the wrong class for HEAD (left alone): " + "; ".join(res["conflicts"][:6])
                          + ". This game's scripts came from Studio: check them in Studio and "
                          "change the class or the committed file by hand")
    if conflicts and not adopt_clean:
        raise GateTooling(f"Studio push: {len(conflicts)} instance(s) Foundry did not make have "
                          "the wrong class for HEAD (left alone): " + "; ".join(res["conflicts"][:6])
                          + ". Run `studio_gate --sync mcp_push push --adopt-clean` once (it "
                          "deletes untagged scripts HEAD no longer maps, scripts with no children "
                          "only), or fix them in Studio by hand")
    if adopt_clean:
        clean = [list(targets[k]["names"]) for k in conflicts] + \
                [u["names"] for u in untracked if u["children"] == 0]
        if clean:
            r = _sync_call(g, SYNC_CLEAN, clean, "sync adopt-clean")
            res["cleaned"] = [_names(clean[int(n) - 1]) for n in r.get("deleted") or []
                              if isinstance(n, (int, float)) and 1 <= int(n) <= len(clean)]
            res["clean_kept"] = [_names(clean[int(n) - 1]) for n in r.get("kept") or []
                                 if isinstance(n, (int, float)) and 1 <= int(n) <= len(clean)]
            res["untracked"] = [x for x in res["untracked"] if x not in set(res["cleaned"])]
    if adopt:
        r = _sync_call(g, SYNC_ADOPT, [targets[k]["names"] for k in adopt], "sync adopt", head)
        res["adopted"] = len(r.get("adopted") or [])
    for i in range(0, len(stamp), 250):
        ks = stamp[i:i + 250]
        r = _sync_call(g, SYNC_STAMP, [{"n": targets[k]["names"], "h": want[k]} for k in ks],
                       f"sync stamp {i + 1}-{i + len(ks)} of {len(stamp)}")
        res["stamped"] += len(r.get("stamped") or [])
    if todo:
        port = g.bridge.start()
        g.bridge.serve({targets[k]["path"]: files[targets[k]["path"]] for k in todo})
        failed = []
        during: list = []       # v0.181.337: changed in Studio between the scan and the write
        done = 0
        for ks in _push_chunks(todo, targets, files):
            bundled = [k for k in ks if _utf8(files[targets[k]["path"]])]
            bid = g.bridge.bundle([targets[k]["path"] for k in bundled]) if bundled else ""
            url = f"http://127.0.0.1:{port}/b/{bid}" if bid else ""
            items = []
            for k in ks:
                it = {"n": targets[k]["names"], "c": targets[k]["cls"]}
                h = str(live[k].get("h") or "")
                if re.fullmatch(r"[0-9a-f]{8}", h):
                    it["h"] = h         # v0.181.337: as scanned; changed since = left alone
                if k in bundled:
                    it["k"] = targets[k]["path"]
                else:
                    it["u"] = (f"http://127.0.0.1:{port}/f/"
                               + urllib.parse.quote(targets[k]["path"], safe="/"))
                items.append(it)
            res["requests"] += (1 if bid else 0) + len(ks) - len(bundled)
            r = _sync_call(g, SYNC_PUSH, items,
                           f"sync push {done + 1}-{done + len(ks)} of {len(todo)}", head,
                           bundle=url)
            done += len(ks)
            okn = {int(n) for n in r.get("ok") or [] if isinstance(n, (int, float))}
            left = set()
            for f in r.get("fail") or []:
                if isinstance(f, dict) and isinstance(f.get("i"), (int, float)) \
                        and 1 <= int(f["i"]) <= len(ks):
                    if "changed in Studio during the push" in str(f.get("e") or "") \
                            and "h" in items[int(f["i"]) - 1]:
                        # a hand edit, not a failure: asked about below, never written over
                        during.append(ks[int(f["i"]) - 1])
                        left.add(int(f["i"]))
                        continue
                    failed.append(f"{targets[ks[int(f['i']) - 1]]['path']}: "
                                  f"{one_line(f.get('e'), 200)}")
            lost = [targets[ks[n - 1]]["path"] for n in range(1, len(ks) + 1)
                    if n not in okn and n not in left
                    and not any(x.startswith(targets[ks[n - 1]]["path"] + ":")
                                for x in failed)]
            failed += [f"{p}: no answer for it" for p in lost]
            res["pushed"] += len(okn)
            if hasattr(g, "beat"):
                g.beat(f"push {done}/{len(todo)}")
        res["failed"] = failed
        if failed:
            raise GateTooling(f"Studio push failed for {len(failed)} of {len(todo)} file(s) "
                              f"at HEAD {head[:12]}: " + "; ".join(failed[:4]))
        if during:
            # v0.181.337 (gap audit): edited in Studio while the push ran: kept and asked
            # about now, like any hand edit (its base: the commit it was last pushed from)
            sc = _sync_scan(g, [targets[k] for k in during])
            def base_of(k):
                # as drift_rows: an untagged script the import took is based on the import's
                # commit; one that stayed in the place has no base; a tagged one, its tag
                if live[k].get("t") is False and imp_hash:
                    return imp_sha if tuple(targets[k]["names"]) in imp_hash else ""
                return str(live[k].get("g") or "")
            rows = [{"path": targets[k]["path"], "names": list(targets[k]["names"]),
                     "hash": x.get("h"), "tag": base_of(k), "was": str(live[k].get("p") or "")}
                    for k, x in zip(during, sc) if x.get("h") not in ("missing", "", None)
                    and x.get("h") != live[k].get("h")]
            # (the same hash as the scan read: an editor draft differs, not Studio's source;
            # nothing to export, and the script still holds old code: a push failure below)
            draft = [targets[k]["path"] for k, x in zip(during, sc)
                     if x.get("h") in ("missing", "", None) or x.get("h") == live[k].get("h")]
            made = _export_hand_edits(g, rows, head) if rows else []
            res["edited_during"] = [d["path"] for d in rows]
            res["hand_edits"] = list(res["hand_edits"]) + res["edited_during"]
            if made:
                res["hand_edits_branch"] = ", ".join(
                    x for x in [res["hand_edits_branch"]] + [i["branch"] for i in made] if x)
        if during and draft:
            raise GateTooling(f"Studio push: {len(draft)} script(s) are open in a Studio script "
                              f"editor with an unsaved draft that differs from the script, so "
                              f"the push left them alone (HEAD {head[:12]}): "
                              + ", ".join(draft[:4]) + ". Close or save the editor in Studio, "
                              "then retry the sprint")
        skip = set(during)
        # the push itself is checked: what was written must now hash as HEAD
        checked = [k for k in todo if k not in skip]
        again = _sync_scan(g, [targets[k] for k in checked]) if checked else []
        bad = [targets[k]["path"] for k, x in zip(checked, again)
               if x.get("h") != want[k] or x.get("c") != targets[k]["cls"]]
        if bad:
            raise GateTooling(f"Studio push: {len(bad)} file(s) still differ from HEAD "
                              f"{head[:12]} after the push: " + ", ".join(bad[:6]))
        hit = [targets[k]["path"] for k in during if targets[k]["path"] in under]
        if hit:
            raise GateTooling(
                f"Studio push: {len(hit)} script(s) this sprint changes were edited by hand in "
                f"Studio and left alone: {', '.join(hit[:6])} (branch "
                f"{res['hand_edits_branch'] or 'already recorded'}). "
                "The owner accepts, merges or discards them in the Inbox; the sprint waits")
        used = {(tuple(targets[k]["names"]), live[k].get("h")) for k in todo
                if k not in skip and (tuple(targets[k]["names"]), live[k].get("h")) in allowed}
        if used:
            # an answer is used once: the same hand edit made again is asked about again
            sid = SE.studio_id()        # another Studio's answers are that Studio's to use
            try:
                SE.update(g.repo, lambda d: d.update(discard=[
                    x for x in d["discard"] if SE.studio_of(x) != sid
                    or (tuple(x.get("names") or []), str(x.get("hash") or "")) not in used]))
            except (OSError, ValueError, TimeoutError):
                pass
    if gone:
        r = _sync_call(g, SYNC_DELETE, [list(n) for n in gone], "sync delete tagged")
        res["deleted"] = len(r.get("deleted") or [])
        res["kept"] = [".".join(gone[int(n) - 1]) for n in r.get("kept") or []
                       if isinstance(n, (int, float)) and 1 <= int(n) <= len(gone)]
    if imp_gone:
        r = _sync_call(g, SYNC_DELETE_IMPORTED,
                       [{"n": n, "h": imp_hash[tuple(n)]} for n in imp_gone],
                       "sync delete imported")
        res["import_deleted"] = len(r.get("deleted") or [])
        res["kept"] += [_names(imp_gone[int(n) - 1]) for n in r.get("kept") or []
                        if isinstance(n, (int, float)) and 1 <= int(n) <= len(imp_gone)]
    say(sync_summary(res))
    return res


def _gone_paths(g, rows: list, head: str) -> dict:
    """{names tuple: repo path} of tagged scripts HEAD deleted, from the project map at the
    commit each was pushed from (only one that is an ancestor of HEAD)."""
    from ... import studio_edits as SE
    out: dict = {}
    plans: dict = {}
    for x in rows:
        tag = str(x.get("g") or "")
        base = SE.base_of(g.repo, tag, head) or next(iter(SE.oldest_kept(g.repo, tag, head)), "")
        if not base:
            continue
        if base not in plans:
            try:
                plans[base] = {tuple(t["names"]): t["path"] for t in sync_plan(g.repo, base)
                               ["targets"] if t["src"] == "head"}
            except GateTooling:
                plans[base] = {}
        p = plans[base].get(tuple(x["n"]))
        if p:
            out[tuple(x["n"])] = p
    return out


def _export_hand_edits(g, rows: list, head: str) -> list:
    """Read the hand-edited scripts' Studio sources and record them (studio_edits.export):
    branches on top of the commits they were pushed from, and open items for the Inbox."""
    from ... import studio_edits as SE
    try:
        held = SE.held(SE.load(g.repo))
    except (OSError, ValueError) as e:
        raise GateTooling(f"Studio push: the Studio hand-edit record cannot be read ({e}); "
                          "nothing was pushed") from None
    rows = [d for d in rows if (d["path"], d["hash"]) not in held]    # already recorded
    if not rows:
        return []
    got: list = []
    for i in range(0, len(rows), 20):
        chunk = rows[i:i + 20]
        r = _sync_call(g, SYNC_READ, [d["names"] for d in chunk],
                       f"sync read hand edits {i + 1}-{i + len(chunk)} of {len(rows)}")
        out = r.get("r")
        if not isinstance(out, list) or len(out) != len(chunk):
            raise GateTooling("Studio push: reading the hand-edited scripts returned "
                              f"{len(out or [])} result(s) for {len(chunk)}")
        for d, x in zip(chunk, out):
            src = x.get("s") if isinstance(x, dict) else None
            if not isinstance(src, str):
                raise GateTooling(f"Studio push: {d['path']} could not be read from Studio")
            if fnv1a32_hex(src.encode("utf-8")) != d["hash"]:
                raise GateTooling(f"Studio push: {d['path']} changed in Studio while it was read; "
                                  "nothing was pushed, try again")
            got.append({**d, "source": src})
    try:
        return SE.export(g.repo, got, head)
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as e:
        raise GateTooling(f"Studio push: the hand edits could not be exported ({e}); nothing "
                          "was pushed over them") from None


def _utf8(b: bytes) -> bool:
    try:
        b.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def sync_summary(res: dict) -> str:
    np = res.get("not_pushed") or []
    dry = res.get("dry_run")
    out = (f"STUDIO PUSH (studio_sync = mcp_push) at HEAD {str(res.get('head'))[:12]}: "
           f"{res.get('targets')} mapped file(s), {res.get('differ')} differed "
           f"({res.get('missing')} missing, {res.get('changed')} changed)"
           + ("" if dry else f", pushed {res.get('pushed')}")
           + (f" in {res.get('requests')} bridge request(s)" if res.get("requests") else "")
           + f"; {res.get('gone')} Foundry-made instance(s) gone at HEAD"
           + ("" if dry else f", deleted {res.get('deleted')}")
           + (f", kept {len(res['kept'])} that still hold children" if res.get("kept") else "")
           + (f"; {res.get('to_adopt')} untagged instance(s) already HEAD"
              + (" (would be adopted)" if dry else f", adopted {res.get('adopted')}")
              if res.get("to_adopt") else "")
           + (f"; {res.get('wally')} wally package file(s) from the working tree"
              if res.get("wally") else ""))
    if res.get("hand_edits_unmapped"):
        out += (f"; KEPT {len(res['hand_edits_unmapped'])} hand-edited script(s) HEAD deleted "
                "(no file to export them to): " + ", ".join(res["hand_edits_unmapped"][:6]))
    if res.get("hand_edits"):
        out += (f"; HAND EDITS {len(res['hand_edits'])} left alone in Studio"
                + (f" (branch {res['hand_edits_branch']})" if res.get("hand_edits_branch") else "")
                + ": " + ", ".join(res["hand_edits"][:6]))
    if res.get("cleaned"):
        out += f"; ADOPT-CLEAN deleted {len(res['cleaned'])}: " + ", ".join(res["cleaned"][:6])
    if res.get("conflicts"):
        out += (f"; WRONG CLASS (untagged) {len(res['conflicts'])}: "
                + ", ".join(res["conflicts"][:6]))
    if res.get("import_gone"):
        out += (f"; IMPORTED, GONE AT HEAD {len(res['import_gone'])} (unchanged since the "
                "import; deleted): " + ", ".join(res["import_gone"][:6]))
    if res.get("untracked") and res.get("imported"):
        out += (f"; IN THE PLACE ONLY {len(res['untracked'])} script(s) not in git (left "
                "alone): " + ", ".join(res["untracked"][:6])
                + (" ..." if len(res["untracked"]) > 6 else ""))
    elif res.get("untracked"):
        out += (f"; UNTRACKED {len(res['untracked'])} untagged script(s) HEAD does not map "
                "(still in Studio; `push --adopt-clean` deletes them): "
                + ", ".join(res["untracked"][:6]) + (" ..." if len(res["untracked"]) > 6 else ""))
    if np:
        out += (f"; NOT PUSHED {len(np)}: " + ", ".join(x["path"] for x in np[:6])
                + (" ..." if len(np) > 6 else "") + " (models and non-script files)")
    return out


# v0.181.330 (plan 11 R3): a game without Rojo keeps its models in the place (scripts in git,
# models in Studio). tests/place_instances.json names the instances its tests need from the
# place: {"instances": [["Workspace", "Map", "Arena"], "ServerStorage.Enemies", ...]}
# (a list of names, or one string split on "."); the gate checks they exist before testing.
PLACE_INSTANCES_FILE = "tests/place_instances.json"
MAX_PLACE_INSTANCES = 500
SYNC_INSTANCES = r'''-- foundry-sync:instances
local HS = game:GetService("HttpService")
local function have(names)
    -- FindService: a service the place does not have is missing (GetService would make it)
    local ok, inst = pcall(function() return game:FindService(names[1]) end)
    if not ok then return nil end
    for i = 2, #names do
        if inst == nil then return nil end
        inst = inst:FindFirstChild(names[i])
    end
    return inst
end
local items = HS:JSONDecode(__ITEMS__)
local res = {missing = {}}
for i, names in ipairs(items) do
    if have(names) == nil then table.insert(res.missing, i) end
    if i % 100 == 0 then task.wait() end
end
return HS:JSONEncode(res)
'''


def place_instances(repo: str, rev: str = "HEAD") -> Optional[list]:
    """The instances tests/place_instances.json at rev names ([names list]); None when the
    file is not there. Raises GateTooling when it is there but unreadable, too long, or git
    cannot say (never guesses)."""
    if PLACE_INSTANCES_FILE not in _ls_tree(repo, rev, [PLACE_INSTANCES_FILE]):
        return None
    text = show_at(repo, rev, PLACE_INSTANCES_FILE)
    if text is None:
        raise GateTooling(f"{PLACE_INSTANCES_FILE} could not be read at {rev[:12]}")
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise GateTooling(f"{PLACE_INSTANCES_FILE} is not JSON ({e})") from None
    rows = doc.get("instances") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise GateTooling(f"{PLACE_INSTANCES_FILE} needs an \"instances\" list")
    if len(rows) > MAX_PLACE_INSTANCES:
        raise GateTooling(f"{PLACE_INSTANCES_FILE} lists {len(rows)} instances; at most "
                          f"{MAX_PLACE_INSTANCES} are checked (list fewer, or their parents)")
    out = []
    for x in rows:
        names = x.split(".") if isinstance(x, str) else x
        if not isinstance(names, list) or not names or not all(
                isinstance(n, str) and n and len(n) <= 100 for n in names) or len(names) > 32:
            raise GateTooling(f"{PLACE_INSTANCES_FILE}: {str(x)[:80]!r} is not an instance path "
                              "(a list of names, or one string split on \".\")")
        out.append([str(n) for n in names])
    return out


def _instance_name(names: list) -> str:
    # a name with a dot in it is shown as a list, so it never reads as a path
    return ".".join(names) if not any("." in n for n in names) else json.dumps(names)


def check_place_instances(g, emit=None) -> Optional[list]:
    """The check for the instances the tests need from the place (R3): a PASS row when Studio
    has every one. A missing one is the place's problem, not the code's: a row, then a tooling
    stop naming them (the owner, or a sprint that changes models, adds them in Studio; nothing
    is tested over a place without them). None when the game lists none."""
    want = place_instances(g.repo, getattr(g, "head", "") or "HEAD")
    if not want:
        return None
    got = _sync_call(g, SYNC_INSTANCES, want, f"place instances ({len(want)})")
    miss = [_instance_name(want[int(i) - 1]) for i in got.get("missing") or []
            if str(i).isdigit() and 0 < int(i) <= len(want)]
    from foundry_coordinator import studio_edits as _SE
    sid = _SE.studio_id()
    where = f"{sid}'s Studio" if sid else "the place"
    if miss:
        line = (f"{len(miss)} of {len(want)} instance(s) the tests need are not in {where}: "
                + ", ".join(miss[:10]) + (" ..." if len(miss) > 10 else ""))
        g.raw("place instances", "", line)
        g.add(check("host.place_instances", "FAIL", line, required=False))
        raise GateTooling(line + ". Models live in the place: add them in Studio (and save the "
                          "place" + (", the slot's too" if sid else "") + "), then gate again; "
                          "nothing was tested")
    line = f"{where} has all {len(want)} instance(s) the tests need"
    g.raw("place instances", "", line)
    g.add(check("host.place_instances", "PASS", line))
    return miss


def push_studio(g, mode: str, under_test=(), emit=None):
    """The push step before a Studio step's verify: sync_head in mcp_push mode (a check row
    and a raw-log line), nothing in rojo mode. v0.181.330: mcp_push and manual also check the
    instances the tests need from the place (tests/place_instances.json). Raises GateTooling
    on failure."""
    if mode == "manual":
        check_place_instances(g, emit=emit)
        return None
    if mode != "mcp_push":
        return None
    if hasattr(g, "status"):
        g.status("push", "studio_sync = mcp_push")
    res = sync_head(g, under_test=under_test, emit=emit)
    line = sync_summary(res)
    g.raw("studio push", "", line)
    g.add(check("host.studio_push", "PASS", line))
    if res.get("hand_edits_unmapped"):
        g.add(check("host.studio_hand_edits_kept", "FAIL",
                    f"{len(res['hand_edits_unmapped'])} hand-edited script(s) HEAD deleted were "
                    "kept in Studio (no commit to export them from): "
                    + ", ".join(res["hand_edits_unmapped"][:10]) + ". Delete them in Studio by "
                    "hand once their content is safe", required=False))
    if res.get("hand_edits"):
        g.hand_edits = list(res["hand_edits"])
        g.add(check("host.studio_hand_edits", "FAIL",
                    f"{len(res['hand_edits'])} script(s) edited by hand in Studio were left alone "
                    f"(branch {res.get('hand_edits_branch')}): " + ", ".join(res["hand_edits"][:10])
                    + ". The owner accepts, merges or discards them in the Inbox",
                    required=False))
    if res.get("untracked") and res.get("imported"):
        # v0.181.328: a game imported from Studio keeps scripts that live only in the place
        g.add(check("host.studio_place_only", "SKIP",
                    f"{len(res['untracked'])} script(s) live only in the place (not in git; "
                    "Foundry leaves them alone): " + ", ".join(res["untracked"][:10]),
                    required=False))
    elif res.get("untracked"):
        # advisory: a script HEAD deleted may still run in Studio (made before the switch
        # from Rojo); never deleted without the operator's push --adopt-clean
        g.add(check("host.studio_untracked", "FAIL",
                    f"{len(res['untracked'])} untagged script(s) in Studio that HEAD does not "
                    "map (they still run): " + ", ".join(res["untracked"][:10])
                    + ". Run `studio_gate --sync mcp_push push --adopt-clean` once to delete "
                    "them (scripts with no children only)", required=False))
    check_place_instances(g, emit=emit)
    return res


# ---- the runner ------------------------------------------------------------------
def default_run_cmd(argv: list, cwd: str, timeout: float) -> tuple:
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, **_NO_WINDOW)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).rstrip()
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s: {' '.join(argv)}"
    except OSError as e:
        return 127, f"cannot run {argv[0]}: {e}"


ENVELOPE_KEYS = {"result", "returnValue", "output", "error"}


def unwrap_community(r: dict) -> dict:
    """robloxstudio-mcp wraps every eval in a JSON envelope. eval_*_runtime:
    {"ok":..,"bridge":"ok","result":"<value>","output":[..],"error":..}; execute_luau
    (the bridge path): {"success":..,"returnValue":"<value>","output":[..],"message":..,
    "error":..}. A table value arrives JSON-encoded inside the string. Hand back the
    printed output plus the flattened value as plain text (live runs 2026-10-20: without
    this every suite tallied pass=0, AS_C16's 12 array lines tallied 0, and the S28/S39
    bridges' `returnValue` came back empty). Fail closed: any `error`, ok:false,
    success:false or an error-typed output entry marks the result as an error."""
    try:
        d = json.loads(r.get("text") or "")
    except (ValueError, TypeError):
        return r
    if not isinstance(d, dict) or not (ENVELOPE_KEYS & set(d)):
        return r
    parts, err = [], False
    for o in d.get("output") or []:
        if isinstance(o, dict):
            kind = str(o.get("messageType") or o.get("level") or o.get("type") or "").lower()
            if "error" in kind or kind == "err":
                err = True
            parts.append(str(o.get("message", json.dumps(o))))
        else:
            parts.append(str(o))
    for key in ("result", "returnValue"):
        if d.get(key) is not None:
            parts.append(flatten_value(d[key]))
    if d.get("error"):
        parts.append("ERROR: " + str(d["error"]))
    out = dict(r)
    out["text"] = "\n".join(p for p in parts if p != "")
    out["is_error"] = (bool(r.get("is_error")) or err or bool(d.get("error"))
                       or d.get("ok") is False or d.get("success") is False)
    return out


BOOT_RE = re.compile(r"GateRunner\"\)+\.boot\(\)")


def boot_ok(text: str, err: bool) -> tuple:
    """(ok, reason) for a boot CALL 1/2: no tool error, a `PASS: BOOT` line, no FAIL line."""
    if err:
        return False, "tool error/timeout: " + one_line(text)
    lines = [ln.strip() for ln in (text or "").splitlines()]
    bad = next((ln for ln in lines if ln.startswith("FAIL")), None)
    if bad:
        return False, bad[:200]
    if not any(ln.startswith("PASS: BOOT") for ln in lines):
        return False, "no 'PASS: BOOT' line: " + one_line(text)
    return True, next(ln for ln in lines if ln.startswith("PASS: BOOT"))[:200]


def console_delta(before: Optional[list], after: Optional[list]) -> list:
    """Console lines that appeared between two get_console_output reads."""
    if before is None or after is None:
        return []
    if after[:len(before)] == before:
        return after[len(before):]
    left = collections.Counter(before)
    out = []
    for ln in after:
        if left[ln] > 0:
            left[ln] -= 1
        else:
            out.append(ln)
    return out


class GateInterrupted(Exception):
    """SIGTERM / CTRL_BREAK: unwind through the finally blocks (stop the playtest,
    close the MCP children) and write an ERROR verdict."""


class Gate:
    def __init__(self, repo: str, sprint: str, mode: str, *, place: Optional[str] = None,
                 official=None, community=None, run_cmd: Callable = default_run_cmd,
                 call_timeout: float = 120.0, out=print, run_id: str = "",
                 create_dir: bool = True, sync: str = "rojo"):
        self.repo = os.path.abspath(repo)
        self.sprint, self.mode = sprint, mode
        # v0.181.299: how Studio gets HEAD (rojo | mcp_push | manual; sync_mode())
        self.sync = sync if sync in SYNC_MODES else "rojo"
        self.run_id = run_id or ""
        # No --place: the single open Studio is used (the workstation's place file is
        # named after a restore, e.g. place_master_restore3.rbxl, not the project);
        # with several Studios open, --place picks one on BOTH servers (official
        # studio_id, community instance_id) and anything ambiguous is refused.
        self.place = place
        self._official, self._community = official, community
        self._owned = []
        self._conn_err: dict = {}
        self.run_cmd = run_cmd
        self.call_timeout = call_timeout
        self.out = out
        self.checks, self.captures = [], []
        self.regression = None
        self.started = time.time()
        self.head = None
        self.index = None
        self.gate_dir = os.path.join(self.repo, ".plan", "tmp", "gate", sprint)
        if create_dir:                       # a --dry-run never writes into the repo
            os.makedirs(self.gate_dir, exist_ok=True)
        self.raw_path = None
        self.verdict_path = None
        self._raw = []
        self.bridge = RepoBridge(self.repo, rev=lambda: self.head or "HEAD")
        self.console_base = None
        self._playing = False
        # players > 1: start_playtest / stop_playtest drive a multiplayer_playtest (2026-10-30)
        self.players = 1
        self.mp_ran: set = set()
        self._last_end = None
        self._all_results: dict = {}
        # `calls` mode (2026-10-27, STUDIO_GATE_SCRIPTED_PLAN.md): the live lines file, the
        # display CALL numbers (the full selection's numbering), budgets and the MCP
        # failure counter. All inert (None / empty / 0) in the other modes.
        self.lines = None                    # LinesWriter
        self.capture_log: list = []          # CAPTURE_READY frames the runner took
        self.disp: dict = {}                 # studio CALL n -> display CALL n
        self.group_budget_s: Optional[float] = None
        self._group_deadline: Optional[float] = None
        self.mcp_fail_limit = 0              # consecutive MCP transport failures -> tooling
        self._mcp_fail = 0
        self.last_verify_text = ""
        self.boot_text = ""                  # the first green boot pair (ledger evidence)
        self.boot_tried = False              # some playtest ran the boot gate (pass or fail)
        self._place_rule = False             # False = not read yet (place_rule())
        self._place_bad = ""                 # why edit() refuses (check_place)
        self._account_ok = False             # v0.181.371: check_account passed in this run
        self._place_guard = ""               # Luau in front of every edit() (place_rule.guard)

    # ---- clients ----------------------------------------------------------------
    def _connect(self, kind: str) -> M.McpClient:
        """A failed connect is cached for the run: every later call fails at once
        instead of spawning a new server and waiting init_timeout again (M2)."""
        if kind in self._conn_err:
            raise M.McpError(f"{kind}: connect failed earlier in this run: {self._conn_err[kind]}")
        try:
            c = M.connect(kind)
        except M.McpError as e:
            self._conn_err[kind] = str(e)[:300]
            raise
        self._owned.append(c)
        return c

    @property
    def official(self) -> M.OfficialStudio:
        if self._official is None:
            self._official = M.OfficialStudio(self._connect("official"), place=self.place)
        if isinstance(self._official, M.McpClient):
            self._official = M.OfficialStudio(self._official, place=self.place)
        return self._official

    @property
    def community(self):
        if self._community is None:
            self._community = M.CommunityStudio(self._connect("community"), place=self.place)
        if isinstance(self._community, M.McpClient):
            self._community = M.CommunityStudio(self._community, place=self.place)
        return self._community

    def preflight(self):
        """Both servers up and bound to ONE Studio before any Studio step; raises
        McpError (-> ERROR verdict, exit 2) otherwise (M2, M10)."""
        if self.place_rule() is not None:       # until check_place passed, edit() writes nothing
            self._place_bad = f"{PR.START}: not checked. {PR.NOTHING}"
        self.official.resolve()
        com = self.community
        if isinstance(com, M.CommunityStudio):
            com.resolve()
            self.raw("preflight", "", f"official={self.official.studio_name} "
                                      f"community={com.place_name or '?'} instance={com.instance_id or '-'}")
        self.check_place(both=True)

    # ---- which place (v0.181.367) -------------------------------------------------
    def place_rule(self) -> Optional[dict]:
        """The places this run may use (place_rule.rule), read once; None = nothing to check.
        GateTooling when the ids it needs cannot be read."""
        if self._place_rule is False:
            try:
                self._place_rule = PR.rule(
                    self.repo, strict=PLACE_TEST_ONLY, flag=PLACE_IDS,
                    show=lambda p: show_at(self.repo, self.head or "HEAD", p))
            except PR.PlaceRuleError as e:
                self._place_bad = (f"{PR.START}: the TEST and LIVE place ids cannot be read: "
                                   f"{e}. {PR.NOTHING}")
                raise GateTooling(self._place_bad) from None
        return self._place_rule

    def _open_place(self, r: dict, wait: float = 0.0) -> tuple:
        """(place id, universe id) of the open Studio, from the DataModel itself. A Studio in a
        playtest answers in the Server one. Asked twice, and until `wait` seconds are over.
        A place that would pass without its universe id is no answer while a LIVE universe is set.
        GateTooling when Studio does not say."""
        last, end, k = "", time.monotonic() + wait, 0
        while k < 4 or k % 2 or time.monotonic() < end:
            if k and not k % 2:
                time.sleep(PLACE_RETRY_S)
            dm = "Server" if k % 2 else "Edit"
            k += 1
            try:
                got = self.official.execute_luau(PR.PLACE_READ, dm,
                                                 timeout=min(self.call_timeout, 60.0))
                last = str(got.get("text") or "")
                m = None if got.get("is_error") else PR.PLACE_RE.search(last)
                if m and r["live_universes"] and int(m.group(1)) and not int(m.group(2)) \
                        and not PR.refusal(r, int(m.group(1)), 0):
                    last = (f"place {m.group(1)} has no universe id yet, so it could be in the "
                            "LIVE one")
                elif m:
                    return int(m.group(1)), int(m.group(2))
            except M.McpError as e:
                last = str(e)
        raise GateTooling("Studio place check: the Studio MCP timed out or did not say which "
                          f"place is open ({one_line(last, 200)}). {PR.NOTHING}")

    def _community_place(self, wait: float = 0.0) -> Optional[int]:
        """The place id the community server's Studio has; None when it does not say. `wait`: a
        playtest that is still ending can leave its Studios in the server's list for a moment."""
        com = self.community
        if not isinstance(com, M.CommunityStudio):
            return None
        end = time.monotonic() + wait
        try:
            while True:
                try:
                    com.resolve()              # the Studios it has now, not the run's first ones
                    break
                except M.McpError:
                    if time.monotonic() >= end:
                        raise
                    time.sleep(PLACE_RETRY_S)
            if com.place_id is not None:
                return com.place_id
            # an older server lists no placeId: ask Studio
            r = unwrap_community(com.call_tool("execute_luau", {"code": PR.PLACE_READ},
                                               timeout=min(self.call_timeout, 60.0)))
        except M.McpError as e:
            raise GateTooling("Studio place check: the community Studio MCP timed out or did "
                              f"not say which place it has ({one_line(str(e), 200)}). "
                              f"{PR.NOTHING}") from None
        m = None if r.get("is_error") else PR.PLACE_RE.search(str(r.get("text") or ""))
        if not m:
            raise GateTooling("Studio place check: the community Studio MCP timed out or did "
                              f"not say which place it has ({one_line(r.get('text'), 200)}). "
                              f"{PR.NOTHING}")
        return int(m.group(1))

    def check_account(self, wait: float = 0.0) -> None:
        """v0.181.371: on a slot whose Roblox account is recorded, Studio must be signed in to it
        before anything is written or played. Once per run; nothing is read without a record."""
        if self._account_ok:
            return
        try:
            want = PR.account_wanted()
        except PR.PlaceRuleError as e:
            self._place_bad = f"{PR.ACCOUNT_START}: {e}. {PR.NOTHING}"
            raise GateTooling(self._place_bad) from None
        if not want:
            return
        self._place_bad = f"{PR.ACCOUNT_START}: not checked. {PR.NOTHING}"
        last, end, k, got = "", time.monotonic() + wait, 0, ""
        # a Studio that is still starting says 0 or cannot say: asked again until `wait` ends
        while (not got and (k < 4 or k % 2)) or (got in ("", "0", "?") and time.monotonic() < end):
            if k and not k % 2:
                time.sleep(PLACE_RETRY_S)
            dm = "Server" if k % 2 else "Edit"
            k += 1
            nonce = os.urandom(6).hex()
            try:
                r = self.official.execute_luau(PR.account_read(nonce), dm,
                                               timeout=min(self.call_timeout, 60.0))
                last = str(r.get("text") or "")
                if not r.get("is_error"):     # an error (Server outside a playtest) keeps the
                    got = PR.account_said(last, nonce) or got      # last real answer
            except M.McpError as e:
                last = str(e)
        if not got:
            raise GateTooling("Studio account check: the Studio MCP timed out or did not say "
                              f"which Roblox account is signed in ({one_line(last, 200)}). "
                              f"{PR.NOTHING}")
        why = PR.account_refusal(want, got)
        self.raw("account check", "", why or f"Roblox user {got}")
        if why:
            self._place_bad = why
            raise GateTooling(why)
        self._account_ok, self._place_bad = True, ""

    def check_place(self, both: bool = False, wait: float = 0.0) -> None:
        """Raise GateTooling unless the open Studio has a place this run may write to and play
        (place_rule.py). `both`: the community server, which plays and captures, must be on the
        same place as the official one, which writes. `wait`: how long a Studio that does not
        answer yet is asked."""
        self.check_account(wait)
        r = self.place_rule()
        if r is None:
            return
        # until the check passes, edit() writes nothing (a run's own clean-up too)
        self._place_bad = f"{PR.START}: not checked. {PR.NOTHING}"
        place, universe = self._open_place(r, wait)
        why = PR.refusal(r, place, universe)
        if not why and both:
            other = self._community_place(wait)
            if other is not None and other != place:
                why = (f"{PR.START}: the two Studio MCP servers are on different places (the "
                       f"official one: {place}, the community one: {other}). {PR.NOTHING}. "
                       f"Close the other Studio and keep only {PR.wanted(r)} open")
        self.raw("place check", "", why or f"place {place} universe {universe}: "
                 + (PR.wanted(r) if r["strict"] else "not LIVE"))
        if why:
            self._place_bad = why
            raise GateTooling(why)
        self._place_bad, self._place_guard = "", PR.guard(r, place)

    def close(self):
        self.bridge.stop()
        for c in self._owned:
            with contextlib.suppress(Exception):
                c.close()

    # ---- raw log / status -------------------------------------------------------
    def raw(self, label: str, payload: str, text: str):
        self._raw.append(f"--- {time.strftime('%H:%M:%S')} {label}\n>>> {payload}\n<<< {text}\n")

    def status(self, phase: str, progress: str = ""):
        write_json(os.path.join(self.gate_dir, "status.json"),
                   {"sprint": self.sprint, "pid": os.getpid(), "started": self.started,
                    "phase": phase, "progress": progress, "updated": time.time(), "mode": self.mode,
                    "run_id": self.run_id, "playing": self._playing})
        self._phase, self._progress, self._beat_at = phase, progress, time.monotonic()

    # 2026-11-18 POL-7: between "starting" and "preflight" the runner reads every stored
    # verdict and diffs each against HEAD (carry_plan, preexisting_plan) and wrote nothing;
    # with 134 verdicts that outlasted the coordinator's no-progress stop
    # ([studio_calls] stale_status_minutes), which killed a runner that was working. Those
    # loops now say where they are. Every git call in them has its own timeout and the run
    # its own limit, so a step that really hangs is still stopped.
    BEAT_EVERY_S = 5.0

    def beat(self, progress: Optional[str] = None) -> None:
        """status.json again from inside a long preparation step: the same phase, `progress`
        (None = as it was), at most every BEAT_EVERY_S. Nothing before the first status()."""
        phase = getattr(self, "_phase", None)
        if phase is None:
            return
        if time.monotonic() - getattr(self, "_beat_at", 0.0) < self.BEAT_EVERY_S:
            return
        with contextlib.suppress(Exception):
            self.status(phase, getattr(self, "_progress", "") if progress is None else progress)

    def add(self, c: dict):
        self.checks.append(c)
        return c

    # ---- tool calls (never raise; tool errors come back as (text, True)) ---------
    def edit(self, code: str, label: str = "edit", timeout: Optional[float] = None) -> tuple:
        if self._place_bad:                      # v0.181.367: check_place did not pass
            raise GateTooling(self._place_bad)
        text, err = self._call(label, code, lambda: self.official.execute_luau(
            self._place_guard + code, "Edit", timeout=timeout or self.call_timeout))
        if self._place_guard and err and PR.MOVED in (text or ""):
            self._place_bad = one_line(text[text.index(PR.MOVED):], 300)
            raise GateTooling(self._place_bad)
        return text, err

    def vm(self, vm: str, code: str, label: str, timeout: Optional[float] = None) -> tuple:
        t = timeout or self.call_timeout
        if vm == "edit":
            return self.edit(fresh_require(code), label, t)
        tool = {"server": "eval_server_runtime", "client": "eval_client_runtime"}.get(vm)
        if tool is None:
            return f"UNKNOWN: no tool for vm={vm}", True
        return self._call(label, code, lambda: unwrap_community(
            self.community.call_tool(tool, {"code": code}, timeout=t)))

    def _call(self, label: str, payload: str, fn) -> tuple:
        try:
            r = fn()
            text, err = r["text"], r["is_error"]
            self._mcp_fail = 0
        except M.McpError as e:
            text, err = f"UNKNOWN: {e}", True
            if is_transport_failure(e):
                self._mcp_fail += 1
        self.raw(label + (" [tool error]" if err else ""), payload, text)
        if self.mcp_fail_limit and self._mcp_fail >= self.mcp_fail_limit:
            # calls mode: the MCP servers are gone (Studio closed, plugin disconnected):
            # a tooling ERROR, never a red gate built from tool errors
            raise GateTooling(f"{self._mcp_fail} MCP connect/transport failures in a row "
                              f"(last: {one_line(text, 300)})")
        return text, err

    # ---- calls-mode output hooks (no-ops without a LinesWriter) -------------------
    def _dn(self, n) -> int:
        """The display CALL number of a studio CALL number (identity outside calls mode)."""
        return self.disp.get(n, n) if isinstance(n, int) else n

    def emit(self, text: str) -> None:
        if self.lines is not None:
            self.lines.line(text)

    def _plan_capture_glob(self, relp: str, path: str) -> Optional[str]:
        """The image glob under docs/evidence/ in the sprint's own plan
        (docs/progress/<sprint>_PLAN.md in the gate's repo) that `relp` matches, if the
        resolved `path` stays inside the repo's docs/evidence/; else None."""
        ev = os.path.abspath(os.path.join(self.repo, "docs", "evidence"))
        if not path.startswith(ev + os.sep):
            return None
        try:
            with open(os.path.join(self.repo, "docs", "progress", f"{self.sprint}_PLAN.md"),
                      encoding="utf-8", errors="replace") as f:
                plan = f.read()
        except OSError:
            return None
        return plan_capture_glob(plan, relp)

    def capture_ready(self, text: str, suite: str = "") -> None:
        """2026-10-29 AS-P5: a suite CALL that stages a frame prints `CAPTURE_READY <path> ...`
        and expects the host to take it before the next CALL restores the scene; the runner
        never did, so the frame was never taken. Take the game viewport (capture_screenshot,
        no Studio chrome) to <path> (only under docs/evidence/<sprint>/, .png) and log
        `CAPTURE <path> runtime=...` + `PASS:`/`FAIL: CAPTURE ...` in the lines file and the
        run's capture log (never in the suite's own text: its PASS count is the tally's)."""
        # 2026-10-30 GF-LOOP1: plans also name .jpg frames; the PNG is converted (Pillow)
        for m in re.finditer(r"^CAPTURE_READY\s+(\S+\.(?:png|jpe?g|webp))\b(.*)$", text, re.M | re.I):
            relp, rest = m.group(1).replace("\\", "/"), m.group(2).strip()
            out = []
            want = f"docs/evidence/{self.sprint}/"
            path = os.path.abspath(os.path.join(self.repo, *relp.split("/")))
            parts = relp.split("/")

            def norm(s):
                return str(s or "").upper().replace("-", "_")
            # another sprint's own frame, staged by that sprint's suite run as regression here
            other = (len(parts) >= 4 and parts[0] == "docs" and parts[1] == "evidence"
                     and ".." not in parts and bool(suite)
                     and norm(parts[2]) == norm(suite) and norm(suite) != norm(self.sprint))
            # 2026-11-30 FIN-6s2: a sprint that re-shoots another sprint's frames runs that
            # sprint's suite (VIS_2a) and lists its frames by image glob in its own plan: the
            # plan wins over the regression skip, else the granted glob is never reached.
            if other and self._plan_capture_glob(relp, path):
                other = False
            if other:
                # 2026-11-02 AS-AI1: a regression suite (AS_P5) staged its own sprint's frame;
                # the refusal was a FAIL line and turned a gate red whose suites all passed.
                # That frame is the other sprint's evidence, not this one's: noted, not taken.
                out.append(f"NOTE: CAPTURE {relp} - skipped: another sprint's frame "
                           f"({parts[2]}, staged by its regression suite); not "
                           f"{self.sprint}'s evidence, nothing written")
            elif not (own := (relp.startswith(want) and ".." not in parts and path.startswith(
                    os.path.abspath(os.path.join(self.repo, *want.rstrip("/").split("/")))))) \
                    and not (by_plan := self._plan_capture_glob(relp, path)):
                out.append(f"FAIL: CAPTURE {relp} - refused: a capture path must be under {want}")
            else:
                if not own:
                    # 2026-11-30 FIN-6s2: the sprint's own plan lists this image glob
                    out.append(f"CAPTURE {relp} allowed by plan glob {by_plan} "
                               f"(docs/progress/{self.sprint}_PLAN.md)")
                # 2026-10-31 GF-RT1: phone frames (lunchbox_390x844.png) were taken at the
                # play viewport (1920x1080) and saved under phone names; the sprint could
                # never make a valid one (23 attempts). A frame names its size with
                # `viewport=WxH` on the line or a `_WxH` file-name suffix: the runner sizes
                # the play client to it, takes the frame, checks its size, and restores.
                want = capture_size(relp, rest)
                resized = bool(want and want != PLAY_VIEWPORT)
                png, why, obstructed = None, "", ""
                if resized:
                    why = self.set_play_viewport(f"capture {want[0]}x{want[1]}", [], want)
                    if why:
                        why = f"could not size the play client to {want[0]}x{want[1]}: {why}"
                if not why:
                    hidden, obstructed = hide_studio_modal()
                    if obstructed:
                        out.append(f"NOTE: CAPTURE {relp} - {obstructed}")
                    elif hidden:
                        out.append(f"NOTE: CAPTURE {relp} - hid Studio's {STUDIO_MODAL_TITLE} "
                                   f"window before the screenshot")
                if not why and not obstructed:
                    try:
                        r = self.community.call_tool("capture_screenshot", {"format": "png"},
                                                     timeout=self.call_timeout)
                        png = None if r["is_error"] else next(
                            (b for mime, b in r["images"] if "png" in mime), None)
                        why = "" if png else one_line(r["text"], 200)
                    except Exception as e:                        # noqa: BLE001
                        why = f"{type(e).__name__}: {e}"[:200]
                if resized:
                    self.set_play_viewport("capture restore", [])
                got = png_size(png) if png is not None else None
                if obstructed:
                    out.append(f"FAIL: CAPTURE {relp} - Studio's {STUDIO_MODAL_TITLE} window "
                               f"could not be hidden")
                elif png is not None and want and not (
                        got and abs(got[0] - want[0]) <= VIEWPORT_TOLERANCE_PX
                        and abs(got[1] - want[1]) <= VIEWPORT_TOLERANCE_PX):
                    out.append(f"FAIL: CAPTURE {relp} - got {got[0] if got else '?'}x"
                               f"{got[1] if got else '?'}, want {want[0]}x{want[1]} "
                               f"(no file written)")
                    png = None
                elif png is None:
                    out.append(f"FAIL: CAPTURE {relp} - no PNG from capture_screenshot: {why}")
                if png is not None:
                    size = f"{got[0]}x{got[1]}" if got else "?"
                    data, why = png, ""
                    if relp.lower().endswith(".webp"):            # v0.181.379: half the room, every pixel
                        try:
                            data = evidence_images.to_webp(png)
                        except Exception as e:                    # noqa: BLE001
                            data, why = None, f"{type(e).__name__}: {e}"[:200]
                    elif not relp.lower().endswith(".png"):
                        try:
                            import io
                            from PIL import Image
                            buf = io.BytesIO()
                            Image.open(io.BytesIO(png)).convert("RGB").save(buf, "JPEG",
                                                                            quality=92)
                            data = buf.getvalue()
                        except Exception as e:                    # noqa: BLE001
                            data, why = None, f"{type(e).__name__}: {e}"[:200]
                if png is not None and data is None:
                    out.append(f"FAIL: CAPTURE {relp} - "
                               f"{'WebP' if relp.lower().endswith('.webp') else 'JPEG'} conversion failed: {why}")
                elif png is not None:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as f:
                        f.write(data)
                    out.append(f"CAPTURE {relp} {rest}".strip())
                    out.append(f"PASS: CAPTURE {relp} {size} written by the runner at CAPTURE_READY")
            self.capture_log.extend(out)
            if self.lines is not None:
                for ln in out:
                    self.lines.line(ln)

    def emit_call(self, c: dict, payload: str, text: str, err: bool, note: str = "") -> None:
        """A CALL header plus its raw result, as the session's lines file shows it."""
        if self.lines is None:
            return
        dn = self._dn(c["n"])
        tool = call_tool_name(c)
        # a bridge line's "capture ... as CALL <n>'s result" carries Studio's (page-local) plan
        # number; the lines file speaks display numbers (2026-10-28: "CALL 44 ... as CALL 3's")
        payload = re.sub(r"\bas CALL \d+'s result", f"as CALL {dn}'s result", str(payload))
        start = self.lines.count + 1
        self.lines.line(f"CALL {dn} [vm={c.get('vm')}] {tool}{note} :: {one_line(payload, 4000)}")
        self.lines.raw(text if not err or str(text).startswith("FAIL: GATE")
                       else f"FAIL: GATE call {dn} error - {one_line(text)}")
        self.lines.mark(dn, start)

    # ---- host checks (tools/gate.ps1 port) --------------------------------------
    def host_checks(self, files: list, tier: str = "B") -> dict:
        self.status("host", "0/7")
        rc, head = self.run_cmd(["git", "rev-parse", "HEAD"], self.repo, 30)
        head = head.strip()
        if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", head):
            self.head = head
            self.add(check("host.head", "PASS", head[:7]))
        else:
            self.add(check("host.head", "FAIL", "git rev-parse failed: " + head[:200]))
        if files:
            rc, dirty = 0, []
            for some in in_batches(files):
                r, st = self.run_cmd(["git", "status", "--porcelain", "--"] + some, self.repo, 60)
                rc = rc or r
                dirty += [ln for ln in st.splitlines() if ln.strip()]
            self.add(check("host.clean_tree", "PASS" if rc == 0 and not dirty else "FAIL",
                           "files under test committed" if rc == 0 and not dirty else
                           "not committed (R-C): " + "; ".join(dirty)[:300]))
        else:
            self.add(check("host.clean_tree", "FAIL", "no files under test (--files / plan files[])"))
        _, a = self.run_cmd(["git", "diff", "--stat"], self.repo, 60)
        _, b = self.run_cmd(["git", "diff", "--stat", "--ignore-cr-at-eol"], self.repo, 60)
        self.add(check("host.crlf", "PASS" if a == b else "FAIL",
                       "" if a == b else "CRLF-only churn in the working tree"))
        expect = self._hash_maps(files)
        if tier == "C":
            _, d = self.run_cmd(["git", "diff", "--stat", "HEAD~1", "--", "src", "tests"], self.repo, 60)
            self.add(check("host.no_code", "PASS" if not d.strip() else "FAIL",
                           "" if not d.strip() else "src/tests changed since the previous commit (tier C)"))
        self.status("host", "5/7")
        lune = shutil.which("lune")
        if not lune:
            self.add(check("lune.specs", "FAIL", "lune not on PATH; run rokit install"))
            self.add(check("lune.negative_control", "FAIL", "lune not on PATH; run rokit install"))
        else:
            rc, o = self.run_cmd([lune, "run", "tests/lune/run.luau"], self.repo, 600)
            self.raw("host lune", "lune run tests/lune/run.luau", o)
            ok, line = lune_passed(rc, o, r"LUNE \d+/\d+ (PASS|FAIL)")
            self.add(check("lune.specs", "PASS" if ok else "FAIL", line or o[-200:]))
            rc, o = self.run_cmd([lune, "run", "tests/lune/run.luau", "--", "--negative"], self.repo, 600)
            self.raw("host lune negative", "lune run tests/lune/run.luau -- --negative", o)
            ok, line = lune_passed(rc, o, r"NEGATIVE CONTROL (PASS|FAIL)")
            self.add(check("lune.negative_control", "PASS" if ok else "FAIL",
                           "" if ok else line or o[-200:]))
        self.status("host", "7/7")
        return expect

    def _hash_maps(self, files: list) -> dict:
        ps = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        script = os.path.join(self.repo, "tools", "hash_fnv.ps1")
        jp = os.path.join(self.gate_dir, "gate_expect.json")
        jf = os.path.join(self.gate_dir, "gate_expect_full.json")
        for p in (jp, jf):                      # never read a stale map from an earlier run
            with contextlib.suppress(OSError):
                os.remove(p)
        # file names reach `pwsh -Command`: only plain repo paths (PowerShell also treats
        # U+2018-U+201B as quotes, so escaping alone is not enough; M7)
        unsafe = [f for f in files if not SAFE_PATH_RE.fullmatch(f) or ".." in f.split("/")]
        if unsafe:
            self.add(check("host.hash_expect", "FAIL", "unsafe file name(s) under test: "
                           + ", ".join(repr(f) for f in unsafe)[:300]))
            return {}
        # 2026-10-29 (HK-CLEAN1): a file the sprint deleted is not at HEAD; hash_fnv.ps1
        # errored on it and the whole map failed. Deleted files are not under test in Studio.
        gone = _absent_at(self.repo, self.head or "HEAD", files)
        if gone:
            self.raw("host hash_fnv", "files deleted at HEAD (not hashed)", "\n".join(gone))
            files = [f for f in files if f not in gone]

        def q(s):
            return "'" + s.replace("'", "''") + "'"

        def run(arg: str) -> tuple:
            cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", f"& {q(script)} -Rev HEAD {arg}"]
            rc, o = self.run_cmd(cmd, self.repo, 300)
            self.raw("host hash_fnv", " ".join(cmd), "\n".join(ln for ln in o.splitlines()
                                                              if not ln.startswith("REV ")))
            return rc, o

        n1 = n2 = None
        expected: dict = {}
        # hash_fnv.ps1 writes Join-Path (Get-Location) $Json, so -Json must be relative to
        # the repo (the cwd here); an absolute path became "C:\repo\C:\..." (live run 2026-10-20)
        if files:
            n1 = 0
            for some in in_batches(files):       # one map a batch, put together below
                with contextlib.suppress(OSError):
                    os.remove(jp)
                _, o1 = run("-Paths " + ",".join(q(f) for f in some)
                            + f" -Json {q(rel(self.repo, jp))}")
                n = next((m.group(1) for m in map(HASH_RE.match, o1.splitlines()) if m), None)
                got: dict = {}
                with contextlib.suppress(OSError, ValueError):
                    with open(jp, encoding="utf-8-sig") as f:
                        got = (json.load(f) or {}).get("files") or {}
                n1 = None if n is None or n1 is None else n1 + int(n)
                expected.update(got)
        _, o2 = run(f"-All -Json {q(rel(self.repo, jf))}")
        n2 = next((m.group(1) for m in map(HASH_RE.match, o2.splitlines()) if m), None)
        ok = n2 is not None and (n1 is not None or not files)
        self.add(check("host.hash_expect", "PASS" if ok else "FAIL",
                       f"files={n1} full={n2}" if ok else "hash_fnv.ps1 did not report PASS for both maps",
                       artifacts=[rel(self.repo, jp), rel(self.repo, jf)]))
        return expected if n1 is not None else {}

    def live_verify(self, expect: dict, cid: str = "host.live_hash",
                    running: Optional[set] = None):
        """Studio sources == HEAD for the files under test. GateRunner.verifyLive knows
        src/ and its MOUNTED_TESTS; files it reports `SKIP (unmounted)` are resolved here
        from default.project.json at HEAD (tests/lib/* -> ReplicatedStorage.TestLib.*;
        live run 2026-10-20 reported matched=0/0 for the three TestLib files). Never PASS
        with 0 matched; a Studio-loaded file mounted nowhere is UNKNOWN with its name.
        File types Rojo never syncs (README.md, .gitkeep, *.meta.json) are not sent:
        GateRunner would look for them in Studio and count them unresolved."""
        self.last_verify_all = ""                 # what every script was before this read
        expect = {p: h for p, h in (expect or {}).items() if rojo_synced(p)}
        # 2026-10-29 AS-REG1: binary model files (.rbxm/.rbxmx) have no Source for verifyLive
        # to hash; all 31 came back live=missing ("unresolved") and blocked the run as a
        # stale sync with mismatched=0. They are not source-verifiable: noted, not counted
        models = sorted(p for p in expect if p.lower().endswith((".rbxm", ".rbxmx")))
        expect = {p: h for p, h in expect.items() if p not in models}
        model_note = ("\n" + f"NOTE {len(models)} model file(s) (.rbxm/.rbxmx) are not "
                      f"source-verifiable in Studio, not counted: " + ", ".join(models[:8])
                      + (" ..." if len(models) > 8 else "")) if models else ""
        if not expect:
            if models:
                if self._verify_baseline(cid, running, model_note):
                    return
                self.last_verify_text = model_note.strip()
                self.add(check(cid, "SKIP", "only model files under test (not source-"
                               "verifiable)", required=False))
                return
            self.add(check(cid, "UNKNOWN", "no hash map for the files under test"))
            return
        code = (FRESH_GATE + 'return __freshGate()'
                f".verifyLive({luau_value(expect)})")
        text, err = self.edit(code, "verifyLive")
        self.last_verify_text = (flatten_value(text) if not err
                                 else f"UNKNOWN: {one_line(text)}") + model_note
        m = VERIFY_RE.search(text or "")
        if err or not m:
            self.add(check(cid, "UNKNOWN", (text or "")[:200]))
            return
        matched, total, mism, unres = map(int, m.groups())
        skipped = [p for p in re.findall(r"^SKIP \(unmounted\) (\S+)", text or "", re.M) if p in expect]
        mounts = rojo_mounts(project_at(self.repo, self.head or "HEAD") or {})
        extra = {p: rojo_resolve(mounts, p) for p in skipped}
        unmounted = [p for p, dm in extra.items() if not dm]
        extra = {p: dm for p, dm in extra.items() if dm}
        detail = [m.group(0)]
        if extra:
            paths = sorted({d for dm in extra.values() for d in dm})
            t2, e2 = self.edit(fill(LIVE_HASH, paths=luau_value(paths)), "live hash (Rojo mounts)")
            got = None if e2 else extract_json(t2)
            if not isinstance(got, dict):
                self.add(check(cid, "UNKNOWN", "Rojo-mount hash read failed: " + one_line(t2)))
                return
            for p, dm in sorted(extra.items()):
                lives = [str(got.get(d) or "missing") for d in dm]
                want = str(expect.get(p))
                total += 1
                word = "MATCH" if all(x == want for x in lives) else "MISMATCH"
                self.last_verify_text += f"\n{word} {p} live={'/'.join(lives)} head={want}"
                if all(x == want for x in lives):
                    matched += 1
                elif "missing" in lives:
                    unres += 1
                    detail.append(f"UNRESOLVED {p} live={'/'.join(lives)} head={want}")
                else:
                    mism += 1
                    detail.append(f"MISMATCH {p} live={'/'.join(lives)} head={want}")
        # tests/lune/** run headless in Lune and are never mounted in Studio (UI-02a, 2026-10-20)
        studio = [p for p in unmounted if p.startswith(("src/", "tests/"))
                  and not p.startswith("tests/lune/") and rojo_synced(p)]
        # 2026-10-29: a check file of a suite this run does not execute is not under test in
        # Studio; track backend-1 landed tests/S57a_check.lua unmounted and it blocked three
        # unrelated sprints' scripted runs (GF-FIX1, HK-TEST1, UI-SKIN2)
        if running is not None:
            idle = [p for p in studio if re.fullmatch(r"tests/[^/]+_check\.lua", p)
                    and p[len("tests/"):-len(".lua")] not in running]
            if idle:
                self.last_verify_text += ("\nNOTE unmounted check file(s) of suites this run "
                                          "does not execute: " + ", ".join(idle))
                studio = [p for p in studio if p not in idle]
        # 2026-10-29 GF-SAVE1: a bridge suite's file (loader = "bridge", e.g. S05_check) is
        # sent to Studio from HEAD by the runner (inside the call since v0.181.393), never
        # mounted: Studio's loaded copy does not matter, so it is never "not mounted anywhere"
        bridged = {f"tests/{e.get('file')}.lua" for e in (self.index or {}).get("entries") or []
                   if isinstance(e, dict) and e.get("file") and is_bridge_entry(e)}
        served = [p for p in studio if p in bridged]
        if served:
            self.last_verify_text += ("\nNOTE bridge suite file(s) served from HEAD by the "
                                      "runner (no mount needed): " + ", ".join(served))
            studio = [p for p in studio if p not in served]
        summary = f"matched={matched}/{total} mismatched={mism} unresolved={unres}"
        if extra:
            self.last_verify_text += (f"\nVERIFY {summary} skipped=0 (with the Rojo-mounted "
                                      f"files GateRunner reported unmounted)")
        if mism or unres:
            self.add(check(cid, "FAIL", "; ".join([summary] + detail[1:])))
        elif studio:
            self.add(check(cid, "UNKNOWN", f"{summary}; not mounted anywhere in Studio "
                           f"(GateRunner or default.project.json): " + ", ".join(studio)))
        elif matched == 0:
            if self._verify_baseline(cid, running, "\n" + self.last_verify_text):
                return
            self.add(check(cid, "SKIP", f"{summary}; no Studio-loaded file under test",
                           required=False))
        else:
            self.add(check(cid, "PASS", summary))

    BASELINE_FILES = ("tests/GateRunner.lua", "tests/RegressionIndex.lua")

    def _verify_baseline(self, cid: str, running: Optional[set], note: str) -> bool:
        """2026-10-30 AS-P7: only clip data / models were under test, so PRE-PLAY verify was a
        SKIP and recorded no loaded fingerprint; every later gate PASS read 'unknown' in the
        ledger and the sprint used 19 sessions. Verify the always-loaded harness files (and the
        running suites' own check files) from the full HEAD map instead. True when done."""
        if getattr(self, "_in_baseline", False):
            return False
        files = self._full_map()
        if files is None:
            return False
        # `running` holds GateRunner file names ("AS_P7_check")
        want = list(self.BASELINE_FILES) + [f"tests/{s}.lua" for s in sorted(running or ())]
        base = {p: files[p] for p in want if p in files}
        if not base:
            return False
        self._in_baseline = True
        try:
            self.live_verify(base, cid=cid, running=running)
        finally:
            self._in_baseline = False
        self.last_verify_text = ("NOTE nothing Studio-loaded is under test: verified the "
                                 "harness baseline " + ", ".join(sorted(base))
                                 + "\n" + self.last_verify_text + note)
        return True

    def _full_map(self) -> Optional[dict]:
        """{path: hash} of every script under src/ and tests/ at HEAD, from git (v0.181.370: read
        from the host half's file before, which the sprint's own folder holds). None when git
        cannot say."""
        head = self.head or "HEAD"
        got = getattr(self, "_map", None)
        if got is None or got[0] != head:
            try:
                names = [p for p in _ls_tree(self.repo, head, ["src", "tests"])
                         if p.endswith((".lua", ".luau")) and "\n" not in p]
                blobs = _blobs(self.repo, head, names)
            except GateTooling as e:
                self.raw("files at HEAD", "", str(e))
                return None
            if len(blobs) != len(names):
                return None
            got = self._map = (head, {p: fnv1a32_hex(b) for p, b in blobs.items()})
        return dict(got[1]) or None

    FULL_CHUNK = 250                     # scripts per read
    last_verify_all = ""

    def uses(self, suites: list, play: bool = False) -> set:
        """What a hand edit in Studio may not touch while this runs: every file the suites
        `suites` use (suite_inputs) and the gate's own scripts. Code that cannot be read, or a
        run that judges the game itself (`play`: stories, wiring, touch): the whole game."""
        if self.sync != "mcp_push" or not (suites or play):
            return set()
        every = set(self._full_map() or {})
        out = {f for f in every if f in ("tests/GateRunner.lua", "tests/RegressionIndex.lua",
                                         "tests/GateData.lua") or f.startswith("tests/lib/")}
        if play:
            out |= {f for f in every if f.startswith("src/")}
        got = suite_inputs(self.repo, self.head or "HEAD", self.index or {}) if suites else ({},)
        if got is None:
            return every
        return out | {f for sid in suites for f in got[0].get(sid, ())}

    def verify_all(self, cid: str) -> dict:
        """Every script default.project.json puts into Studio equals HEAD, not only the files
        under test. v0.181.370: a shared module nobody had copied, or a hand edit left in Studio,
        was played and passed. The hashes and the places come from git and are compared here, not
        by the game's GateRunner (which is one of the scripts). A script that differs is a FAIL
        with its name. One of src/ that Studio does not have is a FAIL for a game held to its TEST
        place and a note for AnimalUprising, whose place files leave some out on purpose. What
        cannot be read is UNKNOWN. What is not compared is named. Returns the check."""
        self.last_verify_all = ""
        files = self._full_map()
        if files is None:
            self.add(check(cid, "UNKNOWN", "the scripts at HEAD could not be read from git"))
            return self.checks[-1]
        bridged = {f"tests/{e.get('file')}.lua" for e in (self.index or {}).get("entries") or []
                   if isinstance(e, dict) and e.get("file") and is_bridge_entry(e)}
        # hand edits the push left alone wait for the owner and nothing this run judges uses them
        # (one that does stopped the push): named in host.studio_hand_edits, other work goes on (D25)
        kept = set(getattr(self, "hand_edits", None) or ())
        rest = sorted(p for p in files if not p.startswith("tests/lune/") and p not in bridged
                      and p not in kept)
        project = project_at(self.repo, self.head or "HEAD")
        # an optional mount is served by Rojo; the push leaves it out
        mounts = rojo_mounts(project or {}, optional=self.sync == "rojo")
        where = {p: [names for names, _ in rojo_targets(mounts, p)] for p in rest}
        nowhere = [p for p in rest if not where[p] and p.startswith("src/")]
        items = [(p, names) for p in rest for names in where[p]]
        if not items:
            self.add(check(cid, "UNKNOWN", "default.project.json at HEAD puts no script of src/ or "
                                           "tests/ into Studio"))
            return self.checks[-1]
        same: set = set()
        differ: dict = {}
        missing: list = []
        for i in range(0, len(items), self.FULL_CHUNK):
            part = items[i:i + self.FULL_CHUNK]
            text, err = self.edit(fill(VERIFY_ALL, items=luau_value([n for _, n in part])),
                                  f"all scripts {i + 1}-{i + len(part)}/{len(items)}")
            got = None if err else extract_json(text)
            lives = got.get("live") if isinstance(got, dict) else None
            if not isinstance(lives, list) or len(lives) != len(part):
                self.add(check(cid, "UNKNOWN", "Studio's scripts could not be compared with "
                                               "HEAD: " + one_line(text)))
                return self.checks[-1]
            for (p, _), live in zip(part, lives):
                if live == "missing":
                    missing.append(p)
                elif any(x != files[p] for x in str(live).split("/")):
                    differ[p] = str(live)
                else:
                    same.add(p)
        gone = sorted({p for p in missing if p.startswith("src/")})
        quiet = sorted({p for p in missing if not p.startswith("src/")})
        why = (f"all scripts: matched={len(same - set(differ) - set(missing))} "
               f"differ={len(differ)} missing={len(gone)}")
        rows = [f"MISMATCH {p} live={x} head={files[p]}" for p, x in sorted(differ.items())] + [
            f"UNRESOLVED {p} live=missing" for p in gone]
        self.last_verify_all = "\n".join([why] + rows)
        self.not_head = sorted(differ) + gone
        notes = "".join(f"; {t}: " + ", ".join(ps[:6]) + (f" (+{len(ps) - 6} more)" if len(ps) > 6
                                                         else "")
                        for t, ps in (("test files not in Studio", quiet),
                                      ("mounted nowhere, so not in the game", nowhere),
                                      ("left to the owner", sorted(kept))) if ps)
        strict = bool(PLACE_TEST_ONLY)
        self.left_out = set() if strict else set(gone)
        bad = [r for r in rows if strict or r.startswith("MISMATCH")]
        if bad:
            self.add(check(cid, "FAIL", f"{why}; " + "; ".join(r.split(" head=")[0] for r in bad[:8])
                           + (f" (+{len(bad) - 8} more)" if len(bad) > 8 else "") + notes))
        else:
            self.add(check(cid, "PASS", why + ("; not in Studio: " + ", ".join(gone[:8])
                                               if gone else "") + notes))
        return self.checks[-1]

    not_head: list = []
    left_out: set = set()               # scripts the game's places leave out on purpose

    def studio_is_head(self, expect: Optional[dict], cid: str) -> None:
        """The files under test (`expect`; None = none given), then every other script: raises
        GateTooling when Studio does not hold HEAD, before anything runs there."""
        row = None
        if expect:
            # an empty map (host.hash_expect failed, or no synced file in the list) compares
            # nothing: that row's own reason goes to the session, and every script is compared
            # with HEAD below, never "stale" for a map that was not made
            self.live_verify(expect, cid=cid)
            row = self.checks[-1]
        if row is None or row["result"] in ("PASS", "SKIP"):
            row = self.verify_all(cid + "_all")
        if row["result"] not in ("PASS", "SKIP"):
            raise stale_studio(self, row, "nothing ran")

    # ---- stories ----------------------------------------------------------------
    def run_mock(self, stories: list, only: Optional[list] = None):
        """lane "mock" (UI-D1): render HTML mock pages through the reference renderer instead
        of mounting Studio stories. Every (story, size) frame becomes a check and a capture,
        so the coordinator's vision approval sees them like Studio captures. The page for each
        story comes from docs/design/ui-overhaul/v3/references.json (committed by the sprint)."""
        from . import reference_render as RR
        picked = [s for s in stories if isinstance(s, dict) and s.get("name")
                  and (not only or s["name"] in only)]
        if not picked:
            self.add(check("story.none", "FAIL", "no mock stories selected (plan stories[] / --story)"))
            return
        out_dir = evidence_dir(self.repo, self.sprint)
        viewport_noted: set = set()
        for i, st in enumerate(picked, 1):
            self.status("mock", f"{i - 1}/{len(picked)}")
            name = st["name"]
            sizes = [RR.parse_size(z) for z in (st.get("sizes") or [])] or None
            try:
                res = RR.render_references(self.repo, [name], sizes, out_dir=out_dir,
                                           out=lambda m: self._raw.append(m + "\n"))
            except Exception as e:                                    # noqa: BLE001
                self.add(check(f"mock.{name}", "FAIL", f"render failed: {type(e).__name__}: {e}"[:300]))
                continue
            for r in res:
                size = r.get("size") or ""
                if r.get("viewport_note") and size not in viewport_noted:
                    # diagnostic, never required: this shell's headless viewport is short of
                    # the frame, so a mock sized from clientWidth/Height leaves an empty band
                    viewport_noted.add(size)
                    self.add(check(f"renderer.viewport@{size}", "FAIL",
                                   "headless viewport is short of the frame in this shell: "
                                   + str(r["viewport_note"]), required=False))
                path = r.get("path") or os.path.join(out_dir, RR.ref_filename(name, *RR.parse_size(size)))
                ok = bool(r.get("ok"))
                self.add(check(f"story.{name}@{size}", "PASS" if ok else "FAIL",
                               str(r.get("detail") or "")[:300], artifacts=[rel(self.repo, path)]))
                if ok:
                    self.captures.append({"story": name, "size": size, "path": rel(self.repo, path),
                                          "geometry_defects": 0, "layout_lines": [], "source": "mock"})
        self.status("mock", f"{len(picked)}/{len(picked)}")

    def run_stories(self, stories: list, only: Optional[list] = None):
        stories = [s for s in stories or [] if not only or (isinstance(s, dict) and s.get("name") in only)]
        if not stories:
            self.add(check("story.none", "FAIL", "no stories selected (plan stories[] / --story)"))
            return
        ev_dir = evidence_dir(self.repo, self.sprint)
        os.makedirs(ev_dir, exist_ok=True)
        jobs = []
        for i, s in enumerate(stories, 1):
            if not isinstance(s, dict):
                self.add(check(f"story.{i}", "FAIL", "story entry is not an object"))
                continue
            name = s.get("name")
            if not isinstance(name, str) or not STORY_NAME_RE.fullmatch(name) or ".." in name:
                self.add(check(f"story.{i}", "FAIL", f"bad story name {name!r} (letters, digits, . _ -)"))
                continue
            sizes = s.get("sizes")
            if sizes is not None and (not isinstance(sizes, list) or not sizes
                                      or any(x not in SIZE_NAMES for x in sizes)):
                self.add(check(f"story.{name}", "FAIL", f"sizes {sizes!r} must be a non-empty list of "
                               + ", ".join(SIZE_NAMES)))
                continue
            mine = [(s, d) for d in DEVICES if sizes is None or f"{d[1]}x{d[2]}" in sizes]
            if not mine:
                self.add(check(f"story.{name}", "FAIL", "no capture jobs"))
            jobs += mine
        if not jobs:
            return
        try:
            for i, (s, (dev, w, h)) in enumerate(jobs, 1):
                self.status("stories", f"{i - 1}/{len(jobs)}")
                self._one_story(s, dev, w, h, ev_dir)
        finally:
            self.edit(STOP_SIM, "StopSimulationAsync")

    def _one_story(self, s: dict, dev: str, w: int, h: int, ev_dir: str):
        name, size = s["name"], f"{w}x{h}"
        cid = f"story.{name}@{size}"
        code = fill(SWITCH_AND_MOUNT, name=luau_long(dev), w=str(w), h=str(h),
                    module=luau_long(s.get("module") or ""), fixture=luau_value(s.get("fixture")),
                    size=luau_long(size), story=luau_long(name))
        text, err = self.edit(code, f"story {name}@{size}")
        res = None if err else extract_json(text)
        cap = {"story": name, "size": size, "path": None, "geometry_defects": None, "layout_lines": []}
        self.captures.append(cap)
        if not isinstance(res, dict):
            self.add(check(cid, "UNKNOWN", "mount output unparsable: " + (text or "")[:200]))
            self.edit(UNMOUNT, "unmount")
            return
        lines = [ln for ln in res.get("lines") or [] if isinstance(ln, str)]
        cap["layout_lines"] = lines[:60]
        cap["geometry_defects"] = res.get("defects")
        cap["summary"] = res.get("summary")
        problems = []
        if not res.get("ok"):
            problems.append("mount failed: " + str(res.get("error"))[:200])
        screen = res.get("screen") or {}
        if (screen.get("w"), screen.get("h")) != (w, h):
            problems.append(f"screen {screen.get('w')}x{screen.get('h')} != {size}")
        if type(res.get("defects")) is not int:                 # True is not a count (M4)
            problems.append("no defect count")
        elif res["defects"] > 0:
            problems.append(f"{res['defects']} layout defect(s)")
        fails = [ln for ln in lines if ln.strip().startswith("FAIL")]
        if fails:
            problems.append(f"{len(fails)} FAIL layout line(s): {fails[0][:120]}")
        unknown = False
        try:
            r = self.community.call_tool("capture_screenshot", {"format": "png"}, timeout=self.call_timeout)
            png = None if r["is_error"] else next((b for mime, b in r["images"] if "png" in mime), None)
            self.raw(f"capture {name}@{size}" + (" [tool error]" if r["is_error"] else ""),
                     "capture_screenshot png", r["text"][:300])
        except M.McpError as e:
            png, r = None, {"text": str(e)}
        if png is None:
            unknown = True
            problems.append("no PNG captured: " + r["text"][:120])
        else:
            data, ext = png, ".png"
            if PICTURE_EXT == ".webp":
                try:
                    data, ext = evidence_images.to_webp(png), ".webp"
                except Exception as e:                            # noqa: BLE001 (it stays a PNG)
                    self.raw(f"capture {name}@{size}", "kept as PNG", f"{type(e).__name__}: {e}"[:200])
            path = os.path.join(ev_dir, f"{name}@{size}{ext}")
            if os.path.dirname(os.path.abspath(path)) != os.path.abspath(ev_dir):   # belt and braces
                raise RuntimeError(f"capture path escapes the evidence dir: {path}")
            with open(path, "wb") as f:
                f.write(data)
            cap["path"] = rel(self.repo, path)
            got = png_size(png)
            cap["capture_size"] = f"{got[0]}x{got[1]}" if got else None
            if got != (w, h):
                problems.append(f"capture {cap['capture_size']} != {size}")
        self.edit(UNMOUNT, "unmount")
        result = "PASS" if not problems else ("UNKNOWN" if unknown and len(problems) == 1 else "FAIL")
        self.add(check(cid, result, "; ".join(problems) or str(res.get("summary") or "ok"),
                       artifacts=[cap["path"]] if cap["path"] else []))

    # ---- snippet checks (wiring / touch / focus) --------------------------------
    def run_snippets(self, prefix: str, items: list):
        prev_end = None
        for i, it in enumerate(items or [], 1):
            self.status(prefix, f"{i - 1}/{len(items)}")
            cid = f"{prefix}.{it.get('id') or i}"
            vm, code = it.get("vm") or "client", it.get("code") or ""
            if not code:
                self.add(check(cid, "UNKNOWN", "no code"))
                continue
            t0 = time.monotonic()
            text, err = self.vm(vm, code, cid)
            gap = "" if not (it.get("tightBefore") and prev_end) else f" gap={1000 * (t0 - prev_end):.0f}ms"
            prev_end = time.monotonic()
            res, detail = lines_result(text, it.get("expect") or "PASS:", err)
            self.add(check(cid, res, detail + gap))

    def run_focus(self, items: list, stories: list, in_play: bool):
        by_name = {s.get("name"): s for s in stories or [] if isinstance(s, dict)}
        for i, it in enumerate(items or [], 1):
            it = {"panel": it} if isinstance(it, str) else dict(it)
            fid = it.get("id") or it.get("panel") or it.get("story") or str(i)
            cid = f"focus.{fid}"
            if it.get("story"):
                if in_play:
                    continue
                s = by_name.get(it["story"])
                if s is None:
                    self.add(check(cid, "UNKNOWN", f"story {it['story']!r} not in plan"))
                    continue
                code = fill(FOCUS_STORY, module=luau_long(s.get("module") or ""),
                            fixture=luau_value(s.get("fixture")), id=luau_long(fid))
                text, err = self.edit(code, cid)
            else:
                if not in_play:
                    continue
                code = fill(FOCUS_PANEL, panel=luau_long(it.get("panel") or ""), id=luau_long(fid))
                text, err = self.vm("client", code, cid)
            res, detail = lines_result(text, "PASS: FOCUS", err)
            self.add(check(cid, res, detail))

    # ---- playtest ---------------------------------------------------------------
    def start_playtest(self, wait: float = 90.0, cid: str = "host.playtest", sink=None) -> bool:
        """Start a solo playtest (or, with self.players > 1, a multiplayer_playtest with that
        many clients) and wait for the players + SETTLE_S. Any start that was issued and did
        not end with its players is stopped again here (M1)."""
        add = (sink.append if sink is not None else self.add)
        # another place may have been opened since; Studio may still be leaving a playtest
        self.check_place(both=True, wait=PLACE_WAIT_S)
        want = max(1, int(self.players or 1))
        if want > 1:
            tool, args = "multiplayer_playtest", {"action": "start", "numPlayers": want,
                                                  "timeout": MP_START_TIMEOUT_S}
            call_t, wait = max(self.call_timeout, MP_START_TIMEOUT_S + 30), max(wait, MP_WAIT_S)
        else:
            tool, args, call_t = "solo_playtest", {"action": "start", "mode": "play"}, self.call_timeout
        try:
            r = self.community.call_tool(tool, args, timeout=call_t)
            self.raw(f"{tool} start", json.dumps(args), r["text"])
            # Studio still leaving the previous playtest: "Wait for Studio to finish its current
            # playtest transition" (UI-02a, 2026-10-20). Nothing started; retry for ~30 s.
            for _ in range(10):
                if not (r["is_error"] or "not ready" in r["text"]) or "transition" not in r["text"]:
                    break
                time.sleep(3.0)
                r = self.community.call_tool(tool, args, timeout=call_t)
                self.raw(f"{tool} start (retry)", json.dumps(args), r["text"])
            self._playing = True
            if r["is_error"] or ('"success":false' in r["text"].replace(" ", "")
                                 and ("transition" in r["text"] or want > 1)):
                add(check(cid, "UNKNOWN", f"{tool} start: " + r["text"][:200]))
                self.stop_playtest()
                return False
        except M.McpError as e:
            add(check(cid, "UNKNOWN", str(e)))
            if self._playing or "timed out" in str(e):
                self._playing = True
                self.stop_playtest()
            if is_transport_failure(e):
                self._mcp_fail += 1
                if self.mcp_fail_limit and self._mcp_fail >= self.mcp_fail_limit:
                    raise GateTooling(f"{self._mcp_fail} MCP connect/transport failures in a row "
                                      f"(last: {tool} start: {one_line(e, 300)})")
            return False
        self.status("playtest", f"waiting for {want} player(s)")
        end = time.monotonic() + wait
        while time.monotonic() < end:
            text, err = self.vm("server", 'return #game:GetService("Players"):GetPlayers()', "player?", 15)
            m = re.search(r"\b(\d+)\b", text or "")
            if not err and m and int(m.group(1)) >= want:
                time.sleep(SETTLE_S)
                add(check(cid, "PASS", "solo playtest running, player in world" if want == 1 else
                          f"{want}-player multiplayer playtest running, {want} players in world"))
                return True
            time.sleep(1.0)
        add(check(cid, "UNKNOWN", f"fewer than {want} player(s) in world after start (playtest "
                                  f"stopped again)"))
        self.stop_playtest()
        return False

    def set_play_viewport(self, label: str, sink: list,
                          size: Optional[tuple] = None) -> Optional[str]:
        """Pin the playtest client's viewport to PLAY_VIEWPORT the way AU's recipe says
        (set_device_simulator target=client-1 deviceId=average_laptop + resolution override,
        pixelDensity 96, ActualResolution; settle 1.2 s) and read it back. The Edit-time
        StudioDeviceSimulatorService device set before the plan does not hold in play
        (GF-GATE1 2026-10-28: the play client measured 1920x1060 and GF_UI1/GF_UI1b FAILed
        `SIZE 1920x1080`). None when verified; else the honest tooling reason (recorded as
        an UNKNOWN check; the group's client CALLs are UNKNOWN, never a product FAIL)."""
        w, h = size or PLAY_VIEWPORT
        set_err, device = None, PLAY_DEVICES[0]
        # 2026-11-09 FIX-1 (slot-1): a Studio update dropped `average_laptop` from the built-in
        # devices ("not an available built-in device ... Available: ..., average_windows, ...");
        # the next device in PLAY_DEVICES that Studio lists is used (the resolution override
        # sets the size either way)
        for device in PLAY_DEVICES:
            args = {"target": "client-1", "deviceId": device,
                    "resolution": {"width": w, "height": h}, "pixelDensity": 96,
                    "scalingMode": "ActualResolution"}
            set_err = None
            try:
                r = self.community.call_tool("set_device_simulator", args, timeout=self.call_timeout)
                self.raw(f"set_device_simulator [{label}]", json.dumps(args), r["text"])
                if r["is_error"] or '"success":false' in r["text"].replace(" ", ""):
                    set_err = one_line(r["text"], 200)
                    if "not an available built-in device" in r["text"]:
                        continue
            except M.McpError as e:
                set_err = one_line(e, 200)
                self.raw(f"set_device_simulator [{label}] [tool error]", json.dumps(args), set_err)
            break
        time.sleep(VIEWPORT_SETTLE_S)
        text, err = self.vm("client", VIEWPORT_READ, f"viewport [{label}]", 30)
        m = re.search(r"VIEWPORT (\d+)x(\d+)", flatten_value(text) or "")
        got = f"{m.group(1)}x{m.group(2)}" if m else None
        if not err and m and abs(int(m.group(1)) - w) <= VIEWPORT_TOLERANCE_PX \
                and abs(int(m.group(2)) - h) <= VIEWPORT_TOLERANCE_PX:
            sink.append(check(f"regression.viewport.{label}", "PASS",
                              f"play client viewport {got} (set_device_simulator client-1, settled "
                              f"{VIEWPORT_SETTLE_S:g}s)", required=False))
            self.emit(f"VIEWPORT {label} {got} (set_device_simulator target=client-1 {device} "
                      f"{w}x{h} ActualResolution, settled {VIEWPORT_SETTLE_S:g}s)")
            return None
        why = (f"the play client viewport is {got or 'unreadable (' + one_line(text, 120) + ')'}, not "
               f"{w}x{h}" + (f"; set_device_simulator failed: {set_err}" if set_err else ""))
        sink.append(check(f"regression.viewport.{label}", "UNKNOWN", "tooling: " + why))
        self.emit(f"VIEWPORT {label} tooling error - {why}")
        return why

    def stop_playtest(self):
        if int(self.players or 1) > 1:
            tool, args = "multiplayer_playtest", {"action": "end", "timeout": 60}
        else:
            tool, args = "solo_playtest", {"action": "stop"}
        with contextlib.suppress(M.McpError):
            r = self.community.call_tool(tool, args, timeout=max(self.call_timeout, 90))
            self.raw(f"{tool} {args['action']}", json.dumps(args), r["text"])
        self._playing = False

    # ---- regression CALL plan ---------------------------------------------------
    # Studio's MCP reply is cut at ~100,000 characters ("... (truncated)"): a full
    # regression plan (68 rows, 330 CALLs, 2026-10-28) is bigger, so the plan is fetched in
    # pages of at most PLAN_PAGE_STEPS steps and renumbered into one plan (the numbering
    # GateRunner.run / tally use for the whole selection: boot 1-2, then every step in order).
    PLAN_PAGE_STEPS = 40
    PLAN_END = "when all CALLs are done"

    def _plan_one(self, selection: str) -> dict:
        code = (FRESH_GATE + 'return __freshGate()'
                f".run({luau_long(selection)})")
        text, err = self.edit(code, "GateRunner.run")
        p = parse_plan("" if err else text)
        if err:
            p["error"] = "GateRunner.run tool error: " + (text or "")[:200]
        elif p.get("calls") and self.PLAN_END not in (text or ""):
            p["error"] = ("GateRunner.run output was cut off before its end (the Studio tool "
                          "truncates long replies): " + str(len(text or "")) + " characters")
        return p

    def _plan_pages(self, ids: list) -> list:
        steps = {e.get("id"): len(e.get("steps") or []) for e in (self.index or {}).get(
            "entries") or [] if isinstance(e, dict)}
        pages, cur, n = [], [], 0
        for i in ids:
            k = max(1, steps.get(i, 1))
            if cur and n + k > self.PLAN_PAGE_STEPS:
                pages.append(cur)
                cur, n = [], 0
            cur.append(i)
            n += k
        if cur:
            pages.append(cur)
        return pages

    def plan(self, selection: str) -> dict:
        ids = re.findall(r"[^,\s]+", selection or "")
        pages = self._plan_pages(ids) if len(ids) > 1 else [ids]
        if len(pages) <= 1:
            return self._plan_one(selection)
        boot, merged, notes, offset = {}, [], [], 2
        for page in pages:
            p = self._plan_one(",".join(page))
            if p.get("error"):
                p["error"] = f"page {','.join(page)}: {p['error']}"
                return p
            notes += p.get("notes") or []
            top = 2
            for c in p.get("calls") or []:
                if c["n"] in (1, 2):
                    boot.setdefault(c["n"], c)
                    continue
                c = dict(c)
                c["n"] = offset + (c["n"] - 2)
                c["line"] = re.sub(r"^CALL \d+", f"CALL {c['n']}", c.get("line") or "")
                top = max(top, c["n"])
                merged.append(c)
            offset = top
        return {"calls": [boot[k] for k in sorted(boot)] + merged, "error": None,
                "notes": notes, "pages": len(pages)}

    @staticmethod
    def _is_edit_call(c: dict) -> bool:
        return c["kind"] == "edit" or (c["kind"] == "bridge" and c.get("vm") == "edit")

    @staticmethod
    def _needs_play(c: dict) -> bool:
        return c["kind"] in ("server", "client") or (c["kind"] == "bridge" and c.get("vm") != "edit")

    def suite_groups(self, mapping: dict, calls: dict, entries: list) -> list:
        """Run units, in order: every suite in its own fresh playtest unless it opts out
        with isolation = "shared" (consecutive shared suites share one); bridge suites are
        ALWAYS alone (their SL:Boot() re-boot hijacks the RemoteFunctions of every later
        suite; triage 2026-10-20). RUN_LAST / runLast suites go last; an entry with
        rerunAfter = {"S48"} runs again (fresh) after S48 when it first ran before it."""
        by_entry = collections.defaultdict(list)
        for n, (e, si) in sorted(mapping.items()):
            by_entry[e.get("id")].append((n, si))
        ordered = ([e for e in entries if not (e.get("id") in RUN_LAST or e.get("runLast") is True)]
                   + [e for e in entries if e.get("id") in RUN_LAST or e.get("runLast") is True])

        def unit(es, rerun=None):
            ns = [n for e in es for n, _ in by_entry[e.get("id")]]
            waits = {}
            for e in es:
                w = entry_waits(e)
                for n, si in by_entry[e.get("id")]:
                    if si in w:
                        waits[n] = w[si]
            return {"label": "+".join(str(e.get("id")) for e in es) + (f"@rerun-after-{rerun}" if rerun else ""),
                    "entries": es, "calls": [calls[n] for n in ns], "waits": waits, "rerun": rerun}
        groups, shared = [], []
        for e in ordered:
            if e.get("isolation") == "shared" and not is_bridge_entry(e):
                shared.append(e)
                continue
            if shared:
                groups.append(unit(shared))
                shared = []
            groups.append(unit([e]))
        if shared:
            groups.append(unit(shared))
        out, pos = [], {}
        for g in groups:
            out.append(g)
            for e in g["entries"]:
                pos[e.get("id")] = len(out) - 1
        final = []
        for i, g in enumerate(out):
            final.append(g)
            for e in entries:                       # reruns triggered by this group's suites
                for trig in e.get("rerunAfter") or []:
                    if trig in [x.get("id") for x in g["entries"]] and e.get("id") in pos \
                            and pos[e.get("id")] < i:
                        final.append(unit([e], rerun=trig))
        return final

    def _designed_fails(self, entry_id) -> int:
        """The RegressionIndex row's designedFails for `entry_id` (0 when unknown)."""
        for e in (self.index or {}).get("entries") or []:
            if e.get("id") == entry_id:
                try:
                    return int(e.get("designedFails") or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    def _exec_calls(self, calls: list, g: dict, att: dict, entry_of: dict):
        res, chk, tool_err = att["res"], att["chk"], att["tool_err"]
        for i, c in enumerate(calls, 1):
            n, kind = c["n"], c["kind"]
            dn = self._dn(n)
            if not c.get("tight"):           # nothing between a tight pair (M6)
                self.status("regression" if self.lines is None else "calls",
                            f"{g['label']} {i - 1}/{len(calls)}"
                            + (f" (CALL {dn})" if self.lines is not None else ""))
            if kind == "skip":
                res[n] = "SKIP offstudio — recorded as SKIP, never as PASS"
                self.raw(f"CALL {n} skip", c["line"], res[n])
                self.emit_call(c, "recorded as SKIP, never as PASS", res[n], False)
                continue
            if kind == "manual":
                self.raw(f"CALL {n} manual", c["line"], "not executable by the runner (no evidence)")
                chk.append(check(f"regression.call{dn}", "UNKNOWN",
                                 "MANUAL call: not executable by the runner, no evidence"))
                self.emit_call(c, c.get("payload") or "", f"FAIL: GATE call {dn} MANUAL - not "
                               f"executable by the runner (no evidence)", True)
                continue
            if self._group_deadline is not None and time.monotonic() > self._group_deadline:
                # calls mode: a hung suite group becomes UNKNOWN and the run moves on
                res[n] = (f"FAIL: GATE call {dn} timeout — suite group {g['label']} over its "
                          f"{(self.group_budget_s or 0) / 60:g} min budget (not run)")
                tool_err.append(n)
                att["budget"] = True
                chk.append(check(f"regression.call{dn}", "UNKNOWN", res[n]))
                self.emit_call(c, c.get("payload") or "", res[n], True)
                att["order"].append(n)
                continue
            if g["waits"].get(n):
                time.sleep(g["waits"][n])
            t0 = time.monotonic()
            payload = c.get("payload") or ""
            if kind == "bridge":
                text, err = self.run_bridge(c)
            else:
                payload = c["payload"]
                if c["dynarg"]:
                    mine = entry_of.get(n)
                    earlier = [res[k] for k in att["order"]
                               if k not in tool_err and (mine is None or entry_of.get(k) == mine)]
                    payload, missing = resolve_dynarg(payload, c["tokens"], earlier)
                    if missing:
                        others = [t for k, t in self._all_results.items() if entry_of.get(k) != mine]
                        _, still = resolve_dynarg(c["payload"], missing, others)
                        why = (" (found only in another suite's output)" if mine is not None
                               and len(still) < len(missing) else "")
                        res[n] = f"FAIL: GATE dynarg CALL {dn} — unresolved <{'>, <'.join(missing)}>{why}"
                        self.raw(f"CALL {n} dynarg", c["payload"], res[n])
                        chk.append(check(f"regression.call{dn}", "UNKNOWN" if why else "FAIL", res[n]))
                        self.emit_call(c, c["payload"], res[n], True, " DYNARG")
                        att["order"].append(n)
                        continue
                text, err = self.vm(kind, payload, f"CALL {n}" + (" tight" if c["tight"] else ""))
            if c.get("tight") and self._last_end is not None:
                gap = 1000 * (t0 - self._last_end)
                if gap > TIGHT_GAP_MS:
                    chk.append(check(f"regression.tight{dn}", "UNKNOWN",
                                     f"tightBefore CALL {dn} issued {gap:.0f}ms after CALL {dn - 1}"))
            self._last_end = time.monotonic()
            if err and kind == "bridge" and str(text).startswith(BRIDGE_LIMIT):
                # the runner cannot run this suite as its runbook says: UNKNOWN with the
                # reason, never a FAIL, and no fresh-playtest retry (it would not help)
                why = str(text)[len(BRIDGE_LIMIT):].lstrip(" :")
                res[n] = f"FAIL: GATE call {dn} not runner-executable — {one_line(why)}"
                tool_err.append(n)
                att.setdefault("limit", []).append(n)
                chk.append(check(f"regression.call{dn}", "UNKNOWN", "not runner-executable: " + one_line(why)))
            elif err and kind in ("server", "client") and LUAU_RAISE_RE.search(str(text)):
                # the step ran and its own Luau raised: a suite/product FAIL, not a tool error
                res[n] = f"FAIL: GATE call {dn} raised — {one_line(text)}"
                chk.append(check(f"regression.call{dn}", "FAIL",
                                 "the step's own code raised (it ran; not a tool error): " + one_line(text)))
            elif err:
                # never hand a failed call's printed lines to the tally as if it ran (H2)
                res[n] = f"FAIL: GATE call {dn} error — {one_line(text)}"
                tool_err.append(n)
                chk.append(check(f"regression.call{dn}", "UNKNOWN", "tool error/timeout: " + one_line(text)))
            else:
                text = flatten_value(text)
                if kind == "bridge" and not text.strip():
                    res[n] = f"FAIL: GATE call {dn} empty reply"
                    tool_err.append(n)
                    chk.append(check(f"regression.call{dn}", "FAIL", res[n]))
                else:
                    res[n] = text
                    gaps = capability_gaps(text) if kind == "bridge" else []
                    # 2026-11-01 MV2-CL1: S03 pins its two session-shape legs as designed FAILs
                    # (expectPass 5, designedFails 2) and GateRunner's tally says PASS; the
                    # UNKNOWN here contradicted it and the sprint stopped. FAIL lines the
                    # suite's own index row counts as designed are not a gap.
                    if gaps and len(gaps) <= self._designed_fails(entry_of.get(n)):
                        gaps = []
                    if gaps:
                        chk.append(check(f"regression.call{dn}", "UNKNOWN",
                                         f"every FAIL line ({len(gaps)}) is a leg the suite says needs a "
                                         f"session shape this run did not give it, not a product FAIL: "
                                         + one_line(gaps[0], 200)))
                    if kind == "client" and att.get("viewport_bad"):
                        chk.append(check(f"regression.call{dn}", "UNKNOWN",
                                         "client CALL ran at an unverified viewport: " + att["viewport_bad"]))
            self.emit_call(c, payload, res[n], bool(err) or n in tool_err,
                           " DYNARG" if c.get("dynarg") else (" tight" if c.get("tight") else ""))
            if not err and "CAPTURE_READY " in str(res[n]):
                self.capture_ready(str(res[n]), suite=str(entry_of.get(n) or ""))
            att["order"].append(n)

    def _run_group(self, g: dict, boot: list, entry_of: dict) -> dict:
        att = {"res": {}, "chk": [], "tool_err": [], "order": [], "boot_bad": False, "boot": {}}
        self._group_deadline = (time.monotonic() + self.group_budget_s
                                if self.group_budget_s else None)
        ins = [c["n"] for c in g["calls"]]
        for c in g["calls"]:
            if c.get("tight") and c["n"] - 1 in ins:
                prev = next(x for x in g["calls"] if x["n"] == c["n"] - 1)
                if self._is_edit_call(prev) != self._is_edit_call(c):
                    att["chk"].append(check(f"regression.tight{c['n']}", "UNKNOWN",
                                            f"tight pair CALL {c['n'] - 1}/{c['n']} spans the Edit/play split"))
        edit = [c for c in g["calls"] if self._is_edit_call(c)]
        play = [c for c in g["calls"] if not self._is_edit_call(c)]
        self._exec_calls(edit, g, att, entry_of)          # Studio refuses Edit calls during play
        if not any(self._needs_play(c) for c in play):
            self._exec_calls(play, g, att, entry_of)
            return att
        self.status("playtest" if self.lines is None else "calls", g["label"])
        if not self.start_playtest(cid=f"regression.playtest.{g['label']}", sink=att["chk"]):
            self.emit(f"PLAYTEST {g['label']} did not start: "
                      + one_line((att["chk"][-1] if att["chk"] else {}).get("detail") or "?"))
            for c in play:
                if self._needs_play(c):
                    att["res"][c["n"]] = f"FAIL: GATE call {self._dn(c['n'])} error — no playtest"
                    att["tool_err"].append(c["n"])
                    self.emit_call(c, c.get("payload") or "", att["res"][c["n"]], True)
            return att
        self.emit(f"PLAYTEST {g['label']} started (fresh solo playtest, player in world)")
        try:
            self.boot_tried = True
            for b in boot:                                  # boot gate per playtest (H1)
                text, err = self.vm(b["kind"], b["payload"], f"CALL {b['n']} boot [{g['label']}]")
                ok, why = boot_ok(text, err)
                att["boot"][b["n"]] = flatten_value(text) if ok else f"FAIL: GATE boot CALL {b['n']} — {why}"
                self.emit_call(b, b["payload"], att["boot"][b["n"]], not ok,
                               f" (boot gate, playtest for {g['label']})")
                if not ok:
                    att["boot_bad"] = True
                    att["chk"].append(check("regression.boot", "UNKNOWN" if err else "FAIL",
                                            f"CALL {b['n']} in the playtest for {g['label']}: {why}"))
                    return att
            if self.lines is not None and not self.boot_text:
                self.boot_text = "\n".join(att["boot"][b["n"]] for b in boot)
            if any(c["kind"] == "client" for c in play):
                att["viewport_bad"] = self.set_play_viewport(g["label"], att["chk"])
            for e in g["entries"]:                          # per-entry setup steps
                for k, step in enumerate(e.get("setup") or [], 1):
                    sp = step_payload(e, str(step))
                    cid = f"regression.{e.get('id')}.setup{k}"
                    if sp is None:
                        att["chk"].append(check(cid, "UNKNOWN", f"setup step {step!r}: no runnable VM"))
                        continue
                    text, err = self.vm(sp[0], sp[1], f"setup {e.get('id')} {k}")
                    res, detail = lines_result(flatten_value(text) + "\nPASS: setup ran", "PASS:", err)
                    att["chk"].append(check(cid, res, detail if res != "PASS" else one_line(text) or "ok"))
                    if self.lines is not None:
                        self.emit(f"SETUP {e.get('id')} {k} [vm={sp[0]}] :: {one_line(sp[1], 4000)}")
                        self.lines.raw(one_line(text) if err else flatten_value(text))
                    if err:
                        att["tool_err"].append(f"setup{k}")
            self._exec_calls(play, g, att, entry_of)
        finally:
            self.stop_playtest()
        return att

    @staticmethod
    def _assert_fail(att: dict) -> bool:
        for n, t in att["res"].items():
            if n in att["tool_err"]:
                continue
            for ln in str(t).splitlines():          # runner-made FAIL: GATE lines are consequences
                if ln.startswith("FAIL: ") and not ln.startswith("FAIL: GATE "):
                    return True
        return any(c["result"] == "FAIL" and ".setup" in c["id"] for c in att["chk"])

    # ---- incremental sprint gate (2026-10-21) ------------------------------------------
    # A sprint re-runs its gate many times. What passed at an earlier commit and depends on
    # nothing that changed since is carried instead of re-run: a regression suite whose files
    # (the runner's file -> suite map) are untouched, and the stories when no src/ file and no
    # story input changed. Harness changes (index, runner, TestLib, project file, gate file)
    # carry nothing. Carried checks stay in the verdict, marked CARRIED with their commit.
    CARRY_INVALIDATORS = ("tests/RegressionIndex.lua", "tests/GateRunner.lua", "default.project.json")
    # what _changed_since lists: the only paths its callers read (src/, tests/, the harness
    # files above, docs/progress/<ID>_gate.json)
    CHANGED_PATHS = ("src", "tests", "default.project.json", "docs/progress", "Packages",
                     "ServerPackages", "wally.lock", "wally.toml")
    # v0.181.368: also the packages the game's code requires
    CARRY_FOLDERS = ("tests/lib/", "Packages/", "ServerPackages/", "wally.")

    # B2 (2026-10-21): the gate directory is a content-addressed result store. Every earlier
    # verdict of this sprint (sprint runs and the automatic baseline) is a set of check
    # results bound to a commit and its root tree. A passed check is reused, never re-run,
    # when its inputs are unchanged: the same tree (identical content, e.g. a same-head
    # verdict), or an ancestor commit whose diff to HEAD touches nothing the check covers.
    # Failed checks never carry. Each passed suite comes from the newest verdict that still
    # covers it; passed stories carry one by one and only failed stories re-run.
    STORE_SUFFIXES = (".sprint.json", ".baseline.json")
    CALLS_STORE_SUFFIXES = (".calls.json", ".sprint.json", ".baseline.json")

    def _store_verdicts(self, suffixes: Optional[tuple] = None) -> list:
        """The sprint's stored results. In a run the coordinator started, only the ones it took
        in itself count (v0.181.370, gate_results.py): a session can write in this folder."""
        out, listed = [], GR.trusted()
        for name in sorted(os.listdir(self.gate_dir)) if os.path.isdir(self.gate_dir) else []:
            if not name.endswith(tuple(suffixes or self.STORE_SUFFIXES)):
                continue
            v = _read_json_file(os.path.join(self.gate_dir, name))
            if isinstance(v, dict) and v.get("head") and isinstance(v.get("checks"), list) \
                    and v.get("result") != "ERROR" and GR.counts(v, listed) and on_head(v):
                out.append(v)
        out.sort(key=lambda v: float(v.get("finished") or 0), reverse=True)
        return out

    def _tree(self, rev: str) -> Optional[str]:
        rc, txt = self.run_cmd(["git", "rev-parse", f"{rev}^{{tree}}"], self.repo, 30)
        txt = (txt or "").strip()
        return txt if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", txt) else None

    def _changed_since(self, v: dict, head: str, memo: dict) -> Optional[list]:
        """Files changed from the verdict's commit to HEAD ([] = same content), or None
        when the verdict is not on HEAD's history (it says nothing about this code)."""
        prev = str(v["head"])
        if prev in memo:
            return memo[prev]
        self.beat()                               # a git call or three follow
        res: Optional[list] = None
        if prev == head:
            res = []
        else:
            if "__tree__" not in memo:
                memo["__tree__"] = self._tree(head)
            mine = memo["__tree__"]
            if mine and (v.get("tree") == mine or self._tree(prev) == mine):
                res = []
            else:
                rc, _ = self.run_cmd(["git", "merge-base", "--is-ancestor", prev, head], self.repo, 30)
                if rc == 0:
                    # 2026-11-18 POL-7: a whole-tree diff over ~1,200 commits of evidence frames
                    # took ~6 s; with 134 stored verdicts the gate sat in "starting" past the
                    # 20-minute no-progress stop three times. Limited to CHANGED_PATHS: 0.1 s.
                    # --no-renames: a renamed module is gone under its old name too
                    rc, txt = self.run_cmd(["git", "diff", "--name-only", "--no-renames", prev,
                                            head, "--"]
                                           + list(self.CHANGED_PATHS), self.repo, 60)
                    if rc == 0:
                        from ...adapters.git import unquote
                        res = [unquote(f.strip()) for f in txt.split("\n") if f.strip()]
        memo[prev] = res
        return res

    def _own_files(self, memo: dict) -> set:
        """Files this sprint's own commits ("<ID>: ...") changed on HEAD's history."""
        if "__own__" in memo:
            return memo["__own__"]
        from ...adapters.git import unquote
        out: set = set()
        rc, txt = self.run_cmd(["git", "log", "-n", "400", "--format=%x1e%s", "--name-only",
                                "--no-renames", self.head or "HEAD"], self.repo, 60)
        if rc == 0:
            for part in (txt or "").split("\x1e")[1:]:
                subj, *names = part.split("\n")
                if subj.startswith(f"{self.sprint}:"):
                    out |= {unquote(n.strip()).replace("\\", "/") for n in names if n.strip()}
        memo["__own__"] = out
        return out

    def _own_base(self, memo: dict) -> Optional[str]:
        """The parent of this sprint's first own commit ("<ID>: ...") on HEAD's history."""
        if "__own_base__" in memo:
            return memo["__own_base__"]
        base = None
        rc, txt = self.run_cmd(["git", "log", "-n", "400", "--format=%H %P@@%s", self.head or "HEAD"],
                               self.repo, 60)
        if rc == 0:
            for ln in (txt or "").splitlines():       # newest first: the last match is the first
                shas, _, subj = ln.partition("@@")
                parts = shas.split()
                if subj.startswith(f"{self.sprint}:") and len(parts) >= 2:
                    base = parts[1]
        memo["__own_base__"] = base
        return base

    def _run_matches_own_base(self, v: dict, own: set, memo: dict) -> bool:
        """A red run is a baseline for this sprint only if every src/ file the sprint changed
        had the same content at that run as at the sprint's base (else the run saw code the
        sprint's base never had, e.g. a flag the sprint itself flips)."""
        src = sorted(f for f in own if f.startswith("src/"))
        if not src:
            return True
        base = self._own_base(memo)
        if not base:
            return True
        key = ("__own_vs__", str(v["head"]))
        if key not in memo:
            rc, txt = self.run_cmd(["git", "diff", "--name-only", str(v["head"]), base, "--"] + src,
                                   self.repo, 60)
            memo[key] = rc == 0 and not (txt or "").strip()
        return memo[key]

    def preexisting_plan(self, ids: list, plan_file: str) -> dict:
        """2026-10-29 (assets-local merge, HK-CLEAN1): legacy regression rows (S39 'no active
        profile', S48, UI_02a..UI_V1) were red on master and failed every sprint whose
        selection held them. A row is PRE-EXISTING (not run, never a failure of this sprint)
        when the newest scripted run of it on HEAD's history - any sprint's
        .plan/tmp/gate/*/<head12>.calls.json - found it red, nothing changed since maps to
        it directly (its tests/<file>.lua, `files`, mount leaf or module name), the harness
        is unchanged since (as for carry), and no commit of this sprint ever touched a file
        that maps to it. Returns {row: {head, sprint, run_id, fail}}."""
        out: dict = {}
        head = self.head
        if not head or not ids:
            return out
        root = os.path.dirname(self.gate_dir)
        found, listed = [], GR.trusted()
        dirs = sorted(os.listdir(root)) if os.path.isdir(root) else []
        for i, d in enumerate(dirs, 1):
            self.beat(f"earlier runs {i}/{len(dirs)}")
            sub = os.path.join(root, d)
            # this sprint's own earlier red run is no baseline: it may be the sprint's doing
            if not os.path.isdir(sub) or d == self.sprint:
                continue
            for name in os.listdir(sub):
                if not name.endswith(".calls.json"):
                    continue
                v = _read_json_file(os.path.join(sub, name))
                # a run copied out of its own sprint's folder does not count
                if isinstance(v, dict) and str(v.get("sprint") or d) == d \
                        and v.get("head") and v.get("result") != "ERROR" \
                        and isinstance(v.get("rows"), dict) and GR.counts(v, listed) \
                        and on_head(v):
                    found.append(v)
        found.sort(key=lambda v: float(v.get("finished") or 0), reverse=True)
        index = self.index or {}
        reader = suite_reader(self.repo, head)
        memo: dict = {}
        own = self._own_files(memo)
        # this sprint changed the harness itself (GateRunner, mounts, tests/lib): nothing it
        # runs can be called pre-existing
        if any(f in self.CARRY_INVALIDATORS[1:] or f.startswith("tests/lib/") for f in own):
            return out
        harness_files = set(self.CARRY_INVALIDATORS)
        own_hits: set = set()
        for f in own:
            if f.startswith(("src/", "tests/")) and f not in harness_files:
                own_hits |= _direct_hits(f, index, reader)
        entries = {e.get("id"): e for e in index.get("entries") or [] if isinstance(e, dict)}
        decided: set = set()
        for i, v in enumerate(found, 1):
            self.beat(f"pre-existing rows {i}/{len(found)}")
            todo = [x for x in ids if x not in decided and isinstance(v["rows"].get(x), dict)
                    and v["rows"][x].get("fresh")
                    and v["rows"][x].get("verdict") in ("PASS", "FAIL", "UNKNOWN")]
            if not todo:
                continue
            changed = self._changed_since(v, head, memo)
            if changed is None:
                continue                          # not on HEAD's history: says nothing here
            if not self._run_matches_own_base(v, own, memo):
                # 2026-10-31 MV2-V1: MV2-11's UseV2-on run was red on S15/UI_02a..05a/UI_POLISH1;
                # MV2-11 then reverted the flip and MV2-V1 flipped it again, so that red was this
                # sprint's own change, not something its base already had
                continue
            hit: set = set()
            for f in changed:
                if f.startswith(("src/", "tests/")) and f not in harness_files:
                    hit |= _direct_hits(f, index, reader)
            old_entries = None
            if "tests/RegressionIndex.lua" in changed:
                # other sprints pin their own rows all the time: only THIS row's entry counts
                old_entries = {e.get("id"): e for e in
                               (load_index(self.repo, str(v["head"])) or {}).get("entries") or []
                               if isinstance(e, dict)}
            for x in todo:
                decided.add(x)                    # the newest run of a row decides it
                r = v["rows"][x]
                if r.get("verdict") == "PASS" or x in hit or x in own_hits:
                    continue
                if old_entries is not None and old_entries.get(x) != entries.get(x):
                    continue
                out[x] = {"head": str(v["head"]), "sprint": v.get("sprint") or "",
                          "run_id": v.get("run_id") or "",
                          "fail": str((r.get("fail_lines") or [r.get("detail") or ""])[0])[:300]}
        return out

    def carry_plan(self, selection: str, plan_file: str, suffixes: Optional[tuple] = None) -> dict:
        """B2 carry, generalized (2026-10-27): `suffixes` picks which stored results may
        carry (calls mode adds its own <head12>.calls.json runs). A suite carries only
        from a PASS on HEAD's history whose files are untouched since; FAIL / UNKNOWN
        never carry; any harness change carries nothing."""
        out = {"from": None, "suites": [], "stories": False, "changed": [],
               "suite_from": {}, "story_from": None, "stories_failed": []}
        head = self.head
        if not head:
            return out
        verdicts = self._store_verdicts(suffixes)
        if not verdicts:
            return out
        memo: dict = {}
        wanted = {e.get("id") for e in (select_entries(self.index or {}, selection) or [])}
        reader = suite_reader(self.repo, head)
        graph: list = []
        gone: set = set()                # every code file any stored verdict is behind by
        for i, v in enumerate(verdicts, 1):
            self.beat(f"carry {i}/{len(verdicts)}")
            gone |= {f for f in self._changed_since(v, head, memo) or []
                     if f.startswith(("src/", "tests/"))}

        def inputs(code: list) -> Optional[tuple]:
            # the graph at HEAD, once; a module that is gone since is one of its names too
            if not graph or graph[0] is None:
                graph[:] = [suite_inputs(self.repo, head, self.index or {}, sorted(gone | set(code)))]
                self.beat(f"carry {i}/{len(verdicts)}")
            return graph[0]
        for i, v in enumerate(verdicts, 1):
            self.beat(f"carry {i}/{len(verdicts)}")
            # a check that did not print a line its own list names: the count alone passed
            unlisted = {str(c.get("id"))[:-len(".list")] for c in v.get("checks") or []
                        if isinstance(c, dict) and str(c.get("id", "")).endswith(".list")
                        and c.get("result") != "PASS"}
            changed = self._changed_since(v, head, memo)
            if changed is None:
                continue
            if out["from"] is None:
                out.update({"from": v, "changed": changed})
            used = past_use(changed, self.index or {}, reader, inputs, plan_file)
            if used is None:
                continue                     # the harness itself changed since: nothing carries
            hit_ids = used[1]
            for c in (v.get("checks") or []) if hit_ids is not None else []:
                cid = str(c.get("id", "")) if isinstance(c, dict) else ""
                sid = cid[len("regression."):]
                if cid.startswith("regression.") and c.get("result") == "PASS" \
                        and cid not in unlisted and c.get("required") and _SUITE_RE.search(str(c.get("detail") or "")) \
                        and sid in wanted and sid not in hit_ids and sid not in out["suite_from"]:
                    out["suite_from"][sid] = v
            if out["story_from"] is None and v.get("mode", "sprint") == "sprint" \
                    and not any(f.startswith("src/") for f in changed):
                story = [c for c in v.get("checks") or [] if isinstance(c, dict)
                         and str(c.get("id", "")).startswith(("story.", "focus."))]
                if any(c.get("result") == "PASS" for c in story):
                    out["story_from"] = v
                    out["stories"] = all(c.get("result") == "PASS" for c in story
                                         if c.get("required"))
                    out["stories_failed"] = sorted({
                        str(c["id"])[len("story."):].split("@")[0] for c in story
                        if str(c["id"]).startswith("story.") and c.get("result") != "PASS"})
        out["suites"] = sorted(out["suite_from"])
        return out

    def regression_lane(self, selection: str) -> None:
        """Plan (Edit) -> per suite group: its Edit steps, a fresh playtest, the boot gate
        CALL 1-2 (must PASS, else the line stops), setup steps, its play steps, stop ->
        GateRunner.tally over the ORIGINAL CALL numbers."""
        self.regression = {"selection": selection, "suites": {}, "tally": ""}
        try:
            self.edit(SET_DESKTOP_DEVICE, f"regression viewport {DESKTOP_DEVICE}")
        except Exception as e:                                    # noqa: BLE001
            self.raw("regression viewport", "", f"could not set {DESKTOP_DEVICE}: {e}")
        plan = self.plan(selection)
        if plan["error"]:
            self.add(check("regression.plan", "FAIL" if "FAIL:" in plan["error"] else "UNKNOWN",
                           plan["error"]))
            return
        calls = {c["n"]: c for c in plan["calls"]}
        boot = [calls[n] for n in (1, 2) if n in calls and BOOT_RE.search(calls[n]["payload"])
                and calls[n]["kind"] in ("server", "client")]
        if len(boot) != 2:
            self.add(check("regression.boot", "UNKNOWN", "CALL 1-2 are not the boot gate"))
            return
        index = self.index if self.index is not None else load_index(self.repo, self.head or "HEAD")
        mapping = map_calls(plan, index, selection)
        if mapping is None:
            self.add(check("regression.mapping", "UNKNOWN",
                           "the CALL plan does not match tests/RegressionIndex.lua at HEAD: suites ran "
                           "in ONE shared playtest without isolation"))
            rest = [c for n, c in sorted(calls.items()) if n not in (1, 2)]
            groups = [{"label": "all", "entries": [], "calls": rest, "waits": {}, "rerun": None}]
            entry_of = {}
        else:
            groups = self.suite_groups(mapping, calls, select_entries(index, selection))
            entry_of = {n: e.get("id") for n, (e, _) in mapping.items()}
        for p in declared_problems(self.repo, self.head or "HEAD", index,
                                   list({id(e): e for e, _ in (mapping or {}).values()}.values())):
            self.add(check("regression.lists", "FAIL", p))
        results = self._run_groups(groups, boot, entry_of, bool(mapping))
        self._declared_lines(mapping or {}, results)
        self.status("tally", "")
        _record_tally(self, selection, self.tally(selection, results))
        self._name_failures(mapping or {}, results)

    def _declared_lines(self, mapping: dict, results: dict) -> None:
        """A check that names its PASS lines printed exactly those (the count alone would take
        any other line in place of a missing one)."""
        rows: dict = {}
        for n, (e, _) in sorted(mapping.items()):
            if e.get("declares") and results.get(n):
                rows.setdefault(id(e), (e, []))[1].append(results[n])
        for e, texts in rows.values():
            gone = not_printed(e["declares"], texts)
            if gone:
                why = "not printed as PASS, although its EXPECTS list names them: " + one_line(
                    "; ".join(gone), 500)
                self.add(check(f"regression.{e['id']}.list", "FAIL", why))
                self.emit(f"FAIL: GATE suite {e['id']} - {why}")

    def _name_failures(self, mapping: dict, results: dict) -> None:
        """What failed, on the rows apply_baseline compares: a suite's failing assertions, and
        which step of which suite a CALL row is about."""
        lines: dict = collections.defaultdict(list)
        step: dict = {}
        for n, (e, si) in mapping.items():
            sid = str(e.get("id"))
            lines[sid] += fail_lines(results.get(n))
            step[f"regression.call{self._dn(n)}"] = f"{sid}#{si}"
        for c in self.checks:
            cid = str(c.get("id") or "")
            if cid in step:
                c["of"] = step[cid]
            elif cid.startswith("regression.") and cid[len("regression."):] in lines \
                    and c.get("result") != "PASS":
                c["fails"] = sorted(set(lines[cid[len("regression."):]]))

    def _run_groups(self, groups: list, boot: list, entry_of: dict, mapped: bool,
                    run_deadline: Optional[float] = None, run_budget_min: float = 0) -> dict:
        """Run every suite group (a fresh playtest each, a tool-error-only group retried
        once) and return the results keyed by studio CALL number for GateRunner.tally.
        calls mode: past `run_deadline` the remaining groups are not run (each CALL a
        `FAIL: GATE call n not run` line), and a group stopped by its own budget is
        never retried."""
        results, boots, played = {}, {}, 0
        self._all_results = results
        for gi, g in enumerate(groups):
            if run_deadline is not None and time.monotonic() > run_deadline:
                for c in g["calls"]:
                    if c["kind"] == "skip":
                        results[c["n"]] = "SKIP offstudio — recorded as SKIP, never as PASS"
                        continue
                    results[c["n"]] = (f"FAIL: GATE call {self._dn(c['n'])} not run — the run "
                                       f"budget ({run_budget_min:g} min) was spent")
                    self.add(check(f"regression.call{self._dn(c['n'])}", "UNKNOWN", results[c["n"]]))
                    self.emit_call(c, c.get("payload") or "", results[c["n"]], True)
                continue
            att = self._run_group(g, boot, entry_of)
            if set(att["tool_err"]) - set(att.get("limit") or []) and not att["boot_bad"] \
                    and not self._assert_fail(att) and mapped and not att.get("budget"):
                self.raw(f"RETRY {g['label']}", "",
                         f"first run had tool errors/timeouts at {att['tool_err']} and no assertion "
                         f"FAIL: re-running once in a fresh playtest (both runs are in this log)")
                self.emit(f"RETRY {g['label']}: the first run had only tool errors/timeouts (no "
                          f"assertion FAIL); re-running once in a fresh playtest")
                first = att
                att = self._run_group(g, boot, entry_of)
                att["chk"].append(check(f"regression.{g['label']}.retry", "SKIP",
                                        f"isolation-sensitive: first run tool errors at {first['tool_err']}; "
                                        f"second run used", required=False))
            played += bool(att["boot"])
            for n, t in att["boot"].items():
                if n not in boots or not boots[n].startswith("FAIL"):
                    boots[n] = t
            self.checks.extend(att["chk"])
            if g.get("rerun"):
                e = g["entries"][0]
                texts = [att["res"][c["n"]] for c in g["calls"] if c["n"] in att["res"]]
                v, why = mirror_verdict(e, texts, offstudio=all(c["kind"] == "skip" for c in g["calls"]))
                if att["tool_err"]:
                    v, why = "UNKNOWN", f"tool errors at {att['tool_err']}"
                self.add(check(f"regression.{e.get('id')}.rerun_after_{g['rerun']}", v, why))
            else:
                results.update(att["res"])
            if att["boot_bad"]:
                left = [x["label"] for x in groups[gi + 1:]]
                if left:
                    self.add(check("regression.stopped", "FAIL", "boot gate failed: not run: "
                                   + ", ".join(left)))
                    self.emit("FAIL: GATE boot - the boot gate failed: not run: " + ", ".join(left))
                break
        results.update(boots)
        if played and not any(c["id"] == "regression.boot" for c in self.checks):
            self.add(check("regression.boot", "PASS", f"boot gate PASS in {played} playtest(s)"))
        return results

    def _bridge_handoff(self, stem: str) -> tuple:
        """(set code, clear code, problem) for the _G values a suite's runbook hands over."""
        sets, clears = [], []
        for key, path in (BRIDGE_HANDOFFS.get(stem) or {}).items():
            rc, txt = self.run_cmd(["git", "show", f"{self.head or 'HEAD'}:{path}"], self.repo, 30)
            if rc != 0 or not txt:
                return "", "", f"its runbook hands {path} over on _G.{key} and git show failed"
            sets.append(f"_G.{key} = {luau_long(txt)}")
            clears.append(f"_G.{key} = nil")
        return "\n".join(sets), "\n".join(clears), None

    def run_bridge(self, c: dict) -> tuple:
        f = c.get("file")
        if not f:
            return f"{BRIDGE_LIMIT}: the CALL line names no file", True
        if c["vm"] == "client":
            return (f"{BRIDGE_LIMIT} {f}: the runner runs a bridge suite in the server VM or the "
                    f"Edit VM only; it has no client-VM path"), True
        body = self.bridge.content(f"/tests/{f}")
        if body is None:
            return f"{BRIDGE_LIMIT} {f}: tests/{f} is not in HEAD", True
        try:
            source = body.decode("utf-8")
        except UnicodeDecodeError:       # sent as text now: it must be text as it stands
            return f"{BRIDGE_LIMIT} {f}: tests/{f} is not UTF-8 text", True
        why = bridge_limits(source)
        if why:
            return f"{BRIDGE_LIMIT} {f}: {why}", True
        stem = os.path.splitext(os.path.basename(f))[0]
        handoff, clear, why = self._bridge_handoff(stem)
        if why:
            return f"{BRIDGE_LIMIT} {f}: {why}", True
        # the template is filled in two halves around the source: the file name alone in
        # the first, the other blanks in the second, with the handed-over files last. So
        # neither the name, the source nor a handed-over file is read as a blank.
        before_src, after_src = BRIDGE.split("__SRC__")
        code = before_src.replace("__FILE__", luau_long(f)) + luau_long(source) + fill(
            after_src,
            reboot="false" if stem in NO_REBOOT_BRIDGE or c["vm"] == "edit" else "true",
            prefix=luau_long(BRIDGE_PREFIX), suffix=luau_long(BRIDGE_SUFFIX),
            handoff_clear=clear, handoff=handoff)
        label = f"CALL {c['n']} bridge {f}"
        before = self.console_lines()
        if c["vm"] == "edit":
            text, err = self.edit(code, label, self.call_timeout * 3)
        else:
            text, err = self._call(label, code, lambda: unwrap_community(self.community.call_tool(
                "execute_luau", {"code": code, "target": "server"}, timeout=self.call_timeout * 3)))
        if not err and "Requested module experienced an error while loading" in (text or ""):
            # a module the suite requires failed to load: its real error is only in the console
            cause = [ln.strip() for ln in console_delta(before, self.console_lines())
                     if CONSOLE_ERR_RE.search(ln)
                     and "Requested module experienced an error" not in ln][:3]
            if cause:
                text = (text.rstrip() + " [console: " + " | ".join(one_line(x, 300) for x in cause)
                        + "]")
                self.raw(f"{label} console cause", "get_console_output delta", " | ".join(cause))
        if not err and not flatten_value(text).strip():
            # a suite that print()s instead of returning: its lines only reach the console
            got = []
            for ln in console_delta(before, self.console_lines()):
                m = re.search(r"((?:PASS|FAIL): .*)$", ln)
                if m:
                    got.append(m.group(1))
            if got:
                text = "\n".join(got)
                self.raw(f"{label} console fallback", "get_console_output delta", text)
        return text, err

    def tally(self, selection: str, results: dict) -> dict:
        code = (FRESH_GATE + 'return __freshGate()'
                f".tally({luau_long(selection)}, {luau_value({int(k): v for k, v in results.items()})})")
        text, err = self.edit(code, "GateRunner.tally", self.call_timeout * 2)
        t = parse_tally("" if err else text)
        t["raw"] = text
        return t

    # ---- console ----------------------------------------------------------------
    def console_lines(self) -> Optional[list]:
        try:
            r = self.official.call("get_console_output", {}, timeout=self.call_timeout)
        except M.McpError:
            return None
        return None if r["is_error"] else r["text"].splitlines()

    def console_check(self, required: bool = True):
        end = self.console_lines()
        if end is None:
            self.add(check("console.errors", "UNKNOWN", "get_console_output unavailable", required=required))
            return
        errs = collections.Counter(ln.strip() for ln in end if CONSOLE_ERR_RE.search(ln))
        base = collections.Counter(ln.strip() for ln in (self.console_base or []) if CONSOLE_ERR_RE.search(ln))
        new = errs - base
        n = sum(new.values())
        self.add(check("console.errors", "PASS" if n == 0 else "FAIL",
                       "no new console errors" if n == 0 else f"{n} new: " + " | ".join(list(new)[:3]),
                       required=required))

    # ---- verdict ----------------------------------------------------------------
    def finish(self, error: Optional[str] = None, *, evidence: bool = False, meta: str = "") -> dict:
        """<head12>.<mode>.json (a stories/regression run can never overwrite or stand in
        for the sprint verdict; H4), latest.json + latest/<mode>.json, the raw log."""
        baseline = None
        if self.mode == "sprint" and not error:
            baseline = apply_baseline(self.checks, load_baseline(self.gate_dir, self.sprint))
        result = overall(self.checks, error)
        head = self.head or "0" * 40
        v = {"schema": 1, "sprint": self.sprint, "head": head, "mode": self.mode,
             "run_id": self.run_id, "started": self.started, "finished": time.time(), "result": result,
             "checks": self.checks, "captures": self.captures,
             "regression": self.regression, "summary_line": summary_line(self.sprint, result),
             "error": error}
        if baseline:
            v["baseline"] = baseline
        if self.head:
            # the content address of the code this verdict judged (B2 result store)
            with contextlib.suppress(Exception):
                tree = self._tree(self.head)
                if tree:
                    v["tree"] = tree
        path = os.path.join(self.gate_dir, verdict_name(head, self.mode))
        self.verdict_path = path
        self.raw_path = os.path.join(self.gate_dir, f"{head[:12]}.{self.mode}.raw.log")
        with open(self.raw_path, "a", encoding="utf-8") as f:
            f.write("".join(self._raw))
        latest = [os.path.join(self.gate_dir, "latest.json"),
                  os.path.join(self.gate_dir, "latest", f"{self.mode}.json")]
        write_json(path, v)
        for p in latest:
            write_json(p, v)
        if v.get("captures"):
            try:                         # the review sheet is a convenience: never a verdict
                from . import review_sheet
                v["review_sheet"] = rel(self.repo, review_sheet.build_sheet(self.repo, path))
                write_json(path, v)
                for p in latest:
                    write_json(p, v)
            except Exception as e:                                # noqa: BLE001
                self._raw.append(f"REVIEW SHEET FAILED {type(e).__name__}: {e}\n")
        if evidence:
            append_evidence(self.repo, self.sprint, v, rel(self.repo, path), meta)
        if self.mode == "baseline" and not error:
            # the automatic baseline (B2): what the sprint's regression looked like at its
            # base commit; apply_baseline reads it, carry_plan reuses its passed suites
            write_json(os.path.join(self.gate_dir, "baseline.json"), v)
        self.status("done", "")
        return v


# ---- baseline-relative regression (UI-02a, 2026-10-20) ------------------------------
# A sprint's regression selection can hold suites that are already red on its base commit
# (UI-02a: six suites and 15 calls failed identically at a1b298b). Requiring them all to pass
# made the gate impossible. With a baseline (a regression verdict recorded at the base
# commit, `.plan/tmp/gate/<sprint>/baseline.json`), a red regression check that is no worse
# than the baseline becomes a non-required "PRE-EXISTING" check; new or worse failures stay
# required. Without a baseline nothing changes.
_SUITE_RE = re.compile(r"pass=(\d+) fail=(\d+)")
_CALL_NO = re.compile(r"\bCALL \d+\b|\bcall\d+\b")


def load_baseline(gate_dir: str, sprint: str) -> Optional[dict]:
    """This sprint's baseline, recorded by a baseline run (v0.181.370: not any listed result)."""
    v = _read_json_file(os.path.join(gate_dir, "baseline.json"))
    if not isinstance(v, dict) or not isinstance(v.get("checks"), list):
        return None
    if GR.trusted() is not None and not GR.baseline_of(v, sprint):
        return None
    return v if GR.counts(v, GR.trusted()) else None


def on_head(v: dict) -> bool:
    """A stored result was taken on its commit's code: none of its Studio-against-HEAD checks
    failed (before v0.181.370 the run went on after one and kept its passes)."""
    return not any(isinstance(c, dict) and re.match(r"(?:host\.live_hash|calls\.verify_)",
                                                    str(c.get("id") or ""))
                   and c.get("result") not in ("PASS", "SKIP") for c in v.get("checks") or [])


def _read_json_file(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _call_key(c: dict) -> str:
    return c.get("result", "") + "|" + _CALL_NO.sub("CALL #", str(c.get("detail") or "")).strip()


_MEASURED = re.compile(
    r"(?<![A-Za-z0-9_.])-?(?:\d+\.\d+(?:e[-+]?\d+)?|\d+(?=\s?(?:ms|s|sec|secs|seconds|studs?|px|%|fps|"
    r"KB|MB)(?![A-Za-z]))|\d{5,}(?![\w.])|(?<=got )\d+|(?<=was )\d+|(?<=found )\d+)")


def fail_lines(text) -> list:
    """The assertion failures in a CALL's output, comparable between two runs: a measured value
    does not count (a decimal, a number with a unit, what was got, a long id), every other
    number does (slot 3 and slot 4 are two failures)."""
    out = {_MEASURED.sub("#", ln.strip()[len("FAIL:"):]).strip()[:200]
           for ln in str(text or "").splitlines()
           if ln.strip().startswith("FAIL:") and not ln.strip().startswith("FAIL: GATE")}
    return sorted(out)[:200]


def apply_baseline(checks: list, base: Optional[dict]) -> Optional[dict]:
    """Mark regression failures that the baseline already had as non-required. Returns a
    summary for the verdict, or None without a baseline.

    v0.181.370: the SAME failure, not the same number of them. A suite is excused when every
    assertion that fails now failed at the base too (`fails`), and a call when that very step of
    that suite (`of`) had the same result there: a sprint that fixes one test and breaks another
    kept its count, and one call that timed out excused every other one that did. A baseline
    written before this has neither and is compared by its counts, as it was."""
    if not base:
        return None
    bchecks = [c for c in base.get("checks") or [] if isinstance(c, dict)]
    b_suite = {c["id"]: c for c in bchecks if str(c.get("id", "")).startswith("regression.")
               and _SUITE_RE.search(str(c.get("detail") or ""))}
    b_rows = [c for c in bchecks if c.get("result") in ("FAIL", "UNKNOWN")
              and str(c.get("id", "")).startswith("regression.")]
    b_calls = {_call_key(c) for c in b_rows}
    b_steps = {(c.get("of") or c["id"], _call_key(c)) for c in b_rows}
    named = any(c.get("of") for c in b_rows) or any("fails" in c for c in b_suite.values())
    tag = str(base.get("head") or "")[:12] or "baseline"
    pre, new = [], []
    verdict = None
    for c in checks:
        cid = str(c.get("id") or "")
        if not cid.startswith("regression.") or c.get("result") == "PASS" or not c.get("required"):
            continue
        if cid == "regression.verdict":
            verdict = c
            continue
        m = _SUITE_RE.search(str(c.get("detail") or ""))
        ok = False
        if m and cid in b_suite:
            bm = _SUITE_RE.search(str(b_suite[cid].get("detail") or ""))
            if bm and b_suite[cid].get("result") != "PASS":
                ok = int(m.group(1)) >= int(bm.group(1)) and int(m.group(2)) <= int(bm.group(2))
                if ok and "fails" in b_suite[cid]:
                    bf, cf = list(b_suite[cid]["fails"] or []), list(c.get("fails") or [])
                    if bf:
                        # which one failed is not known (none named): not the same as at the base
                        ok = bool(cf) and set(cf) <= set(bf)
                    else:
                        # red at the base with no assertion named (a pass count below the
                        # expected one, a call error): the same when none is named now either,
                        # by the counts above; a named one now is new
                        ok = not cf
        elif not m and named:
            ok = (c.get("of") or cid, _call_key(c)) in b_steps
        elif not m:
            ok = _call_key(c) in b_calls
        if ok:
            c["required"] = False
            c["detail"] = f"PRE-EXISTING at {tag} (not worse than the baseline): " + str(c.get("detail"))
            pre.append(cid)
        else:
            new.append(cid)
    if verdict is not None and not new:
        verdict["required"] = False
        verdict["detail"] = (f"PRE-EXISTING at {tag}: every failing regression check is no worse "
                             f"than the baseline; " + str(verdict.get("detail")))
    return {"head": base.get("head"), "pre_existing": pre, "new_or_worse": new}


def verdict_name(head: str, mode: str) -> str:
    return f"{(head or '0' * 40)[:12]}.{mode}.json"


# ---- shared output helpers -------------------------------------------------------
def summary_line(sprint: str, result: str) -> str:
    return f"GATE {sprint} {'PASS' if result == 'PASS' else 'FAIL'}"


def rel(repo: str, path: str) -> str:
    try:
        return os.path.relpath(path, repo).replace("\\", "/")
    except ValueError:
        return path


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=1)
    for _ in range(20):                    # a reader holding the file open on Windows
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)


def evidence_block(sprint: str, v: dict, verdict_rel: str, meta: str = "") -> str:
    """The block adapter._log_evidence and tools/gate.ps1 -Finish read (H6):
    GATE RUN ..., `PASS: GATE HEAD <sha>` (only when host.head passed), the raw check
    lines, `=== GATE FINISH ===`, one `VERDICT PASS|FAIL: GATE <id>` per required check
    (UNKNOWN/SKIP -> FAIL), then `GATE <ID> PASS|FAIL`. Every Studio-sourced text is
    folded onto its own line so it can never forge a marker or a verdict line."""
    head = str(v.get("head") or "")
    checks = [c for c in v.get("checks") or [] if isinstance(c, dict)]
    lines = [f"=== GATE studio_gate ({v.get('mode')}) ===",
             one_line(f"GATE RUN sprint={sprint} mode={v.get('mode')} head={head[:12]} "
                      f"run_id={v.get('run_id') or '-'} {meta}", 2000)]
    if re.fullmatch(r"[0-9a-f]{40}", head) and any(
            c.get("id") == "host.head" and c.get("result") == "PASS" for c in checks):
        lines.append(f"PASS: GATE HEAD {head}")
    for c in checks:
        tail = "" if c.get("required") else " (not required)"
        det = f" — {one_line(c.get('detail'), 400)}" if c.get("detail") else ""
        lines.append(f"{c.get('result')}: GATE {one_line(c.get('id'), 120)}{det}{tail}")
    if v.get("error"):
        lines.append(f"FAIL: GATE runner error — {one_line(v['error'], 400)}")
    lines.append("=== GATE FINISH ===")
    for c in checks:
        if c.get("required"):
            ok = c.get("result") == "PASS"
            lines.append(f"VERDICT {'PASS' if ok else 'FAIL'}: GATE {one_line(c.get('id'), 120)}")
    if not any(c.get("required") for c in checks):
        lines.append("VERDICT FAIL: no required gate checks")
    if v.get("error"):
        lines.append("VERDICT FAIL: GATE runner error")
    lines.append(f"VERDICT FILE {verdict_rel}")
    lines.append(summary_line(sprint, v.get("result")))
    return "\n".join(lines) + "\n"


def append_evidence(repo: str, sprint: str, v: dict, verdict_rel: str, meta: str = "") -> str:
    path = os.path.join(repo, "docs", "progress", f"{sprint}_EVIDENCE_RAW.log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    block = evidence_block(sprint, v, verdict_rel, meta)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(block)
    return path


def project_name(repo: str) -> Optional[str]:
    try:
        with open(os.path.join(repo, "default.project.json"), encoding="utf-8") as f:
            return json.load(f).get("name")
    except (OSError, ValueError):
        return None


def rojo_port(repo: str) -> int:
    """The port Rojo serves on: game.toml [ports] rojo (a kit game's tools/rojo_serve.ps1
    passes it with --port; v0.181.340), else default.project.json's servePort, else Rojo's
    default."""
    try:
        import tomllib
        with open(os.path.join(repo, "game.toml"), "rb") as f:
            port = (tomllib.load(f).get("ports") or {}).get("rojo")
        if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536:
            return port
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        with open(os.path.join(repo, "default.project.json"), encoding="utf-8") as f:
            return int(json.load(f).get("servePort") or DEFAULT_ROJO_PORT)
    except (OSError, ValueError, TypeError):
        return DEFAULT_ROJO_PORT


def show_at(repo: str, rev: str, path: str) -> Optional[str]:
    """`git show <rev>:<path>` text, or None when the file is not in that commit."""
    try:
        p = subprocess.run(["git", "-C", repo, "show", f"{rev}:{path}"], capture_output=True,
                           timeout=60, **_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.decode("utf-8-sig", "replace") if p.returncode == 0 else None


def plan_rel(sprint: str) -> str:
    return f"docs/progress/{sprint}_gate.json"


def load_plan(repo: str, sprint: str, rev: str = "HEAD") -> tuple:
    """(plan dict | None, problem | None), read from the COMMIT (git show), never the
    working tree: the implementer can't turn the gate into a no-op with an uncommitted
    plan edit (H5)."""
    rp = plan_rel(sprint)
    text = show_at(repo, rev, rp)
    if text is None:
        there = os.path.exists(os.path.join(repo, *rp.split("/")))
        return None, f"{rp} is not committed at {rev}" + (" (it exists only in the working tree)"
                                                          if there else "")
    try:
        plan = json.loads(text)
    except ValueError as e:
        return None, f"{rp} at {rev} is not valid JSON: {e}"
    if not isinstance(plan, dict):
        return None, f"{rp} at {rev} is not a JSON object"
    return plan, None


def load_index(repo: str, rev: str = "HEAD") -> dict:
    text = show_at(repo, rev, "tests/RegressionIndex.lua")
    if text is None:
        return {"entries": [], "subsets": {}}
    try:
        return parse_regression_index(text)
    except (ValueError, IndexError):
        return {"entries": [], "subsets": {}}


def project_at(repo: str, rev: str = "HEAD") -> Optional[dict]:
    text = show_at(repo, rev, "default.project.json")
    try:
        return json.loads(text) if text is not None else None
    except ValueError:
        return None


def suite_reader(repo: str, rev: str = "HEAD") -> Callable:
    cache = {}

    def read(file: str) -> str:
        if file not in cache:
            cache[file] = show_at(repo, rev, f"tests/{file}.lua") or ""
        return cache[file]
    return read


def plan_checks(plan: dict, files: list, explicit_selection: Optional[str], affected: str) -> list:
    """Sprint-plan sanity (H5/M3): UI screens under test need stories; an explicit empty
    selection may not skip suites the changed files map to."""
    out = []
    ui = [f for f in files if f.replace("\\", "/").startswith("src/client/UI/")]
    if ui and not (plan or {}).get("stories"):
        out.append(check("plan.stories", "FAIL", "UI files under test but the plan has no stories: "
                         + ", ".join(ui[:5])))
    if explicit_selection is not None and not str(explicit_selection).strip() and affected:
        out.append(check("plan.selection", "FAIL", f"selection is empty but the files under test map "
                         f"to {affected!r}; that regression runs instead"))
    return out


def studio_mode(text: str) -> str:
    """get_studio_state text -> edit | play | unknown."""
    # 2026-11-13: the official server answers "- Current Studio Mode: Play" (or Edit). The
    # patterns below have no "mode: play" form, so a playtest read as unknown: the calls
    # mode never stopped a leftover playtest and failed "Playtest already running" instead.
    m = re.search(r"studio mode\s*[:=]\s*\W*([a-z]+)", (text or "").lower())
    if m:
        if m.group(1) in ("play", "playing", "run", "running", "playtest", "test"):
            return "play"
        if m.group(1) == "edit":
            return "edit"
    data = extract_json(text)
    blob = json.dumps(data).lower() if data is not None else (text or "").lower()
    if re.search(r'"(is_?playing|is_?running|playtest(ing)?)"\s*:\s*true', blob) or re.search(
            r"\b(play mode|playing|running|run mode|simulating)\b", blob):
        return "play"
    if re.search(r"\bedit\b", blob):
        return "edit"
    return "unknown"


# ---- modes -----------------------------------------------------------------------
def run_doctor(repo: str, place: Optional[str], out=print, official=None, community=None,
               timeout: float = 60.0, sync: str = "rojo") -> int:
    g = Gate(repo, "doctor", "doctor", place=place, official=official, community=community,
             call_timeout=timeout, out=out, sync=sync)
    fixes = []

    def need(cid, ok, detail, fix):
        g.add(check(cid, "PASS" if ok is True else ("UNKNOWN" if ok is None else "FAIL"), detail))
        if ok is not True:
            fixes.append(f"{cid}: {fix}")

    try:
        try:
            names = g.official.client.tool_names()
            need("doctor.official_mcp", "execute_luau" in names, f"{len(names)} tools",
                 r"open Roblox Studio with the MCP plugin enabled; %LOCALAPPDATA%\Roblox\mcp.bat must exist")
        except M.McpError as e:
            need("doctor.official_mcp", False, str(e), r"open Roblox Studio; check %LOCALAPPDATA%\Roblox\mcp.bat")
        try:
            names = g.community.tool_names()
            need("doctor.community_mcp", "capture_screenshot" in names, f"{len(names)} tools",
                 f"install Node.js; run npx -y {M.COMMUNITY_PACKAGE} once; enable its Studio plugin")
        except M.McpError as e:
            need("doctor.community_mcp", False, str(e), f"install Node.js and {M.COMMUNITY_PACKAGE}")
        studio_ok = False
        try:
            g.official.resolve()
            studio_ok = True
            need("doctor.studio", True, f"{g.official.studio_name} ({g.official.studio_id})", "")
        except M.McpError as e:
            need("doctor.studio", False, str(e),
                 f"open exactly one Studio on the {g.place or PLACE_WORD} place (or pass --place NAME)")
        try:
            com = g.community
            if isinstance(com, M.CommunityStudio):
                com.resolve()
                need("doctor.community_studio", True,
                     f"{com.place_name or 'one instance'} (instance {com.instance_id or '-'})", "")
        except M.McpError as e:
            need("doctor.community_studio", False, str(e),
                 "the community plugin must be connected to the same single Studio (or pass --place NAME)")
        if studio_ok:
            try:                                         # v0.181.371
                g.check_account()
                if g._account_ok:
                    need("doctor.account", True, "the slot's recorded Roblox account", "")
            except (GateTooling, M.McpError) as e:
                need("doctor.account", False, str(e), "sign in to the recorded account in Studio, or "
                     "correct the record; every push, gate and playtest stops until then")
                g._account_ok = True                     # said once; the doctor only reads
                g._place_bad = ""
            try:                                         # v0.181.367
                if g.place_rule() is not None:
                    g.check_place(both=True)
                    need("doctor.place", True, PR.wanted(g.place_rule())
                         if g.place_rule()["strict"] else "not LIVE", "")
            except (GateTooling, M.McpError) as e:
                need("doctor.place", False, str(e), "open the TEST place, or correct the ids "
                     "named above; every push, gate and playtest stops until then")
                g._place_bad = ""                        # the doctor only reads
            try:
                st = g.official.call("get_studio_state", {}, timeout=timeout)
                mode = studio_mode(st["text"])
                need("doctor.edit_mode", True if mode == "edit" else (None if mode == "unknown" else False),
                     f"mode={mode}: {st['text'][:120]}", "stop the playtest (Studio must be in Edit mode)")
            except M.McpError as e:
                need("doctor.edit_mode", None, str(e), "check get_studio_state")
            code = fill(DOCTOR, devices=luau_value([[d, w, h] for d, w, h in DEVICES]))
            text, err = g.edit(code, "doctor")
            d = None if err else extract_json(text)
            if not isinstance(d, dict):
                need("doctor.datamodel", None, (text or "")[:200], "execute_luau (Edit) failed; see raw log")
            else:
                need("doctor.show_dev_gui", d.get("showDev") is True, str(d.get("showDev")),
                     "set StarterGui.ShowDevelopmentGui = true")
                need("doctor.http_enabled", d.get("http") is True, str(d.get("http")),
                     "Game Settings > Security > Allow HTTP Requests = on (HttpService.HttpEnabled)")
                how = {"rojo": "let Rojo sync", "mcp_push": "run `studio_gate --sync mcp_push "
                       "push` (or any gate run)", "manual": "copy it into Studio"}[g.sync]
                need("doctor.story_harness", d.get("harness") is True, str(d.get("harness")),
                     f"commit tests/lib/StoryHarness.lua and {how} (ReplicatedStorage.TestLib)")
                need("doctor.gate_runner", d.get("gateRunner") is True and d.get("regressionIndex") is True,
                     f"GateRunner={d.get('gateRunner')} RegressionIndex={d.get('regressionIndex')}",
                     f"{how}: ServerScriptService.GateRunner / RegressionIndex")
                devs = d.get("devices") or {}
                missing = [n for n, _, _ in DEVICES if devs.get(n) is not True]
                need("doctor.devices", not missing,
                     ("created " + ",".join(d.get("created") or []) if d.get("created") else "all present")
                     if not missing else "missing " + ",".join(missing) + " " + str(d.get("deviceError") or ""),
                     f"create the missing devices ({', '.join(missing) or '-'}) in the Device "
                     f"Emulator (Name, Width, Height, PixelDensity 96)")
        # v0.181.299 (Rojo optional): Rojo is required only when it syncs Studio
        if g.sync == "rojo":
            port = rojo_port(repo)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/rojo", timeout=3) as r:
                    need("doctor.rojo", r.status == 200, f"rojo serve on {port}", "")
            except OSError as e:
                need("doctor.rojo", False, f"port {port}: {e}",
                     f"start the one rojo serve on port {port} (game.toml [ports] rojo; a kit "
                     f"game's tools/rojo_serve.ps1 starts it) and connect the plugin")
        elif g.sync == "mcp_push":
            # a dry run: how much the next push would write (read-only, nothing written)
            if not studio_ok:
                need("doctor.push", None, "no Studio to compare with", "open the TEST place")
            else:
                try:
                    res = sync_head(g, dry_run=True)
                    # an untagged instance of the wrong class stops every push until fixed
                    need("doctor.push", not res["conflicts"], sync_summary(res),
                         "run `studio_gate --sync mcp_push push --adopt-clean` once (deletes "
                         "the untagged wrong-class and unmapped scripts, no children only), or "
                         "fix them in Studio by hand: " + "; ".join(res["conflicts"][:6]))
                    if res["untracked"] and not res.get("imported"):
                        g.add(check("doctor.push_untracked", "FAIL",
                                    f"{len(res['untracked'])} untagged script(s) HEAD does not "
                                    "map still run in Studio: "
                                    + ", ".join(res["untracked"][:20])
                                    + " (`push --adopt-clean` deletes them once)",
                                    required=False))
                except GateTooling as e:
                    need("doctor.push", False, str(e),
                         "fix the project file / checkout named above; the push needs it")
        else:
            g.add(check("doctor.sync", "PASS", "studio_sync = manual: no Rojo and no push; the "
                        "implementer copies HEAD into Studio and every gate's pre-play check "
                        "proves the copy (a stale copy stops the gate as tooling)",
                        required=False))
        lune = shutil.which("lune")
        need("doctor.lune", bool(lune), lune or "not on PATH", f"run rokit install in the {PLACE_WORD} repo")
    finally:
        g.close()
    for c in g.checks:
        out(f"{c['result']}: {c['id']} — {c['detail']}")
    for f in fixes:
        out(f"FIX {f}")
    ok = overall(g.checks) == "PASS"
    out(f"DOCTOR {'READY' if ok else 'NOT READY'}")
    return 0 if ok else 2


def _sprint_name(a) -> str:
    return a.sprint or (f"regression-{re.sub(r'[^A-Za-z0-9]+', '_', a.selection or 'x')}"[:64])


def run_gate(a, out=print, official=None, community=None, run_cmd=default_run_cmd) -> int:
    mode = a.cmd
    sprint = _sprint_name(a)
    run_id = getattr(a, "run_id", None) or os.environ.get("FOUNDRY_GATE_RUN_ID") or ""
    busy = acquire_lock(a.repo, sprint, mode)
    if busy:                      # never touch another runner's status / Studio session
        out(f"GATE {sprint} BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        return _run_gate(a, mode, sprint, run_id, out, official, community, run_cmd)
    finally:
        release_lock(a.repo)


class _MockDone(Exception):
    """The mock lane finished the sprint branch early (not an error)."""


def _run_gate(a, mode, sprint, run_id, out, official, community, run_cmd) -> int:
    g = Gate(a.repo, sprint, mode, place=a.place, official=official, community=community,
             run_cmd=run_cmd, call_timeout=a.timeout, out=out, run_id=run_id,
             sync=sync_mode(a))
    g.status("starting", "")
    error = None
    meta = ""
    try:
        if mode == "sprint":
            plan, problem = load_plan(g.repo, sprint)
            files = files_arg(a.files)
            files += [f for f in (plan or {}).get("files") or [] if isinstance(f, str) and f not in files]
            if plan_rel(sprint) not in files:
                files.append(plan_rel(sprint))       # the plan itself must be committed (clean tree)
            g.add(check("host.gate_plan", "FAIL" if problem else "PASS",
                        problem or f"{plan_rel(sprint)} read from HEAD"))
            plan = plan or {}
            expect = g.host_checks(files, a.tier)
            g.index = load_index(g.repo, g.head or "HEAD")
            affected = affected_selection(files, g.index, suite_text=suite_reader(g.repo, g.head or "HEAD"),
                                          comment_only=lambda f: comment_only_change(g.repo, f, a.base))
            explicit = a.selection if a.selection is not None else plan.get("selection")
            selection = affected if explicit is None or not str(explicit).strip() else str(explicit)
            for c in plan_checks(plan, files, explicit, affected):
                g.add(c)
            meta = f"files=[{','.join(files)}] selection={selection or 'none'} tier={a.tier}"
            if plan.get("lane") == "mock":
                # UI-D1-style design sprint: HTML mock frames only; no Studio, no playtest,
                # no regression (nothing under src/ or tests/ changes in a mock sprint)
                meta += " lane=mock"
                g.run_mock(plan.get("stories") or [])
                g.add(check("regression.selection", "SKIP", "mock lane: no Studio suites", required=False))
                raise _MockDone()
            g.preflight()
            push_studio(g, g.sync, under_test=sorted(                 # v0.181.299
                set(expect or {}) | g.uses(
                    [e["id"] for e in select_entries(g.index, selection or "") or []],
                    play=any(plan.get(k) for k in ("stories", "wiring", "touch", "focus")))))
            g.console_base = g.console_lines()
            # v0.181.370: nothing is judged, and nothing is stored, on code that is not HEAD's
            g.studio_is_head(expect or {}, "host.live_hash")
            stories = plan.get("stories") or []
            carry = g.carry_plan(selection or "", plan_rel(sprint))
            sv = carry.get("story_from") or {}
            stag = str(sv.get("head") or "")[:12]
            prev_story = [c for c in sv.get("checks") or [] if isinstance(c, dict)
                          and str(c.get("id", "")).startswith(("story.", "focus."))]
            failed_names = set(carry.get("stories_failed") or [])
            focus_ok = all(c.get("result") == "PASS" for c in prev_story
                           if str(c.get("id", "")).startswith("focus.") and c.get("required"))
            if stories and prev_story and focus_ok and (carry.get("stories") or failed_names):
                # no src/ file and no story input changed since that verdict: its PASSED story
                # checks and their captures carry; only the stories that failed there re-run
                kept = [c for c in prev_story if c.get("result") == "PASS" and not (
                    str(c["id"]).startswith("story.")
                    and str(c["id"])[len("story."):].split("@")[0] in failed_names)]
                for c in kept:
                    g.add(dict(c, detail=f"CARRIED from {stag} (no src/ or story change): "
                                         + str(c.get("detail") or "")))
                g.captures.extend(cp for cp in sv.get("captures") or []
                                  if isinstance(cp, dict) and cp.get("story") not in failed_names)
                g.raw("carry", "", f"carried {len(kept)} story/focus check(s) from {stag}"
                      + (f"; re-running failed: {','.join(sorted(failed_names))}"
                         if failed_names else ""))
                if failed_names:
                    g.run_stories(stories, sorted(failed_names))
            else:
                if stories:
                    g.run_stories(stories)
                g.run_focus(plan.get("focus"), stories, in_play=False)
            live = plan.get("wiring") or plan.get("touch") or any(
                not isinstance(x, dict) or not x.get("story") for x in plan.get("focus") or [])
            if live:
                g.status("playtest", "wiring")
                if g.start_playtest():
                    try:
                        g.run_snippets("wiring", plan.get("wiring"))
                        g.run_snippets("touch", plan.get("touch"))
                        g.run_focus(plan.get("focus"), stories, in_play=True)
                    finally:
                        g.stop_playtest()
            if selection:
                frm = carry.get("suite_from") or {}
                keep = set(frm)
                for sid in sorted(keep):
                    src = frm[sid]
                    tag = str(src.get("head") or "")[:12] + (
                        " (baseline)" if src.get("mode") == "baseline" else "")
                    c = next(c for c in src.get("checks") or []
                             if isinstance(c, dict) and c.get("id") == f"regression.{sid}")
                    g.add(dict(c, detail=f"CARRIED from {tag} (no file it covers changed): "
                                         + str(c.get("detail") or "")))
                entries = [e.get("id") for e in (select_entries(g.index or {}, selection) or [])]
                rest = [x for x in entries if x not in keep]
                if keep:
                    g.raw("carry", "", f"carried {len(keep)} suite(s): {','.join(sorted(keep))}")
                if rest:
                    g.regression_lane(",".join(rest) if keep else selection)
                else:
                    g.add(check("regression.selection", "PASS",
                                "every selected suite CARRIED from an earlier verdict",
                                required=False))
            else:
                g.add(check("regression.selection", "SKIP", "no affected suites", required=False))
            g.console_check()
        elif mode == "stories":
            rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
            g.head = head.strip() if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", head.strip()) else None
            plan, problem = load_plan(g.repo, sprint, g.head or "HEAD")
            if problem:
                g.add(check("host.gate_plan", "FAIL", problem))
            elif plan.get("lane") == "mock":
                g.run_mock(plan.get("stories") or [], a.story)
            else:
                g.preflight()
                push_studio(g, g.sync)
                g.console_base = g.console_lines()
                g.run_stories(plan.get("stories") or [], a.story)
                g.run_focus(plan.get("focus"), plan.get("stories") or [], in_play=False)
                g.console_check()
        elif mode == "baseline":
            # B2 (2026-10-21): the coordinator runs this once per sprint at the sprint's base
            # commit, before the first session (no model tokens): the plan's selection, else
            # the suites its file list affects. Red suites here are PRE-EXISTING later.
            rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
            g.head = head.strip() if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", head.strip()) else None
            plan, _problem = load_plan(g.repo, sprint, g.head or "HEAD")
            plan = plan or {}
            g.index = load_index(g.repo, g.head or "HEAD")
            explicit = a.selection if a.selection is not None else plan.get("selection")
            files = [f for f in plan.get("files") or [] if isinstance(f, str)]
            if plan.get("lane") == "mock":
                selection = ""
            elif explicit is not None and str(explicit).strip():
                selection = str(explicit)
            else:
                selection = affected_selection(files, g.index, suite_text=suite_reader(g.repo, g.head or "HEAD"))
            meta = f"baseline selection={selection or 'none'}"
            if selection:
                g.preflight()
                push_studio(g, g.sync, under_test=sorted(g.uses(
                    [e["id"] for e in select_entries(g.index, selection) or []])))
                g.console_base = g.console_lines()
                # its passes carry and its failures excuse: only on HEAD's code (v0.181.370)
                g.studio_is_head(None, "host.live_hash")
                g.regression_lane(selection)
            else:
                g.add(check("regression.selection", "SKIP", "nothing to baseline (no affected suites)",
                            required=False))
        elif mode == "regression":
            rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
            g.head = head.strip() if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", head.strip()) else None
            g.index = load_index(g.repo, g.head or "HEAD")
            g.preflight()
            push_studio(g, g.sync)
            g.console_base = g.console_lines()
            g.regression_lane(a.selection)
            g.console_check()
    except _MockDone:
        pass
    except Exception as e:                                   # tooling failure -> ERROR, exit 2
        error = f"{type(e).__name__}: {e}"
    finally:
        with contextlib.suppress(Exception):
            if g._playing:                                   # an interrupt mid-playtest
                g.stop_playtest()
        g.close()
    v = g.finish(error, evidence=(mode == "sprint"), meta=meta)
    for c in v["checks"]:
        if c["result"] != "PASS":
            out(f"{c['result']}: {c['id']} — {c['detail']}")
    if error:
        out(f"ERROR: {error}")
    if run_id:
        # what the coordinator checks the file by: after everything the game's own text can
        # reach, before Foundry's own last lines (the verdict line stays last, as tools read it)
        out(GR.line(run_id, v))
    out(f"VERDICT {rel(g.repo, g.verdict_path)}")
    out(v["summary_line"])
    if mode == "baseline":
        return 2 if v["result"] == "ERROR" else 0          # a red baseline is still a baseline
    return 2 if v["result"] == "ERROR" else (0 if v["result"] == "PASS" else 1)


def _record_tally(g: Gate, selection: str, t: dict):
    for sid, s in t["suites"].items():
        v = s["verdict"]
        g.add(check(f"regression.{sid}", v, s["line"], required=v != "SKIP"))
    raw = t.get("raw") or ""
    g.add(check("regression.verdict", t["verdict"],
                next((ln for ln in raw.splitlines()
                      if ln.startswith(("PASS: GATE regression", "FAIL: GATE regression", "SKIP: GATE regression"))),
                     raw[:200]), required=t["verdict"] != "SKIP"))
    g.regression = {"selection": selection, "suites": {k: v["verdict"] for k, v in t["suites"].items()},
                    "tally": raw}


# ---- calls mode (2026-10-27, reports/STUDIO_GATE_SCRIPTED_PLAN.md) ----------------------
# The Studio half of tools/gate.ps1 (the CALLs a session ran one by one) as a script: the
# same selection as gate.ps1 (D3: `full` = pinned rows only), PRE-PLAY verifyLive, every
# CALL in a fresh playtest per suite group with the boot gate, POST-PLAY verifyLive,
# GateRunner.tally, a HEAD check. The live lines file docs/progress/<ID>_studio_lines.txt
# is written and flushed as each CALL returns (ASCII, the session's shapes) so
# `gate.ps1 -Finish -StudioFile` and the control center's tracker read it unchanged.
# Rows needing more than one player (S17) are MANUAL (Victor 2026-10-27): listed, never run,
# never a red gate; the session runs just those with multiplayer_playtest.
STUDIO_LOCK_OWNER = "studio_gate"
MANUAL_WHY = "needs a 2-player playtest (session runs it with multiplayer_playtest)"
# 2026-10-30 (MV2-11 parked on S17, Victor "build it"): rows needing players > 1 now RUN, after
# the solo rows, in a multiplayer_playtest with that many clients (one lane per player count,
# tallied on its own). Unscoped eval_server_runtime / eval_client_runtime reach the group's
# server and client-1 (verified on robloxstudio-mcp 3.4.2). FOUNDRY_GATE_MULTIPLAYER=0 keeps
# the old MANUAL behaviour.
RUN_MULTIPLAYER = os.environ.get("FOUNDRY_GATE_MULTIPLAYER", "1") != "0"
MP_START_TIMEOUT_S = 170
MP_WAIT_S = 180.0
MP_KEY_OFFSET = 100000
LINES_REL = "docs/progress/{sprint}_studio_lines.txt"
GROUP_BUDGET_MIN = 10.0
RUN_BUDGET_FULL_MIN = 150.0
RUN_BUDGET_MIN = 30.0
BOOT_SERVER = 'return (require(game:GetService("ServerScriptService"):WaitForChild("GateRunner")).boot())'
BOOT_CLIENT = ('return (require(game:GetService("StarterPlayer"):WaitForChild("StarterPlayerScripts")'
               ':WaitForChild("GateRunner")).boot())')
# Studio-sourced CALL output that would read as a verdict/marker line of the gate itself
# is indented so it can never forge one (a FAIL: GATE line stays: it fails closed)
_FORGE_RE = re.compile(r"^(?:GATE \S+ (?:PASS|FAIL)\b|PASS: GATE HEAD\b|VERDICT\b|=== GATE\b"
                       r"|GATE RUN\b|SUITE \S+ pass=|(?:PASS|SKIP): GATE (?:suite|regression)\b"
                       r"|GATE regression\b|STUDIO LINES:|R1 plan:|R3 tally:|PRE-PLAY VERIFY"
                       r"|POST-PLAY VERIFY|SCRIPTED )")
_ASCII_MAP = {"\u2014": "-", "\u2013": "-", "\u2012": "-", "\u2212": "-", "\u2018": "'",
              "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u00a0": " ",
              "\u2192": "->", "\u2190": "<-", "\u2264": "<=", "\u2265": ">=", "\u00d7": "x",
              "\u2022": "*", "\u00b7": "."}


# 2026-10-28 UI-SKIN2: a new tests/UI_SKIN2_check.lua with no default.project.json mount
# never reaches Studio; PRE-PLAY verify called that "stale sync" (tooling) and the task
# stopped. A file Rojo cannot map at HEAD is the sprint's to fix: the pipeline hands it to
# the session (studio_calls, PROJECT_UNMAPPED marker) instead of blocking.
PROJECT_UNMAPPED = "PROJECT: not mapped in default.project.json at HEAD, so Rojo never syncs it: "
UNMAPPED_FIX = (". Move a new check into tests/checks/ (folder-mounted for server and client, "
                "found by name) or add its mounts to default.project.json like the other "
                "tests/*_check.lua rows, commit, then request the gate again; no CALL ran")


# 2026-11-02 AS-H07: 38 animation clips written as rbx_xml TEXT but named `.rbxm` under
# assets/roblox (Rojo-mounted). Rojo reads `.rbxm` as the binary container, refuses the WHOLE
# project ("Malformed rbxm file ... Invalid file header") and the slot's Studio kept the
# pre-sprint sources; PRE-PLAY verify called it stale sync and a Lead case parked the sprint.
# A file Rojo cannot read at HEAD is the sprint's to fix, like an unmapped one.
PROJECT_UNSERVABLE = ("PROJECT: Rojo cannot serve HEAD (it refuses the whole project, so "
                      "Studio keeps the old sources): rbx_xml text named .rbxm: ")
UNSERVABLE_FIX = (". A `.rbxm` is Roblox's binary container; a file starting `<roblox xmlns` "
                  "is rbx_xml and must be named `.rbxmx`. Clip files that are only uploaded "
                  "(roblox_cloud.py --type animation) belong outside Rojo's tree (for example "
                  "assets/exports/...), not under a mounted folder. Rename or move them (a "
                  "scope request if the new path is not in the plan), commit, then request the "
                  "gate again; no CALL ran")


def rojo_unservable(repo: str, rev: str = "HEAD", limit: int = 2000) -> list:
    """Files Rojo mounts at `rev` that it refuses to read: a `.rbxm` whose bytes are rbx_xml
    text (binary files start `<roblox!`). Read from the checkout (the gate checked out
    `rev`); [] when nothing is wrong or git cannot list."""
    mounts = rojo_mounts(project_at(repo, rev) or {})
    if not mounts:
        return []
    try:
        r = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", rev],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    out = []
    for f in r.stdout.splitlines()[:200000]:
        if not f.lower().endswith(".rbxm") or not rojo_resolve(mounts, f):
            continue
        try:
            with open(os.path.join(repo, *f.split("/")), "rb") as fh:
                head = fh.read(16)
        except OSError:
            continue
        if head.lstrip().startswith(b"<roblox") and not head.startswith(b"<roblox!"):
            out.append(f)
            if len(out) >= limit:
                break
    return out


_ROW_RE = re.compile(r"^(MISMATCH|UNRESOLVED) (.+?)(?: live=(\S*))?(?: head=(\S*))?[ \t\r]*$", re.M)


def verify_rows(text: str) -> list:
    """[(MISMATCH | UNRESOLVED, path, live, head)] of a verify text. A name may have spaces."""
    return [m.groups(default="") for m in _ROW_RE.finditer(text or "")]


def unmapped_unresolved(verify_text: str, repo: str, rev: str) -> list:
    """UNRESOLVED paths of a verify text that no Rojo mount at `rev` covers (all of them,
    or [] when any unresolved path IS mounted: then it is real sync staleness)."""
    paths = [p for word, p, _, _ in verify_rows(verify_text) if word == "UNRESOLVED"]
    if not paths:
        return []
    mounts = rojo_mounts(project_at(repo, rev) or {})
    out = [p for p in dict.fromkeys(paths) if not rojo_resolve(mounts, p)]
    return out if len(out) == len(dict.fromkeys(paths)) else []


# why Studio is not HEAD, per studio_sync (the words auto-heal's signatures read)
STALE_WHY = {"rojo": "Rojo / plugin sync is stale",
             "mcp_push": "the Studio push is stale: studio_sync = mcp_push pushed, yet Studio "
                         "is not HEAD",
             "manual": "the manual Studio copy is stale: studio_sync = manual, the implementer "
                       "must copy HEAD into Studio again"}


class GateTooling(Exception):
    """calls mode: the tooling failed (MCP gone, Studio stale, plan mismatch, HEAD
    moved): an ERROR verdict (exit 2), never a red gate."""


# v0.181.370: Rojo serves the working tree, so a file nobody committed is in Studio and not at
# HEAD. No sync mends that; the session is told (studio_calls.OWN_FILE_MARKERS), or the owner
# when a path is outside the sprint's files (studio_calls.foreign_uncommitted).
UNCOMMITTED = "UNCOMMITTED: the working tree has changes HEAD does not, and Studio shows them: "
UNCOMMITTED_FIX = (". Commit the ones that are this sprint's work, then request the gate again. "
                   "Leave a change that is not yours as it is and name it in your report")


# v0.181.370, with Rojo: a script whose Studio copy is neither HEAD's, the working tree's nor an
# earlier commit's was edited in Studio. A Rojo restart would overwrite that edit: the owner
# decides (autoheal OWNER_SIGS). One whose Studio copy is the working tree's while git sees no
# change differs in bytes git does not show (line endings): no restart mends that either.
# (what the owner does stands before the paths: a long list may be cut on its way to the Inbox)
STUDIO_EDITED = ("EDITED IN STUDIO: these scripts in Studio are not HEAD's, not the working "
                 "tree's and not an earlier commit's. Nothing was restarted, as a Rojo restart "
                 "would overwrite them. The owner saves the edit into the repository or discards "
                 "it in Studio, then the gate can run: ")
WORKTREE_BYTES = ("WORKING COPY: these scripts' files differ from HEAD in bytes git does not show "
                  "(line endings), and Rojo serves them as they are. The owner makes the working "
                  "copy match HEAD (.gitattributes and core.autocrlf decide line endings), then "
                  "the gate can run: ")
_EARLIER = 20                       # commits of a script looked at for an older copy
_KIND_ROWS = 40                     # differing scripts looked at


def rojo_answers(repo: str) -> bool:
    """Rojo's server answers on the project's port: what is saved reaches Studio."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{rojo_port(repo)}/api/rojo", timeout=3) as r:
            return int(getattr(r, "status", 200)) < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except (OSError, ValueError):
        return False


def studio_copy_kind(g, text: str) -> tuple:
    """(edited in Studio, working copy bytes) among the MISMATCH rows of `text`: Studio's hash
    against the working-tree file and the script's last commits. Both are empty when the sync is
    behind, which Rojo's restart mends: Rojo does not answer (Studio may hold a save nobody
    committed, from before it stopped), Studio lacks a script (a new mount Rojo has not read; not
    one the game's places leave out on purpose), or any script there is an earlier commit's."""
    every = verify_rows(text)
    rows = [(p, live, head) for word, p, live, head in every if word == "MISMATCH"]
    left = getattr(g, "left_out", None) or set()
    if not rows or any((word == "UNRESOLVED" or "missing" in live.split("/")) and p not in left
                       for word, p, live, _ in every) or not rojo_answers(g.repo):
        return [], []
    edited, wbytes = [], []
    for p, live, head in rows[:_KIND_ROWS]:
        lives = set(live.split("/")) - {head}
        if not lives or ".." in p.split("/") or p.startswith("/") or ":" in p:
            continue
        g.beat()
        try:
            with open(os.path.join(g.repo, *p.split("/")), "rb") as f:
                wt = fnv1a32_hex(f.read())
        except OSError:
            wt = ""
        if wt and lives <= {wt}:
            wbytes.append(p)
            continue
        rc, log = g.run_cmd(["git", "log", f"-n{_EARLIER}", "--format=%H", "--", p], g.repo, 60)
        revs = [h for h in log.split() if re.fullmatch(r"[0-9a-f]{40}", h)] if rc == 0 else []
        older = {fnv1a32_hex(b) for b in _cat(g.repo, [f"{h}:{p}" for h in revs]) if b is not None}
        if not revs or lives & older:
            return [], []
        edited.append(p)
    return list(dict.fromkeys(edited)), list(dict.fromkeys(wbytes))


def stale_studio(g, row: dict, what: str) -> GateTooling:
    """Why Studio does not hold HEAD, as the error of the run: the sprint's own files first
    (unmapped, unreadable for Rojo, not committed), else the sync."""
    if g.sync == "rojo" and not g.last_verify_all and callable(getattr(g, "verify_all", None)):
        # the files under test differ and nobody looked at the others: whether the sync is behind
        # or a script was edited in Studio is read from all of them
        kept = getattr(g, "last_verify_text", "")
        try:
            g.verify_all("host.scripts_all")
        except Exception:                                        # noqa: BLE001 (Studio is gone)
            pass
        g.last_verify_text = kept
    text = (getattr(g, "last_verify_text", "") or "") + "\n" + (g.last_verify_all or "")
    unmounted = unmapped_unresolved(text, g.repo, g.head or "HEAD")
    if unmounted:
        return GateTooling(PROJECT_UNMAPPED + ", ".join(unmounted[:8]) + UNMAPPED_FIX)
    unservable = rojo_unservable(g.repo, g.head or "HEAD")
    if unservable:
        more = f" (+{len(unservable) - 6} more)" if len(unservable) > 6 else ""
        return GateTooling(PROJECT_UNSERVABLE + ", ".join(unservable[:6]) + more
                           + UNSERVABLE_FIX)
    told = True                             # git said which files are not committed
    if g.sync != "mcp_push":
        bad = [p for _, p, _, _ in verify_rows(text)]
        dirty: list = []
        for some in in_batches(list(dict.fromkeys(bad))):
            rc, st = g.run_cmd(["git", "status", "--porcelain", "--"] + some, g.repo, 60)
            dirty += [ln.strip() for ln in st.splitlines() if ln.strip()] if rc == 0 else []
            told = told and rc == 0
        if dirty:
            return GateTooling(UNCOMMITTED + "; ".join(dirty[:8]) + UNCOMMITTED_FIX)
    if g.sync == "rojo" and told:
        edited, wbytes = studio_copy_kind(g, text)
        if edited:
            return GateTooling(STUDIO_EDITED + ", ".join(edited[:8]))
        if wbytes:
            return GateTooling(WORKTREE_BYTES + ", ".join(wbytes[:8]))
    return GateTooling("PRE-PLAY verify: Studio's loaded sources are not HEAD's ("
                       + one_line(row["detail"], 300) + f"); {what} ("
                       + STALE_WHY.get(g.sync, STALE_WHY["rojo"]) + ")")


def is_transport_failure(e: Exception) -> bool:
    """An MCP failure that means the server/connection is gone (not a timeout of
    one call, not an RPC error answered by a live server)."""
    if isinstance(e, M.McpTimeout):
        return False
    return not re.search(r" error (?:-?\d+|None): ", str(e))


def ascii_fold(s) -> str:
    """One line of text as plain ASCII (the earlier paste defect: -Finish read a
    UTF-8 file through Get-Content as cp1252)."""
    s = "".join(_ASCII_MAP.get(ch, ch) for ch in str(s))
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        if ch == "\t" or 32 <= ord(ch) < 127:
            out.append(ch)
        elif ord(ch) < 32 or unicodedata.combining(ch):
            out.append(" " if ord(ch) < 32 else "")
        else:
            out.append("?")
    return "".join(out).rstrip()


class LinesWriter:
    """docs/progress/<ID>_studio_lines.txt, rewritten per run, one flush per write."""

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.f = open(path, "w", encoding="ascii", newline="\n")
        self.count = 0
        self.spans: dict = {}                # display CALL n -> (first line, last line)

    def _put(self, s: str) -> None:
        self.f.write(s + "\n")
        self.count += 1

    def line(self, text) -> None:
        """Runner / tally text (trusted shapes): ASCII-folded, kept at column 0."""
        for ln in str(text).splitlines() or [""]:
            self._put(ascii_fold(ln))
        self.f.flush()

    def raw(self, text) -> None:
        """A Studio CALL result: ASCII-folded; a line shaped like a gate marker or
        verdict is indented (never forged)."""
        lines = str(text or "").splitlines()
        if not lines or not any(x.strip() for x in lines):
            lines = ["(empty result)"]
        for ln in lines:
            ln = ascii_fold(ln)
            self._put(("  | " + ln) if _FORGE_RE.match(ln) else ln)
        self.f.flush()

    def mark(self, n, start: int) -> None:
        first = self.spans.get(n, (start, 0))[0]
        self.spans[n] = (first, self.count)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.f.close()


def call_tool_name(c: dict) -> str:
    kind, vm = c.get("kind"), c.get("vm")
    if kind == "bridge":
        how = "execute_luau (datamodel Edit)" if vm == "edit" else "execute_luau target=server"
        return f"bridge {how} tests/{c.get('file') or '?'}"
    if kind == "skip":
        return "SKIP (offstudio)"
    if kind == "manual":
        return "MANUAL"
    if vm == "edit":
        return "execute_luau (datamodel Edit)"
    tool = str(c.get("tool") or "").split()
    return tool[-1] if tool else str(kind)


def split_ids(v) -> list:
    if isinstance(v, (list, tuple)):
        v = ",".join(str(x) for x in v)
    return [x for x in re.split(r"[,\s]+", str(v or "")) if x]


def files_arg(v) -> list:
    """`--files a,b`, or `--files @PATH`: a file with one path per line, for a list that is too
    long for a command line (v0.181.368)."""
    v = str(v or "").strip()
    if v.startswith("@"):
        with open(v[1:], encoding="utf-8") as fh:
            return [ln.rstrip("\n") for ln in fh if ln.strip()]
    return [f.strip() for f in v.split(",") if f.strip()]


def is_manual(e: dict) -> bool:
    try:
        return int(e.get("players") or 1) > 1
    except (TypeError, ValueError):
        return False


def select_gate(index: dict, regression: str, suites=()) -> dict:
    """Port of tools/gate.ps1 Get-GateSelection (+ -Suites): the rows a gate run covers,
    in order (the -Regression selection as gate.ps1 numbers it, then any of the sprint's
    own -Suites it does not hold).
    none | full (D3: a row with expectPass = nil stays OUT) | subset:<name> (a bare
    subset name is accepted too) | a comma/space list of ids. Problems are FAIL:
    lines, never ids. `manual` = rows with players > 1."""
    entries = [e for e in index.get("entries") or [] if isinstance(e, dict) and e.get("id")]
    subsets = index.get("subsets") or {}
    by = {e["id"]: e for e in entries}
    problems, picked = [], []
    reg = str(regression or "none").strip()
    if reg in ("", "none"):
        pass
    elif reg == "full":
        picked = [e for e in entries if "expectPass" not in e or e["expectPass"] is not None]
    else:
        m = re.fullmatch(r"subset:(.+)", reg)
        name = m.group(1) if m else (reg if reg in subsets and reg not in by else None)
        if name is not None:
            ids = subsets.get(name)
            if not isinstance(ids, list):
                problems.append(f"FAIL: GATE selection - unknown subset '{name}' in "
                                f"tests/RegressionIndex.lua")
            else:
                for i in ids:
                    if i in by:
                        picked.append(by[i])
                    else:
                        problems.append(f"FAIL: GATE selection - subset '{name}' names '{i}', "
                                        f"which has no index row")
        else:
            for i in split_ids(reg):
                if i in by:
                    picked.append(by[i])
                else:
                    problems.append(f"FAIL: GATE selection - '{i}' has no index row (every gate "
                                    f"run must be indexed)")
    own = []
    for s in split_ids(suites):
        if s in by:
            own.append(by[s])
        else:
            problems.append(f"FAIL: GATE index suites - -Suites {s} has no index row")
    for e in picked:
        if "expectPass" not in e:
            problems.append(f"FAIL: GATE index suites - row {e['id']} has no expectPass field")
        elif e["expectPass"] is None:
            problems.append(f"FAIL: GATE index suites - {e['id']} is selected but unpinned (a "
                            f"gate run gates on a pinned expectPass)")
    # the -Regression order first (so CALL numbers match gate.ps1's NEXT preview), then any
    # own suite the selection does not already hold
    rows, seen = [], set()
    for e in picked + own:
        if e["id"] not in seen:
            seen.add(e["id"])
            rows.append(e)
    if not rows and reg not in ("", "none"):
        problems.append("FAIL: GATE index suites - the -Regression selection resolved to no suites")
    return {"rows": rows, "suites": [e["id"] for e in own], "regression": [e["id"] for e in picked],
            "problems": problems, "manual": [e["id"] for e in rows if is_manual(e)],
            "pinned": sum(1 for e in entries if e.get("expectPass") is not None)}


def display_numbers(rows: list) -> tuple:
    """({(row id, step index): CALL n}, last CALL n): the numbering of the full
    selection (CALL 1-2 = boot), as gate.ps1's NEXT preview counts it."""
    out, n = {}, 2
    for e in rows:
        for si, _ in enumerate(e.get("steps") or [], 1):
            n += 1
            out[(e["id"], si)] = n
    return out, n


def _row_calls(disp: dict, sid: str) -> list:
    return sorted(n for (i, _), n in disp.items() if i == sid)


def _span(ns: list) -> str:
    if not ns:
        return "-"
    return f"{ns[0]}" if ns[0] == ns[-1] else f"{ns[0]}-{ns[-1]}"


def step_kind(step: str, e: dict) -> tuple:
    """(kind, vm) of one index step, as GateRunner.emitCall prints it."""
    vm = step_vm(str(step), e)
    if vm == "offstudio":
        return "skip", "host"
    if e.get("loader") == "bridge" or step == "main":
        return "bridge", vm
    if vm in ("server", "client", "edit"):
        return vm, vm
    return "manual", vm


def studio_lock_path(path: str = "") -> str:
    """`path` when given (the coordinator passes its project's own lock file, v0.181.304),
    else this runner's profile lock."""
    return path or os.path.join(lock_dir(), "studio.lock")


def studio_lock_read(path: str = "") -> Optional[str]:
    try:
        with open(studio_lock_path(path), encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"(unreadable: {e})"


def studio_lock_acquire(sprint: str, what: str) -> Optional[str]:
    """AU's shared studio.lock (tools/coord/lock.py format: one line "<owner> <ISO>
    <SPRINT> <what>"), taken atomically. None when taken, else the holder line."""
    p = studio_lock_path()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    what = " ".join(str(what or "").split())
    line = f"{STUDIO_LOCK_OWNER} {stamp} {sprint} {what}"
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return studio_lock_read() or "a lock that is being written"
    except OSError as e:
        return f"studio.lock cannot be created: {e}"
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(line + "\n")
    return None if studio_lock_read() == line else (studio_lock_read() or "a race")


def studio_lock_release(sprint: str, owner: str = STUDIO_LOCK_OWNER, path: str = "") -> bool:
    """Remove studio.lock only when it names `owner` and `sprint` (never anyone else's)."""
    line = studio_lock_read(path)
    parts = (line or "").split()
    if len(parts) > 2 and parts[0] == owner and parts[2] == sprint:
        with contextlib.suppress(OSError):
            os.remove(studio_lock_path(path))
            return True
    return False


def _state_mode(text: str) -> str:
    """get_studio_state text -> edit | play | unknown (studio_in_play). Since 2026-11-13
    studio_mode() reads the "Current Studio Mode" line itself; kept as a name."""
    return studio_mode(text)


def studio_in_play(timeout: float = 5.0) -> Optional[bool]:
    """Is a Studio on this workstation in Play? True, False (every open place answered
    Edit) or None (no Studio, no answer in `timeout` seconds, an unreadable state).
    2026-11-13 BOT-1 / TT-1: a bot match plays on after the session that started it ended;
    the coordinator asks this before it releases a studio.lock. Read-only: its own official
    server, `list_roblox_studios` once and `get_studio_state` per open place; nothing is
    started, stopped or run, and the console is not written. No retry; never raises; the
    caller waits `timeout` at most (a slow server shutdown finishes on the probe's thread)."""
    box: list = []

    def probe():
        c = None
        end = time.monotonic() + timeout
        try:
            c = M.connect("official", init_timeout=timeout)
            modes = []
            for s in M.OfficialStudio(c).list_studios(max(0.1, end - time.monotonic())):
                if not str(s.get("name") or "").strip():
                    continue                     # on its start page: no place, no playtest
                st = c.call_tool("get_studio_state", {"studio_id": str(s.get("id"))},
                                 timeout=max(0.1, end - time.monotonic()))
                modes.append("unknown" if st.get("is_error")
                             else _state_mode(st.get("text") or ""))
            box.append(True if "play" in modes
                       else False if modes and all(m == "edit" for m in modes) else None)
        except Exception:                                         # noqa: BLE001
            box.append(None)
        finally:
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()

    th = threading.Thread(target=probe, name="studio-in-play", daemon=True)
    th.start()
    th.join(timeout)
    return box[0] if box else None


def studio_preflight(place: str = "", timeout: float = 8.0) -> tuple:
    """("ok" | "no_studio" | "play" | "unknown", why): is a Studio with the TEST place (`place`:
    a substring of its name, "" = any open place) connected, and is it free of a running
    playtest? 2026-11-14 item 24: a gate that starts without one ended in seconds ("No Studio
    Peer connected", "Playtest already running"). Read-only like studio_in_play (the official
    server's list_roblox_studios and get_studio_state, nothing started or stopped); never
    raises; no answer in `timeout` s or an unreadable state is "unknown" (the caller starts
    the gate as before)."""
    box: list = []

    def probe():
        c = None
        end = time.monotonic() + timeout
        try:
            c = M.connect("official", init_timeout=timeout)
            studios = M.OfficialStudio(c).list_studios(max(0.1, end - time.monotonic()))
            named = [s for s in studios if str(s.get("name") or "").strip()]
            pick = [s for s in named if not place or place.lower() in str(s.get("name")).lower()]
            if not pick:
                names = ", ".join(str(s.get("name")) for s in named) or "none"
                box.append(("no_studio", f"no Studio with the TEST place"
                                         f"{' ' + repr(place) if place else ''} is connected "
                                         f"(open: {names})"))
                return
            modes = []
            for s in pick:
                st = c.call_tool("get_studio_state", {"studio_id": str(s.get("id"))},
                                 timeout=max(0.1, end - time.monotonic()))
                modes.append("unknown" if st.get("is_error") else studio_mode(st.get("text") or ""))
            if "play" in modes:
                box.append(("play", "a playtest is still running in Studio"))
            else:
                box.append(("ok", "") if all(m == "edit" for m in modes)
                           else ("unknown", "Studio state unreadable"))
        except Exception as e:                                    # noqa: BLE001
            box.append(("unknown", f"pre-flight probe failed: {e}"[:200]))
        finally:
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()

    th = threading.Thread(target=probe, name="studio-preflight", daemon=True)
    th.start()
    th.join(timeout)
    return box[0] if box else ("unknown", "pre-flight probe timed out")


# Paths the host half never reads: plans, summaries, evidence logs and captures. A commit
# that changes only these between the host half's stamp and HEAD cannot change its result.
# 2026-11-09: two operator plan commits (plans: ...) moved HEAD under VR-MAP2's gate twice;
# each time the Studio half was refused "stamped <old>, HEAD is <new>" and a Lead case opened.
DOCS_ONLY_PREFIXES = ("docs/progress/", "docs/evidence/")


def docs_only_since(repo: str, stamped: str, head: str) -> bool:
    """True when `stamped` is an ancestor of `head` and every file changed between them
    is under DOCS_ONLY_PREFIXES."""
    if not stamped or not head:
        return False
    try:
        anc = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", stamped, head],
                             capture_output=True, text=True, timeout=30, **_NO_WINDOW)
        if anc.returncode != 0:
            return False
        diff = subprocess.run(["git", "-C", repo, "diff", "--name-only", stamped, head],
                              capture_output=True, text=True, timeout=30, **_NO_WINDOW)
        if diff.returncode != 0:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    paths = [x.strip() for x in diff.stdout.splitlines() if x.strip()]
    return bool(paths) and all(x.startswith(DOCS_ONLY_PREFIXES) for x in paths)


# what tools/gate.ps1 writes a verdict for in every run ("no code" with tier C as well)
HOST_STEPS = ("HEAD", "clean tree", "index suites", "crlf", "hash expect", "lune",
              "lune negative control", "NEXT")
HOST_UNFINISHED = "the host half did not finish"


def calls_preconditions(repo: str, sprint: str, head: str) -> tuple:
    """(problem | None, expect map): the host half passed at THIS HEAD
    (<ID>_gate_verdicts.json: headSha == HEAD, every step of it there and true) and its file
    map (<ID>_gate_expect.json) exists. The file is written after each step, so one that was
    stopped half way holds only true ones (v0.181.370)."""
    vrel = f"docs/progress/{sprint}_gate_verdicts.json"
    erel = f"docs/progress/{sprint}_gate_expect.json"
    try:
        with open(os.path.join(repo, *vrel.split("/")), encoding="utf-8-sig") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return f"{vrel} missing or unreadable: run the host half (tools/gate.ps1 without " \
               f"-Finish) at HEAD first", {}
    if not isinstance(v, dict):
        return f"{vrel} is not a JSON object", {}
    stamped = str(v.get("headSha") or "")
    if stamped != head and not docs_only_since(repo, stamped, head):
        return (f"{vrel} is stamped {(stamped or '(none)')[:12]}, HEAD is {head[:12]}: "
                f"the host half must pass at the current HEAD"), {}
    bad = sorted(k for k, x in v.items() if k not in ("headSha", "sprint", "tier") and x is not True)
    if bad:
        return f"the host half did not pass at {head[:12]}: " + ", ".join(bad), {}
    want = HOST_STEPS + (("no code",) if str(v.get("tier") or "").upper() == "C" else ())
    missing = [k for k in want if k not in v]
    if missing:
        return (f"{HOST_UNFINISHED} at {head[:12]}: no result for " + ", ".join(missing)
                + " (run tools/gate.ps1 again)"), {}
    try:
        with open(os.path.join(repo, *erel.split("/")), encoding="utf-8-sig") as f:
            files = (json.load(f) or {}).get("files") or {}
    except (OSError, ValueError, AttributeError):
        files = {}
    if not isinstance(files, dict) or not files:
        return f"{erel} (the gate's file map) is missing or empty", {}
    return None, files


def _calls_refuse(g: "Gate", out, why: str) -> int:
    g.status("done", "")
    out(f"CALLS {g.sprint} NOT READY: {why}")
    return 2


def _studio_is_playing(g: "Gate") -> bool:
    try:
        st = g.official.call("get_studio_state", {}, timeout=min(g.call_timeout, 60))
    except M.McpError:
        return False
    return not st.get("is_error") and studio_mode(st.get("text") or "") == "play"


def _boot_only(g: "Gate") -> None:
    """Every row is carried or manual: one fresh playtest with the boot gate only, so
    the lines still prove the build boots at HEAD (-Finish needs both boot PASS lines)."""
    boot = [{"n": 1, "vm": "server", "kind": "server", "payload": BOOT_SERVER,
             "tool": "robloxstudio-mcp eval_server_runtime"},
            {"n": 2, "vm": "client", "kind": "client", "payload": BOOT_CLIENT,
             "tool": "robloxstudio-mcp eval_client_runtime"}]
    sink: list = []
    if not g.start_playtest(cid="regression.playtest.boot-only", sink=sink):
        g.checks.extend(sink)
        g.emit("FAIL: GATE boot - no playtest for the boot gate: "
               + one_line((sink[-1] if sink else {}).get("detail") or "?"))
        return
    g.checks.extend(sink)
    g.boot_tried = True
    results = []
    try:
        for b in boot:
            text, err = g.vm(b["kind"], b["payload"], f"CALL {b['n']} boot [boot-only]")
            ok, why = boot_ok(text, err)
            g.emit_call(b, b["payload"], flatten_value(text) if ok else
                        f"FAIL: GATE boot CALL {b['n']} - {why}", not ok, " (boot gate only)")
            if not ok:
                g.add(check("regression.boot", "UNKNOWN" if err else "FAIL", f"CALL {b['n']}: {why}"))
                return
            results.append(flatten_value(text))
        g.add(check("regression.boot", "PASS", "boot gate PASS (boot-only playtest)"))
        if getattr(g, "lines", None) is not None and not getattr(g, "boot_text", ""):
            g.boot_text = "\n".join(results)              # the ledger's boot evidence
    finally:
        g.stop_playtest()


def _calls_lane(g: "Gate", exec_rows: list, disp: dict, total: int, rows: list,
                carry: dict, run_deadline: float, budget_min: float) -> dict:
    """The CALL plan for exactly `exec_rows` (Studio gets the explicit ordered id list),
    then every suite group. Returns the context for the tally."""
    sel = ",".join(e["id"] for e in exec_rows)
    try:
        g.edit(SET_DESKTOP_DEVICE, f"regression viewport {DESKTOP_DEVICE}")
    except GateTooling:
        raise
    except Exception as e:                                    # noqa: BLE001
        g.raw("regression viewport", "", f"could not set {DESKTOP_DEVICE}: {e}")
    plan = g.plan(sel)
    if plan["error"]:
        raise GateTooling(f"GateRunner.run for the {len(exec_rows)} selected rows failed: "
                          f"{one_line(plan['error'], 300)} (Studio's RegressionIndex differs from HEAD?)")
    calls = {c["n"]: c for c in plan["calls"]}
    boot = [calls[n] for n in (1, 2) if n in calls and BOOT_RE.search(calls[n]["payload"])
            and calls[n]["kind"] in ("server", "client")]
    if len(boot) != 2:
        raise GateTooling("CALL 1-2 of Studio's plan are not the boot gate")
    mapping = map_calls(plan, g.index or {}, sel)
    if mapping is None:
        raise GateTooling("Studio's CALL plan does not match tests/RegressionIndex.lua at HEAD "
                          "(count, numbering or VMs differ): Studio is not at HEAD")
    g.disp = {1: 1, 2: 2}
    for n, (e, si) in mapping.items():
        g.disp[n] = disp[(e["id"], si)]
    parts = []
    for e in rows:
        ns = _row_calls(disp, e["id"])
        tag = " MANUAL" if is_manual(e) else (" CARRIED" if e["id"] in carry else "")
        parts.append(f"{e['id']} {_span(ns)}{tag}")
    g.emit(f"R1 plan: GateRunner.run(\"{sel if len(sel) <= 120 else sel[:117] + '...'}\") -> "
           f"{total} CALLs (boot 1-2, " + ", ".join(parts) + ")")
    entries = select_entries(g.index or {}, sel) or []
    groups = g.suite_groups(mapping, calls, entries)
    entry_of = {n: e.get("id") for n, (e, _) in mapping.items()}
    results = g._run_groups(groups, boot, entry_of, True, run_deadline=run_deadline,
                            run_budget_min=budget_min)
    g._declared_lines(mapping, results)
    return {"sel": sel, "results": results, "entry_of": entry_of, "mapping": mapping,
            "studio_calls": len(plan["calls"])}


def _multiplayer_lanes(g: "Gate", mrows: list, disp: dict, total: int, rows: list, carry: dict,
                       run_deadline: float, budget_min: float) -> dict:
    """Run the players > 1 rows: one lane per player count, each through _calls_lane with
    g.players set (so every group starts a multiplayer_playtest), tallied on its own and
    merged into g.regression. Results / entry_of are keyed past MP_KEY_OFFSET so they never
    collide with the solo lane's Studio CALL numbers."""
    out: dict = {"results": {}, "entry_of": {}, "ran": []}
    by_n: dict = collections.defaultdict(list)
    for e in mrows:
        by_n[max(2, int(e.get("players") or 2))].append(e)
    for k, (n, es) in enumerate(sorted(by_n.items()), 1):
        g.emit(f"MULTIPLAYER lane: {', '.join(e['id'] for e in es)} in a {n}-player playtest "
               f"(multiplayer_playtest numPlayers={n}; server and client-1 reached unscoped)")
        g.players = n
        try:
            ctx = _calls_lane(g, es, disp, total, rows, carry, run_deadline, budget_min)
        finally:
            if g._playing:
                g.stop_playtest()
            g.players = 1
        prev = dict(g.regression or {})
        t = g.tally(ctx["sel"], ctx["results"])
        _record_tally(g, ctx["sel"], t)
        g.regression["suites"] = {**(prev.get("suites") or {}), **g.regression["suites"]}
        g.regression["tally"] = "\n".join(x for x in (prev.get("tally"), t.get("raw")) if x)
        if prev.get("selection"):
            g.regression["selection"] = prev["selection"] + "," + ctx["sel"]
        g.emit(f"R3 tally (multiplayer, {n} players): GateRunner.tally(<{ctx['sel']}>, the raw "
               f"CALL results of this lane)")
        if t["verdict"] == "UNKNOWN":
            g.emit(f"FAIL: GATE tally (multiplayer) - no verdict: {one_line(t.get('raw'), 300)}")
        else:
            g.lines.line(t.get("raw") or "")
        off = MP_KEY_OFFSET * k
        out["results"].update({off + c: v for c, v in (ctx.get("results") or {}).items()})
        out["entry_of"].update({off + c: v for c, v in (ctx.get("entry_of") or {}).items()})
        out["ran"] += [e["id"] for e in es]
        out.setdefault("tally", []).append(t.get("raw") or "")
    return out


def run_calls(a, out=print, official=None, community=None, run_cmd=default_run_cmd) -> int:
    """`calls`: refuse unless the host half passed at HEAD; take the runner lock and
    AU's studio.lock; run; release both."""
    sprint = a.sprint
    if getattr(a, "dry_run", False):
        return calls_dry_run(a, out=out, run_cmd=run_cmd)
    run_id = getattr(a, "run_id", None) or os.environ.get("FOUNDRY_GATE_RUN_ID") or ""
    busy = acquire_lock(a.repo, sprint, "calls")
    if busy:
        out(f"CALLS {sprint} BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        held = studio_lock_acquire(sprint, f"studio_gate calls run {run_id or '-'}")
        if held:
            out(f"CALLS {sprint} BUSY: studio.lock is held: {held}")
            return 2
        try:
            return _run_calls(a, sprint, run_id, out, official, community, run_cmd)
        finally:
            studio_lock_release(sprint)
    finally:
        release_lock(a.repo)


SYNC_POLL_S = 15.0


def _own_suite_carry(g: "Gate", a, sprint: str, head: str, rows: list, sel: dict) -> dict:
    """The sprint's own suites that passed at an earlier run on HEAD's history with no
    src/ or tests/ file (and no harness file) changed since: carried, not re-run, under
    rerun=failed. 2026-11-04 POL-1: seven audit suites always re-ran in full, together
    longer than the 30-min run budget, so the last one was cut every run and the gate
    could never go green. Any code or test change since still re-runs every own suite."""
    if a.rerun != "failed":
        return {}
    own = [e["id"] for e in rows if e["id"] in sel["suites"] and not is_manual(e)]
    if not own:
        return {}
    got = g.carry_plan(",".join(own), plan_rel(sprint),
                       suffixes=Gate.CALLS_STORE_SUFFIXES).get("suite_from") or {}
    memo: dict = {}
    out = {}
    for sid, v in got.items():
        changed = g._changed_since(v, head, memo)
        if changed is not None and not any(f.startswith(("src/", "tests/")) for f in changed):
            out[sid] = v
    return out


def _run_calls(a, sprint, run_id, out, official, community, run_cmd) -> int:
    g = Gate(a.repo, sprint, "calls", place=a.place, official=official, community=community,
             run_cmd=run_cmd, call_timeout=a.timeout, out=out, run_id=run_id,
             sync=sync_mode(a))
    g.status("starting", "")
    rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
    head = (head or "").strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        return _calls_refuse(g, out, "git rev-parse HEAD failed: " + head[:200])
    g.head = head
    problem, expect = calls_preconditions(g.repo, sprint, head)
    if problem:
        return _calls_refuse(g, out, problem)
    g.index = load_index(g.repo, head)
    sel = select_gate(g.index, a.regression, a.suites)
    sel["problems"] += declared_problems(g.repo, head, g.index, sel["rows"])
    if sel["problems"]:
        return _calls_refuse(g, out, "; ".join(sel["problems"])[:800])
    rows = sel["rows"]
    if not rows:
        return _calls_refuse(g, out, "nothing selected (-Suites and -Regression are both empty)")
    disp, total = display_numbers(rows)
    manual = [e for e in rows if is_manual(e)]
    carry: dict = {}
    if a.rerun != "all":
        cands = [e["id"] for e in rows if e["id"] not in sel["suites"] and not is_manual(e)]
        if cands:
            # only regression rows carry: the sprint's own -Suites always run
            carry = g.carry_plan(",".join(cands), plan_rel(sprint),
                                 suffixes=Gate.CALLS_STORE_SUFFIXES).get("suite_from") or {}
    carry.update(_own_suite_carry(g, a, sprint, head, rows, sel))
    pre_existing: dict = {}
    if a.rerun != "all":
        rest = [e["id"] for e in rows if e["id"] not in sel["suites"] and not is_manual(e)
                and e["id"] not in carry]
        if rest:
            try:
                pre_existing = g.preexisting_plan(rest, plan_rel(sprint))
            except Exception as ex:                            # noqa: BLE001
                g.raw("pre-existing rows", "", f"skipped: {type(ex).__name__}: {ex}")
    exec_rows = [e for e in rows if not is_manual(e) and e["id"] not in carry
                 and e["id"] not in pre_existing]
    ctx_pre = pre_existing
    budget = float(a.budget_min or (RUN_BUDGET_FULL_MIN if str(a.regression).strip() == "full"
                                    else RUN_BUDGET_MIN))
    g.group_budget_s = max(0.05, float(a.group_min or GROUP_BUDGET_MIN)) * 60
    g.mcp_fail_limit = 2
    lines_rel = LINES_REL.format(sprint=sprint)
    start = time.monotonic()
    ctx: dict = {}
    error = None
    tooling = ""
    try:
        # both MCP servers up and bound to one Studio BEFORE the lines file is rewritten
        # (Studio closed = an ERROR that leaves the last lines file untouched)
        g.status("preflight", "")
        g.preflight()
        g.console_base = g.console_lines()
        g.lines = LinesWriter(os.path.join(g.repo, *lines_rel.split("/")))
        g.emit(f"{sprint} scripted Studio run at HEAD {head} (studio_gate calls, run_id "
               f"{run_id or '-'}; executor studio_gate; ASCII-only; provenance "
               f".plan/tmp/gate/{sprint}/{head[:12]}.calls.json)")
        g.emit(f"SELECTION suites=[{','.join(sel['suites'])}] regression={a.regression} "
               f"tier={a.tier} rerun={a.rerun}: {len(rows)} row(s), {total - 2} step CALL(s); "
               f"run {len(exec_rows)}, carried {len(carry)}, manual {len(manual)}, "
               f"pre-existing {len(pre_existing)}")
        for e in manual:
            g.emit(f"NOTE MANUAL {e['id']} (players={e.get('players')}) CALL "
                   f"{_span(_row_calls(disp, e['id']))}: {MANUAL_WHY}")
        if _studio_is_playing(g):
            g.emit("NOTE Studio was in a playtest at the start: stopped it first")
            g._playing = True
            g.stop_playtest()
        if g.sync == "mcp_push":
            # v0.181.299 (Rojo optional): HEAD goes into Studio here, before PRE-PLAY verify;
            # a failure is a tooling stop (GateTooling), never a pass
            push_studio(g, g.sync, under_test=sorted(
                set(expect or {}) | g.uses([e["id"] for e in exec_rows])),
                        emit=lambda s: g.emit("NOTE " + s))
        elif g.sync == "manual":
            g.emit("NOTE studio_sync = manual: Studio holds what the implementer copied; "
                   "PRE-PLAY verify below proves it equals HEAD")
            check_place_instances(g)                                 # v0.181.330 (R3)
        g.status("verify", "pre-play")
        running = {str(e.get("file") or "") for e in exec_rows} - {""}

        def verify_pre() -> dict:
            """The files under test, then every other script of the game: the first row that
            is not PASS (its answers replace the last try's)."""
            g.checks[:] = [c for c in g.checks if not str(c["id"]).startswith("calls.verify")]
            g.live_verify(expect, cid="calls.verify_pre", running=running)
            row = g.checks[-1]
            if row["result"] in ("PASS", "SKIP"):
                every = g.verify_all("calls.verify_all")
                g.last_verify_text += "\n" + (g.last_verify_all or every["detail"])
                row = every if every["result"] != "PASS" else row
            return row
        pre = verify_pre()
        if pre["result"] not in ("PASS", "SKIP") and \
                "not available in play mode" in str(pre.get("detail") or "").lower():
            # 2026-10-30 AS-P7: the session left a playtest running that get_studio_state did
            # not report; verify could not read the Edit DM and the sprint was BLOCKED as
            # "stale sync". Stop it and verify once more.
            g.emit("NOTE PRE-PLAY verify hit Play mode (a leftover playtest): stopped it and "
                   "verified again")
            g._playing = True
            g.stop_playtest()
            time.sleep(3)
            pre = verify_pre()
        # 2026-11-04 POL-3: the auto-heal reopened the TEST place and the gate verified 30 s
        # later, while Rojo's first sync of the big place was still running: "stale sync",
        # so the next auto-heal restarted Rojo (dropping that sync) and the reopen rate limit
        # left Studio unsynced. A failed verify is re-run until it passes or the wait is spent.
        # only Rojo syncs on its own after a reopen; a push or a hand copy is done already
        waited, wait_s = 0.0, (float(getattr(a, "sync_wait_s", 0) or 0)
                               if g.sync == "rojo" else 0.0)
        while pre["result"] not in ("PASS", "SKIP") and waited < wait_s:
            step = min(SYNC_POLL_S, wait_s - waited)
            time.sleep(step)
            waited += step
            pre = verify_pre()
        if waited:
            g.emit(f"NOTE PRE-PLAY verify re-run for {int(waited)} s while Studio synced: "
                   f"{pre['result']}")
        ctx["verify_pre"] = g.last_verify_text
        g.emit(f"PRE-PLAY VERIFY (GateRunner.verifyLive, Edit DM, fresh GateRunner clone, map "
               f"docs/progress/{sprint}_gate_expect.json): {pre['result']}")
        g.lines.raw(g.last_verify_text)
        if pre["result"] not in ("PASS", "SKIP"):
            tooling = "verify"
            g.emit(f"FAIL: GATE verify PRE-PLAY - {one_line(pre['detail'], 400)}")
            raise stale_studio(g, pre, "no CALL ran")
        if exec_rows:
            ctx.update(_calls_lane(g, exec_rows, disp, total, rows, carry,
                                   start + budget * 60, budget))
            if not g.boot_tried:
                # 2026-11-05 VR-AS21/22: every fresh row ran in the Edit DM, so no group
                # started a playtest and the boot gate never ran; -Finish needs both boot PASS
                # lines. Boot once in a playtest of its own, as the all-carried path does.
                g.emit("NOTE no suite group started a playtest (Edit-only rows): boot CALLs 1-2 "
                       "run in a boot-only playtest")
                _boot_only(g)
        else:
            g.emit(f"R1 plan: nothing to run in Studio (every row carried or manual) -> {total} "
                   f"CALLs (boot 1-2 only)")
            _boot_only(g)
        g.status("verify", "post-play")
        g.live_verify(expect, cid="calls.verify_post", running=running)
        post = g.checks[-1]
        ctx["verify_post"] = g.last_verify_text
        g.emit(f"POST-PLAY VERIFY (GateRunner.verifyLive, identical map to PRE-PLAY): "
               f"{post['result']}")
        g.lines.raw(g.last_verify_text)
        if post["result"] not in ("PASS", "SKIP"):
            g.emit(f"FAIL: GATE verify POST-PLAY - {one_line(post['detail'], 400)}")
        # v0.181.376: shown, never the verdict: a game's own steps may log errors on purpose
        g.console_check(required=False)
        g.emit(f"NOTE console after the run: {g.checks[-1]['result']} {one_line(g.checks[-1]['detail'], 300)}")
        if exec_rows:
            g.status("tally", "")
            t = g.tally(ctx["sel"], ctx["results"])
            _record_tally(g, ctx["sel"], t)
            ctx["tally"] = t.get("raw") or ""
            g.emit(f"R3 tally: GateRunner.tally(<the {len(exec_rows)} rows run>, "
                   f"{{[1..{ctx.get('studio_calls')}] = the raw CALL results}}) - scored in "
                   f"Studio (Edit DM, fresh GateRunner clone); its CALL keys are Studio's plan "
                   f"numbers for the rows run")
            if t["verdict"] == "UNKNOWN":
                g.emit(f"FAIL: GATE tally - no verdict: {one_line(t.get('raw'), 300)}")
            else:
                g.lines.line(t.get("raw") or "")
        if manual and RUN_MULTIPLAYER:
            g.status("multiplayer", f"{len(manual)} row(s)")
            mp = _multiplayer_lanes(g, manual, disp, total, rows, carry,
                                    start + budget * 60, budget)
            ctx["results"] = {**(ctx.get("results") or {}), **mp["results"]}
            ctx["entry_of"] = {**(ctx.get("entry_of") or {}), **mp["entry_of"]}
            g.mp_ran = set(mp["ran"])
            # 2026-10-31 MV2-11: the evidence block only carried the solo lane's tally, so
            # S17's SUITE line (multiplayer lane) never became a suite:S17 record and the
            # submission kept refusing "no fresh verified record"
            ctx["tally"] = "\n".join(x for x in [ctx.get("tally") or "", *mp.get("tally", [])]
                                     if x)
        manual = [e for e in manual if e["id"] not in g.mp_ran]
        for sid, src in carry.items():
            tag = str(src.get("head") or "")[:12] + (" (baseline)" if src.get("mode") == "baseline"
                                                     else "")
            c = next(c for c in src.get("checks") or []
                     if isinstance(c, dict) and c.get("id") == f"regression.{sid}")
            for k, n in enumerate(_row_calls(disp, sid), 1):
                g.emit(f"CALL {n} CARRIED from {tag} PASS ({sid} step {k})")
            m = _SUITE_RE.search(str(c.get("detail") or ""))
            e = next(x for x in rows if x["id"] == sid)
            g.emit(f"SUITE {sid} pass={m.group(1) if m else '?'} fail={m.group(2) if m else '?'} "
                   f"expect={e.get('expectPass')} designedFails={int(e.get('designedFails') or 0)} "
                   f"VERDICT PASS - CARRIED from {tag} (no file it covers changed)")
            g.emit(f"PASS: GATE suite {sid} - CARRIED from {tag}")
            g.add(dict(c, detail=f"CARRIED from {tag} (no file it covers changed): "
                                 + str(c.get("detail") or "")))
        for sid, src in pre_existing.items():
            why = (f"PRE-EXISTING: red at {src['head'][:12]} ({src['sprint']} run "
                   f"{src['run_id'] or '-'}) and nothing that maps to it changed since; not "
                   f"run, not this sprint's failure ({one_line(src['fail'], 200)})")
            for k, n in enumerate(_row_calls(disp, sid), 1):
                g.emit(f"CALL {n} PRE-EXISTING ({sid} step {k})")
            g.emit(f"SKIP: GATE suite {sid} - {why}")
            g.add(check(f"regression.{sid}", "SKIP", why, required=False))
        for e in manual:
            for k, n in enumerate(_row_calls(disp, e["id"]), 1):
                step = (e.get("steps") or ["?"])[k - 1]
                g.emit(f"CALL {n} [vm={step_vm(str(step), e)}] MANUAL (players={e.get('players')}) "
                       f":: {e['id']} - {MANUAL_WHY}")
            g.emit(f"SKIP: GATE suite {e['id']} - MANUAL: {MANUAL_WHY}")
            g.add(check(f"regression.{e['id']}", "SKIP", f"MANUAL: {MANUAL_WHY}", required=False))
        rc2, now = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
        now = (now or "").strip()
        if now != head and docs_only_since(g.repo, head, now):
            # 2026-11-09 VR-MAP2: an operator `plans:` commit (docs/progress only) landed while
            # the gate ran; it cannot change what the lines describe (v0.181.99 for the start)
            g.emit(f"NOTE: HEAD moved during the run by docs-only commits: {head[:12]} -> "
                   f"{now[:12]} (docs/progress, docs/evidence); the lines describe {head[:12]}")
        elif now != head:
            g.emit(f"FAIL: GATE HEAD moved during the run: {head[:12]} -> {now[:12] or '?'}")
            raise GateTooling(f"HEAD moved during the run ({head[:12]} -> {now[:12] or '?'}): the "
                              f"lines describe no single commit")
        g.add(check("calls.head", "PASS", f"HEAD {head[:12]} unchanged through the run" if now == head
                    else f"HEAD {head[:12]} -> {now[:12]} by docs-only commits during the run"))
        covered = {f"regression.{s}" for s in (g.regression or {}).get("suites") or {}} | {
            "regression.verdict"}
        bad = [c for c in g.checks if c.get("required") and c.get("result") != "PASS"
               and c.get("id") not in covered and not str(c.get("id", "")).startswith("calls.verify")]
        if bad:
            g.emit("RUNNER CHECKS (required, not PASS):")
            for c in bad:
                g.emit(f"FAIL: GATE {c['id']} - {c['result']}: {one_line(c.get('detail'), 300)}")
    except GateTooling as e:
        error = f"tooling: {e}"
    except Exception as e:                                   # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    finally:
        with contextlib.suppress(Exception):
            if g._playing:
                g.stop_playtest()
        # 2026-11-02: a phone-portrait capture left Studio's simulator in Portrait and the
        # owner's Studio showed the 1920x1080 device rotated; every run ends on landscape
        with contextlib.suppress(Exception):
            g.edit(SET_DESKTOP_DEVICE, f"leave Studio on {DESKTOP_DEVICE} landscape")
        g.close()
    ctx["pre_existing"] = ctx_pre
    try:
        v = finish_calls(g, a, error, tooling, ctx, rows, disp, carry, manual, sel, lines_rel,
                         time.monotonic() - start)
    finally:
        if g.lines is not None:
            g.lines.close()
    for ln in v.get("summary") or []:
        out(ln)
    if error:
        out(f"ERROR: {error}")
    if run_id:
        out(GR.line(run_id, v))                # before Foundry's own last lines (see run())
    out(f"VERDICT {rel(g.repo, g.verdict_path)}")
    out(f"CALLS {sprint} {v['result']} (the gate verdict is gate.ps1 -Finish's)")
    return 2 if v["result"] == "ERROR" else (0 if v["result"] == "PASS" else 1)


def finish_calls(g: "Gate", a, error, tooling, ctx, rows, disp, carry, manual, sel, lines_rel,
                 elapsed) -> dict:
    """<head12>.calls.json (per-row verdicts + raw results, the carry store),
    latest/calls.json, calls_summary.txt (failures only), the raw log, status done."""
    head = g.head or "0" * 40
    result = "ERROR" if error else overall(g.checks)
    tally = (g.regression or {}).get("suites") or {}
    results = ctx.get("results") or {}
    entry_of = ctx.get("entry_of") or {}
    unknown_calls = {int(m.group(1)) for c in g.checks if c.get("result") == "UNKNOWN"
                     for m in [re.fullmatch(r"regression\.call(\d+)", str(c.get("id")))] if m}
    raw_by_row: dict = collections.defaultdict(list)
    for n, txt in sorted(results.items()):
        sid = entry_of.get(n)
        if sid:
            raw_by_row[sid].append(str(txt))
    spans = g.lines.spans if g.lines is not None else {}
    out_rows, failures = {}, []
    for e in rows:
        sid = e["id"]
        ns = _row_calls(disp, sid)
        sp = [spans[n] for n in ns if n in spans]
        span = [min(x[0] for x in sp), max(x[1] for x in sp)] if sp else None
        chk = next((c for c in reversed(g.checks) if c.get("id") == f"regression.{sid}"), None)
        if is_manual(e) and sid not in g.mp_ran:
            verdict, fresh = "MANUAL", False
        elif sid in (ctx.get("pre_existing") or {}):
            verdict, fresh = "PRE_EXISTING", False
        elif sid in carry:
            verdict, fresh = "PASS", False
        elif sid in tally:
            verdict, fresh = str(tally[sid]), True
            if verdict == "FAIL" and unknown_calls & set(ns):
                verdict = "UNKNOWN"
        else:
            verdict, fresh = "UNKNOWN", False
        fl = [ln.strip() for t in raw_by_row.get(sid, []) for ln in t.splitlines()
              if ln.strip().startswith("FAIL:")][:5]
        row = {"verdict": verdict, "fresh": fresh, "calls": ns, "lines": span,
               "detail": (chk or {}).get("detail") or "", "fail_lines": fl,
               "players": e.get("players"), "carried_from": str((carry.get(sid) or {}).get("head")
                                                                or "")[:40] or None}
        out_rows[sid] = row
        if verdict in ("FAIL", "UNKNOWN"):
            failures.append({"row": sid, **row})
    counts = {"rows": len(rows), "fresh": sum(1 for r in out_rows.values() if r["fresh"]),
              "carried": len(carry), "passed": sum(1 for r in out_rows.values() if r["verdict"] == "PASS"),
              "failed": sum(1 for r in out_rows.values() if r["verdict"] == "FAIL"),
              "unknown": sum(1 for r in out_rows.values() if r["verdict"] == "UNKNOWN"),
              "manual": len(manual)}
    if ctx.get("pre_existing"):
        counts["pre_existing"] = len(ctx["pre_existing"])
    lines_path = os.path.join(g.repo, *lines_rel.split("/"))
    try:
        g.lines.f.flush()
        with open(lines_path, "rb") as f:
            lines_sha = hashlib.sha256(f.read()).hexdigest()
    except (OSError, AttributeError):
        lines_sha = ""
    summary = [f"GATE {g.sprint} scripted Studio half {result} at {head[:12]} (run "
               f"{g.run_id or '-'}): fresh={counts['fresh']} carried={counts['carried']} "
               f"failed={counts['failed']} unknown={counts['unknown']} manual={counts['manual']}"]
    if error:
        summary.append(f"ERROR {error}")
    for f_ in failures:
        where = (f"; {lines_rel} lines {f_['lines'][0]}-{f_['lines'][1]}" if f_["lines"] else "")
        summary.append(f"{f_['verdict']} {f_['row']} (CALL {_span(f_['calls'])}{where}): "
                       f"{one_line(f_['detail'], 300)}")
        for ln in f_["fail_lines"]:
            summary.append(f"    {one_line(ln, 300)}")
    row_checks = {f"regression.{e['id']}" for e in rows} | {"regression.verdict"}
    for c in g.checks:
        cid = str(c.get("id") or "")
        if c.get("required") and c.get("result") != "PASS" and cid not in row_checks \
                and not re.fullmatch(r"regression\.call\d+", cid):
            summary.append(f"CHECK {cid} {c.get('result')}: {one_line(c.get('detail'), 300)}")
    for e in manual:
        summary.append(f"MANUAL {e['id']} (CALL {_span(_row_calls(disp, e['id']))}): {MANUAL_WHY}")
    v = {"schema": 1, "sprint": g.sprint, "head": head, "mode": "calls", "run_id": g.run_id,
         "started": g.started, "finished": time.time(), "elapsed_s": round(elapsed, 1),
         "result": result, "error": error, "tooling": tooling or ("error" if error else ""),
         "selection": {"suites": sel["suites"], "regression": a.regression, "tier": a.tier,
                       "rerun": a.rerun, "rows": [e["id"] for e in rows]},
         "counts": counts, "rows": out_rows, "failures": failures,
         "manual": [{"row": e["id"], "players": e.get("players"),
                     "calls": _row_calls(disp, e["id"]), "why": MANUAL_WHY} for e in manual],
         "checks": g.checks, "regression": g.regression,
         "lines_file": lines_rel, "lines_sha256": lines_sha,
         "evidence": {"verify_pre": ctx.get("verify_pre") or "", "boot": g.boot_text or "",
                      "verify_post": ctx.get("verify_post") or "", "tally": ctx.get("tally") or ""},
         "raw_results": {**{str(g._dn(n)): str(t)[:20000] for n, t in sorted(results.items())},
                         **({"captures": "\n".join(g.capture_log)} if g.capture_log else {})},
         "summary": summary, "summary_line": f"CALLS {g.sprint} {result}"}
    if g.head:
        with contextlib.suppress(Exception):
            tree = g._tree(g.head)
            if tree:
                v["tree"] = tree
    path = os.path.join(g.gate_dir, verdict_name(head, "calls"))
    g.verdict_path = path
    g.raw_path = os.path.join(g.gate_dir, f"{head[:12]}.calls.raw.log")
    with open(g.raw_path, "a", encoding="utf-8") as f:
        f.write("".join(g._raw))
    write_json(path, v)
    write_json(os.path.join(g.gate_dir, "latest", "calls.json"), v)
    with open(os.path.join(g.gate_dir, "calls_summary.txt"), "w", encoding="utf-8",
              newline="\n") as f:
        f.write("\n".join(summary) + "\n")
    g.status("done", "")
    return v


def calls_dry_run(a, out=print, run_cmd=default_run_cmd) -> int:
    """What a `calls` run would do, without Studio, locks or writes: rows, CALL counts,
    DYNARG tokens, bridges, manual rows, suite groups and the carry plan."""
    sprint, repo = a.sprint, a.repo
    rc, head = run_cmd(["git", "rev-parse", "HEAD"], repo, 30)
    head = (head or "").strip() if rc == 0 else ""
    index = load_index(repo, head or "HEAD")
    entries = index.get("entries") or []
    sel = select_gate(index, a.regression, a.suites)
    rows = sel["rows"]
    sel["problems"] += declared_problems(repo, head or "HEAD", index, rows)
    disp, total = display_numbers(rows)
    out(f"DRY-RUN {sprint} head={head[:12] or '?'} regression={a.regression} "
        f"suites=[{','.join(sel['suites'])}] rerun={a.rerun} tier={a.tier} (no Studio, no locks, "
        f"nothing written)")
    for p in sel["problems"]:
        out(p)
    out(f"ROWS {len(rows)} (index rows={len(entries)}, pinned={sel['pinned']}); STEP CALLs "
        f"{total - 2} (+ boot CALL 1-2 = {total} CALL numbers, gate.ps1 NEXT numbering)")
    manual = [e for e in rows if is_manual(e)]
    out(f"MANUAL {len(manual)}" + (": " + ", ".join(
        f"{e['id']} (players={e.get('players')}, CALL {_span(_row_calls(disp, e['id']))})"
        for e in manual) + f" - {MANUAL_WHY}; never run, never a red gate" if manual else ""))
    carry: dict = {}
    if a.rerun != "all" and head:
        g = Gate(repo, sprint, "calls", run_cmd=run_cmd, create_dir=False)
        g.head, g.index = head, index
        cands = [e["id"] for e in rows if e["id"] not in sel["suites"] and not is_manual(e)]
        if cands:
            carry = g.carry_plan(",".join(cands), plan_rel(sprint),
                                 suffixes=Gate.CALLS_STORE_SUFFIXES).get("suite_from") or {}
    out(f"CARRY {len(carry)} row(s)" + (": " + ", ".join(
        f"{sid} from {str(v.get('head') or '')[:12]}" for sid, v in sorted(carry.items()))
        if carry else " (no earlier PASS on HEAD's history that still covers a row)"
        if a.rerun != "all" else " (--rerun all)"))
    exec_rows = [e for e in rows if not is_manual(e) and e["id"] not in carry]
    exec_steps = sum(len(e.get("steps") or []) for e in exec_rows)
    out(f"RUN {len(exec_rows)} row(s) / {exec_steps} step CALL(s) in Studio (+ boot CALL 1-2 per "
        f"playtest)")
    dyn = []
    for e in rows:
        for si, step in enumerate(e.get("steps") or [], 1):
            toks = list(dict.fromkeys(TOKEN_RE.findall(str(step))))
            if toks:
                dyn.append((disp[(e["id"], si)], e["id"], si, toks))
    out(f"DYNARG {len(dyn)} CALL(s)" + (": " + "; ".join(
        f"CALL {n} {sid} step {si} <{'>, <'.join(t)}>" for n, sid, si, t in dyn) if dyn else ""))
    lt = sum(1 for e in rows for s in e.get("steps") or [] if "<" in str(s) and s != "main")
    out(f"  (gate.ps1's NEXT preview marks {lt} step(s) DYNARG: any '<' in a step, comparison "
        f"operators included; GateRunner marks only <token> placeholders)")
    bridges = [e for e in rows if e.get("loader") == "bridge" or (e.get("steps") or []) == ["main"]]
    byvm = collections.Counter(str(e.get("vm")) for e in bridges)
    client_br = [e["id"] for e in bridges if e.get("vm") == "client"]
    out(f"BRIDGES {len(bridges)} row(s) (gate.ps1 rule: loader=bridge or steps={{main}}): "
        + ", ".join(f"{k}={v}" for k, v in sorted(byvm.items()))
        + (f"; client-VM bridges are not runner-executable (UNKNOWN): {', '.join(client_br)}"
           if client_br else ""))
    out("  " + ", ".join(e["id"] for e in bridges))
    off = [e["id"] for e in rows if e.get("vm") == "offstudio"]
    out(f"OFFSTUDIO {len(off)} row(s) recorded as SKIP (never PASS)" + (": " + ", ".join(off) if off else ""))
    # suite groups exactly as the runner would form them (a fresh playtest per group)
    mapping, calls, n = {}, {}, 2
    for e in exec_rows:
        for si, step in enumerate(e.get("steps") or [], 1):
            n += 1
            kind, vm = step_kind(str(step), e)
            mapping[n] = (e, si)
            calls[n] = {"n": n, "kind": kind, "vm": vm}
    groups = Gate.suite_groups(None, mapping, calls, exec_rows) if exec_rows else []
    plays = sum(1 for gr in groups if any(Gate._needs_play(c) for c in gr["calls"]))
    out(f"GROUPS {len(groups)} suite group(s), {plays} fresh playtest(s) (bridge suites alone; "
        f"S46 / runLast last; rerunAfter repeats included)")
    budget = float(a.budget_min or (RUN_BUDGET_FULL_MIN if str(a.regression).strip() == "full"
                                    else RUN_BUDGET_MIN))
    out(f"BUDGETS per CALL {float(a.timeout):g} s, per suite group {float(a.group_min):g} min, "
        f"whole run {budget:g} min")
    ok = not sel["problems"]
    out(f"DRY-RUN {sprint} {'OK' if ok else 'PROBLEMS'}")
    return 0 if ok else 2


# ---- bots mode (2026-11-13, BOT_MATCH_REVIEW proposal 1) ------------------------------
# A block of bot matches as a script. BOT-1 / TT-1 / ECO-1: a session sat through every
# 37-49 minute match, and a match whose session ended lost Studio to the next gate. For each
# run: a fresh play session, the game's run recipe in the server VM (AU docs/progress/
# BOT-1_PLAN.md "Run recipe": PlaytestBots on, AFK off, MatchService:Init(), RunMatch),
# Status() every BOT_POLL_S (each poll rewrites status.json, so the coordinator's
# stale-status watchdog sees progress for the whole match), Report() saved to
# docs/progress/PT_REPORTS/<stamp>_<label>.md, AFK and the flag restored, the session
# stopped. The runner lock and studio.lock (owner studio_gate) are held for the whole
# block. A failed or timed-out run does not end the block; MCP servers that are gone do.
BOTS_FILE = "bots_result.json"
BOTS_LINES_REL = "docs/progress/{sprint}_bot_matches.txt"
BOTS_REPORT_DIR = "docs/progress/PT_REPORTS"
BOT_HARNESS = "src/server/Dev/Playtest/BotRunner.lua"      # always in the source check
BOT_RUN_MIN = 75.0               # one run's wall budget (a Full match is 37-49 min)
BOT_POLL_S = 45.0                # a Studio call over ~120 s is dropped: never wait inside one
BOT_POLL_FAILS = 3               # Status() polls in a row without an answer: the session is gone
BOT_MAX_RUNS = 24
BOT_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]{1,48}")
BOT_BAD = ("FAILED", "TIMEOUT", "NOT_RUN")
# what a run may name: BotRunner.RunMatch's options (difficulty / hardcore / noClient are
# BOT-3's and pass through untouched), plus the runner's own label and init
BOT_RUN_KEYS = {"label": str, "persona": str, "squad": list, "players": int, "length": str,
                "seed": int, "speedup": (int, float), "stopAtWave": int,
                "maxSimSeconds": (int, float), "scalingPlayers": int, "difficulty": str,
                "hardcore": bool, "noClient": bool, "init": bool}
BOT_LOW = {"players": 1, "stopAtWave": 1, "speedup": 1, "scalingPlayers": 1, "seed": 0}
BOT_LUAU = ('local SSS = game:GetService("ServerScriptService")\n'
            'local Dev = require(game:GetService("ReplicatedStorage").Shared.Config.Dev)\n'
            'local Afk = require(SSS.Server.Services.AfkService)\n'
            'local BR = require(SSS.Server.Dev.Playtest.BotRunner)\n')
BOT_INIT = 'require(SSS.Server.Services.MatchService):Init()\n'
BOT_START = (BOT_LUAU + 'Dev.PlaytestBots = true\nAfk:SetEnabledForTest(false)\n__INIT__'
             'local r = BR.RunMatch(__OPTS__)\n'
             'return ("BOTRUN ok=%s runId=%s stamp=%s players=%s reason=%s"):format('
             'tostring(r.ok), tostring(r.runId), tostring(r.stamp), tostring(r.players), '
             'tostring(r.reason))')
BOT_STATUS = (BOT_LUAU + 'local st = BR.Status()\n'
              'return ("BOTSTAT finished=%s wave=%s sim=%s :: %s"):format(tostring(st.finished), '
              'tostring(st.wave), tostring(st.simTime), tostring(st.line))')
BOT_STOP = BOT_LUAU + 'return "BOTSTOP " .. tostring(BR.Stop("runner budget"))'
BOT_REPORT = BOT_LUAU + 'return BR.Report() or "BOTREPORT none"'
BOT_RESTORE = (BOT_LUAU + 'pcall(function() Afk:SetEnabledForTest(nil) end)\n'
               'Dev.PlaytestBots = false\nreturn "BOTRESTORE ok"')
BOTRUN_RE = re.compile(r"BOTRUN ok=(\w+) runId=(\S+) stamp=(\S+) players=(\S+) reason=(.*)")
BOTSTAT_RE = re.compile(r"BOTSTAT finished=(\w+) wave=(\S+) sim=(\S+) :: (.*)")


def bot_runs(raw) -> tuple:
    """A BOT_MATCHES `runs` list -> (normalized runs, None) or ([], why). An unknown key or
    a wrong type is refused, never dropped: a typo would play a different match."""
    if not isinstance(raw, list) or not raw:
        return [], "runs must be a non-empty list of objects"
    if len(raw) > BOT_MAX_RUNS:
        return [], f"at most {BOT_MAX_RUNS} runs in one block ({len(raw)} given)"
    out, seen = [], set()
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            return [], f"run {i} is not an object"
        unknown = sorted(set(r) - set(BOT_RUN_KEYS))
        if unknown:
            return [], f"run {i}: unknown keys {unknown} (known: {', '.join(BOT_RUN_KEYS)})"
        for k, v in r.items():
            want = BOT_RUN_KEYS[k]
            if (isinstance(v, bool) and want is not bool) or not isinstance(v, want) \
                    or (isinstance(v, float) and not -1e12 < v < 1e12):
                return [], f"run {i}: {k} has the wrong type or value ({v!r})"
        names = [r[k] for k in ("persona", "length", "difficulty") if k in r] \
            + list(r.get("squad") or [])
        if any(not isinstance(x, str) or not BOT_NAME_RE.fullmatch(x) for x in names):
            return [], f"run {i}: persona, squad, length and difficulty are plain names"
        if not r.get("persona") and not r.get("squad"):
            return [], f"run {i}: give a persona or a squad"
        if not r.get("length"):
            return [], (f"run {i}: give length (\"Skirmish\" or \"Full\"): a fresh profile's "
                        f"first match is a Skirmish otherwise")
        if any(k in r and r[k] < low for k, low in BOT_LOW.items()) \
                or r.get("players", 1) > 16 or r.get("maxSimSeconds", 1) <= 0:
            return [], (f"run {i}: a number is out of range (players 1-16; stopAtWave, speedup, "
                        f"scalingPlayers from 1; seed from 0; maxSimSeconds above 0)")
        label = r.get("label") or (f"{r.get('persona') or 'Squad'}x"
                                   f"{r.get('players') or len(r.get('squad') or []) or 1}"
                                   + (f"_s{r['seed']}" if "seed" in r else ""))
        if not BOT_NAME_RE.fullmatch(label) or label in seen:
            return [], f"run {i}: label {label!r} must be a plain name, one per run"
        seen.add(label)
        out.append({"label": label, **{k: v for k, v in r.items() if k != "label"}})
    return out, None


def _bot_line(r: dict) -> str:
    """One run's result line (the lines file, the log, the coordinator's prompt)."""
    def num(k):
        return "-" if r.get(k) is None else f"{r[k]:g}"
    tail = [f"report={r['report']}"] if r.get("report") else []
    if r.get("reason"):
        tail.append("reason=" + ascii_fold(one_line(r["reason"], 240)))
    return (f"BOTRUN {r['label']} {r['result']} waves={num('waves')} match_s={num('match_s')} "
            f"wall_min={num('wall_min')} " + " ".join(tail)).rstrip()


def _bot_match(g: "Gate", spec: dict, tag: str, run_s: float, poll_s: float, res: dict) -> None:
    """Recipe steps 2-5 inside a running play session; fills `res`."""
    label = spec["label"]
    opts = {k: v for k, v in spec.items() if k not in ("label", "init")}
    code = fill(BOT_START, init=BOT_INIT if spec.get("init", True) else "", opts=luau_value(opts))
    text, err = g.vm("server", code, f"bots {label} RunMatch")
    m = None if err else BOTRUN_RE.search(text or "")
    if m is None or m.group(1) != "true":
        res["reason"] = "RunMatch did not start: " + one_line(m.group(5) if m else text, 200)
        return
    res["run_id"], stamp = m.group(2), re.sub(r"[^0-9A-Za-z\-]", "", m.group(3))
    end, bad, timed_out = time.monotonic() + run_s, 0, False
    while True:
        time.sleep(poll_s)
        text, err = g.vm("server", BOT_STATUS, f"bots {label} Status", 60)
        m = None if err else BOTSTAT_RE.search(text or "")
        if m is None:
            bad += 1
            g.status("match", f"{tag}: no Status() answer ({bad} of {BOT_POLL_FAILS})")
            if bad >= BOT_POLL_FAILS:
                res["reason"] = "the play session stopped answering: " + one_line(text, 160)
                return
            continue
        bad, line = 0, one_line(m.group(4), 200)
        g.status("match", f"{tag}: {line}")             # the watchdog's sign of life
        if m.group(1) == "true":
            break
        if time.monotonic() >= end:
            timed_out = True
            res["reason"] = f"not finished after {run_s / 60:g} min, stopped ({line})"
            g.vm("server", BOT_STOP, f"bots {label} Stop", 60)
            break
    text, err = g.vm("server", BOT_REPORT, f"bots {label} Report")
    text = (text or "")[max(0, (text or "").find("# PT report")):]
    if err or not text.strip() or "BOTREPORT none" in text:
        res["reason"] = (res["reason"] + "; " if res["reason"] else "") + \
            "no Report(): " + one_line(text, 160)
        res["result"] = "TIMEOUT" if timed_out else "FAILED"
        return
    name = f"{stamp or time.strftime('%Y%m%d-%H%M%S')}_{label}.md"
    res["report"] = f"{BOTS_REPORT_DIR}/{name}"
    # the second copy is for a slot: only the gate folder and <ID>_* files are copied back
    for p in (os.path.join(g.repo, *res["report"].split("/")),
              os.path.join(g.gate_dir, "bot_reports", name)):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text.rstrip("\n") + "\n")
    won = re.search(r"Result:\W*(\w+)", text)
    res["result"] = "TIMEOUT" if timed_out else (won.group(1) if won else "DONE")
    for key, pat, conv in (("waves", r"Waves reached:\W*(\d+)", int),
                           ("match_s", r"Match length:\W*([\d.]+) s", float)):
        got = re.search(pat, text)
        res[key] = conv(got.group(1)) if got else None


def _bot_run(g: "Gate", spec: dict, tag: str, run_s: float, poll_s: float) -> dict:
    """One run in its own play session. A failed run is a result, never an exception (the
    block goes on); GateTooling (the MCP servers are gone) is the caller's."""
    t0 = time.monotonic()
    res = {"label": spec["label"], "result": "FAILED", "reason": "", "report": "", "waves": None,
           "match_s": None, "run_id": ""}
    sink: list = []
    g.status("playtest", f"{tag}: starting a play session")
    if not g.start_playtest(sink=sink):
        res["reason"] = "no play session: " + one_line((sink or [{}])[-1].get("detail"), 200)
    else:
        try:
            _bot_match(g, spec, tag, run_s, poll_s, res)
        finally:
            with contextlib.suppress(GateTooling):      # recipe step 6, then the session
                g.vm("server", BOT_RESTORE, f"bots {spec['label']} restore", 30)
            g.stop_playtest()
    res["wall_min"] = round((time.monotonic() - t0) / 60, 1)
    return res


def run_bots(a, out=print, official=None, community=None, run_cmd=default_run_cmd) -> int:
    """`bots`: read the runs, take the runner lock and AU's studio.lock once for the whole
    block, run it, release both."""
    sprint = a.sprint
    run_id = getattr(a, "run_id", None) or os.environ.get("FOUNDRY_GATE_RUN_ID") or ""
    try:
        if a.runs:
            raw = json.loads(base64.urlsafe_b64decode(a.runs.encode("ascii")))
        else:
            with open(a.runs_file, encoding="utf-8-sig") as f:
                raw = json.load(f)
    except (OSError, ValueError, TypeError) as e:
        out(f"BOTS {sprint} NOT READY: the runs cannot be read ({e})")
        return 2
    runs, why = bot_runs(raw.get("runs") if isinstance(raw, dict) else raw)
    if why:
        out(f"BOTS {sprint} NOT READY: {why}")
        return 2
    busy = acquire_lock(a.repo, sprint, "bots")
    if busy:
        out(f"BOTS {sprint} BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        held = studio_lock_acquire(sprint, f"studio_gate bots run {run_id or '-'}")
        if held:
            out(f"BOTS {sprint} BUSY: studio.lock is held: {held}")
            return 2
        try:
            return _run_bots(a, sprint, run_id, runs, out, official, community, run_cmd)
        finally:
            studio_lock_release(sprint)
    finally:
        release_lock(a.repo)


def _run_bots(a, sprint, run_id, runs, out, official, community, run_cmd) -> int:
    g = Gate(a.repo, sprint, "bots", place=a.place, official=official, community=community,
             run_cmd=run_cmd, call_timeout=a.timeout, out=out, run_id=run_id,
             sync=sync_mode(a))
    g.status("starting", "")
    g.mcp_fail_limit = 2
    run_s = max(0.001, float(a.run_min or BOT_RUN_MIN)) * 60
    block_s = float(a.block_min or 0) * 60 or len(runs) * (run_s + 600)
    lines_path = os.path.join(g.repo, *BOTS_LINES_REL.format(sprint=sprint).split("/"))
    done, error = [], None

    def emit(text: str) -> None:
        out(text)
        os.makedirs(os.path.dirname(lines_path), exist_ok=True)
        with open(lines_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(text + "\n")

    try:
        rc, head = run_cmd(["git", "rev-parse", "HEAD"], g.repo, 30)
        g.head = (head or "").strip()
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", g.head):
            g.head = None
            raise GateTooling("git rev-parse HEAD failed: " + (head or "")[:200])
        g.status("preflight", "")
        g.preflight()
        st = g.official.call("get_studio_state", {}, timeout=min(g.call_timeout, 60))
        if not st.get("is_error") and _state_mode(st.get("text") or "") == "play":
            # never stopped here: with studio.lock held by this runner it is no match the
            # coordinator knows of, but it may be the operator's
            raise GateTooling("Studio is in Play (a match in flight or a play session left "
                              "running): the block did not start and nothing was stopped")
        # recipe step 1: the live sources are HEAD's (a stale Rojo sync plays old code);
        # v0.181.299: in mcp_push mode they are pushed first
        push_studio(g, g.sync)
        g.status("verify", "pre-play")
        g.live_verify(g._hash_maps(list(dict.fromkeys([BOT_HARNESS] + split_ids(a.files)))),
                      cid="bots.verify_pre")
        pre = g.checks[-1]
        if pre["result"] == "FAIL":             # the same words as for every other script below
            raise stale_studio(g, pre, "no match ran")
        if pre["result"] != "PASS":
            raise GateTooling(f"Studio's sources are not verified at HEAD {g.head[:12]} "
                              f"({pre['result']}: {one_line(pre.get('detail'), 300)})")
        every = g.verify_all("bots.verify_all")
        if every["result"] != "PASS":
            raise stale_studio(g, every, "no match ran")
        emit(f"BOT MATCHES {sprint} at HEAD {g.head} (studio_gate bots, run_id {run_id or '-'}; "
             f"{len(runs)} run(s), {run_s / 60:g} min each at most; source check "
             f"{one_line(pre.get('detail'), 120)})")
        start = time.monotonic()                 # the block budget is the runs' own time
        for k, spec in enumerate(runs, 1):
            left = block_s - (time.monotonic() - start)
            if left <= 0:
                r = {"label": spec["label"], "result": "NOT_RUN",
                     "reason": f"the block budget ({block_s / 60:g} min) was spent"}
            else:
                r = _bot_run(g, spec, f"{k}/{len(runs)} {spec['label']}", min(run_s, left),
                             float(a.poll_s))
            done.append(r)
            emit(_bot_line(r))
    except GateTooling as e:
        error = f"tooling: {e}"
    except M.McpError as e:
        error = f"tooling: McpError: {e}"
    except Exception as e:                                        # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    ok = [r for r in done if r["result"] not in BOT_BAD]
    result = "ERROR" if error else ("PASS" if len(ok) == len(runs) else "FAIL")
    with contextlib.suppress(OSError):
        emit(f"BOT MATCHES {sprint} {result}: {len(ok)} of {len(runs)} run(s) finished"
             + (f" - {ascii_fold(one_line(error, 400))}" if error else ""))
    v = {"schema": 1, "sprint": sprint, "head": g.head or "", "mode": "bots", "run_id": run_id,
         "started": g.started, "finished": time.time(), "result": result, "error": error,
         "runs": done, "requested": [s["label"] for s in runs],
         "lines_file": BOTS_LINES_REL.format(sprint=sprint)}
    write_json(os.path.join(g.gate_dir, BOTS_FILE), v)
    with open(os.path.join(g.gate_dir, f"{(g.head or '0' * 12)[:12]}.bots.raw.log"), "a",
              encoding="utf-8") as f:
        f.write("".join(g._raw))
    g.status("done", "")
    g.close()
    if run_id:
        out(GR.line(run_id, v))                # before Foundry's own last line (see run())
    out(f"BOTS {sprint} {result}")
    return {"PASS": 0, "FAIL": 1}.get(result, 2)


# ---- background + status ---------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    if _plat.is_windows():
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259                 # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _lock_path(repo: str) -> str:
    return os.path.join(os.path.abspath(repo), ".plan", "tmp", "gate", LOCK_NAME)


def lock_holder(repo: str) -> Optional[str]:
    """Who holds the runner lock (a live pid other than ours), or None."""
    p = _lock_path(repo)
    cur = _read(p)
    if cur is None:
        try:                              # just created by another runner, not written yet
            if time.time() - os.path.getmtime(p) < 5:
                return "a runner that is starting"
        except OSError:
            pass
        return None
    pid = int(cur.get("pid") or 0) if isinstance(cur, dict) else 0
    if pid and pid != os.getpid() and _pid_alive(pid):
        return f"pid {pid}, {cur.get('mode')} --sprint {cur.get('sprint')}"
    return None


def acquire_lock(repo: str, sprint: str, mode: str) -> Optional[str]:
    """One runner drives Studio at a time (H4): None when taken, else the holder."""
    p = _lock_path(repo)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    for _ in range(3):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = lock_holder(repo)
            if holder:
                return holder
            with contextlib.suppress(OSError):
                os.remove(p)                   # stale (dead pid)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "sprint": sprint, "mode": mode, "started": time.time()}, f)
        return None
    return lock_holder(repo) or "the runner lock could not be taken"


def release_lock(repo: str) -> None:
    p = _lock_path(repo)
    cur = _read(p)
    if isinstance(cur, dict) and cur.get("pid") == os.getpid():
        with contextlib.suppress(OSError):
            os.remove(p)


def status_cmd(repo: str, sprint: str) -> str:
    return (f"py -m {MODULE} --repo {os.path.abspath(repo)} status --sprint {sprint} --wait {WAIT_DEFAULT_MINUTES:g}")


def start_background(argv: list, repo: str, sprint: str, out=print) -> int:
    child, skip = [], False
    for x in argv:                                  # absolute --repo first (child cwd differs)
        if skip:
            skip = False
        elif x == "--repo":
            skip = True
        elif x != "--background" and not x.startswith("--repo="):
            child.append(x)
    child = ["--repo", os.path.abspath(repo)] + child
    busy = lock_holder(repo)
    if busy:                     # never clear the status.json of a runner that is working
        out(f"GATE {sprint} BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    gate_dir = os.path.join(os.path.abspath(repo), ".plan", "tmp", "gate", sprint)
    os.makedirs(gate_dir, exist_ok=True)
    with contextlib.suppress(OSError):
        os.remove(os.path.join(gate_dir, "status.json"))
    log = open(os.path.join(gate_dir, "run.log"), "a", encoding="utf-8")
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"          # stdout is a file: never cp1252 (M9)
    kw = {}
    if _plat.is_windows():
        kw["creationflags"] = 0x00000008 | 0x00000200 | CREATE_NO_WINDOW  # DETACHED | NEW_GROUP
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen([sys.executable, "-m", MODULE] + child, cwd=pkg_root, env=env,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kw)
    log.close()
    sp = os.path.join(gate_dir, "status.json")
    if not os.path.exists(sp):                      # the child may already own it (fast runs)
        write_json(sp, {"sprint": sprint, "pid": p.pid, "started": time.time(), "phase": "starting",
                        "progress": "", "updated": time.time(), "mode": "background"})
    out(f"GATE {sprint} STARTED pid={p.pid} (background; log .plan/tmp/gate/{sprint}/run.log)")
    out(f"NEXT: {status_cmd(repo, sprint)}")
    return 0


def _read(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def run_status(repo: str, sprint: str, wait: Optional[float], out=print, poll: Optional[float] = None) -> int:
    gate_dir = os.path.join(os.path.abspath(repo), ".plan", "tmp", "gate", sprint)
    poll = poll if poll is not None else float(os.environ.get("FOUNDRY_GATE_POLL_SECONDS") or 5.0)
    wait_s = max(0.0, min(float(wait or 0.0), WAIT_MAX_MINUTES)) * 60.0
    end = time.monotonic() + wait_s
    last = None
    while True:
        st = _read(os.path.join(gate_dir, "status.json"))
        mode = (st or {}).get("mode")
        latest = (_read(os.path.join(gate_dir, "latest", f"{mode}.json")) if mode else None) \
            or _read(os.path.join(gate_dir, "latest.json"))
        done = st is None or st.get("phase") == "done"
        if done and latest:
            for c in latest.get("checks") or []:
                if c.get("result") != "PASS":
                    out(f"{c['result']}: {c['id']} — {c.get('detail', '')}")
            out(f"RESULT {latest.get('result')} head={(latest.get('head') or '')[:12]} mode={latest.get('mode')}")
            out(latest.get("summary_line") or summary_line(sprint, latest.get("result")))
            return 0 if latest.get("result") == "PASS" else (2 if latest.get("result") == "ERROR" else 1)
        if st is None:
            out(f"GATE {sprint} NONE (no status.json or latest.json under .plan/tmp/gate/{sprint})")
            return 2
        cur = (st.get("phase"), st.get("progress"))
        if cur != last:
            out(f"PHASE {cur[0]} {cur[1] or ''}".rstrip())
            last = cur
        if not _pid_alive(int(st.get("pid") or 0)):
            # the runner wrote 'done' just before exiting? re-read once
            st2 = _read(os.path.join(gate_dir, "status.json"))
            if st2 and st2.get("phase") == "done":
                continue
            out(f"GATE {sprint} ERROR runner pid {st.get('pid')} is not running (phase {cur[0]})")
            return 2
        if time.monotonic() >= end:
            out(f"GATE {sprint} RUNNING phase={cur[0]} progress={cur[1] or '-'} — re-run: {status_cmd(repo, sprint)}")
            return 2
        time.sleep(min(poll, max(0.05, end - time.monotonic())))


def run_push(a, out=print, official=None, community=None, run_cmd=default_run_cmd) -> int:
    """`push` (v0.181.299): sync_head by hand, under the runner lock and studio.lock (never
    beside a gate). Exit 0 pushed (or nothing to push), 2 not done (the reason printed)."""
    busy = acquire_lock(a.repo, "push", "push")
    if busy:
        out(f"PUSH BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        clean = bool(getattr(a, "adopt_clean", False))
        if clean and a.dry_run:
            out("PUSH NOT DONE: --adopt-clean deletes; it cannot be a dry run")
            return 2
        held = None if a.dry_run else studio_lock_acquire("push", "studio_gate push")
        if held:
            out(f"PUSH BUSY: studio.lock is held: {held}")
            return 2
        g = None
        try:
            # built inside the try: whatever fails, studio.lock is released below
            g = Gate(a.repo, "push", "push", place=a.place, official=official,
                     community=community, run_cmd=run_cmd, call_timeout=a.timeout, out=out,
                     sync="mcp_push", create_dir=False)
            g.official.resolve()
            if a.dry_run:                       # nothing is written: said first, not a stop
                try:
                    g.check_place()
                except GateTooling as e:
                    out(f"NOTE a real push would stop here: {one_line(str(e), 600)}")
                    g._place_bad = ""           # the dry run's scan only reads
            res = sync_head(g, dry_run=a.dry_run, adopt_clean=clean)
        except (GateTooling, M.McpError) as e:
            out(f"PUSH NOT DONE: {e}")
            return 2
        finally:
            if g is not None:
                g.close()
            if not a.dry_run:
                studio_lock_release("push")
        out(sync_summary(res))
        for x in res["not_pushed"][:40]:
            out(f"NOT PUSHED {x['path']}: {x['why']}")
        for k in res["kept"][:40]:
            out(f"KEPT {k}: Foundry made it, its file is gone at HEAD, but it still holds children")
        for k in res["cleaned"][:200]:
            out(f"CLEANED {k}: an untagged script HEAD does not map (deleted by --adopt-clean)")
        for k in res["clean_kept"][:200]:
            out(f"NOT CLEANED {k}: it holds children or is not a script; remove it by hand")
        for k in res["untracked"][:200]:
            if res.get("imported"):
                out(f"IN THE PLACE ONLY {k}: not in git; Foundry leaves it alone")
            else:
                out(f"UNTRACKED {k}: an untagged script HEAD does not map; it still runs in "
                    "Studio (push --adopt-clean deletes it)")
        for k in res.get("import_gone") or []:
            out(f"DELETED {k}: imported, unchanged since, and gone at HEAD")
        for k in res["conflicts"][:200]:
            out(f"WRONG CLASS {k}")
        for k in res.get("hand_edits") or []:
            out(f"HAND EDIT {k}: edited in Studio by hand, left alone (branch "
                f"{res.get('hand_edits_branch')}; the owner answers in the Inbox)")
        out("PUSH " + ("DRY RUN" if a.dry_run else "DONE"))
        return 0
    finally:
        release_lock(a.repo)


def run_place_check(a, out=print, official=None, community=None, run_cmd=default_run_cmd) -> int:
    """`place-check` (v0.181.336): the place-instances check alone, under the runner lock and
    studio.lock (never beside a gate). The coordinator runs it while a sprint waits for the
    owner to add instances in Studio, and runs the sprint again on OK. The last line says it:
    PLACE CHECK OK (exit 0), MISSING (1), BUSY or ERROR (2)."""
    busy = acquire_lock(a.repo, "place-check", "place-check")
    if busy:
        out(f"PLACE CHECK BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    try:
        held = studio_lock_acquire("place-check", "studio_gate place-check")
        if held:
            out(f"PLACE CHECK BUSY: studio.lock is held: {held}")
            return 2
        g = None
        try:
            g = Gate(a.repo, "place-check", "place-check", place=a.place, official=official,
                     community=community, run_cmd=run_cmd, call_timeout=min(a.timeout, 60.0),
                     out=out, sync=sync_mode(a), create_dir=False)
            g.official.resolve()
            g.check_place(both=True)            # both servers, as the gate it answers for
            try:
                want = check_place_instances(g)
            except GateTooling as e:
                if "the tests need are not in" in str(e):
                    out(f"PLACE CHECK MISSING: {one_line(str(e), 600)}")
                    return 1
                raise
        except (GateTooling, M.McpError) as e:
            out(f"PLACE CHECK ERROR: {one_line(str(e), 600)}")
            return 2
        finally:
            if g is not None:
                g.close()
            studio_lock_release("place-check")
        # check_place_instances: None = the game lists none, [] = Studio has every one
        out("PLACE CHECK OK" + (f": {PLACE_INSTANCES_FILE} lists nothing" if want is None
                                else ""))
        return 0
    finally:
        release_lock(a.repo)


def stop_playtest_cmd(repo: str, place: Optional[str], out=print, community=None) -> int:
    """Best-effort cleanup after a runner was killed mid-playtest (fast_lane._kill)."""
    busy = acquire_lock(repo, "stop-playtest", "stop-playtest")
    if busy:
        out(f"BUSY: another studio_gate runner is driving Studio ({busy})")
        return 2
    c = None
    try:
        c = community or M.connect("community")
        com = c if not isinstance(c, M.McpClient) else M.CommunityStudio(c, place=place)
        r = com.call_tool("solo_playtest", {"action": "stop"}, timeout=60)
        out(("STOP FAILED: " if r["is_error"] else "STOPPED: ") + one_line(r["text"]))
        return 1 if r["is_error"] else 0
    except M.McpError as e:
        out(f"STOP FAILED: {e}")
        return 2
    finally:
        if c is not None and community is None:
            with contextlib.suppress(Exception):
                c.close()
        release_lock(repo)


# ---- CLI -------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=f"py -m {MODULE}", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.getcwd())
    ap.add_argument("--place", default=None, help="Studio name substring (default: the single open Studio)")
    ap.add_argument("--timeout", type=float, default=120.0, help="seconds per MCP tool call")
    ap.add_argument("--run-id", dest="run_id", default=None,
                    help="caller's run nonce, written into the verdict (default env FOUNDRY_GATE_RUN_ID)")
    ap.add_argument("--sync", choices=list(SYNC_MODES), default=None,
                    help="how Studio gets HEAD ([roblox] studio_sync): rojo (default), "
                         "mcp_push (this runner pushes HEAD before each Studio step), manual "
                         "(the implementer copies it); default rojo (never read from the environment)")
    # v0.181.304 (Roblox kit): the game profile; game.toml in --repo first, these win
    ap.add_argument("--env-prefix", dest="env_prefix", default=None,
                    help="the game's env prefix (device names <PREFIX>_<W>x<H>, Luau caches)")
    ap.add_argument("--devices", default=None, help="device names, comma separated "
                                                    "(<ANY>_<W>x<H>)")
    ap.add_argument("--run-last", dest="run_last", default=None,
                    help="suite ids that always run last, comma separated")
    ap.add_argument("--evidence-folder", dest="evidence_folder", default=None,
                    help="capture folder, repo relative, with {task}")
    ap.add_argument("--lock-dir", dest="lock_dir", default=None,
                    help="the folder of the shared studio.lock")
    ap.add_argument("--place-ids", dest="place_ids", default=None,
                    help="the project's place ids (test_place=1,test_universe=2,"
                         "live_universe=3,never=4+5), added to game.toml [ids]: only the TEST "
                         "place is written to and played, LIVE never")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    s = sub.add_parser("push", help="studio_sync = mcp_push by hand: push the scripts committed "
                                    "at HEAD into Studio (only what differs)")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="compare only: how many mapped files differ; nothing is written")
    s.add_argument("--adopt-clean", dest="adopt_clean", action="store_true",
                   help="once, after leaving Rojo: also DELETE untagged scripts (no children) "
                        "under the mounted folders that HEAD no longer maps, or that have the "
                        "wrong class for HEAD; listed one per line")
    # v0.181.328 (plan 11 R2, D24): a game that lives only in Studio gets its scripts into git
    s = sub.add_parser("import", help="once, with the owner's place open in their Studio: read "
                                      "every script into files under src/studio/ on an "
                                      "import/<date> branch (nothing in Studio changes); the "
                                      "owner approves it in the Inbox")
    s.add_argument("--compare", action="store_true",
                   help="read Studio again and compare it with the waiting import (or HEAD); "
                        "nothing is written")
    s.add_argument("--skip-mapped", dest="skip_mapped", action="store_true",
                   help="import even though some scripts sit where the project map already "
                        "has its own folders (they stay in the place)")
    sub.add_parser("stop-playtest", help="stop a solo playtest a killed runner left running")
    sub.add_parser("place-check", help="v0.181.336: only the check that the place has the "
                                       "instances " + PLACE_INSTANCES_FILE + " lists at HEAD "
                                       "(no push, no test); PLACE CHECK OK / MISSING / BUSY / "
                                       "ERROR")
    s = sub.add_parser("stories")
    s.add_argument("--sprint", required=True)
    s.add_argument("--story", action="append")
    s.add_argument("--background", action="store_true")
    s = sub.add_parser("sprint")
    s.add_argument("--sprint", required=True)
    s.add_argument("--files", default="", help="files under test: a,b or @FILE (one per line)")
    s.add_argument("--selection", default=None)
    s.add_argument("--tier", choices=["A", "B", "C"], default="B")
    s.add_argument("--base", default="HEAD~1", help="base rev for the comment-only Remotes.lua check")
    s.add_argument("--background", action="store_true")
    s = sub.add_parser("baseline", help="regression at HEAD recorded as the sprint's baseline.json")
    s.add_argument("--sprint", required=True)
    s.add_argument("--selection", default=None)
    s.add_argument("--background", action="store_true")
    s = sub.add_parser("regression")
    s.add_argument("--selection", required=True)
    s.add_argument("--sprint", default=None)
    s.add_argument("--background", action="store_true")
    s = sub.add_parser("calls", help="the session gate's Studio half (gate.ps1 NEXT CALLs) as a "
                                     "script: lines file, -Finish-ready")
    s.add_argument("--sprint", required=True)
    s.add_argument("--suites", default="", help="the sprint's own suites (never carried)")
    s.add_argument("--regression", default="none",
                   help="none | full (pinned rows, D3) | subset:<name> | S45,S46")
    s.add_argument("--tier", choices=["A", "B", "C"], default="A")
    s.add_argument("--rerun", choices=["failed", "affected", "all"], default="failed",
                   help="failed/affected: a regression row passed earlier and untouched since "
                        "carries; all: nothing carries")
    s.add_argument("--budget-min", dest="budget_min", type=float, default=0.0,
                   help=f"whole-run budget (default {RUN_BUDGET_FULL_MIN:g} for full, "
                        f"{RUN_BUDGET_MIN:g} otherwise)")
    s.add_argument("--group-min", dest="group_min", type=float, default=GROUP_BUDGET_MIN,
                   help="per suite group budget (a hung group becomes UNKNOWN)")
    s.add_argument("--sync-wait-s", dest="sync_wait_s", type=float, default=0.0,
                   help="re-run a failed PRE-PLAY verify for up to N s before calling the sync "
                        "stale (a just-reopened place is still syncing)")
    s.add_argument("--background", action="store_true")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="list rows, CALLs, DYNARG, bridges, manual rows and the carry plan; "
                        "no Studio, no locks, nothing written")
    s = sub.add_parser("bots", help="a block of bot matches (BotRunner.RunMatch) as a script: "
                                    "a report and one result line per run")
    s.add_argument("--sprint", required=True)
    s.add_argument("--runs", default="", help="the runs as base64url JSON (the coordinator's form)")
    s.add_argument("--runs-file", dest="runs_file", default=None,
                   help="the runs as a JSON file: a list, or a BOT_MATCHES object with `runs`")
    s.add_argument("--files", default="", help="more files for the pre-play source check")
    s.add_argument("--run-min", dest="run_min", type=float, default=BOT_RUN_MIN,
                   help="wall budget of one run; past it the run is stopped and the block goes on")
    s.add_argument("--block-min", dest="block_min", type=float, default=0.0,
                   help="wall budget of the block (default: runs x (run budget + 10))")
    s.add_argument("--poll-s", dest="poll_s", type=float, default=BOT_POLL_S)
    s = sub.add_parser("walk", help="v0.181.373: a play session driven by one input per stdin line "
                                    "(the player walk; the coordinator runs it)")
    s.add_argument("--sprint", required=True)
    s.add_argument("--reset", default="", help="the game's Luau file that empties the test player's "
                                               "saved profile (read at HEAD, run in Edit)")
    s.add_argument("--max-min", dest="max_min", type=float, default=90.0)
    s = sub.add_parser("status")
    s.add_argument("--sprint", required=True)
    s.add_argument("--wait", type=float, nargs="?", const=WAIT_DEFAULT_MINUTES, default=None,
                   help=f"block up to MINUTES (default {WAIT_DEFAULT_MINUTES:g}, max {WAIT_MAX_MINUTES:g})")
    return ap


def main(argv=None, out=print, **inject) -> int:
    if out is print:      # the log is a file: each line is in it when printed (the GATE-RESULT
        def out(*a, **k):  # line must be there before the coordinator sees the process end)
            print(*a, **k, flush=True)
    argv = list(sys.argv[1:] if argv is None else argv)
    a = build_parser().parse_args(argv)
    for k in ("story", "files", "selection", "tier", "base"):
        if not hasattr(a, k):
            setattr(a, k, None if k != "tier" else "B")
    if getattr(a, "sprint", None):
        safe_id(a.sprint)
    # --repo must be the absolute game-repo root. A POSIX shell turns C:\Roblox\X into the
    # drive-relative "C:RobloxX", and the runner then wrote evidence under a stray relative
    # folder inside the repo (UI-D1, 2026-10-20). Refuse instead of guessing.
    repo_arg = str(a.repo or "")
    if not (os.path.isabs(repo_arg) and os.path.exists(os.path.join(repo_arg, ".git"))
            and os.path.isfile(os.path.join(repo_arg, "default.project.json"))):
        out(f"ERROR: --repo {repo_arg!r} is not the absolute game repo root (a folder with .git "
            "and default.project.json). Use forward slashes, e.g. --repo C:/Roblox/AnimalUprising")
        return 2
    a.repo = os.path.abspath(repo_arg)
    configure_from(a.repo, a)
    if a.cmd == "doctor":
        busy = acquire_lock(a.repo, "doctor", "doctor")
        if busy:
            out(f"BUSY: another studio_gate runner is driving Studio ({busy})")
            out("DOCTOR NOT READY")
            return 2
        try:
            return run_doctor(a.repo, a.place, out=out, timeout=min(a.timeout, 60.0),
                              official=inject.get("official"), community=inject.get("community"),
                              sync=sync_mode(a))
        finally:
            release_lock(a.repo)
    if a.cmd == "import":
        from . import studio_import
        return studio_import.run(a, out=out, official=inject.get("official"),
                                 community=inject.get("community"),
                                 run_cmd=inject.get("run_cmd") or default_run_cmd)
    if a.cmd == "push":
        return run_push(a, out=out, official=inject.get("official"),
                        community=inject.get("community"),
                        run_cmd=inject.get("run_cmd") or default_run_cmd)
    if a.cmd == "status":
        return run_status(a.repo, a.sprint, a.wait, out=out, poll=inject.get("poll"))
    if a.cmd == "stop-playtest":
        return stop_playtest_cmd(a.repo, a.place, out=out, community=inject.get("community"))
    if a.cmd == "place-check":
        return run_place_check(a, out=out, official=inject.get("official"),
                               community=inject.get("community"),
                               run_cmd=inject.get("run_cmd") or default_run_cmd)
    if a.cmd == "calls":
        if a.dry_run:
            return calls_dry_run(a, out=out, run_cmd=inject.get("run_cmd") or default_run_cmd)
        if a.background:
            return start_background(argv, a.repo, a.sprint, out=out)
        return run_calls(a, out=out, **inject)
    if a.cmd == "bots":
        return run_bots(a, out=out, **inject)
    if a.cmd == "walk":
        from . import studio_walk
        return studio_walk.run(sys.modules[__name__], a, out=out, **inject)
    if getattr(a, "background", False):
        sprint = a.sprint or f"regression-{re.sub(r'[^A-Za-z0-9]+', '_', a.selection or 'x')}"[:64]
        if not a.sprint:
            argv += ["--sprint", sprint] if a.cmd == "regression" else []
        return start_background(argv, a.repo, sprint, out=out)
    return run_gate(a, out=out, **inject)


def _interrupt(sig, frame):
    raise GateInterrupted(f"interrupted by signal {sig}")


def cli() -> int:
    for stream in (sys.stdout, sys.stderr):                  # M9: Studio text is not cp1252
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")
    import signal
    for name in ("SIGTERM", "SIGBREAK"):                     # unwind: stop playtest, close MCP
        if hasattr(signal, name):
            with contextlib.suppress(Exception):
                signal.signal(getattr(signal, name), _interrupt)
    return main()


if __name__ == "__main__":
    sys.exit(cli())
