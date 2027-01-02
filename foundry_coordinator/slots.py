"""Studio slots: containerised Studio + Rojo + Blender machines a TRACK can hold (contrib/studio-slot).

A track normally has no Studio: a worktree cannot drive the one Rojo-served main checkout, so its
Studio checks are owed at the merge. A track bound to a slot (`tracks create ... --slot <id>`,
stored in the track row's data) holds the lock `slot:<id>` instead and gets:

  * its scripted Studio gate run INSIDE the slot: `slot-checkout <head>` moves the slot's own
    checkout (and Rojo, and Studio when files were added) to the track's commit, the same
    `studio_calls pipeline` runs there against the slot's Studio, and the outputs the pipeline
    writes (docs/progress/<ID>_*, docs/evidence/<ID>/, .plan/tmp/gate/<ID>/) are copied back into
    the track's worktree, where the coordinator commits them as for any run;
  * Kilo sessions whose Studio MCP servers reach the slot (`docker exec -i <container> ...`),
    never the workstation's Studio.

Config (project.toml, also editable from the router UI):

    [slots.slot-1]
    container = "studio-slot-poc"              # docker container name
    repo = "/home/studio/work/AnimalUprising"  # the slot's own checkout
    foundry = "/opt/foundry"                    # the Foundry the slot runs (the deploy, mounted)
    path_prefix = "/home/studio/.rokit/bin"     # extra PATH for lune/selene/stylua/wally
    official_mcp = "/usr/local/bin/studio-mcp-official"
    community_mcp = "/usr/local/bin/robloxstudio-mcp"
    enabled = true

A slot on ANOTHER machine (a Proxmox LXC running Docker, contrib/studio-slot/proxmox) adds:

    host = "studio@192.168.0.50"                # ssh target that runs `docker` ("" = this PC)
    ssh = ["ssh", "-o", "BatchMode=yes"]        # the ssh command (key auth, no prompts)
    game_push_url = "ssh://studio@192.168.0.50/srv/studio-slot/AnimalUprising.git"   # (old name: au_push_url)
    foundry_push_url = "ssh://studio@192.168.0.50/srv/studio-slot/foundry.git"
    foundry_host_dir = "/srv/studio-slot/foundry"   # mounted read-only at `foundry` in the slot

Every container command then runs as `ssh <host> docker exec ...` (the Kilo Studio MCP servers
too: stdio over ssh). Before a gate run the track's commit is pushed to the host's bare game
mirror (`refs/heads/slot/<task>`; the slot's `origin`, so `slot-checkout` fetches it) and the
deployed Foundry's HEAD to the host's Foundry mirror, which `foundry_host_dir` then checks out.
No Windows path is mounted into a remote slot.

2026-10-31 (Victor): "build dispatch, real sprint" — first run AS-J05 (props live).
2026-10-31 (Victor): "start it" — remote slots for Proxmox mini PCs.
"""

from __future__ import annotations
import foundry_platform as _plat

import argparse
import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Optional

LOCK_PREFIX = "slot:"
OUTPUT_GLOBS = ("docs/progress/{task}_*", "docs/evidence/{task}", ".plan/tmp/gate/{task}")
STUDIO_MCP = {"Roblox_Studio": "official_mcp", "robloxstudio-mcp": "community_mcp"}
# v0.181.352 (D64): what an agent's Kilo passes to a Windows slot's Studio MCP wrapper
WINDOWS_LANE_PROFILE = ("--profile", "lane")
# Key auth only, never a prompt; a new slot host's key is accepted on first contact (LAN, trust on
# first use: Victor 2026-10-31) and checked on every later connection; an unreachable host fails
# in 15 s instead of hanging a gate.
SSH_DEFAULT = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ConnectTimeout=15"]
# setup-host.sh's layout on a slot host: what a remote slot's push targets default to
HOST_ROOT = "/srv/studio-slot"
WINDOWS_HOST_ROOT = "C:/Foundry/studio-slot"     # install/slot.ps1 (b-5)
DEFAULTS = {"container": "", "repo": "/home/studio/work/AnimalUprising", "foundry": "/opt/foundry",
            "path_prefix": "/home/studio/.rokit/bin",
            "official_mcp": "/usr/local/bin/studio-mcp-official",
            "community_mcp": "/usr/local/bin/robloxstudio-mcp", "enabled": True,
            "checkout_timeout_s": 600, "host": "", "ssh": SSH_DEFAULT,
            "game_push_url": "", "au_push_url": "", "foundry_push_url": "", "foundry_host_dir": "",
            # Distributed Foundry phase b (lane_tunnel.py): off = Studio only, as before
            "lanes": False, "lanes_root": "", "lanes_secrets": "",
            "agent_port": 47811, "kilo_port": 4096, "opencode_port": 4097,
            # b-5: a Windows slot runs Studio natively and holds lanes without Docker
            "os": "linux", "studio": "container",
            # v0.181.347 (D60): a Windows slot's non-admin lanes account (its installer's
            # -LanesUser, reported at ready); lanes_host is derived from it in configured()
            "lanes_user": "",
            # v0.181.343 (D49 W1): the interpreter the slot's gate runs (a Windows slot: its
            # venv's, WINDOWS_DEFAULTS); derived, not a [slots] setting (SLOT_FIELDS)
            "python": "python3"}
# v0.181.343 (D49 W1): a Windows slot's own layout (install/slot.ps1), where its settings name
# none: the game copy, the Foundry checkout push_foundry keeps current, the venv's python and the
# Studio MCP wrappers in C:/Foundry/bin
WINDOWS_DEFAULTS = {"foundry": f"{WINDOWS_HOST_ROOT}/foundry", "path_prefix": "",
                    "python": "C:/Foundry/venv/Scripts/python.exe",
                    # v0.181.345: Studio's reopen may wait out a Studio update (the client
                    # answers within 25 min, mcp_relay.REOPEN_WAIT_S) after a Rojo restart (5)
                    "checkout_timeout_s": 2100,
                    "official_mcp": "C:/Foundry/bin/studio-mcp-official",
                    "community_mcp": "C:/Foundry/bin/robloxstudio-mcp"}
WINDOWS_BIN = "C:/Foundry/bin"
SLOT_PROC = WINDOWS_BIN + "/slot-proc"          # busy / kill by command line (PowerShell)
FOUNDRY_SLOT_WIN = WINDOWS_BIN + "/foundry-slot"  # v0.181.346 (D49 W3): status, reseed, doctor
WINDOWS_SLOT_ENV = WINDOWS_HOST_ROOT + "/slot.env"  # the project marker slot.ps1 writes
# v0.181.347 (D60): the non-admin Windows account a Windows slot's lanes and gate pipeline run
# as (install/slot.ps1 -LanesUser): a local account name, as the installer checks it
LANES_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$")
# v0.181.351: the lanes account is checked over the admin's ssh (foundry-slot status's
# "lanes-account: <name> <verdict>" line, from C:/Foundry/bin/account-check.ps1, read by the
# upkeep: slotkeep.parse_lanes_check). A remote Windows slot takes lane work only while the last
# check of its current lanes account says "standard" and is younger than this. No value the
# slot reports to the router decides it.
LANES_CHECK_MAX_AGE_S = 24 * 3600
LANES_CHECK_META = "slot_lanes_checks"      # the coordinator's store: {slot id: check}
# {slot id: {"user", "verdict", "at", "host"}}: this process's copy of the checks, filled from the
# coordinator's store (bind_store) and by the upkeep (remember_lanes_check)
_LANES_CHECKS: dict = {}
_LANES_STORE: list = [None]
# v0.181.351 (review): a remote Windows slot whose `foundry-slot status` (run as its admin) keeps
# failing: {slot id: {"since", "error", "host"}}, the first failure since the last good read,
# kept in the coordinator's store beside the checks, so the refusal can say why no check comes
STATUS_FAIL_META = "slot_status_failures"
_STATUS_FAILS: dict = {}
# v0.181.344 (D58): the relay connector the gate's MCP servers are reached through on a
# Windows slot (foundry_client/mcp_relay.py, run from the slot's Foundry checkout)
RELAY_MODULE = "foundry_client.mcp_relay"
# 2026-11-14 item 24b: the slot's Lune spec caches ([studio_calls] shared_lune_cache), ONE FOLDER PER
# LANE under this base: the runner keeps one entry per spec name, so lanes with different trees that
# shared one folder would overwrite each other. In /home/studio (the persistent studio-home volume),
# outside the checkout, so `git clean` never empties it. "~/" = the slot's $HOME.
SLOT_LUNE_CACHE = "~/.cache/au-lune-spec-cache"
FOUNDRY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NO_WINDOW = _plat.NO_WINDOW


# ----------------------------------------------------------------------------- config

def game_repo_name(project: str) -> str:
    """The game's folder name on a slot (the host's <name>.git mirror and the container's
    ~/work/<name> checkout): AnimalUprising for that project and when none is given (every
    slot so far), else the project id. setup-host.sh, slot.ps1, entrypoint.sh and
    foundry_router/machines.py use the same rule. The router writes a slot's game_push_url (and,
    for another game, its repo) from it when the slot is added on Access → Machines; a slot
    configured by hand gets the project's name (v0.181.306; before, always AnimalUprising's)."""
    p = str(project or "").strip()
    return "AnimalUprising" if p.lower() in ("", "animaluprising") else p


def game_folder(project: str, url: str = "") -> str:
    """The game's folder on a slot as the slot host names it (setup-host.sh): the push URL's
    <name>.git when it ends so and the name is plain (letters, digits, _ . -), else
    game_repo_name(project). A hand-set mirror URL then names the same /work/<name> and
    checkout on both sides."""
    base = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    base = base.rsplit(":", 1)[-1] if "/" not in str(url or "") else base
    if base.endswith(".git"):
        name = base[:-4]
        if name and re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return name
    return game_repo_name(project)


def game_push_url(slot: dict) -> str:
    """The host's bare game mirror a remote slot's track commit is pushed to: game_push_url,
    else the old key au_push_url (v0.181.306), else "" (a local slot)."""
    return str(slot.get("game_push_url") or slot.get("au_push_url") or "")


def configured(profile) -> dict:
    """{slot_id: settings} from the profile's [slots] table (enabled ones only)."""
    raw = (getattr(profile, "raw", None) or {}).get("slots") or {}
    # v0.181.306: the game's folder name (AnimalUprising for AU, as every slot so far)
    name = game_repo_name(str(getattr(profile, "id", "") or ""))
    out = {}
    for sid, cfg in raw.items() if isinstance(raw, dict) else []:
        if not isinstance(cfg, dict):
            continue
        s = {**DEFAULTS, **cfg}
        if not cfg.get("repo"):
            s["repo"] = f"/home/studio/work/{game_folder(name, game_push_url(s))}"
        if s.get("os") == "windows":
            s.update({k: v for k, v in WINDOWS_DEFAULTS.items() if k not in cfg})
            if not cfg.get("repo"):
                s["repo"] = f"{WINDOWS_HOST_ROOT}/work/{game_folder(name, game_push_url(s))}"
        if s.get("enabled") is False or (not s.get("container") and s.get("os") != "windows"):
            continue                # a Windows slot (b-5) has no container: Studio runs natively
        host = str(s.get("host") or "").strip()
        url = game_push_url(s)
        if host and s.get("os") == "windows":
            # b-5: install/slot.ps1's layout; scp-style URLs (the slot's ssh shell is Git for
            # Windows' bash, which takes C:/ paths; an ssh:// URL would make them /C:/...)
            url = url or f"{host}:{WINDOWS_HOST_ROOT}/{name}.git"
            # v0.181.347 (D60): the lanes account at the same address, for what runs "in the
            # slot" (exec_argv: the checkout, the gate's pipeline) and the lanes (their store,
            # tunnel and secrets); the admin account in `host` keeps the upkeep
            s["lanes_host"] = lanes_host(s)
            s["foundry_push_url"] = s.get("foundry_push_url") or f"{host}:{WINDOWS_HOST_ROOT}/foundry.git"
            s["foundry_host_dir"] = s.get("foundry_host_dir") or f"{WINDOWS_HOST_ROOT}/foundry"
        elif host:                  # remote: setup-host.sh's mirrors unless set explicitly
            url = url or f"ssh://{host}{HOST_ROOT}/{name}.git"
            s["foundry_push_url"] = s.get("foundry_push_url") or f"ssh://{host}{HOST_ROOT}/foundry.git"
            s["foundry_host_dir"] = s.get("foundry_host_dir") or f"{HOST_ROOT}/foundry"
        if url:                     # both names, for readers of either
            s["game_push_url"] = s["au_push_url"] = url
        if s.get("os") == "windows":
            # v0.181.351: the coordinator's own last check of the lanes account (never a value
            # from the project's settings, which the router writes from what a slot reports)
            s["lanes_check"] = lanes_check_of(str(sid))
        else:
            s.pop("lanes_check", None)
        out[str(sid)] = s
    return out


def slot_id_of(c, P) -> str:
    """The slot a TRACK project is bound to ('' for main or an unbound track)."""
    tracks = getattr(c, "tracks", None)
    if tracks is None or not tracks.is_track(P):
        return ""
    name = tracks.track_name(P)
    try:
        row = c.store.track(P.id, name)
    except Exception:                                             # noqa: BLE001
        return ""
    return str(((row or {}).get("data") or {}).get("slot") or "")


def main_slot_id(profile) -> str:
    """The slot the MAIN sprints' Studio runs on ([studio] main_slot, LINUX_WORKSTATION_PLAN W2;
    '' = the workstation's own Studio)."""
    raw = getattr(profile, "raw", None) or {}
    return str((raw.get("studio") or {}).get("main_slot") or "").strip()


def is_main(c, P) -> bool:
    tracks = getattr(c, "tracks", None)
    try:
        return tracks is None or not tracks.is_track(P)
    except Exception:                                             # noqa: BLE001
        return True


def slot_for(c, P) -> Optional[dict]:
    """(slot settings + `id`) for a track bound to an enabled slot, or for the MAIN project when
    [studio] main_slot names an enabled slot (W2); else None. A track never takes the main slot
    (tracks share main's settings): an unbound track has no Studio."""
    sid = slot_id_of(c, P)
    if not sid and is_main(c, P):
        sid = main_slot_id(P.profile)
    if not sid:
        return None
    s = configured(c.tracks.main_of(P).profile if getattr(c, "tracks", None) else P.profile).get(sid)
    return {**s, "id": sid} if s else None


def lanes_refusal(slot: Optional[dict]) -> str:
    """v0.181.347 (D60): why a Windows slot takes no work at all, '' when it can: its lanes and
    its gate's pipeline run as a non-admin lanes account (install/slot.ps1 -LanesUser, reported
    as lanes_user); without one they would run as the elevated admin. A Linux slot, or a
    Windows slot on this PC (no host: nothing runs as a slot's admin), ''.
    v0.181.351: and only while the coordinator's last check of that account (over the admin's
    ssh, lanes_check_refusal) says it is a standard account, from the last 24 hours."""
    if slot and slot.get("os") == "windows" and str(slot.get("host") or "").strip():
        name = f"slot {slot['id']}" if slot.get("id") else "this slot"
        if not lanes_host(slot):
            if _is_admin_user(slot):
                return (f"{name}'s lanes account is the administrator account the coordinator "
                        "logs in as: its lanes and gates would run as its administrator (run "
                        "install\\slot.ps1 -LanesUser <another account> on it, D60)")
            return (f"{name} is a Windows slot with no lanes account: its lanes and gates would "
                    "run as its administrator (run install\\slot.ps1 -LanesUser <account> on "
                    "it, D60)")
        return lanes_check_refusal(slot)
    return ""


# ----------------------------------------------------------------------------- lanes checks

def _addr(host: str) -> str:
    """The address part of `user@address` (lower case): what a check is bound to."""
    return str(host or "").strip().split("@")[-1].strip().lower()


def _check_shape(check) -> Optional[dict]:
    """A stored check as lanes_check_refusal reads it, or None when it is not one."""
    if not isinstance(check, dict):
        return None
    user, verdict, at = check.get("user"), check.get("verdict"), check.get("at")
    if not isinstance(user, str) or not isinstance(verdict, str) or \
            not isinstance(at, (int, float)) or isinstance(at, bool) or \
            not -1e12 < float(at) < 1e12:           # NaN and infinities too
        return None
    return {"user": user[:20], "verdict": verdict[:300], "at": float(at),
            "host": str(check.get("host") or "")[:200]}


def bind_store(store) -> None:
    """v0.181.351: read the lanes checks kept in the coordinator's store (LANES_CHECK_META) into
    this process's copy, once per store; remember_lanes_check then writes there too. The
    coordinator (cli.build) and its upkeep, slot fill and reseed call it; a CLI command built
    the same way reads what the running coordinator found. Never raises."""
    if store is None or _LANES_STORE[0] is store:
        return
    _LANES_STORE[0] = store
    try:
        data = json.loads(store.meta(LANES_CHECK_META) or "{}")
    except Exception:                                             # noqa: BLE001
        data = {}
    for sid, check in (data.items() if isinstance(data, dict) else []):
        ok = _check_shape(check)
        cur = _LANES_CHECKS.get(str(sid))
        if ok and (cur is None or ok["at"] >= cur["at"]):
            _LANES_CHECKS[str(sid)] = ok
    try:                                # v0.181.351 (review): the status reads that keep failing
        fails = json.loads(store.meta(STATUS_FAIL_META) or "{}")
    except Exception:                                             # noqa: BLE001
        return
    for sid, f in (fails.items() if isinstance(fails, dict) else []):
        ok = _fail_shape(f)
        if ok and str(sid) not in _STATUS_FAILS:
            _STATUS_FAILS[str(sid)] = ok


def _fail_shape(f) -> Optional[dict]:
    """A stored status failure as lanes_check_refusal reads it, or None when it is not one."""
    if not isinstance(f, dict):
        return None
    since, error = f.get("since"), f.get("error")
    if not isinstance(error, str) or not isinstance(since, (int, float)) or \
            isinstance(since, bool) or not -1e12 < float(since) < 1e12:
        return None
    return {"since": float(since), "error": _one_line(error, 160),
            "host": str(f.get("host") or "")[:200]}


def _one_line(text: str, n: int) -> str:
    """Printable ASCII on one line, cut to n: text from a slot (an ssh error) shown in a refusal."""
    return re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7e]", " ", str(text or ""))).strip()[:n]


def _save_fail(sid: str) -> None:
    """Write slot `sid`'s status failure (or its absence) to the bound store."""
    store = _LANES_STORE[0]
    if store is None:
        return
    try:
        data = json.loads(store.meta(STATUS_FAIL_META) or "{}")
        data = data if isinstance(data, dict) else {}
        if str(sid) in _STATUS_FAILS:
            data[str(sid)] = _STATUS_FAILS[str(sid)]
        elif str(sid) in data:
            del data[str(sid)]
        else:
            return
        store.set_meta(STATUS_FAIL_META, json.dumps(data, sort_keys=True))
    except Exception:                                             # noqa: BLE001
        pass


def remember_status_failure(sid: str, error: str, host: str,
                            at: Optional[float] = None) -> Optional[dict]:
    """v0.181.351 (review): the upkeep could not read slot `sid`'s `foundry-slot status` as its
    admin. The first failure since the last good read is kept (its time and error, so the
    refusal's text stays the same while the reads keep failing); a failure at another address
    starts again. In this process and in the bound store. Returns what is kept."""
    cur = _STATUS_FAILS.get(str(sid))
    if cur is not None and _addr(cur["host"]) == _addr(host):
        return dict(cur)
    ok = _fail_shape({"since": time.time() if at is None else float(at),
                      "error": error or "no answer", "host": host})
    if ok is None:
        return None
    _STATUS_FAILS[str(sid)] = ok
    _save_fail(sid)
    return dict(ok)


def clear_status_failure(sid: str) -> None:
    """v0.181.351 (review): a good status read of slot `sid`: its failures are over (also one
    another process of this coordinator wrote to the store)."""
    _STATUS_FAILS.pop(str(sid), None)
    _save_fail(sid)


def status_failure_of(sid: str) -> Optional[dict]:
    """The status failure of slot `sid` this process knows ({"since", "error", "host"}), or None."""
    f = _STATUS_FAILS.get(str(sid))
    return dict(f) if f else None


def remember_lanes_check(sid: str, check: dict) -> Optional[dict]:
    """v0.181.351: keep the upkeep's check of slot `sid`'s lanes account ({"user", "verdict",
    "at", "host"}; "at" is wall-clock epoch seconds, as every process compares it) in this
    process and in the bound store. Returns what was kept (None for a malformed check)."""
    ok = _check_shape(check)
    if ok is None:
        return None
    _LANES_CHECKS[str(sid)] = ok
    store = _LANES_STORE[0]
    if store is not None:
        try:
            data = json.loads(store.meta(LANES_CHECK_META) or "{}")
            data = data if isinstance(data, dict) else {}
            data[str(sid)] = ok
            store.set_meta(LANES_CHECK_META, json.dumps(data, sort_keys=True))
        except Exception:                                         # noqa: BLE001
            pass
    return ok


def lanes_check_of(sid: str) -> Optional[dict]:
    """The last check of slot `sid`'s lanes account this process knows, or None."""
    c = _LANES_CHECKS.get(str(sid))
    return dict(c) if c else None


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def lanes_check_refusal(slot: dict, now: Optional[float] = None) -> str:
    """v0.181.351: why a remote Windows slot with a lanes account takes no lane work yet, from
    the coordinator's last check of that account ('' when it is a standard account checked in
    the last LANES_CHECK_MAX_AGE_S). The check is the slot's "lanes_check" (configured() puts
    the coordinator's there; `slots run` gets it on its command line), else this process's
    copy for the slot's id. It counts only for the slot's current lanes account and address.
    v0.181.351 (review): while the slot's status reads (as its admin) keep failing, a missing or
    stale check says so, with since when and the first failure's error."""
    name = str(slot.get("id") or "this slot")
    user = str(slot.get("lanes_user") or "").strip()
    # v0.181.351 (code review): the newer of the slot's copy (configured() at some point, a
    # tunnel keeps its own; `slots run` has it from its command line) and this process's
    check = _check_shape(slot.get("lanes_check"))
    live = _check_shape(lanes_check_of(str(slot.get("id") or "")))
    if live is not None and (check is None or live["at"] > check["at"]):
        check = live
    if check is not None and check["host"] and \
            _addr(check["host"]) != _addr(str(slot.get("host") or "")):
        check = None                    # another machine's check (the slot's address changed)
    fail = _fail_shape(status_failure_of(str(slot.get("id") or "")))
    if fail is not None and (_addr(fail["host"]) != _addr(str(slot.get("host") or ""))
                             or (check is not None and fail["since"] < check["at"])):
        fail = None                     # another address's, or older than the last good read
    unread = (f"its status cannot be read as the admin since {_when(fail['since'])}: "
              f"{fail['error'] or '?'}") if fail else ""
    if check is None or check["user"].lower() != user.lower():
        other = ""
        if check is not None:           # the slot's own slot.env names another account
            other = (" (the slot names no lanes account" if check["user"] in ("-", "?") else
                     f" (the slot names {check['user']} as its lanes account") + \
                f": run install\\slot.ps1 -LanesUser {user} on it)"
        if unread:
            return f"{name}: its lanes account {user} is not checked: {unread}" + other
        return (f"{name}: its lanes account {user} is not checked yet (the upkeep checks it "
                f"over the admin's ssh when the slot is idle)" + other)
    verdict = check["verdict"]
    if verdict.startswith("admin:"):
        return (f"{name}: its lanes account {user} is an administrator "
                f"({verdict[6:].strip() or '?'}): make it a standard account")
    if verdict != "standard":
        reason = verdict[8:].strip() if verdict.startswith("unknown:") else verdict
        return f"{name}: its lanes account {user} could not be checked: {reason or '?'}"
    now = time.time() if now is None else now
    if now - check["at"] > LANES_CHECK_MAX_AGE_S:
        return (f"{name}: its lanes account {user} was last checked {_when(check['at'])}; "
                + (unread or "checked again when the slot is idle"))
    return ""


class LanesRefused(OSError):
    """v0.181.347 (D60): a command for a Windows slot's lanes account asked for on a slot that
    has none (lanes_refusal says why). An OSError, so a caller that reports a failed ssh
    reports this too: it is never run as the slot's administrator instead."""


def studio_refusal(slot: Optional[dict]) -> str:
    """v0.181.343 (D49 W1): why a track's Studio work (its gate, its Studio MCP) cannot run on
    this slot, '' when it can. v0.181.345 (D49 W2): a Windows slot runs its Studio gate too
    (contrib/studio-slot/windows/slot-checkout and studio-reopen; Studio's MCP servers and its
    reopen go through the Foundry Client in the Studio account's session, D58/D59) once its
    installer ran with -StudioUser: it reports studio_gate at ready (or the owner sets it on
    Access → Machines). Without it the slot holds lanes but gets no Studio work."""
    why = lanes_refusal(slot)           # v0.181.347 (D60): no work at all without one
    if why:
        return why
    if slot and slot.get("os") == "windows" and slot.get("studio_gate") is not True:
        name = f"slot {slot['id']}" if slot.get("id") else "this slot"
        return (f"{name} is a Windows slot that runs no Studio gate: its installer ran without "
                "-StudioUser (run install\\slot.ps1 -StudioUser <account> on it, D59)")
    return ""


def sync_refusal(slot: Optional[dict], profile) -> str:
    """v0.181.354 (D62, D64): why a project cannot bind this slot for the way it syncs Studio,
    '' when it can. A project whose `[roblox] studio_sync` is manual has its implementer copy
    the scripts into Studio with the Studio MCP's script-edit tools; a Windows slot's relay
    refuses those tools (D64), so nothing could copy them there. One check for every binding
    path: tracks create --slot, set-slot, slot fill and the slot pool's assigned. `profile` is
    the project's (P.profile, or P)."""
    if not slot or slot.get("os") != "windows":
        return ""
    from foundry_automation.studio_sync import mode_of
    if mode_of(profile) != "manual":
        return ""
    name = f"slot {slot['id']}" if slot.get("id") else "this slot"
    prof = getattr(profile, "profile", None) or profile
    pid = str(getattr(prof, "id", "") or "") or "the project"
    return (f"{name} is a Windows slot and {pid} syncs Studio by hand ([roblox] studio_sync = "
            "manual): the slot's Studio MCP relay refuses the script-edit tools on a Windows "
            "slot (D64), so nothing could copy the scripts into its Studio; set studio_sync to "
            "rojo or mcp_push (Automation → Settings) to use it")


def blender_refusal(slot: Optional[dict]) -> str:
    """v0.181.345: why a sprint needing Blender cannot run on this slot, '' when it can. A
    Windows slot runs no Blender pipeline (slot_blender needs a container; Blender is outside
    D49), so slot fill gives it no sprint that needs Blender."""
    if slot and slot.get("os") == "windows":
        name = f"slot {slot['id']}" if slot.get("id") else "this slot"
        return f"{name} is a Windows slot, which runs no Blender pipeline (outside D49)"
    return ""


_TOOL_SOURCE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
TOOLS_ENV = "FOUNDRY_SLOT_TOOL_SOURCES"
EVIDENCE_ENV = "FOUNDRY_SLOT_EVIDENCE"


def tool_sources(value) -> str:
    """The owner's allowed tool sources ([automation] slot_tool_sources, or the gate process's
    environment value) as slot-checkout's --tool-sources word: owner/repo names with one blank
    between them. Anything that is not such a name is left out. v0.181.388."""
    items = re.split(r"[\s,]+", value) if isinstance(value, str) else list(value or [])
    out = []
    for x in items:
        x = str(x or "").strip()
        if _TOOL_SOURCE.match(x) and x.lower() not in out:
            out.append(x.lower())
    return " ".join(out[:50])


def tools_refusal(text: str) -> str:
    """slot-checkout's "SLOT-TOOLS ..." line in words, or '' when it said none."""
    said = [ln for ln in (text or "").splitlines() if ln.startswith("SLOT-TOOLS ")]
    if not said:
        return ""
    what = said[-1][len("SLOT-TOOLS "):].strip()[:300]
    if what.startswith("new source:"):
        names = what[len("new source:"):].strip()
        return (f"the game's rokit.toml pins a tool from a source the slot has not used ({names}): "
                "the slot stays on its commit until the owner allows the source (project "
                "settings → slot_tool_sources)")
    return (f"the game's tools: {what}. The slot stays on its commit until the commit's tool "
            "list is put right (no setting lifts this)")


def checkout_cmd(slot: dict) -> str:
    """v0.181.345 (D49 W2): the slot's slot-checkout: on a Linux slot the container's own
    (on its PATH), on a Windows slot install/slot.ps1's copy in C:/Foundry/bin."""
    return WINDOWS_BIN + "/slot-checkout" if slot.get("os") == "windows" else "slot-checkout"


def lock_name(slot: dict) -> str:
    return LOCK_PREFIX + str(slot["id"])


# ----------------------------------------------------------------------------- commands

def ssh_cmd(slot: dict) -> list:
    """The ssh command of a remote slot (a list; a string is split shell-style). A slot with the
    default command gets Foundry's own key and, once the router knows the slot's host key, a
    strict check against Foundry's known_hosts (slot_ssh.py, v0.162.0); a custom `ssh` setting
    is used as it is."""
    v = slot.get("ssh") or DEFAULTS["ssh"]
    if not isinstance(v, str) and [str(x) for x in v] == SSH_DEFAULT:
        from . import slot_ssh
        return ["ssh"] + slot_ssh.ssh_options(str(slot.get("host") or ""))
    return shlex.split(v) if isinstance(v, str) else [str(x) for x in v]


def git_ssh_env(slot: dict) -> dict:
    """The environment for a git push to the slot's mirrors: the same ssh as every other slot
    command (GIT_SSH_COMMAND), so git uses Foundry's key and known_hosts too. That command goes for
    every server git talks to meanwhile: a copy that lacks old files must not fetch one of them from
    the project's server then (GIT_NO_LAZY_FETCH; full_copy.bring does, with the project's access)."""
    cmd = ssh_cmd(slot)
    exe = shutil.which(cmd[0]) or cmd[0]
    return {**os.environ, "GIT_SSH_COMMAND": shlex.join([exe.replace("\\", "/")] + cmd[1:]),
            "GIT_NO_LAZY_FETCH": "1"}


def lanes_host(slot: dict) -> str:
    """v0.181.347 (D60): `<lanes_user>@<the slot's address>` for a Windows slot reached over ssh
    with a lanes account (lanes_user, a local account name); '' otherwise. Always derived from
    lanes_user and host (a lanes_host key, as configured() writes for the page, is never read
    back). The admin account itself (host's user) is no lanes account."""
    if slot.get("os") != "windows":
        return ""
    host = str(slot.get("host") or "").strip()
    lu = str(slot.get("lanes_user") or "").strip()
    if not host or not LANES_USER_RE.fullmatch(lu) or _is_admin_user(slot):
        return ""
    return f"{lu}@{host.split('@')[-1]}"


def _is_admin_user(slot: dict) -> bool:
    """lanes_user names the account in host (the admin the upkeep logs in as)."""
    host = str(slot.get("host") or "").strip()
    lu = str(slot.get("lanes_user") or "").strip()
    return bool(lu) and "@" in host and host.split("@")[0].strip().lower() == lu.lower()


def lanes_slot(slot: dict) -> dict:
    """v0.181.347 (D60): the slot as its lanes account reaches it: a Windows slot with a lanes
    account gets that account as its host; a Windows slot reached over ssh without one raises
    LanesRefused (never its admin instead); any other slot is returned as it is."""
    why = lanes_refusal(slot)          # v0.181.351: the account's check first, then its host
    if why:
        raise LanesRefused(why)
    lh = lanes_host(slot)
    if lh:
        return {**slot, "host": lh}
    return slot


def host_argv(slot: dict, args: list) -> list:
    """argv that runs `args` on the machine that runs the slot's docker: as-is on this PC, else
    `ssh <host> <args, shell-quoted>` (ssh hands the remote side one command string)."""
    host = str(slot.get("host") or "").strip()
    if not host:
        return list(args)
    return ssh_cmd(slot) + [host, shlex.join([str(a) for a in args])]


def limited(slot: dict) -> bool:
    """v0.181.375 (D73): this workstation is a user's: its ssh key starts Foundry's own slot commands on
    a slot host and no shell (contrib/studio-slot/proxmox/slot-access.py)."""
    if slot.get("limited") is not None:            # a gate's own process is told on its command line
        return bool(slot["limited"])
    if not str(slot.get("host") or "").strip() or slot.get("os") == "windows":
        return False
    from . import slot_ssh
    return slot_ssh.limited()


def word_argv(slot: dict, word: str, *args) -> list:
    """The same step on the slot's host as a script of ours, asked for by its name (`limited`)."""
    return host_argv(slot, ["foundry-slot-access", word, "--root", host_root(slot), *args])


def exec_argv(slot: dict, args: list, interactive: bool = False) -> list:
    """argv for `docker exec [-i] <container> <args>` on the slot's machine; on a Windows slot
    (no Docker, b-5) the command runs on the host itself, in its ssh shell (Git for Windows'
    bash, install/slot.ps1)."""
    if slot.get("os") == "windows" and not slot.get("container"):
        # v0.181.347 (D60): as the slot's non-admin lanes account (the twin of a Linux slot's
        # container user), never the elevated admin the upkeep logs in as
        return host_argv(lanes_slot(slot), [str(a) for a in args])
    return host_argv(slot, ["docker", "exec"] + (["-i"] if interactive else [])
                     + [slot["container"]] + [str(a) for a in args])


def lune_lane(worktree: str) -> str:
    """The lane name for the slot's per-lane Lune cache: the basename of a host worktree path under a
    `.tracks` folder (either slash, any letter case), else "main"; only [A-Za-z0-9_.-] (2026-11-14)."""
    parts = [x for x in re.split(r"[\\/]+", str(worktree or "")) if x]
    name = parts[-1] if len(parts) >= 2 and parts[-2].lower() == ".tracks" else ""
    if not name and len(parts) >= 3 and parts[-3].lower() == ".lanes":
        # a remote lane's read mirror <ws>/.lanes/<slot>/<lane> (Distributed Foundry phase c)
        name = f"{parts[-2]}-{parts[-1]}"
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return "main" if not name.strip(".") else name


def wrap_pipeline(slot: dict, pipeline_args: list, worktree: str, task: str, head: str,
                  lune_cache: bool = False, lane_worktree: str = "", sync: str = "") -> list:
    """The host command that runs `pipeline_args` (the `studio_calls pipeline ...` argv after the
    module, with --repo set to the HOST worktree) inside the slot and copies the outputs back.
    v0.181.329 (plan 11 R1): sync = "mcp_push" (the project's studio_sync) has the slot push
    instead of serving Rojo, when the slot can (a Linux container slot with no lane on it)."""
    remote = []
    if str(slot.get("host") or "").strip():
        remote = ["--host", str(slot["host"]), "--ssh", shlex.join(ssh_cmd(slot)),
                  # the old flag name: every release's `slots run` takes it (a rollback
                  # leaves a newer coordinator running against older code on disk)
                  "--au-push-url", game_push_url(slot),
                  "--foundry-push-url", slot.get("foundry_push_url") or "",
                  "--foundry-host-dir", slot.get("foundry_host_dir") or ""] \
            + (["--limited"] if limited(slot) else [])
    return [sys.executable, "-m", "foundry_coordinator.slots", "run",
            "--container", slot["container"], "--slot-repo", slot["repo"],
            "--foundry", slot["foundry"], "--path-prefix", slot.get("path_prefix") or "",
            "--worktree", worktree, "--task", task, "--head", head,
            "--checkout-timeout", str(int(slot.get("checkout_timeout_s") or 600))] \
        + remote + (["--lune-cache-dir", SLOT_LUNE_CACHE + "/" + lune_lane(worktree)] if lune_cache else []) \
        + (["--lane-worktree", lane_worktree] if lane_worktree else []) \
        + (["--sync", "mcp_push", "--studio-id", str(slot.get("id") or slot["container"])]
           if sync == "mcp_push" and push_capable(slot, lane_worktree) else []) \
        + (["--os", "windows", "--python", str(slot.get("python") or WINDOWS_DEFAULTS["python"])]
           if slot.get("os") == "windows" else []) \
        + (["--lanes-user", str(slot["lanes_user"]).strip()]       # v0.181.347 (D60)
           if slot.get("os") == "windows" and lanes_host(slot) else []) \
        + _lanes_check_args(slot) \
        + ["--"] + list(pipeline_args)


def _lanes_check_args(slot: dict) -> list:
    """v0.181.351: the coordinator's last check of a remote Windows slot's lanes account, for
    the gate's own `slots run` process, which checks it again before anything runs (it has no
    store). Nothing for any other slot, or without a check (`slots run` then refuses)."""
    if slot.get("os") != "windows" or not lanes_host(slot):
        return []
    check = _check_shape(slot["lanes_check"] if "lanes_check" in slot
                         else lanes_check_of(str(slot.get("id") or "")))
    if check is None:
        return []
    return ["--lanes-verdict", check["verdict"], "--lanes-checked-at", repr(check["at"]),
            "--lanes-checked-user", check["user"]]


def push_capable(slot: dict, lane_worktree: str = "") -> bool:
    """A slot that can push to its Studio (R1): a Linux container slot, and (v0.181.345, D49 W2)
    a Windows slot, whose slot-checkout answers "(sync mcp_push)" too (an older one does not,
    and its gate then serves Rojo: _run_gate's handshake). v0.181.337 (gap audit): a lane whose
    worktree is on the slot pushes too: its gate checks out the lane's commit in the slot's
    game copy like any slot gate, the push runs there, and the hand-edit record goes through
    the lane's read mirror here, a worktree of the main checkout (the same record; the commit
    is here first)."""
    return bool(slot.get("container")) or slot.get("os") == "windows"


def lune_cache_export(path: str, seed_from: str = "", game: bool = False) -> str:
    """Shell text that exports AU_LUNE_CACHE_DIR=`path` on the slot ("" for no path). The first time
    (folder absent) it creates it and copies `seed_from` (the checkout's spec cache) in without
    overwriting, so a new lane starts warm. A failed mkdir leaves the variable unset (the checkout's
    own cache as before); the copy is guarded and never fails the command. 2026-11-14 item 24b."""
    if not path:
        return ""
    q = '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)
    seed = (f"{{ cp -rn {shlex.quote(seed_from)}/. {q}/ 2>/dev/null || true; }}; "
            if seed_from else "true; ")
    return (f"if [ ! -d {q} ]; then mkdir -p {q} 2>/dev/null && {seed}fi; "
            f"if [ -d {q} ]; then export AU_LUNE_CACHE_DIR={q}"
            + (f" GAME_LUNE_CACHE_DIR={q}" if game else "") + "; fi; ")


def slot_pipeline_args(args: list, slot_repo: str) -> list:
    """The pipeline argv with --repo pointing at the slot's checkout."""
    out = list(args)
    for i, a in enumerate(out[:-1]):
        if a == "--repo":
            out[i + 1] = slot_repo
    return out


def _slot_of(x) -> dict:
    """A slot dict from a slot dict or a bare (local) container name."""
    return x if isinstance(x, dict) else {"container": str(x)}


def _docker(slot, script: str, timeout: Optional[float] = None,
            stdout=None) -> subprocess.CompletedProcess:
    return subprocess.run(exec_argv(_slot_of(slot), ["bash", "-lc", script]),
                          stdin=subprocess.DEVNULL,
                          stdout=stdout if stdout is not None else subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout, creationflags=_NO_WINDOW)


def _git(cwd: str, *args, timeout: float = 300, env: Optional[dict] = None
         ) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd] + list(args), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                          creationflags=_NO_WINDOW, env=env)


# What a slot's copy with a shortened history (slot_clean.py) answers when a branch started before
# the cut: git sent only what the full history here says is missing there.
HISTORY_CUT = re.compile(r"missing necessary objects|unpacker error|unresolved deltas|remote unpack failed|"
                         r"did not receive expected object|shallow update not allowed", re.I)


def source_in_slot(slot: dict, project: str = "") -> str:
    """The slot's bare copy of the game, as its checkouts see it ('' for a slot on this machine)."""
    url = game_push_url(slot)
    if not url or not str(slot.get("host") or "").strip():
        return ""
    if slot.get("os") == "windows":
        from .slotkeep import bare_path
        return bare_path(slot)
    return "/work/" + game_folder(project, url)


HISTORY_DAYS = 21
_filled: set = set()                    # the slot copies this process has seen something in


def push_game(slot: dict, repo: str, commit: str, ref: str, url: str = "",
              timeout: float = 0, since: float = 0) -> subprocess.CompletedProcess:
    """`commit` of `repo` to `ref` of the slot's bare copy of the game, over whatever is there. When
    the slot refuses it because its history was shortened (slot_clean.py) and the branch started
    before that, the commits it lacks go with it. An empty copy (a new slot) gets the history from
    `since` on (slotkeep.history_from; 0: the last HISTORY_DAYS), not all of it."""
    url, timeout = url or game_push_url(slot), timeout or SLOT_PUSH_TIMEOUT_S
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._/-]*", commit) or not re.fullmatch(r"refs/[0-9A-Za-z._/-]+", ref):
        raise ValueError(f"{commit[:60]!r} to {ref[:60]!r} is no push")
    if url not in _filled and source_in_slot(slot):
        try:
            r = _push_recent(slot, repo, commit, ref, url, since, timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            r = None                                    # the plain push below says what is wrong
        if r is not None and r.returncode == 0:
            return r
    try:
        bring(repo, commit, url, git_ssh_env(slot))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess([], 1, f"{type(e).__name__}: {e}"[:300].encode())
    r = _git(repo, "push", "-q", "--force", *_whole_files(repo), "--", url, f"{commit}:{ref}",
             env=git_ssh_env(slot), timeout=timeout)
    if r.returncode == 0 or not HISTORY_CUT.search((r.stdout or b"").decode("utf-8", "replace")):
        return r
    try:
        again = _push_older(slot, repo, commit, ref, url)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        r.stdout = (r.stdout or b"") + f"\nsending the older history too: {type(e).__name__}: {e}"[:300].encode()
        return r
    return again or r


def _quiet(cwd: str, *args, inp: str = "", env: Optional[dict] = None) -> list:
    """The lines git answers; what it lacks it says, it does not fetch it."""
    r = subprocess.run(["git", "-C", cwd, *args], input=inp.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=900, env={**(env or os.environ), "GIT_NO_LAZY_FETCH": "1"}, creationflags=_NO_WINDOW)
    if r.returncode:
        raise ValueError(f"git {args[0]}: " + r.stderr.decode("utf-8", "replace").strip()[-200:])
    return r.stdout.decode("utf-8", "replace").splitlines()


def named(repo: str, url: str, env: Optional[dict] = None) -> set:
    """The commits the slot's copy names. Asked of git-receive-pack, the program a push talks to: a
    user's own key may start no other one for git (slot-access.py)."""
    return {x.split()[0] for x in _quiet(repo, "ls-remote", "--upload-pack=git-receive-pack", "--", url, env=env)
            if re.match(r"[0-9a-f]{40}\s", x)}


def _whole_files(repo: str) -> list:
    """push's option for a copy that lacks old files: a file is not sent as its difference from an
    older one, which may be missing here."""
    from . import full_copy
    return ["--no-thin"] if full_copy.partial(repo) else []


def _window(repo: str, commit: str, since: float) -> tuple:
    """({commit: its parents} from `since` on, those of the parents that are older)."""
    since = since or time.time() - HISTORY_DAYS * 86400
    new = {x.split()[0]: x.split()[1:] for x in _quiet(repo, "rev-list", "--parents", f"--since={int(since)}", commit)}
    return new, {p for ps in new.values() for p in ps if p not in new} if new else set(
        _quiet(repo, "rev-parse", "--verify", f"{commit}^{{commit}}"))


def bring(repo: str, commit: str, url: str, env: Optional[dict] = None) -> None:
    """Before a push from a copy that lacks old files: those the push will send are fetched."""
    from . import full_copy
    if not full_copy.partial(repo):
        return
    try:
        there = named(repo, url, env)
    except (OSError, ValueError, subprocess.SubprocessError):
        # not told what is there: what the weeks before this commit are made of, not all history
        at = float(_quiet(repo, "show", "-s", "--format=%ct", commit, "--")[-1])
        there = _window(repo, commit, at - HISTORY_DAYS * 86400)[1]
    here = {x.split()[0] for x in _quiet(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                                         inp="".join(o + "\n" for o in sorted(there))) if x.endswith(" commit")}
    full_copy.bring(repo, repo, [commit] + ["^" + o for o in sorted(here)])


def _take_ends(slot: dict) -> None:
    """The slot's copy takes a history that starts somewhere (setup-host.sh sets it too, for the
    hosts this machine has a limited key for)."""
    from .slotkeep import bare_path
    if not limited(slot):
        subprocess.run(host_argv(slot, ["git", "-C", bare_path(slot), "config", "receive.shallowUpdate", "true"]),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=120, creationflags=_NO_WINDOW)


def _push_recent(slot: dict, repo: str, commit: str, ref: str, url: str, since: float,
                 timeout: float) -> Optional[subprocess.CompletedProcess]:
    """The first push to a slot's empty copy, with the history from `since` on. None when there is
    something in it already, or when the project is younger than that. A copy that does not say what
    it has gets the same push: one that has the older history keeps it."""
    import tempfile
    try:
        if named(repo, url, git_ssh_env(slot)):
            _filled.add(url)
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    edge = _window(repo, commit, since)[1]
    if not edge:
        return None
    _take_ends(slot)
    with tempfile.TemporaryDirectory(prefix="foundry-push-", ignore_cleanup_errors=True) as tmp:
        from . import full_copy
        from .slot_clean import beside
        mid = beside(repo, os.path.join(tmp, "p.git"))
        with open(os.path.join(mid, "shallow"), "w", encoding="ascii", newline="\n") as f:
            f.write("".join(o + "\n" for o in sorted(edge)))
        _quiet(mid, "update-ref", "refs/heads/p", commit)
        full_copy.bring(repo, mid, [commit])
        r = _git(mid, "push", "-q", "--force", *_whole_files(repo), "--", url, f"refs/heads/p:{ref}", env=git_ssh_env(slot), timeout=timeout)
    if r.returncode == 0:
        _filled.add(url)
    return r


def _push_older(slot: dict, repo: str, commit: str, ref: str, url: str, source: str = "",
                env: Optional[dict] = None) -> Optional[subprocess.CompletedProcess]:
    """The push again, from a repository that knows where the slot's history ends. It borrows this
    one's commits and names two kinds of ends: the slot's own, and the commits the new ones start
    from, which the slot then keeps as further ends. None when the slot's history is whole."""
    import tempfile
    lanes, source, env = bool(source), source or source_in_slot(slot), env or git_ssh_env(slot)
    if not source:
        return None
    r = _docker(slot, f"cat {shlex.quote(source + '/shallow')}", timeout=120)
    ends = set(re.findall(r"^[0-9a-f]{40}$", (r.stdout or b"").decode("ascii", "replace"), re.M))
    if not ends:
        return None
    if not lanes:                      # a copy shortened by hand may not take new ends yet
        _take_ends(slot)
    git = _quiet
    known = named(repo, url, env) | ends
    here = {x.split()[0] for x in git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                                      inp="\n".join(sorted(known)) + "\n") if x.endswith(" commit")}
    tips = sorted((known - ends) & here)
    # with the whole history: what is new since anything the slot was ever sent
    new = {x.split()[0]: x.split()[1:] for x in git(
        repo, "rev-list", "--parents", "--stdin", inp="\n".join([commit] + ["^" + t for t in tips]) + "\n")}
    with tempfile.TemporaryDirectory(prefix="foundry-push-", ignore_cleanup_errors=True) as tmp:
        from . import full_copy
        from .slot_clean import beside
        mid = beside(repo, os.path.join(tmp, "p.git"))

        # a repository that is itself short (slot_clean.prove, when old history is nowhere any more)
        own = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "shallow")[0]
        mine = set(open(own, encoding="ascii").read().split()) if os.path.exists(own) else set()

        def shallow(oids) -> None:
            with open(os.path.join(mid, "shallow"), "w", encoding="ascii", newline="\n") as f:
                f.write("".join(o + "\n" for o in sorted(set(oids) | mine)))
        shallow(ends & here)
        there = set(git(mid, "rev-list", "--stdin", inp="\n".join(tips) + "\n")) if tips else set()
        edge = {p for ps in new.values() for p in ps if p not in new and p not in there}
        if not new and commit not in there:
            edge = {commit}
        shallow((ends & here) | edge)
        git(mid, "update-ref", "refs/heads/p", commit)
        full_copy.bring(repo, mid, [commit] + ["^" + t for t in tips])
        return _git(mid, "push", "-q", "--force", *_whole_files(repo), "--", url, f"refs/heads/p:{ref}", env=env,
                    timeout=SLOT_PUSH_TIMEOUT_S)


def history_ready(slot: dict, checkout: str, task: str = "") -> str:
    """Before slot-checkout, the slot's checkout is told where the history of the bare copy it borrows
    from ends (a push may have added an end), a missing one is made so that it borrows, and the
    task's own evidence folder is there although the clean-up left the others out. What was said."""
    from .slot_blender import EDGE_FN, SHARE_FN
    source = source_in_slot(slot)
    if not source or not checkout:
        return ""
    own = f"/docs/evidence/{task}/" if _TASK_RE.fullmatch(task or "") else ""
    # v0.181.389: unless the project leaves old evidence out on purpose (studio_calls.
    # slot_evidence_env), a checkout that was thinned is made whole before the gate reads it
    whole = "0" if os.environ.get(EVIDENCE_ENV, "") == "out" else "1"
    r = _docker(slot, f"""CO={shlex.quote(checkout)}; SRC={shlex.quote(source)}; OWN={shlex.quote(own)}; WHOLE={whole}
{SHARE_FN}{EDGE_FN}if [ -s "$SRC/shallow" ]; then
    [ -d "$CO/.git" ] || au_new "$CO" "$SRC" || exit 1
    au_edge "$CO" "$SRC" || exit 1
fi
[ "$(git -C "$CO" config --get core.sparseCheckout 2>/dev/null)" = true ] || exit 0
if [ "$WHOLE" = 1 ]; then
    echo "slot: the checkout gets back the evidence files an earlier clean-up left out"
    git -C "$CO" sparse-checkout disable || exit 1
    exit 0
fi
[ -n "$OWN" ] || exit 0
git -C "$CO" sparse-checkout list | grep -qxF -- "$OWN" || echo "$OWN" | git -C "$CO" sparse-checkout add --stdin
""", timeout=1800)
    said = (r.stdout or b"").decode("utf-8", "replace").strip()[-400:]
    return said or ("" if r.returncode == 0 else f"exit {r.returncode}")


def push_sources(slot: dict, worktree: str, task: str, head: str, since: float = 0) -> tuple:
    """A remote slot's sources, before its gate run: the track's commit -> the host's bare game
    mirror as `slot/<task>` (the slot's origin), and the deployed Foundry's HEAD -> the host's
    Foundry mirror, which `foundry_host_dir` (mounted at `foundry` in the slot) then checks out.
    Returns (ok, detail); a local slot (no host) has nothing to push."""
    if not str(slot.get("host") or "").strip():
        return True, "local slot"
    done = []
    url = game_push_url(slot)
    if url:
        if not _TASK_RE.fullmatch(task or ""):
            return False, f"bad task id {task!r}"
        # 2026-11-21: a lane's FIRST push to a slot's 36 GB copy sends every evidence frame
        # committed since the slot's last lane; FIN-4a's (slot-3) and BAL-2e3's (slot-1) ran
        # far past the 300 s default, and the gate died before it reached Studio
        until = time.time() + GATE_KEY_WAIT_S
        try:
            r = push_game(slot, worktree, head, f"refs/heads/slot/{task}", since=since)
            while r.returncode != 0 and time.time() < until and key_refused(
                    (r.stdout or b"").decode("utf-8", "replace")):
                print(f"SLOT push: {slot['host']} does not let this PC in yet: tried again in "
                      f"{int(GATE_KEY_TRY_S)} s", flush=True)
                time.sleep(GATE_KEY_TRY_S)
                r = push_game(slot, worktree, head, f"refs/heads/slot/{task}", since=since)
        except subprocess.TimeoutExpired:
            # 2026-11-20 FIN-4a: the timeout was not caught, the wrapper died with a
            # traceback and nothing could tell a slow push from a broken gate
            return False, (f"game push: timed out after {int(SLOT_PUSH_TIMEOUT_S)} s (the slot's "
                           f"copy is far behind)")
        except OSError as e:
            return False, f"game push: {type(e).__name__}: {e}"[:300]
        if r.returncode != 0:
            said = (r.stdout or b"").decode("utf-8", "replace")
            return False, "game push: " + said[-300:] + denied(slot, said)
        done.append(f"game {head[:12]} -> slot/{task}")
    if slot.get("foundry_push_url") and slot.get("foundry_host_dir"):
        ok, detail = push_foundry(slot)
        if not ok:
            return False, detail
        done.append(detail)
    return True, "; ".join(done) or "nothing to push"


# Exit code of the host command when push_foundry(guard=True) finds the slot busy.
BUSY_RC = 75
# What runs in a slot container while it is in use (setup-host's foundry-slot uses the same list):
# a gate, slot-checkout, a Blender job, a Studio MCP bridge of a Kilo session.
BUSY_PATTERN = ("foundry_coordinator[.]|slot-checkout|/blender/blender|robloxstudio-mcp|"
                "studio-mcp-official")
# v0.181.346 (D49 W3): on a Windows slot a lane's Kilo starts the relay connector itself (no
# wrapper in its command line), so it is matched too (the Windows foundry-slot uses the same)
WINDOWS_BUSY_PATTERN = BUSY_PATTERN + "|foundry_client[.]mcp_relay +connect"


def host_root(slot: dict) -> str:
    """The slot's folder on its host (setup-host.sh's $ROOT: slot.env, the markers), from
    foundry_host_dir ('' when the slot has none)."""
    fdir = str(slot.get("foundry_host_dir") or "").rstrip("/")
    return fdir.rsplit("/", 1)[0] if "/" in fdir else ""


# The slot host's lock ($ROOT/.slot.lock, flock): foundry-slot holds it across its last busy check
# and `docker compose up`; a gate takes it to write its marker and the idle Foundry push to check
# and move the checkout, so neither can start between foundry-slot's check and its switch.
LOCK_FILE = ".slot.lock"
LOCK_WAIT_S = 300           # a switch (compose up) takes about a minute; a stuck one gives way


def host_lock(slot: dict, wait: int = LOCK_WAIT_S, on_timeout: str = "") -> str:
    """Shell text that takes the slot host's lock on fd 9 for the rest of the `sh -c` (released
    when it exits). A host without flock (not a slot host made by setup-host.sh) runs unlocked.
    `on_timeout` runs when the lock is not had within `wait` seconds (default: carry on)."""
    root = host_root(slot)
    if not root:
        return ""
    if slot.get("os") == "windows":
        return _mkdir_lock(root, wait, on_timeout)
    lock = shlex.quote(root + "/" + LOCK_FILE)
    return (f"if command -v flock >/dev/null 2>&1 && exec 9>>{lock}; then "
            f"flock -w {int(wait)} 9 || {{ {on_timeout or 'true'}; }}; fi; ")


LOCK_STALE_S = 900          # a mkdir lock older than this was left by a holder that died


def _mkdir_lock(root: str, wait: int, on_timeout: str = "") -> str:
    """v0.181.343 (D49 W1): the host lock on a Windows slot, whose Git bash has no flock: an
    atomic mkdir of $ROOT/.slot.lock.d holding an owner token; the shell that made it removes it
    when it exits, only while it still holds its token. Holders keep it for seconds to minutes
    (a marker write, a checkout); one untouched for LOCK_STALE_S was left by a holder that died
    and is taken over by renaming it away (one rename wins) and checking that the renamed lock
    still holds the token that was read and is still that old (else it was a fresh one: put
    back, which fails only when a third shell made a lock in that moment). A lock that vanished
    between the mkdir and the stat is tried again at once (never read as stale). `on_timeout`
    as in host_lock."""
    d = shlex.quote(root + "/" + LOCK_FILE + ".d")
    return (f"_fl={d}; _fk=\"$$.$RANDOM.$RANDOM\"; _fn=0; _fg=; while :; do "
            f"if mkdir \"$_fl\" 2>/dev/null; then printf '%s' \"$_fk\" > \"$_fl/owner\"; _fg=1; break; fi; "
            f"_fn=$((_fn + 1)); if [ \"$_fn\" -gt {int(wait)} ]; then {on_timeout or 'true'}; break; fi; "
            f"if ! _ft=$(stat -c %Y \"$_fl\" 2>/dev/null); then continue; fi; "
            f"if [ $(( $(date +%s) - _ft )) -gt {LOCK_STALE_S} ]; then "
            f"_fo=$(cat \"$_fl/owner\" 2>/dev/null); _fx=\"$_fl.stale.$_fk\"; "
            f"if mv -T \"$_fl\" \"$_fx\" 2>/dev/null; then "
            f"_fy=$(stat -c %Y \"$_fx\" 2>/dev/null || date +%s); "
            f"if [ \"$(cat \"$_fx/owner\" 2>/dev/null)\" = \"$_fo\" ] && "
            f"[ $(( $(date +%s) - _fy )) -gt {LOCK_STALE_S} ]; then rm -rf \"$_fx\"; "
            f"else mv -T \"$_fx\" \"$_fl\" 2>/dev/null || true; fi; fi; continue; fi; "
            f"sleep 1; done; "
            f"if [ -n \"$_fg\" ]; then trap '[ \"$(cat \"$_fl/owner\" 2>/dev/null)\" = \"$_fk\" ] "
            f"&& rm -rf \"$_fl\"' EXIT; fi; ")


CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")       # Docker's own rule


def busy_guard(slot: dict) -> str:
    """Shell text that exits BUSY_RC (printing BUSY: why) when the slot host shows the slot in
    use: a live gate marker or lease (any slot-busy.* whose until= is ahead; foundry-slot reads the
    same files) or a busy process in the container. Fail safe: a docker that does not answer, or
    a process check that errors, counts as busy, never idle."""
    root = host_root(slot)
    out = ""
    if root:
        q = shlex.quote(root)
        out += (f"now=$(date +%s); for f in {q}/slot-busy.*; do "
                f"[ -f \"$f\" ] || continue; u=$(sed -n 's/^until=//p' \"$f\" | tail -1); "
                f"case \"$u\" in ''|*[!0-9]*) u=0 ;; esac; "
                f"if [ \"$u\" -gt \"$now\" ]; then echo \"BUSY: $(basename \"$f\")\"; exit {BUSY_RC}; fi; done; ")
    c = str(slot.get("container") or "")
    if slot.get("os") == "windows":
        # v0.181.343 (D49 W1): Studio and the gates run on the host itself: slot-proc reads
        # every process's command line (0 busy, 10 idle, else it cannot tell: busy)
        out += (f"_pb=$({SLOT_PROC} busy {shlex.quote(WINDOWS_BUSY_PATTERN)} 2>&1); _pr=$?; "
                f"case \"$_pr\" in 0) echo \"BUSY: a gate, Blender job or Studio MCP runs on the "
                f"slot: $(printf '%s' \"$_pb\" | head -1)\"; exit {BUSY_RC} ;; 10) ;; "
                f"*) echo \"BUSY: cannot check the processes on the slot (slot-proc rc $_pr)\"; "
                f"exit {BUSY_RC} ;; esac; ")
    elif c and not CONTAINER_RE.fullmatch(c):
        out += f"echo 'BUSY: cannot check the slot: its container name is not one'; exit {BUSY_RC}; "
    elif c:
        qc = shlex.quote(c)
        out += (f"st=$(docker inspect -f '{{{{.State.Running}}}}' {qc} 2>&1); "
                f"case \"$st\" in false) ;; *'No such'*) ;; "
                f"true) err=$(docker exec {qc} pgrep -f {shlex.quote(BUSY_PATTERN)} 2>&1 >/dev/null); rc=$?; "
                f"if [ \"$rc\" = 0 ]; then echo 'BUSY: a gate, Blender job or Studio MCP runs in {c}'; exit {BUSY_RC}; fi; "
                f"if [ \"$rc\" != 1 ] || [ -n \"$err\" ]; then echo \"BUSY: cannot check the processes in {c} (docker exec rc $rc)\"; exit {BUSY_RC}; fi ;; "
                f"*) echo 'BUSY: docker does not answer about {c}'; exit {BUSY_RC} ;; esac; ")
    return out


# a slot host asks the router every 5 minutes which PCs it lets in, so a slot that just came to a
# project (or a PC that just got one) may be refused for that long
KEY_WAIT_S = 900.0          # from the first refusal: until then it is waited for, then it is an error
GATE_KEY_WAIT_S = 420.0     # a gate that is refused at its start waits this long itself
GATE_KEY_TRY_S = 20.0
_REFUSED = re.compile(r"Permission denied \((?:publickey|password|keyboard-interactive|hostbased|gssapi)[a-z,-]*\)")


def key_refused(text) -> bool:
    """Did ssh itself say that the host does not let this PC in?"""
    return bool(_REFUSED.search(str(text or "")))


def denied(slot: dict, text: str) -> str:
    """" (why)" when the slot's host refused a user's key (v0.181.375), else ""."""
    if not limited(slot) or "Permission denied" not in str(text or ""):
        return ""
    return (" (the slot's host does not allow this PC's own key. It takes it within 5 minutes once the slot is "
            "this user's: Access → Machines, or My account → My slots, shows what it waits for)")


def push_foundry(slot: dict, guard: bool = False, again: bool = True) -> tuple:
    """The deployed Foundry (the files that are running, foundry_snapshot) -> the slot host's
    Foundry mirror, then `foundry_host_dir` (mounted at `foundry` in the slot) checks it out. The
    gate path (push_sources) and the idle upkeep (slotkeep, B3) share it. guard=True first checks
    on the host that the slot is not in use (busy_guard) and leaves the checkout alone if it is:
    (False, "busy: ..."). Returns (ok, detail)."""
    furl, fdir = slot.get("foundry_push_url") or "", slot.get("foundry_host_dir") or ""
    if not (furl and fdir):
        return True, "no Foundry mirror"
    try:
        # the files that are running, not only the last commit (foundry_snapshot)
        snap, snap_note = foundry_snapshot(FOUNDRY_ROOT)
        r = _git(FOUNDRY_ROOT, "push", "-q", "--force", furl, f"{snap}:refs/heads/deploy",
                 env=git_ssh_env(slot))
    except subprocess.TimeoutExpired:
        return False, "Foundry push: timed out after 300 s"
    except OSError as e:
        return False, f"Foundry push: {type(e).__name__}: {e}"[:300]
    if r.returncode != 0:
        said = (r.stdout or b"").decode("utf-8", "replace")
        return False, "Foundry push: " + said[-300:] + denied(slot, said)
    q = shlex.quote(fdir)
    try:
        r = subprocess.run(word_argv(slot, "checkout", *(["--idle"] if guard else [])) if limited(slot) else
                           host_argv(slot, ["sh", "-c",
                           ((host_lock(slot, 60, f"echo 'BUSY: the slot lock is held'; exit {BUSY_RC}")
                             + busy_guard(slot)) if guard else "") +
                           # by its full name: a tag of the same name would win
                           f"git -C {q} fetch -q origin refs/heads/deploy && "
                           f"git -C {q} -c advice.detachedHead=false checkout -q --force --detach FETCH_HEAD && "
                           f"git -C {q} rev-parse --short=12 HEAD"]),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=300, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, "Foundry checkout on the host: timed out after 300 s"
    except OSError as e:
        return False, f"Foundry checkout on the host: {type(e).__name__}: {e}"[:300]
    text = (r.stdout or b"").decode("utf-8", "replace")
    if guard and r.returncode == BUSY_RC:
        return False, "busy: " + (text.strip().splitlines() or ["in use"])[-1].replace("BUSY: ", "")
    if r.returncode != 0:
        return False, "Foundry checkout on the host: " + text[-300:]
    if re.fullmatch(r"[0-9a-f]{40}", snap) and not snap.startswith((text.split() or ["-"])[-1]):
        if again:                     # another coordinator's push came in between
            return push_foundry(slot, guard, again=False)
        return False, f"Foundry checkout on the host: it holds {text.strip()[-60:]}, not {snap[:12]}"
    return True, ("Foundry " + text.strip()[-12:]
                  + (f" (snapshot: {snap_note})" if snap_note else ""))


GATE_MARK_S = 3600          # a marker nobody renewed for an hour is dead (a killed gate)
GATE_REFRESH_S = 900        # the gate renews its marker every 15 minutes while it runs


class GateMark:
    """The gate's own marker on a remote slot's host, $ROOT/slot-busy.gate.<task>-<pid>-<n>, so the
    host's image switch (foundry-slot, foundry-slot-switch.timer) never recreates the container
    under a gate, the long AU push before it included. One file per gate run (lanes can run
    several gates on one slot): a gate removes only its own. Written under the host's lock (so it
    never lands between foundry-slot's last check and its switch), renewed every GATE_REFRESH_S
    while the gate runs; one left by a killed coordinator runs out after GATE_MARK_S and
    foundry-slot clears it later. Best effort: a failed write never stops the gate."""

    _n = 0

    def __init__(self, slot: dict, task: str, project: str = ""):
        import threading
        self.slot, self.root = slot, host_root(slot)
        # v0.181.337 (gap audit): the project whose gate it is (the router's force names it)
        self.project = re.sub(r"[^A-Za-z0-9_.-]", "", str(project or ""))[:64]
        GateMark._n += 1
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(task or "gate"))[:48] or "gate"
        self.name = f"slot-busy.gate.{safe}-{os.getpid()}-{GateMark._n}"
        self.by = "gate " + str(task or "")[:64]
        self.on = bool(str(slot.get("host") or "").strip() and self.root)
        self._stop = threading.Event()
        self._thread = None

    def _write_script(self) -> str:
        f = shlex.quote(self.root + "/" + self.name)
        tmp = shlex.quote(self.root + "/." + self.name + ".tmp")
        return (f"printf 'until=%s\\nby=%s\\nowner=%s\\nproject=%s\\n' "
                f"$(( $(date +%s) + {GATE_MARK_S} )) {shlex.quote(self.by)} "
                f"{shlex.quote(self.name)} {shlex.quote(self.project or '-')} > {tmp} "
                f"&& mv -f {tmp} {f}")

    def _sh(self, script: str, timeout: float, *word) -> int:
        if limited(self.slot):
            argv = word_argv(self.slot, *word, "--name", self.name, "--by", self.by, "--project", self.project)
        else:
            argv = host_argv(self.slot, ["sh", "-c", script])
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
                               creationflags=_NO_WINDOW)
            return r.returncode
        except (subprocess.SubprocessError, OSError):
            return -1

    def start(self) -> "GateMark":
        if not self.on:
            return self
        import threading
        # under the lock: a switch in progress finishes first, none starts after this
        self._sh(host_lock(self.slot) + self._write_script(), LOCK_WAIT_S + 30, "mark", "--wait")
        self._thread = threading.Thread(target=self._renew, daemon=True, name="gate-mark")
        self._thread.start()
        return self

    def _renew(self) -> None:
        while not self._stop.wait(GATE_REFRESH_S):
            self._sh(self._write_script(), 30, "mark")

    def stop(self) -> None:
        if not self.on:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
        self._sh(f"rm -f {shlex.quote(self.root + '/' + self.name)}", 20, "unmark")


def foundry_snapshot(root: str) -> tuple:
    """(what to push, note). 2026-11: a deploy by copy leaves the deploy checkout's files
    ahead of its HEAD, and the slots ran the old commit until somebody committed a "deploy
    snapshot" by hand. A clean checkout gives ("HEAD" commit, ""). Otherwise a commit is
    made of the files as they are on disk - every change to a tracked file, and new files
    inside the code packages (top-level folders with an __init__.py) - with a throwaway
    index, so HEAD, the branch, the real index and the files stay exactly as they are. New
    files anywhere else (state, notes) are not sent; the note counts them. Any failure
    falls back to HEAD."""
    import tempfile

    def git(*args, env=None):
        r = _git(root, *args, timeout=120, env=env)
        return r.returncode, (r.stdout or b"").decode("utf-8", "replace")
    rc, head = git("rev-parse", "HEAD")
    head = head.strip()
    if rc != 0:
        return "HEAD", ""
    rc, status = git("status", "--porcelain", "--untracked-files=all")
    if rc != 0 or not status.strip():
        return head, ""
    try:
        packages = sorted(d for d in os.listdir(root)
                          if os.path.isfile(os.path.join(root, d, "__init__.py")))
    except OSError:
        packages = []
    fd, index = tempfile.mkstemp(prefix="foundry-snapshot-", suffix=".index")
    os.close(fd)
    os.unlink(index)
    env = {**os.environ, "GIT_INDEX_FILE": index,
           "GIT_AUTHOR_NAME": "foundry", "GIT_AUTHOR_EMAIL": "foundry@localhost",
           "GIT_COMMITTER_NAME": "foundry", "GIT_COMMITTER_EMAIL": "foundry@localhost"}
    try:
        for step in (["read-tree", "HEAD"], ["add", "-u"],
                     *([["add", "--"] + packages] if packages else [])):
            rc, out = git(*step, env=env)
            if rc != 0:
                return head, f"not made ({step[0]}: {out.strip()[-80:]})"
        rc, tree = git("write-tree", env=env)
        if rc != 0:
            return head, "not made (write-tree)"
        rc, names = git("diff", "--name-status", "--no-renames", head, tree.strip())
        changed = [l for l in names.splitlines() if l.strip()]
        if rc != 0 or not changed:
            return head, ""
        rc, sha = git("commit-tree", tree.strip(), "-p", head, "-m",
                      "the files running on the workstation (made for the slot push)", env=env)
        if rc != 0 or not sha.strip():
            return head, "not made (commit-tree)"
        new = len([l for l in changed if l.startswith("A")])
        left = [l[3:].strip() for l in status.splitlines() if l.startswith("??")
                and not any(l[3:].strip().startswith(p + "/") for p in packages)]
        note = f"{len(changed) - new} changed, {new} new"
        if left:
            note += f"; not sent: {len(left)} new file(s) outside the code packages ({', '.join(left[:3])})"
        return sha.strip(), note
    finally:
        try:
            os.unlink(index)
        except OSError:
            pass


_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SLOT_PUSH_TIMEOUT_S = 3600     # the gate's own 75-minute limit still bounds the whole run


def copy_back(slot, slot_repo: str, worktree: str, task: str) -> list:
    """Stream the run's outputs out of the slot (tar over `docker exec`) into the worktree.
    Only paths under the OUTPUT_GLOBS for this task; never anything else. Returns the paths."""
    if not _TASK_RE.fullmatch(task or ""):
        return []
    # the task id is [A-Za-z0-9._-] (checked above), so the globs need no quoting and expand in
    # the container's shell; nullglob drops the ones that match nothing
    globs = " ".join(g.replace("{task}", task) for g in OUTPUT_GLOBS)
    script = (f"cd {shlex.quote(slot_repo)} && shopt -s nullglob && set -- {globs}; "
              'if [ "$#" -gt 0 ]; then tar -cf - "$@"; fi')
    r = subprocess.run(exec_argv(_slot_of(slot), ["bash", "-lc", script]),
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=300, creationflags=_NO_WINDOW)
    if not r.stdout:
        return []
    allowed = tuple(g.replace("{task}", task).rstrip("*") for g in OUTPUT_GLOBS)
    return _extract(r.stdout, worktree, lambda name: name.startswith(allowed))


def git_dir(name: str) -> bool:
    """Does this path go through a .git folder? In any spelling (Windows opens .GIT, `.git.` and
    git~1 as the same folder), at any depth."""
    return any(re.fullmatch(r"\.git|git~\d+", x.split(":")[0].rstrip(". ").lower())
               for x in str(name).replace("\\", "/").split("/"))


def _extract(data: bytes, worktree: str, ok) -> list:
    """Unpack a tar stream into the worktree: regular files and folders only, each name passing
    `ok(name)`, never outside the worktree. Returns the file paths written."""
    root = os.path.realpath(worktree)
    out = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        for m in tf.getmembers():
            name = m.name.replace("\\", "/")
            while name.startswith("./"):
                name = name[2:]
            if not (m.isfile() or m.isdir()) or ".." in name.split("/") or not ok(name) \
                    or git_dir(name):
                continue
            dest = os.path.realpath(os.path.join(root, *name.split("/")))
            if not dest.startswith(root + os.sep):
                continue
            if m.isdir():
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(dest, "wb") as f:
                f.write(src.read())
            out.append(name)
    return out


def fetch_rel(path: str, slot_repo: str, worktree: str) -> tuple:
    """(repo-relative path, '') for a path given as repo-relative, as the slot checkout's
    absolute path, or as this worktree's absolute path; ('', why) for anything else."""
    p = str(path or "").strip().replace("\\", "/")
    for base in (str(slot_repo or "").rstrip("/"),
                 os.path.realpath(worktree).replace("\\", "/") if worktree else ""):
        if base and (p == base or p.lower().startswith(base.lower() + "/")):
            p = p[len(base) + 1:]
            break
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    parts = p.split("/")
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p) or ".." in parts \
            or git_dir(p):
        return "", (f"{path}: not a path inside the repo (give it repo-relative, or under "
                    f"{slot_repo} on the slot)")
    return p, ""


def fetch(slot: dict, slot_repo: str, worktree: str, paths: list) -> tuple:
    """Copy files (or folders) Studio wrote in the slot's checkout into the same repo-relative
    paths in this worktree (export_rbxm and other files a Studio MCP tool saves land on the
    slot, not here). Returns (copied paths, error or '', exit code)."""
    rels = []
    for p in paths:
        r, why = fetch_rel(p, slot_repo, worktree)
        if why:
            return [], why, 2
        rels.append(r)
    if not rels:
        return [], "no paths given", 2
    q = " ".join(shlex.quote(r) for r in rels)
    script = (f"cd {shlex.quote(slot_repo)} && for p in {q}; do [ -e \"$p\" ] || "
              "{ echo \"missing on the slot: $p\" >&2; exit 4; }; done; tar -cf - -- " + q)
    try:
        r = subprocess.run(exec_argv(_slot_of(slot), ["bash", "-lc", script]),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=300, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return [], "the slot did not answer in 300 s", 3
    except OSError as e:
        return [], f"cannot reach the slot: {e}"[:300], 3
    if r.returncode != 0:
        return [], ((r.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                    or f"rc={r.returncode}"), (4 if r.returncode == 4 else 3)
    got = _extract(r.stdout, worktree,
                   lambda n: any(n == x or n.startswith(x + "/") for x in rels))
    return got, ("" if got else "nothing came back from the slot"), (0 if got else 3)


def fetch_paths(profile, state_dir: str = "") -> tuple:
    """(settings json, drop-in) of a worktree's foundry-slot-fetch, beside its foundry-blender."""
    from .slot_blender import wrapper_paths
    cfg, cmd = wrapper_paths(profile, state_dir)
    base = cfg[:-len(".json")] + "-fetch"
    return base + ".json", base + os.path.splitext(cmd)[1]


def prepare_fetch(profile, slot_id: str, state_dir: str = "") -> dict:
    """Write this worktree's foundry-slot-fetch for `slot_id`: {command, repo} or {error}."""
    s = configured(profile).get(slot_id) if slot_id else None
    if not s:
        return {"error": f"no enabled slot {slot_id} is configured"}
    cfg_path, cmd_path = fetch_paths(profile, state_dir)
    ws = os.path.realpath(str(getattr(profile, "workspace", "") or ""))
    cfg = {"slot": slot_id, "workspace": ws, "repo": s.get("repo") or DEFAULTS["repo"],
           **{k: s.get(k) for k in ("host", "container")}}
    if [str(x) for x in (s.get("ssh") or [])] not in ([], SSH_DEFAULT):
        cfg["ssh"] = s["ssh"]
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _plat.is_windows():
        text = ("@echo off\r\n"
                "rem foundry-slot-fetch for this worktree: copies files Studio wrote on the slot\r\n"
                f'set "PYTHONPATH={root}"\r\n'
                f'"{sys.executable}" -m foundry_coordinator.slots fetch --config "{cfg_path}" %*\r\n'
                "exit /b %ERRORLEVEL%\r\n")
    else:
        text = ("#!/bin/sh\n# foundry-slot-fetch for this worktree\n"
                f"PYTHONPATH={shlex.quote(root)} exec {shlex.quote(sys.executable)} -m "
                f"foundry_coordinator.slots fetch --config {shlex.quote(cfg_path)} \"$@\"\n")
    for path, body in ((cfg_path, json.dumps(cfg, indent=1)), (cmd_path, text)):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(body)
        os.replace(tmp, path)
    if not _plat.is_windows():
        os.chmod(cmd_path, 0o755)
    return {"command": cmd_path, "config": cfg_path, "repo": cfg["repo"]}


def fetch_main(a) -> int:
    """`slots fetch --config <json> PATH...`: 0 copied, 2 bad path or settings, 3 slot error,
    4 a path is missing on the slot."""
    try:
        with open(a.config, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        print(f"SLOT-FETCH FAIL: settings {a.config}: {e}", flush=True)
        return 2
    slot = {k: cfg.get(k) for k in ("host", "container", "ssh") if cfg.get(k)}
    if not slot.get("container"):
        print("SLOT-FETCH FAIL: the settings name no container", flush=True)
        return 2
    got, why, rc = fetch(slot, str(cfg.get("repo") or DEFAULTS["repo"]),
                         a.repo or str(cfg.get("workspace") or os.getcwd()), list(a.paths))
    if why:
        print(f"SLOT-FETCH FAIL: {why}", flush=True)
        return rc
    print(f"SLOT-FETCH OK: {len(got)} file(s): " + ", ".join(got[:20]), flush=True)
    return 0


def run(a) -> int:
    """`python -m foundry_coordinator.slots run ...`: checkout -> pipeline in the slot -> copy back.
    Exit code = the pipeline's (or 3 when the slot could not be moved to the commit)."""
    slot = {"container": a.container, "host": a.host or "", "ssh": shlex.split(a.ssh) if a.ssh else None,
            "game_push_url": a.game_push_url or "", "foundry_push_url": a.foundry_push_url or "",
            "foundry_host_dir": a.foundry_host_dir or "", "limited": bool(getattr(a, "limited", False))}
    if getattr(a, "os", "linux") == "windows":     # v0.181.343: the commands run on the host
        slot.update(os="windows", python=a.python or WINDOWS_DEFAULTS["python"])
        # v0.181.347 (D60): the checkout and the pipeline run as the slot's lanes account; a
        # remote Windows slot without one is refused before anything runs on it
        slot["lanes_user"] = getattr(a, "lanes_user", "") or ""
        # v0.181.351: and only while the coordinator's last check of that account (on this
        # command line) says it is a standard account, from the last 24 hours
        verdict = str(getattr(a, "lanes_verdict", "") or "")
        try:
            at = float(getattr(a, "lanes_checked_at", "") or "nan")
        except ValueError:
            at = float("nan")
        slot["lanes_check"] = ({"user": str(getattr(a, "lanes_checked_user", "") or ""),
                                "verdict": verdict, "at": at, "host": slot["host"]}
                               if verdict and at == at else None)
        why = lanes_refusal(slot)
        if why:
            print(f"SLOT FAIL: {why}", flush=True)
            return 3
    # v0.181.300: the slot host sees the gate (its image switch waits for it to end)
    mark = GateMark(slot, a.task, os.environ.get("FOUNDRY_SLOT_PROJECT", "")).start()
    try:
        return _run_gate(a, slot)
    finally:
        mark.stop()


def _run_gate(a, slot: dict) -> int:
    c, repo = slot, a.slot_repo
    if slot["host"]:
        try:                                      # from the coordinator (studio_calls.slot_history_env)
            since = float(os.environ.get("FOUNDRY_SLOT_HISTORY_FROM") or 0)
        except ValueError:
            since = 0
        ok, detail = push_sources(slot, a.worktree, a.task, a.head, since)
        print(f"SLOT push ({slot['host']}): {detail}", flush=True)
        if not ok:
            print("SLOT FAIL: could not push the sources to the slot host", flush=True)
            return 3
        try:
            said = history_ready(slot, repo, a.task)
        except (OSError, subprocess.SubprocessError) as e:
            said = f"{type(e).__name__}: {e}"[:300]
        if said:                                  # slot-checkout says what is really wrong
            print(f"SLOT checkout: {said}", flush=True)
    print(f"SLOT {a.container}{' @ ' + slot['host'] if slot['host'] else ''}: "
          f"slot-checkout {a.head[:12]} (task {a.task})", flush=True)
    # v0.181.308: the project the gate is for (studio_calls sets it); slot-checkout refuses
    # when the slot serves another one (an older slot-checkout ignores the extra words)
    expect = re.sub(r"[^A-Za-z0-9_.-]", "", os.environ.get("FOUNDRY_SLOT_PROJECT", ""))
    guard = f" --expect-project {expect}" if expect else ""
    push = getattr(a, "sync", "") == "mcp_push"
    sid = re.sub(r"[^A-Za-z0-9_.-]", "", getattr(a, "studio_id", "") or "")[:64]
    if push and not sid:
        print("SLOT note: the slot has no usable id, so its hand edits could not be told "
              "apart; this gate uses the slot's Rojo", flush=True)
        push = False
    # v0.181.329 (R1): --sync goes last (an older slot-checkout reads only its first three words,
    # serves Rojo as before, and does not answer "(sync mcp_push)")
    guard += " --sync mcp_push" if push else ""
    # v0.181.388: the tool sources the owner allows (studio_calls.slot_tools_env); nothing is
    # added when there are none, and an older slot-checkout does not read the words
    allowed = tool_sources(os.environ.get(TOOLS_ENV, ""))
    guard += f" --tool-sources {shlex.quote(allowed)}" if allowed else ""
    # v0.181.345 (D49 W2): a Windows slot's slot-checkout is C:/Foundry/bin's; the task names
    # the reopen in the Studio account's client
    cmd = checkout_cmd(slot)
    if slot.get("os") == "windows":
        cmd = f"FOUNDRY_TASK={shlex.quote(a.task)} {cmd}"
    try:
        r = _docker(c, f"{cmd} {shlex.quote(a.head)}{guard}", timeout=a.checkout_timeout)
    except subprocess.TimeoutExpired:
        print("SLOT FAIL: slot-checkout timed out", flush=True)
        return 3
    sys.stdout.write((r.stdout or b"").decode("utf-8", "replace")[-4000:])
    text = (r.stdout or b"").decode("utf-8", "replace")
    held = [ln for ln in text.splitlines() if ln.startswith("SLOT-GUARD ")]
    if held:
        print(f"SLOT FAIL: {held[-1][len('SLOT-GUARD '):]}", flush=True)
        return 3
    tools_said = tools_refusal(text)
    if tools_said:
        print(f"SLOT FAIL: {tools_said}", flush=True)
        return 3
    if r.returncode != 0 or not any(ln.startswith("SLOT-CHECKOUT ") and " OK" in ln
                                    for ln in text.splitlines()):
        print(f"SLOT FAIL: slot-checkout rc={r.returncode}", flush=True)
        return 3
    args = slot_pipeline_args(a.pipeline, repo)
    sent = None
    if push and not any(ln.startswith("SLOT-CHECKOUT ") and "(sync mcp_push)" in ln
                        for ln in text.splitlines()):
        print("SLOT note: the slot's image is older than v0.181.329 and serves Rojo; this gate "
              "uses it (rebuild the slot image to push instead)", flush=True)
        push = False
    if push:
        from . import studio_edits as SE
        left = SE.pending_sent(a.worktree, sid)
        if left:
            # v0.181.337 (gap audit): the last gate's wrapper was killed before its hand-back:
            # take back what that push left in the slot's record before it is overwritten
            try:
                r = take_back(c, repo, a.worktree, sid, left["sent"],
                              left.get("head") or a.head, resume=True)
            except Exception as e:                                # noqa: BLE001
                r = {"error": f"{type(e).__name__}: {e}"[:300]}
            if not r.get("error"):
                SE.clear_sent(a.worktree, sid)
            print("SLOT studio edits: the last gate's leftover record "
                  + (f"not handed back ({r['error']})" if r.get("error") else
                     f"handed back ({len(r.get('added') or [])} new item(s))"), flush=True)
        sent, why = put_record(c, repo, a.worktree, sid, a.head)
        if why:
            print(f"SLOT FAIL: {why}", flush=True)
            return 3
        args = [x for x in args] + ["--sync", "mcp_push"]
    env = (f"export PYTHONPATH={shlex.quote(a.foundry)} PYTHONIOENCODING=utf-8 "
           f"FOUNDRY_GATE_RUN_ID={shlex.quote(os.environ.get('FOUNDRY_GATE_RUN_ID', ''))}"
           + (f" FOUNDRY_STUDIO_ID={shlex.quote(sid)}" if push and sid else "")
           # v0.181.367: the places this gate may (never) use (studio_calls.slot_place_env)
           + (f" FOUNDRY_GATE_PLACE_IDS={shlex.quote(os.environ['FOUNDRY_GATE_PLACE_IDS'])}"
              if os.environ.get("FOUNDRY_GATE_PLACE_IDS") else "")
           # v0.181.370: the stored results this gate may use (gate_results.py)
           + (f" FOUNDRY_GATE_RESULTS={shlex.quote(os.environ['FOUNDRY_GATE_RESULTS'])}"
              if os.environ.get("FOUNDRY_GATE_RESULTS") else "")
           # v0.181.371: the Roblox account the slot is recorded for
           + (f" FOUNDRY_GATE_ROBLOX_USER={shlex.quote(os.environ['FOUNDRY_GATE_ROBLOX_USER'])}"
              if os.environ.get("FOUNDRY_GATE_ROBLOX_USER") else "") + "; ")
    if a.path_prefix:
        env += f"export PATH={shlex.quote(a.path_prefix)}:$PATH; "
    env += mcp_env(slot)                    # v0.181.344 (D58): '' on a Linux slot
    # GAME_LUNE_CACHE_DIR only for a game that is not AU (AU's command stays as it was)
    env += lune_cache_export(getattr(a, "lune_cache_dir", "") or "",
                             repo.rstrip("/") + "/tmp/lune/spec_cache",
                             game=not repo.rstrip("/").endswith("/AnimalUprising"))
    script = (env + f"cd {shlex.quote(repo)} && {slot_python(slot)} "
              "-m foundry_coordinator.studio_calls "
              + " ".join(shlex.quote(x) for x in args))
    listed = os.environ.get("FOUNDRY_GATE_RESULTS") or ""
    print("SLOT run: " + (script.replace(listed, "...") if listed else script)[:400], flush=True)
    # v0.181.373: the player walk is driven through this process's stdin; no other run reads it
    walk = args[:1] == ["walk"]
    p = subprocess.Popen(exec_argv(c, ["bash", "-lc", script], interactive=walk),
                         stdin=None if walk else subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
    rc = p.wait()
    if push:
        try:
            r = take_back(c, repo, a.worktree, sid, sent, a.head)
        except Exception as e:                                    # noqa: BLE001
            r = {"error": f"{type(e).__name__}: {e}"[:300]}
        if r.get("error"):
            print(f"SLOT studio edits: not handed back ({r['error']}); the slot's next gate "
                  "tries again", flush=True)
        else:
            from . import studio_edits as SE
            SE.clear_sent(a.worktree, sid)
        if not r.get("error") and (r.get("added") or r.get("refused") or r.get("used")
                                   or r.get("superseded") or r.get("deferred")):
            print(f"SLOT studio edits: {len(r.get('added') or [])} new item(s) handed back, "
                  f"{r.get('used', 0)} discard(s) used, {r.get('superseded', 0)} superseded"
                  + (f", {len(r['deferred'])} kept back (the slot has "
                     f"{SE.MAX_OPEN_PER_STUDIO} open)" if r.get("deferred") else "")
                  + "".join(f"; refused {i}: {w}" for i, w in r.get("refused") or []), flush=True)
    copied = copy_back(c, repo, a.worktree, a.task)
    print(f"SLOT copied back {len(copied)} file(s): " + ", ".join(copied[:20]), flush=True)
    if getattr(a, "lane_worktree", ""):
        n = copy_to_lane(c, repo, a.lane_worktree, a.task)
        print(f"SLOT copied {n} output path(s) into the lane on the slot", flush=True)
    return rc


# --------------------------------------------- the Studio hand-edit record on a pushing slot (R1)

_RECORD_DIR = ('d="$(git rev-parse --path-format=absolute --git-common-dir)/foundry" && ')


def put_record(slot, slot_repo: str, worktree: str, sid: str = "", head: str = "") -> tuple:
    """Copy the slot's part of the coordinator's hand-edit record (studio_edits.for_slot: its
    own Studio's items and discards, the landed import; nothing of other Studios, no names)
    into the slot's checkout before its gate, so the slot's push sees the answers given and
    the items open. Returns (the whole record as read here, '' or why not)."""
    from . import studio_edits as SE
    try:
        sent = SE.load(worktree)
    except (OSError, ValueError) as e:
        return None, f"the Studio hand-edit record cannot be read ({e})"[:300]
    data = json.dumps(SE.for_slot(sent, sid), ensure_ascii=False).encode("utf-8")
    script = (f"cd {shlex.quote(slot_repo)} && " + _RECORD_DIR + 'mkdir -p "$d" && '
              'cat > "$d/studio-edits.json.in" && mv -f "$d/studio-edits.json.in" '
              '"$d/studio-edits.json" && echo RECORD-PUT-OK')
    try:
        r = subprocess.run(exec_argv(_slot_of(slot), ["bash", "-lc", script], interactive=True),
                           input=data, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"the Studio hand-edit record could not be copied to the slot ({e})"[:300]
    if r.returncode != 0 or b"RECORD-PUT-OK" not in (r.stdout or b""):
        return None, ("the Studio hand-edit record could not be copied to the slot: "
                      + (r.stdout or b"").decode("utf-8", "replace").strip()[-200:])
    if sid:
        try:
            SE.note_sent(worktree, sid, sent, head)
        except OSError as e:
            return None, ("the Studio hand-edit record could not be copied to the slot "
                          f"(not noted here: {e})")[:300]
    return sent, ""


def take_back(slot, slot_repo: str, worktree: str, sid: str, sent: dict, head: str,
              resume: bool = False) -> dict:
    """After a pushing slot's gate: read the slot's copy of the record and hand back what its
    push changed (studio_edits.hand_back): new items with their branches (a git bundle per
    branch, checked here), discards used, items superseded."""
    from . import studio_edits as SE
    deadline = time.time() + TAKE_BACK_S
    rc, raw = _docker_capped(slot, f"cd {shlex.quote(slot_repo)} && " + _RECORD_DIR
                             + 'f="$d/studio-edits.json"; if [ -f "$f" ]; then base64 -w0 "$f"; fi',
                             120, RECORD_CAP)
    if raw is None:
        return {"error": f"the slot's record is larger than {RECORD_CAP // 1024} KB"}
    raw = raw.strip()
    if rc != 0:
        return {"error": f"the slot's record could not be read (rc={rc})"}
    if not raw:
        return {"added": [], "refused": [], "used": 0, "superseded": 0}
    try:
        got = json.loads(base64.b64decode(raw.split()[-1], validate=True).decode("utf-8"),
                         parse_constant=lambda c: None)
    except (ValueError, UnicodeDecodeError) as e:
        return {"error": f"the slot's record does not parse ({e})"[:200]}

    def fetch(it: dict, into: str) -> bool:
        if time.time() > deadline:
            return False
        return fetch_branch(slot, slot_repo, worktree, it["branch"], it["base"] or it["head"],
                            into=into)
    plans: dict = {}

    def mapped(rev: str) -> dict:
        # the coordinator's own reading of the project map at rev: the Luau files the push
        # writes there from git (a slot never decides which files are scripts; wally folders
        # and the working tree are never read)
        if rev not in plans:
            from .projects.roblox.studio_gate import script_map
            plans[rev] = script_map(worktree, rev)
        return plans[rev]
    return SE.hand_back(worktree, sid, sent or {}, got, head, fetch, mapped=mapped,
                        resume=resume)


TAKE_BACK_S = 900                 # the whole hand-back after a slot's gate
RECORD_CAP = 2 * 1024 * 1024      # base64 of the slot's record
BUNDLE_CAP = 24 * 1024 * 1024     # base64 of one hand-edit branch


def _docker_capped(slot, script: str, timeout: float, cap: int) -> tuple:
    """(rc, stdout) of a command in the slot, stderr dropped; stdout None when it is over
    `cap` bytes (the command is killed: a slot never fills the coordinator's memory)."""
    p = subprocess.Popen(exec_argv(_slot_of(slot), ["bash", "-lc", script]),
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    t = threading.Timer(timeout, p.kill)
    t.start()
    try:
        data = p.stdout.read(cap + 1)
        if len(data) > cap:
            p.kill()
            p.wait()
            return -1, None
        return p.wait(), data
    finally:
        t.cancel()


_BRANCH_OK = re.compile(r"studio-edits/[0-9A-Za-z._-]{1,80}")
_SHA40 = re.compile(r"[0-9a-f]{40}")


def fetch_branch(slot, slot_repo: str, worktree: str, branch: str, parent: str,
                 into: str = "") -> bool:
    """Bring one hand-edit branch from the slot's checkout into the coordinator's repo (a git
    bundle of the branch on top of `parent`, which this repo has: the pushed commit or one of
    its ancestors), as the ref `into` (default the branch itself; studio_edits.hand_back
    passes a quarantine ref and creates the branch only once the commit is checked)."""
    into = into or f"refs/heads/{branch}"
    if not _BRANCH_OK.fullmatch(branch) or not _SHA40.fullmatch(parent) \
            or not re.fullmatch(r"refs/(heads/studio-edits|foundry/incoming)/[0-9A-Za-z._-]{1,80}",
                                into):
        return False
    script = (f"cd {shlex.quote(slot_repo)} && f=$(mktemp) && "
              f"git bundle create \"$f\" refs/heads/{branch} ^{parent} >/dev/null 2>&1 && "
              'base64 -w0 "$f"; rc=$?; rm -f "$f"; exit $rc')
    rc, out = _docker_capped(slot, script, 300, BUNDLE_CAP)
    if rc != 0 or not out:
        return False
    try:
        data = base64.b64decode(out.strip().split()[-1], validate=True)
    except ValueError:
        return False
    fd, path = tempfile.mkstemp(suffix=".bundle")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        g = _git(worktree, "-c", "fetch.fsckObjects=true", "fetch", "--no-tags",
                 "--no-write-fetch-head", path, f"refs/heads/{branch}:{into}", timeout=300)
        return g.returncode == 0
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def copy_to_lane(slot, slot_repo: str, lane_wt: str, task: str) -> int:
    """Distributed Foundry phase c: a remote lane's gate outputs also go into the lane's own
    worktree ON the slot (the same OUTPUT_GLOBS), so the coordinator's commit of them happens
    there without sending the files back over the network. Returns the paths copied."""
    # a Windows slot's lanes live under C:/Foundry/lanes (Git bash takes C:/ paths)
    absolute = lane_wt.startswith("/") or (slot.get("os") == "windows"
                                           and re.match(r"^[A-Za-z]:/", lane_wt or ""))
    if not _TASK_RE.fullmatch(task or "") or not absolute:
        return 0
    globs = " ".join(g.replace("{task}", task) for g in OUTPUT_GLOBS)
    expect = os.environ.get("FOUNDRY_SLOT_PROJECT", "")
    script = (guard_sh(expect, slot) + f"cd {shlex.quote(slot_repo)} && shopt -s nullglob && set -- {globs}; n=0; "
              f'for p in "$@"; do mkdir -p {shlex.quote(lane_wt)}/"$(dirname "$p")" && '
              f'cp -a "$p" {shlex.quote(lane_wt)}/"$(dirname "$p")"/ && n=$((n+1)); done; echo "$n"')
    try:
        r = _docker(slot, script, timeout=600)
    except (subprocess.TimeoutExpired, OSError):
        return 0
    try:
        return int((r.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


def guard_sh(project: str, slot: Optional[dict] = None) -> str:
    """v0.181.337 (gap audit, D44): shell text run first in the slot that refuses (exit 9,
    "SLOT-GUARD ...") when the slot serves another project than `project` (SLOT_PROJECT, else
    FOUNDRY_PROJECT, none set = animaluprising, as slot-checkout reads it). Coordinator-side,
    so it holds on a slot whose image predates the scripts' own guard. '' for no project.
    v0.181.343 (D49 W1): a Windows slot's ssh shell has no container environment: the marker
    file slot.ps1 writes (C:/Foundry/studio-slot/slot.env) is read when neither is set."""
    p = re.sub(r"[^A-Za-z0-9_.-]", "", str(project or ""))[:64].lower()
    if not p:
        return ""
    read = ""
    if slot and slot.get("os") == "windows":
        f = shlex.quote(WINDOWS_SLOT_ENV)
        read = (f'if [ -z "${{SLOT_PROJECT:-}}${{FOUNDRY_PROJECT:-}}" ] && [ -f {f} ]; then '
                f"SLOT_PROJECT=$(sed -n 's/^SLOT_PROJECT=//p' {f} | tail -1 | tr -d '\\r\"'); fi; ")
    return read + ('_g="${SLOT_PROJECT:-${FOUNDRY_PROJECT:-animaluprising}}"; '
            f'if [ "${{_g,,}}" != {shlex.quote(p)} ]; then echo "SLOT-GUARD this slot serves '
            f'$_g, not {p}: it was moved to another project (Access → Machines)"; exit 9; fi; ')


def resync(slot: dict, restart_rojo: bool = True, timeout: float = 420,
           project: str = "") -> tuple:
    """Repair a stale Studio <-> Rojo sync INSIDE the slot (never the workstation): restart the
    slot's supervised `rojo serve` (its loop starts a fresh one), then `studio-reopen --wait` so
    the Rojo plugin auto-reconnects and syncs. Returns (ok, detail)."""
    why = studio_refusal(slot)
    if why:
        return False, why[:200]
    expect = (" --expect-project " + shlex.quote(re.sub(r"[^A-Za-z0-9_.-]", "", project)[:64])
              if project else "")
    if slot.get("os") == "windows":
        # v0.181.345 (D49 W2): Rojo is the upkeep account's Foundry Client component, and
        # Studio is reopened by the Studio account's client through its relay. The same 7
        # minutes as a Linux slot (auto-heal waits on it): a reopen that waits out a Studio
        # update goes on in the client after this caller has gone
        script = guard_sh(project, slot) + f"{WINDOWS_BIN}/studio-reopen --wait" + \
            (" --rojo" if restart_rojo else "") + expect
    else:
        # -x rojo: the binary only (a -f 'rojo serve' match also hit this shell and the
        # supervisor)
        script = guard_sh(project) + ("pkill -x rojo || true; sleep 3; " if restart_rojo
                                      else "") + "studio-reopen --wait" + expect
    try:
        r = _docker(slot, script, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "studio-reopen timed out in the slot"
    except OSError as e:
        return False, f"docker: {e}"[:200]
    text = (r.stdout or b"").decode("utf-8", "replace").strip()
    return r.returncode == 0, (text.splitlines()[-1] if text else f"rc={r.returncode}")[:200]


def stop(slot, project: str = "") -> None:
    """Best effort: stop a pipeline left running in the slot (a slot dict or a local container).
    v0.181.337 (D44): with `project`, only on a slot that serves it (a slot moved away runs
    the other project's gates now)."""
    if isinstance(slot, dict) and slot.get("os") == "windows":
        # v0.181.343 (D49 W1): Git bash has no pkill; slot-proc stops them by command line
        script = (guard_sh(project, slot) + f"{SLOT_PROC} kill " + shlex.quote(
            "foundry_coordinator[.](studio_calls|projects[.](animaluprising|roblox)[.]studio_gate)")
            + " || true")
    else:
        script = (guard_sh(project) + "pkill -f 'foundry_coordinator.studio_calls' || true; "
                  "pkill -f 'foundry_coordinator.projects.animaluprising.studio_gate' || true; "
                  "pkill -f 'foundry_coordinator.projects.roblox.studio_gate' || true")
    try:
        _docker(slot, script, timeout=30)
    except Exception:                                             # noqa: BLE001
        pass


# ----------------------------------------------------------------------------- kilo config

def slot_python(slot: dict) -> str:
    """The slot's python for a command run in its game copy, shell-quoted. v0.181.345: on a
    Windows slot with -P, so a file in the game copy (a commit's json.py or foundry_coordinator/)
    is never imported by a command the elevated admin account runs; children are not affected.
    A Linux slot's command is unchanged (its container runs it as the studio user)."""
    py = shlex.quote(str(slot.get("python") or "python3"))
    return py + " -P" if slot.get("os") == "windows" else py


def mcp_env(slot: dict) -> str:
    """v0.181.344 (D58): on a Windows slot the gate (and its stop-playtest) reach Studio's MCP
    servers through the Foundry Client's relay, which runs them in the Studio account's
    session: FOUNDRY_MCP_OFFICIAL / FOUNDRY_MCP_COMMUNITY name the relay connector, run by
    the slot's python from the Foundry checkout on PYTHONPATH. '' for any other slot (a Linux
    slot's container sets its own, so its command line is unchanged)."""
    if slot.get("os") != "windows":
        return ""
    py = str(slot.get("python") or WINDOWS_DEFAULTS["python"])
    # v0.181.345: -P, as the gate's other python calls in the game copy (slot_python)
    return "".join(
        f"export {var}={shlex.quote(json.dumps([py, '-P', '-m', RELAY_MODULE, 'connect', kind]))}; "
        for var, kind in (("FOUNDRY_MCP_OFFICIAL", "official"),
                          ("FOUNDRY_MCP_COMMUNITY", "community")))


RELAY_KIND = {"Roblox_Studio": "official", "robloxstudio-mcp": "community"}


def lane_mcp_block(slot: dict, name: str, block: Optional[dict] = None) -> dict:
    """v0.181.345 (D49 W2): the command a lane's Kilo ON the slot starts for a Studio MCP server
    (`name`, a STUDIO_MCP key): the slot's wrapper on a Linux slot; on a Windows slot, whose
    Kilo starts commands with no shell (no bash wrapper), the relay connector itself, run by
    the slot's python with its Foundry checkout on PYTHONPATH (the block's own environment
    kept)."""
    if slot.get("os") != "windows":
        return {"command": [str(slot[STUDIO_MCP[name]])]}
    env = dict((block or {}).get("environment") or {}) if isinstance(
        (block or {}).get("environment"), dict) else {}
    env.update({"PYTHONPATH": str(slot.get("foundry") or WINDOWS_DEFAULTS["foundry"]),
                "PYTHONIOENCODING": "utf-8",
                # v0.181.352 (D64): the lanes' tighter tool list (context only; the relay
                # enforces one list for the whole lanes account). An environment variable, not
                # --profile: a slot checkout older than v0.181.352 ignores it
                "FOUNDRY_MCP_PROFILE": "lane"})
    return {"command": [str(slot.get("python") or WINDOWS_DEFAULTS["python"]), "-P", "-m",
                        RELAY_MODULE, "connect", RELAY_KIND[name]],
            "environment": env}


# v0.181.347 (D60): a Studio MCP block for a slot that takes no work (a Windows slot with no
# lanes account): switched off, never the slot's admin and never this PC's Studio; patched back
# to the slot once it has its lanes account
REFUSED_MCP_COMMAND = ["foundry-slot-refused"]


def kilo_mcp_overrides(slot: dict) -> dict:
    """{mcp name: server block} pointing the Studio MCP servers at the slot (switched off, with
    REFUSED_MCP_COMMAND, for a slot lanes_refusal refuses)."""
    out = {}
    if lanes_refusal(slot):
        for name in STUDIO_MCP:
            out[name] = {"type": "local", "enabled": False, "timeout": 60000,
                         "command": list(REFUSED_MCP_COMMAND)}
        return out
    # v0.181.352 (D64): a Windows slot's relay lets through one tool list for the lanes account;
    # an agent's session asks for the lanes' tighter one (fewer tool definitions in its context)
    extra = list(WINDOWS_LANE_PROFILE) if slot.get("os") == "windows" and not slot.get("container") else []
    for name, key in STUDIO_MCP.items():
        out[name] = {"type": "local", "enabled": True, "timeout": 60000,
                     "command": exec_argv(slot, [slot[key], *extra], interactive=True)}
    return out


def patch_kilo_config(path: str, slot: dict) -> list:
    """Point the track kilo.jsonc's Studio MCP servers at the slot (only the ones it enables,
    and v0.181.347 the ones switched off for a refused slot). Returns the names changed."""
    from foundry_automation import jsonc
    with open(path, encoding="utf-8") as f:
        text = f.read()
    data = jsonc.parse(text)
    mcp = data.get("mcp") if isinstance(data, dict) else None
    changed = []
    for name, block in kilo_mcp_overrides(slot).items():
        cur = (mcp or {}).get(name)
        if isinstance(cur, dict) and (cur.get("enabled") is True
                                      or cur.get("command") == REFUSED_MCP_COMMAND) \
                and (cur.get("command") != block["command"]
                     or cur.get("enabled") != block["enabled"]):
            text = jsonc.replace_value(text, ("mcp", name), block)
            changed.append(name)
    if changed:
        _plat.write_text(path, text)     # never half a file: every session reads it
    return changed


def sync_main_kilo(profile, state_dir: str, path: str = "") -> dict:
    """The MAIN kilo.jsonc's Studio MCP servers follow [studio] main_slot (W2): pointed at the
    slot while it is set (their original blocks saved first in <state>/kilo/), put back as they
    were when it is cleared. {"action": "slot"|"restore"|"none", "changed": [names]}."""
    from foundry_automation import jsonc
    from .kilo_config import kilo_path
    path = path or kilo_path(profile)
    backup = os.path.join(state_dir, "kilo", f"{getattr(profile, 'id', 'project')}-studio-mcp.json")
    sid = main_slot_id(profile)
    s = configured(profile).get(sid) if sid else None
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        data = jsonc.parse(text)
    except (OSError, jsonc.JsoncError):
        return {"action": "none", "changed": [], "why": f"cannot read {path}"}
    mcp = data.get("mcp") if isinstance(data, dict) and isinstance(data.get("mcp"), dict) else {}
    if s:
        if not os.path.exists(backup):              # the workstation's own blocks, kept once
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            with open(backup, "w", encoding="utf-8") as f:
                json.dump({n: mcp.get(n) for n in STUDIO_MCP if isinstance(mcp.get(n), dict)}, f,
                          indent=1)
        return {"action": "slot", "changed": patch_kilo_config(path, {**s, "id": sid}),
                "refused": lanes_refusal({**s, "id": sid})}
    if not os.path.exists(backup):
        return {"action": "none", "changed": []}
    with open(backup, encoding="utf-8") as f:
        saved = json.load(f)
    changed = []
    for name, block in (saved or {}).items():
        if isinstance(block, dict) and mcp.get(name) != block:
            text = jsonc.replace_value(text, ("mcp", name), block)
            changed.append(name)
    if changed:
        _plat.write_text(path, text)     # never half a file: every session reads it
    os.remove(backup)
    return {"action": "restore", "changed": changed}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m foundry_coordinator.slots")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--container", required=True)
    r.add_argument("--slot-repo", required=True)
    r.add_argument("--foundry", default="/opt/foundry")
    r.add_argument("--path-prefix", default="")
    r.add_argument("--worktree", required=True)
    r.add_argument("--task", required=True)
    r.add_argument("--head", required=True)
    r.add_argument("--checkout-timeout", type=float, default=600)
    r.add_argument("--host", default="")
    r.add_argument("--ssh", default="")
    # v0.181.306: --au-push-url is the old name (a running coordinator of an older release)
    r.add_argument("--game-push-url", "--au-push-url", dest="game_push_url", default="")
    r.add_argument("--foundry-push-url", default="")
    r.add_argument("--foundry-host-dir", default="")
    r.add_argument("--limited", action="store_true")
    r.add_argument("--lune-cache-dir", default="")
    r.add_argument("--lane-worktree", default="")
    # v0.181.329 (plan 11 R1): the slot pushes to its Studio (studio_sync mcp_push)
    r.add_argument("--sync", default="", choices=["", "mcp_push"])
    r.add_argument("--studio-id", dest="studio_id", default="")
    # v0.181.343 (D49 W1): a Windows slot (commands on the host, its venv's python)
    r.add_argument("--os", default="linux", choices=["linux", "windows"])
    r.add_argument("--lanes-user", default="")          # v0.181.347 (D60): a Windows slot's
    # v0.181.351: the coordinator's last check of that lanes account (verdict, when, whom)
    r.add_argument("--lanes-verdict", default="")
    r.add_argument("--lanes-checked-at", default="")
    r.add_argument("--lanes-checked-user", default="")
    r.add_argument("--python", default="")
    r.add_argument("pipeline", nargs=argparse.REMAINDER)
    fe = sub.add_parser("fetch", help="copy files Studio wrote on a slot into this worktree")
    fe.add_argument("--config", required=True)
    fe.add_argument("--repo", default="", help="the worktree (default: the settings' workspace)")
    fe.add_argument("paths", nargs="+")
    from . import slot_blender
    slot_blender.add_parser(sub)
    argv = list(sys.argv[1:] if argv is None else argv)
    # `blender ... -- <blender args>`: everything after the first `--` is Blender's, untouched
    if argv[:1] == ["blender"] and "--" in argv:
        i = argv.index("--")
        a = ap.parse_args(argv[:i])
        return slot_blender.run(a, argv[i + 1:])
    a = ap.parse_args(argv)
    if a.cmd == "run":
        a.pipeline = [x for x in a.pipeline if x != "--"] if a.pipeline[:1] == ["--"] else a.pipeline
        return run(a)
    if a.cmd == "blender":
        return slot_blender.run(a, list(a.blender))
    if a.cmd == "fetch":
        return fetch_main(a)
    return 2


if __name__ == "__main__":
    sys.exit(main())
