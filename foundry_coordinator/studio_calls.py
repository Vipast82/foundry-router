"""Scripted Studio half of a sprint gate (2026-10-27, reports/STUDIO_GATE_SCRIPTED_PLAN.md).

Victor: "move the Studio half of the gate (the CALLs the LLM runs one by one) to the
scripted studio_gate runner, so the LLM only reads the results."

A task under [studio_calls] (off by default; `tasks`, else every task of `tiers`) no
longer runs tools/gate.ps1's Studio CALLs itself. Its session ends a turn with

    ```STUDIO_GATE
    {"suites": "GF_GATE1,S51", "regression": "full", "tier": "A", "rerun": "failed"}
    ```

and the coordinator runs ONE detached pipeline at the current HEAD (`pipeline` below):
gate.ps1's host half -> `studio_gate calls` (every CALL, the live lines file
docs/progress/<ID>_studio_lines.txt, PRE/POST-PLAY verifyLive, GateRunner.tally) ->
`gate.ps1 -Finish -StudioFile ...`. While it runs the idle session is never prompted and
the coordinator's own memory-note commits wait (HEAD must not move). Then the coordinator:
  - records verified ledger records (boot:server|client, suite:<S>, runtime:verify_live,
    gate:<ID>) through the adapter's classify_tool_result, each with the runtime identity
    of the PRE-PLAY verify and provenance (run id, the lines file's sha256, executor
    studio_gate): the session never sees a result before it is recorded;
  - commits the runner's outputs (docs/progress/<ID>_* : the lines, the evidence log,
    the verdicts and expect maps; closeout-exempt, so the gate binding stays PASS);
  - sends ONE prompt: `GATE <ID> PASS|FAIL at <sha>`, the counts, and for each failing
    row its CALL numbers, up to [studio_calls] failure_lines raw failure lines and where
    they are in the lines file. Passing rows are never pasted. Rows needing two players
    (S17) are MANUAL (Victor 2026-10-27): never run, never red; the prompt asks the
    session to run just those with multiplayer_playtest.
A tooling ERROR (MCP gone, Studio not at HEAD, HEAD moved, runner died, budget) stops
the task BLOCKED with the reason (auto-heal / the lead), never a red gate.

Also: [studio_calls] auto_verify runs it in VERIFYING for a tier A/B sprint whose gate is
missing or stale at HEAD (once per HEAD), and `foundry studio-calls run <project>
<task>` runs it with no session at all (the GF-GATE1 pilot); its failing rows become the
task's findings, so the next BUILD session gets only those.
"""

from __future__ import annotations
import foundry_platform as _plat

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from typing import Callable, Optional

from . import gate_faults as GF
from . import gate_results as GR
from . import states as S
from .adapters.base import evidence_dir
from .adapters.git import GitError
from .autoheal import pid_alive

KEY = "studio_calls"
UNDELIVERED = "studio_calls_undelivered"     # task data: a result that waits out a pause
UNDELIVERED_MAX_S = 7 * 86400                # a result that cannot be sent is dropped after this
GATE_DIR = ".plan/tmp/gate"
PIPELINE_FILE = "calls_pipeline.json"
ROUTER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK_RE = re.compile(r"```STUDIO_GATE[ \t]*\r?\n?(.*?)```", re.S)   # (one-line form too)
RERUN = ("failed", "affected", "all")
TIERS = ("A", "B", "C")
ID_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
SEL_RE = re.compile(r"(?:none|full|subset:[A-Za-z0-9_.\-]+|[A-Za-z0-9_.\-]+(?:[, ]+[A-Za-z0-9_.\-]+)*)")
PATH_RE = re.compile(r"[A-Za-z0-9_./\-]+")
DEFAULT_FILES = ["tests/RegressionIndex.lua", "tests/GateRunner.lua"]
MAX_GATE_FILES = 200
# gate ERRORs that are the sprint's own file to fix (studio_gate PROJECT_UNMAPPED /
# PROJECT_UNSERVABLE): the session gets them back instead of a tooling stop
# 2026-11-14 item 24: a workstation gate that starts with no TEST Studio connected or a playtest
# still running ends within seconds ("No Studio Peer connected", "Playtest already running":
# 20 runs). [studio_calls] gate_preflight checks both first and retries every
# PREFLIGHT_EVERY_S without using an attempt; after PREFLIGHT_MAX_WAIT_S of refusals it starts
# the gate anyway (a probe that is wrong must never hold the gate for good).
PREFLIGHT_EVERY_S = 30.0
PREFLIGHT_MAX_WAIT_S = 600.0
PROJECT_MARKERS = ("PROJECT: not mapped in default.project.json", "PROJECT: Rojo cannot serve")
# v0.181.336 (gap audit): the sprint's own files keep the gate from running: the session fixes
# them (no Lead case). A broken tests/place_instances.json, or model files under test in
# mcp_push. Instances missing from the place are the owner's (autoheal OWNER_SIGS), never these.
OWN_FILE_MARKERS = PROJECT_MARKERS + (
    "place_instances.json is not JSON", "place_instances.json needs an \"instances\" list",
    "is not an instance path", "instances; at most", "UNCOMMITTED: the working tree has changes",
    "cannot write model files, and these are under test",
    # v0.181.370: the host half hit its time limit, most often a loop in a changed module or
    # spec: the session is told which run hung (its last lines go along)
    "It was stopped at its time limit: often a loop that never ends")


def _task_scope(P, task_id: str) -> list:
    """The task's own file scope (its plan's file list, grants included); [] = unknown."""
    adapter = getattr(P, "adapter", None)
    if adapter is None or not task_id:
        return []
    try:
        return [str(s).replace("\\", "/").strip() for s in (adapter.describe(task_id).scope or [])
                if str(s).strip()]
    except Exception:                                             # noqa: BLE001
        return []


def _in_scope(path: str, scope: list) -> bool:
    import fnmatch
    p = path.replace("\\", "/")
    return any(p == e or fnmatch.fnmatch(p, e) or p.startswith(e.rstrip("/") + "/")
               for e in scope)


UNCOMMITTED_MARK = "UNCOMMITTED: the working tree has changes"
FOREIGN_UNCOMMITTED = "UNCOMMITTED, not this sprint's: "
CAN_RUN = "then the gate can run: "         # an owner's stop: the files stand after these words


def uncommitted_paths(text: str) -> list:
    """The paths an UNCOMMITTED stop names. A text cut short loses its last one: half a path
    is no path."""
    from .adapters.git import unquote
    s = str(text or "")
    i = s.find(UNCOMMITTED_MARK)
    if i < 0:
        return []
    body, end, _ = s[i:].split("Studio shows them: ", 1)[-1].partition(". Commit the ones")
    entries = body.split("; ")
    paths = []
    for ent in entries if end else entries[:-1]:
        bits = ent.strip().split(None, 1)
        if len(bits) == 2:
            paths.append(unquote(bits[1].split(" -> ")[-1].strip()))
    return [p for p in paths if p]


def _allowed_by_rule(P, task_id: str, path: str) -> bool:
    """The project's allow-list gives this path to the sprint (tests/GateRunner.lua's rows)."""
    try:
        from .scope import rule_for
        return rule_for(P, task_id, path) is not None
    except Exception:                                             # noqa: BLE001
        return False


def foreign_uncommitted(P, task_id: str, text: str) -> list:
    """The paths of an UNCOMMITTED stop outside the task's own scope: the session is told to
    leave those alone, so they are the owner's (v0.181.370). [] when there are none, or when the
    scope is not known (the session is told, as before)."""
    paths = uncommitted_paths(text)
    scope = _task_scope(P, task_id) if paths else []
    return [p for p in paths if scope and not _in_scope(p, scope)
            and not _allowed_by_rule(P, task_id, p)]


# said to a session whose Studio slot was given back when its run ended (_free_idle_slot)
SLOT_FREED = ("\n\nThe Studio slot this run used is free for other lanes now, so it may be at "
              "another sprint's commit when you next look. Do not take in-Studio steps on it by "
              "hand: ask for the gate again (the same block), which takes the slot and puts it at "
              "your HEAD.\n")


def own_files_stop(P, task_id: str, text: str) -> bool:
    """A stop over the sprint's own files, which its session fixes (no Lead case)."""
    return any(m in str(text or "") for m in OWN_FILE_MARKERS) \
        and not foreign_uncommitted(P, task_id, text)


def owner_uncommitted(paths: list) -> str:
    """The owner's stop for changes outside the sprint's files (autoheal OWNER_SIGS). What to do
    stands before the paths: a long list may be cut on its way to the Inbox."""
    return (FOREIGN_UNCOMMITTED + "the working tree has changes HEAD does not, outside the "
            "sprint's files, and Studio shows them. The session leaves them alone. The owner "
            "commits them or puts them back, " + CAN_RUN + ", ".join(paths[:8])
            + (f" (+{len(paths) - 8} more)" if len(paths) > 8 else ""))


def _studio_rank(path: str) -> int:
    """Order for the gate's -Files cap: Luau sources (what PRE-PLAY verifies in Studio)
    first, then the rest of src/ and tests/ and the project file, then everything else
    (asset exports, images). sorted() keeps the diff order within a rank."""
    p = path.lower()
    if p.endswith((".lua", ".luau")):
        return 0
    if p.startswith(("src/", "tests/")) or p == "default.project.json":
        return 1
    return 2
# 2026-10-29 AS-P5: the frames a PASS run commits (v0.157.50) are its own outputs too;
# without them each outputs commit made the gate look stale -> ~60 PASS runs in 35 min
EXEMPT = ("docs/progress/{task}_*", "docs/memory/**", "docs/evidence/{task}/*.png",
          "docs/evidence/{task}/*.jpg", "docs/evidence/{task}/*.jpeg", "docs/evidence/{task}/*.webp")
_NO_WINDOW = _plat.NO_WINDOW


def defaults() -> dict:
    from .profile import STUDIO_CALLS_DEFAULTS
    return {k: (list(v) if isinstance(v, list) else v) for k, v in STUDIO_CALLS_DEFAULTS.items()}


def settings(P) -> dict:
    sc = getattr(P.profile, "studio_calls", None)
    out = defaults()
    if isinstance(sc, dict):
        out.update(sc)
    return out


def shared_lune_env(profile, state_dir: str) -> dict:
    """{AU_LUNE_CACHE_DIR: <dir>} (a kit game: its <PREFIX>_LUNE_CACHE_DIR names, v0.181.304)
    when BOTH [studio_calls] shared_lune_cache and
    shared_lune_cache_workstation are on, else {}. 2026-11-14 item 24b: run.luau keeps ONE entry
    per spec name, so one folder shared by the main checkout and every lane makes them overwrite
    each other; each worktree's own warm cache is better, so this is opt-in (default off).
    Failing to create the folder leaves the variable unset (the worktree's own cache)."""
    sc = getattr(profile, "studio_calls", None)
    if not state_dir or not (isinstance(sc, dict) and sc.get("shared_lune_cache") is True
                             and sc.get("shared_lune_cache_workstation") is True):
        return {}
    pid = re.sub(r"[^A-Za-z0-9_.-]", "_", str(getattr(profile, "id", "") or "project"))
    d = os.path.join(os.path.abspath(state_dir), "lune_spec_cache", pid)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return {}
    from foundry_automation.roblox_settings import env_names
    return {n: d for n in env_names(profile, "LUNE_CACHE_DIR")}


def split_ids(v) -> list:
    if isinstance(v, (list, tuple)):
        v = ",".join(str(x) for x in v)
    return [x for x in re.split(r"[,\s]+", str(v or "")) if x]


def parse_request(text: str) -> Optional[dict]:
    """The LAST ```STUDIO_GATE``` block of a session's final message -> a normalized
    request, {"error": why} for a malformed one, None when there is none."""
    blocks = BLOCK_RE.findall(text or "")
    if not blocks:
        return None
    raw = blocks[-1].strip()
    try:
        d = json.loads(raw)
    except ValueError as e:
        return {"error": f"the STUDIO_GATE block is not JSON ({e})"}
    if not isinstance(d, dict):
        return {"error": "the STUDIO_GATE block must be a JSON object"}
    unknown = sorted(set(d) - {"suites", "regression", "tier", "rerun", "files"})
    if unknown:
        return {"error": f"unknown STUDIO_GATE keys {unknown} (suites, regression, tier, rerun, "
                         f"files)"}
    suites = split_ids(d.get("suites"))
    bad = [s for s in suites if not ID_RE.fullmatch(s)]
    regression = " ".join(str(d.get("regression") or "none").split())
    tier = str(d.get("tier") or "").strip().upper()
    rerun = str(d.get("rerun") or "failed").strip().lower()
    files = split_ids(d.get("files"))
    badf = [f for f in files if not PATH_RE.fullmatch(f) or ".." in f.split("/")]
    if bad:
        return {"error": f"bad suite ids {bad}"}
    if not SEL_RE.fullmatch(regression):
        return {"error": f"bad regression {regression!r} (none | full | subset:<name> | ids)"}
    if tier and tier not in TIERS:
        return {"error": f"bad tier {tier!r} (A, B or C)"}
    if rerun not in RERUN:
        return {"error": f"bad rerun {rerun!r} ({', '.join(RERUN)})"}
    if badf:
        return {"error": f"unsafe file paths {badf}"}
    if not suites and regression == "none":
        return {"error": "nothing to run: give suites and/or a regression selection"}
    return {"suites": suites, "regression": regression, "tier": tier, "rerun": rerun,
            "files": files}


# 2026-11-13 (BOT_MATCH_REVIEW proposal 1): a block of bot matches is asked for like a gate,
# with a ```BOT_MATCHES``` block; the coordinator runs it detached (`studio_gate bots`), so no
# session sits through a 37-49 minute match and the block holds studio.lock as studio_gate.
BOT_BLOCK_RE = re.compile(r"```BOT_MATCHES[ \t]*\r?\n?(.*?)```", re.S)
BOTS_FILE = "bots_result.json"
BOT_EXAMPLE = ('```BOT_MATCHES\n{"runs": [{"label": "C1", "persona": "Builder", "players": 1, '
               '"length": "Full", "seed": 20261016, "speedup": 4, "stopAtWave": 3}]}\n```')


def parse_bot_request(text: str) -> Optional[dict]:
    """The LAST ```BOT_MATCHES``` block of a session's final message -> {"kind": "bots",
    "runs", "run_minutes", "block_minutes", "files"}, {"kind": "bots", "error": why} for a
    malformed one, None when there is none. Unknown keys are refused, never ignored."""
    blocks = BOT_BLOCK_RE.findall(text or "")
    if not blocks:
        return None

    def bad(why: str) -> dict:
        return {"kind": "bots", "error": why}
    try:
        d = json.loads(blocks[-1].strip())
    except ValueError as e:
        return bad(f"the BOT_MATCHES block is not JSON ({e})")
    if not isinstance(d, dict):
        return bad("the BOT_MATCHES block must be a JSON object")
    unknown = sorted(set(d) - {"runs", "runMinutes", "blockMinutes", "files"})
    if unknown:
        return bad(f"unknown BOT_MATCHES keys {unknown} (runs, runMinutes, blockMinutes, files)")
    runs, why = _sg().bot_runs(d.get("runs"))
    if why:
        return bad(why)
    for k in ("runMinutes", "blockMinutes"):
        v = d.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1440:
            return bad(f"bad {k} {v!r} (minutes, at most 1440)")
    files = split_ids(d.get("files"))
    badf = [f for f in files if not PATH_RE.fullmatch(f) or ".." in f.split("/")]
    if badf:
        return bad(f"unsafe file paths {badf}")
    return {"kind": "bots", "runs": runs, "run_minutes": d.get("runMinutes", 0),
            "block_minutes": d.get("blockMinutes", 0), "files": files}


def _brief(req: dict) -> dict:
    """A request for an event's detail (a block of 24 runs would not fit one)."""
    if req.get("kind") != "bots":
        return req
    return {"kind": "bots", "runs": [r.get("label") for r in req.get("runs") or []],
            "run_minutes": req.get("run_minutes"), "block_minutes": req.get("block_minutes")}


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=1)
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)


def _module_cmd(mod: str) -> list:
    mod = str(mod or "").strip()
    if mod.endswith(".py"):
        return [sys.executable, mod if os.path.isabs(mod) else os.path.join(ROUTER_ROOT, mod)]
    return [sys.executable, "-m", mod]


def _kill_tree(pid: int) -> None:
    _plat.term_tree(pid)


def _sg():
    from .projects.animaluprising import studio_gate
    return studio_gate


def _lock_file(P) -> str:
    """The project's studio.lock (its adapter's lock folder: [roblox] lock_dir, AU_LOCK_DIR /
    C:/Roblox/_scratch for AnimalUprising, <scratch>/<id> for a kit game); "" = the runner
    module's own (v0.181.304: the coordinator no longer reads AU's lock for another game)."""
    fn = getattr(getattr(P, "adapter", None), "_lock_dir", None)
    if not callable(fn):
        return ""
    try:
        return os.path.join(str(fn()), "studio.lock")
    except Exception:                                             # noqa: BLE001
        return ""


def game_flags(P) -> list:
    """The runner flags of the project's [roblox] game values (roblox_settings.runner_flags);
    [] when none are set, so AU's commands are unchanged."""
    try:
        from foundry_automation.roblox_settings import runner_flags
        return runner_flags(getattr(P, "profile", None))
    except Exception:                                             # noqa: BLE001
        return []


ACCOUNT_STOP = "wrong Roblox account in Studio"     # projects/roblox/place_rule.ACCOUNT_START


def slot_place_env(P, slot) -> dict:
    """v0.181.367: the places a slot's gate may (never) use, for the runner inside the slot
    (place_rule.ENV; `slots run` hands it on): the slot's own place, the project's LIVE and
    never-publish ids. An environment value, because a runner older than this release refuses
    a flag it does not know. {} when nothing is set, and for AnimalUprising until its own
    settings hold an id (its gates stay as they were)."""
    from foundry_automation import roblox_settings as RS
    prof = getattr(P, "profile", None)
    if not RS.is_kit(prof) and not RS.place_ids(prof):
        return {}
    text = RS.format_place_ids(RS.place_ids(prof, slot))
    return {"FOUNDRY_GATE_PLACE_IDS": text} if text else {}


def slot_account_env(P, slot) -> dict:
    """v0.181.371 (plan 8.2 step 7): the Roblox user id the slot's settings record (written by
    the router: a sign-in, or an admin's "Record account"), for the runner inside the slot.
    {} when none is recorded: nothing is checked."""
    from . import slot_pool as SP
    rid = SP._rid((slot or {}).get("roblox_user"))
    return {"FOUNDRY_GATE_ROBLOX_USER": str(rid)} if rid else {}


def slot_history_env(c, P, slot) -> dict:
    """v0.181.379: how far back the first push to a new slot goes, for the gate's own process, which
    has no store. An environment value as above."""
    from .slotkeep import history_from
    return {"FOUNDRY_SLOT_HISTORY_FROM": str(int(history_from(c, P)))} if str((slot or {}).get("host") or "").strip() else {}


def slot_tools_env(P, slot) -> dict:
    """v0.181.388: the tool sources the owner allows on the slots, for the gate's own process
    (slots.TOOLS_ENV). Nothing when the project names none."""
    from . import slots as SL
    from .automation import get as auto_get
    try:
        words = SL.tool_sources(auto_get(P, "slot_tool_sources"))
    except Exception:                                             # noqa: BLE001
        words = ""
    return {SL.TOOLS_ENV: words} if words and slot is not None else {}


def slot_evidence_env(P, slot) -> dict:
    """v0.181.389: "out" for a project whose slot clean-up leaves old evidence out of the slot's
    checkout ([automation] slot_cleanup_evidence), for the gate's own process. Without it the
    gate makes a thinned checkout whole before it runs."""
    from . import slots as SL
    from .automation import get as auto_get
    try:
        out = bool(auto_get(P, "slot_cleanup_evidence"))
    except Exception:                                             # noqa: BLE001
        out = False
    return {SL.EVIDENCE_ENV: "out"} if out and slot is not None else {}


def _flags_of(a) -> list:
    """The pipeline's --game-flags (a JSON list) as runner arguments."""
    raw = str(getattr(a, "game_flags", "") or "")
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _apply_flags(repo: str, flags: list) -> None:
    """Give this pipeline process's own runner module the same game values as the runner it
    starts (its lock helpers run in-process). Nothing to do without flags."""
    if not flags:
        return
    ap = argparse.ArgumentParser(add_help=False)
    for f in ("--env-prefix", "--devices", "--run-last", "--evidence-folder", "--lock-dir",
              "--place-ids"):
        ap.add_argument(f, default=None)
    ns, _ = ap.parse_known_args(flags)
    _sg().configure_from(repo, ns)


# 2026-11-13 BOT-1 / TT-1: a bot match plays on in Studio after the session that started it
# ended its turn (or its task went to VERIFYING). studio.lock was released by task state,
# the next gate started a playtest on top of the match ("Playtest already running") and
# both runs were lost. Before a lock is released the adapter is asked whether Studio is in
# Play (studio_in_play: read-only, 5 s at most). In Play: the lock stays, for at most
# [automation] studio_lock_playtest_keep_minutes after the first keep (a stuck Play session
# with a dead owner must not hold the workstation forever). Not in Play, no answer, or an
# adapter without the probe: as before. A kept lock is asked about once a minute and
# noted once, then every 10 minutes. The times live in memory: a restart starts them again.
PLAYTEST_PROBE_EVERY_S = 60.0
PLAYTEST_KEEP_NOTE_S = 600.0


def playtest_keeps_lock(c, P, tid: str, line: str) -> bool:
    """True: Studio is in Play, this studio.lock line stays (see above). c: the coordinator."""
    probe = getattr(P.adapter, "studio_in_play", None)
    if not callable(probe):
        return False
    from .automation import get as auto_get
    cap_s = float(auto_get(P, "studio_lock_playtest_keep_minutes") or 0) * 60
    if cap_s <= 0:
        return False
    seen = c.__dict__.setdefault("_lock_playtest_seen", {})
    key, now = (P.id, line[:300]), c.clock()
    st = seen.get(key)
    if st and st.get("capped"):
        return False
    if not st or now - st["probed"] >= PLAYTEST_PROBE_EVERY_S:
        try:
            playing = probe() is True
        except Exception:                                         # noqa: BLE001
            playing = False
        if not playing:
            seen.pop(key, None)
            return False
        st = seen.setdefault(key, {"first": now, "noted": -1e18})
        st["probed"] = now
    kept_min = int((now - st["first"]) / 60)
    if now - st["first"] >= cap_s:
        st["capped"] = True
        c.store.event(P.id, tid, "studio_lock_keep_cap",
                      detail={"line": line[:300], "kept_minutes": kept_min,
                              "why": "Studio is still in Play after "
                                     "studio_lock_playtest_keep_minutes: released as before"})
        return False
    if now - st["noted"] >= PLAYTEST_KEEP_NOTE_S:
        st["noted"] = now
        c.store.event(P.id, tid, "studio_lock_kept",
                      detail={"line": line[:300], "kept_minutes": kept_min,
                              "why": "playtest in flight"})
    return True


# ============================================================================ the pipeline
# Runs detached (its own process group): host half -> calls -> -Finish. It writes
# .plan/tmp/gate/<ID>/calls_pipeline.json (phase per step; `done` with the result).

_STEP: dict = {}           # the step run_step is waiting on (its pid), for _end_with_step


def _end_with_step(signum, frame) -> None:
    """SIGTERM to the pipeline (POSIX: the coordinator's stop of a cancelled or timed-out gate)
    ends the running step's group too. Each step runs in a session of its own, which the
    pipeline's stop does not reach (Windows' taskkill /T follows the tree; v0.181.364)."""
    pid = _STEP.get("pid")
    if pid:
        try:
            _kill_tree(pid)
        except OSError:
            pass
    raise SystemExit(128 + int(signum))


def run_step(cmd: list, cwd: str, timeout: float, env: Optional[dict] = None) -> tuple:
    """(rc, output) of one step; on timeout the whole process tree is killed (rc 124)."""
    kw = {"creationflags": _NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} \
        if _plat.is_windows() else {"start_new_session": True}
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                             errors="replace", env=env, **kw)
    except OSError as e:
        return 127, f"cannot run {cmd[0]}: {e}"
    _STEP["pid"] = p.pid
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, (out or "").rstrip()
    except subprocess.TimeoutExpired:
        try:
            _kill_tree(p.pid)
        except Exception:                                         # noqa: BLE001
            p.kill()
        out, _ = p.communicate()
        return 124, ((out or "") + f"\ntimed out after {timeout:.0f}s").strip()
    finally:
        if _STEP.get("pid") == p.pid:
            _STEP.pop("pid", None)


def _absent_at_head(repo: str, files: list) -> list:
    """Files not present at HEAD (deleted by a sprint). [] when git cannot say."""
    if not files:
        return []
    try:
        r = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *files],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    have = set(r.stdout.splitlines())
    return [f for f in files if f not in have]


def gate_ps1_cmd(a, finish: bool = False) -> list:
    ps = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
    # no -ExecutionPolicy Bypass (AS-BDG2: AU's own rule for the gate command)
    files = split_ids(a.files)
    # 2026-10-29 (UI-SKIN2 attempt 16): files deleted at HEAD (HK-CLEAN1 removed six Kit
    # files) made gate.ps1's hash_fnv step fail the whole host stage
    gone = set(_absent_at_head(getattr(a, "repo", "") or ".", files))
    files = [f for f in files if f not in gone]
    cmd = [ps, "-NoProfile", "-File", "tools/gate.ps1", "-Sprint", a.sprint,
           "-Files", ",".join(files or DEFAULT_FILES), "-Tier", a.tier,
           "-Regression", a.regression or "none"]
    if split_ids(a.suites):
        cmd += ["-Suites", ",".join(split_ids(a.suites))]
    if finish:
        cmd += ["-Finish", "-StudioFile", f"docs/progress/{a.sprint}_studio_lines.txt"]
    return cmd


def gate_place() -> str:
    """The TEST place's name marker from the Foundry Client's [studio] settings
    (studio.title_match, e.g. "[TEST]", set in the client UI), or "" without a client.
    2026-10-30 18:49: with a second Studio open the gate could not tell which one to use
    ("need exactly one Studio, found 2"); the client already knows which place is TEST."""
    try:
        from . import client_api
        return str((client_api.studio_settings() or {}).get("title_match") or "").strip()
    except Exception:
        return ""


def run_pipeline(a, run: Callable = run_step, log: Callable = print) -> dict:
    """host half -> calls -> -Finish at one HEAD. Returns the final pipeline record
    (also written to calls_pipeline.json): result PASS | FAIL | ERROR and the stage."""
    repo, sprint = os.path.abspath(a.repo), a.sprint
    gd = os.path.join(repo, *GATE_DIR.split("/"), sprint)
    pj = os.path.join(gd, PIPELINE_FILE)
    # ppid: on Windows a venv's python.exe is a launcher, and the pid the coordinator recorded
    # is the launcher's, this process's parent (v0.181.364)
    st = {"run_id": a.run_id, "sprint": sprint, "pid": os.getpid(), "ppid": os.getppid(), "phase": "host",
          "started": time.time(), "updated": time.time()}

    def save(**kw):
        st.update(kw, updated=time.time())
        _write_json(pj, st)

    save()
    rc, head = run(["git", "-C", repo, "rev-parse", "HEAD"], repo, 60)
    head = (head or "").strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        save(phase="done", result="ERROR", stage="host", error=f"git rev-parse HEAD: {head[:200]}")
        return st
    save(head=head)
    host_cmd = gate_ps1_cmd(a)
    log("$ " + " ".join(host_cmd))
    rc, out = run(host_cmd, repo, float(a.host_timeout_min) * 60)
    log(out[-20000:])
    problem, _ = _sg().calls_preconditions(repo, sprint, head)
    if rc != 0 and not problem:
        # v0.181.370: a host half that was stopped or crashed is never good enough, whatever
        # its file says (gate.ps1 ends with 0 also when a step failed)
        problem = _sg().HOST_UNFINISHED
    if problem:
        fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL:")][:20]
        if rc == 124 or (rc != 0 and not fails) or problem.startswith(_sg().HOST_UNFINISHED):
            tail = " | ".join(ln.strip()[:160] for ln in out.splitlines()[-6:] if ln.strip())
            late = (" It was stopped at its time limit: often a loop that never ends, in a "
                    "changed module or spec." if rc == 124 else "")
            save(phase="done", result="ERROR", stage="host", host_rc=rc,
                 error=f"the host half did not finish (rc {rc}): {problem}.{late} Its last "
                       f"lines: {tail}"[:1200])
        else:
            save(phase="done", result="FAIL", stage="host", host_rc=rc, host_problem=problem,
                 host_fail_lines=fails)
        return st
    save(phase="calls", host_rc=rc)
    calls_cmd = (_module_cmd(a.runner) + ["--repo", repo] + _flags_of(a) + ["--run-id", a.run_id, "--timeout",
                                          str(a.call_timeout), "calls", "--sprint", sprint,
                                          "--regression", a.regression or "none", "--rerun",
                                          a.rerun, "--tier", a.tier, "--budget-min",
                                          str(a.budget_min), "--group-min", str(a.group_min)])
    sync = str(getattr(a, "sync", "") or "rojo")
    if sync != "rojo":
        # v0.181.299 (Rojo optional): the runner pushes HEAD (mcp_push) before PRE-PLAY verify,
        # or checks the implementer's copy (manual); no Rojo wait either way
        calls_cmd[calls_cmd.index("calls"):calls_cmd.index("calls")] = ["--sync", sync]
    elif float(getattr(a, "sync_wait_s", 0) or 0) > 0:
        calls_cmd += ["--sync-wait-s", str(a.sync_wait_s)]
    if split_ids(a.suites):
        calls_cmd += ["--suites", ",".join(split_ids(a.suites))]
    place = getattr(a, "place", None) or gate_place()
    if place:
        # the calls subcommand's own --place (studio_gate.py): bind the TEST Studio by name
        calls_cmd[calls_cmd.index("calls"):calls_cmd.index("calls")] = ["--place", place]
    env = dict(os.environ)
    env["PYTHONPATH"] = ROUTER_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["FOUNDRY_GATE_RUN_ID"] = a.run_id
    env["PYTHONIOENCODING"] = "utf-8"
    log("$ " + " ".join(calls_cmd))
    rc2, out2 = run(calls_cmd, ROUTER_ROOT, float(a.budget_min) * 60 + 600, env)
    log(out2[-20000:])
    cv = _read_json(os.path.join(gd, f"{head[:12]}.calls.json"))
    if cv is not None and (cv.get("run_id") != a.run_id or cv.get("head") != head):
        cv = None
    # v0.181.370: the file as the runner printed it, not one written over it since
    says = GR.printed(out2, a.run_id)
    if cv is None:
        # 2026-11-09 VR-MAP2: an operator `plans:` commit (docs/progress only) landed between
        # the host half and the Studio half; the Studio half ran (and passed) at the new HEAD
        # and wrote its verdict there. A docs-only move keeps the run, at the new HEAD.
        rcn, now = run(["git", "-C", repo, "rev-parse", "HEAD"], repo, 60)
        now = (now or "").strip()
        if rcn == 0 and re.fullmatch(r"[0-9a-f]{40}", now) and now != head                 and _sg().docs_only_since(repo, head, now):
            cn = _read_json(os.path.join(gd, f"{now[:12]}.calls.json"))
            if cn is not None and cn.get("run_id") == a.run_id and cn.get("head") == now:
                log(f"NOTE: HEAD moved by docs-only commits during the run: {head[:12]} -> "
                    f"{now[:12]}; the Studio half's verdict at {now[:12]} is used")
                head, cv = now, cn
                save(head=head, head_moved_docs_only=True)
    if cv is not None and says and GR.digest(cv) != says:
        save(phase="done", result="ERROR", stage="calls",
             error="the Studio half's result file is not the one the runner wrote")
        return st
    save(calls_rc=rc2, calls_json=f"{GATE_DIR}/{sprint}/{head[:12]}.calls.json" if cv else "",
         calls_digest=GR.digest(cv) if cv else "")
    if rc2 not in (0, 1) or cv is None or cv.get("result") == "ERROR":
        why = (cv or {}).get("error") or next(
            (ln for ln in reversed(out2.splitlines()) if ln.strip()), f"calls exited {rc2}")
        save(phase="done", result="ERROR", stage="calls", error=str(why)[:800])
        return st
    save(phase="finish")
    fin_cmd = gate_ps1_cmd(a, finish=True)
    log("$ " + " ".join(fin_cmd))
    rc3, out3 = run(fin_cmd, repo, 600)
    log(out3[-20000:])
    m = None
    for ln in out3.splitlines():
        mm = re.match(r"^GATE %s (PASS|FAIL)\b" % re.escape(sprint), ln.strip())
        if mm:
            m = mm
    if m is None:
        save(phase="done", result="ERROR", stage="finish", finish_rc=rc3,
             error=f"gate.ps1 -Finish printed no 'GATE {sprint} PASS|FAIL' line (rc {rc3})")
        return st
    save(phase="done", result=m.group(1), stage="done", finish_rc=rc3, finish_line=m.group(0),
         calls_result=cv.get("result"))
    return st


def run_bot_block(a, run: Callable = run_step, log: Callable = print) -> dict:
    """A bot-match block as ONE detached step under the pipeline record the coordinator
    polls (calls_pipeline.json: phase bots, then done with the runner's result). The same
    argv runs inside a Studio slot (slots.run), where --repo is the slot's checkout."""
    repo, sprint = os.path.abspath(a.repo), a.sprint
    gd = os.path.join(repo, *GATE_DIR.split("/"), sprint)
    st = {"run_id": a.run_id, "sprint": sprint, "pid": os.getpid(), "ppid": os.getppid(), "phase": "bots",
          "kind": "bots", "started": time.time(), "updated": time.time()}

    def save(**kw):
        st.update(kw, updated=time.time())
        _write_json(os.path.join(gd, PIPELINE_FILE), st)

    save()
    cmd = _module_cmd(a.runner) + ["--repo", repo] + _flags_of(a) + [
        "--run-id", a.run_id, "--timeout", str(a.call_timeout)]
    place = gate_place()
    if place:
        cmd += ["--place", place]                 # the TEST Studio by name, as the gate does
    if str(getattr(a, "sync", "") or "rojo") != "rojo":
        cmd += ["--sync", a.sync]                 # v0.181.299: mcp_push pushes before the block
    cmd += ["bots", "--sprint", sprint, "--runs", a.runs, "--files", a.files or "",
            "--run-min", str(a.run_min), "--block-min", str(a.block_min)]
    env = dict(os.environ)
    env["PYTHONPATH"] = ROUTER_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["FOUNDRY_GATE_RUN_ID"] = a.run_id
    env["PYTHONIOENCODING"] = "utf-8"
    log("$ " + " ".join(cmd)[:2000])
    rc, out = run(cmd, ROUTER_ROOT, float(a.block_min) * 60 + 600, env)
    log(out[-20000:])
    v = _read_json(os.path.join(gd, BOTS_FILE))
    if v is None or v.get("run_id") != a.run_id or rc not in (0, 1, 2):
        why = next((ln for ln in reversed(out.splitlines()) if ln.strip()), f"bots exited {rc}")
        save(phase="done", result="ERROR", stage="bots", bots_rc=rc, error=str(why)[:800])
        return st
    says = GR.printed(out, a.run_id)
    if says and GR.digest(v) != says:
        save(phase="done", result="ERROR", stage="bots", bots_rc=rc,
             error="the bot matches' result file is not the one the runner wrote")
        return st
    save(phase="done", result=str(v.get("result") or "ERROR"), stage="bots", bots_rc=rc,
         head=v.get("head") or "", error=str(v.get("error") or "")[:800], bots_digest=GR.digest(v))
    return st


def _pipeline_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m foundry_coordinator.studio_calls")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pipeline", help="host half -> calls -> -Finish (the coordinator runs it)")
    p.add_argument("--repo", required=True)
    p.add_argument("--sprint", required=True)
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--files", default="")
    p.add_argument("--suites", default="")
    p.add_argument("--regression", default="none")
    p.add_argument("--tier", default="A", choices=list(TIERS))
    p.add_argument("--rerun", default="failed", choices=list(RERUN))
    p.add_argument("--runner", default="foundry_coordinator.projects.animaluprising.studio_gate")
    p.add_argument("--call-timeout", dest="call_timeout", type=float, default=120.0)
    p.add_argument("--group-min", dest="group_min", type=float, default=10.0)
    p.add_argument("--budget-min", dest="budget_min", type=float, default=30.0)
    p.add_argument("--host-timeout-min", dest="host_timeout_min", type=float, default=30.0)
    # 2026-11-04 POL-3: a just-reopened place needs time for Rojo's first sync
    p.add_argument("--sync-wait-s", dest="sync_wait_s", type=float, default=90.0)
    # v0.181.299: [animaluprising] studio_sync (rojo | mcp_push | manual)
    p.add_argument("--sync", default="rojo", choices=["rojo", "mcp_push", "manual"])
    # v0.181.304: the project's [roblox] game values for the runner (a JSON list of flags)
    p.add_argument("--game-flags", dest="game_flags", default="")
    p = sub.add_parser("bots", help="a block of bot matches (the coordinator runs it)")
    p.add_argument("--repo", required=True)
    p.add_argument("--sprint", required=True)
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--runs", required=True, help="the runs, base64url JSON")
    p.add_argument("--files", default="")
    p.add_argument("--runner", default="foundry_coordinator.projects.animaluprising.studio_gate")
    p.add_argument("--call-timeout", dest="call_timeout", type=float, default=120.0)
    p.add_argument("--run-min", dest="run_min", type=float, default=75.0)
    p.add_argument("--block-min", dest="block_min", type=float, default=600.0)
    p.add_argument("--sync", default="rojo", choices=["rojo", "mcp_push", "manual"])
    p.add_argument("--game-flags", dest="game_flags", default="")
    p = sub.add_parser("walk", help="the player walk's play session (walk.py runs it)")
    p.add_argument("--repo", required=True)
    p.add_argument("--sprint", required=True)
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--reset", default="")
    p.add_argument("--max-min", dest="max_min", type=float, default=90.0)
    p.add_argument("--runner", default="foundry_coordinator.projects.animaluprising.studio_gate")
    p.add_argument("--call-timeout", dest="call_timeout", type=float, default=120.0)
    p.add_argument("--sync", default="rojo", choices=["rojo", "mcp_push", "manual"])
    p.add_argument("--game-flags", dest="game_flags", default="")
    return ap


def run_walk(a) -> int:
    """The runner's `walk` with this process's own stdin and stdout: the coordinator (or, inside a
    slot, `slots run`) speaks with it through them."""
    cmd = _module_cmd(a.runner) + ["--repo", os.path.abspath(a.repo)] + _flags_of(a) + [
        "--run-id", a.run_id, "--timeout", str(a.call_timeout)]
    place = gate_place()
    if place:
        cmd += ["--place", place]
    if a.sync != "rojo":
        cmd += ["--sync", a.sync]
    cmd += ["walk", "--sprint", a.sprint, "--reset", a.reset, "--max-min", str(a.max_min)]
    env = dict(os.environ, FOUNDRY_GATE_RUN_ID=a.run_id, PYTHONIOENCODING="utf-8",
               PYTHONPATH=ROUTER_ROOT + (os.pathsep + os.environ["PYTHONPATH"]
                                         if os.environ.get("PYTHONPATH") else ""))
    # named: with CREATE_NO_WINDOW Windows gives a child none of this process's own three
    return subprocess.run(cmd, cwd=ROUTER_ROOT, env=env, stdin=sys.stdin, stdout=sys.stdout,
                          stderr=subprocess.STDOUT, creationflags=_NO_WINDOW).returncode


def main(argv=None) -> int:
    a = _pipeline_parser().parse_args(argv)
    if not _plat.is_windows():
        import signal
        signal.signal(signal.SIGTERM, _end_with_step)
    if not ID_RE.fullmatch(a.sprint):
        print(f"bad sprint id {a.sprint!r}")
        return 2
    _apply_flags(os.path.abspath(a.repo), _flags_of(a))
    if a.cmd == "bots":
        st = run_bot_block(a, log=lambda s: print(s, flush=True))
        print(f"PIPELINE {a.sprint} {st.get('result')} stage=bots {st.get('error') or ''}".rstrip(),
              flush=True)
        print(GR.line(a.run_id, st), flush=True)
        return {"PASS": 0, "FAIL": 1}.get(str(st.get("result")), 2)
    if a.cmd == "walk":
        return run_walk(a)
    st = run_pipeline(a, log=lambda s: print(s, flush=True))
    print(f"PIPELINE {a.sprint} {st.get('result')} stage={st.get('stage')} "
          f"{st.get('finish_line') or st.get('error') or ''}".rstrip(), flush=True)
    print(GR.line(a.run_id, st), flush=True)     # last: what the coordinator checks the record by
    return {"PASS": 0, "FAIL": 1}.get(str(st.get("result")), 2)


# ============================================================================ the coordinator side

class StudioCalls:
    def __init__(self, coordinator, clock=time.time):
        self.c = coordinator
        self.store = coordinator.store
        self.clock = clock
        self._procs: dict = {}                       # (project, task) -> Popen
        self._pf: dict = {}                          # (project, task) -> pre-flight wait state

    # ---------------------------------------------------------------- queries
    def _d(self, P, tid: str) -> dict:
        t = self.store.task(P.id, tid) or {}
        return dict((t.get("data") or {}).get(KEY) or {})

    def _save(self, P, tid: str, d: dict) -> None:
        self.store.merge_data(P.id, tid, **{KEY: d})

    def _gate_dir(self, P, tid: str) -> str:
        return os.path.join(P.profile.workspace, *GATE_DIR.split("/"), tid)

    def _tier(self, P, tid: str, spec=None) -> str:
        try:
            spec = spec or P.adapter.describe(tid)
            return str((getattr(spec, "data", None) or {}).get("tier") or "A").upper()
        except Exception:                                         # noqa: BLE001
            return "A"

    def _slot(self, P) -> Optional[dict]:
        """The Studio slot (contrib/studio-slot) a track is bound to, else None (main or unbound)."""
        try:
            from . import slots
            return slots.slot_for(self.c, P)
        except Exception:                                         # noqa: BLE001
            return None

    def on(self, P, tid: str, spec=None) -> bool:
        """[studio_calls] covers this task (never a fast-lane task; a track only when it is
        bound to a Studio slot: its gate runs in the slot, 2026-10-31)."""
        fn = getattr(P.profile, "studio_calls_task", None)
        try:
            if not callable(fn) or not fn(tid, self._tier(P, tid, spec)):
                return False
            if self.c.fast_lane.on(P, tid):
                return False
            return not self.c.tracks.is_track(P) or self._slot(P) is not None
        except Exception:                                         # noqa: BLE001
            return False

    def wants(self, P, tid: str, s) -> Optional[dict]:
        """The STUDIO_GATE (or BOT_MATCHES) request in an idle session's final message
        (enabled tasks only)."""
        text = getattr(s, "final_text", "") or ""
        if "STUDIO_GATE" not in text and "BOT_MATCHES" not in text:
            return None
        rep = getattr(s, "report", None) or {}
        if str(rep.get("status") or "").upper() in ("BLOCKED", "NEEDS_HUMAN"):
            return None
        if not self.on(P, tid):
            return None
        key = self._req_key(P, tid, text)
        if self._d(P, tid).get("req_key") == key:
            # this exact turn was already served (its result prompt could not be sent):
            # never a second run for the same request; the idle path takes over
            return None
        req = parse_bot_request(text)
        if req is None:
            req = parse_request(text)
        elif BLOCK_RE.search(text):
            req = {"kind": "bots", "error": "one request per turn: a STUDIO_GATE block or a "
                                            "BOT_MATCHES block, not both"}
        if req is not None:
            req["_key"] = key
        return req

    def _req_key(self, P, tid: str, text: str) -> str:
        """One key per session TURN: the session id, the prompt it answered (prompt_ts)
        and its final text."""
        t = self.store.task(P.id, tid) or {}
        sid = str(t.get("session_id") or "")
        ts = str((self.store.session(sid) or {}).get("prompt_ts") or "") if sid else ""
        return hashlib.sha1(f"{sid}\n{ts}\n{text or ''}".encode("utf-8", "replace")).hexdigest()[:16]

    def active(self, P, tid: str) -> bool:
        d = self._d(P, tid)
        return bool(d.get("run") or d.get("pending") or self._undelivered(P, tid))

    def running(self, P, tid: str) -> bool:
        """A run is under way or waits to start (Studio or a slot is in use, or about to be).
        Not a result that waits out a pause: its run is over and its slot was given back."""
        d = self._d(P, tid)
        return bool(d.get("run") or d.get("pending"))

    # ---------------------------------------------------------------- a paused project
    def _undelivered(self, P, tid: str) -> dict:
        """A result that was read while the project was paused and waits for its session."""
        t = self.store.task(P.id, tid) or {}
        if t.get("state") != S.IMPLEMENTING:
            return {}                    # nobody will fetch it: it holds nothing (abort drops it)
        und = (t.get("data") or {}).get(UNDELIVERED)
        return und if isinstance(und, dict) and und.get("text") else {}

    def while_paused(self, P, t: dict, s=None) -> None:
        """The project is paused and the session is idle: a run the session asked for, and
        that is under way, is still read. When it is over its lines are committed, its slot is
        given back as after any run, and the result waits for the session until the project
        goes on (v0.181.389: a finished run kept its Studio slot for as long as the pause
        lasted). Nothing is started and no prompt is sent. Never raises."""
        try:
            run = self._d(P, t["task_id"]).get("run")
            if run and not (run.get("auto") or run.get("cli") or run.get("track")):
                self._poll(P, t, s, run)
        except Exception as e:                                    # noqa: BLE001
            try:
                self.c.log(f"{P.id}/{t.get('task_id')}: the run was not read while paused: "
                           f"{type(e).__name__}: {e}")
            except Exception:                                     # noqa: BLE001
                pass

    # ---------------------------------------------------------------- session requests
    def on_request(self, P, t: dict, s, req: dict) -> bool:
        """An idle session asked for the scripted Studio half. True = handled (the run
        started or waits for Studio, or the session was told its block was malformed)."""
        tid = t["task_id"]
        sid = t.get("session_id") or ""
        req = dict(req)
        key = req.pop("_key", "")
        if key:
            d = self._d(P, tid)
            d["req_key"] = key
            self._save(P, tid, d)
        if req.get("error"):
            text = (f"## Scripted Studio gate: your STUDIO_GATE block was refused\n"
                    f"{req['error']}\nEnd your turn with one corrected block, e.g.\n"
                    f"```STUDIO_GATE\n{{\"suites\": \"S51\", \"regression\": \"none\", "
                    f"\"tier\": \"A\", \"rerun\": \"failed\"}}\n```\n")
            if req.get("kind") == "bots":
                text = (f"## Scripted bot matches: your BOT_MATCHES block was refused\n"
                        f"{req['error']}\nEnd your turn with one corrected block, e.g.\n"
                        f"{BOT_EXAMPLE}\n")
            key = "studio-calls:bad:" + hashlib.sha1(req["error"].encode()).hexdigest()[:10]
            if sid and self.store.op(f"deliver:{P.id}:{tid}:{sid}:{key}"):
                return False                          # same malformed block again: normal path
            if s is not None:
                self.c._memory_notes(P, t, s)         # no run follows: nothing to wait for
            return self._prompt(P, t, text, key)
        try:
            head = P.ws.head()
        except Exception:                                         # noqa: BLE001
            head = ""
        d = self._d(P, tid)
        d["pending"] = {"req": req, "session_id": sid, "head": head, "ts": time.time()}
        self._save(P, tid, d)
        self.store.event(P.id, tid, "studio_calls_requested", session_id=sid,
                         detail={"request": _brief(req), "head": head})
        self.tick(P, self.store.task(P.id, tid), s)
        return True

    def tick(self, P, t: dict, s=None) -> Optional[dict]:
        """One step of this task's scripted run: start a pending one, else poll the
        running one (consumed when done). Returns the outcome once consumed."""
        tid = t["task_id"]
        d = self._d(P, tid)
        und = self._undelivered(P, tid)
        if und and not d.get("run"):
            # a result read while the project was paused: its session gets it now, once
            if self.c._held(P, t, "scripted Studio gate result"):
                return None
            sid = t.get("session_id") or ""
            if und.get("session") != sid:
                self.store.merge_data(P.id, tid, **{UNDELIVERED: None})     # not this session's
                return None
            key = str(und.get("key") or "studio-calls:waited")
            sent, why = False, ""
            try:
                # (the engine's own send, not _prompt: a pause that lands right now must not
                # store the text a second time and then have it cleared here)
                sent = bool(self.c._prompt_primary(P, t, str(und["text"]), key))
            except Exception as e:                                # noqa: BLE001
                why = f"{type(e).__name__}: {e}"[:300]
            # a send that was journaled counts as made, also when this process could not see its
            # end (a crash during the send, a store that was busy after it): the engine never
            # sends a journaled prompt twice, and the session's turn is read as usual. A send
            # that did not happen leaves no journal row and is tried again.
            if sent or self.store.op(f"deliver:{P.id}:{tid}:{sid}:{key}"):
                self.store.merge_data(P.id, tid, **{UNDELIVERED: None})
            elif self.clock() - float(und.get("since") or self.clock()) > UNDELIVERED_MAX_S:
                # it could not be sent for a week: dropped, and said
                self.store.merge_data(P.id, tid, **{UNDELIVERED: None})
                self.store.event(P.id, tid, "warning", session_id=sid, detail={
                    "studio_calls": "a result that waited out a pause could not be sent for a "
                                    "week and was dropped"})
            elif why and not und.get("warned"):
                # said once, then tried again at every look
                self.store.merge_data(P.id, tid, **{UNDELIVERED: {**und, "warned": True}})
                self.store.event(P.id, tid, "warning", session_id=sid, detail={
                    "studio_calls": f"a result that waited out a pause could not be sent yet ({why}); "
                                    "it is tried again"})
            return None
        if d.get("run"):
            return self._poll(P, t, s, d["run"])
        if d.get("pending"):
            if GF.sync_waits(self.c, P, d["pending"]):
                self.c._note(P, t, "scripted Studio gate waits: Studio's scripts were not HEAD's; it "
                                   "was repaired and the gate starts again soon")
                return None
            self._start(P, t, d["pending"])
            pend = self._d(P, tid).get("pending") or {}
            if pend.get("again") and self.clock() - float(pend["again"].get("since") or 0) > GF.AGAIN_WAIT_S \
                    and not self.c._held(P, t, "scripted Studio gate start"):
                return self._first_counts(P, t, pend, "Studio was not free for it")
        return None

    # ---------------------------------------------------------------- start
    def _files(self, P, t: dict, head: str) -> list:
        """The task's changed files. GitError when git gives no list (v0.181.372: an empty one
        read as "nothing changed")."""
        base = (t.get("data") or {}).get("task_base") or t.get("base_sha") or ""
        files = [f for f in P.ws.changed_files(base, head)
                 if not f.replace("\\", "/").startswith("docs/")] if base else []
        files = [f.replace("\\", "/") for f in files if PATH_RE.fullmatch(f.replace("\\", "/"))]
        # 2026-11-01 MV2-CL1: AS-P8 worked in the main checkout between MV2-CL1's sessions;
        # base..HEAD then held AS-P8's 150 assets/exports paths, the gate tested them and the
        # sprint stopped ("files another sprint is modifying"). The gate tests this task's own
        # files: the ones its plan scope covers (scope grants included).
        scope = _task_scope(P, t.get("task_id") or "")
        if scope:
            files = [f for f in files if _in_scope(f, scope)]
        # 2026-10-30 19:08 MV2-11: base..HEAD held 1381 paths (other sprints' merged
        # assets/exports/*.fbx); sorted and capped at 200 they were all exports, so PRE-PLAY
        # had no Studio-loaded file to verify ("no hash map for the files under test") and
        # the gate looped as a stale-Rojo stop. Studio-loaded files go first.
        files = sorted(files, key=_studio_rank)[:MAX_GATE_FILES]
        # 2026-11-03 PT-3: its only in-scope changes were four PNGs (owner concept art a
        # Lead repair committed); PRE-PLAY had no Luau file to hash ("no hash map for the
        # files under test") and the run stopped as stale Rojo. Without a Luau file the
        # gate also verifies the default ones.
        if files and not any(_studio_rank(f) == 0 for f in files):
            files = list(DEFAULT_FILES) + [f for f in files if f not in DEFAULT_FILES]
            files = files[:MAX_GATE_FILES]
        return files or list(DEFAULT_FILES)

    def _asked(self, P, t: dict, head: str, files: list, tier: str, track: bool) -> tuple:
        """(files, tier) of a run a session asked for. v0.181.370: its own list only adds to
        the files the sprint changed, and its tier can only be the stricter one: a short list
        left a changed module unchecked, and tier C (no code changed) needs no boot and no
        suite. A track's merge batch brings its own list and tier."""
        own = self._files(P, t, head)
        if track:
            return files or own, tier
        if files:
            files = sorted(dict.fromkeys(own + files), key=_studio_rank)[:MAX_GATE_FILES]
        # from the whole change, not the list above (cut to the sprint's scope and a length);
        # what git cannot say counts as code
        base = (t.get("data") or {}).get("task_base") or t.get("base_sha") or ""
        try:
            code = not base or any(str(f).replace("\\", "/").startswith(("src/", "tests/"))
                                   for f in P.ws.changed_files(base, head))
        except Exception:                                         # noqa: BLE001
            code = True
        want = min(str(tier or "A").upper(), self._tier(P, t["task_id"]) or "A")
        if want == "C" and code:
            want = "A"
        return files or own, want

    def _studio_lock_free(self, P, t: dict) -> bool:
        """AU's studio.lock: free, or this task's own idle session left it behind (the
        coordinator releases that); held by anyone else -> wait."""
        tid = t["task_id"]
        try:
            SG = _sg()
            lf = _lock_file(P)
            line = SG.studio_lock_read(lf)
        except Exception:                                         # noqa: BLE001
            return True
        if not line:
            return True
        parts = line.split()
        if len(parts) > 2 and parts[2] == tid:
            if parts[0] == SG.STUDIO_LOCK_OWNER:
                # an earlier scripted run's lock: stale unless its runner still lives
                if SG.lock_holder(P.profile.workspace) is None and SG.studio_lock_release(
                        tid, path=lf):
                    return True
                self.c._note(P, t, f"scripted Studio gate waits for a running studio_gate "
                                   f"({line[:120]})")
                return False
            # 2026-11-13 BOT-1: the idle session's bot match was still playing; the gate
            # deleted the lock and its playtest failed "Playtest already running"
            if playtest_keeps_lock(self.c, P, tid, line):
                self.c._note(P, t, f"scripted Studio gate waits for studio.lock: a playtest "
                                   f"is in flight in Studio ({line[:120]})")
                return False
            try:
                os.remove(SG.studio_lock_path(lf))
            except OSError:
                return False
            self.store.event(P.id, tid, "studio_calls_lock_released",
                             detail={"line": line[:300], "why": "left behind by this task's "
                                                                "idle session"})
            return True
        self.c._note(P, t, f"scripted Studio gate waits for studio.lock ({line[:120]})")
        return False

    def _bot_budgets(self, P, req: dict) -> tuple:
        """(minutes per run, minutes for the block): the request's, else [studio_calls]
        bot_run_budget_minutes and runs x (run + 10); bot_block_budget_minutes caps a block."""
        s = settings(P)
        run_min = float(req.get("run_minutes") or s.get("bot_run_budget_minutes") or 75)
        want = float(req.get("block_minutes") or 0) or len(req.get("runs") or []) * (run_min + 10)
        return run_min, min(want, float(s.get("bot_block_budget_minutes") or 600))

    def _bots_args(self, P, tid: str, req: dict, run_id: str) -> list:
        s = settings(P)
        run_min, block_min = self._bot_budgets(P, req)
        runs = base64.urlsafe_b64encode(json.dumps(
            req.get("runs") or [], separators=(",", ":")).encode("utf-8")).decode("ascii")
        return ["bots", "--repo", P.profile.workspace, "--sprint", tid, "--run-id", run_id,
                "--runs", runs, "--files", ",".join(req.get("files") or []),
                "--runner", s["runner_module"], "--call-timeout", str(s["call_timeout_seconds"]),
                "--run-min", f"{run_min:g}", "--block-min", f"{block_min:g}"]

    def _limit_s(self, P, req: dict) -> int:
        if req.get("kind") == "bots":
            return int((self._bot_budgets(P, req)[1] + 15) * 60)
        s = settings(P)
        budget = int(s["full_run_budget_minutes"] if req.get("regression") == "full"
                      else s["run_budget_minutes"])
        # v0.181.345: a slot's checkout past the usual 10 minutes (a Windows slot's may wait
        # out a Studio update: 35) counts on top of the 15 minutes' slack
        slot = self._slot(P) if req.get("kind") != "bots" else None
        extra = max(0, int((slot or {}).get("checkout_timeout_s") or 600) - 600) // 60
        return (int(s["host_timeout_minutes"]) + budget + 15 + extra) * 60

    def _command(self, P, tid: str, req: dict, files: list, run_id: str, tier: str,
                 head: str = "") -> list:
        return self._wrapped(P, tid, self._bots_args(P, tid, req, run_id)
                             if req.get("kind") == "bots" else
                             self._pipeline_args(P, tid, req, files, run_id, tier), head)

    def walk_command(self, P, tid: str, run_id: str, reset: str, minutes: float,
                     head: str) -> tuple:
        """The player walk's runner (walk.py): (command, environment, folder, Popen keywords)."""
        from . import walk
        s, slot = settings(P), self._slot(P)
        cmd = self._wrapped(P, tid, [
            "walk", "--repo", P.profile.workspace, "--sprint", tid, "--run-id", run_id,
            "--reset", reset, "--max-min", f"{minutes + walk.SPARE_MIN:g}", "--runner", s["runner_module"],
            "--call-timeout", str(s["call_timeout_seconds"])], head)
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "FOUNDRY_GATE_RUN_ID": run_id,
               "PYTHONPATH": ROUTER_ROOT + (os.pathsep + os.environ["PYTHONPATH"]
                                            if os.environ.get("PYTHONPATH") else "")}
        if slot is not None:
            env.update({"FOUNDRY_SLOT_PROJECT": P.id, **slot_place_env(P, slot),
                        **slot_account_env(P, slot), **slot_history_env(self.c, P, slot),
                        **slot_tools_env(P, slot), **slot_evidence_env(P, slot)})
        kw = ({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _NO_WINDOW}
              if _plat.is_windows() else {"start_new_session": True})
        return cmd, env, ROUTER_ROOT, kw

    def _wrapped(self, P, tid: str, args: list, head: str = "") -> list:
        """studio_calls' arguments as the command that runs them: here, or inside the slot."""
        slot = self._slot(P)
        if slot is not None:
            # 2026-10-31: a slot-bound track's gate runs inside the slot (checkout -> pipeline
            # -> outputs copied back into the worktree)
            from . import slots
            # 2026-11-14 item 24b: one Lune cache folder per lane on the slot (home volume)
            kw = {"lune_cache": True} if settings(P).get("shared_lune_cache") is True else {}
            # Distributed Foundry phase c: a lane whose worktree is on this slot also gets the
            # outputs in that worktree (P.profile.workspace is its read mirror here)
            lane_wt = str(getattr(P.profile, "__dict__", {}).get("remote_workspace") or "")
            if lane_wt:
                kw["lane_worktree"] = lane_wt
            # v0.181.329 (plan 11 R1): a slot pushes too when the project does (mcp_push);
            # rojo and manual keep the slot's own Rojo (nothing is added: AU is unchanged)
            from foundry_automation.studio_sync import mode_of
            if mode_of(P.profile) == "mcp_push":
                kw["sync"] = "mcp_push"
            return slots.wrap_pipeline(slot, args, P.profile.workspace, tid, head or P.ws.head(),
                                       **kw)
        # v0.181.299: the workstation's Studio follows [animaluprising] studio_sync; rojo adds
        # nothing, so the command is unchanged
        from foundry_automation.studio_sync import mode_of
        sync = mode_of(P.profile)
        if sync != "rojo":
            args = args + ["--sync", sync]
        flags = game_flags(P)
        if flags:                        # v0.181.304: none set (AU today) = no argument
            args = args + ["--game-flags", json.dumps(flags)]
        return _module_cmd(settings(P)["pipeline_module"]) + args

    def _pipeline_args(self, P, tid: str, req: dict, files: list, run_id: str, tier: str) -> list:
        s = settings(P)
        budget = (s["full_run_budget_minutes"] if req.get("regression") == "full"
                  else s["run_budget_minutes"])
        return (["pipeline", "--repo", P.profile.workspace, "--sprint", tid, "--run-id", run_id,
                   "--files", ",".join(files), "--suites", ",".join(req.get("suites") or []),
                   "--regression", req.get("regression") or "none", "--tier", tier,
                   "--rerun", req.get("rerun") or "failed", "--runner", s["runner_module"],
                   "--call-timeout", str(s["call_timeout_seconds"]),
                   "--group-min", str(s["group_budget_minutes"]),
                   "--budget-min", str(budget),
                   "--host-timeout-min", str(s["host_timeout_minutes"])])

    def _spawn(self, cmd: list, log: str, run_id: str, extra_env: Optional[dict] = None,
               results: str = "none"):
        env = dict(os.environ)
        env.update(extra_env or {})      # reaches gate.ps1 and the `lune` it starts (item 24)
        env[GR.ENV] = results            # v0.181.370: the stored results it may use
        env["PYTHONPATH"] = ROUTER_ROOT + (os.pathsep + env["PYTHONPATH"]
                                           if env.get("PYTHONPATH") else "")
        env["FOUNDRY_GATE_RUN_ID"] = run_id
        env["PYTHONIOENCODING"] = "utf-8"
        if _plat.is_windows():
            kw = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _NO_WINDOW}
        else:
            kw = {"start_new_session": True}    # its own group: _kill_tree ends it, never us
        with open(log, "w", encoding="utf-8") as lf:
            lf.write("$ " + " ".join(cmd) + "\n")
            lf.flush()
            return subprocess.Popen(cmd, cwd=ROUTER_ROOT, stdout=lf, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env, **kw)

    def _run_locks(self, P) -> list:
        locks = list(dict.fromkeys(self.c._workspace_locks(P) + self.c._session_locks(P)))
        # 2026-11-01: a Studio gate drives Studio, never Blender. With no task given,
        # _session_locks named the pool's first unit (`blender`), so every slot track's gate
        # waited for whichever sprint held that one unit (AS-E10, F04, F17, F19 behind AS-F30)
        locks = [x for x in locks if str(x).split("#", 1)[0] != "blender"]
        slot = self._slot(P)
        if slot is not None:
            # a slot-bound track's run drives the slot's Studio, never the workstation's
            from . import slots
            locks = [x for x in locks if not str(x).startswith("studio:")] + [slots.lock_name(slot)]
        return locks

    def _preflight(self, P, t: dict) -> bool:
        """[studio_calls] gate_preflight (workstation only; a slot has no such check): a Studio
        with the TEST place is connected and no playtest runs. False = do not spawn; the
        pending request stays, no attempt is used and no verdict is written, the next tick
        asks again (at most every PREFLIGHT_EVERY_S). A leftover playtest is stopped the way
        a killed run's is (_stop_playtest). An unknown answer or a probe error starts the gate
        as before. 2026-11-14 item 24 (see PREFLIGHT_EVERY_S)."""
        if not settings(P).get("gate_preflight"):
            return True
        tid, key, now = t["task_id"], (P.id, t["task_id"]), self.clock()
        st = self._pf.get(key)
        if st and now < st["next"]:
            return False
        try:
            verdict, why = _sg().studio_preflight(gate_place())
        except Exception:                                         # noqa: BLE001
            verdict, why = "unknown", ""
        if verdict not in ("no_studio", "play"):
            self._pf.pop(key, None)
            return True
        st = self._pf.setdefault(key, {"since": now, "why": "", "next": 0.0})
        if now - st["since"] >= PREFLIGHT_MAX_WAIT_S:
            self._pf.pop(key, None)
            self.store.event(P.id, tid, "studio_calls_preflight_gave_up",
                             detail={"why": why[:300], "waited_s": int(now - st["since"])})
            return True
        st["next"] = now + PREFLIGHT_EVERY_S
        if verdict == "play":
            self._stop_playtest(P, tid)
        if st["why"] != why:
            st["why"] = why
            self.store.event(P.id, tid, "studio_calls_preflight_wait",
                             detail={"why": why[:300], "verdict": verdict})
        self.c._note(P, t, f"scripted Studio gate waits (pre-flight): {why[:200]}")
        return False

    def _lane_tip(self, P, t: dict) -> str:
        """The lane's tip, fetched here now (a forced lane fetch, at most one try a minute while
        it fails), or "" when it is not here: the gate then waits and is asked again; it never
        pushes a commit this machine does not have."""
        tm = self.c.tracks
        main = tm.main_of(P)
        name = str(getattr(P.profile, "__dict__", {}).get("track") or "")
        row = tm.store.track(main.id, name) if name else None
        try:
            out = tm.lane_fetch(main, row, force=True, retry_gap=60) if row else {}
        except Exception as e:                                    # noqa: BLE001
            out = {"ok": False, "detail": f"{type(e).__name__}: {e}"[:300]}
        if out.get("ok") and out.get("tip"):
            return str(out["tip"])
        self.c._note(P, t, "scripted Studio gate waits: the lane's last commits are not here "
                           f"yet ({str(out.get('detail') or 'no lane row')[:200]})")
        return ""

    def _refused(self, P, t: dict, pend: dict, why: str) -> bool:
        """A run that cannot start: its request ends as an ERROR with the reason."""
        tid = t["task_id"]
        if pend.get("again"):
            self._first_counts(P, t, pend, why)
            return False
        d = self._d(P, tid)
        d.pop("pending", None)
        why = f"the scripted Studio gate could not start: {why}"[:900]
        # a run id of its own each time: the merge batch and `studio-calls run` tell a new
        # result from the last by it (an empty one read as "never started": a loop)
        run_id = f"{tid}-refused-{secrets.token_hex(6)}"
        if pend.get("cli") or pend.get("track"):
            d["last"] = {"result": "ERROR", "error": why, "stage": "start",
                         "run_id": run_id, "head": ""}
            self._save(P, tid, d)
            return False
        self._save(P, tid, d)
        self._tooling(P, t, None, {"run_id": run_id}, why)
        return False

    def _start(self, P, t: dict, pend: dict) -> bool:
        tid = t["task_id"]
        if self.c._held(P, t, "scripted Studio gate start"):
            return False
        sl = self._slot(P)
        from . import slots as _SL
        why = _SL.studio_refusal(sl)
        if why:
            # v0.181.343 (D49 W1): a Windows slot has no Studio gate yet. Binding a track to one
            # is refused; a lane on one, a slot made Windows later or [studio] main_slot gets
            # here: the gate does not start, before any lock is taken, and says why (as a gate
            # that could not start does: the task stops BLOCKED with the reason)
            return self._refused(P, t, pend, why)
        # a track's merge Studio batch runs under the track's Studio lease (it holds the
        # same rows), so it takes no task locks of its own
        # 2026-10-28 UI-SKIN2: the run writes docs/progress/<ID>_* into the main checkout and
        # needs HEAD to hold still, so it also takes the checkout (another main sprint's
        # clean checks failed on AS-P5's half-written gate files)
        if not pend.get("track") and self.c._acquire(P, t, self._run_locks(P)):
            return False                          # another task holds Studio: wait
        # the workstation's studio.lock says nothing about a slot (each slot has its own)
        if self._slot(P) is None:
            from . import studio_reserve
            why = studio_reserve.blocks(self.c, P)
            if why:
                self.c._note(P, t, f"scripted Studio gate waits: {why}")
                return False
        if sl is not None and (sl.get("signin_id") or sl.get("roblox_user")):
            # v0.181.324: a slot that changed users runs no gate before the new owner's sign-in
            # v0.181.371: nor one whose recorded account was not the one signed in
            from . import slot_pool as SP
            tm = getattr(self.c, "tracks", None)
            main = tm.main_of(P) if tm is not None else P
            why = SP.account_block(self.c.store, main.id, str(sl.get("id") or ""), sl)
            if why:
                self.c._note(P, t, f"scripted Studio gate waits: {why}")
                return False
        if self._slot(P) is None and not self._studio_lock_free(P, t):
            return False
        if self._slot(P) is None and not self._preflight(P, t):
            return False
        head = P.ws.head()
        if self._slot(P) is not None and str(getattr(P.profile, "__dict__", {})
                                               .get("lane_host") or ""):
            # Distributed Foundry: a lane on a slot pushes its commit to the slot's game copy
            # from its read mirror here, so that commit must be here first (2026-11-27 review:
            # it pushed the slot's HEAD, which the mirror may not have had yet)
            head = self._lane_tip(P, t)
            if not head:
                return False                      # the request stays: asked again next tick
        req = dict(pend.get("req") or {})
        tier = req.get("tier") or self._tier(P, tid)
        bots = req.get("kind") == "bots"
        files = list(req.get("files") or [])
        if not bots:
            try:
                files, tier = self._asked(P, t, head, files, tier, bool(pend.get("track")))
            except GitError as e:
                return self._refused(P, t, pend, f"git gave no list of the changed files: {e}")
        run_id = f"{tid}-{'bots' if bots else 'calls'}-{head[:12]}-{secrets.token_hex(6)}"
        log = os.path.join(evidence_dir(self.c.state_dir, P.id, tid, head), "studio_calls.log")
        cmd = self._command(P, tid, req, files, run_id, tier, head)
        with_pipeline = os.path.join(self._gate_dir(P, tid), PIPELINE_FILE)
        try:
            os.remove(with_pipeline)                 # never read an older run's record
        except OSError:
            pass
        try:
            # a slot gate names its project: the slot refuses it when it serves another
            # (v0.181.308, the router's Assign to)
            env = ({"FOUNDRY_SLOT_PROJECT": P.id} if self._slot(P) is not None
                   else shared_lune_env(P.profile, self.c.state_dir))
            if self._slot(P) is not None:
                env.update(slot_place_env(P, self._slot(P)))
                env.update(slot_account_env(P, self._slot(P)))
                env.update(slot_history_env(self.c, P, self._slot(P)))
                env.update(slot_tools_env(P, self._slot(P)))
                env.update(slot_evidence_env(P, self._slot(P)))
            # v0.181.370: the stored results this run may use (gate_results.py)
            proc = self._spawn(cmd, log, run_id, env,
                               results=GR.allowed(self.store, P, tid, slot=self._slot(P) is not None))
        except OSError as e:
            if pend.get("again"):
                self._first_counts(P, t, pend, str(e))
                return False
            d = self._d(P, tid)
            d.pop("pending", None)
            why = f"the scripted Studio gate could not start: {e}"
            if pend.get("cli") or pend.get("track"):
                d["last"] = {"result": "ERROR", "error": why, "stage": "start", "run_id": run_id,
                             "head": head}
                self._save(P, tid, d)
                return False
            self._save(P, tid, d)
            self._tooling(P, t, None, {"head": head, "run_id": run_id}, why)
            return False
        self._procs[(P.id, tid)] = proc
        d = self._d(P, tid)
        d.pop("pending", None)
        d["run"] = {"run_id": run_id, "head": head, "pid": proc.pid, "log": log,
                    "started": self.clock(), "wall": time.time(), "req": req, "tier": tier,
                    "files": files[:60], "session_id": pend.get("session_id") or "",
                    "auto": bool(pend.get("auto")), "cli": bool(pend.get("cli")),
                    "track": str(pend.get("track") or ""),
                    "limit_s": self._limit_s(P, req), "cmd": [str(x)[:200] for x in cmd[:24]],
                    "signed": self._slot(P) is not None or not settings(P)[
                        "pipeline_module"].strip().endswith(".py"),
                    "slot": self._slot(P) is not None,
                    **{k: pend[k] for k in ("again", "sync_tries") if pend.get(k)}}
        d["runs"] = int(d.get("runs") or 0) + 1
        self._save(P, tid, d)
        self.store.event(P.id, tid, "studio_calls_started", session_id=pend.get("session_id") or "",
                         detail={"head": head, "pid": proc.pid, "run_id": run_id, "log": log,
                                 "request": _brief(req), "files": files[:40]})
        self.c._note(P, t, f"scripted bot matches started at {head[:12]} "
                           f"({len(req.get('runs') or [])} run(s))" if bots else
                     f"scripted Studio gate started at {head[:12]} "
                     f"({req.get('regression')}; suites {','.join(req.get('suites') or []) or '-'})")
        return True

    # ---------------------------------------------------------------- poll / kill
    def _pipeline(self, P, tid: str, run: dict) -> Optional[dict]:
        """This run's record. One that says it is done counts when the pipeline printed it
        (v0.181.370, gate_results.vouched): the folder is the sprint's too."""
        pj = _read_json(os.path.join(self._gate_dir(P, tid), PIPELINE_FILE))
        if not pj or pj.get("run_id") != run.get("run_id"):
            return None
        if pj.get("phase") == "done" and run.get("signed"):
            proc = self._procs.get((P.id, tid))
            ended = proc.poll() is not None if proc is not None else not (
                run.get("pid") and pid_alive(run["pid"]))
            if not GR.vouched(run, pj, ended):
                return None
        return pj

    def _log_tail(self, run: dict, n: int = 600) -> str:
        try:
            with open(run.get("log") or "", encoding="utf-8", errors="replace") as f:
                return f.read()[-n:].strip()
        except OSError:
            return ""

    def _poll(self, P, t: dict, s, run: dict) -> Optional[dict]:
        tid = t["task_id"]
        pj = self._pipeline(P, tid, run)
        if pj and pj.get("phase") == "done":
            return self._consume(P, t, s, run, pj)
        proc = self._procs.get((P.id, tid))
        if proc is not None and proc.poll() is not None:
            for _ in range(10):              # a read racing the final os.replace (Windows)
                pj = self._pipeline(P, tid, run)
                if pj and pj.get("phase") == "done":
                    return self._consume(P, t, s, run, pj)
                time.sleep(0.1)
            return self._consume(P, t, s, run, {
                "result": "ERROR", "stage": (pj or {}).get("phase") or "start",
                "error": f"the pipeline exited with code {proc.returncode} without a result; log "
                         f"{run.get('log')}: {self._log_tail(run)}"})
        if proc is None and run.get("pid") and not pid_alive(run["pid"]):
            pj = self._pipeline(P, tid, run)
            if pj and pj.get("phase") == "done":
                return self._consume(P, t, s, run, pj)
            st = _read_json(os.path.join(self._gate_dir(P, tid), "status.json")) or {}
            if st.get("playing"):
                self._stop_playtest(P, tid)
            self._release_runner_lock(tid, P)
            return self._consume(P, t, s, run, {
                "result": "ERROR", "stage": (pj or {}).get("phase") or "unknown",
                "error": f"the pipeline (pid {run.get('pid')}) is gone without a result; log "
                         f"{run.get('log')}: {self._log_tail(run, 400)}"})
        elapsed = self.clock() - float(run.get("started") or self.clock())
        limit = float(run.get("limit_s") or self._limit_s(P, run.get("req") or {}))
        st = _read_json(os.path.join(self._gate_dir(P, tid), "status.json")) or {}
        if elapsed > limit:
            self._kill(P, tid, run, "timeout")
            return self._consume(P, t, s, run, {
                "result": "ERROR", "stage": (pj or {}).get("phase") or "unknown",
                "error": f"the scripted Studio gate did not finish within {int(limit // 60)} "
                         f"minutes (phase {(pj or {}).get('phase')}, {st.get('phase')} "
                         f"{st.get('progress') or ''}); it was stopped"})
        stale = float(settings(P)["stale_status_minutes"]) * 60
        # 2026-11-13: a bots block too. Its runner rewrites status.json at every Status()
        # poll (45 s), so a 45-minute match never looks stale; a runner that hangs does.
        live = (pj or {}).get("phase")
        if live in ("calls", "bots") and st.get("mode") == live \
                and st.get("phase") != "done" and stale > 0:
            upd = float(st.get("updated") or 0)
            if upd and time.time() - upd > stale and pid_alive(st.get("pid")):
                self._kill(P, tid, run, "stale")
                return self._consume(P, t, s, run, {
                    "result": "ERROR", "stage": live,
                    "error": f"no CALL progress for {int(stale // 60)} min (status.json phase "
                             f"{st.get('phase')} {st.get('progress') or ''}: a modal dialog, a "
                             f"hung plugin?); the runner was stopped"})
        self.c._note(P, t, f"scripted Studio gate at {run['head'][:12]}: "
                           f"{(pj or {}).get('phase') or 'starting'}"
                           + (f" / {st.get('phase')} {st.get('progress') or ''}"
                              if live in ("calls", "bots") else "")
                           + f", {int(elapsed // 60)}:{int(elapsed % 60):02d} of "
                             f"{int(limit // 60)} min")
        return None

    def _release_runner_lock(self, tid: str, P=None) -> None:
        try:                                      # only a studio.lock naming studio_gate + tid
            _sg().studio_lock_release(tid, path=_lock_file(P) if P is not None else "")
        except Exception:                                         # noqa: BLE001
            pass

    def _stop_playtest(self, P, tid: str) -> None:
        mod = str(settings(P)["runner_module"]).strip()
        if mod.endswith(".py"):
            return
        slot = self._slot(P)
        if slot is not None:
            # never the workstation's Studio: stop the playtest inside the slot
            try:
                from . import slots
                subprocess.Popen(
                    slots.exec_argv(slot, ["bash", "-lc",
                                           slots.guard_sh(P.id, slot)  # v0.181.337 (D44)
                                           + slots.mcp_env(slot)       # v0.181.344 (D58)
                                           + f"cd {slot['repo']} && PYTHONPATH={slot['foundry']} "
                                           f"{slots.slot_python(slot)} -m {mod} "
                                           f"--repo {slot['repo']} stop-playtest"]),
                    cwd=ROUTER_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            except OSError as e:
                self.store.event(P.id, tid, "warning", detail={"studio_calls": f"slot stop-playtest: {e}"[:300]})
            return
        try:
            subprocess.Popen(_module_cmd(mod) + ["--repo", P.profile.workspace] + game_flags(P)
                             + ["stop-playtest"],
                             cwd=ROUTER_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except OSError as e:
            self.store.event(P.id, tid, "warning", detail={"studio_calls": f"stop-playtest: {e}"[:300]})

    def _kill(self, P, tid: str, run: dict, why: str) -> None:
        """Stop the pipeline AND its tree (runner, MCP children), then a playtest it left
        running (best effort) and the studio.lock it held."""
        proc = self._procs.pop((P.id, tid), None)
        st = _read_json(os.path.join(self._gate_dir(P, tid), "status.json")) or {}
        try:
            if proc is not None and proc.poll() is None:
                _kill_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            elif proc is None and run.get("pid") and pid_alive(run["pid"]):
                # after a restart only the pipeline's own file can confirm the pid is still our
                # pipeline (as fast_lane does with status.json; v0.181.364: a reused pid that
                # leads its own group would have that group ended). The recorded pid is the
                # pipeline's, or on Windows the venv launcher's, its parent
                pj = _read_json(os.path.join(self._gate_dir(P, tid), PIPELINE_FILE)) or {}
                rp = str(run["pid"])
                if rp in (str(pj.get("pid")), str(pj.get("ppid"))) and pj.get("phase") != "done" \
                        and rp != str(os.getpid()):
                    _kill_tree(int(run["pid"]))
        except Exception as e:                                    # noqa: BLE001
            self.store.event(P.id, tid, "warning", detail={"studio_calls": f"kill: {e}"[:300]})
        slot = self._slot(P)
        if slot is not None:
            # killing the host wrapper leaves the in-container pipeline running: stop it too
            from . import slots
            slots.stop(slot, P.id)
        if st.get("playing") or slot is not None:
            self._stop_playtest(P, tid)
        self._release_runner_lock(tid, P)
        self.store.event(P.id, tid, "studio_calls_stopped", detail={
            "head": run.get("head"), "pid": run.get("pid"), "reason": why[:300],
            "playtest_stop": bool(st.get("playing"))})

    def abort(self, P, tid: str, why: str) -> None:
        """The task was cancelled: stop its run (best effort) and forget a pending one."""
        d = self._d(P, tid)
        if d.get("run"):
            self._kill(P, tid, d["run"], why)
        if d.get("run") or d.get("pending"):
            d.pop("run", None)
            d.pop("pending", None)
            self._save(P, tid, d)
        try:
            if ((self.store.task(P.id, tid) or {}).get("data") or {}).get(UNDELIVERED):
                self.store.merge_data(P.id, tid, **{UNDELIVERED: None})    # a result that waited
        except Exception:                                         # noqa: BLE001
            pass

    # ---------------------------------------------------------------- consume
    def _calls_verdict(self, P, tid: str, run: dict, pj: Optional[dict] = None) -> Optional[dict]:
        """The Studio half's result of this run. With the pipeline's record `pj`: at the commit it
        ended on (a commit of notes only may have landed meanwhile) and with the content it saw."""
        head = str((pj or {}).get("head") or run.get("calls_head") or run["head"])
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            head = run["head"]
        v = _read_json(os.path.join(self._gate_dir(P, tid), f"{head[:12]}.calls.json"))
        want = str((pj or run).get("calls_digest") or "")
        if v and v.get("run_id") == run.get("run_id") and v.get("head") == head \
                and v.get("mode") == "calls" and (not want or GR.digest(v) == want):
            return v
        return None

    def _lines_sha(self, P, tid: str) -> str:
        p = os.path.join(P.profile.workspace, "docs", "progress", f"{tid}_studio_lines.txt")
        try:
            with open(p, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        except OSError:
            return ""

    def _finish_block(self, P, tid: str) -> str:
        """The evidence log from the last host-half `GATE RUN` line of this sprint to its
        end: `PASS: GATE HEAD`, the pasted lines and -Finish's `GATE <ID> PASS|FAIL`."""
        p = os.path.join(P.profile.workspace, "docs", "progress", f"{tid}_EVIDENCE_RAW.log")
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return ""
        start = max((i for i, ln in enumerate(lines)
                     if ln.startswith(f"GATE RUN sprint={tid} ")), default=-1)
        return "\n".join(lines[start:]) if start >= 0 else ""

    def _record(self, P, t: dict, run: dict, pj: dict, v: Optional[dict], lines_sha: str) -> int:
        """Verified ledger records from the run's own output (adapter parsing), bound to
        the PRE-PLAY runtime identity and the gate HEAD ([lifecycle] evidence on)."""
        if not v or not self.c._lc(P, "evidence"):
            return 0
        classify = getattr(P.adapter, "classify_tool_result", None)
        ident_fn = getattr(P.adapter, "runtime_identity", None)
        if not callable(classify):
            return 0
        tid, head = t["task_id"], run["head"]
        ev = v.get("evidence") or {}
        boot_text = (ev.get("verify_pre") or "") + "\n" + (ev.get("boot") or "")
        n = [0]

        def rec():
            ident = ident_fn(boot_text) if callable(ident_fn) else None
            rid = ""
            if ident:
                ident = dict(ident, gate_head=head, kind=ident.get("kind") or "studio")
                rid = self.c.ledger._runtime(P, "", ident)
            prov = {"executor": "studio_gate", "run_id": run["run_id"], "lines_sha256": lines_sha,
                    "lines_file": f"docs/progress/{tid}_studio_lines.txt",
                    "calls_json": f"{GATE_DIR}/{tid}/{head[:12]}.calls.json",
                    "gate_head": head, "pipeline_result": pj.get("result"),
                    "finish_line": pj.get("finish_line") or "", "counts": v.get("counts")}
            # 2026-10-29 AS-P5: a check's own playtest capture ("CAPTURE <path> runtime=...")
            # is in its CALL output; without this section the plan's capture never had a
            # fresh record bound to the run's runtime
            calls_text = "\n".join(str(x) for _, x in sorted(
                (v.get("raw_results") or {}).items(), key=lambda kv: str(kv[0])))
            sections = (("boot+verify", boot_text, ("boot", "runtime")),
                        ("tally", ev.get("tally") or "", ("suite",)),
                        ("captures", calls_text, ("capture",)),
                        ("finish", self._finish_block(P, tid), ("gate",)))
            started = float(v.get("started") or 0) or None
            ended = float(v.get("finished") or 0) or None
            for name, text, kinds in sections:
                if not text.strip():
                    continue
                items = classify({"tool": "studio_gate", "status": "completed", "output": text},
                                 {"task_id": tid, "runtime_hint": rid, "project_id": P.id}) or []
                for it in items:
                    cid = str(it.get("check_id") or "")
                    if it.get("check_kind") not in kinds or it.get("exclusion") or not cid:
                        continue
                    if it.get("check_kind") == "gate" and cid != f"gate:{tid}":
                        continue
                    result = str(it.get("result") or "UNKNOWN").upper()
                    if result not in ("PASS", "FAIL", "UNKNOWN", "NA"):
                        result = "UNKNOWN"
                    _, created = self.c.ledger.record(
                        project_id=P.id, task_id=tid, check_id=cid,
                        idem_key=f"{P.id}|{tid}|studio_calls|{run['run_id']}|{cid}",
                        run_id=t.get("run_id") or "", tool="studio_gate", source="coordinator",
                        check_kind=str(it.get("check_kind")), chain_id=str(it.get("chain_id") or ""),
                        seq=it.get("seq"), prereqs=list(it.get("prereqs") or []),
                        started_ts=started, ended_ts=ended, exec_status="completed",
                        result=result, counts=it.get("counts") or {},
                        tier="verified" if result in ("PASS", "FAIL") else "observed",
                        source_revision=head, runtime_id=rid,
                        provenance={**prov, "section": name, "lines": list(it.get("lines") or [])[:10]},
                        output=text[:60000])
                    n[0] += int(bool(created))
            # 2026-10-30 GF-LOOP1: a regression suite the runner CARRIED (no file it covers
            # changed since its pass) is not in the tally, so it got no record; the ledger
            # (tests/** deps) then staled the older one and the submission refused 6 passed
            # suites every attempt until the budget ran out. The runner's carry is the proof:
            # record it at this run's HEAD and runtime.
            for c in v.get("checks") or []:
                if not isinstance(c, dict):
                    continue
                m = re.fullmatch(r"regression\.([A-Za-z0-9_]+)", str(c.get("id") or ""))
                det = str(c.get("detail") or "")
                if not m or str(c.get("result") or "").upper() != "PASS" \
                        or not det.startswith("CARRIED from ") \
                        or m.group(1) in ("boot", "verdict", "selection"):
                    continue
                cid = f"suite:{m.group(1)}"
                _, created = self.c.ledger.record(
                    project_id=P.id, task_id=tid, check_id=cid,
                    idem_key=f"{P.id}|{tid}|studio_calls|{run['run_id']}|{cid}|carried",
                    run_id=t.get("run_id") or "", tool="studio_gate", source="coordinator",
                    check_kind="suite", chain_id=m.group(1), seq=None, prereqs=[],
                    started_ts=started, ended_ts=ended, exec_status="completed",
                    result="PASS", counts={}, tier="verified", source_revision=head,
                    runtime_id=rid,
                    provenance={**prov, "section": "carried", "carried": det[:300]},
                    output=det[:2000])
                n[0] += int(bool(created))
        self.c._lc_safe(P, tid, "studio_calls_record", rec)
        return n[0]

    def _run_captures(self, P, tid: str, run: dict) -> list:
        """The frames this run took (`PASS: CAPTURE <path>` in its verdict's captures log),
        only paths under docs/evidence/<tid>/."""
        head = str(run.get("head") or "")
        v = _read_json(os.path.join(self._gate_dir(P, tid), f"{head[:12]}.calls.json")) or {}
        text = str(((v.get("raw_results") or {}).get("captures")) or "")
        want = f"docs/evidence/{tid}/"
        out = []
        for m in re.finditer(r"^PASS: CAPTURE (\S+\.(?:png|jpe?g|webp))\b", text, re.M | re.I):
            pth = m.group(1).replace("\\", "/")
            if pth.startswith(want) and ".." not in pth.split("/"):
                out.append(pth)
        return out

    def _commit(self, P, t: dict, run: dict, result: str) -> tuple:
        """The runner's outputs (docs/progress/<ID>_* by default), committed by the
        coordinator: (sha, "") | ("", "") nothing to commit | ("", error)."""
        from . import bookkeeping as BK
        tid = t["task_id"]
        pats = [x.replace("{task}", tid) for x in settings(P).get("outputs") or []]
        try:
            dirty = P.ws.status()
        except Exception as e:                                    # noqa: BLE001
            return "", str(e)[:300]
        paths = [p for p in BK.runner_paths(dirty, pats, set()) if P.profile.in_workspace(p)]
        # 2026-10-29 AS-P5: the frame the runner took at CAPTURE_READY (v0.157.47) was left
        # uncommitted and the clean-tree checks failed; the captures the run logged as
        # `PASS: CAPTURE <path>` (under docs/evidence/<ID>/ only) are its outputs too
        for cap in self._run_captures(P, tid, run):
            if cap not in paths and P.profile.in_workspace(cap) and any(
                    str(d[1]).replace("\\", "/") == cap for d in dirty):
                paths.append(cap)
        if not paths:
            return "", ""
        return BK.commit(self.c, P, t, paths,
                         f"scripted Studio gate {result} at {run['head'][:12]}: lines, evidence "
                         f"and gate files (coordinator)", "studio_calls_outputs")

    def _consume_bots(self, P, t: dict, s, run: dict, pj: dict) -> dict:
        """A bot-match block ended: its reports and result lines are committed and the
        session gets ONE prompt, a line per run. Kept apart from the gate's outcome
        (`last_bots`, never `last`: nothing that reads a gate result may see a block)."""
        tid, ws = t["task_id"], P.profile.workspace
        self._procs.pop((P.id, tid), None)
        gd = self._gate_dir(P, tid)
        v = _read_json(os.path.join(gd, BOTS_FILE)) or {}
        want = str(pj.get("bots_digest") or "")
        if v.get("run_id") != run.get("run_id") or (want and GR.digest(v) != want):
            v = {}
        result = str(pj.get("result") or "ERROR").upper()
        runs = [r for r in v.get("runs") or [] if isinstance(r, dict)]
        paths = [f"docs/progress/{tid}_bot_matches.txt"]
        for r in runs:
            rel = str(r.get("report") or "").replace("\\", "/")
            if not rel.startswith("docs/progress/PT_REPORTS/") or ".." in rel.split("/"):
                continue
            # a slot copies back its gate folder and docs/progress/<ID>_* only: the runner's
            # second copy of the report goes where the plan expects it
            src = os.path.join(gd, "bot_reports", os.path.basename(rel))
            dst = os.path.join(ws, *rel.split("/"))
            if not os.path.exists(dst) and os.path.isfile(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copyfile(src, dst)
            paths.append(rel)
        outcome = {"kind": "bots", "run_id": run["run_id"], "head": run["head"], "result": result,
                   "stage": pj.get("stage"), "error": pj.get("error") or v.get("error") or "",
                   "runs": [{k: r.get(k) for k in ("label", "result", "waves", "match_s",
                                                   "wall_min", "report", "reason")}
                            for r in runs][:40],
                   "duration_s": round(max(0.0, time.time() - float(run.get("wall") or time.time())), 1),
                   "cli": bool(run.get("cli"))}
        if s is not None:
            self.c._memory_notes(P, t, s)            # deferred while the block ran
        from . import bookkeeping as BK
        paths = [p for p in paths if os.path.isfile(os.path.join(ws, *p.split("/")))
                 and P.profile.in_workspace(p)]
        try:
            sha, cerr = BK.commit(self.c, P, t, paths, f"bot matches {result} at "
                                  f"{run['head'][:12]}: reports and result lines (coordinator)",
                                  "studio_calls_outputs")
        except Exception as e:                                    # noqa: BLE001
            sha, cerr = "", str(e)[:300]
        outcome["commit"], outcome["commit_error"] = sha, cerr
        d = self._d(P, tid)
        d.pop("run", None)
        d["last_bots"] = outcome
        self._save(P, tid, d)
        self.store.event(P.id, tid, "bot_matches_error" if result == "ERROR" else "bot_matches_done",
                         detail={**outcome, "runs": [f"{r.get('label')} {r.get('result')}"
                                                     for r in outcome["runs"]]})
        if result == "ERROR":
            self._account_stop(P, outcome["error"])
        if run.get("cli"):
            self.c.store.release(P.id, tid, self._run_locks(P))
            return outcome
        if result == "ERROR":
            if self._files_stop(P, self.store.task(P.id, tid) or t, outcome, run,
                                "The scripted bot matches did not run: "):
                self._free_idle_slot(P, t, run)   # the session goes on writing: the slot is free
                return outcome
            # Studio gone, stale sources, a hung runner: BLOCKED with the reason (auto-heal /
            # the lead), as a gate's tooling error; finished runs keep their reports
            return self._tooling(P, t, outcome, run, f"scripted bot matches: "
                                 f"{outcome['error'] or 'ERROR'}") or outcome
        freed = self._free_idle_slot(P, t, run, outcome)
        cur = self.store.task(P.id, tid) or t
        if cur.get("session_id"):
            head_txt = ""
            try:
                head_txt = P.adapter.continue_prompt(
                    P.adapter.describe(tid), f"the scripted bot matches {result}") + "\n\n"
            except Exception:                                     # noqa: BLE001
                pass
            outcome["sent"] = self._prompt(P, cur, head_txt + bots_prompt_text(tid, outcome)
                                           + (SLOT_FREED if freed else ""),
                                           f"studio-calls:{run['run_id']}")
        return outcome

    def _consume(self, P, t: dict, s, run: dict, pj: dict) -> dict:
        if (run.get("req") or {}).get("kind") == "bots":
            return self._consume_bots(P, t, s, run, pj)
        tid = t["task_id"]
        self._procs.pop((P.id, tid), None)
        v = self._calls_verdict(P, tid, run, pj)
        GR.record(self.store, P.id, tid, v)
        result = str(pj.get("result") or "ERROR").upper()
        outcome = {"run_id": run["run_id"], "head": run["head"], "result": result,
                   "stage": pj.get("stage"), "finish_line": pj.get("finish_line") or "",
                   "error": pj.get("error") or "", "counts": (v or {}).get("counts") or {},
                   "failures": [{k: f.get(k) for k in ("row", "verdict", "calls", "lines")}
                                for f in (v or {}).get("failures") or []][:40],
                   "manual": [m.get("row") for m in (v or {}).get("manual") or []],
                   "duration_s": round(max(0.0, time.time() - float(run.get("wall") or time.time())), 1),
                   "auto": bool(run.get("auto")), "cli": bool(run.get("cli")),
                   "track": str(run.get("track") or ""),
                   "calls_head": str((v or {}).get("head") or run["head"]),
                   "calls_digest": GR.digest(v) if v else ""}
        if s is not None:
            self.c._memory_notes(P, t, s)            # deferred while the run held HEAD
        d = self._d(P, tid)
        d.pop("run", None)
        before, again = d.get("last"), run.get("again") or {}
        if result == "ERROR":
            pend = GF.sync_again(self.c, P, t, run, outcome["error"])
            if pend is not None:
                self._commit(P, t, run, "ERROR")
                d["pending"] = pend
                self._save(P, tid, d)
                return None
            if again:
                return self._first_counts(P, t, run, outcome["error"])
        d["last"] = outcome
        self._save(P, tid, d)
        if result == "ERROR":
            # whatever the runner and the host half rewrote is committed (a clean tree for
            # the next run / the lead); no gate verdict was written (-Finish never ran)
            sha, cerr = self._commit(P, t, run, "ERROR")
            outcome["commit"], outcome["commit_error"] = sha, cerr
            self.store.event(P.id, tid, "studio_calls_error", detail=outcome)
            self._account_stop(P, outcome["error"])
            if run.get("cli") or run.get("track"):
                # no session to block: the CLI prints it, a track's merge batch retries
                self.c.store.release(P.id, tid, self._run_locks(P))
                return outcome
            cur = self.store.task(P.id, tid) or t
            if self._files_stop(P, cur, outcome, run, "The scripted Studio gate did not run: "):
                self._free_idle_slot(P, t, run)   # the session goes on writing: the slot is free
                return outcome
            return self._tooling(P, t, outcome, run, f"scripted Studio gate: {outcome['error']}"
                                 or "scripted Studio gate ERROR") or outcome
        flips = []
        if GF.on(P):
            d = self._d(P, tid)
            flips, reds = GF.note(self.c, P, t, d.get("reds") or {}, outcome, v)
            self._save(P, tid, {**d, "reds": reds})
        if again and not GF.replayed(again, v):
            return self._first_counts(P, t, run, "it did not play every red row again", result, flips)
        lines_sha = self._lines_sha(P, tid)
        outcome["records"] = self._record(P, t, run, pj, v, lines_sha)
        sha, cerr = self._commit(P, t, run, result)
        outcome["commit"], outcome["commit_error"] = sha, cerr
        text = prompt_text(tid, pj, v, run, sha, settings(P))
        pend = GF.once_more(self.c, P, t, run, outcome, text, v, flips)
        if pend is not None:
            d = self._d(P, tid)              # this result is not the last word yet
            d.update(last=before, pending=pend)
            # a row that gave no verdict and gives one now flipped as well
            d["reds"] = {**(d.get("reds") or {}), **{x: {"head": run["head"], "run_id": run["run_id"]}
                                                     for x in GF.red(outcome)}}
            self._save(P, tid, {k: x for k, x in d.items() if x is not None})
            return None
        if GF.on(P):
            outcome["flips"] = list(again.get("flips") or []) + flips
            text += GF.text(tid, outcome["flips"])
            if again:
                text += GF.other_code(self.c, P, tid, again, run["head"], v)
        return self._hand_back(P, t, run, outcome, text, GF.merged(again, v) if again else v)

    def _first_counts(self, P, t: dict, run: dict, error: str, result: str = "ERROR",
                      flips: list = ()) -> dict:
        """The unchanged second run of red rows did not start, broke off or did not play them
        (`run` = it, or its request): the first result is the result."""
        tid, first = t["task_id"], run["again"]
        out = dict(first["outcome"])
        if result == "PASS":
            # the project's own checks take the last verdict in the evidence log
            with open(os.path.join(P.profile.workspace, "docs", "progress", f"{tid}_EVIDENCE_RAW.log"),
                      "a", encoding="utf-8", newline="\n") as f:
                f.write(f"GATE {tid} {out['result']} (run {out.get('run_id')} counts: {error})\n")
        if run.get("run_id"):
            self._commit(P, t, run, result)
        self._account_stop(P, error)
        self.store.event(P.id, tid, "studio_calls_again_failed", detail={
            "run_id": run.get("run_id") or "", "first": out.get("run_id"), "error": str(error)[:400]})
        d = self._d(P, tid)
        d.pop("run", None)
        d.pop("pending", None)
        self._save(P, tid, d)
        text = first["text"] + (f"\nThe red rows were to run a second time, unchanged; that gave no answer "
                                f"({str(error)[:300]}), so this result counts.")
        if run.get("run_id") and out.get("commit"):
            text += (f" Its lines are in commit {str(out['commit'])[:12]}: `git show {str(out['commit'])[:12]}:"
                     f"docs/progress/{tid}_studio_lines.txt`.")
        out["flips"] = list(first.get("flips") or []) + list(flips)
        return self._hand_back(P, t, {**run, "run_id": out.get("run_id"), "head": out.get("head") or ""},
                               out, text + "\n" + GF.text(tid, out["flips"]), first.get("v") or {})

    def _hand_back(self, P, t: dict, run: dict, outcome: dict, text: str, v=None) -> dict:
        """A gate's result, to whoever asked for it."""
        tid, result = t["task_id"], outcome["result"]
        outcome["prompt"] = text
        d = self._d(P, tid)
        d["last"] = {k: x for k, x in outcome.items() if k != "prompt"}
        self._save(P, tid, d)
        self.store.event(P.id, tid, "studio_calls_done", detail={
            k: x for k, x in outcome.items() if k != "prompt"})
        from . import progress_limits
        if not run.get("track"):
            progress_limits.note_gate(self.c, P, tid, run["head"], v)
        try:
            GF.streak(self.c, P, tid, outcome)
        except Exception as e:                                    # noqa: BLE001 (a count only)
            self.c.log(f"{P.id}/{tid}: the gate streak was not counted: {type(e).__name__}: {e}")
        if run.get("cli") or run.get("track"):
            return self._after_cli(P, t, outcome, v)
        if run.get("auto"):
            return self._after_verify(P, t, outcome, v)
        freed = self._free_idle_slot(P, t, run, outcome)
        cur = self.store.task(P.id, tid) or t
        if cur.get("session_id"):
            spec = None
            try:
                spec = P.adapter.describe(tid)
            except Exception:                                     # noqa: BLE001
                pass
            head_txt = ""
            if spec is not None and callable(getattr(P.adapter, "continue_prompt", None)):
                head_txt = P.adapter.continue_prompt(
                    spec, f"the scripted Studio gate {result} at {run['head'][:12]}") + "\n\n"
            outcome["sent"] = self._prompt(
                P, cur, head_txt + text + (SLOT_FREED if freed else "")
                + progress_limits.other_way(self.c, P, tid),
                f"studio-calls:{run['run_id']}")
        return outcome

    def _prompt(self, P, t: dict, text: str, key: str) -> bool:
        tid = t["task_id"]
        if not t.get("session_id"):
            return False
        if self.c._held(P, t, "scripted Studio gate result"):
            if (self.store.task(P.id, tid) or t).get("state") != S.IMPLEMENTING:
                return False             # (a run during verification: as before, not sent)
            # v0.181.389: kept for the session until the project goes on (tick sends it);
            # True = handled, as for a prompt that was sent
            self.store.merge_data(P.id, tid, **{UNDELIVERED: {
                "key": key, "text": text, "session": t.get("session_id") or "",
                "since": self.clock()}})
            self.store.event(P.id, tid, "studio_calls_result_waits",
                             session_id=t.get("session_id") or "", detail={"key": key})
            return True
        try:
            return bool(self.c._prompt_primary(P, t, text, key))
        except Exception as e:                                    # noqa: BLE001
            self.store.event(P.id, tid, "warning", session_id=t.get("session_id") or "", detail={
                "studio_calls": f"prompt failed ({key}): {type(e).__name__}: {e}"[:400]})
            return False

    def _files_stop(self, P, cur: dict, outcome: dict, run: dict, head: str) -> bool:
        """An ERROR over files. The sprint's own (not committed, unmapped (UI-SKIN2 2026-10-28),
        one Rojo cannot read (AS-H07 2026-11-02)): its session is told, True. Changes that are not
        the sprint's: the error becomes the owner's stop, False."""
        tid = cur["task_id"]
        foreign = foreign_uncommitted(P, tid, outcome["error"])
        if foreign:
            outcome["error"] = owner_uncommitted(foreign)
        if not own_files_stop(P, tid, outcome["error"]) or not cur.get("session_id"):
            return False
        outcome["sent"] = self._prompt(
            P, cur, head + str(outcome["error"]).split("tooling: ", 1)[-1][:1200],
            f"studio-calls:{run['run_id']}")
        return bool(outcome["sent"])

    def _account_stop(self, P, error) -> None:
        """v0.181.371: the gate found another Roblox account on the slot: the slot needs its
        owner's sign-in (gates wait; the retry checks again), as the hourly check does it."""
        slot = self._slot(P)
        # the gate's own words come first; a game's text further on never signs a slot out
        said = re.match(rf"(?:[\w -]{{1,40}}: ){{0,3}}{ACCOUNT_STOP}", str(error or ""))
        if slot is None or not said or not slot.get("roblox_user"):
            return
        from . import slot_pool as SP
        try:
            tm = getattr(self.c, "tracks", None)
            main = tm.main_of(P) if tm is not None else P
            sid = str(slot.get("id") or "")
            if (SP.reseeds(self.c.store, main.id).get(sid) or {}).get("state") in SP.NOT_READY:
                return
            text = str(error)
            SP.account_failed(self.c, main, sid,
                              ["account: " + text[text.index(ACCOUNT_STOP):][:300]],
                              SP._rid(slot.get("roblox_user")),
                              str(slot.get("signin_owner") or "")[:80])
        except Exception as e:                                    # noqa: BLE001
            self.c.log(f"{P.id}: the slot's account stop was not recorded: "
                       f"{type(e).__name__}: {e}")

    def _tooling(self, P, t: dict, outcome: Optional[dict], run: dict, why: str):
        """A tooling ERROR: the task stops BLOCKED with the reason (auto-heal / lead)."""
        tid = t["task_id"]
        self.c.store.release(P.id, tid)
        cur = self.store.task(P.id, tid) or t
        ev = {"blocker": why[:1000], "blocker_kind": "tooling", "studio_calls": run.get("run_id")}
        if cur.get("state") == S.VERIFYING:
            # 2026-11-09 VR-MAP2: "VERIFYING -> BLOCKED needs evidence: verification_id" (an
            # auto gate run during verification); the run is the verification here
            ev["verification_id"] = cur.get("verification_id") or run.get("run_id") or "studio_calls"
        self.c._stop(P, cur, S.BLOCKED, ev,
                     cls="studio_calls_error", blocker=why[:500])
        return outcome

    def _free_idle_slot(self, P, t: dict, run: dict, outcome: Optional[dict] = None) -> bool:
        """A run on a Studio slot that a session asked for is over: the slot is given back now
        and not at the session's end (the session's next request takes it again in _start,
        and waits there if another lane has it). v0.181.388. Three lanes shared one slot, and
        only the lane that had run a gate could work: the other two waited an hour for the
        slot while that lane's session wrote code.

        A run that took frames keeps the slot as before: its session may still fetch files
        from the slot that the next lane's checkout would remove. True = the slot was given
        back. Never raises: a slot that could not be given back is given back at the
        session's end, as before."""
        try:
            slot = self._slot(P)
            if slot is None:
                return False
            tid = t["task_id"]
            # the frames are in the verdict this run wrote: at the head its calls ran at (after
            # a docs-only move that is not run["head"]); a second run of red rows holds only
            # that run's frames, so it keeps the slot
            at = str((outcome or {}).get("calls_head") or run.get("calls_head") or run.get("head") or "")
            if run.get("again") or self._run_captures(P, tid, {**run, "head": at}):
                return False
            from . import slots
            name = slots.lock_name(slot)
            if name not in self.c.store.holds(P.id, tid):
                return False                       # gone already: nothing to give back
            self.c.store.release(P.id, tid, [name])
            self.c._journal_locks(P, self.store.task(P.id, tid) or t, [name], "release")
            self.store.event(P.id, tid, "slot_released_after_run", detail={
                "slot": name, "run_id": run.get("run_id") or ""})
            return True
        except Exception as e:                                    # noqa: BLE001
            try:
                self.c.log(f"{P.id}/{t.get('task_id')}: the slot was not given back after the run: "
                           f"{type(e).__name__}: {e}")
            except Exception:                                     # noqa: BLE001
                pass
            return False

    # ---------------------------------------------------------------- no-session paths
    def _after_cli(self, P, t: dict, outcome: dict, v=None) -> dict:
        """`studio-calls run`: the failing rows become the task's findings (the next
        BUILD session gets only those); Studio is released."""
        tid = t["task_id"]
        self.c.store.release(P.id, tid, self._run_locks(P))
        findings = []
        if outcome["result"] != "PASS":
            findings = findings_lines(outcome, v or self._calls_verdict(P, tid, outcome) or {})
        elif not outcome.get("track"):
            findings = GF.findings(tid, [f for f in outcome.get("flips") or [] if f["owner"] == tid])
        if findings:
            self.store.merge_data(P.id, tid, findings=findings)
            self.store.event(P.id, tid, "studio_calls_findings", detail={"findings": findings[:20]})
        return outcome

    def _after_verify(self, P, t: dict, outcome: dict, v=None) -> dict:
        """auto_verify: PASS -> the outputs commit moved HEAD; VERIFYING re-runs at the new
        head and finds the gate fresh. FAIL -> CHANGES_REQUIRED with the failing rows; so is a
        PASS with a check of this sprint's own that flipped, once per check (gate_faults.py)."""
        tid = t["task_id"]
        self.c._release_session(P, t)
        d = self._d(P, tid)
        own = [f for f in outcome.get("flips") or [] if f["owner"] == tid
               and f["row"] not in (d.get("flips_sent") or [])]
        if outcome["result"] != "PASS":
            findings = findings_lines(outcome, v or self._calls_verdict(P, tid, outcome) or {})
        else:
            findings = GF.findings(tid, own)
        if own:
            d["flips_sent"] = (list(d.get("flips_sent") or []) + [f["row"] for f in own])[-60:]
            self._save(P, tid, d)
        if findings:
            cur = self.store.task(P.id, tid) or t
            # 2026-10-28 AS-P5: VERIFYING -> CHANGES_REQUIRED needs a verification_id; without
            # it the transition was refused (swallowed), the task stayed VERIFYING, the run's
            # own output commit made the gate look stale and it ran again: 9 FAIL runs in 16 min
            self.store.transition(P.id, tid, S.CHANGES_REQUIRED, {
                "verification_id": f"studio_calls:{outcome['run_id']}",
                "findings": findings, "studio_calls": outcome["run_id"]},
                data={**(cur.get("data") or {}), "findings": findings})
        return outcome

    def run_now(self, P, t: dict, req: dict, poll: float = 10.0, out=print,
                sleep=time.sleep, max_wait_s: Optional[float] = None) -> dict:
        """`foundry studio-calls run`: start now (no session), wait, consume."""
        tid = t["task_id"]
        d = self._d(P, tid)
        before = d.get("last")
        d["pending"] = {"req": req, "session_id": "", "cli": True, "ts": time.time()}
        self._save(P, tid, d)
        if not self._start(P, self.store.task(P.id, tid) or t, d["pending"]):
            d = self._d(P, tid)
            if d.get("pending"):
                d.pop("pending", None)
                self._save(P, tid, d)
            why = (self.store.task(P.id, tid) or {}).get("next_action") or "Studio is busy"
            if d.get("last") != before and (d.get("last") or {}).get("result") == "ERROR":
                self.c.store.release(P.id, tid, self._run_locks(P))
                return d["last"]
            self.c.store.release(P.id, tid, self._run_locks(P))
            return {"result": "ERROR", "error": f"not started: {why}", "stage": "start"}
        run = self._d(P, tid).get("run") or {}
        out(f"started {run.get('run_id')} at {str(run.get('head'))[:12]}; log {run.get('log')}")
        t0 = time.time()
        while True:
            res = self.tick(P, self.store.task(P.id, tid) or t, None)
            if res is not None:
                return res
            if not self._d(P, tid).get("run"):
                return self._d(P, tid).get("last") or {"result": "ERROR", "error": "no outcome"}
            if max_wait_s is not None and time.time() - t0 > max_wait_s:
                return {"result": "RUNNING", "run_id": run.get("run_id")}
            out(f"  {(self.store.task(P.id, tid) or {}).get('next_action') or 'running'}")
            sleep(poll)

    def verify_hold(self, P, t: dict, spec, head: str) -> bool:
        """[studio_calls] auto_verify: a tier A/B sprint whose gate is missing or stale at
        HEAD gets the scripted run before the project's checks (once per HEAD). True while
        it runs or after it moved the task."""
        tid = t["task_id"]
        s = settings(P)
        if not s.get("auto_verify") or not self.on(P, tid, spec):
            return False
        if self._tier(P, tid, spec) not in ("A", "B"):
            return False
        d = self._d(P, tid)
        if d.get("run") or d.get("pending"):
            self.tick(P, t, None)
            return True
        if d.get("auto_head") == head or self.gate_fresh(P, tid, head):
            return False
        if self._failed_at_same_code(P, tid, d.get("last") or {}, head):
            # the last automatic run FAILED and only its own outputs changed since: never
            # re-run the same code; the failing rows go to a session (AS-P5 2026-10-28)
            self._after_verify(P, t, d["last"])
            return True
        if self._failed_at_same_code(P, tid, d.get("last") or {}, head, results=("ERROR",)):
            # 2026-10-30 MV2-11: the automatic run's tooling ERROR (Studio missing a new
            # check file) committed its own outputs, the new HEAD looked like new code and
            # the run repeated 11 times in 6 min; auto-heal keyed on the moving HEAD never
            # ran out. Same code: stop BLOCKED once (auto-heal restarts Rojo / reopens).
            last = d.get("last") or {}
            d["auto_head"] = head
            self._save(P, tid, d)
            self._tooling(P, t, last, {"run_id": last.get("run_id") or ""},
                          f"scripted Studio gate: {last.get('error') or 'ERROR'}")
            return True
        req = self.default_request(P, tid, spec)
        if req is None:
            return False
        d["auto_head"] = head
        d["pending"] = {"req": req, "session_id": "", "auto": True, "ts": time.time()}
        self._save(P, tid, d)
        self.store.event(P.id, tid, "studio_calls_auto", detail={"head": head, "request": req})
        self._start(P, self.store.task(P.id, tid) or t, d["pending"])
        return True

    def _failed_at_same_code(self, P, tid: str, last: dict, head: str,
                             results: tuple = ("FAIL",)) -> bool:
        if not last.get("auto") or last.get("result") not in results or not last.get("head"):
            return False
        from .profile import matches_any
        try:
            if not P.ws.is_ancestor(last["head"], head):
                return False
            changed = P.ws.changed_files(last["head"], head)
        except Exception:                                         # noqa: BLE001
            return False
        pats = [x.replace("{task}", tid) for x in
                list(EXEMPT) + list(settings(P).get("outputs") or [])]
        return all(matches_any(f, pats) for f in changed)

    def gate_fresh(self, P, tid: str, head: str) -> bool:
        """The evidence log's last `GATE <ID>` verdict is PASS and the gate's verdicts
        were stamped at HEAD, or at an ancestor whose diff to HEAD is closeout-exempt."""
        ws = P.profile.workspace
        try:
            with open(os.path.join(ws, "docs", "progress", f"{tid}_EVIDENCE_RAW.log"),
                      encoding="utf-8", errors="replace") as f:
                log = f.read()
        except OSError:
            return False
        last = re.findall(r"^GATE %s (PASS|FAIL)\b" % re.escape(tid), log, re.M)
        if not last or last[-1] != "PASS":
            return False
        v = _read_json(os.path.join(ws, "docs", "progress", f"{tid}_gate_verdicts.json")) or {}
        stamp = str(v.get("headSha") or "")
        if not stamp:
            return False
        if stamp == head:
            return True
        from .profile import matches_any
        try:
            if not P.ws.is_ancestor(stamp, head):
                return False
            changed = P.ws.changed_files(stamp, head)
        except Exception:                                         # noqa: BLE001
            return False
        pats = [x.replace("{task}", tid) for x in EXEMPT]
        return all(matches_any(f, pats) for f in changed)

    def default_request(self, P, tid: str, spec) -> Optional[dict]:
        """The sprint's last host-half parameters (the evidence log's `GATE RUN` line),
        else its own suites (required checks) with no regression."""
        ws = P.profile.workspace
        try:
            with open(os.path.join(ws, "docs", "progress", f"{tid}_EVIDENCE_RAW.log"),
                      encoding="utf-8", errors="replace") as f:
                runs = re.findall(r"^GATE RUN sprint=%s tier=(\w) regression=(\S+) suites=\[([^\]]*)\]"
                                  % re.escape(tid), f.read(), re.M)
        except OSError:
            runs = []
        known = _index_ids(ws)
        try:
            req_checks = P.adapter.required_checks(spec, "BUILD") or []
        except Exception:                                         # noqa: BLE001
            req_checks = []
        suites = _known_suites([str(r["check_id"]).split(":", 1)[1] for r in req_checks
                                if str(r.get("check_id") or "").startswith("suite:")], known)
        if runs:
            tier, reg, last = runs[-1]
            # 2026-10-31 MV2-11: the last host half re-ran S17 only; every automatic re-gate
            # copied that and S46 (a required suite whose record the newer code had staled)
            # never got a fresh record, so the submission refused it until self-repair parked
            # the sprint. The sprint's required suites always join the last run's.
            own = _known_suites(split_ids(last), known)
            req = {"suites": own + [s for s in suites if s not in own], "regression": reg,
                   "tier": code_tier(tier), "rerun": "failed", "files": []}
            if req["suites"] or req["regression"] != "none":
                return req
        if not suites:
            return None
        return {"suites": suites, "regression": "none",
                "tier": code_tier(self._tier(P, tid, spec)), "rerun": "failed", "files": []}


def code_tier(tier: str) -> str:
    """The tier for an automatic run (a re-gate on new code, a track merge's Studio batch).
    Tier C means "no src/ or tests/ change since the previous commit": an automatic run
    always follows new code, so a copied tier C fails by definition (2026-11-02 vfx-2:
    AS-V08's last host half was tier C, the merge batch copied it and failed 'GATE no code'
    on the integrated master; the Lead reopened five finished VFX sprints)."""
    t = str(tier or "A").upper()
    return "A" if t == "C" else t


def _index_ids(ws: str) -> Optional[set]:
    """The row ids of the workspace's tests/RegressionIndex.lua (`id = "S17"`), or None when
    the index cannot be read (then nothing is filtered)."""
    try:
        with open(os.path.join(ws, "tests", "RegressionIndex.lua"), encoding="utf-8",
                  errors="replace") as f:
            return set(re.findall(r'\bid\s*=\s*"([^"]+)"', f.read()))
    except OSError:
        return None


def _known_suites(suites: list, known: Optional[set]) -> list:
    """2026-10-31 as-d19: the merge Studio batch asked gate.ps1 for suites S1-S4 read from a
    plan's "Owed at the track merge" list (labels, not RegressionIndex rows) and the host half
    failed "-Suites S1 has no index row". Only ids the index has are a suite."""
    if known is None:
        return list(suites)
    return [s for s in suites if s in known]


def deferred_guards(P, t: dict, spec, head: str, candidates: list, ledger=None) -> dict:
    """2026-11-14 time-save item 0: which of the stale required suites a MID-BUILD repair
    assignment leaves to the final gate. `candidates` = check ids ("suite:UX_1"). In four days
    the assignments' "Checks to rerun" made sessions gate ten older UI suites after every
    small fix (~45 gate-minutes a day); a note in the plan cannot help, the assignment text
    wins. Returns {"deferred": [check ids], "halfway": bool}. deferred is empty (everything
    asked, as before) unless [studio_calls] defer_guard_suites is on and the plan is mid-build
    (open BUILD checklist rows at head: the same test that keeps a sprint out of VERIFYING);
    any doubt (no index row, no record, an unreadable input) asks for the suite.

    OWN, always asked: the sprint's own suite (id = task id, "-" -> "_", any case); a suite
    whose check file this sprint added or changed (task base..head, the RegressionIndex row's
    file); a suite whose newest verdict is not PASS (red or never run: it stays in until it
    passed once at a later head). Every other candidate is a GUARD. When half of the plan's
    BUILD checklist rows are ticked the guards are due once (data.guards_halfway is set by the
    caller), then deferred again. Only the REPAIR ASSIGNMENT calls this: a session's own
    STUDIO_GATE block, default_request (VERIFYING: the plan is complete) and gate_submission
    (obligations build.suite.* / build.gate) never go through it."""
    none = {"deferred": [], "halfway": False}
    try:
        if not settings(P).get("defer_guard_suites") or not candidates or not head:
            return none
        pending = P.adapter.pending_build_steps(spec, head, P.ws)
        if not pending:                       # None = no checklist, [] = BUILD complete
            return none
        data = t.get("data") or {}
        base = str(data.get("task_base") or t.get("base_sha") or "")
        if not base:
            return none
        from .projects.animaluprising.studio_gate import parse_regression_index
        with open(os.path.join(P.profile.workspace, "tests", "RegressionIndex.lua"),
                  encoding="utf-8", errors="replace") as f:
            rows = {str(e.get("id")): str(e.get("file") or "")
                    for e in parse_regression_index(f.read())["entries"]
                    if isinstance(e, dict) and e.get("id")}
        changed = {c.replace("\\", "/") for c in P.ws.changed_files(base, head)}
        tid = str(t.get("task_id") or getattr(spec, "task_id", ""))
        own_id = re.sub(r"[-.]", "_", tid).upper()
        guards = []
        for cid in candidates:
            sid = str(cid).split(":", 1)[1] if str(cid).startswith("suite:") else ""
            f = rows.get(sid)
            if not sid or sid.upper() == own_id or f is None:
                continue
            if any(f"tests/{f}{ext}" in changed for ext in (".lua", ".luau")):
                continue
            recs = ledger._cands(P, tid, cid) if ledger is not None else []
            if not recs or recs[0].get("result") != "PASS" or recs[0].get("truncated"):
                continue
            guards.append(cid)
        if not guards:
            return none
        build = (P.adapter.plan_progress(spec, head, P.ws) or [])[:-1]     # CLOSE row out
        if build and 2 * sum(1 for m in build if m[0] == "done") >= len(build) \
                and not data.get("guards_halfway"):
            return {"deferred": [], "halfway": True}
        return {"deferred": guards, "halfway": False}
    except Exception:                                             # noqa: BLE001 - fail open
        return none


# ============================================================================ texts

def findings_lines(outcome: dict, v: dict) -> list:
    """One finding per failing row (and the host-half / manual lines): what the next
    session must fix, failures only."""
    tid = (v or {}).get("sprint") or ""
    out = [f"scripted Studio gate {outcome.get('result')} at {str(outcome.get('head'))[:12]} "
           f"(run {outcome.get('run_id')}): " + ", ".join(
               f"{k} {x}" for k, x in (outcome.get("counts") or {}).items()
               if k in ("fresh", "carried", "failed", "unknown", "manual"))]
    for f in (v or {}).get("failures") or []:
        where = (f"; docs/progress/{tid}_studio_lines.txt lines {f['lines'][0]}-{f['lines'][1]}"
                 if f.get("lines") else "")
        calls = f.get("calls") or []
        rng = f"{calls[0]}-{calls[-1]}" if len(calls) > 1 else (str(calls[0]) if calls else "-")
        out.append(f"row {f['row']} {f['verdict']} (CALL {rng}{where}): "
                   + " | ".join([str(f.get("detail") or "")[:200]] + [str(x)[:200] for x in
                                                                       f.get("fail_lines") or []][:5]))
    for m in (v or {}).get("manual") or []:
        out.append(f"row {m.get('row')} MANUAL: {m.get('why')}")
    return out + GF.findings(tid, outcome.get("flips") or [])


def bots_prompt_text(tid: str, o: dict) -> str:
    """The ONE prompt after a bot-match block: a line per run, never a report's text."""
    out = [f"## Scripted bot matches: BOT MATCHES {tid} {o.get('result')} at "
           f"{str(o.get('head'))[:12]} (coordinator run {o.get('run_id')})"]
    for r in o.get("runs") or []:
        w, m = ("-" if r.get(k) is None else r[k] for k in ("waves", "match_s"))
        out.append(f"- {r.get('label')} {r.get('result')}: waves {w}, match {m} s, "
                   f"{r.get('wall_min') or 0} min wall"
                   + (f", report {r['report']}" if r.get("report") else "")
                   + (f" ({r['reason']})" if r.get("reason") else ""))
    out.append(f"The result lines are in docs/progress/{tid}_bot_matches.txt. "
               + (f"The coordinator committed them and the reports ({o['commit'][:12]})."
                  if o.get("commit") else "The reports are in the working tree, not committed"
                  + (f" ({o['commit_error']})" if o.get("commit_error") else "") + ": commit them."))
    out.append("Read each report before you use its numbers (meta.totalWaves and meta.seedBuilt, "
               "as the run recipe says). A FAILED, TIMEOUT or NOT_RUN run has its reason above; "
               "to run it again, or more runs, end your turn with a new BOT_MATCHES block.")
    return "\n".join(out) + "\n"


def prompt_text(tid: str, pj: dict, v: Optional[dict], run: dict, sha: str, s: dict) -> str:
    """The ONE prompt after a run: verdict, counts, failing rows only."""
    res = str(pj.get("result") or "").upper()
    head = str(run.get("head") or "")[:12]
    lines_rel = f"docs/progress/{tid}_studio_lines.txt"
    nfail = max(1, int(s.get("failure_lines") or 5))
    out = [f"## Scripted Studio gate: GATE {tid} {res} at {head} (coordinator run {run.get('run_id')})"]
    if pj.get("stage") == "host":
        out.append("The host half (tools/gate.ps1 without -Finish) did not pass, so no Studio "
                   "CALL ran: " + str(pj.get("host_problem") or ""))
        out += [f"    {x}" for x in (pj.get("host_fail_lines") or [])[:12]]
    elif v:
        c = v.get("counts") or {}
        out.append(f"{pj.get('finish_line') or ''} - rows: fresh {c.get('fresh', 0)}, carried "
                   f"{c.get('carried', 0)}, failed {c.get('failed', 0)}, UNKNOWN "
                   f"{c.get('unknown', 0)}, manual {c.get('manual', 0)} (of {c.get('rows', 0)})")
        for f in v.get("failures") or []:
            calls = f.get("calls") or []
            rng = f"{calls[0]}-{calls[-1]}" if len(calls) > 1 else (str(calls[0]) if calls else "-")
            where = f", {lines_rel} lines {f['lines'][0]}-{f['lines'][1]}" if f.get("lines") else ""
            out.append(f"- {f['row']} {f['verdict']} (CALL {rng}{where}): "
                       f"{str(f.get('detail') or '')[:300]}")
            out += [f"    {str(x)[:300]}" for x in (f.get("fail_lines") or [])[:nfail]]
        other = [x for x in v.get("summary") or [] if x.startswith("CHECK ")]
        out += [f"- {x[6:]}" for x in other[:10]]
        if v.get("manual"):
            out.append("MANUAL rows (never run by the script, never a red gate): "
                       + ", ".join(f"{m['row']} (CALL {m['calls'][0] if m.get('calls') else '-'})"
                                   for m in v["manual"])
                       + f". Each {(v['manual'][0].get('why') or 'needs a 2-player playtest')}: "
                         f"run just these rows yourself with multiplayer_playtest (robloxstudio-mcp, take "
                         f"studio.lock first), append their raw lines to "
                         f"docs/progress/{tid}_EVIDENCE_RAW.log under '=== MANUAL ROWS ===' and "
                         f"commit by explicit path.")
    if sha:
        out.append(f"The coordinator committed the lines, the evidence log and the gate files at "
                   f"{sha[:12]}.")
    if res == "PASS":
        out.append("The gate is green: continue the plan from its NEXT line (the manual rows "
                   "above, if any), then report.")
    else:
        out.append("Fix the cause within the plan's file list, commit by explicit path, then end "
                   "your turn with the same STUDIO_GATE block again: only failed and affected rows "
                   "rerun (passed rows are carried). Never run the CALLs, the host half or -Finish "
                   "yourself, and never weaken a check.")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.exit(main())
