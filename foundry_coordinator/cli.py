"""Command line for the coordinator.

  python -m foundry_coordinator [--state DIR] [--profiles PATH ...] <command>

State lives in --state (default: $FOUNDRY_COORD_STATE or ~/.foundry-coordinator).
Profiles: --profiles (files or folders of <project>/project.toml), or
$FOUNDRY_COORD_PROFILES (os.pathsep-separated).

Commands
  doctor [PROJECT]                         read-only checks: profile, task source, Kilo,
                                           Foundry personas, git; changes nothing
  queue show [PROJECT]
  queue approve PROJECT TASK [--deps A,B] --by NAME [--note TEXT]
  queue set-deps PROJECT TASK --deps A,B --by NAME   (a QUEUED sprint; a removed dep stays removed)
  status [--json]
  tick                                     one engine step for every task
  run [--poll S] [--max-ticks N] [--until-settled] [--control] [--telemetry]
                                           --control: apply control-center actions (pause,
                                           answer, approve, instructions...) from Foundry
                                           inside this engine loop, and heartbeat to Foundry
                                           --telemetry: also run the read-only bridge below
  bridge [--poll S] [--replay N] [--once] [--no-events]
                                           read-only telemetry bridge for the control center:
                                           Kilo + this store -> Foundry. Safe to run next to a
                                           live `run`; changes nothing, makes no model calls
  pause PROJECT TASK --reason TEXT [--owner KIND:REF] [--minutes N]
                                           stop a task (its session is aborted); with an
                                           owner / minutes it is a hold the self-repair
                                           sweep resumes when the owner is gone or it expires
  resume PROJECT TASK
  cancel PROJECT TASK --reason TEXT
  pause-project PROJECT [--note]  /  resume-project PROJECT
  studio-reserve PROJECT [--minutes N] [--reason]  /  studio-release PROJECT
  orders list [PROJECT]                    standing orders: an order that runs as a rule
  orders add PROJECT keep_going --task T   until its end, then reports (orders.py)
  orders add PROJECT pause_all (--minutes N | --until-reset BACKEND)
  orders add PROJECT claude_agents --n N [--minutes N]
  orders add PROJECT standing_budget --sprints A,B [--grant-minutes N|auto]
             [--progress plan_step,studio_gate_pass] [--per-day N] [--total N]
             [--until-complete | --minutes N]  (needs [automation] standing_budget_orders)
                [--by NAME] [--note TEXT] [--gap-minutes N] [--per-day N]
  orders cancel ORDER_ID [--by NAME] [--why TEXT]
  log [--lines N]                          the watch log: what the coordinator did by
                                           itself and why, and the orders it was given
  grade-work PROJECT [--write]             what became of each session of the finished
                                           sprints: a counted report (reads only); --write
                                           keeps the grades (session_grades.py)
  work-cards PROJECT [--write] [--pairs N] the worked examples made from finished sprints: counts
                                           (reads only); --write keeps the cards; --pairs shows
                                           what the newest sprints would have got (work_cards.py)
  unblock PROJECT TASK --resolution TEXT [--reset-attempts]
  extend-time PROJECT TASK --minutes N [--by NAME] [--note TEXT]
                                           more active minutes for this sprint only, live
                                           (the project's max_task_minutes stays); a sprint
                                           stopped on its minutes goes on
  approve PROJECT TASK --kind KIND --by NAME [--note]     a human approval
  reject PROJECT TASK --by NAME --finding TEXT [...]      send back with findings
  answer PROJECT TASK TEXT...              answer the coding session's question
  status [--board] [--json]                the tasks and locks; --board: every seat with
                                           its sprint or why it is idle, what is stopped and
                                           what it holds up, open decisions, done since the
                                           last check, standing orders, the machine
  history PROJECT TASK  /  events [PROJECT]  /  reviews PROJECT TASK
  playbook init|status|reindex|search|add    the cross-project playbook (A1): its own
                                           repo, --playbook or $FOUNDRY_PLAYBOOK

Writing commands (unblock, approve, reject, answer, resume, pause, cancel, decision,
queue approve, pause/resume-project, tracks and frontier changes) refuse to run when
the running coordinator (its heartbeat in the state dir) is another version than this
CLI: run them from the deploy checkout, or pass --force.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time

import foundry_platform as _plat
from foundry_platform import keys as KEYS

from . import session_grades
from . import work_cards
from . import session_search
from . import states as S
from .adapters import build_project
from .engine import Coordinator
from .profile import ProfileError
from .store import OwnerLost, Store


# Single-model aliases from Foundry's animaluprising-kilo profile v1 (same list
# as foundry_router/kilo_roles.py; the coordinator stays independent of Foundry).
_LEGACY_ALIASES = ("Foundry-Kilo-Haiku", "Foundry-Kilo-Sonnet", "Foundry-Kilo-Opus",
                   "Foundry-Kilo-Luna", "Foundry-Kilo-Sol", "Foundry-Kilo-Astra")


class _StopRequested(BaseException):
    """Raised from the after-tick hook so `Coordinator.run` (which only catches
    Exception in hooks) unwinds cleanly at a tick boundary."""


class _ProcessFiles:
    """Process files the upgrade supervisor (supervisor.py) reads: a pid file
    (supervisor.write_pid_file when available: pid + creation time + exe), a
    heartbeat after every tick ({pid, ts, ok, lead_ready, version}; ok is
    False when the tick logged errors) and a stop-request file it creates to
    ask for a graceful exit. A stop is honored only between ticks, so no tick
    is cut short, and only when it is a real supervisor request: JSON naming
    a known upgrade id, or naming this process / an upgrade id while a
    supervisor is configured ([lead_manager] supervisor = "supervisor").
    Garbage and stale (> STALE_S) stop files are removed and ignored."""

    STALE_S = 600

    def __init__(self, state_dir: str, coordinator, owner: str = ""):
        from . import supervisor as SV
        self.owner = owner                   # this process's id in the store's owner record
        self.SV = SV
        self.c = coordinator
        self.pid_path = os.path.join(state_dir, SV.PID_FILE)
        self.hb_path = os.path.join(state_dir, SV.HEARTBEAT_FILE)
        self.stop_path = os.path.join(state_dir, SV.STOP_FILE)
        self.ignored: list[str] = []
        self._last_ts = time.time()
        os.makedirs(state_dir, exist_ok=True)
        self._drop_stale()
        wp = getattr(SV, "write_pid_file", None)
        if callable(wp):
            try:
                wp(self.pid_path)
            except Exception:                                    # noqa: BLE001
                self._write(self.pid_path, str(os.getpid()))
        else:
            self._write(self.pid_path, str(os.getpid()))
        # a first heartbeat before the first tick: a coordinator whose first tick
        # is a long verify must not look dead (an older pid's stale heartbeat would
        # be all the client sees, and it would start a second coordinator)
        self._last_beat: dict = {}
        self._hb_lock = threading.Lock()
        self.state_dir = state_dir
        # crashguard: the step the last process died in, before anything overwrites it
        from . import crashguard
        self.crash = crashguard.on_start(coordinator, state_dir)
        self._beat({"ok": True, "errors": [], "lead_ready": None, "lead_detail": "",
                    "starting": True})
        self._stop_keepalive = threading.Event()
        self._keepalive = threading.Thread(target=self._keepalive_loop, daemon=True,
                                           name="coordinator-keepalive")
        self._keepalive.start()

    KEEPALIVE_S = 15

    def _beat(self, fields: dict) -> None:
        from . import __version__
        try:
            from foundry_router import __version__ as release
        except Exception:                                        # noqa: BLE001
            release = ""
        # root: the running coordinator's code folder (the deploy checkout), so a CLI from
        # another checkout can say where to run from (version_guard; any OS)
        doc = {"pid": os.getpid(), "ts": time.time(), "release": release,
               "version": __version__,
               "root": os.path.dirname(os.path.dirname(os.path.abspath(__file__))), **fields}
        with self._hb_lock:
            self._last_beat = dict(fields)
            try:
                self._write(self.hb_path, json.dumps(doc))
            except OSError:
                pass                     # a reader holds the file (Windows): the next beat

    def _keepalive_loop(self) -> None:
        """Refresh the heartbeat while the engine is inside a declared long step
        (keepalive.busy); silent otherwise, so a hung tick still goes stale."""
        from . import keepalive
        from . import crashguard
        while not self._stop_keepalive.wait(self.KEEPALIVE_S):
            cover = keepalive.current()
            crashguard.write(self.state_dir, cover)      # what is running, for the next start
            self.keepalive_once(cover)

    def keepalive_once(self, step) -> bool:
        """One keep-alive beat for `step` ({label, elapsed_s} or None)."""
        if step is None:
            return False
        with self._hb_lock:
            fields = dict(self._last_beat)
        fields.pop("starting", None)
        fields["busy"] = step["label"]
        fields["busy_s"] = step["elapsed_s"]
        self._beat(fields)
        if self.owner:
            # v0.181.372: the owner record too. It was written once per tick only, so during a
            # long step a second coordinator could take the store
            try:
                self.c.store.heartbeat(self.owner, wait_s=1)
            except Exception:                                    # noqa: BLE001
                pass
        return True

    def _write(self, path: str, text: str) -> None:
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        rr = getattr(self.SV, "replace_retry", None)   # v0.181.335: a reader holds the file
        if callable(rr):
            rr(tmp, path, wait_s=0.5)
        else:
            os.replace(tmp, path)

    def _request_live(self, req: dict) -> bool:
        """A JSON stop request {upgrade_id, supervisor_pid, pid, ts}: its
        supervisor is alive and it names this process (when it names one)."""
        spid = req.get("supervisor_pid")
        if spid not in (None, ""):
            alive = getattr(self.SV, "pid_alive", None)
            try:
                if callable(alive) and not alive(int(spid)):
                    return False
            except (TypeError, ValueError):
                return False
        pid = req.get("pid")
        if pid not in (None, "") and str(pid) != str(os.getpid()):
            return False
        return True

    def _drop_stale(self) -> None:
        try:
            if not os.path.exists(self.stop_path):
                return
            if os.path.getmtime(self.stop_path) < time.time() - self.STALE_S:
                os.remove(self.stop_path)
                self.ignored.append("stale")
                return
            raw = _plat.read_shared(self.stop_path, limit=4096)   # v0.181.356: shared read
            try:
                req = json.loads(raw)
            except ValueError:
                return
            if isinstance(req, dict) and not self._request_live(req):
                os.remove(self.stop_path)
                self.ignored.append("dead supervisor")
        except OSError:
            pass

    def _supervisor_configured(self) -> bool:
        lead = getattr(self.c, "lead", None)
        if lead is None:
            return False
        for P in (getattr(self.c, "projects", None) or {}).values():
            try:
                if lead.enabled(P) and lead.settings(P).get("supervisor") == "supervisor":
                    return True
            except Exception:                                    # noqa: BLE001
                continue
        return False

    def _known_upgrade(self, uid: str) -> bool:
        store = getattr(self.c, "store", None)
        if not uid or store is None:
            return False
        try:
            return bool(self.SV.get_request(store, uid))
        except Exception:                                        # noqa: BLE001
            return False

    def _stop_requested(self) -> bool:
        """Read (and consume) the stop file: True only for a valid request."""
        self._drop_stale()
        if not os.path.exists(self.stop_path):
            return False
        try:
            raw = _plat.read_shared(self.stop_path, limit=4096).strip()   # v0.181.356
        except OSError:
            return False
        req = None
        try:
            req = json.loads(raw)
        except ValueError:
            req = None
        configured = self._supervisor_configured()
        ok = False
        if isinstance(req, dict) and not self._request_live(req):
            req = "dead"                 # its supervisor is gone or it targets another pid
        if isinstance(req, dict):
            uid = str(req.get("upgrade_id") or "")
            pid = req.get("pid", req.get("coordinator_pid"))
            if uid and self._known_upgrade(uid):
                ok = True
            elif configured and (uid or str(pid) == str(os.getpid())
                                 or req.get("supervisor_pid")):
                ok = True
        elif configured and raw == str(os.getpid()):
            ok = True                    # an older supervisor writes the bare target pid
        try:
            os.remove(self.stop_path)
        except OSError:
            pass
        if not ok:
            self.ignored.append(raw[:80] or "(empty)")
        return ok

    def _tick_errors(self) -> int:
        """Error events the engine logged since the last heartbeat."""
        store = getattr(self.c, "store", None)
        if store is None:
            return 0
        try:
            r = store.q("SELECT COUNT(*) AS n FROM events WHERE kind='error' AND ts>?",
                        (self._last_ts,))
            return int(r[0]["n"] or 0)
        except Exception:                                        # noqa: BLE001
            return 0

    def tick(self) -> None:
        lead_ready, detail = None, ""
        ok, problems = True, []
        lead = getattr(self.c, "lead", None)
        if lead is not None:
            try:
                on = [P for P in self.c.projects.values() if lead.enabled(P)]
                if on:
                    res = [r for P in on for r in lead.readiness(P)]
                    bad = [r for r in res if r.get("blocking") and r.get("ok") is False]
                    lead_ready = not bad
                    detail = "; ".join(f"{r.get('name')}: {r.get('detail')}" for r in bad)[:500]
            except Exception as e:                            # noqa: BLE001
                lead_ready, detail = None, f"readiness error: {type(e).__name__}"
        errs = self._tick_errors()
        if errs:
            ok = False
            problems.append(f"{errs} engine error event(s) since the last heartbeat")
        self._last_ts = time.time()
        checks, reviews = [], 0
        bg = getattr(self.c, "bg_checks", None)
        if bg is not None:
            try:
                checks = [f"{j['label']} {j['seconds']} s" for j in bg.running() + bg.left()]
            except Exception:                                     # noqa: BLE001
                checks = []
        try:
            reviews = sum(1 for e in (getattr(self.c, "_early_reviews", None) or {}).values()
                          if not e[0].done())
        except Exception:                                         # noqa: BLE001
            reviews = 0
        # E (2026-10-28): `checks` empty and `checks_running` false = no background check
        # (verify / closeout / merge gate) runs: a safe point to restart the coordinator
        # without losing a check run. `reviews_running`: review calls in flight (a restart
        # repeats such a call). docs/CLIENT_MANAGER.md
        self._beat({"ok": ok, "errors": problems, "lead_ready": lead_ready,
                    "lead_detail": detail, "checks": checks[:6],
                    "checks_running": bool(checks), "reviews_running": reviews})
        if self._stop_requested():
            raise _StopRequested()

    def close(self) -> None:
        self._stop_keepalive.set()
        for p in (self.pid_path,):
            try:
                if not os.path.exists(p):
                    continue
                with open(p, encoding="utf-8") as f:
                    raw = f.read().strip()
                mine = raw == str(os.getpid())
                rp = getattr(self.SV, "read_pid_file", None)
                if not mine and callable(rp):
                    try:
                        v = rp(p)
                        v = v.get("pid") if isinstance(v, dict) else \
                            getattr(v, "pid", v[0] if isinstance(v, (tuple, list)) else v)
                        mine = int(v or 0) == os.getpid()
                    except Exception:                            # noqa: BLE001
                        mine = False
                if not mine:
                    try:
                        mine = int(json.loads(raw).get("pid")) == os.getpid()
                    except (ValueError, TypeError, AttributeError):
                        mine = False
                if mine:
                    os.remove(p)
            except OSError:
                pass


def _state_dir(a) -> str:
    return os.path.abspath(os.path.expanduser(
        a.state or os.environ.get("FOUNDRY_COORD_STATE") or "~/.foundry-coordinator"))


# (command, subcommand or None) pairs that change coordinator state
_WRITING = {("unblock", None), ("extend-time", None), ("approve", None), ("reject", None), ("answer", None),
            ("resume", None), ("pause", None), ("cancel", None), ("decision", None),
            ("pause-project", None), ("resume-project", None), ("queue", "approve"),
            ("queue", "set-deps"),
            ("studio-reserve", None), ("studio-release", None),
            ("remove-project", None),          # v0.181.432
            ("tracks", "start"), ("tracks", "stop"), ("tracks", "merge"),
            ("tracks", "plan"), ("tracks", "unplan"),
            ("tracks", "set-max-agents"), ("frontier", "request"), ("frontier", "return"),
            ("prep", "add"), ("prep", "remove"), ("prep", "move"), ("prep", "run-now"),
            ("orders", "add"), ("orders", "cancel"),
            ("kit", "upgrade"),                # v0.181.334: --queue adds a Repo change
            ("tick", None), ("tracks", "set-slot"), ("tracks", "set-needs"),
            ("tracks", "bring-home"), ("tracks", "propose"),
            ("config-pull", None), ("studio-calls", "run"), ("grade-work", None), ("work-cards", None),
            ("memory", "init"), ("memory", "import-state"), ("memory", "add"),
            ("memory", "reindex"), ("playbook", "init"), ("playbook", "add"),
            ("playbook", "reindex"),
            *(("slot-keep", k) for k in ("push", "save-dirty", "sparse", "repack", "foundry",
                                         "image", "lane-keys", "upgrade", "clean"))}
# (a new command is entered here, or in the list of reading ones in the tests)


def _slot_keep_cmd(c, a) -> int:
    """slot-keep PROJECT status | push | save-dirty | sparse | repack | foundry | image
    | lane-keys | upgrade | clean [--slot ID] [--yes] [--version X.Y.Z]: the slot upkeep of slotkeep.py by hand. `sparse`,
    `repack` and `image` change files on the slot and need --yes; `sparse` saves each
    checkout's dirty files to the workstation first. `foundry` and `image` (v0.181.300) run only
    on an idle slot: the deployed Foundry now, or the slot image of a release
    (`ssh <slot> foundry-slot update`, which switches the container only while idle).
    `upgrade` (v0.181.355): a remote Windows slot's `foundry-slot upgrade` now, whatever
    slot_auto_upgrade says (the idle checks still apply); prints the slot's answer.
    `clean` (v0.181.378): the clean-up of slot_clean.py on one idle slot now; needs --slot and --yes."""
    from . import slotkeep as K
    from . import slots as SL
    P = c.projects.get(a.project)
    if P is None:
        print(f"unknown project {a.project}")
        return 2
    configured = SL.configured(P.profile)
    ids = [a.slot] if getattr(a, "slot", "") else sorted(configured)
    missing = [s for s in ids if s not in configured]
    if missing or not ids:
        print(f"no enabled slot {', '.join(missing) or '(none configured)'}")
        return 2
    if a.kcmd in ("sparse", "repack", "image") and not getattr(a, "yes", False):
        print(f"{a.kcmd} changes files on {', '.join(ids)}; add --yes to run it"
              + (" (it builds the slot image and switches the container when the slot is idle: "
                 "Studio restarts)" if a.kcmd == "image" else ""))
        return 2
    if a.kcmd == "clean" and not (getattr(a, "slot", "") and getattr(a, "yes", False)):
        print("clean saves a slot's own files and commits here, then removes finished branches, old evidence, scratch "
              "files and old history on it: name the slot with --slot and add --yes")
        return 2
    rc = 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for sid in ids:
        slot = {**configured[sid], "id": sid}
        try:
            if a.kcmd == "status":
                row = {}
                d, f = K.read_disk(slot), K.read_foundry(slot)
                if d.get("pct") is not None:
                    row.update(disk_pct=d["pct"], free_gb=d.get("free_gb"))
                if f.get("version") or f.get("head"):
                    row["foundry"] = f.get("version") or f.get("head")
                for k in ("image", "image_pending"):
                    if k in f:
                        row[k] = f[k]
                if slot.get("os") == "windows" and K._remote(slot):
                    row.update(K.lanes_view(slot))      # v0.181.351: its lanes account's check
                unsynced = SL.sync_refusal(slot, P.profile)     # v0.181.354 (D64)
                if unsynced:
                    row["sync_refused"] = unsynced
                print(f"{sid}: {K.words(row) or 'no reading'}"
                      + (f" ({d.get('free_gb')} GB free)" if d.get("pct") is not None else "")
                      + "".join(f"; {k} not read: {v['error']}" for k, v in
                                (("disk", d), ("Foundry", f)) if v.get("error")))
            elif a.kcmd == "push":
                got = K.keep_fresh(slot, P.profile.workspace, P.profile.branch, K.history_from(c, P))
                print(f"{sid}: " + (f"{P.profile.branch} {got['head'][:12]} pushed in "
                                    f"{got['seconds']} s" if got["ok"] and got["head"] else
                                    got["detail"] or "nothing to push"))
                rc = rc or (0 if got["ok"] else 1)
            elif a.kcmd in ("save-dirty", "sparse"):
                dest = os.path.join(c.state_dir, "slot-saves", sid, stamp)
                cos = K.checkouts(slot)
                if a.kcmd == "sparse":
                    cos = [co for co in cos if os.path.basename(co).startswith("blender")]
                    if not cos:
                        print(f"{sid}: no Blender checkout")
                for co in cos:
                    got = K.save_dirty(slot, co, dest)
                    print(f"{sid}: {co}: {got['files']} file(s) saved"
                          + (f" to {got['tar']}" if got["tar"] else "")
                          + f"; list {got['list']}")
                    if a.kcmd == "sparse":
                        print(f"{sid}: {co}: sparse without docs/evidence, now {K.sparse(slot, co)}")
            elif a.kcmd == "clean":
                from . import slot_clean
                rc = rc or slot_clean.by_hand(c, P, sid, slot)
            elif a.kcmd == "repack":
                print(f"{sid}: bare copy repacked, now {K.repack(slot)}")
            elif a.kcmd == "lane-keys":
                # v0.181.354 (D62): what the upkeep does hourly, now: the lanes' model keys
                # written again on an idle remote Windows slot (foundry-slot lane-keys, as its
                # admin); account-setup's warnings in the reseed record follow its answer
                if slot.get("os") != "windows" or not K._remote(slot):
                    print(f"{sid}: lane-keys: only a remote Windows slot has them")
                    rc = rc or 2
                    continue
                why = SL.lanes_refusal(slot)
                if why or slot.get("lanes") is not True:
                    print(f"{sid}: lane-keys: not run: " + (why or "its lanes are off (Lanes: on "
                                                            "on Access → Machines first)"))
                    rc = rc or 2
                    continue
                if not K.idle(c, P, sid):
                    print(f"{sid}: busy (a track or a lock holds it): lane-keys not run; try "
                          "again when it is idle")
                    rc = rc or 1
                    continue
                res = K.run_lane_keys(slot)
                K._lane_keys_collect(c, P, sid, res)
                print(f"{sid}: " + ("lane keys written again" if res["done"] else
                                    f"lane-keys failed (rc {res['rc']}: {res['tail'] or '?'})")
                      + "".join(f"\n{sid}: warning: {w}" for w in res["warnings"]))
                rc = rc or (0 if res["done"] else 1)
            elif a.kcmd == "upgrade":
                # v0.181.355 (slot upgrade): what the upkeep does with slot_auto_upgrade on,
                # now: the slot's installer -Repair started as a task on it (foundry-slot
                # upgrade, as its admin); its status shows the result
                why = K.upgrade_refusal(c, P, sid, slot, manual=True)
                if why:
                    print(f"{sid}: upgrade: not run: {why}")
                    rc = rc or (2 if slot.get("os") != "windows" or not K._remote(slot) else 1)
                    continue
                res = K.run_upgrade(slot)
                clock = getattr(c, "clock", None)
                K._upgrade_collect(c, P, sid, res, float(clock() if callable(clock)
                                                         else time.time()),
                                   K.WINDOWS_SCRIPTS_RELEASE, manual=True)
                print(f"{sid}: {res.get('line') or 'no answer'}"
                      + ("" if res["state"] in ("started", "running") else
                         f" (rc {res['rc']})"))
                if res["state"] == "started":
                    print(f"{sid}: the slot runs install\\slot.ps1 -Repair as a task now; the "
                          "upkeep reads its result (the board and Fleet show it; its log: "
                          f"{K.UPGRADE_LOG})")
                rc = rc or (0 if res["state"] in ("started", "running") else
                            3 if res["state"] == "busy" else 1)
            elif a.kcmd in ("image", "foundry"):
                # v0.181.300: only while the coordinator itself holds nothing on the slot; the
                # slot host checks again (gate marker, lease, processes) before it changes a thing
                # v0.181.343 (D49 W1): a Windows slot's Foundry checkout is pushed the same way
                if slot.get("os") == "windows" and a.kcmd == "image":
                    # v0.181.349 (D49 W4): no remote winget over ssh; the owner reruns the installer
                    print(f"{sid}: image: a Windows slot has no image: its tools' pins move when "
                          "install\\slot.ps1 runs again on it (as its administrator)")
                    rc = rc or 2
                    continue
                if not K._remote(slot):
                    print(f"{sid}: {a.kcmd}: only a remote Linux slot (setup-host.sh) has one")
                    rc = rc or 2
                    continue
                if a.kcmd != "foundry" and SL.limited(slot):
                    print(f"{sid}: a new image is an admin's to start (Fleet, or their workstation)")
                    rc = rc or 2
                    continue
                if not K.idle(c, P, sid):
                    print(f"{sid}: busy (a track or a lock holds it): {a.kcmd} not run; "
                          "try again when it is idle")
                    rc = rc or 1
                    continue
                if a.kcmd == "foundry":
                    ok, detail = SL.push_foundry(slot, guard=True)
                    print(f"{sid}: " + (detail if ok else f"not updated: {detail}"))
                    rc = rc or (0 if ok else 1)
                else:
                    import subprocess
                    from . import __version__ as mine
                    ver = (getattr(a, "version", "") or mine).lstrip("vV")
                    r = subprocess.run(SL.host_argv(slot, ["foundry-slot", "update", "--version", ver]
                                                    + (["--root", SL.host_root(slot)]
                                                       if SL.host_root(slot) else [])),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, timeout=4 * 3600,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    out = (r.stdout or b"").decode("utf-8", "replace").strip()
                    print(f"{sid}: " + (out[-1500:] or f"foundry-slot rc={r.returncode}"))
                    if r.returncode == 127 or "not found" in out[-300:]:
                        print(f"{sid}: this slot has no foundry-slot yet: run setup-host.sh "
                              "--repair once on it (as root)")
                    rc = rc or (0 if r.returncode in (0, 3) else 1)
        except Exception as e:                                    # noqa: BLE001
            print(f"{sid}: {a.kcmd} failed: {type(e).__name__}: {e}")
            rc = 1
    return rc


def _orders_cmd(c, a) -> int:
    from . import orders as O
    try:
        if a.ocmd == "list":
            pids = [a.project] if a.project else sorted(c.projects)
            views = {pid: O.view(c, c.projects[pid]) for pid in pids if pid in c.projects}
            if a.json:
                print(json.dumps(views, sort_keys=True))
                return 0
            for pid, v in views.items():
                print(f"{pid}: {len(v['active'])} active")
                for o in v["active"] + v["ended"]:
                    tail = (f"  waiting: {o['waiting']}" if o["waiting"] else "") + \
                        (f"  -> {o['result']}" if o["result"] else "")
                    print(f"  {o['order_id']}  {o['status']:9}  {o['order']}  (by {o['by']}; "
                          f"{o['actions']} action(s)){tail}")
            return 0
        if a.ocmd == "add":
            if a.project not in c.projects:
                print(f"unknown project {a.project}")
                return 2
            until = {}
            if a.minutes is not None:
                until["minutes"] = a.minutes
            if a.until_reset:
                until["reset"] = a.until_reset
            if getattr(a, "until_complete", False):
                until["type"] = "complete"
            params = {k: v for k, v in (("n", a.n), ("gap_minutes", a.gap_minutes),
                                        ("per_day", a.per_day), ("sprints", a.sprints or None),
                                        ("minutes", a.grant_minutes), ("progress", a.progress
                                                                       or None),
                                        ("total", a.total)) if v is not None}
            o = O.add(c, c.projects[a.project], a.kind, task_id=a.task, until=until or None,
                      params=params, by=a.by, note=a.note)
            print(f"{o['order_id']}: {O.describe(o)}")
            return 0
        if a.ocmd == "cancel":
            o = O.cancel(c, a.order_id, by=a.by, why=a.why)
            print(f"{o['order_id']} {o['status']}: {o['result']}")
            return 0
    except O.OrderError as e:
        print(f"refused: {e}")
        return 2
    return 2


def _writes(a) -> bool:
    cmd = a.cmd
    sub = (getattr(a, "qcmd", None) or getattr(a, "tcmd", None) or getattr(a, "action", None)
           or getattr(a, "pqcmd", None) or getattr(a, "ocmd", None)
           or getattr(a, "kitcmd", None) or getattr(a, "mcmd", None)
           or getattr(a, "pcmd", None) or getattr(a, "sccmd", None) or getattr(a, "kcmd", None)
           or ("--apply" if getattr(a, "apply", False) else None))
    if cmd in ("grade-work", "work-cards"):  # without --write it opens the store read-only
        return bool(a.write)
    return (cmd, None) in _WRITING or (cmd, sub) in _WRITING


def running_version(state_dir: str) -> tuple[str, str]:
    """(version, why) of the coordinator running on this state dir, from its heartbeat
    ('' when none runs: no heartbeat, a dead pid, or a heartbeat older than 10 min)."""
    from . import supervisor as SV
    from .autoheal import pid_alive
    p = os.path.join(state_dir, SV.HEARTBEAT_FILE)
    try:
        with open(p, encoding="utf-8") as f:
            hb = json.load(f)
    except (OSError, ValueError):
        return "", "no heartbeat"
    if not isinstance(hb, dict) or not hb.get("version"):
        return "", "no version in the heartbeat"
    pid = hb.get("pid")
    fresh = time.time() - float(hb.get("ts") or 0) < _ProcessFiles.STALE_S
    if not fresh or (pid and not pid_alive(pid)):
        return "", "the heartbeat's coordinator is not running"
    return str(hb["version"]), ""


def running_root(state_dir: str) -> str:
    """The running coordinator's code folder, from its heartbeat ('' when unknown)."""
    from . import supervisor as SV
    try:
        with open(os.path.join(state_dir, SV.HEARTBEAT_FILE), encoding="utf-8") as f:
            hb = json.load(f)
    except (OSError, ValueError):
        return ""
    return str(hb.get("root") or "") if isinstance(hb, dict) else ""


def version_guard(a) -> str:
    """'' when the command may run, else why not: a writing command from a CLI whose
    version differs from the running coordinator's (2026-10-28: an unblock ran old dev
    code from the OneDrive folder and missed the fix the deploy had)."""
    if not _writes(a) or getattr(a, "force_version", False):
        return ""
    from . import __version__
    running, _ = running_version(_state_dir(a))
    if not running or running == __version__:
        return ""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    deploy = os.environ.get("FOUNDRY_DEPLOY_DIR") or running_root(_state_dir(a)) \
        or "the running coordinator's folder"
    return (f"this CLI is v{__version__} from {here}, the running coordinator is v{running}: "
            f"run it from {deploy} (or pass --force)")


def _add_force(ap) -> None:
    """--force (dest force_version) on every writing (sub)command: it skips the
    version guard."""
    def subs(p):
        for act in p._actions:                                   # noqa: SLF001
            if isinstance(act, argparse._SubParsersAction):      # noqa: SLF001
                return act.choices
        return {}
    for cmd, p in subs(ap).items():
        kids = subs(p)
        if (cmd, None) in _WRITING:
            targets = list(kids.values()) or [p]
        elif kids:
            targets = [sp for name, sp in kids.items() if (cmd, name) in _WRITING]
        else:                        # a positional action (frontier request|return|status)
            targets = [p] if any(w[0] == cmd for w in _WRITING) else []
        for t in targets:
            if not any("--force" in a.option_strings for a in t._actions):  # noqa: SLF001
                t.add_argument("--force", dest="force_version", action="store_true",
                               help="run even when the running coordinator is another version")


def _profile_paths(a) -> list[str]:
    if a.profiles:
        return a.profiles
    env = os.environ.get("FOUNDRY_COORD_PROFILES") or ""
    return [p for p in env.split(os.pathsep) if p]


def load_profiles(paths: list[str], state_dir: str, log=lambda m: None,
                  refused: "list | None" = None, fell_back: "list | None" = None) -> list:
    """find_profiles plus the W2.4 startup overlay: each TOML is loaded with the
    last applied router revision (its restart-scoped keys included) on top,
    from <state_dir>/config/<project>.json, BEFORE any object is built.

    v0.181.372 (12/C2): each project loads on its own. A project file that does not load, or
    that repeats an id or shares a workspace with an earlier one, is left out with a notice
    (and named in `refused`), and the others start. An overlay that no longer validates falls
    back to the local file, reported. Before, any of these stopped every project."""
    import tomllib
    from .config_pull import startup_overlay
    from .profile import from_raw, isolated, load
    refused = refused if refused is not None else []
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += [os.path.join(p, n, "project.toml") for n in sorted(os.listdir(p))
                      if os.path.isfile(os.path.join(p, n, "project.toml"))]
        else:
            files.append(p)

    def _why(path: str, e: Exception) -> str:
        return str(e) if isinstance(e, (ProfileError, ValueError)) else \
            f"{path}: {type(e).__name__}: {e}"

    def notice(m: str) -> None:
        refused.append(m)
        log(f"project not started: {m}")

    out = []
    for path in files:
        try:
            with open(path, "rb") as f:
                raw = tomllib.loads(f.read().decode("utf-8"))
        except Exception:                                         # noqa: BLE001
            raw = None                                           # profile.load reports it
        merged = cache = None
        unread = ""
        try:
            if raw is not None:
                merged, cache = startup_overlay(state_dir, raw)
        except Exception as e:                                    # noqa: BLE001 (one project's)
            unread = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
        try:
            local = load(path) if cache is None else None
        except Exception as e:                                    # noqa: BLE001 (one project's)
            notice(_why(path, e))
            continue
        if local is not None:
            if unread:
                m = f"{unread}; started with the local project file"
                log(f"{local.id}: {m}")
                if fell_back is not None:
                    fell_back.append((local.id, m))
            out.append(local)
            continue
        try:
            prof = from_raw(merged, path)
        except Exception as e:                                    # noqa: BLE001 (one project's)
            try:
                prof = load(path)
            except Exception as e2:                               # noqa: BLE001 (one project's)
                notice(_why(path, e2))
                continue
            m = (f"the stored router settings (revision {cache.get('rev')}) no longer load "
                 f"({_why(path, e)}); started with the local project file")
            log(f"{prof.id}: {m}")
            if fell_back is not None:
                fell_back.append((prof.id, m))
            out.append(prof)
            continue
        log(f"{prof.id}: startup overlay applied (router revision "
            f"{cache.get('rev')}, restart-scoped keys included)")
        out.append(prof)
    return isolated(out, notice)


def build(a, clients=None, foundry=None) -> Coordinator:
    sd = _state_dir(a)
    refused: list = []
    fell_back: list = []
    profiles = load_profiles(_profile_paths(a), sd,
                             log=lambda m: print(time.strftime("%H:%M:%S"), m, flush=True),
                             refused=refused, fell_back=fell_back)
    # v0.181.351: the Windows slots' lanes checks the upkeep keeps in the store (slots.py reads
    # them for every refusal, here and in a CLI command such as `tracks create --slot`)
    from . import slots as _SL
    store = Store(os.path.join(sd, "coordinator.sqlite")) if profiles else None
    if store is not None:
        _SL.bind_store(store)
    projects = []
    for p in profiles:
        try:
            projects.append(build_project(p, sd, client=(clients or {}).get(p.id),
                                          foundry=(foundry or {}).get(p.id)))
        except Exception as e:                                    # noqa: BLE001 (one project's)
            m = f"{p.id}: {type(e).__name__}: {e}"
            refused.append(m)
            print(time.strftime("%H:%M:%S"), f"project not started: {m}", flush=True)
    if refused and not projects:
        raise ProfileError("no project could start: " + "; ".join(refused))
    if store is None:
        store = Store(os.path.join(sd, "coordinator.sqlite"))
        _SL.bind_store(store)
    c = Coordinator(store, projects, sd, max_writers=int(a.max_writers) if a.max_writers else None,
                    log=lambda m: print(time.strftime("%H:%M:%S"), m, flush=True),
                    playbook_path=getattr(a, "playbook", None) or "")
    c.start_notes = (projects, refused, fell_back)
    return c


def _tell_start(c: Coordinator) -> None:
    """What did not start as it should, as alerts (`run` only: every other command loads the
    projects too). A project that is not loaded has no events of its own that the router takes,
    so the first loaded one carries a word about it. Not more: its users may not be the other
    project's, so the name and the reason stay in this machine's log and event list."""
    projects, refused, fell_back = getattr(c, "start_notes", None) or ([], [], [])
    for m in refused:
        c.store.event("", "", "warning", detail={"project_not_started": m[:600]})
    if refused and projects:
        n = len(refused)
        c._owner_notice(projects[0], "", "project_not_started",
                        hashlib.sha256("\n".join(refused).encode()).hexdigest(),
                        "another project did not start",
                        f"{n} other project{'s' if n > 1 else ''} of this coordinator did not "
                        "start; the others run. The coordinator's log on the workstation says "
                        "which and why (\"project not started\"). Correct the project file, then "
                        "restart the coordinator.")
    by = {P.id: P for P in projects}
    fell = dict(fell_back)
    for P in projects:                      # good again: the next failure is told again
        for kind, on in (("project_not_started", refused), ("settings_not_loaded", P.id in fell)):
            key = f"owner_notice:{P.id}::{kind}"
            if not on and c.store.meta(key):
                c.store.set_meta(key, "")
    for pid, m in fell_back:
        if pid in by:
            c._owner_notice(by[pid], "", "settings_not_loaded", m,
                            f"{pid}: its settings from the router were not used",
                            f"{pid}: {m[:600]}. Correct them on Automation -> Settings.")


def _fmt_task(t: dict) -> str:
    extra = t.get("blocker") or t.get("awaiting") or t.get("pause_reason") or t.get("next_action") or ""
    sha = (t.get("head_sha") or "")[:10]
    return (f"  {t['task_id']:<14} {t['state']:<17} attempt {t['attempt']}  "
            f"{('@' + sha) if sha else '':<12} {extra[:110]}")


def _bridge(c: Coordinator, a):
    """The read-only telemetry bridge for this store's projects. Foundry
    credentials: [telemetry] key_env in a profile (a telemetry-scoped key), else
    the profile's [foundry] key (orchestration scope is accepted for telemetry)."""
    from .adapters.foundry import FoundryClient
    from .telemetry import TelemetryBridge
    P0 = next((P for P in c.projects.values() if P.profile.foundry.get("url")), None)
    if P0 is None:
        print("error: the bridge needs a [foundry] url in a profile", file=sys.stderr)
        return None
    tel = (getattr(P0.profile, "raw", None) or {}).get("telemetry")
    key = ""
    if isinstance(tel, dict) and tel.get("key_env"):
        key = KEYS.get(tel["key_env"])
    key = key or P0.profile.secret(P0.profile.foundry, "key")
    f = FoundryClient(P0.profile.foundry["url"], key=key, timeout=30)
    return TelemetryBridge(list(c.projects.values()), c.store.path, f,
                           poll_s=float(getattr(a, "poll", 2) or 2),
                           replay_sessions=int(getattr(a, "replay", 40) or 40),
                           use_events=not getattr(a, "no_events", False), log=c.log)


# Foundry has reported validation as "pass" and, live, as "passed"; both (and
# the generic ok/valid) mean the persona validated. Anything else is shown as-is.
_VALIDATION_PASS = ("pass", "passed", "ok", "valid")
# Roles served by Foundry's media adapter (/media/*), not the chat catalog
# (/v1/models intentionally leaves media-only personas out).
_MEDIA_ROLES = ("image_generator",)
_MEDIA_NOT_CHECKED = ("media: not checked by doctor (media personas are served by the media "
                      "adapter, not the chat catalog)")


def _validation_status(val) -> str:
    return "PASS" if isinstance(val, str) and val.strip().lower() in _VALIDATION_PASS else "WARN"


def _media_row(P, persona: str, label: str, needed: bool, cache: dict) -> tuple:
    """Diagnose a media persona through Foundry's read-only media catalog
    (GET /media/models, what the media adapter's `check` reads). Never submits
    a job. Unreachable or unrecognised -> INFO/WARN, never FAIL: a healthy
    setup must not look broken because its media persona isn't a chat model."""
    if "media" not in cache:
        try:
            m, _ = P.foundry._req("GET", "/media/models", timeout=15)
            cache["media"] = (m if isinstance(m, dict) and "enabled" in m else None, "")
        except Exception as e:                                    # noqa: BLE001
            cache["media"] = (None, str(e)[:200])
    m, err = cache["media"]
    if m is None:
        return (("WARN" if needed else "INFO"), label,
                f"{persona}: {_MEDIA_NOT_CHECKED}" + (f"; /media/models: {err}" if err else ""))
    models = ", ".join(str(x.get("id")) for x in m.get("models") or [] if isinstance(x, dict))
    detail = (f"{persona} -> media adapter (backend {m.get('backend') or '?'}, "
              f"models {models or 'none'}; resolved per job, not via the chat catalog)")
    if not m.get("enabled"):
        return ("WARN", label, f"{persona}: Foundry media is disabled"
                + ("" if needed else "; only needed when used"))
    if m.get("backend_error"):
        return ("WARN", label, f"{persona}: media backend error: {str(m['backend_error'])[:200]}")
    return ("PASS", label, detail)


def doctor(c: Coordinator, project: str = "") -> int:
    bad = 0
    pb = getattr(c, "playbook", None)
    if pb is not None:
        if not pb.path:
            print("playbook: off (no --playbook / $FOUNDRY_PLAYBOOK)")
        else:
            print(f"playbook: {pb.path} "
                  + (f"({len(pb.files())} file(s))" if pb.configured()
                     else "(layout missing: run `playbook init`)"))
    for pid, P in sorted(c.projects.items()):
        if project and pid != project:
            continue
        print(f"== {pid} ({P.profile.name}) profile v{P.profile.version} {P.profile.hash}")
        rows = [("PASS", "profile", P.profile.path)]
        rows += [("PASS" if os.path.isdir(P.profile.workspace) else "FAIL", "workspace",
                  P.profile.workspace)]
        try:
            rows.append(("PASS", "git", f"HEAD {P.ws.head()[:12]} on {P.ws.branch()}, "
                                        f"{len(P.ws.status())} uncommitted path(s)"))
        except Exception as e:                                    # noqa: BLE001
            rows.append(("FAIL", "git", str(e)))
        rows += P.adapter.doctor()
        try:
            rows += P.client.preflight(P.profile.workspace)
        except Exception as e:                                    # noqa: BLE001
            rows.append(("FAIL", "client", str(e)))
        if P.foundry is None:
            rows.append(("WARN", "foundry", "no [foundry] url: no reviews, bindings or budgets"))
        else:
            try:
                models, _ = P.foundry._req("GET", "/v1/models", timeout=20)
                ids = {m.get("id"): m for m in models.get("data") or []}
                worker_ids = ids
                if callable(getattr(P.client, 'inference_models', None)):
                    try:
                        worker_ids = P.client.inference_models(P.profile.workspace)
                    except Exception as e:
                        worker_ids = {}
                        rows.append(('FAIL', 'worker inference', str(e)))
                needed = {"implementer"} | ({"reviewer"} if P.profile.review.get("required", True)
                                            else set())
                selections = [(role, persona, "") for role, persona in P.profile.roles.items()]
                for name, override in (P.profile.raw.get("role_overrides") or {}).items():
                    selections.extend((role, persona, name) for role, persona in override.items()
                                      if role != "tasks")
                media_cache: dict = {}
                for role, persona, override_name in sorted(selections):
                    label = f"persona {role}" + (f" [{override_name}]" if override_name else "")
                    if role in _MEDIA_ROLES:
                        rows.append(_media_row(P, persona, label, role in needed, media_cache))
                        continue
                    direct_review = role in ('reviewer', 'deep_reviewer')
                    m = (ids if direct_review else worker_ids).get(persona)
                    source = 'coordinator key' if direct_review else 'worker inference key'
                    if not m:
                        hint = ""
                        if direct_review and worker_ids is not ids and persona in worker_ids:
                            # it exists and is enabled (Kilo's key sees it): the
                            # coordinator client's allowlist is what's missing
                            legacy = sorted(x for x in ids if x in _LEGACY_ALIASES)
                            hint = (f"; Kilo's key can use it, so add {persona} to the coordinator "
                                    f"client's allowed personas (Foundry → Access → Clients & Keys)"
                                    + (f" — {', '.join(legacy)} {'is' if len(legacy) == 1 else 'are'} "
                                       f"allowed but legacy aliases don't authorize {persona}"
                                       if legacy else ""))
                        rows.append(("FAIL" if role in needed else "WARN", label,
                                     f"{persona} not offered to {source} (missing, disabled or not allowed)"
                                     + hint
                                     + ("" if role in needed else "; only needed when used")))
                    else:
                        fm = m.get("foundry") or {}
                        val = fm.get("validation") or "not validated"
                        val = val.get("status") if isinstance(val, dict) else val
                        rows.append((_validation_status(val), label,
                                     f"{persona} -> {fm.get('backend') or '?'} / "
                                     f"{fm.get('served_model') or '?'} "
                                     f"(routing {fm.get('routing') or '?'}, {val}; {source})"))
            except Exception as e:                                # noqa: BLE001
                rows.append(("FAIL", "foundry", str(e)))
        # [lead_manager]: the activation checks (persona, strict route chain,
        # client grant, Kilo limits/filter/agent); only when the lead is enabled
        lead = getattr(c, "lead", None)
        if lead is not None:
            try:
                if lead.enabled(P):
                    for r in lead.readiness(P, fresh=True):
                        ok = r.get("ok")
                        st = "PASS" if ok is True else ("FAIL" if r.get("blocking") else "WARN")
                        rows.append((st, f"lead {r.get('name')}", str(r.get("detail") or "")[:300]))
            except Exception as e:                                # noqa: BLE001
                rows.append(("FAIL", "lead readiness", f"{type(e).__name__}: {e}"[:300]))
        if P.foundry is not None:
            rows.extend(_fallback_rows(P))
        # W1.7: profile values that contradict the revamp decisions
        try:
            from . import profile_drift
            rows.extend(profile_drift.checks(P))
        except Exception as e:                                    # noqa: BLE001
            rows.append(("WARN", "profile drift", f"{type(e).__name__}: {e}"[:300]))
        for st, name, detail in rows:
            bad += st == "FAIL"
            print(f"  {st:<4} {name:<22} {detail}")
    return 1 if bad else 0


def _provider(model: str) -> str:
    m = (model or "").lower()
    return ("claude" if "claude" in m else "gpt" if m.startswith(("gpt", "o1", "o3", "o4"))
            or "gpt" in m else "local" if any(x in m for x in ("qwen", "llama", "gemma", "local"))
            else m.split("-")[0] or "?")


def _fallback_rows(P) -> list:
    """Every persona the coordinator can call, with its full route chain, WARN when the
    chain has a single frontier provider (2026-10-20: at Claude's 95% cutoff the Sonnet
    implementer, the vision reviewer and retry guidance had no GPT fallback and stalled)."""
    used: dict = {}
    for role, persona in P.profile.roles.items():
        used.setdefault(persona, set()).add(role)
    for _n, ov in (P.profile.raw.get("role_overrides") or {}).items():
        for role, persona in ov.items():
            if role != "tasks":
                used.setdefault(persona, set()).add(role)
    raw = P.profile.raw
    for key, role in (("frontier_primary", "frontier_primary"), ("retry_guidance", "retry_guidance"),
                      ("lead_manager", "lead")):
        persona = (raw.get(key) or {}).get("persona")
        if persona and (raw.get(key) or {}).get("enabled", True):
            used.setdefault(persona, set()).add(role)
    vis = ((raw.get("lanes") or {}).get("visual") or {}).get("persona")
    if vis:
        used.setdefault(vis, set()).add("lanes.visual")
    for backend, persona in ((raw.get("helpers") or {}).get("personas") or {}).items():
        used.setdefault(persona, set()).add(f"helper:{backend}")
    out = []
    for persona in sorted(used):
        roles = ",".join(sorted(used[persona]))
        try:
            info = P.foundry.persona_info(persona) or {}
        except Exception as e:                                    # noqa: BLE001
            out.append(("WARN", f"fallback {persona}"[:22], f"routes unreadable: {e}"[:200]))
            continue
        models = [str(r.get("model") or "?") for r in info.get("routes") or []]
        provs = {_provider(m) for m in models}
        frontier = provs - {"local"}
        chain = " -> ".join(models) or "(no routes)"
        if "helper:" in roles and len(used[persona]) == 1:
            st = "PASS"                       # helpers already span backends via [helpers] order
        elif provs == {"local"}:
            st = "PASS"                       # a local primary: the frontier handoff covers it
        elif len(frontier) >= 2:
            st = "PASS"
        else:
            st = "WARN"
        note = "" if st == "PASS" else "  <- single provider: add a fallback model to this route"
        out.append((st, f"fallback {persona}"[:40], f"[{roles}] {chain}{note}"))
    return out


def main(argv=None, clients=None, foundry=None) -> int:
    ap = argparse.ArgumentParser(prog="foundry_coordinator", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state")
    ap.add_argument("--profiles", action="append")
    ap.add_argument("--max-writers", type=int, default=None,
                    help="override the live [automation] max_agents setting")
    ap.add_argument("--playbook", default=None,
                    help="path of the cross-project playbook repo (default: $FOUNDRY_PLAYBOOK; "
                         "unset = the playbook is off)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor"); d.add_argument("project", nargs="?", default="")
    q = sub.add_parser("queue"); qs = q.add_subparsers(dest="qcmd", required=True)
    q1 = qs.add_parser("show"); q1.add_argument("project", nargs="?", default="")
    q2 = qs.add_parser("approve"); q2.add_argument("project"); q2.add_argument("task")
    q2.add_argument("--deps", default=""); q2.add_argument("--by", required=True)
    q2.add_argument("--note", default="")
    q2.add_argument("--adopt-existing", action="append", default=[], metavar="PATH",
                    help="explicitly adopt this dirty task-scope file, with verified external backup; repeat per file")
    # 2026-11-20 REL-1a: change a QUEUED sprint's deps as a person (a removed dep stays
    # removed even when the plan's Depends-on line names it); keeps its queue place and lane
    q3 = qs.add_parser("set-deps"); q3.add_argument("project"); q3.add_argument("task")
    q3.add_argument("--deps", default=""); q3.add_argument("--by", required=True)
    st = sub.add_parser("status"); st.add_argument("--json", action="store_true")
    st.add_argument("--board", action="store_true",
                    help="the status board: every seat with its sprint or why it is idle, what is "
                         "stopped and what it holds up, open decisions, done since the last check")
    sub.add_parser("tick")
    session_grades.add_parser(sub)
    work_cards.add_parser(sub)
    session_search.add_parser(sub)
    r = sub.add_parser("run"); r.add_argument("--poll", type=float, default=5)
    r.add_argument("--max-ticks", type=int); r.add_argument("--until-settled", action="store_true")
    r.add_argument("--force", action="store_true")
    r.add_argument("--control", action="store_true",
                   help="apply control-center operator actions from Foundry in this loop")
    r.add_argument("--telemetry", action="store_true",
                   help="also run the read-only telemetry bridge in this process")
    b = sub.add_parser("bridge")
    b.add_argument("--poll", type=float, default=2)
    b.add_argument("--replay", type=int, default=40,
                   help="existing sessions to replay from Kilo at start (most recent first)")
    b.add_argument("--once", action="store_true", help="one pass, then exit")
    b.add_argument("--no-events", action="store_true", help="poll only; don't use Kilo's /event")
    for name in ("pause", "cancel"):
        x = sub.add_parser(name); x.add_argument("project"); x.add_argument("task")
        x.add_argument("--reason", required=True)
        if name == "pause":
            x.add_argument("--owner", default="",
                           help="hold owner (pid:N, session:ID, task:PROJECT/TASK, case:ID, "
                                "prep:...); the self-repair sweep resumes the task once the "
                                "owner is gone")
            x.add_argument("--minutes", type=float, default=0,
                           help="hold expiry: the sweep resumes the task after this long")
    x = sub.add_parser("resume"); x.add_argument("project"); x.add_argument("task")
    x = sub.add_parser("pause-project"); x.add_argument("project"); x.add_argument("--note", default="")
    x = sub.add_parser("studio-reserve", help="reserve the workstation's Studio for the owner: no "
                       "Studio run, merge batch or main session starts until it ends (slots unaffected)")
    x.add_argument("project"); x.add_argument("--minutes", type=float, default=120)
    x.add_argument("--reason", default=""); x.add_argument("--by", default="operator")
    x = sub.add_parser("studio-release", help="end an owner Studio reservation; held main tasks resume")
    x.add_argument("project"); x.add_argument("--by", default="operator")
    x = sub.add_parser("resume-project"); x.add_argument("project")
    x = sub.add_parser("unblock"); x.add_argument("project"); x.add_argument("task")
    x.add_argument("--resolution", required=True); x.add_argument("--reset-attempts", action="store_true")
    x = sub.add_parser("extend-time"); x.add_argument("project"); x.add_argument("task")
    x.add_argument("--minutes", type=int, required=True)
    x.add_argument("--by", default="operator"); x.add_argument("--note", default="")
    x = sub.add_parser("approve"); x.add_argument("project"); x.add_argument("task")
    x.add_argument("--kind", required=True); x.add_argument("--by", required=True)
    x.add_argument("--note", default="")
    x = sub.add_parser("reject"); x.add_argument("project"); x.add_argument("task")
    x.add_argument("--by", required=True); x.add_argument("--finding", action="append", required=True)
    x = sub.add_parser("answer"); x.add_argument("project"); x.add_argument("task")
    x.add_argument("text", nargs="+")
    x = sub.add_parser("decision", help="lifecycle decisions")
    xs = x.add_subparsers(dest="dcmd", required=True)
    x1 = xs.add_parser("reevaluate", help="re-run the no-progress check of an open no_progress "
                                          "decision; withdraws it (kept, with an event) only if "
                                          "progress is now recognized")
    x1.add_argument("decision_id"); x1.add_argument("--by", required=True)
    x1.add_argument("--reason", required=True); x1.add_argument("--dry-run", action="store_true")
    for name in ("history", "reviews"):
        x = sub.add_parser(name); x.add_argument("project"); x.add_argument("task")
    x = sub.add_parser("events"); x.add_argument("project", nargs="?", default="")
    x = sub.add_parser("frontier", help="optional frontier-primary phase (default off)")
    x.add_argument("action", choices=["request", "return", "status"])
    x.add_argument("project"); x.add_argument("task")
    x.add_argument("--reason", default=""); x.add_argument("--by", default="operator")
    x = sub.add_parser("kilo-config", help="regenerate kilo.jsonc agent permission blocks from "
                                           "the role rules (dry run unless --apply)")
    x.add_argument("project"); x.add_argument("--apply", action="store_true")
    x.add_argument("--path", default="", help="kilo.jsonc (default <workspace>/kilo.jsonc)")
    x = sub.add_parser("agent-config", help="write the first opencode.jsonc of an OpenCode "
                                            "project (dry run unless --apply; never overwrites)")
    x.add_argument("project"); x.add_argument("--apply", action="store_true")
    x.add_argument("--provider-from", default="",
                   help="a kilo.jsonc / opencode.jsonc / router export holding provider.foundry")
    x.add_argument("--dialect", default="", choices=["", "oc1", "oc2"],
                   help="OpenCode API line (default: [client].api, else oc2)")
    x = sub.add_parser("config-pull", help="pull and apply the router's deployed settings now")
    x.add_argument("project", nargs="?", default="")
    x = sub.add_parser("tracks", help="parallel tracks (Team Lead): analyze, propose, start, "
                                      "stop, merge, status, set-max-agents")
    xs = x.add_subparsers(dest="tcmd", required=True)
    x1 = xs.add_parser("analyze", help="which sprints can run side by side, and why not")
    x1.add_argument("project"); x1.add_argument("--json", action="store_true")
    x1 = xs.add_parser("propose", help="a track plan for an agent count (nothing starts)")
    x1.add_argument("project"); x1.add_argument("--max-agents", type=int, default=0)
    x1.add_argument("--json", action="store_true")
    x1 = xs.add_parser("start", help="create a track (worktree + branch) and queue its sprints")
    x1.add_argument("project"); x1.add_argument("name"); x1.add_argument("sprints", nargs="*")
    x1.add_argument("--plan", default="", help="start every track of a proposal instead")
    x1.add_argument("--slot", default="", help="bind the track to a Studio slot ([slots.<id>]): "
                                              "its Studio gate and Studio MCP run in the slot")
    x1.add_argument("--by", default="operator")
    x1.add_argument("--move-started", action="store_true",
                    help="also move a main-line sprint that already ran sessions, when it is "
                         "READY and its last session has ended (its commits are on master)")
    x1 = xs.add_parser("plan", help="a lane that starts by itself on a free slot once the "
                                    "sprints it waits for merged ([automation] planned_lanes)")
    x1.add_argument("project"); x1.add_argument("name"); x1.add_argument("sprints", nargs="+")
    x1.add_argument("--after", default="", help="sprints that must be COMPLETE and merged")
    x1.add_argument("--slot", default="any", help="a slot id, or any (the first free one)")
    x1.add_argument("--then-approve", action="append", default=[], metavar="TASK[:DEP,DEP]",
                    help="queue this task once the lane started")
    x1.add_argument("--by", default="operator"); x1.add_argument("--note", default="")
    x1 = xs.add_parser("plans", help="the lane plans and what each waits for")
    x1.add_argument("project"); x1.add_argument("--json", action="store_true")
    x1 = xs.add_parser("unplan"); x1.add_argument("project"); x1.add_argument("name")
    x1.add_argument("--by", default="operator")
    x1 = xs.add_parser("stop"); x1.add_argument("project"); x1.add_argument("name")
    x1.add_argument("--reason", default=""); x1.add_argument("--by", default="operator")
    x1 = xs.add_parser("merge"); x1.add_argument("project"); x1.add_argument("name")
    x1.add_argument("--by", default="operator")
    x1.add_argument("--on-main-already", action="store_true",
                    help="a failed or stopped track whose work you brought to main yourself: the "
                         "sprints that wait for it go on")
    x1 = xs.add_parser("bring-home", help="a lane on a slot becomes a local track (its commits "
                                          "fetched, uncommitted files saved here)")
    x1.add_argument("project"); x1.add_argument("name"); x1.add_argument("--by", default="operator")
    x1.add_argument("--force-local", action="store_true",
                    help="the slot is away: go on here from the last commit fetched (newer work "
                         "stays on the slot; nothing is deleted)")
    x1 = xs.add_parser("status"); x1.add_argument("project"); x1.add_argument("--json", action="store_true")
    x1 = xs.add_parser("set-max-agents"); x1.add_argument("project"); x1.add_argument("n", type=int)
    x1.add_argument("--by", default="operator")
    x1 = xs.add_parser("set-slot", help="move a running track to another Studio slot, or `none` to unbind it (its Studio checks then run at the merge on the workstation)")
    x1.add_argument("project"); x1.add_argument("name"); x1.add_argument("slot")
    x1.add_argument("--by", default="operator")
    x1 = xs.add_parser("set-needs", help="change a track's needs and rewrite its kilo.jsonc")
    x1.add_argument("project"); x1.add_argument("name"); x1.add_argument("needs", nargs="+")
    x1.add_argument("--by", default="operator")
    m = sub.add_parser("memory", help="project memory: docs/memory in the game repo, indexed "
                                      "here and sliced per session")
    ms = m.add_subparsers(dest="mcmd", required=True)
    x = ms.add_parser("init", help="create docs/memory (idempotent) and commit the new files")
    x.add_argument("project"); x.add_argument("--by", default="operator")
    x = ms.add_parser("import-state", help="one-time: fold docs/progress/STATE.md, state/DECISIONS.md, "
                                           "state/KNOWN_ISSUES.md and the operator notes into "
                                           "docs/memory, as one coordinator commit")
    x.add_argument("project"); x.add_argument("--by", default="operator")
    x.add_argument("--force", action="store_true", help="import again (appends)")
    x = ms.add_parser("reindex", help="re-parse every memory file into the index")
    x.add_argument("project")
    x = ms.add_parser("status", help="files, entry counts, settings")
    x.add_argument("project")
    x = ms.add_parser("check", help="list double notes and notes about files that are gone, each with what "
                                    "could be done; changes nothing")
    x.add_argument("project")
    x = ms.add_parser("search", help="full-text search of the index")
    x.add_argument("project"); x.add_argument("query", nargs="+")
    x = ms.add_parser("slice", help="the slice a sprint's session would get")
    x.add_argument("project"); x.add_argument("task")
    x.add_argument("--track", default=""); x.add_argument("--budget", type=int, default=0)
    x.add_argument("--role", default="implementer")
    x = ms.add_parser("add", help="append an entry under a heading (a coordinator commit)")
    x.add_argument("project"); x.add_argument("file"); x.add_argument("heading")
    x.add_argument("text", nargs="+"); x.add_argument("--by", default="operator")
    x.add_argument("--task", default="")
    pbp = sub.add_parser("playbook", help="cross-project playbook (A1): its own repo "
                                          "(--playbook / $FOUNDRY_PLAYBOOK), indexed here and "
                                          "sliced into every project's prompts")
    pbs = pbp.add_subparsers(dest="pcmd", required=True)
    x = pbs.add_parser("init", help="create the playbook repo/layout (idempotent) and commit it")
    x.add_argument("--by", default="operator")
    x = pbs.add_parser("status", help="path, files, entry counts, promotion candidates")
    x = pbs.add_parser("reindex", help="re-parse every playbook file into the index")
    x = pbs.add_parser("search", help="full-text search of the playbook index")
    x.add_argument("query", nargs="+")
    x = pbs.add_parser("add", help="append an entry under a heading (a coordinator commit)")
    x.add_argument("file"); x.add_argument("heading"); x.add_argument("text", nargs="+")
    x.add_argument("--by", default="operator")
    scp = sub.add_parser("studio-calls", help="the scripted Studio half of a sprint gate "
                                              "([studio_calls], 2026-10-27)")
    scs = scp.add_subparsers(dest="sccmd", required=True)
    x = scs.add_parser("run", help="host half -> every Studio CALL -> -Finish for a task with no "
                                   "session (the GF-GATE1 pilot); failing rows become its findings")
    x.add_argument("project"); x.add_argument("task")
    x.add_argument("--suites", default="", help="the sprint's own suites (never carried)")
    x.add_argument("--regression", default="full",
                   help="none | full (pinned rows) | subset:<name> | S45,S46 (default full)")
    x.add_argument("--tier", default="", choices=["", "A", "B", "C"],
                   help="default: the task's tier")
    x.add_argument("--rerun", default="failed", choices=["failed", "affected", "all"])
    x.add_argument("--files", default="", help="files under test (default: the task's changed "
                                                "files outside docs/)")
    x.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="list rows / CALLs / DYNARG / bridges / manual rows / carry; no Studio")
    x.add_argument("--poll", type=float, default=10.0)
    op = sub.add_parser("orders", help="standing orders: an order that runs as a rule until "
                                       "its end condition is met, then reports")
    osub = op.add_subparsers(dest="ocmd", required=True)
    x = osub.add_parser("list"); x.add_argument("project", nargs="?", default="")
    x.add_argument("--json", action="store_true")
    x = osub.add_parser("add"); x.add_argument("project")
    x.add_argument("kind", choices=["keep_going", "pause_all", "claude_agents",
                                    "standing_budget"])
    x.add_argument("--sprints", default="", help="standing_budget: ids or globs, comma separated")
    x.add_argument("--grant-minutes", default=None, help="standing_budget: minutes per time "
                                                         "grant (30-1440) or auto")
    x.add_argument("--progress", default="", help="standing_budget: plan_step, studio_gate_pass")
    x.add_argument("--total", type=int, default=None, help="standing_budget: grants per sprint")
    x.add_argument("--until-complete", action="store_true",
                   help="standing_budget: until every named sprint is COMPLETE")
    x.add_argument("--task", default=""); x.add_argument("--minutes", type=float, default=None)
    x.add_argument("--until-reset", default="", metavar="BACKEND",
                   help="until this backend's usage window resets (claude, gpt, ...)")
    x.add_argument("--n", type=int, default=None, help="claude_agents: how many")
    x.add_argument("--gap-minutes", type=int, default=None)
    x.add_argument("--per-day", type=int, default=None)
    x.add_argument("--by", default="operator"); x.add_argument("--note", default="")
    x = osub.add_parser("cancel"); x.add_argument("order_id")
    x.add_argument("--by", default="operator"); x.add_argument("--why", default="")
    x = sub.add_parser("log", help="the watch log"); x.add_argument("--lines", type=int, default=60)
    x = sub.add_parser("slot-keep", help="slot upkeep by hand: disk and version, push the main "
                                         "branch, save a slot's dirty files, sparse Blender "
                                         "checkouts, repack the bare copy")
    x.add_argument("project")
    x.add_argument("kcmd", choices=["status", "push", "save-dirty", "sparse", "repack", "foundry",
                                    "image", "lane-keys", "upgrade", "clean"],
                   help="foundry: send the deployed Foundry to an idle slot now; image: build the "
                        "slot image of this release on the slot (foundry-slot update) and switch "
                        "to it when the slot is idle; lane-keys: write the lanes' model keys "
                        "again on an idle Windows slot (what the upkeep does hourly while "
                        "account-setup's warnings stand); upgrade: start an idle Windows "
                        "slot's installer -Repair on it now (what the upkeep does with "
                        "slot_auto_upgrade on); clean: clean up one idle slot now (what the "
                        "upkeep does with slot_cleanup on)")
    x.add_argument("--slot", default="", help="one slot (default: every enabled slot)")
    x.add_argument("--yes", action="store_true",
                   help="sparse / repack / image / clean: really change the slot")
    x.add_argument("--version", default="",
                   help="image: the release to build (default: this coordinator's)")
    pqp = sub.add_parser("prep", help="pending repo changes (self-driving part 3): patches, "
                                      "branches and scripts that land on the main checkout at a "
                                      "safe point, all or nothing")
    pqs = pqp.add_subparsers(dest="pqcmd", required=True)
    x = pqs.add_parser("add", help="queue one change")
    x.add_argument("project")
    x.add_argument("--kind", choices=["patch", "branch", "script"], default="patch")
    x.add_argument("--source", default="", help="patch file path, or branch/ref")
    x.add_argument("--message", "-m", required=True, help="the commit subject")
    x.add_argument("--body", action="append", default=[],
                   help="a commit body paragraph (repeatable; joined by blank lines)")
    x.add_argument("--after-task", dest="after_task", default="",
                   help="land only once this task reaches --after-state")
    x.add_argument("--after-state", dest="after_state", default="COMPLETE")
    x.add_argument("--after-action", dest="after_actions", action="append", default=[],
                   help="kilo_config_apply | reload_kilo | resume:<task> | release_hold:<task> | "
                        "copy:<src>=><dest> | move_aside:<rel> | run:<command> (repeatable)")
    x.add_argument("--hold", dest="hold_tasks", action="append", default=[],
                   help="hold this task until the entry lands (repeatable)")
    x.add_argument("--hold-minutes", dest="hold_minutes", type=int, default=0)
    x.add_argument("--path", dest="paths", action="append", default=[],
                   help="script kind: a workspace-relative path to commit (repeatable; "
                        "none = every tracked change)")
    x.add_argument("--command", default="", help="script kind: the command ({python}, "
                                                  "{workspace} are filled in)")
    x.add_argument("--position", type=int, default=0, help="1-based place in the queue "
                                                           "(default: the end)")
    x.add_argument("--by", default="operator")
    x = pqs.add_parser("list", help="the queue with status (and logs with --log)")
    x.add_argument("project", nargs="?", default="")
    x.add_argument("--log", action="store_true"); x.add_argument("--json", action="store_true")
    x.add_argument("--all", action="store_true", help="include removed entries")
    x = pqs.add_parser("remove"); x.add_argument("project"); x.add_argument("id")
    x.add_argument("--by", default="operator")
    x = pqs.add_parser("move", help="reorder: put an entry at a 1-based position")
    x.add_argument("project"); x.add_argument("id"); x.add_argument("position", type=int)
    x.add_argument("--by", default="operator")
    x = pqs.add_parser("run-now", help="retry failed entries and look for a safe point at the "
                                       "running coordinator's next tick")
    x.add_argument("project"); x.add_argument("--by", default="operator")
    x = pqs.add_parser("status", help="safe point, what waits and why, the last batch")
    x.add_argument("project", nargs="?", default="")
    from . import newgame                  # v0.181.305: seed a new Roblox game (no state)
    newgame.add_parser(sub)
    from . import newproject               # v0.181.432: a project that is not a game
    newproject.add_parser(sub)
    from . import kit_upgrade              # v0.181.334: kit upkeep (status / upgrade)
    kit_upgrade.add_parser(sub)
    x = sub.add_parser("kilo-delete-try", help="let Kilo delete some old sessions in a COPY of its database and "
                                               "say what that frees; the real one is only read")
    x.add_argument("--db", default="", help="Kilo's database (default: the one in your home folder)")
    x.add_argument("--kilo", default="", help="the kilo program (default: the one on the PATH)")
    x.add_argument("--folder", default="", help="where the copy goes (default: the state folder); it is removed at the end")
    x.add_argument("--sessions", type=int, default=20, help="so many of the oldest sessions, each with its children")
    _add_force(ap)
    a = ap.parse_args(argv)
    if a.cmd == "kilo-delete-try":         # no coordinator, no state: a copy of its own (kilo_try.py)
        from . import kilo_try
        return kilo_try.run(a.db, a.kilo, a.folder, a.sessions, _state_dir(a))
    if a.cmd == "new-game":                # needs no coordinator: never opens the state store
        return newgame.main(a)
    if a.cmd == "new-project":             # the same
        return newproject.main(a, _state_dir(a), _profile_paths(a))
    if a.cmd == "kit" and not getattr(a, "queue", ""):
        return kit_upgrade.run(a)          # no coordinator either (only --queue needs it)
    if a.cmd == "find" and a.serve:        # an agent server started it: no check, no word on stdout
        return session_search.command(a, _state_dir(a))
    why = version_guard(a)
    if why:
        print(f"error: {why}", file=sys.stderr)
        return 2
    if a.cmd == "remove-project":          # reads the store itself: it must work while no project loads
        return newproject.main(a, _state_dir(a), _profile_paths(a))
    if a.cmd == "grade-work":              # needs no profile: it reads the store and the game's git
        return session_grades.command(a, _state_dir(a))
    if a.cmd == "work-cards":
        return work_cards.command(a, _state_dir(a))
    if a.cmd == "find":                    # v0.181.428: what a session's own search answers
        return session_search.command(a, _state_dir(a))
    from .plan_reading import Unreadable
    try:
        c = build(a, clients=clients, foundry=foundry)
    except (ProfileError, ValueError, Unreadable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        return _dispatch(a, c)
    except (ValueError, S.TransitionError, Unreadable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _kit_queue_cmd(c: Coordinator, a) -> int:
    """`kit upgrade --queue PROJECT`: the branch lands as that project's Repo change, so the
    project's main checkout must be the game checkout the upgrade read."""
    from . import kit_upgrade, prep_queue
    P = c.projects.get(a.queue)
    if P is None:
        print(f"error: unknown project {a.queue!r}", file=sys.stderr)
        return 2
    ws = os.path.normcase(os.path.realpath(P.profile.workspace))
    if ws != os.path.normcase(os.path.realpath(a.repo)):
        print(f"error: {a.queue}'s main checkout is {P.profile.workspace}, not {a.repo}: the "
              "branch would not be there", file=sys.stderr)
        return 2

    def queue(branch, msg, body):
        e = prep_queue.add(c, a.queue, "branch", msg, source=branch, body=body, actor=a.by)
        return e["id"]
    return kit_upgrade.run(a, queue=queue)


def _kilo_config(c: Coordinator, a) -> int:
    """Regenerate kilo.jsonc agent permission blocks: the role rules of the
    router revision this coordinator last applied (its cache), else the
    profile's own [role_rules]."""
    from .config_pull import ConfigPuller
    from .kilo_config import KiloConfigError, regenerate
    P = c.projects.get(a.project)
    if P is None:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    cached = ConfigPuller(c).cached(P.id)
    rules = ((cached or {}).get("doc") or {}).get("role_rules")
    try:
        out = regenerate(P.profile, rules, apply=a.apply, path=a.path, store=c.store)
    except KiloConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2))
    return 0


def _agent_config(c: Coordinator, a) -> int:
    """The first opencode.jsonc of an OpenCode project (agent_config.py)."""
    from .agent_config import AgentConfigError, write
    from .config_pull import ConfigPuller
    P = c.projects.get(a.project)
    if P is None:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    cached = ConfigPuller(c).cached(P.id)
    rules = ((cached or {}).get("doc") or {}).get("role_rules")
    try:
        out = write(P.profile, provider_from=a.provider_from, dialect=a.dialect, apply=a.apply,
                    role_rules=rules)
    except (AgentConfigError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2))
    return 0


def _prep_cmd(c: Coordinator, a) -> int:
    """prep add | list | remove | move | run-now | status (prep_queue.py). Writes go to
    the store; the running coordinator lands entries at its next safe point."""
    from . import prep_queue as PQ
    PQ.ensure(c.store)
    try:
        if a.pqcmd == "add":
            e = PQ.add(c, a.project, a.kind, a.message, source=a.source,
                       body="\n\n".join(b.strip() for b in a.body if b.strip()),
                       condition=PQ.parse_condition(a.after_task, a.after_state),
                       after_actions=a.after_actions, hold_tasks=a.hold_tasks,
                       hold_minutes=a.hold_minutes, paths=a.paths, command=a.command,
                       position=a.position, actor=a.by)
            print(f"queued {e['id']} at position {e['ord']}: {e['message']}")
            return 0
        if a.pqcmd == "remove":
            PQ.remove(c, a.project, a.id, a.by)
            print(f"removed {a.id}")
            return 0
        if a.pqcmd == "move":
            e = PQ.move(c, a.project, a.id, a.position, a.by)
            print(f"{a.id} is now at position {e['ord']}")
            return 0
        if a.pqcmd == "run-now":
            out = PQ.run_now(c, a.project, a.by)
            print(f"run-now requested for {a.project}"
                  + (f"; reset to pending: {', '.join(out['reset'])}" if out["reset"] else ""))
            return 0
    except PQ.PrepError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    pids = [p for p in sorted(c.projects) if not a.project or p == a.project]
    if a.project and not pids:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    for pid in pids:
        P = c.projects[pid]
        if a.pqcmd == "status":
            snap = PQ.snapshot(c, P, log_lines=0)
            ok, why = PQ.safe_point(c, P)
            batch, stop = PQ.next_batch(c, P)
            print(f"{pid}: prep queue {'on' if snap['enabled'] else 'OFF'}; {snap['pending']} "
                  f"pending; safe point {'now' if ok else 'no: ' + why}")
            print(f"  ready to land: {', '.join(e['id'] for e in batch) or 'nothing'}"
                  + (f"; stops at: {stop}" if stop else ""))
            if snap["last"]:
                lt = snap["last"]
                print(f"  last batch {lt.get('batch')} {lt.get('result')} at "
                      f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(lt.get('ts') or 0))}"
                      f": {str(lt.get('detail') or '')[:200]}")
            continue
        rows = PQ.entries(c.store, pid, include_removed=a.all)
        if a.json:
            print(json.dumps({"project": pid, "entries": rows}, indent=1, default=str))
            continue
        print(f"{pid}:")
        for e in rows:
            cond = e["condition"]
            print(f"  {e['ord']:>3}. {e['id']} {e['status']:<15} {e['kind']:<6} "
                  f"{e['message'][:90]}" + (f"  [{e['sha'][:12]}]" if e["sha"] else "")
                  + (f"  (after {cond['after_task']} {cond['state']})" if cond else ""))
            if a.log:
                for x in e["log"][-20:]:
                    print(f"       {time.strftime('%m-%d %H:%M:%S', time.localtime(x['ts']))} "
                          + str(x["msg"]).replace("\n", "\n       ")[:2000])
    return 0


def _memory_cmd(c: Coordinator, a) -> int:
    P = c.projects.get(a.project)
    if P is None:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    mem = c.memory
    if a.mcmd == "init":
        out = mem.init(P, a.by)
    elif a.mcmd == "import-state":
        out = mem.import_state(P, a.by, force=a.force)
    elif a.mcmd == "reindex":
        out = mem.reindex(P, force=True)
    elif a.mcmd == "status":
        out = mem.status(P)
    elif a.mcmd == "check":
        from .memory import care
        mem.reindex(P)
        out = care.check(c.store.q, P.id, session_grades.Git(P.profile.workspace, timeout=600))
    elif a.mcmd == "search":
        mem.reindex(P)
        out = [{k: e[k] for k in ("file", "heading", "text")} for e in
               mem.search(P, " ".join(a.query), 20)]
    elif a.mcmd == "slice":
        mem.reindex(P)
        sl = mem.slice(P, P.adapter.describe(a.task), a.track, a.budget or None, role=a.role)
        print(sl["text"])
        out = {"entries": len(sl["entries"]), "tokens": sl["tokens"], "budget": sl["budget"],
               "dropped": sl["dropped"], "query": sl["query"],
               "why": [f"{e['file']} > {e['heading']}: {e['why']}" for e in sl["entries"]]}
    else:
        out = mem.add(P, a.file, a.heading, " ".join(a.text), a.by, task_id=a.task)
    print(json.dumps(out, indent=2, default=str))
    return 0 if not (isinstance(out, dict) and (out.get("error") or out.get("ok") is False)) else 1


def _playbook_cmd(c: Coordinator, a) -> int:
    pb = c.playbook
    if a.pcmd != "init" and not pb.configured():
        print("error: no playbook configured (--playbook or $FOUNDRY_PLAYBOOK), or the layout "
              "is missing (run `playbook init`)", file=sys.stderr)
        return 2
    if a.pcmd == "init":
        out = pb.init(a.by)
    elif a.pcmd == "status":
        out = pb.status()
    elif a.pcmd == "reindex":
        out = pb.reindex(force=True)
    elif a.pcmd == "search":
        pb.reindex()
        out = [{k: e[k] for k in ("file", "heading", "text")} for e in
               pb.search(" ".join(a.query), 20)]
    else:
        out = pb.add(None, a.file, a.heading, " ".join(a.text), a.by)
    print(json.dumps(out, indent=2, default=str))
    return 0 if not (isinstance(out, dict) and (out.get("error") or out.get("ok") is False)) else 1


def _studio_calls_cmd(c: Coordinator, a, out=print, sleep=time.sleep) -> int:
    """`studio-calls run PROJECT TASK [--dry-run]`: the scripted Studio half with no
    session (STUDIO_GATE_SCRIPTED_PLAN.md rollout step 3). Exit 0 PASS, 1 FAIL, 2 ERROR."""
    import subprocess
    from . import studio_calls as SC
    P = c.projects.get(a.project)
    if P is None:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    tid = a.task
    if not SC.ID_RE.fullmatch(tid):
        print(f"error: bad task id {tid!r}", file=sys.stderr)
        return 2
    try:
        spec = P.adapter.describe(tid)
    except Exception as e:                                        # noqa: BLE001
        print(f"error: {tid}: {e}", file=sys.stderr)
        return 2
    tier = a.tier or str((getattr(spec, "data", None) or {}).get("tier") or "A").upper()
    req = SC.parse_request("```STUDIO_GATE\n" + json.dumps({
        "suites": a.suites, "regression": a.regression, "tier": tier, "rerun": a.rerun,
        "files": a.files}) + "\n```")
    if not req or req.get("error"):
        print(f"error: {(req or {}).get('error') or 'bad request'}", file=sys.stderr)
        return 2
    st = SC.settings(P)
    if a.dry_run:
        cmd = (SC._module_cmd(st["runner_module"])
               + ["--repo", P.profile.workspace, "--timeout", str(st["call_timeout_seconds"]),
                  "calls", "--sprint", tid, "--regression", req["regression"], "--rerun",
                  req["rerun"], "--tier", tier, "--group-min", str(st["group_budget_minutes"]),
                  "--dry-run"] + (["--suites", ",".join(req["suites"])] if req["suites"] else []))
        env = dict(os.environ)
        env["PYTHONPATH"] = SC.ROUTER_ROOT + (os.pathsep + env["PYTHONPATH"]
                                              if env.get("PYTHONPATH") else "")
        p = subprocess.run(cmd, cwd=SC.ROUTER_ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env)
        out(((p.stdout or "") + (p.stderr or "")).rstrip())
        return p.returncode
    t = c.store.task(P.id, tid)
    if t is None:
        print(f"error: {P.id}/{tid} is not a coordinator task (approve it first)", file=sys.stderr)
        return 2
    if t["state"] in S.WRITING:
        print(f"error: {tid} is {t['state']}: its session owns Studio; it asks for the run with a "
              f"STUDIO_GATE block instead", file=sys.stderr)
        return 2
    if c.studio_calls.active(P, tid):
        print(f"error: a scripted run is already active for {tid}", file=sys.stderr)
        return 2
    if not P.profile.studio_calls_task(tid, tier):
        out(f"note: [studio_calls] does not cover {tid} (enabled/tasks/tiers): running it anyway "
            f"because the operator asked")
    res = c.studio_calls.run_now(P, t, req, poll=a.poll, out=out, sleep=sleep)
    out(json.dumps({k: v for k, v in res.items() if k != "prompt"}, indent=1, default=str))
    if res.get("prompt"):
        out(res["prompt"].rstrip())
    return {"PASS": 0, "FAIL": 1}.get(str(res.get("result")), 2)


def _tracks(c: Coordinator, a) -> int:
    """`tracks analyze PROJECT` prints the ordered tracks (deterministic, no model
    call); the other subcommands drive tracks/manager.py like the chat does."""
    from .tracks import analysis as AN
    from .tracks.manager import TrackError
    P = c.projects.get(a.project)
    if P is None:
        print(f"error: unknown project {a.project!r}", file=sys.stderr)
        return 2
    tm = c.tracks
    try:
        if a.tcmd == "analyze":
            out = tm.analyze(P)
            print(json.dumps(out, indent=2, default=str) if a.json else AN.render(out))
            if not a.json:
                print(f"max_agents {tm.max_agents()}")
        elif a.tcmd == "propose":
            plan = tm.propose(P, a.max_agents or None, actor="cli")
            if a.json:
                print(json.dumps(plan, indent=2, default=str))
            else:
                print(f"proposal {plan['plan_id']}: {plan['agents']} agent(s) of max_agents "
                      f"{plan['max_agents']}")
                if plan["main"]:
                    print(f"  main   {' -> '.join(plan['main']['sprints'])}")
                for t in plan["tracks"]:
                    print(f"  track  {t['name']:<14} {' -> '.join(t['sprints'])}  needs "
                          f"{', '.join(t['needs'])}")
                for n in plan["notes"]:
                    print(f"  note: {n}")
                print(f"start with: tracks start {P.id} --plan {plan['plan_id']}")
        elif a.tcmd == "start":
            if a.plan:
                rows = tm.start_plan(P, a.plan, a.by)
            else:
                if getattr(a, "move_started", False):
                    tm.move_started = frozenset(a.sprints)
                tm.create(P, a.name, a.sprints, None, a.by, slot=getattr(a, "slot", "") or "")
                rows = [tm.start(P, a.name, a.by)]
            for r in rows:
                print(f"track {r['name']} {r['state']}: {r['branch']} at {r['worktree']}; "
                      f"sprints {', '.join(r['sprints'])}")
        elif a.tcmd in ("plan", "plans", "unplan"):
            from . import lane_plans as LPL
            try:
                if a.tcmd == "plan":
                    p = LPL.add(c, P, a.name, a.sprints, a.after, a.slot, a.then_approve,
                                a.by, a.note)
                    print(f"lane plan {p['lane']}: {', '.join(p['sprints'])} on {p['slot']}"
                          + (f" after {', '.join(p['after'])}" if p["after"] else "")
                          + (f"; then approves {', '.join(x['task'] for x in p['then_approve'])}"
                             if p["then_approve"] else ""))
                elif a.tcmd == "unplan":
                    p = LPL.drop(c, P, a.name, a.by)
                    print(f"lane plan {p['lane']} dropped")
                else:
                    rows = LPL.view(c, P)
                    if a.json:
                        print(json.dumps(rows, indent=2, default=str))
                    for p in rows if not a.json else []:
                        print(f"  {p.get('lane', '?'):<14} {p.get('status', ''):<8} "
                              f"{', '.join(p.get('sprints') or [])}  "
                              + (p.get("why") or str((p.get("started") or {}).get("slot") or "")))
            except LPL.PlanError as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
        elif a.tcmd == "stop":
            from . import progress_limits
            progress_limits.track_waits(c, P.id, a.name)
            r = tm.stop(P, a.name, a.by, a.reason)
            print(f"track {r['name']} {r['state']}")
        elif a.tcmd == "bring-home":
            r = tm.bring_home(P, a.name, actor=a.by, why="operator",
                              force_local=getattr(a, "force_local", False))
            print(("OK " if r.get("ok") else "NOT YET ") + str(r.get("detail") or ""))
            return 0 if r.get("ok") else 1
        elif a.tcmd == "merge" and a.on_main_already:
            tm.merger.mark_delivered(P, a.name, a.by)
            print(f"track {a.name}: marked as already on {P.profile.branch}")
        elif a.tcmd == "merge":
            r = tm.merger.request(P, a.name, a.by)
            print(f"track {r['name']} {r['state']} (merges at the main sprint's next quiet point)")
        elif a.tcmd == "status":
            st = tm.status(P)
            if a.json:
                print(json.dumps(st, indent=2, default=str))
            else:
                print(f"max_agents {st['max_agents']}, running {st['agents_running']}; main "
                      f"{st['main']['sprint'] or '-'} "
                      f"{'quiescent' if st['main']['quiescent'] else st['main']['why']}")
                for t in st["tracks"]:
                    print(f"  {t['name']:<14} {t['state']:<8} {t['current_sprint'] or '-':<10} "
                          f"needs {', '.join(t['needs']) or '-'}  "
                          + (f"on {t['host']} (remote)  " if t.get("host") else "")
                          + ", ".join(f"{s['task_id']} {s['state']}" for s in t["sprints"]))
                for sid, tv in sorted((st.get("lane_tunnels") or {}).items()):
                    print(f"lane tunnel {sid}: {tv['state']}"
                          + (f" ({tv['error']})" if tv.get("error") else ""))
                sv = st["studio"]
                print(f"studio: {sv['in_use'] or 'idle'}; lease "
                      f"{(sv['lease'] or {}).get('track') or '-'}")
        elif a.tcmd == "set-max-agents":
            print(f"max_agents {tm.set_max_agents(P, a.n, a.by)}")
        elif a.tcmd == "set-slot":
            row = tm.set_slot(P, a.name, a.slot, a.by)
            print(f"track {a.name} now on {row['data'].get('slot')}; needs "
                  f"{', '.join(row['needs'])}; kilo.jsonc {row['data'].get('kilo_config')} "
                  "(Kilo reloads that folder before the track's next session)")
            return 0
        elif a.tcmd == "set-needs":
            row = tm.set_needs(P, a.name, a.needs, a.by)
            print(f"track {a.name} needs {', '.join(row['needs'])}; kilo.jsonc "
                  f"{(row.get('data') or {}).get('kilo_config') or '(not written)'}")
    except TrackError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


def _hold_keys(c: Coordinator) -> None:
    """v0.181.398: the coordinator's own keys stay in its memory; a check, a hook, a gate script
    or a command it starts gets an environment without them."""
    KEYS.hold(n for P in c.projects.values() for n in P.profile.key_names())


def _dispatch(a, c: Coordinator) -> int:
    s = c.store
    if a.cmd == "doctor":
        return doctor(c, a.project)
    if a.cmd == "tracks":
        return _tracks(c, a)
    if a.cmd == "memory":
        return _memory_cmd(c, a)
    if a.cmd == "playbook":
        return _playbook_cmd(c, a)
    if a.cmd == "studio-calls":
        return _studio_calls_cmd(c, a)
    if a.cmd == "prep":
        return _prep_cmd(c, a)
    if a.cmd == "kit":
        return _kit_queue_cmd(c, a)
    if a.cmd == "orders":
        return _orders_cmd(c, a)
    if a.cmd == "slot-keep":
        return _slot_keep_cmd(c, a)
    if a.cmd == "log":
        from . import watchlog
        watchlog.tick(c, force=True)
        print("\n".join(watchlog.tail(c, a.lines)) or "(nothing logged yet)")
        return 0
    if a.cmd == "queue":
        if a.qcmd == "approve":
            deps = [d.strip() for d in a.deps.split(",") if d.strip()]
            e = c.approve(a.project, a.task, deps, a.by, a.note, a.adopt_existing)
            print(f"approved {a.project}/{a.task} (position {e['position']}, deps {e['deps']})")
            return 0
        if a.qcmd == "set-deps":
            deps = [d.strip() for d in a.deps.split(",") if d.strip()]
            e = c.set_deps(a.project, a.task, deps, a.by)
            print(f"deps of {a.project}/{a.task}: {e['deps']} (track {e.get('track') or '-'})")
            return 0
        for p in s.projects():
            if a.project and p["project_id"] != a.project:
                continue
            print(f"{p['project_id']}:")
            for e in s.queue(p["project_id"]):
                t = s.task(p["project_id"], e["task_id"])
                print(f"  {e['position']:>3}. {e['task_id']:<14} {t['state']:<17} deps "
                      f"{','.join(e['deps']) or '-'}  approved by {e['approved_by']}")
        return 0
    if a.cmd == "status" and a.board:
        from . import board as B
        boards = {pid: B.build(c, P) for pid, P in sorted(c.projects.items())}
        if a.json:
            print(json.dumps(boards, indent=2, default=str))
            return 0
        for pid, b in boards.items():
            print(B.text(b, last_check=B.last_check(c, pid, mark=True)) + "\n")
        return 0
    if a.cmd == "status":
        st = c.status()
        if a.json:
            print(json.dumps(st, indent=2, default=str))
            return 0
        for p in st["projects"]:
            print(f"{p['project_id']}{' (PAUSED)' if p['paused'] else ''}:")
            for t in p["tasks"]:
                print(_fmt_task(t))
        if st["locks"]:
            print("locks: " + ", ".join(f"{l['resource']}={l['project_id']}/{l['task_id']}"
                                        for l in st["locks"]))
        return 0
    if a.cmd == "tick":
        # v0.181.372: a tick beside a running coordinator would be a second engine on one
        # database; the claim refuses it
        me = s.claim_owner()
        try:
            _hold_keys(c)
            for line in c.tick():
                print(line)
        finally:
            s.release_owner(me)
        return 0
    if a.cmd == "run":
        me = s.claim_owner(force=a.force)
        _hold_keys(c)
        _tell_start(c)
        bridge = None
        if a.control:
            from .control import ControlChannel
            ch = ControlChannel(c, log=c.log)
            if ch.foundry is None:
                print("error: --control needs a [foundry] url and key in a profile", file=sys.stderr)
                s.release_owner(me)
                return 2
            c.after_tick.append(ch.poll)
        # router-deployed settings (C1 config store): pulled each tick, applied at
        # a safe point; off per project with [config_pull] enabled = false
        from .config_pull import ConfigPuller
        puller = ConfigPuller(c, log=c.log)
        if any(puller.enabled(pid) for pid in c.projects):
            c.after_tick.append(puller.poll)
        # Studio slots: this PC's own ssh key registered with the router, the slots' host keys
        # back into Foundry's known_hosts (slot_ssh.py); at start, then every 10 minutes
        from .slot_ssh import SlotSsh
        c.after_tick.append(SlotSsh(c, log=c.log).poll)
        from . import kilo_try                                    # a copy that a killed kilo-delete-try left goes
        kilo_try.clean_at_start(c.state_dir, c.log)
        from .keepsafe import KeepSafe                            # v0.181.434: the router's nightly backup
        c.after_tick.append(KeepSafe(c, log=c.log).poll)
        # one active workstation per project (workstation_gate.py, LINUX_WORKSTATION_PLAN W4):
        # asked before the first tick, so a standby coordinator never starts a sprint; fails open
        try:
            from .workstation_gate import WorkstationGate
            gate = WorkstationGate(c, log=c.log)
            gate.check()
            c.workstation_gate = gate
            c.after_tick.append(gate.poll)
        except Exception as e:                                    # noqa: BLE001
            c.log(f"workstation check unavailable ({type(e).__name__}: {e}); running every project")
        if a.telemetry:
            import threading
            bridge = _bridge(c, a)
            if bridge is None:
                s.release_owner(me)
                return 2
            threading.Thread(target=bridge.run, daemon=True, name="telemetry-bridge").start()
        # v0.181.372: an update that an older Foundry Client runs restarts this process on the new
        # release first: the client's systemd unit gets the rules its own restart needs next
        try:
            from foundry_client import autostart
            if autostart.renew_from_inside():
                c.log("the Foundry Client's systemd unit has this release's restart rules now")
        except Exception as e:                                    # noqa: BLE001
            c.log(f"could not renew the Foundry Client's systemd unit: {type(e).__name__}: {e}")
        life = None
        try:
            # inside the try: the owner record is released even if the process
            # files cannot be written
            life = _ProcessFiles(_state_dir(a), c, owner=me)
            from .selfheal import note_version
            note_version(c)              # when this release was first seen on this store
            c.after_tick.append(life.tick)
            c.run(poll_seconds=a.poll, max_ticks=a.max_ticks, until_settled=a.until_settled,
                  owner=me)
        except KeyboardInterrupt:
            print("stopped (state is saved; run again to resume)")
        except OwnerLost as e:
            print(f"stopped: {e}", file=sys.stderr)
            return 3
        except _StopRequested:
            print("stopped at a tick boundary on the supervisor's stop request "
                  "(state is saved)")
        finally:
            if bridge is not None:
                bridge.stop()
            from . import lane_tunnel
            lane_tunnel.MANAGER.stop()           # no ssh of this process outlives it
            s.release_owner(me)
            if life is not None:
                life.close()
        return 0
    if a.cmd == "bridge":
        br = _bridge(c, a)
        if br is None:
            return 2
        if a.once:
            print(json.dumps(br.step()))
            return 0
        print(f"telemetry bridge {br.source_id}: {', '.join(sorted(br.projects))} -> "
              f"{br.foundry.url} (read-only; Ctrl+C stops it)", flush=True)
        try:
            br.run()
        except KeyboardInterrupt:
            br.stop()
        return 0
    if a.cmd == "pause":
        c.pause(a.project, a.task, a.reason, owner=a.owner, minutes=a.minutes)
    elif a.cmd == "resume":
        c.resume(a.project, a.task)
    elif a.cmd == "cancel":
        from . import progress_limits
        progress_limits.owner_only(c, a.project, a.task)
        c.cancel(a.project, a.task, a.reason)
    elif a.cmd == "studio-reserve":
        from . import studio_reserve
        r = studio_reserve.reserve(c, a.project, a.minutes, a.reason, a.by)
        print(f"{studio_reserve.note(r)}; held: {', '.join(r['held']) or 'none'}")
        return 0
    elif a.cmd == "studio-release":
        from . import studio_reserve
        had = studio_reserve.release(c, a.project, a.by)
        print("released" if had else "no reservation was active")
        return 0
    elif a.cmd == "pause-project":
        s.set_project_paused(a.project, True, a.note)
    elif a.cmd == "resume-project":
        s.set_project_paused(a.project, False)
    elif a.cmd == "unblock":
        from . import progress_limits
        progress_limits.owner_only(c, a.project, a.task)
        c.unblock(a.project, a.task, a.resolution, reset_attempts=a.reset_attempts)
    elif a.cmd == "extend-time":
        print(json.dumps(c.extend_time(a.project, a.task, a.minutes, actor=a.by, note=a.note),
                         sort_keys=True))
    elif a.cmd == "approve":
        print(c.approve_human(a.project, a.task, a.kind, a.by, a.note))
    elif a.cmd == "reject":
        c.reject_human(a.project, a.task, a.finding, a.by)
    elif a.cmd == "answer":
        c.answer(a.project, a.task, [[" ".join(a.text)]])
    elif a.cmd == "decision":
        out = c.decision_reevaluate(a.decision_id, a.by, a.reason, dry_run=a.dry_run)
        print(json.dumps(out, indent=1, default=str)[:6000])
        return 0
    elif a.cmd == "history":
        for h in s.history(a.project, a.task):
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(h['ts']))} "
                  f"{h['from_state'] or '-':>16} -> {h['to_state']:<16} [{h['actor']}] "
                  f"{json.dumps(h['evidence'], default=str)[:300]}")
        return 0
    elif a.cmd == "reviews":
        for r in s.reviews(a.project, a.task):
            print(json.dumps({k: r[k] for k in ("review_id", "reviewed_sha", "role", "persona",
                                                "verdict", "valid", "error")}, default=str))
            if r["valid"]:
                print(json.dumps(r["result"], indent=2)[:4000])
        return 0
    elif a.cmd == "frontier":
        if a.action == "request":
            if not a.reason:
                print("error: --reason is required (why local reasoning is the bottleneck)",
                      file=sys.stderr)
                return 2
            try:
                ph = c.frontier.request(a.project, a.task, a.by, a.reason)
            except ValueError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 2
            print(f"requested {ph['phase_id']}: starts at the primary's next idle safe point")
        elif a.action == "return":
            ph = c.frontier.request_return(a.project, a.task, a.by)
            print("no live phase" if ph is None else f"{ph['phase_id']}: {ph['state']} "
                                                    f"(an active phase returns at the next idle point)")
        for ph in c.frontier.phases(a.project, a.task):
            print(json.dumps({k: ph[k] for k in ("phase_id", "state", "persona", "turns",
                                                 "verified_model", "head", "end_reason")},
                             default=str))
        return 0
    elif a.cmd == "kilo-config":
        return _kilo_config(c, a)
    elif a.cmd == "agent-config":
        return _agent_config(c, a)
    elif a.cmd == "config-pull":
        from .config_pull import ConfigPuller
        cp = ConfigPuller(c, log=c.log)
        for pid in sorted(c.projects):
            if a.project and pid != a.project:
                continue
            if not cp.enabled(pid):
                print(f"{pid}: config pull off (no [foundry] url, or [config_pull] enabled = false)")
                continue
            print(f"{pid}: {cp.sync(pid, force=True)}")
        return 0
    elif a.cmd == "events":
        for e in reversed(s.events(a.project or None, 60)):
            print(f"{time.strftime('%H:%M:%S', time.localtime(e['ts']))} {e['project_id']}/"
                  f"{e['task_id'] or '-'} {e['kind']} {e['state'] or ''} "
                  f"{json.dumps(e['detail'], default=str)[:200]}")
        return 0
    t = s.task(a.project, a.task) if hasattr(a, "task") else None
    if t:
        print(_fmt_task(t))
    return 0
