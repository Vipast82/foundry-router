"""Slot upkeep (COORDINATOR_AUTOMATION_NEEDS items 17, 18 and 19).

What a watch session did by hand around the Studio slots, done by the coordinator:

  the copy stays fresh   A lane's first push to a slot sent every evidence frame committed
      (item 17)          since that slot's last lane: FIN-4a (slot-3) and BAL-2e3 (slot-1)
                         took over 30 minutes at about 50 KB/s. While a slot is idle (no
                         live lane bound, its lock free) the main branch is pushed to its
                         bare copy as `slot/_keep` every `slot_keep_fresh_hours` (default 4,
                         0 = never), so a lane's push only sends what the lane added.
  disk                   Each slot's disk use is read every ten minutes; at
      (item 18)          `slot_disk_alert_pct` (default 80, 0 = no alert) one alert a day
                         names the slot, the percent and what is free.
  version                Each slot's Foundry version and commit are read with the disk;
      (item 19)          the status board shows them, and says when a slot runs another
                         version than this coordinator. v0.181.300 (B3): an IDLE slot whose
                         Foundry is older than this coordinator's gets the deployed Foundry
                         (slots.push_foundry, the gate's own push), at most once an hour; the
                         slot host checks again that nothing runs there before its checkout
                         moves. Never while a track or a lock holds the slot.
  image                  v0.181.300 (B4): the running container's image release (its
                         org.foundry.release label), when it was built, and a built image
                         waiting for the next idle; the heartbeat carries them to Fleet.
  lease                  v0.181.300: while a track or a lock holds a remote slot, the host
                         gets $ROOT/slot-busy.lease.<this coordinator and project> (renewed
                         each round, removed when idle), so the host's own image switch
                         (foundry-slot) never restarts Studio under the coordinator. Each
                         coordinator removes only its own lease (a standby junction or a
                         second project that sees the slot free never touches another's);
                         each gate run marks the host itself (slots.GateMark), and stale
                         markers only run out by age.
  upgrade                v0.181.355: with `slot_auto_upgrade` on, an idle remote Windows slot
                         whose scripts are behind runs `foundry-slot upgrade` (its installer's
                         -Repair as a task on the slot), at most once in 6 hours per slot and
                         release (24 after a failure); the status line shows the result.

None of it runs on the tick thread: a slot behind ssh can take 15 s to refuse and a push an
hour. `tick` starts one worker thread per slot at a time, which only runs commands and keeps
its result in memory; the next tick writes the events. The worker never touches the store.

The clean-up of an idle slot (v0.181.378) is slot_clean.py's; the tick here starts it.

By hand (`python -m foundry_coordinator slot-keep ...`) there are its parts, for one slot:

  save-dirty   list a checkout's modified and untracked files and copy them to the
               workstation (<state>/slot-saves/<slot>/<time>/), before any clean-up;
  sparse       after save-dirty, set the Blender checkouts to a sparse checkout without
               docs/evidence (most of their 11-17 GB);
  repack       `git gc` on the slot's bare copy.
"""

from __future__ import annotations
import foundry_platform as _plat

import os
import json
import re
import shlex
import subprocess
import threading
import time
from typing import Optional

from . import slots as SL
from .automation import get as auto_get

CHECK_EVERY_S = 600.0
ALERT_AGAIN_S = 24 * 3600.0
KEEP_REF = "refs/heads/slot/_keep"
CMD_TIMEOUT_S = 60.0
FOUNDRY_RETRY_S = 3600.0    # an idle Foundry push that failed is tried again after an hour
ACCOUNT_EVERY_S = 3600.0    # v0.181.337: the idle account check (and at every container start)
UNREAD_SIGNIN = 3           # rounds (CHECK_EVERY_S each) Studio does not answer: sign-in
STATUS_STALE_ROUNDS = 3     # v0.181.349: a Windows slot's status not read for longer: say so
LANE_KEYS_EVERY_S = 3600.0  # v0.181.354 (D62): `foundry-slot lane-keys` at most once an hour
LANE_KEYS_TIMEOUT_S = 120
_NO_WINDOW = _plat.NO_WINDOW
# The release that last changed what a Windows slot gets from its installer: its scripts
# (contrib/studio-slot/windows, which install\slot.ps1 copies to C:\Foundry\bin and marks with
# its own release in bin\.release) or the installer itself (install/slot.ps1 and
# install/slot-keys-win.py: what it sets up changes, and running it again is the fix). A slot
# whose mark is older, or which has none, is told to run the installer's -Repair (view's
# scripts_behind); a Foundry release that touches none of those files flags nothing.
# tests/coordinator/test_windows_w4_v349.py (test_the_windows_scripts_release_moves_when_the_
# scripts_change) keeps their hash and fails when they change and this is not moved.
# v0.181.349: D49 W4 (status's scripts line, spec-check, studio-reset.ps1, the installer's spec
# step). v0.181.351: Windows slot hardening (status's lanes-account line and account-check.ps1,
# the lanes key, slot-secrets' folders, the installer's sshd block, folder rights and pins).
# v0.181.352: D64 (the Studio MCP wrappers pass --profile lane to the relay connector)
# v0.181.358: D66 R2a (the installer's SHA256SUMS signature check, off until a key is pinned)
# v0.181.363: R5b (the installer reads the code from the release sources in effect)
# v0.181.365: D66 R2b (the release key is pinned in the installer)
# v0.181.367: its push check names the slot's own place to the gate runner
# v0.181.376: studio-reopen says when Rojo did not restart; an option without its value ends; the
# installer starts again what it stopped
# v0.181.379: an https router with a trusted certificate needs no fingerprint (the installer, slot keys)
# v0.181.388: slot-checkout installs the tools the game's rokit.toml pins whenever that list moved
WINDOWS_SCRIPTS_RELEASE = "0.181.388"
REPAIR_HINT = ("run install\\slot.ps1 -Repair on it as its administrator when it is idle "
               "(with -StudioUser again if it runs Studio gates)")
# v0.181.355 (slot upgrade): with [automation] slot_auto_upgrade on, an idle remote Windows slot
# whose scripts are behind WINDOWS_SCRIPTS_RELEASE runs `foundry-slot upgrade` (as its admin),
# which starts its installer's -Repair as a one-shot task on the slot (D355 contract U4)
UPGRADE_SINCE = "0.181.355"         # the first scripts with `foundry-slot upgrade` (older: by hand)
UPGRADE_TIMEOUT_S = 90         # check of the fixes: -Check (30 s), the lock, slot-proc, -Start (30 s)
UPGRADE_AGAIN_S = 6 * 3600.0        # the same slot and target release again after a start
UPGRADE_FAILED_AGAIN_S = 24 * 3600.0    # ... after a failed one
UPGRADE_BUSY_AGAIN_S = 3600.0       # the slot answered busy: nothing started, try in an hour
# v0.181.356: the installer's exit code when the release's SHA256SUMS could not be read yet (its
# files appear minutes after the tag): nothing changed; tried again in an hour, no notice.
# v0.181.358 (D66): also when its signature (SHA256SUMS.sig) could not be read yet
UPGRADE_SUMS_RC = 12
# v0.181.355 (fix355): the slot itself reads a started or running record 2 hours old with no
# task running as "failed <at>: stopped part way" (its task's limit is 3 hours), so the
# coordinator trusts the slot's line. Its own rule is only for what the slot cannot say: this
# project's start with no good status read since, or a slot that stopped answering while its
# upgrade ran, 3 h 30 min after the start (the slot not back: sshd, the network)
UPGRADE_LOST_S = 3.5 * 3600.0
UPGRADE_FOREIGN_S = 24 * 3600.0     # a finished record this project did not start: told this long
UPGRADE_SKEW_S = 300.0              # the slot's clock may be this far behind the coordinator's
UPGRADE_SHOW_OK_S = 24 * 3600.0     # the board names a finished upgrade this long
UPGRADE_STATES = ("started", "running", "ok", "failed")
UNKNOWN_KEEP = 8                    # fix355 (round 2): unreadable upgrade lines told, kept
UPGRADE_LOG = "C:\\Foundry\\studio-slot\\upgrade.log"
# v0.181.363 (R5b): install/release-fetch.py's stops over the release sources themselves
# (each names the LAN copy with its address)
SOURCES_DIFFER = re.compile(r"release sources name different commits|the LAN copy \(https://")
SOURCES_FIX = ("the LAN copy differs from GitHub or failed a check, so a repair by hand stops the same way: on the "
               "router, Fleet -> Setup -> Releases, press Check sources and look at the LAN git "
               "server (its certificate, the mirror); with GitHub as the source the LAN copy is not "
               f"read; the slot's log is {UPGRADE_LOG}")
# v0.181.365 (R2b): the stops over the release key's signature, and over files or a tag that are not
# what was signed (slot.ps1's and release-fetch.py's texts)
SIGNATURE_BAD = re.compile(r"not signed by the release key|does not verify against its signature|"
                           r"is signed for another release|names another commit than its tag|"
                           r"signed lines do not name it|, not the published |is not on main of |"
                           r"the tag v\S+ of .* is not a commit|SHA256SUMS has no line for ")
SIGNATURE_FIX = ("the release on GitHub is not what the release key signed, so a repair by hand stops the same way: "
                 "do not force it; on the router, Fleet -> Setup -> Releases, press Check sources, "
                 "and look at that release on GitHub (docs/RELEASE_SIGNING.md); the slot's log is "
                 f"{UPGRADE_LOG}")
SUMS_FIX = ("a repair by hand stops the same way until then: check that the slot reaches GitHub, and look at "
            "the release workflow's sums job there (docs/RELEASE_SIGNING.md, When the signing fails); once the files are there the "
            f"upgrade is tried again a day after this, or repair it by hand; the slot's log is {UPGRADE_LOG}")
UPGRADE_FIX = ("run install\\slot.ps1 -Repair by hand on it as its administrator (with "
               f"-StudioUser again if it runs Studio gates); the log is {UPGRADE_LOG}")


def upgrade_fix(up: dict) -> str:
    """What to do about a failed upgrade (its record: rc, last): -Repair by hand, unless the
    installer stopped over the release itself, where a repair stops the same way."""
    if up.get("rc") == UPGRADE_SUMS_RC:
        return SUMS_FIX
    last = str(up.get("last") or "")
    if SOURCES_DIFFER.search(last):
        return SOURCES_FIX
    return SIGNATURE_FIX if SIGNATURE_BAD.search(last) else UPGRADE_FIX


def _run(argv: list, timeout: float = CMD_TIMEOUT_S, stdout=None,
         stdin: Optional[bytes] = None) -> tuple:
    """(returncode, text). -1 with the reason when it could not run or ran out of time.
    `stdin` (v0.181.348): bytes the command reads (a Windows slot's new Studio password: never
    on a command line)."""
    try:
        r = subprocess.run(argv, input=stdin, stdin=None if stdin is not None
                           else subprocess.DEVNULL,
                           stdout=stdout if stdout is not None else subprocess.PIPE,
                           stderr=subprocess.PIPE if stdout is not None else subprocess.STDOUT,
                           timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {int(timeout)} s"
    except OSError as e:
        return -1, f"{type(e).__name__}: {e}"[:300]
    out = r.stdout if stdout is None else r.stderr
    return r.returncode, (out or b"").decode("utf-8", "replace")


def _remote(slot: dict) -> bool:
    return bool(str(slot.get("host") or "").strip())


def bare_path(slot: dict) -> str:
    """The path of the slot's bare game copy on its host, from game_push_url ('' = none): an
    ssh:// URL's path, or (v0.181.343, D49 W1) a Windows slot's scp form host:C:/... path."""
    url = SL.game_push_url(slot)
    m = re.match(r"ssh://[^/]+(/.+)$", url)
    if m:
        return m.group(1)
    m = re.match(r"^[^/:]+:([A-Za-z]:/.+)$", url) if slot.get("os") == "windows" else None
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------- readings

def parse_df(text: str) -> Optional[dict]:
    """`df -P -k <path>` -> {"pct", "free_gb", "total_gb"}; None when it is not df output."""
    for line in reversed((text or "").strip().splitlines()):
        f = line.split()
        if len(f) >= 6 and f[4].endswith("%") and f[1].isdigit() and f[3].isdigit():
            return {"pct": int(f[4].rstrip("%")), "free_gb": round(int(f[3]) / 2 ** 20, 1),
                    "total_gb": round(int(f[1]) / 2 ** 20, 1)}
    return None


def read_disk(slot: dict) -> dict:
    """The disk the slot's copies live on: the host's slot folder for a remote slot, the
    container's home for a local one. {"pct", "free_gb", "total_gb"} or {"error"}."""
    if _remote(slot):
        path = os.path.dirname(bare_path(slot) or slot.get("foundry_host_dir") or "") or SL.HOST_ROOT
        rc, out = _run(SL.word_argv(slot, "disk") if SL.limited(slot) else
                       SL.host_argv(slot, ["df", "-P", "-k", path]))
    else:
        rc, out = _run(SL.exec_argv(slot, ["df", "-P", "-k", os.path.dirname(
            str(slot.get("repo") or "/home/studio/work/x")) or "/home/studio"]))
    got = parse_df(out) if rc == 0 else None
    return got or {"error": (out or "no output").strip()[-200:]}


def read_foundry(slot: dict) -> dict:
    """The Foundry a slot runs: {"version", "head"} or {"error"}."""
    hd = slot.get("foundry_host_dir") or (
        f"{SL.WINDOWS_HOST_ROOT}/foundry" if _remote(slot) and slot.get("os") == "windows" else "")
    if _remote(slot) and hd:
        # v0.181.351 (code review): a remote Windows slot's always as its admin (exec_argv
        # would raise LanesRefused while its lanes account is refused)
        d = shlex.quote(str(hd))
        script = (f"git -C {d} rev-parse --short=12 HEAD 2>/dev/null; "
                  f"sed -n 's/^__version__ *= *//p' {d}/foundry_coordinator/__init__.py")
        rc, out = _run(SL.word_argv(slot, "foundry") if SL.limited(slot) else
                       SL.host_argv(slot, ["sh", "-c", script]))
    else:
        d = shlex.quote(str(slot.get("foundry") or "/opt/foundry"))
        script = (f"git -C {d} rev-parse --short=12 HEAD 2>/dev/null; "
                  f"sed -n 's/^__version__ *= *//p' {d}/foundry_coordinator/__init__.py")
        rc, out = _run(SL.exec_argv(slot, ["sh", "-c", script]))
    if rc != 0:
        got: dict = {"error": (out or "no output").strip()[-200:]}
    else:
        version = head = ""
        for line in out.splitlines():
            line = line.strip().strip("\"'")
            if re.fullmatch(r"\d+\.\d+\.\d+", line):
                version = line
            elif re.fullmatch(r"[0-9a-f]{7,40}", line):
                head = line
        got = {"version": version, "head": head} if version or head else {
            "error": "no version found: " + out.strip()[-120:]}
    got.update(read_image(slot))
    return got


IMAGE = "foundry/studio-slot"
LABEL = "org.foundry.release"


def parse_image(text: str) -> dict:
    """foundry-slot's KEY=value lines -> {"image", "image_created", "image_pending"}; {} when no
    image was read. "image" is the release label ('' = an image without one: built before
    v0.181.300); "image_pending" the tag of a built image the container does not run yet."""
    vals: dict = {}
    for line in (text or "").splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k in ("IMAGE_ID", "IMAGE_RELEASE", "IMAGE_CREATED", "IMAGE_PENDING",
                         "STARTED"):
            vals[k] = v.strip()
    if not vals.get("IMAGE_ID"):
        return {}
    rel = vals.get("IMAGE_RELEASE", "")
    rel = rel.lstrip("vV") if re.fullmatch(r"[vV]?\d+\.\d+\.\d+", rel) else ""
    out = {"image": rel, "image_created": vals.get("IMAGE_CREATED", "")[:19]}
    if vals.get("IMAGE_PENDING"):
        out["image_pending"] = vals["IMAGE_PENDING"][:40]
    if vals.get("STARTED"):
        out["started"] = vals["STARTED"][:40]       # v0.181.337: the container's start
    return out


def image_script(slot: dict) -> str:
    """The host shell text that prints the running image's id, release label and build time, and
    a built image waiting for the next idle (SLOT_IMAGE_TAG in slot.env vs the running one)."""
    c = shlex.quote(str(slot.get("container") or ""))
    env = shlex.quote(SL.host_root(slot) + "/slot.env") if SL.host_root(slot) else "/dev/null"
    return (f"i=$(docker inspect -f '{{{{.Image}}}}' {c} 2>/dev/null) || exit 0; echo IMAGE_ID=$i; "
            f"echo STARTED=$(docker inspect -f '{{{{.State.StartedAt}}}}' {c} 2>/dev/null); "
            f"echo IMAGE_RELEASE=$(docker image inspect -f '{{{{index .Config.Labels \"{LABEL}\"}}}}' $i 2>/dev/null); "
            f"echo IMAGE_CREATED=$(docker image inspect -f '{{{{.Created}}}}' $i 2>/dev/null); "
            f"t=$(sed -n 's/^SLOT_IMAGE_TAG=//p' {env} 2>/dev/null | tail -1); "
            f"if [ -n \"$t\" ]; then w=$(docker image inspect -f '{{{{.Id}}}}' {IMAGE}:$t 2>/dev/null); "
            f"if [ -n \"$w\" ] && [ \"$w\" != \"$i\" ]; then echo IMAGE_PENDING=$t; fi; fi")


def read_specs(slot: dict) -> dict:
    """v0.181.337 (gap audit): the slot host's last spec check (foundry-slot spec-check writes
    specs-result.json in its base folder: the slot's folder or the one above it), cut to
    {level, rows: [{label, have, level, text}]}; {} when none can be read.
    v0.181.349 (D49 W4): a remote Windows slot too, as its admin (host_argv, never the lanes
    account): the check is run there and then (`foundry-slot spec-check --json`: the result
    JSON alone on its output, exit 0, or 4 below a minimum; it also writes
    C:/Foundry/specs-result.json, the slot root's parent); any other exit, or output that is no
    result, falls back to that file as the last check left it (its Git bash has sh and cat).
    v0.181.424: a Linux slot is measured there and then too (the check only reads: the CPUs, the memory,
    the disk's size, the names of the GPUs; no Docker, no GPU work), with a short limit. A saved
    file read in place of a check that did not run carries `failed`, why."""
    root = SL.host_root(slot)
    if not _remote(slot) or not root:
        return {}
    q = shlex.quote(root + "/specs-result.json")
    up = shlex.quote(root.rsplit("/", 1)[0] + "/specs-result.json") if "/" in root.strip("/") else q
    why = ""
    if slot.get("os") == "windows":
        rc, out = _run(SL.host_argv(slot, [SL.FOUNDRY_SLOT_WIN, "spec-check", "--json"]),
                       timeout=SPEC_CHECK_TIMEOUT_S)
        got = _specs_cut(out) if rc in (0, 4) else {}
        if got:
            return got
        why = _why(rc, out)
        script = f"cat {up} 2>/dev/null || true"
    else:
        if SL.HOST_ROOT in (root, root.rsplit("/", 1)[0]):      # the folder the installed check looks at
            rc, out = _run(SL.host_argv(slot, ["foundry-slot", "spec-check", "--json"]),
                           timeout=SPEC_LINUX_TIMEOUT_S)
            got = _specs_cut(out) if rc in (0, 4) else {}
            if got:
                return got
            why = _why(rc, out)
        script = f"cat {q} 2>/dev/null || cat {up} 2>/dev/null || true"
    rc, out = _run(SL.word_argv(slot, "specs") if SL.limited(slot) else
                   SL.host_argv(slot, ["sh", "-c", script]))
    got = _specs_cut(out) if rc == 0 else {}
    return {**got, "failed": why} if got and why else got


SPEC_CHECK_TIMEOUT_S = 120      # v0.181.349: a Windows slot's spec-check, run by the upkeep
SPEC_LINUX_TIMEOUT_S = 15       # v0.181.424: a Linux slot's, in every round, also beside a gate


def _why(rc: int, out: str) -> str:
    last = [x.strip() for x in (out or "").splitlines() if x.strip()][-1:]
    return _printable(f"{last[0] if last else 'no answer'} (exit {rc})", 160)


def _specs_seen(st: dict, got: dict, now: float) -> None:
    """The newest reading stays (a saved file may be older than what was measured since), with why and
    when the last try failed."""
    keep, got = st.get("specs") or {}, dict(got or {})
    why = got.pop("failed", "") or ("" if got else "no answer")
    best = keep if keep and (not got or why and float(keep.get("ts") or 0) >= float(got.get("ts") or 0)) else got
    if best:
        best = {k: v for k, v in best.items() if k not in ("failed", "failed_at")}
        st["specs"] = {**best, "failed": why, "failed_at": now} if why else best


def _keep_reading(st: dict, disk: dict, fnd: dict, now: float, why: str = "") -> None:
    """The last good reading of the disk, of Foundry and of the image, each kept while a round cannot read it
    (v0.181.424). `lost` while any of them is kept: `ts` of the first such round, `why`, `read` (when what is
    shown was read), `what` ("" = the slot does not answer, else the part that could not be read). Only the
    board and Fleet show it: every decision goes by what its own round read."""
    good = disk.get("pct") is not None
    if good or (st.get("disk") or {}).get("pct") is None:
        st["disk"], st["read_ts"] = disk, now if good else None
    old, had = st.get("foundry") or {}, st.get("lost") or {}
    parts = (("Foundry", ("version", "head", "error"), bool(fnd.get("version") or fnd.get("head")),
              bool(old.get("version") or old.get("head"))),
             ("image", ("image", "image_created", "image_pending", "started"), "image" in fnd, "image" in old))
    new, kept, at = {}, [], st.setdefault("part_ts", {})
    for name, keys, seen, before in parts:
        if seen:
            at[name] = now
        elif before:
            kept.append(name)
        new.update({k: v for k, v in (old if not seen and before else fnd).items() if k in keys and
                    not (k == "error" and not seen and before)})
    st["foundry"] = new
    if good and had and not had.get("what"):
        st.pop("specs_at", None)               # it is back, perhaps after a restart: measured again now
    if (not good and st["read_ts"]) or kept:
        st["lost"] = {"ts": had.get("ts") or now, "what": "" if not good else " and ".join(kept),
                      "why": str(why or (disk if not good else fnd).get("error") or "no answer")[:160],
                      "read": min([at[n] for n in kept if at.get(n)] + ([st["read_ts"]] if not good and st["read_ts"] else []),
                                  default=now)}
    else:
        st.pop("lost", None)


def _specs_cut(out: str) -> dict:
    """A spec check's result JSON cut to {level, rows, ts}; {} when it is none."""
    if not (out or "").strip():
        return {}
    try:
        d = json.loads(out[:20000])
    except ValueError:
        return {}
    if not isinstance(d, dict) or d.get("level") not in ("ok", "yellow", "red"):
        return {}
    rows = [{k: str(r.get(k) or "")[:120] for k in ("label", "have", "level", "text")}
            for r in (d["rows"] if isinstance(d.get("rows"), list) else [])[:12]
            if isinstance(r, dict)]
    ts = d.get("ts") if isinstance(d.get("ts"), (int, float)) else None
    return {"level": d["level"], "rows": rows, "ts": ts}


# v0.181.351: 90 (was 60): status runs account-check.ps1 on the lanes account (up to 30 s more)
STATUS_TIMEOUT_S = 90


def parse_status(text: str) -> dict:
    """v0.181.349 (D49 W4): a Windows slot's `foundry-slot status` -> {"studio_version",
    "scripts"} (each only when read): "studio: running since <t>, version <v>" ("?" = not
    read) and "scripts: v<X.Y.Z>" ("scripts: unknown" = none), the scripts' release bare.
    The first line of each kind counts, and nothing from the busy/idle line on (a busy line
    names a process's command line, which may hold any text): a line that is exactly "idle" or
    starts with "busy:", as foundry-slot status prints them (the first line names the slot,
    whose id may start with either word).
    v0.181.351: also "lanes_check": {"user", "verdict"} from the first "lanes-account: <name>
    <verdict>" line (the slot's account-check.ps1 run on its lanes account, as the admin;
    parse_lanes_check), under the same rules; absent when there is none.
    v0.181.352 (D64): also "relay_tools": {"limited": bool, "refused": n, "names": [...]} from
    the first "relay-tools: ..." line (the Studio MCP relay's refused calls since the Studio
    account's client started); absent when not read.
    v0.181.355 (slot upgrade): also "upgrade" (parse_upgrade) from the first "upgrade: ..."
    line; fix355 (round 2): a first upgrade line that does not parse is "upgrade_unknown":
    {"state": "unknown", "line"} instead (the collect keeps the last reading). Lines are split
    at newlines only (not at the other characters str.splitlines takes, such as U+2028 or
    \\x0b), so text inside a line (the upgrade's last log line) never makes a line of its own."""
    out: dict = {}
    seen: set = set()
    for line in (text or "").split("\n"):
        line = line.strip()
        if line == "idle" or line.startswith("busy:"):
            break
        key = line.split(":", 1)[0] if ":" in line else ""
        if key not in ("studio", "scripts", "lanes-account", "relay-tools", "upgrade") \
                or key in seen:
            continue
        seen.add(key)
        if key == "upgrade":
            up = parse_upgrade(line)
            if up:
                out["upgrade"] = up
            else:
                # v0.181.355 (fix355, round 2): a line that does not parse, or the slot's own
                # "upgrade: unknown (<why>)": kept apart, never in place of the last reading
                out["upgrade_unknown"] = {"state": "unknown", "line": _printable(line, 200)}
        elif key == "studio":
            m = re.fullmatch(r"studio:.*\bversion\s+(\d+(?:\.\d+){1,4})", line)
            if m:
                out["studio_version"] = m.group(1)[:40]
        elif key == "scripts":
            m = re.fullmatch(r"scripts:\s*v(\d+\.\d+\.\d+)", line)
            if m:
                out["scripts"] = m.group(1)
        elif key == "relay-tools":
            m = re.match(r"relay-tools: limited, (\d+) refused", line)
            if m:
                last = re.search(r"\(last: ([^)]*)\)\s*$", line)
                names = [x.strip() for x in (last.group(1) if last else "").split(",")
                         if re.fullmatch(r"[a-z][a-z0-9_]{0,63}|method:[a-z][a-z/]{0,59}|batch|"
                                         r"other", x.strip())][:5]
                out["relay_tools"] = {"limited": True,
                                      "refused": min(int(m.group(1)[:12]), 10 ** 12),
                                      "names": names}
            elif line.startswith("relay-tools: not limited"):
                out["relay_tools"] = {"limited": False}
        else:
            lc = parse_lanes_check(line)
            if lc:
                out["lanes_check"] = lc
    return out


def _printable(text: str, n: int) -> str:
    """v0.181.355 (slot upgrade): one line of printable text (any control or line-breaking
    character a space), spaces folded, cut to n."""
    t = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]", " ", str(text or ""))
    return re.sub(r"\s+", " ", t).strip()[:n]


_UP_AT = r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:?\d\d)?"


def parse_upgrade(line: str) -> Optional[dict]:
    """v0.181.355 (slot upgrade, D355 U1): foundry-slot status's upgrade line, read from the
    slot's upgrade.json: "upgrade: <state> <at>[ rc <n>][ to v<release>][: <last line>]" ->
    {"state", "at", "rc"?, "to"?, "last"?}; "upgrade: none" -> {"state": "none"}; None for
    anything else (another state, a time that is not one). The last line is cut to 200.
    fix355 (round 2): rc up to 10 digits, as Fleet reads it (a Windows crash code such as
    -1073741819 has 10)."""
    s = _printable(line, 400)
    if s == "upgrade: none":
        return {"state": "none"}
    m = re.fullmatch(r"upgrade: (started|running|ok|failed) (" + _UP_AT + r")"
                     r"(?: rc (-?\d{1,10}))?(?: to v(\d+\.\d+\.\d+))?(?:: (.*))?", s)
    if not m:
        return None
    out: dict = {"state": m.group(1), "at": m.group(2)}
    if m.group(3) is not None:
        out["rc"] = int(m.group(3))
    if m.group(4):
        out["to"] = m.group(4)
    last = (m.group(5) or "").strip()[:200]
    if last:
        out["last"] = last
    return out


def _iso_epoch(at) -> Optional[float]:
    """v0.181.355 (slot upgrade): an upgrade.json time ("2026-12-18T10:00:00Z", UTC) as epoch;
    None when it is not one."""
    import calendar
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)", str(at or ""))
    if not m:
        return None
    try:
        return float(calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)))
    except (ValueError, OverflowError):
        return None


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def relay_words(rt) -> str:
    """v0.181.352 (D64): the board's and Fleet's words for a Windows slot's relay counts ('' when
    nothing to say)."""
    if not isinstance(rt, dict):
        return ""
    if rt.get("limited") is False:
        return ("its Studio MCP relay lets every tool through (the Studio account's client is "
                f"older than v0.181.352): {REPAIR_HINT}")
    n = rt.get("refused") if type(rt.get("refused")) is int else 0
    if n <= 0:
        return ""
    names = [str(x)[:80] for x in (rt.get("names") or [])][:5]
    return (f"{n} Studio MCP call(s) or message(s) refused by the relay since the Studio client "
            "started (D64"
            + (f"; last: {', '.join(names)}" if names else "") + ")")


def _relay_event(c, P, sid: str, old, new) -> None:
    """v0.181.352 (D64): an event when the relay's refused count changes (it grew, or the Studio
    account's client started again with refusals), and when it stops limiting tools. A status
    whose relay line was not read keeps the last reading (no repeated event after a gap)."""
    o = (old or {}).get("relay_tools") if isinstance(old, dict) else None
    n = (new or {}).get("relay_tools") if isinstance(new, dict) else None
    if not isinstance(n, dict):
        if isinstance(o, dict) and isinstance(new, dict):
            new["relay_tools"] = o
        return
    try:
        if n.get("limited") is False and not (isinstance(o, dict) and o.get("limited") is False):
            c.store.event(P.id, "", "slot_relay_unlimited", detail={"slot": sid})
            return
        cnt = n.get("refused") if type(n.get("refused")) is int else 0
        was = o.get("refused") if isinstance(o, dict) and type(o.get("refused")) is int else 0
        if cnt > 0 and cnt != was:
            c.store.event(P.id, "", "slot_relay_refused",
                          detail={"slot": sid, "refused": cnt, "names": n.get("names") or []})
    except Exception:                                            # noqa: BLE001
        pass


def parse_lanes_check(line: str) -> Optional[dict]:
    """v0.181.351: "lanes-account: <name> <verdict>" -> {"user", "verdict"}, None when the line
    is not one. <name> is a local account name or "-" (slot.env names none; anything else
    reads as "?", which is nobody's); <verdict> is
    account-check.ps1's line: "standard", "admin: <group>" or "unknown: <reason>" (anything else
    reads as unknown). Only printable ASCII is kept, cut to length."""
    m = re.fullmatch(r"lanes-account:[ \t]+(\S+)[ \t]+(.+)", (line or "").strip())
    if not m:
        return None
    user = m.group(1)
    if user != "-" and not SL.LANES_USER_RE.fullmatch(user):
        user = "?"          # never matches a lanes_user: the check counts for nobody
    v = re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7e]", " ", m.group(2))).strip()
    if v == "standard":
        verdict = "standard"
    elif re.match(r"admin:", v):
        verdict = "admin: " + (v[6:].strip()[:80] or "?")
    elif re.match(r"unknown:", v):
        verdict = "unknown: " + (v[8:].strip()[:160] or "?")
    else:
        verdict = "unknown: unreadable verdict " + repr(v[:60])
    return {"user": user, "verdict": verdict}


# v0.181.351: a status that answered with no lanes-account line (scripts older than this release)
NO_LANES_LINE = ("foundry-slot status printed no lanes-account line (the slot's scripts are "
                 "older than v0.181.351): " + REPAIR_HINT)


def lanes_check_from(slot: dict, sts: dict, at: Optional[float] = None) -> Optional[dict]:
    """v0.181.351: the check of a remote Windows slot's lanes account from one read_status
    answer ({"user", "verdict", "at", "host"}), None when the read failed (the last check is
    kept) or for any other slot. "at" is wall-clock time (every process compares it so)."""
    if slot.get("os") != "windows" or not _remote(slot) or not isinstance(sts, dict) \
            or "error" in sts:
        return None
    lc = sts.get("lanes_check")
    if not isinstance(lc, dict):
        lc = {"user": str(slot.get("lanes_user") or "").strip() or "-",
              "verdict": "unknown: " + NO_LANES_LINE}
    return {"user": str(lc.get("user") or "-")[:20], "verdict": str(lc.get("verdict") or "")[:300],
            "at": time.time() if at is None else float(at),
            "host": str(slot.get("host") or "").strip()[:200]}


def read_status(slot: dict) -> dict:
    """v0.181.349 (D49 W4): a remote Windows slot's `C:/Foundry/bin/foundry-slot status`, run as
    its admin (host_argv; never the lanes account): parse_status's keys, {"error"} when it
    did not answer. {} for any other slot."""
    if slot.get("os") != "windows" or not _remote(slot):
        return {}
    rc, out = _run(SL.host_argv(slot, [SL.FOUNDRY_SLOT_WIN, "status"]), timeout=STATUS_TIMEOUT_S)
    if rc != 0:
        return {"error": (out or "no output").strip()[-200:]}
    return parse_status(out)


def run_lane_keys(slot: dict) -> dict:
    """v0.181.354 (D62): a remote Windows slot's `C:/Foundry/bin/foundry-slot lane-keys`, run as
    its admin (host_argv), which pulls the admin's settings and writes the lanes' model keys
    into the lanes account's client-secrets again (account-setup.ps1 -KeysOnly). {"rc",
    "done": its "account-setup: keys done" line came, "warnings": its warning lines (control
    characters out, at most 5), "tail": its last line}. Nothing of a key is in its output."""
    rc, out = _run(SL.host_argv(slot, [SL.FOUNDRY_SLOT_WIN, "lane-keys"]),
                   timeout=LANE_KEYS_TIMEOUT_S)
    warn = [re.sub(r"[\x00-\x1f\x7f]+", " ", w).strip()[:200]
            for w in re.findall(r"^account-setup: warning: (.+)$", out or "", re.M)][:5]
    tail = ((out or "").strip().splitlines() or [""])[-1]
    return {"rc": rc, "done": rc == 0 and bool(re.search(r"^account-setup: keys done\s*$",
                                                          out or "", re.M)),
            "warnings": [w for w in warn if w], "tail": SL._one_line(tail, 200)}


def run_upgrade(slot: dict) -> dict:
    """v0.181.355 (slot upgrade, D355 U1): a remote Windows slot's `C:/Foundry/bin/foundry-slot
    upgrade`, run as its admin (host_argv), which starts the installer's -Repair as a task on
    the slot and returns at once. {"rc", "state", "line", ...}: state "started" ("upgrade:
    started", exit 0), "running" with "since" ("upgrade: running since <iso>", exit 0: nothing
    new started), "busy" with "reason" ("upgrade: busy <reason>", exit 3) or "failed" with
    "reason" (a FAIL line, another exit or no upgrade line: scripts without the verb, ssh).
    "line" is the slot's first upgrade line (printable, cut), else its last line."""
    rc, out = _run(SL.host_argv(slot, [SL.FOUNDRY_SLOT_WIN, "upgrade"]),
                   timeout=UPGRADE_TIMEOUT_S)
    lines = [_printable(x, 300) for x in (out or "").split("\n")]
    first = next((x for x in lines if x.startswith("upgrade: ")
                  and not x.startswith("upgrade: note: ")), "")
    tail = next((x for x in reversed(lines) if x), "")
    res: dict = {"rc": rc, "line": first or tail}
    m = re.fullmatch(r"upgrade: running since (" + _UP_AT + r")", first)
    if rc == 0 and first == "upgrade: started":
        res["state"] = "started"
    elif rc == 0 and m:
        res.update(state="running", since=m.group(1))
    elif rc == 3 and first.startswith("upgrade: busy"):
        res.update(state="busy", reason=first[len("upgrade: busy"):].strip()[:200] or "busy")
    else:
        res.update(state="failed",
                   reason=(first[len("upgrade: "):] if first else tail)[:200]
                   or f"exit {rc}, no output")
        if not first and rc in (-1, 255):
            # check of the fixes: no answer (timed out, ssh dropped): the slot may have started
            # it; the next good status read says (never a "did not start" notice from here)
            res["unanswered"] = True
    return res


STUDIO_PROC = "RobloxStudioBeta[.]exe"


def read_image(slot: dict) -> dict:
    """The image a slot's container runs (B4, v0.181.300), from its host: {"image",
    "image_created", "image_pending"?}, {} when it cannot be read (a Windows slot has none).
    v0.181.346 (D49 W3): a remote Windows slot running Studio gates gives {"started"}: when its
    Studio started (slot-proc started), so the account check runs after every Studio start as
    it does after a container's."""
    if slot.get("os") == "windows":
        if not (_remote(slot) and slot.get("studio_gate") is True):
            return {}
        rc, out = _run(SL.host_argv(slot, [SL.SLOT_PROC, "started", STUDIO_PROC]), timeout=60)
        t = (out or "").strip().splitlines()[:1]
        if rc == 0 and t and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t[0].strip()):
            return {"started": t[0].strip()}
        return {}
    if not slot.get("container"):
        return {}
    if _remote(slot):
        rc, out = _run(SL.word_argv(slot, "image") if SL.limited(slot) else
                       SL.host_argv(slot, ["sh", "-c", image_script(slot)]))
    else:                       # a container on this PC: docker here, no shell needed
        rc, out = _run(["docker", "inspect", "-f",
                        "IMAGE_ID={{.Image}}\nIMAGE_RELEASE={{index .Config.Labels \"" + LABEL
                        + "\"}}\nIMAGE_CREATED={{.Created}}\nSTARTED={{.State.StartedAt}}",
                        str(slot["container"])])
    return parse_image(out) if rc == 0 else {}


LEASE_S = 1500              # the lease outlives two upkeep rounds (every 10 minutes)


def owner_id(project: str) -> str:
    """Who writes a lease: this machine and the project ("ws-pc-game"), file-name safe."""
    import socket
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"{socket.gethostname()}-{project}")[:80] or "coordinator"


def lease(slot: dict, busy: bool, why: str = "", owner: str = "") -> bool:
    """Tell the slot host whether this coordinator uses the slot
    ($ROOT/slot-busy.lease.<owner>): renewed every round while a track or a lock holds it, so the
    host's own image switch (foundry-slot) waits for it, and removed when it is idle. Only this
    owner's file is ever removed: another coordinator's lease and every gate marker are left
    alone (a gate removes its own; foundry-slot clears dead ones by age). True when written."""
    root = SL.host_root(slot)
    if not _remote(slot) or not root:       # v0.181.343 (D49 W1): Windows slots too (Git bash)
        return False
    owner = re.sub(r"[^A-Za-z0-9_.-]", "_", owner or "coordinator")[:80]
    f = shlex.quote(f"{root}/slot-busy.lease.{owner}")
    tmp = shlex.quote(f"{root}/.slot-busy.lease.{owner}.tmp")
    if busy:
        script = (f"printf 'until=%s\\nby=%s\\nowner=%s\\n' $(( $(date +%s) + {LEASE_S} )) "
                  f"{shlex.quote(('coordinator: ' + why)[:120])} {shlex.quote(owner)} > {tmp} "
                  f"&& mv -f {tmp} {f}")
    else:
        script = f"rm -f {f}"
    rc, _ = _run(SL.word_argv(slot, "lease" if busy else "unmark", "--name", f"slot-busy.lease.{owner}",
                              "--by", ("coordinator: " + why)[:120]) if SL.limited(slot) else
                 SL.host_argv(slot, ["sh", "-c", script]), timeout=30)
    return rc == 0


def _older(a: str, b: str) -> bool:
    """Release a is older than release b (both X.Y.Z; anything else is not older)."""
    try:
        return tuple(int(x) for x in a.split(".")) < tuple(int(x) for x in b.split("."))
    except (ValueError, AttributeError):
        return False


def keep_fresh(slot: dict, workspace: str, branch: str, since: float = 0) -> dict:
    """Push the main branch's commit to the slot's bare copy as slot/_keep (`since`: slots.push_game).
    {"ok", "head", "seconds", "detail"}."""
    url = SL.game_push_url(slot)
    if not _remote(slot) or not url:
        return {"ok": True, "head": "", "seconds": 0, "detail": "local slot: nothing to push"}
    t0 = time.time()
    rc, out = _run(["git", "-C", workspace, "rev-parse", "--verify", "--quiet",
                    f"refs/heads/{branch}"])
    head = out.strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        return {"ok": False, "head": "", "seconds": 0, "detail": f"no commit for {branch}"}
    try:
        r = SL.push_game(slot, workspace, head, KEEP_REF, since=since)
    except subprocess.TimeoutExpired:
        return {"ok": False, "head": head, "seconds": int(time.time() - t0),
                "detail": f"timed out after {int(SL.SLOT_PUSH_TIMEOUT_S)} s"}
    except OSError as e:
        return {"ok": False, "head": head, "seconds": 0, "detail": f"{type(e).__name__}: {e}"[:200]}
    return {"ok": r.returncode == 0, "head": head, "seconds": int(time.time() - t0),
            "detail": (r.stdout or b"").decode("utf-8", "replace").strip()[-200:]}


# ---------------------------------------------------------------------------- the tick

def _hours(P) -> float:
    try:
        return max(0.0, float(auto_get(P, "slot_keep_fresh_hours")))
    except Exception:                                            # noqa: BLE001
        return 4.0


def history_from(c, P) -> float:
    """The date a new slot's history starts at: slot_history_days ago, and never later than the start
    of an open sprint (as the clean-up cuts it: slot_clean.cut_date). A gate compares a sprint with
    the commit it started from."""
    from . import slot_clean as SC
    now = time.time()
    try:
        days = max(1.0, float(auto_get(P, "slot_history_days")))
    except Exception:                                            # noqa: BLE001
        days = SL.HISTORY_DAYS
    try:
        return SC.cut_date(P.profile.workspace, SC.opened(c, P), days, now)[0]
    except Exception:                                            # noqa: BLE001 (git, the store)
        return now - days * 86400


def _alert_pct(P) -> int:
    try:
        return max(0, int(auto_get(P, "slot_disk_alert_pct")))
    except Exception:                                            # noqa: BLE001
        return 80


def bound(c, P, sid: str) -> bool:
    """A live track holds the slot. v0.181.424: a planned one whose sprints were all done elsewhere
    (tracks/settle.py `leftover`) does so only when it is an agent lane there."""
    from .tracks.manager import LIVE_STATES
    for r in c.store.tracks(P.id):
        d = r.get("data") or {}
        if r["state"] in LIVE_STATES and str(d.get("slot") or "") == sid and not (
                r["state"] == "planned" and d.get("leftover") and not d.get("host")):
            return True
    return False


def idle(c, P, sid: str) -> bool:
    """No live lane is bound to the slot and nothing holds its lock."""
    if bound(c, P, sid):
        return False
    return not any(l["resource"] == SL.LOCK_PREFIX + sid for l in c.store.locks())


def _work(slot: dict, jobs: dict, box: dict) -> None:
    """The worker thread: commands only, results into `box`."""
    if jobs.get("status"):
        box["status"] = {"error": "not read"}   # v0.181.349: until read_status answers
    if jobs.get("status_only"):
        # v0.181.351: a slot waiting for its reseed (its lanes account not checked yet): only
        # its status, as the admin, so the lanes check that the reseed waits for can come
        box["status_only"] = True
        try:
            sts = read_status(slot)
            box["lanes_check"] = lanes_check_from(slot, sts)
            box["status"] = {k: v for k, v in sts.items() if k != "lanes_check"}
        except Exception as e:                                   # noqa: BLE001
            box["error"] = f"{type(e).__name__}: {e}"[:300]
        finally:
            box["done"] = time.time()
        return
    try:
        if "busy" in jobs:
            box["lease"] = lease(slot, bool(jobs["busy"]), str(jobs.get("why") or ""),
                                 str(jobs.get("owner") or ""))
        box["disk"] = read_disk(slot)
        if SL.key_refused(box["disk"].get("error")):
            return                      # its host does not let this PC in: nothing else to ask
        if jobs.get("status"):
            sts = read_status(slot)                 # v0.181.349: an idle Windows slot's
            # v0.181.351: its lanes account's check rides on the same read
            box["lanes_check"] = lanes_check_from(slot, sts)
            box["status"] = {k: v for k, v in sts.items() if k != "lanes_check"}
        if jobs.get("specs") and (slot.get("os") == "windows" or "error" not in box["disk"]):
            box["specs"] = read_specs(slot)         # v0.181.424: not asked of a Linux slot that is away
        if jobs.get("upgrade"):
            # v0.181.355 (slot upgrade): only when this round's own status read still shows the
            # scripts behind and no upgrade running there (one by hand since the tick decided)
            why = _upgrade_skip(box.get("status"), str(jobs["upgrade"]))
            if why:
                box["upgrade_skipped"] = why
            else:
                box["upgrade"] = run_upgrade(slot)
        if jobs.get("lane_keys"):
            # v0.181.354 (D62); fix354 (C354-6): with the run's id
            box["lane_keys"] = {**run_lane_keys(slot),
                                "req": str(jobs.get("lane_keys_req") or "")}
        box["foundry"] = fnd = read_foundry(slot)
        # B3 (v0.181.300): an idle slot whose Foundry is older than this coordinator's gets the
        # deployed Foundry now, the way a gate would send it (slots.push_foundry); the host
        # checks again that nothing runs there before it moves the checkout
        mine = str(jobs.get("foundry_to") or "")
        if mine and _older(str(fnd.get("version") or ""), mine):
            ok, detail = SL.push_foundry(slot, guard=True)
            box["foundry_push"] = {"ok": ok, "detail": detail, "from": fnd.get("version"),
                                   "busy": detail.startswith("busy:")}
            if ok:
                box["foundry"] = {**fnd, **{k: v for k, v in read_foundry(slot).items()
                                            if k in ("version", "head")}}
        if jobs.get("push"):
            box["push"] = keep_fresh(slot, jobs["workspace"], jobs["branch"], jobs["since"])
        rid = int(jobs.get("account") or 0)
        started = str(fnd.get("started") or "")
        if rid and (jobs.get("account_due") or (started and started != jobs.get("started"))):
            # v0.181.337 (gap audit): the owner's Roblox account, hourly and after every
            # container start (a hand change on the desktop stops gates, D23)
            from . import slot_pool as SP
            rc, out = SP._foundry_slot(slot, ["doctor", "--slot", str(slot.get("id") or ""),
                                              "--account-only", "--roblox-user", str(rid)],
                                       SP.STEP_TIMEOUT_S["doctor"])
            lines = SP._doctor_lines(out)
            box["account"] = {"rc": rc, "started": started, "rid": rid,
                              "fails": [x[5:] for x in lines if x.startswith("FAIL ")][:8]}
    except Exception as e:                                       # noqa: BLE001
        box["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        box["done"] = time.time()


def tick(c, P, start=None) -> list:
    """Collect what the workers found (events, alerts) and start the next ones. Returns the
    events written. Never raises. `start(target, args)` runs a worker (tests pass their own)."""
    out: list = []
    try:
        if c.tracks.is_track(P):
            return out
        configured = SL.configured(P.profile)
        if not configured:
            return out
        state = c.__dict__.setdefault("_slotkeep", {}).setdefault(P.id, {})
        now = c.clock()
        from . import slot_clean as SC
        from . import slot_pool as SP
        SL.bind_store(c.store)          # v0.181.351: the lanes checks kept in the store
        pending = SP.reseeds(c.store, P.id)
        for sid in sorted(configured):
            slot = {**configured[sid], "id": sid}
            # v0.181.351 (review): a refusal changed by the slot's settings or by time gets
            # its notice too (a read's change gets it when collected)
            # v0.181.355 (fix355): not while its upgrade runs (the check is kept as it was)
            if not (slot.get("os") == "windows" and upgrading(c, P, sid)):
                out += _lanes_watch(c, P, sid, slot)
            pstate = (pending.get(sid) or {}).get("state")
            # v0.181.351: a slot waiting to be reseeded for want of its lanes account's check
            # gets that check (its status only): the reseed waits for it
            status_only = pstate == "waiting" and _check_due(c, slot, sid)
            if pstate in SP.NOT_READY and not status_only and upgrading(c, P, sid):
                # v0.181.355 (slot upgrade): a slot whose upgrade runs keeps its status read
                # (its reseed waits for the upgrade's end, which only that read shows)
                status_only = True
            if pstate in SP.NOT_READY and not status_only:
                continue        # a slot being reseeded (slot_pool.py): its worker has the host
            st = state.setdefault(sid, {"at": -1e18})
            if st.get("account") == "needs sign-in":
                st.pop("account")       # the reseed passed since: signed in (Fleet stops saying it)
            box = st.get("box")
            if box is not None:
                if "done" not in box:
                    continue                                     # still working
                out += _collect(c, P, sid, st, box, now)
                st.pop("box", None)
                box = None
                if slot.get("os") == "windows" and _remote(slot):
                    # v0.181.355 (fix355): a slot that stopped answering while its upgrade ran
                    out += _upgrade_lost(c, P, sid, st, now)
            # v0.181.378: the clean-up of an idle slot, in a thread of its own; while it runs it
            # holds the slot's lock, and the rounds below keep the host's lease
            if _remote(slot):
                out += SC.tick(c, P, sid, slot, st, now, start)
            if now - st["at"] < CHECK_EVERY_S:
                continue
            st["at"] = now
            if status_only:
                st["box"] = box = {}
                only = {"status": True, "status_only": True}
                if start is not None:
                    start(_work, (slot, only, box))
                else:
                    threading.Thread(target=_work, args=(slot, only, box), daemon=True,
                                     name=f"slotkeep-{sid}").start()
                continue
            jobs: dict = {}
            hours = _hours(P)
            lease_free = free = idle(c, P, sid) if _remote(slot) else False
            # v0.181.355 (slot upgrade): an upgrade running on the slot, or one due now (it
            # runs alone this round): nothing else changes the slot (push, Foundry, account,
            # lane-keys); its status is read every round while it runs
            win_remote = slot.get("os") == "windows" and _remote(slot)
            up_now = win_remote and upgrading(c, P, sid)
            up_due = (not up_now and free and win_remote
                      and not upgrade_refusal(c, P, sid, slot, pending.get(sid) or {}, now))
            if up_now or up_due:
                free = False
            if hours > 0 and _remote(slot) and SL.game_push_url(slot) and free:
                last = float(c.store.meta(f"slot_fresh:{P.id}:{sid}") or 0)
                if now - last >= hours * 3600:
                    jobs = {"push": True, "workspace": P.profile.workspace,
                            "branch": P.profile.branch, "since": history_from(c, P)}
            if _remote(slot):
                # the host's lease: its image switch waits while the coordinator uses the slot
                # (v0.181.343, D49 W1: written on a Windows slot too, where the coordinator's
                # busy check and, from v0.181.346, the slot's foundry-slot read it)
                jobs["busy"] = not lease_free
                jobs["why"] = "" if lease_free else f"{P.id} holds {sid} (a track or its lock)"
                jobs["owner"] = owner_id(P.id)
            if up_due:
                jobs["upgrade"] = WINDOWS_SCRIPTS_RELEASE        # v0.181.355: its target
            if (free or up_now or up_due) and win_remote:
                # v0.181.349 (D49 W4): its Studio version and scripts' release for Fleet (its
                # foundry-slot status, as the admin), each round while idle, gate or not
                # v0.181.351: the lanes account's check rides on it
                jobs["status"] = True
            elif not free and _check_due(c, slot, sid):
                # v0.181.351: a slot held by a track for days would never be idle, and its
                # lanes check would run out (24 h) under the track: read while no lock holds it
                # (no gate or reseed runs), when the check is missing, not standard, or older
                # than half its life
                jobs["status"] = True
            rid = SP._rid(SP.slot_cfg(P, sid).get("roblox_user"))
            # v0.181.346 (D49 W3): a Windows slot running Studio gates too (its foundry-slot)
            if free and rid and _remote(slot) and (
                    slot.get("studio_gate") is True if slot.get("os") == "windows"
                    else slot.get("container")):
                jobs["account"] = rid
                jobs["account_due"] = now - float(st.get("acct_at") or -1e18) >= ACCOUNT_EVERY_S
                jobs["started"] = str(st.get("started") or "")
            if (free and slot.get("foundry_push_url") and slot.get("foundry_host_dir")
                    and now - float(st.get("foundry_tried") or -1e18) >= FOUNDRY_RETRY_S):
                from . import __version__ as mine
                jobs["foundry_to"] = mine
            if not (up_now or up_due) and (slot.get("os") != "windows" or
                    now - float(st.get("specs_at") or -1e18) >= ACCOUNT_EVERY_S):
                # v0.181.337: the host's spec check, hourly (v0.181.424: a Linux slot's, which takes
                # under a second, in every round, so a restart or a new disk shows at once); v0.181.355 (fix355, round 2): not
                # while the slot's upgrade runs or is due (its next round after it)
                jobs["specs"] = True
            if free and _lane_keys_due(slot, pending.get(sid) or {}) and \
                    now - float(st.get("lane_keys_at") or -1e18) >= LANE_KEYS_EVERY_S:
                # v0.181.354 (D62): account-setup warned (a lanes model key missing after a
                # change of user): once Lanes is on and the lanes account checked, the upkeep
                # sets the lane keys again itself, at most once an hour (a failure waits too)
                jobs["lane_keys"] = True
                st["lane_keys_at"] = now
                # v0.181.354 (fix354, C354-6): the run's id, kept in the reseed record: its
                # answer is applied only while the record still names it (a reseed's setup or
                # a move since makes it stale)
                import secrets as _s
                jobs["lane_keys_req"] = _s.token_hex(8)
                SP.set_reseed(c.store, P.id, sid, lane_keys_req=jobs["lane_keys_req"])
            st["box"] = box = {}
            if up_due:
                box["upgrade_asked"] = now      # v0.181.355: upgrading() while the call is out
                box["upgrade_asked_iso"] = _iso_now()
            if start is not None:
                start(_work, (slot, jobs, box))
            else:
                threading.Thread(target=_work, args=(slot, jobs, box), daemon=True,
                                 name=f"slotkeep-{sid}").start()
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: slot upkeep failed: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return out


def _lane_keys_due(slot: dict, rec: dict) -> bool:
    """v0.181.354 (D62): a remote Windows slot whose reseed record holds account-setup's
    missing-model-key warnings (other warnings are not lane-keys' to fix), with Lanes on and
    its lanes account checked standard (lanes_refusal empty)."""
    from . import slot_pool as SP
    return (slot.get("os") == "windows" and _remote(slot)
            and bool(SP.key_warnings(rec.get("setup_warnings")))
            and slot.get("lanes") is True and not SL.lanes_refusal(slot))


def _lane_keys_collect(c, P, sid: str, res: dict) -> list:
    """v0.181.354 (D62): `foundry-slot lane-keys`'s answer. Only the missing-model-key warnings
    are its: "keys done" replaces them in the reseed record's setup_warnings with the ones it
    still printed (none: they go; the record's other warnings, such as git's trust, stay as
    they are, and setup_warnings goes only when nothing is left). A notice when the set
    changed and keys are still missing (as the reseed's setup sends). An event either way.
    v0.181.354 (fix354, C354-6): an upkeep run's answer (res["req"], its id) is applied only
    while the reseed record still names that id (lane_keys_req); one that finished after a
    reseed's setup, a move or a later run (the record names another id, or none) only writes its
    event (stale). An answer without an id (`slot-keep lane-keys` by hand, run and read at once)
    is applied; any applied answer clears lane_keys_req, so an older run still out is stale."""
    from . import slot_pool as SP
    rec = SP.reseeds(c.store, P.id).get(sid) or {}
    req = res.get("req")
    if req is not None and (not req or str(rec.get("lane_keys_req") or "") != str(req)):
        d = {"slot": sid, "ok": bool(res.get("done")), "warnings": list(res.get("warnings") or []),
             "digest": True, "stale": True,
             "text": (f"{sid}: a lane-keys answer came after the slot's reseed record changed (a "
                      "reseed's setup, a move or a later run since): not applied")[:400]}
        if not res.get("done"):
            d["rc"] = res.get("rc")
        c.store.event(P.id, "", "slot_lane_keys", detail=d)
        return [d]
    if rec.get("lane_keys_req"):
        rec = SP.set_reseed(c.store, P.id, sid, lane_keys_req=None)
    old = list(rec.get("setup_warnings") or [])
    old_keys = SP.key_warnings(old)
    if not old_keys:
        return []                       # dropped or cleared meanwhile: nothing to change
    others = [w for w in old if w not in old_keys]
    got = list(res.get("warnings") or [])
    keys = SP.key_warnings(got)
    d = {"slot": sid, "ok": bool(res.get("done")), "warnings": got, "digest": True}
    if res.get("done"):
        new = others + keys
        SP.set_reseed(c.store, P.id, sid, setup_warnings=new or None)
        if not keys:
            d["text"] = (f"{sid}: the lanes' model keys were set again; account-setup's "
                         "key warnings cleared"
                         + (f" (still standing: {'; '.join(others)})" if others else ""))[:600]
        else:
            d["text"] = (f"{sid}: the lane keys were set again, still missing: "
                         + "; ".join(keys))[:600]
            if sorted(new) != sorted(old):
                SP.setup_notice(c, P, sid, new, f"Slot {sid}'s lane keys were set again for "
                                                f"{P.id}, and it warned")
    else:
        d["rc"] = res.get("rc")
        d["text"] = (f"{sid}: foundry-slot lane-keys failed (rc {res.get('rc')}: "
                     f"{res.get('tail') or 'no output'}); tried again in an hour")[:400]
    c.store.event(P.id, "", "slot_lane_keys", detail=d)
    return [d]


# ---------------------------------------------------------------------------- the upgrade
# v0.181.355 (slot upgrade, D355 U4). What is kept: the slot's upgrade.json as its status line
# shows it (st["status"]["upgrade"]), and in the store (meta slot_upgrade:<project>:<slot>), so a
# restart, `slot-keep upgrade` by hand and slot_pool.blocked count it too:
#   "to", "at": this project's last attempt (its target, when started: the coordinator's clock);
#   "at_iso": the same in UTC (to compare with the slot's records); "pre_at": the slot's record
#   before it; "state": "started" or "running" (the slot's answer); "done": seen to finish, or
#   given up; "failed": it failed (24 hours to the next); "quiet": the Lead was told already
#   ("start": its start failed; "lost": the slot stopped answering), so the first record of the
#   attempt sends no second notice; "busy_at": the slot answered busy; "seen": the "at" of the
#   last finished record evented (one record, one event); "live": the slot's line last read as
#   started or running ({"state", "at"}); "lost": the slot stopped answering while its upgrade
#   ran ({"key", "ts", "at", "last"}).
# v0.181.355 (fix355): the slot's line is trusted (the slot reads a dead run as "failed <at>:
# stopped part way" itself); see UPGRADE_LOST_S for the coordinator's own rule.

def _up_key(pid: str, sid: str) -> str:
    return f"slot_upgrade:{pid}:{sid}"


def _upgrade_meta_of(store, pid: str, sid: str) -> dict:
    try:
        v = json.loads(store.meta(_up_key(pid, sid)) or "{}")
    except Exception:                                            # noqa: BLE001
        return {}
    return v if isinstance(v, dict) else {}


def _upgrade_meta(c, pid: str, sid: str) -> dict:
    return _upgrade_meta_of(c.store, pid, sid)


def _set_upgrade_meta(c, pid: str, sid: str, **kv) -> dict:
    m = {**_upgrade_meta(c, pid, sid), **kv}
    m = {k: v for k, v in m.items() if v is not None}
    c.store.set_meta(_up_key(pid, sid), json.dumps(m, sort_keys=True))
    return m


def _keep(c, pid: str, sid: str) -> dict:
    return c.__dict__.setdefault("_slotkeep", {}).setdefault(pid, {}).setdefault(
        sid, {"at": -1e18})


def _now(c) -> float:
    clock = getattr(c, "clock", None)
    return float(clock() if callable(clock) else time.time())


def _own(m: dict) -> bool:
    """fix355: this project's own start ("started" or "running" answered), not yet seen to
    finish nor given up."""
    return (m.get("at") is not None and not m.get("done")
            and m.get("state") in ("started", "running"))


def _ours(m: dict, at) -> bool:
    """fix355: a slot record (its "at") written after this project's last attempt started (the
    slot's clock may be UPGRADE_SKEW_S behind), and not the record that stood before it."""
    t, t0 = _iso_epoch(at), _iso_epoch(m.get("at_iso"))
    if t is None or t0 is None:
        return False
    return t >= t0 - UPGRADE_SKEW_S and str(at) != str(m.get("pre_at") or "")


def _wall_age(at) -> Optional[float]:
    t = _iso_epoch(at)
    return None if t is None else time.time() - t


def upgrade_state(c, P, sid: str) -> Optional[dict]:
    """The slot's last known upgrade ({"state", "at", "rc"?, "to"?, "last"?}), None when none.
    In order: the slot stopped answering while it ran ("lost": True, until a good status read
    since); this project's own start while no good status read came since ("own": True, "ts");
    the status line's, as the slot says it; after a restart, before any read, the line last read
    as started or running ("kept": True).
    fix355 (round 2): the lost, own and kept rules count only reads whose upgrade line was read
    ("up_read_at", _keep_read); a read whose line could not be read keeps them as they were."""
    st = ((c.__dict__.get("_slotkeep") or {}).get(P.id) or {}).get(sid) or {}
    m = _upgrade_meta(c, P.id, sid)
    read_at = st.get("status_at")
    up_read = st.get("up_read_at") if "up_read_at" in st else read_at
    lost = m.get("lost")
    if isinstance(lost, dict) and (up_read is None or up_read <= float(lost.get("ts") or 0)):
        return {"state": "failed", "at": str(lost.get("at") or "?"),
                "last": str(lost.get("last") or ""), "lost": True}
    if _own(m) and (up_read is None or up_read <= float(m["at"])):
        return {"state": m["state"], "at": str(m.get("at_iso") or "?"), "ts": float(m["at"]),
                "own": True}
    up = (st.get("status") or {}).get("upgrade") if isinstance(st.get("status"), dict) else None
    if isinstance(up, dict) and up.get("state") in UPGRADE_STATES:
        return up
    live = m.get("live")
    if up_read is None and isinstance(live, dict) and live.get("state") in ("started", "running"):
        age = _wall_age(live.get("at"))
        if age is not None and age < UPGRADE_FOREIGN_S:
            return {"state": live["state"], "at": str(live.get("at") or "?"), "kept": True}
    return None


def _box_asked(box) -> bool:
    """check of the fixes: this upkeep's call to start the upgrade is out, or it came back
    started, running or unanswered and its answer is not collected yet."""
    if not isinstance(box, dict) or box.get("upgrade_asked") is None:
        return False
    if "done" not in box:
        return True
    res = box.get("upgrade")
    return isinstance(res, dict) and (res.get("state") in ("started", "running")
                                      or bool(res.get("unanswered")))


def upgrade_since(c, P, sid: str) -> str:
    """fix355: since when the slot's upgrade runs ('' = it does not): this upkeep's call to start
    it still out; the slot's line saying started or running (trusted: the slot reads a dead run as
    failed itself); this project's own start with no good status read since, or a line kept from
    before a restart, for UPGRADE_LOST_S. Never raises."""
    try:
        st = ((c.__dict__.get("_slotkeep") or {}).get(P.id) or {}).get(sid) or {}
        box = st.get("box")
        if _box_asked(box):
            return str(box.get("upgrade_asked_iso") or _iso_now())
        up = upgrade_state(c, P, sid)
        if not up or up.get("state") not in ("started", "running"):
            return ""
        if up.get("own"):
            return up["at"] if _now(c) - float(up["ts"]) < UPGRADE_LOST_S else ""
        if up.get("kept"):
            age = _wall_age(up.get("at"))
            return up["at"] if age is not None and age < UPGRADE_LOST_S else ""
        return str(up.get("at") or "?")
    except Exception:                                            # noqa: BLE001
        return ""


def upgrading(c, P, sid: str) -> bool:
    """The slot's upgrade runs (upgrade_since): the slot is busy for the upkeep's other work,
    lane fill, reseeds, track binding and gates."""
    return bool(upgrade_since(c, P, sid))


def _block_text(sid: str, since: str) -> str:
    return (f"{sid}: its upgrade runs (since {since}; the slot's own install\\slot.ps1 -Repair, "
            "which holds the slot until it ends)")


def upgrade_block(c, P, sid: str) -> str:
    """fix355: why lane work, a track binding or a gate must not go to the slot now ('' = it
    may): its upgrade runs."""
    since = upgrade_since(c, P, sid)
    return _block_text(sid, since) if since else ""


def upgrade_block_store(store, pid: str, sid: str) -> str:
    """fix355: upgrade_block for callers with only the store (slot_pool.blocked: the main
    Studio's gate, tracks create --slot, set-slot, the fill): this project's own start not seen
    to finish, or the slot's line last read as started or running, younger than UPGRADE_LOST_S
    (by the wall clock). Never raises."""
    try:
        m = _upgrade_meta_of(store, pid, sid)
        if _own(m):
            age = _wall_age(m.get("at_iso"))
            if age is not None and age < UPGRADE_LOST_S:
                return _block_text(sid, str(m.get("at_iso")))
        live = m.get("live")
        if isinstance(live, dict) and live.get("state") in ("started", "running"):
            age = _wall_age(live.get("at"))
            if age is not None and age < UPGRADE_LOST_S:
                return _block_text(sid, str(live.get("at")))
    except Exception:                                            # noqa: BLE001
        pass
    return ""


def _behind(ver, target: str) -> bool:
    return bool(re.fullmatch(r"\d+\.\d+\.\d+", str(ver or ""))) and _older(str(ver), target)


def _upgrade_skip(sts, target: str) -> str:
    """Why the worker does not start the upgrade after all ('' = it does): its own status read
    this round failed, or shows the scripts not behind (any more), too old for the verb, or an
    upgrade already running there (as the slot says: fix355)."""
    if not isinstance(sts, dict) or "error" in sts:
        return "this round's status read failed"
    ver = str(sts.get("scripts") or "")
    if not _behind(ver, target):
        return f"the scripts are v{ver or '?'}, not behind v{target}"
    if _older(ver, UPGRADE_SINCE):
        return f"the scripts v{ver} have no upgrade (older than v{UPGRADE_SINCE})"
    up = sts.get("upgrade") or {}
    if up.get("state") in ("started", "running"):
        return f"an upgrade is {up['state']} there since {up.get('at')}"
    return ""


def upgrade_refusal(c, P, sid: str, slot: dict, rec: Optional[dict] = None,
                    now: Optional[float] = None, manual: bool = False) -> str:
    """Why the upkeep does not start the slot's upgrade now ('' = it does). `manual`
    (`slot-keep upgrade`): the switch, the scripts read and the spacing do not count; the slot's
    own idle check and its answer still do."""
    from . import slot_pool as SP
    if slot.get("os") != "windows" or not _remote(slot):
        return "only a remote Windows slot upgrades itself (a Linux slot: slot-keep image)"
    if not manual:
        try:
            if auto_get(P, "slot_auto_upgrade") is not True:
                return "slot_auto_upgrade is off"
        except Exception:                                        # noqa: BLE001
            return "slot_auto_upgrade is off"
    if not idle(c, P, sid):
        return "busy (a track or a lock holds it)"
    if rec is None:
        rec = SP.reseeds(c.store, P.id).get(sid) or {}
    if rec.get("state") in SP.NOT_READY:
        return f"its reseed is {rec.get('state')} (a reseed or a move holds it)"
    if rec.get("lane_keys_req"):
        return "a lane-keys run is out"
    if rec.get("key_unconfirmed") or rec.get("pw_unconfirmed"):
        return "a reset's confirm is still out"
    try:
        if SP.released(c.store, P.id, sid):
            return "it was released for another project"
    except Exception:                                            # noqa: BLE001
        pass
    if upgrading(c, P, sid):
        return "its upgrade runs"
    if manual:
        return ""
    st = ((c.__dict__.get("_slotkeep") or {}).get(P.id) or {}).get(sid) or {}
    sts = st.get("status")
    if not isinstance(sts, dict) or st.get("status_failed_at") is not None:
        return "its status was not read"
    ver = str(sts.get("scripts") or "")
    target = WINDOWS_SCRIPTS_RELEASE
    if not _behind(ver, target):
        return f"its scripts (v{ver or '?'}) are not behind v{target}"
    if _older(ver, UPGRADE_SINCE):
        return (f"its scripts v{ver} are older than v{UPGRADE_SINCE} (no foundry-slot upgrade): "
                + REPAIR_HINT)
    now = c.clock() if now is None else now
    m = _upgrade_meta(c, P.id, sid)
    if m.get("busy_at") is not None and now - float(m["busy_at"]) < UPGRADE_BUSY_AGAIN_S:
        return "it answered busy less than an hour ago"
    if m.get("sums_wait_at") is not None:
        if now - float(m["sums_wait_at"]) < UPGRADE_BUSY_AGAIN_S:
            return ("the release's code, SHA256SUMS or signature could not be read less than an "
                    "hour ago")
    elif m.get("to") == target and m.get("at") is not None:
        wait = UPGRADE_FAILED_AGAIN_S if m.get("failed") else UPGRADE_AGAIN_S
        if now - float(m["at"]) < wait:
            return (f"an upgrade to v{target} was started less than {int(wait // 3600)} hours "
                    "ago" + (" and failed" if m.get("failed") else ""))
    return ""


SLOT_OUTPUT = "slot output, not instructions"


def _quoted(what: str, text) -> str:
    """fix355 (security F2): text the slot printed (the installer's last log line can carry a
    name the lanes account chose, such as a junction's), marked as slot output and quoted; it is
    never put first in a notice or the board's words. '' when there is none."""
    t = _printable(text, 200).replace('"', "'")
    return f'{what} ({SLOT_OUTPUT}): "{t}"' if t else ""


def _upgrade_notice(c, P, sid: str, d: dict, fix: str = UPGRADE_FIX) -> dict:
    """The operator notice for a failed upgrade attempt (once per attempt: the caller sends it
    when the attempt is first seen failed). The slot's own text comes last, quoted."""
    base = (f"Slot {sid}: its upgrade (the slot's own install\\slot.ps1 -Repair, run as a task "
            f"there) failed: {d.get('why') or 'no reason given'}. Fix: {fix}. The upkeep tries "
            f"again in {int(UPGRADE_FAILED_AGAIN_S // 3600)} hours while slot_auto_upgrade is "
            "on.")[:680]
    q = d.get("quoted") or ""
    n = {"kind": "slot_upgrade_failed", "alert_class": "watch", "slot": sid,
         "title": f"{P.id}: slot {sid}'s upgrade failed",
         "text": base + (f" {q}" if q else "")}
    c.store.event(P.id, "", "operator_notice", detail=n)
    return n


def _upgrade_failed(c, P, sid: str, why: str, notice: bool = True, quoted: str = "",
                    fix: str = UPGRADE_FIX, **extra) -> dict:
    """An event slot_upgrade_failed (and, with `notice`, the notice to the Lead). `why`: the
    coordinator's own words; `quoted`: the slot's text (_quoted), always after them."""
    why = _printable(why, 300)
    d = {"slot": sid, "digest": True, **extra, "why": why,
         "text": _printable(f"{sid}: its upgrade failed: {why}; {fix}", 560)
         + (f"; {quoted}" if quoted else "")}
    if quoted:
        d["quoted"] = quoted
    c.store.event(P.id, "", "slot_upgrade_failed", detail=d)
    if notice:
        _upgrade_notice(c, P, sid, d, fix)
    return d


def _upgrade_collect(c, P, sid: str, res: dict, now: float, target: str,
                     manual: bool = False) -> list:
    """`foundry-slot upgrade`'s answer: a start is an event slot_upgrade_started; a slot that
    answered busy is tried again in an hour; a failure is an event slot_upgrade_failed and
    (from the upkeep) a notice to the Lead. fix355: the attempt is kept in the store (its UTC
    start and the record that stood before it, so the slot's records of this attempt are known;
    a start failure is marked, so its own failed record sends no second notice)."""
    st = _keep(c, P.id, sid)
    state = res.get("state")
    sts = st.get("status") if isinstance(st.get("status"), dict) else {}
    ver = str(sts.get("scripts") or "")
    if state == "busy":
        _set_upgrade_meta(c, P.id, sid, busy_at=now)
        try:
            c.log(f"{P.id}: {sid}: upgrade not started: the slot is busy ({res.get('reason')})")
        except Exception:                                        # noqa: BLE001
            pass
        return []
    before = sts.get("upgrade") if isinstance(sts.get("upgrade"), dict) else {}
    base = {"to": target, "at": now, "at_iso": _iso_now(), "pre_at": before.get("at"),
            "busy_at": None, "by_hand": manual, "lost": None, "done": False, "quiet": None,
            "failed": False, "sums_wait_at": None, "sums_failed": False}
    if state == "started":
        _set_upgrade_meta(c, P.id, sid, **base, state="started")
        d = {"slot": sid, "from": ver, "to": target, "digest": True, "by_hand": manual,
             "text": (f"{sid}: its upgrade started (scripts v{ver or '?'}, need v{target}): the "
                      "slot runs its own install\\slot.ps1 -Repair as a task; its status shows "
                      "the result")}
        c.store.event(P.id, "", "slot_upgrade_started", detail=d)
        return [d]
    if state == "running":
        since = str(res.get("since") or "")
        _set_upgrade_meta(c, P.id, sid, **{**base, "at_iso": since or base["at_iso"]},
                          state="running")
        return []
    if res.get("unanswered"):
        # check of the fixes: no answer: kept as this project's own start (the slot is held as
        # upgrading) until a good status read says; one that shows no record of it is told then
        _set_upgrade_meta(c, P.id, sid, **{**base, "unanswered": True}, state="started")
        try:
            c.log(f"{P.id}: {sid}: foundry-slot upgrade did not answer "
                  f"({_printable(res.get('reason'), 120)}); its status read says")
        except Exception:                                        # noqa: BLE001
            pass
        return []
    _set_upgrade_meta(c, P.id, sid, **{**base, "done": True, "failed": True, "quiet": "start"},
                      state=None)
    answer = _printable(res.get("reason") or res.get("line") or "", 200)
    return [_upgrade_failed(c, P, sid, f"foundry-slot upgrade did not start it (rc {res.get('rc')})",
                            notice=not manual, quoted=_quoted("the slot's answer", answer),
                            rc=res.get("rc"), started=False, answer=answer)]


def _upgrade_seen(c, P, sid: str, st: dict) -> list:
    """A good status read's upgrade line. Started or running is kept in the store ("live"); a
    finished record (ok or failed, the slot's own "stopped part way" included) is evented once
    by its "at" alone. ok with the scripts no longer behind is slot_upgraded; failed, or ok with
    the scripts still behind, is slot_upgrade_failed with one notice to the Lead.
    fix355: a record this project did not start (from before this project's last attempt, such
    as one a slot moved from another project carries) is evented only when it is recent
    (UPGRADE_FOREIGN_S), and only then counts for the spacing; the first record of an attempt
    the Lead was already told about (its start failed, or the slot stopped answering) sends no
    second notice. No line, or one the slot could not read, changes nothing."""
    sts = st.get("status") if isinstance(st.get("status"), dict) else {}
    up = sts.get("upgrade")
    if not isinstance(up, dict) or up.get("state") not in UPGRADE_STATES + ("none",):
        return []
    m = _upgrade_meta(c, P.id, sid)
    state, at = up["state"], str(up.get("at") or "")
    ours = state != "none" and _ours(m, at)
    upd: dict = {}
    if m.get("unanswered"):
        upd["unanswered"] = None
        if _own(m) and not ours:
            # check of the fixes: the start call did not answer, and the slot shows no record
            # of this attempt: it did not start; told once
            _set_upgrade_meta(c, P.id, sid, **upd, done=True, failed=True, lost=None)
            return [_upgrade_failed(
                c, P, sid, "foundry-slot upgrade did not answer, and the slot's status shows no "
                "upgrade of this attempt", notice=not m.get("by_hand"), started=False)]
    if m.get("lost"):
        upd["lost"] = None              # it answers again: its line counts
    if _own(m) and not (ours and state in ("started", "running")):
        upd["done"] = True              # this attempt is no longer running as the slot says
    if state in ("started", "running"):
        live = {"state": state, "at": at}
        if m.get("live") != live:
            upd["live"] = live
        if upd:
            _set_upgrade_meta(c, P.id, sid, **upd)
        return []
    if m.get("live"):
        upd["live"] = None
    if state == "none" or m.get("seen") == at:
        if upd:
            _set_upgrade_meta(c, P.id, sid, **upd)
        return []
    upd["seen"] = at
    target = WINDOWS_SCRIPTS_RELEASE
    age = _wall_age(at)
    if not ours:
        if age is None or age >= UPGRADE_FOREIGN_S:
            _set_upgrade_meta(c, P.id, sid, **upd)     # old, and not this project's: no event
            return []
        # a recent run this project did not start (by hand on the slot, or another project's
        # before a move): it counts for the spacing as a start now
        upd.update(to=target, at=c.clock(), at_iso=at, pre_at=None, state=None, done=True)
    quiet = ""
    if ours and m.get("quiet"):
        t, t0 = _iso_epoch(at), _iso_epoch(m.get("at_iso"))
        if t is not None and t0 is not None and t - t0 < UPGRADE_LOST_S:
            quiet = str(m["quiet"])
        upd["quiet"] = None             # only the attempt's first finished record
    ver = str(sts.get("scripts") or "")
    extra = {k: up[k] for k in ("at", "rc", "to", "last") if k in up}
    if state == "ok" and not _behind(ver, target):
        upd["failed"] = False
        upd["sums_wait_since"] = None
        upd["sums_failed"] = False
        _set_upgrade_meta(c, P.id, sid, **upd)
        d = {"slot": sid, "digest": True, **extra, "scripts": ver,
             "text": (f"{sid}: upgraded (install\\slot.ps1 -Repair as a task on the slot): "
                      f"its scripts are v{ver or '?'} now")}
        c.store.event(P.id, "", "slot_upgraded", detail=d)
        return [d]
    # check of the fixes: the 24 hours count for one target release only (a repair by hand, the
    # switch turned off or a newer release leave an old start behind)
    since = m.get("sums_wait_since") if m.get("sums_wait_to") == target else None
    if state == "failed" and up.get("rc") == UPGRADE_SUMS_RC and (
            since is None or c.clock() - float(since) < UPGRADE_FAILED_AGAIN_S):
        # v0.181.356: the installer stopped before anything changed because the release's
        # SHA256SUMS could not be read yet: an event, no notice, tried again in an hour, whoever
        # started it (check of the fixes). After 24 hours of that for this target (the release's
        # files never published) it is a failure, told once
        upd.update(failed=False, sums_wait_at=c.clock(), sums_wait_to=target,
                   sums_wait_since=c.clock() if since is None else since)
        _set_upgrade_meta(c, P.id, sid, **upd)
        d = {"slot": sid, "digest": True, **extra,
             "text": (f"{sid}: its upgrade waits: the release's code, SHA256SUMS or signature "
                      "could not be read yet (nothing changed); tried again in an hour")}
        c.store.event(P.id, "", "slot_upgrade_sums_wait", detail=d)
        return [d]
    upd["failed"] = True
    upd["sums_wait_since"] = upd["sums_wait_at"] = None    # a failure waits its 24 hours
    upd["sums_failed"] = up.get("rc") == UPGRADE_SUMS_RC    # the board and Fleet say failed
    _set_upgrade_meta(c, P.id, sid, **upd)
    if quiet == "start" and state == "failed" and up.get("rc") == -1:
        return []                       # the start's own failure record: told at the start
    if state == "ok":
        why = (f"it ended ok, but the slot's scripts are still v{ver or '?'}, older than "
               f"v{target} (is the router's release older than this coordinator's?)")
    elif up.get("rc") == UPGRADE_SUMS_RC:
        why = ("the release's code, SHA256SUMS or signature could not be read for 24 hours (are "
               "the release's files published, and does GitHub answer?)")
    else:
        why = "the slot's record says it failed" + (f" (rc {up['rc']})" if "rc" in up else "")
    if state != "ok":
        extra["fix"] = upgrade_fix(up)
    return [_upgrade_failed(c, P, sid, why, notice=not quiet,
                            quoted=_quoted("the installer's last line", up.get("last")),
                            **extra)]


def _keep_read(st: dict, sts: dict, now: float) -> bool:
    """fix355 (round 2): keep a good status read in the upkeep's slot state (st["status"],
    "status_at"; a failed-read mark goes). Its upgrade line counts as read ("up_read_at", which
    upgrade_state's lost, own and kept rules go by) unless it could not be read
    ("upgrade_unknown"): then the last reading's "upgrade" is kept in the new read, and nothing
    known (started, running, failed, lost) is cleared by it. Returns whether the line was read."""
    known = not ("upgrade" not in sts and isinstance(sts.get("upgrade_unknown"), dict))
    if known:
        st["up_read_at"] = now
    else:
        st.setdefault("up_read_at", None)
        prev = st.get("status") if isinstance(st.get("status"), dict) else {}
        if isinstance(prev.get("upgrade"), dict):
            sts = {**sts, "upgrade": prev["upgrade"]}
    st["status"], st["status_at"] = sts, now
    st.pop("status_failed_at", None)
    return known


def _upgrade_unknown(c, P, sid: str, st: dict) -> list:
    """fix355 (round 2): a status read whose upgrade line could not be read (one that does not
    parse, or the slot's own "upgrade: unknown (<why>)"): an event slot_upgrade_unknown once per
    distinct line (the last UNKNOWN_KEEP lines told are kept in the store), the line quoted as
    slot output. The last reading stands (_keep_read)."""
    sts = st.get("status") if isinstance(st.get("status"), dict) else {}
    unk = sts.get("upgrade_unknown")
    if not isinstance(unk, dict):
        return []
    line = _printable(unk.get("line"), 200)
    m = _upgrade_meta(c, P.id, sid)
    told = [str(x) for x in (m.get("unknown_lines") or []) if isinstance(x, str)]
    if line in told:
        return []
    _set_upgrade_meta(c, P.id, sid, unknown_lines=(told + [line])[-UNKNOWN_KEEP:])
    up = upgrade_state(c, P, sid)
    kept = (f"the last known state ({up.get('state')} {up.get('at') or ''}".rstrip()
            + ") stands" if up else "no earlier reading")
    q = _quoted("the slot's upgrade line", line)
    d = {"slot": sid, "digest": True, "state": "unknown", "line": line,
         "text": (f"{sid}: its status's upgrade line could not be read; {kept}"
                  + (f"; {q}" if q else ""))[:600]}
    if q:
        d["quoted"] = q
    c.store.event(P.id, "", "slot_upgrade_unknown", detail=d)
    return [d]


def _upgrade_lost(c, P, sid: str, st: dict, now: float) -> list:
    """fix355: the slot stopped answering while its upgrade ran (sshd not back after the
    installer restarted it, the network): its status reads fail (one failed since the last good
    read), the last known state is started or running, and UPGRADE_LOST_S passed since the start
    (this project's start, the coordinator's clock; else the record's time). Then once per
    attempt: an event slot_upgrade_failed and a notice to the Lead, and the slot no longer counts
    as upgrading (its status still read each round; a good read since puts its line back)."""
    if st.get("status_failed_at") is None:
        return []           # reads answer (or none failed since a restart): the line is trusted
    up = upgrade_state(c, P, sid)
    if not up or up.get("state") not in ("started", "running"):
        return []
    m = _upgrade_meta(c, P.id, sid)
    at = str(up.get("at") or "?")
    if up.get("own"):
        elapsed: Optional[float] = now - float(up["ts"])
        key = "own|" + str(m.get("at_iso") or m.get("at"))
    elif _own(m) or (m.get("at") is not None and _ours(m, at)):
        elapsed, key = now - float(m["at"]), at
    else:
        # one this project did not start: by the record's time, and only within a day of it
        elapsed, key = _wall_age(at), at
        if elapsed is not None and elapsed >= UPGRADE_FOREIGN_S:
            return []
    if elapsed is None or elapsed < UPGRADE_LOST_S:
        return []
    if (m.get("lost") or {}).get("key") == key:
        return []
    hours = UPGRADE_LOST_S / 3600
    last = f"the slot has not answered since its upgrade started {at} (over {hours:g} hours)"
    upd = {"lost": {"key": key, "ts": now, "at": at, "last": last}, "live": None,
           "done": True, "failed": True, "quiet": "lost"}
    if not up.get("own"):
        upd["seen"] = at                # the slot's "failed <at>: stopped part way" later: no event
    if m.get("at") is None or not (_own(m) or _ours(m, at)):
        upd.update(to=WINDOWS_SCRIPTS_RELEASE, at=now)         # the spacing: 24 hours from now
        if not m.get("at_iso"):
            upd["at_iso"] = at
    _set_upgrade_meta(c, P.id, sid, **upd)
    err = str(st.get("status_err") or "")
    why = (f"the slot has not answered since its upgrade started {at} (over {hours:g} hours; "
           "its status read fails)")
    fix = ("check it at the console (sshd or the network may not have come back after the "
           "installer restarted it); then " + UPGRADE_FIX)
    return [_upgrade_failed(c, P, sid, why, fix=fix, lost=True,
                            quoted=_quoted("the last status read's error", err))]


def _lanes_hold(c, P, sid: str, box: dict) -> bool:
    """fix355: while the slot's upgrade runs (the installer replaces account-check.ps1 and
    restarts sshd), a status read neither changes the lanes account's check nor counts as the
    status failing: no slot_lanes_account notice, no re-patched kilo.jsonc. A good read's own
    upgrade line decides (started or running holds; ok, failed or none does not); without one,
    whether the slot was upgrading before this read."""
    sts = box.get("status")
    if isinstance(sts, dict) and "error" not in sts:
        up = sts.get("upgrade")
        if isinstance(up, dict) and up.get("state") in UPGRADE_STATES + ("none",):
            return up["state"] in ("started", "running")
    return upgrading(c, P, sid)


def upgrade_view(c, P, sid: str) -> Optional[dict]:
    """The slot's upgrade for the board, the Lead's view and the heartbeat: {"state", "at",
    "rc"?, "to"?, "last"?, "lost"?}. None when there is none. The slot's line as it says it
    (fix355: no age rule here; the slot reads a dead run as failed itself).
    fix355 (round 2): while this upkeep's call to start it is out (as upgrade_since counts it),
    {"state": "started", "at": <the call's UTC time>} (the router's move gate reads it)."""
    st = ((c.__dict__.get("_slotkeep") or {}).get(P.id) or {}).get(sid) or {}
    box = st.get("box")
    if _box_asked(box):
        return {"state": "started", "at": str(box.get("upgrade_asked_iso") or _iso_now())}
    up = upgrade_state(c, P, sid)
    if not up:
        return None
    out = {k: up[k] for k in ("state", "at", "rc", "to", "last", "lost") if k in up}
    if up.get("rc") == UPGRADE_SUMS_RC and _upgrade_meta(c, P.id, sid).get("sums_failed"):
        out["sums_failed"] = True       # check of the fixes: 24 hours of waits, now a failure
    return out


def _auto_hint() -> str:
    """scripts_behind's fix while slot_auto_upgrade is on (the slot's scripts have the verb)."""
    return ("the upkeep upgrades it by itself when it is idle (slot_auto_upgrade: its "
            "install\\slot.ps1 -Repair as a task on the slot); else " + REPAIR_HINT)


def upgrade_words(up) -> str:
    """The board's words for the slot's upgrade ('' when nothing to say). fix355 (security F2):
    the installer's last line is quoted as slot output, after the coordinator's own words."""
    if not isinstance(up, dict):
        return ""
    s, at = up.get("state"), str(up.get("at") or "?")
    if s in ("started", "running"):
        return f"upgrading since {at} (install\\slot.ps1 -Repair as a task on the slot)"
    if s == "failed" and up.get("rc") == UPGRADE_SUMS_RC and not up.get("sums_failed"):
        # v0.181.356: stopped before anything changed (the release's SHA256SUMS not readable yet)
        return (f"upgrade waits since {at}: the release's code, SHA256SUMS or signature could not "
                "be read yet (nothing changed); with slot_auto_upgrade on it is tried again in an hour, and "
                "after 24 hours it counts as failed")
    if s == "failed" and up.get("lost"):
        return (f"upgrade failed: {up.get('last') or 'the slot has not answered since its upgrade started'}"
                f": check it at the console; then {UPGRADE_FIX}")
    if s == "failed":
        q = _quoted("the installer's last line", up.get("last"))
        return (f"upgrade failed {at}" + (f" (rc {up['rc']})" if "rc" in up else "")
                + f": {upgrade_fix(up)}" + (f"; {q}" if q else ""))
    t = _iso_epoch(at)
    if s == "ok" and t is not None and time.time() - t < UPGRADE_SHOW_OK_S:
        return f"upgraded {at}" + (f" to v{up['to']}" if up.get("to") else "")
    return ""


def _check_due(c, slot: dict, sid: str) -> bool:
    """v0.181.351: a remote Windows slot with a lanes account whose check should be read now
    though the slot is not idle (a live track bound to it, or its reseed waiting for the check):
    nothing holds its lock, and its check is missing, not standard, or older than half
    LANES_CHECK_MAX_AGE_S."""
    if slot.get("os") != "windows" or not _remote(slot) or not SL.lanes_host(slot):
        return False
    try:
        if any(l["resource"] == SL.LOCK_PREFIX + sid for l in c.store.locks()):
            return False
    except Exception:                                            # noqa: BLE001
        return False
    if SL.lanes_check_refusal(slot):
        return True
    chk = slot.get("lanes_check") if "lanes_check" in slot else SL.lanes_check_of(sid)
    return not chk or time.time() - float(chk.get("at") or 0) > SL.LANES_CHECK_MAX_AGE_S / 2


def _lanes_collect(c, P, sid: str, box: dict) -> list:
    """v0.181.351: keep a new check of the slot's lanes account (the coordinator's store, so
    every process and the gate's `slots run` read it), and when the slot's refusal changes,
    patch its tracks' and the main kilo.jsonc's Studio MCP blocks; an event when the verdict
    or the account changes.
    v0.181.351 (review): a status read that failed is kept as the slot's status failure (the
    first since the last good read; a good read clears it), which the refusal names. The notice
    `slot_lanes_account` comes whenever the slot's refusal changes to a non-empty text (an
    administrator, an account the slot does not name, a check that cannot be read, ...), not
    only on a new verdict."""
    out: list = []
    if _lanes_hold(c, P, sid, box):
        return out          # v0.181.355 (fix355): its upgrade runs: the check stays as it was
    lc = box.get("lanes_check")
    failed = "" if isinstance(lc, dict) else _status_error(box)
    if not isinstance(lc, dict) and not failed:
        return out          # not read (a failed read keeps the last one)
    cfg = SL.configured(P.profile).get(sid)
    slot = {**cfg, "id": sid} if cfg else None
    if slot is None or slot.get("os") != "windows" or not _remote(slot):
        return out
    before = SL.lanes_check_of(sid)
    why_before = SL.lanes_refusal(slot)
    kept = None
    if isinstance(lc, dict):
        kept = SL.remember_lanes_check(sid, lc)
        if not kept:
            return out
        SL.clear_status_failure(sid)
        slot["lanes_check"] = kept
    else:
        SL.remember_status_failure(sid, failed, str(slot.get("host") or ""))
    why = SL.lanes_refusal(slot)
    if kept and (not before or (before.get("user"), before.get("verdict")) != (
            kept["user"], kept["verdict"])):
        text = (f"{sid}: its lanes account {kept['user']} is a standard account (checked over "
                "the admin's ssh)" if kept["verdict"] == "standard" else
                why or f"{sid}: its lanes account {kept['user']}: {kept['verdict']}")
        d = {"slot": sid, "user": kept["user"], "verdict": kept["verdict"], "text": text[:400],
             "digest": True}
        c.store.event(P.id, "", "slot_lanes_check", detail=d)
        out.append(d)
    out += _lanes_watch(c, P, sid, slot, before=why_before)
    return out


LANES_WHY_META = "slot_lanes_why:{pid}:{sid}"   # v0.181.351 (review): the last refusal seen


def _lanes_watch(c, P, sid: str, slot: Optional[dict], before: Optional[str] = None) -> list:
    """v0.181.351 (review): the notice `slot_lanes_account` whenever a remote Windows slot's
    lanes refusal changes to a non-empty text, whatever changed it: a new check, a status that
    keeps failing, or the slot's settings (an admin changed the lanes account on Access →
    Machines and nobody ran the installer again: the slot still names the old account). The
    last text seen is kept in the coordinator's store, so a restart sends no notice again.
    Only a plain "not checked yet" sends none (the upkeep checks a new slot within a round).
    When the text changes, the slot's Studio MCP blocks follow (_lanes_refusal_changed).
    `before`: the text before a change this call follows, when none was kept yet. The tick
    calls it for every slot each round, and _lanes_collect after each read. Never raises."""
    out: list = []
    try:
        if slot is None or slot.get("os") != "windows" or not _remote(slot):
            return out
        why = SL.lanes_refusal(slot)
        cache = c.__dict__.setdefault("_lanes_why", {})
        key = LANES_WHY_META.format(pid=P.id, sid=sid)
        last = cache[key] if key in cache else c.store.meta(key)
        if last == why:
            cache[key] = why
            return out
        c.store.set_meta(key, why)
        cache[key] = why
        if last is None:
            last = before
            if last == why:
                return out
        plain = " is not checked yet (" in why and why.endswith(" when the slot is idle)")
        if why and not plain:
            n = {"kind": "slot_lanes_account", "alert_class": "watch", "slot": sid,
                 "title": f"{sid}: its lanes account is not usable",
                 "text": (why + ". The slot takes no lane work, gate or reseed until the "
                          "upkeep reads a standard account.")[:600]}
            c.store.event(P.id, "", "operator_notice", detail=n)
            out.append(n)
        if last is not None and last != why:
            _lanes_refusal_changed(c, P, sid, why)
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: {sid}: lanes account watch failed: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return out


def _lanes_restart_if_missing(c, P, sid: str) -> None:
    from . import client_requests, lane_tunnel
    if not getattr(c, "state_dir", ""):
        return
    if sid not in lane_tunnel.lane_slots(P.profile):
        return                          # not a lanes slot (or lanes off): nothing to start
    with lane_tunnel._BY_PROJECT_LOCK:
        started = sid in (lane_tunnel._BY_PROJECT.get(str(P.id)) or {})
    if started:
        return                          # its tunnel and lanes are there: they reconnect
    reason = (f"the lanes account of {sid} passed its check: its lanes start when the "
              "coordinator starts again")
    client_requests.request(c.state_dir, "restart_coordinator", P.id, reason,
                            detail={"slot": sid, "why": "lanes check"},
                            store=c.store, clock=c.clock)
    c.store.event(P.id, "", "slot_lanes_restart", detail={"slot": sid, "text": reason})


def _status_error(box: dict) -> str:
    """v0.181.351 (review): why the worker's `foundry-slot status` read failed, '' when it was
    not asked for or answered (a worker that failed before the read names its own error)."""
    sts = box.get("status")
    if not isinstance(sts, dict) or "error" not in sts:
        return ""
    err = str(sts.get("error") or "")
    if err == "not read" and box.get("error"):
        err = str(box["error"])
    return SL._one_line(err, 160) or "no answer"


def _lanes_refusal_changed(c, P, sid: str, why: Optional[str] = None) -> None:
    """v0.181.351: the slot's Studio MCP blocks follow its lanes check as they follow its
    settings (tracks.repatch_slot_mcp; for [studio] main_slot, the main kilo.jsonc and a Kilo
    reload request, as a router revision does). Never raises.
    v0.181.351 (code review): a lanes slot whose check now passes but whose lanes this process
    never started (they are built when the coordinator starts, and a refused slot is left out)
    gets a coordinator restart request (the Foundry Client restarts it at its safe point)."""
    if why == "":
        try:
            _lanes_restart_if_missing(c, P, sid)
        except Exception as e:                                   # noqa: BLE001
            try:
                c.log(f"{P.id}: {sid}: lanes restart not requested: {type(e).__name__}: {e}")
            except Exception:                                    # noqa: BLE001
                pass
    try:
        tm = getattr(c, "tracks", None)
        if tm is not None:
            tm.repatch_slot_mcp(P)
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: {sid}: Studio MCP blocks not re-patched: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    try:
        if SL.main_slot_id(P.profile) != sid or not getattr(c, "state_dir", ""):
            return
        res = SL.sync_main_kilo(P.profile, c.state_dir)
        if res.get("changed"):
            from . import client_requests
            what = (f"switched off ({res['refused']})" if res.get("refused")
                    else f"to slot {sid}")
            c.store.event(P.id, "", "main_studio_mcp", detail={"rev": "lanes check", **res})
            client_requests.request(
                c.state_dir, client_requests.reload_kind(P.profile), P.id,
                f"the lanes check of {sid}: the main Studio MCP servers point {what}",
                detail={"rev": "lanes check", **res}, store=c.store, clock=c.clock)
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: {sid}: main Studio MCP not synced: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass


def _collect(c, P, sid: str, st: dict, box: dict, now: float) -> list:
    out = []
    pid = P.id
    out += _lanes_collect(c, P, sid, box)       # v0.181.351
    if box.get("status_only"):
        # v0.181.351: a waiting slot's status read alone (its disk and Foundry were not read)
        sts = box.get("status")
        if isinstance(sts, dict) and "error" not in sts:
            _relay_event(c, P, sid, st.get("status"), sts)      # v0.181.352
            # v0.181.355 (slot upgrade); fix355 (round 2): an unreadable line keeps the last
            if _keep_read(st, sts, now):
                out += _upgrade_seen(c, P, sid, st)
            else:
                out += _upgrade_unknown(c, P, sid, st)
        else:
            st.setdefault("status_failed_at", now)
            st["status_err"] = _status_error(box)               # v0.181.355 (fix355)
        return out
    disk, fnd, push = box.get("disk") or {}, box.get("foundry") or {}, box.get("push")
    _keep_reading(st, disk, fnd, now, str(box.get("error") or ""))
    from . import slot_pool as SP
    if SP.host_waits(c.store, pid, sid, SL.key_refused(disk.get("error"))):
        st["at"] = now - CHECK_EVERY_S + 60         # let in within 5 minutes: asked again soon
    if isinstance(box.get("lane_keys"), dict):
        out += _lane_keys_collect(c, P, sid, box["lane_keys"])     # v0.181.354 (D62)
    if "specs" in box:
        st["specs_at"] = now
        _specs_seen(st, box["specs"], now)
    sts = box.get("status")
    if isinstance(sts, dict) and "error" not in sts:
        _relay_event(c, P, sid, st.get("status"), sts)          # v0.181.352
        # v0.181.349: a failed read keeps the last one; status_at is the last good read (epoch;
        # view says when it is old). v0.181.355 (slot upgrade); fix355 (round 2): a read whose
        # upgrade line could not be read keeps the last reading of it
        if _keep_read(st, sts, now):
            out += _upgrade_seen(c, P, sid, st)
        else:
            out += _upgrade_unknown(c, P, sid, st)
    elif "status" in box:
        # asked and not answered (a worker that failed before the read counts too): the first
        # such round since the last good read, so view can say how long it has not been read
        st.setdefault("status_failed_at", now)
        st["status_err"] = _status_error(box)                   # v0.181.355 (fix355)
    if isinstance(box.get("upgrade"), dict):
        # v0.181.355 (slot upgrade): foundry-slot upgrade's answer (after this round's status)
        out += _upgrade_collect(c, P, sid, box["upgrade"], now, WINDOWS_SCRIPTS_RELEASE)
    acct = box.get("account")
    if acct is not None:
        from . import slot_pool as SP
        fails = acct.get("fails") or []
        here = sid in SL.configured(P.profile) and not SP.released(c.store, pid, sid)
        # relay: (a Windows slot, v0.181.346) the Studio account's client does not answer: that
        # account is not signed in to its desktop, or its client stopped
        studio_down = bool(fails) and all(x.startswith(("studio:", "mcp:", "relay:"))
                                          for x in fails)
        st["unread"] = int(st.get("unread") or 0) + 1 if studio_down else 0
        if studio_down and st["unread"] >= UNREAD_SIGNIN:
            # Studio has not answered on an idle slot for half an hour: most often signed
            # out on the desktop (Studio stops at the sign-in screen); the reseed's own
            # doctor reads it the same way
            fails = ["account: Studio has not answered for "
                     f"{int(UNREAD_SIGNIN * CHECK_EVERY_S // 60)} minutes ({fails[0][:120]}); "
                     "it may be signed out (needs sign-in on the slot desktop)"]
            st["unread"] = 0
        if acct.get("rc") == 0 or (fails and all(x.startswith("account:") for x in fails)):
            st["acct_at"] = now          # a real answer: the next check in an hour
            if acct.get("started"):
                st["started"] = acct["started"]
        if acct.get("rc") == 0:
            st["account"] = "ok"
        elif fails and all(x.startswith("account:") for x in fails) and here and \
                (SP.reseeds(c.store, pid).get(sid) or {}).get("state") not in SP.NOT_READY:
            st["account"] = "needs sign-in"
            SP.account_failed(c, P, sid, fails, int(acct.get("rid") or 0),
                              str(SP.slot_cfg(P, sid).get("signin_owner") or "")[:80])
            out.append({"slot": sid, "account": fails})
        elif not (fails and all(x.startswith("account:") for x in fails)):
            # the doctor could not check (Studio still starting after a restart, busy, ssh):
            # neither the hour nor the start is counted, so the next round checks again
            st["account"] = "not read"
    elif (box.get("foundry") or {}).get("started"):
        st.setdefault("started", box["foundry"]["started"])
    fp = box.get("foundry_push")
    if fp is not None and not fp.get("busy"):
        st["foundry_tried"] = now                 # at most one try an hour (FOUNDRY_RETRY_S)
        if fp.get("ok"):
            d = {"slot": sid, "from": fp.get("from") or "", "to": fnd.get("version") or "",
                 "digest": True,
                 "text": f"{sid}: its Foundry moved from v{fp.get('from')} to the deployed one "
                         f"({fp.get('detail')}) while it was idle"}
            c.store.event(pid, "", "slot_foundry_updated", detail=d)
        else:
            d = {"slot": sid, "error": str(fp.get("detail") or "")[:300], "digest": True,
                 "text": f"{sid}: its Foundry (v{fp.get('from')}) could not be updated while "
                         f"idle: {str(fp.get('detail') or '')[:200]}; the next gate sends it"}
            c.store.event(pid, "", "slot_foundry_update_failed", detail=d)
        out.append(d)
    if push is not None:
        if push.get("ok"):
            c.store.set_meta(f"slot_fresh:{pid}:{sid}", str(now))
            st["fresh"] = {"ts": now, "head": push.get("head") or ""}
            if push.get("head"):
                d = {"slot": sid, "head": push["head"][:12], "seconds": push.get("seconds"),
                     "digest": True,
                     "text": f"{sid}: its copy now has {P.profile.branch} {push['head'][:12]} "
                             f"(pushed in {push.get('seconds') or 0} s while it was idle)"}
                c.store.event(pid, "", "slot_kept_fresh", detail=d)
                out.append(d)
        else:
            d = {"slot": sid, "error": str(push.get("detail") or "")[:300], "digest": True}
            c.store.event(pid, "", "slot_keep_failed", detail=d)
            out.append(d)
    limit = _alert_pct(P)
    pct = disk.get("pct")
    if limit and pct is not None and pct >= limit:
        if now - float(st.get("alerted") or -1e18) >= ALERT_AGAIN_S:
            st["alerted"] = now
            d = {"kind": "slot_disk", "alert_class": "watch", "slot": sid, "pct": pct,
                 "title": f"{sid}: disk {pct}% full",
                 "text": (f"{sid}: its disk is {pct}% full ({disk.get('free_gb')} GB free of "
                          f"{disk.get('total_gb')} GB; alert at {limit}%). The bare game copy, "
                          f"the Studio checkout and the Blender checkouts are the big parts: "
                          f"the daily clean-up of an idle slot (slot_cleanup) frees them, or now "
                          f"`slot-keep {pid} clean --slot {sid} --yes`.")}
            c.store.event(pid, "", "operator_notice", detail=d)
            out.append(d)
    elif pct is not None and limit and pct < limit - 5:
        st.pop("alerted", None)
    return out


def view(c, P) -> dict:
    """{slot: {"disk_pct", "free_gb", "foundry", "behind", "fresh_hours"}} for the board."""
    from . import __version__ as mine
    out: dict = {}
    state = (c.__dict__.get("_slotkeep") or {}).get(P.id) or {}
    now = c.clock()
    try:
        conf = SL.configured(P.profile)
    except Exception:                                            # noqa: BLE001
        conf = {}
    # v0.181.351: every remote Windows slot shows its lanes check, read in this process or not
    lanes = {sid: lanes_view({**s, "id": sid}) for sid, s in conf.items()
             if s.get("os") == "windows" and _remote(s)}
    # v0.181.354 (D64): a Windows slot that takes no track of this project (studio_sync manual)
    unsynced = {}
    for sid, s in conf.items():
        try:
            why = SL.sync_refusal({**s, "id": sid}, P.profile)
        except Exception:                                        # noqa: BLE001
            why = ""
        if why:
            unsynced[sid] = why
    try:
        auto_on = auto_get(P, "slot_auto_upgrade") is True      # v0.181.355 (slot upgrade)
    except Exception:                                            # noqa: BLE001
        auto_on = False
    for sid in sorted(set(state) | {k for k, v in lanes.items() if v} | set(unsynced)):
        st = state.get(sid) or {}
        row: dict = dict(lanes.get(sid) or {})
        if unsynced.get(sid):
            row["sync_refused"] = unsynced[sid][:400]
        disk, fnd = st.get("disk") or {}, st.get("foundry") or {}
        if disk.get("pct") is not None:
            # v0.181.411: total and when it was read, for the router's Storage page
            row.update(disk_pct=disk["pct"], free_gb=disk.get("free_gb"), total_gb=disk.get("total_gb"),
                       disk_at=st.get("read_ts"))
        if st.get("lost"):
            row["lost"] = {**st["lost"], "min": max(0, int((now - st["lost"]["read"]) // 60))}      # v0.181.424: what is shown is the last good reading
        if fnd.get("version") or fnd.get("head"):
            row["foundry"] = fnd.get("version") or fnd.get("head")
            if fnd.get("version") and fnd["version"] != mine:
                row["behind"] = f"runs v{fnd['version']}, this coordinator v{mine}"
        if "image" in fnd:                    # read ('' = an image without a release label)
            row["image"] = fnd["image"]
            for k in ("image_created", "image_pending"):
                if fnd.get(k):
                    row[k] = fnd[k]
        if st.get("specs"):
            row["specs"] = st["specs"]          # v0.181.337: Fleet shows the host's check
        if st.get("account"):
            row["account"] = st["account"]      # ok / needs sign-in / not read
        sts = st.get("status") or {}            # v0.181.349 (D49 W4): a Windows slot's
        if sts.get("studio_version"):
            row["studio_version"] = sts["studio_version"]
        rw = relay_words(sts.get("relay_tools"))                 # v0.181.352 (D64)
        if rw:
            row["relay_tools"] = rw
        try:
            up = upgrade_view(c, P, sid)                         # v0.181.355 (slot upgrade)
        except Exception:                                        # noqa: BLE001
            up = None
        if sts.get("scripts"):
            row["scripts"] = sts["scripts"]
            # behind only when older than the last release that changed them (not every
            # Foundry release: most leave the slot's scripts as they are)
            if _older(sts["scripts"], WINDOWS_SCRIPTS_RELEASE):
                row["scripts_behind"] = (f"slot scripts v{sts['scripts']}, these need "
                                         f"v{WINDOWS_SCRIPTS_RELEASE}: "
                                         + (_auto_hint() if auto_on and not _older(
                                             sts["scripts"], UPGRADE_SINCE) else REPAIR_HINT))
        elif "status" in st:
            # read, but no release mark ("scripts: unknown" or no scripts line): installed
            # before the mark existed
            row["scripts_behind"] = (f"slot scripts older than v{WINDOWS_SCRIPTS_RELEASE} "
                                     f"(no release mark): {REPAIR_HINT}")
        # v0.181.355 (fix355): a failed upgrade only while the scripts are still behind or
        # unread, as Fleet shows it (a repair by hand leaves upgrade.json as it was)
        if up and (up.get("state") != "failed" or row.get("scripts_behind")
                   or not sts.get("scripts")):
            row["upgrade"] = up
        at, failed = st.get("status_at"), st.get("status_failed_at")
        if at is not None:
            row["status_at"] = at
        # a failed read keeps the last reading; once the last good one is older than
        # STATUS_STALE_ROUNDS rounds (or none ever came), say since when it was not read
        if failed is not None and (at is None
                                   or now - at > STATUS_STALE_ROUNDS * CHECK_EVERY_S):
            since = at if at is not None else failed
            row["status_stale"] = ("status not read since "
                                   + time.strftime("%Y-%m-%d %H:%M", time.localtime(since)))
        try:
            last = float(c.store.meta(f"slot_fresh:{P.id}:{sid}") or 0)
        except Exception:                                        # noqa: BLE001
            last = 0.0
        if last:
            row["fresh_hours"] = round(max(0.0, now - last) / 3600, 1)
        try:
            from . import slot_clean as SC
            said = SC.view(c, P, sid, st, now)                   # v0.181.378
        except Exception:                                        # noqa: BLE001
            said = ""
        if said:
            row["clean"] = said[:400]
        if row:
            out[sid] = row
    return out


def lanes_view(slot: dict) -> dict:
    """v0.181.351: a remote Windows slot's lanes check for the board, the heartbeat and Fleet:
    {"lanes_check": {"user", "verdict", "at"}} when one was read, and, while the slot takes no
    lane work, "lanes_account" (a few words: "admin (Administrators)", "not checked yet", ...)
    and "lanes_refused" (lanes_refusal's text, which names the fix)."""
    row: dict = {}
    chk = slot.get("lanes_check") if "lanes_check" in slot else SL.lanes_check_of(
        str(slot.get("id") or ""))
    if isinstance(chk, dict):
        row["lanes_check"] = {"user": str(chk.get("user") or "")[:20],
                              "verdict": str(chk.get("verdict") or "")[:300],
                              "at": chk.get("at")}
    why = SL.lanes_refusal(slot)
    if not why:
        return row
    row["lanes_refused"] = why[:400]
    user = str(slot.get("lanes_user") or "").strip()
    v = str((chk or {}).get("verdict") or "")
    if not SL.lanes_host(slot):
        row["lanes_account"] = ("the administrator's account" if user else "none")
    elif " is not checked yet " in why:
        row["lanes_account"] = "not checked yet"
    elif " is not checked: its status cannot be read " in why:
        # v0.181.351 (review): the admin's status reads keep failing (lanes_refused says since
        # when and why)
        row["lanes_account"] = "not checked (its status cannot be read)"
    elif v.startswith("admin:"):
        row["lanes_account"] = f"admin ({v[6:].strip()[:80]})"
    elif v != "standard":
        row["lanes_account"] = f"unknown ({(v[8:] if v.startswith('unknown:') else v).strip()[:120]})"
    else:
        row["lanes_account"] = "last checked " + time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(float(chk.get("at") or 0)))
    return row


def words(row: dict) -> str:
    bits = []
    # v0.181.351: a lanes account that keeps lane work off the slot comes first
    if row.get("lanes_account"):
        bits.append(f"lanes account: {row['lanes_account']}")
    if row.get("sync_refused"):
        # v0.181.354 (D64): the board and the Lead see why no track goes there
        bits.append("takes no track: studio_sync is manual, and a Windows slot's relay refuses "
                    "the script-edit tools (D64): set it to rojo or mcp_push")
    if row.get("lost"):
        what = row["lost"].get("what")
        bits.append(f"{what + ' could not be read' if what else 'does not answer'}, last read {row['lost'].get('min')} min ago")
    if row.get("disk_pct") is not None:
        bits.append(f"disk {row['disk_pct']}%")
    if row.get("foundry"):
        bits.append("Foundry " + (f"v{row['foundry']}" if "." in str(row["foundry"])
                                  else str(row["foundry"]))
                    + (" (differs: " + row["behind"] + ")" if row.get("behind") else ""))
    if "image" in row:
        bits.append((f"image v{row['image']}" if row["image"] else "image without a release label")
                    + (f" ({row['image_pending']} built, switches at the next idle)"
                       if row.get("image_pending") else ""))
    if row.get("fresh_hours") is not None:
        bits.append(f"copy refreshed {row['fresh_hours']} h ago")
    if row.get("clean"):
        bits.append(row["clean"])                   # v0.181.378: the last clean-up of the slot
    # v0.181.349 (D49 W4): a Windows slot's Studio and scripts (the board and the Lead see them)
    if row.get("studio_version"):
        bits.append(f"Studio {row['studio_version']}")
    if row.get("scripts"):
        bits.append(f"scripts v{row['scripts']}"
                    + (f" ({row['scripts_behind']})" if row.get("scripts_behind") else ""))
    elif row.get("scripts_behind"):
        bits.append(row["scripts_behind"])          # no release mark on the slot
    uw = upgrade_words(row.get("upgrade"))          # v0.181.355 (slot upgrade)
    if uw:
        bits.append(uw)
    if row.get("relay_tools"):
        bits.append(row["relay_tools"])             # v0.181.352 (D64)
    if row.get("status_stale"):
        bits.append(row["status_stale"])
    # v0.181.349: a spec check below the recommended (yellow) or the minimum (red), by row
    sp = row.get("specs") or {}
    if sp.get("level") in ("red", "yellow"):
        low = [str(r.get("label") or "?") for r in sp.get("rows") or []
               if isinstance(r, dict) and r.get("level") == sp["level"]]
        bits.append(f"specs {sp['level']}" + (": " + ", ".join(low) if low else ""))
    return ", ".join(bits)


# ---------------------------------------------------------------------------- commands

def checkouts(slot: dict) -> list:
    """The git checkouts inside a slot: Studio's, then the Blender ones (~/work/blender*)."""
    out = [str(slot.get("repo") or "")]
    rc, text = _run(SL.exec_argv(slot, ["sh", "-c", "ls -d ~/work/blender* 2>/dev/null"]))
    if rc == 0:
        out += [l.strip() for l in text.splitlines() if l.strip().startswith("/")]
    return [c for c in out if c]


def dirty(slot: dict, checkout: str) -> list:
    """Modified and untracked (not ignored) files of a checkout in the slot."""
    q = shlex.quote(checkout)
    rc, text = _run(SL.exec_argv(slot, ["sh", "-c",
                                        f"git -C {q} ls-files -m -o --exclude-standard"]),
                    timeout=300)
    if rc != 0:
        raise RuntimeError(f"{checkout}: {text.strip()[-200:]}")
    return sorted({l for l in text.splitlines() if l.strip()})


def save_dirty(slot: dict, checkout: str, dest_dir: str) -> dict:
    """Copy a checkout's modified and untracked files to `dest_dir` on this machine: a tar
    and a list. {"files", "tar", "list"}; nothing is changed on the slot."""
    files = dirty(slot, checkout)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", checkout.strip("/")) or "checkout"
    os.makedirs(dest_dir, exist_ok=True)
    lst = os.path.join(dest_dir, name + ".txt")
    with open(lst, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(files) + ("\n" if files else ""))
    out = {"files": len(files), "list": lst, "tar": ""}
    if not files:
        return out
    q = shlex.quote(checkout)
    tar = os.path.join(dest_dir, name + ".tar")
    with open(tar, "wb") as f:
        rc, err = _run(SL.exec_argv(slot, ["sh", "-c",
                       f"cd {q} && git ls-files -m -o --exclude-standard -z | "
                       f"tar --null --ignore-failed-read -T - -cf -"]), timeout=3600, stdout=f)
    if rc != 0:
        raise RuntimeError(f"{checkout}: copying its files failed: {err.strip()[-200:]}")
    out["tar"] = tar
    return out


def sparse(slot: dict, checkout: str) -> str:
    """Set a Blender checkout to a sparse checkout without docs/evidence. The caller saves
    its dirty files first. Returns what git said."""
    q = shlex.quote(checkout)
    rc, text = _run(SL.exec_argv(slot, ["sh", "-c",
                    f"git -C {q} sparse-checkout set --no-cone '/*' '!/docs/evidence/' && "
                    f"du -sh {q} | cut -f1"]), timeout=1800)
    if rc != 0:
        raise RuntimeError(f"{checkout}: {text.strip()[-300:]}")
    return text.strip()[-80:]


def repack(slot: dict) -> str:
    """`git gc` on the slot's bare game copy (remote slots). Returns its size after."""
    path = bare_path(slot)
    if not _remote(slot) or not path:
        raise RuntimeError("a local slot has no bare copy")
    q = shlex.quote(path)
    rc, text = _run(SL.word_argv(slot, "repack") if SL.limited(slot) else SL.host_argv(slot, ["sh", "-c",
                    f"git -C {q} gc --prune=now -q && du -sh {q} | cut -f1"]), timeout=4 * 3600)
    if rc != 0:
        raise RuntimeError(f"{path}: {text.strip()[-300:]}")
    return text.strip()[-40:]
