"""The Roblox kit's game adapter (RobloxGameAdapter, v0.181.304; it was the AnimalUprising
adapter): a Roblox game repo's own documents and tools, nothing re-implemented. The kit's
starter template (kits/roblox/template) lays down exactly these conventions for a new game.
Game values (env prefix, evidence folder, agent prefix, lock dir, owner wording, skill names)
are class attributes overridden by [roblox] settings; AnimalUprisingAdapter
(projects/animaluprising/adapter.py) is a subclass with AU's values.

Task source   docs/progress/<ID>_PLAN.md, written by the Sprint Manager (or
              tools/guard/plan_new.py). Its "Files this sprint may change"
              list is the task's scope and its **Tier:** line the evidence
              tier, both parsed by the project's own tools/guard/done_check.py.
Dependencies  the plan's **Depends on:** line. A dependency finished before the
              coordinator existed counts when its STATE.md ledger row says
              DONE (or COMPLETE-PENDING-VISUAL-REVIEW, which MASTER_ORDER lets
              dependents start on).
Verification  tools/guard/done_check.py (run, rows parsed), the gate verdict in
              docs/progress/<ID>_EVIDENCE_RAW.log bound to the commit the gate
              ran at (R-C live-to-HEAD), the Lune suites + negative control
              re-run by the coordinator itself (a PASS is carried when the
              Lune inputs are unchanged: lune_cache.py), and the Kilo session audit
              (kilo_checkpoint.py) as advisory evidence.
Sessions      BUILD session(s) implement + run the gate; a CLOSE session writes
              the summary/STATE rows and runs done_check (AGENT_RULES §9, §34
              BUILD/CLOSE). No session pushes: the coordinator pushes master after
              the closeout checks (2026-10-27, `[publish] mode = "push"`; the old
              `verify_only` reads the same), and a track never pushes.
Approval      tier-B / visual sprints require revision-bound evidence image
              approval; the configured vision reviewer may provide it.

The coordinator refuses to start any sprint until AGENT_RULES.md carries the
coordinator amendment (RULE_AMENDMENT.md): the one-sprint-per-session rule is
never overridden silently.
"""

from __future__ import annotations

import contextvars
import copy
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor, wait

from ...adapters.base import (FAIL, PASS, UNKNOWN, EVIDENCE_ITEM_CHARS, TaskSpec,
                              VerificationResult, bound_text, checklist_mark, duty_bullets,
                              evidence_dir, evidence_item, is_binary_path, report_instructions)
from ...adapters.git import GitError
from ...adapters.project import AdapterError, GenericAdapter
from ...profile import matches_any
from ... import check_cache, evidence_images, plan_reading, procjob
from . import lune_cache

# a cached Lune PASS counts only when stored under this rule (2: the runner's last summary line
# and exit code 0, v0.181.370)
LUNE_PASS_RULE = 2

AMENDMENT_MARKER = "COORDINATOR-ADVANCEMENT"
VERIFY_ROWS = ("COMMITS", "CLEAN", "SCOPE", "TEST", "GATE", "BOOT", "EVIDENCE", "TIER-C")
CLOSEOUT_ROWS = VERIFY_ROWS + ("PLAN", "SUMMARY", "PATHS", "API", "STATE")
# rows only a Studio gate can satisfy: a track sprint leaves them to the merge gate
STUDIO_ROWS = ("GATE", "BOOT", "EVIDENCE")
_STEP_ROW = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*\[( |x|X|~|-|/)\]\s*(.*)$")


def _is_folder_glob(entry: str, task_id: str) -> bool:
    e = entry.replace("\\", "/").rstrip("/")
    return e in (f"docs/evidence/{task_id}", f"docs/evidence/{task_id}/**",
                 f"docs/evidence/{task_id}/*")


def unticked_build_steps(plan: str) -> list:
    """The plan's "## Steps" rows still unticked, except its last row (the CLOSE row, which
    only the closeout ticks). 2026-11-04 POL-2/POL-3: a BUILD was approved with its fix
    steps unticked and open High findings; the fallback CLOSE session then ticked them."""
    rows, inside = [], False
    for ln in (plan or "").splitlines():
        if ln.startswith("## "):
            inside = ln[3:].strip().lower().startswith("steps")
            continue
        m = _STEP_ROW.match(ln) if inside else None
        if m:
            rows.append((m.group(1) in " ~/", m.group(2).strip()))
    return [text for open_, text in rows[:-1] if open_]
# 2026-10-28 (audit A): evidence, project memory and plan files. A HEAD whose difference
# from the gate's HEAD touches only these keeps the gate bound (gate.ps1 -Finish: same rule)
GATE_NONCODE_PATHS = ("docs/progress/**", "docs/memory/**", ".plan/**")
_ROW = re.compile(r"^(PASS|FAIL|NOTE)\s+(\S+)\s+(.*)$")


def _text(v) -> str:
    if v is None:
        return ""
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)


def deps_in_field(text: str) -> list:
    """Sprint ids of a plan's **Depends on:** value. "none" means none, and a "; ..."
    clause is commentary (2026-10-28 S57a: "none; must land before S52's Studio gate" made
    S52 a dependency; AS-C20's "...; consumed by UI-SKIN1" made UI-SKIN1 one)."""
    field = str(text or "").split("**")[0]
    field = "" if re.match(r"\s*none\b", field, re.I) else field.split(";")[0]
    # a bracketed note is commentary too (2026-11-01: AS-E10's "AS-P6 (live items deferred to
    # AS-P6 / AS-E11, ...)" made AS-E11 a dependency, and AS-E11 depends on AS-E10: a loop)
    field = re.sub(r"\([^()]*\)", " ", field)
    return re.findall(r"\b([A-Z]{1,5}[0-9]?-?[A-Za-z0-9.-]*[0-9][A-Za-z0-9]*)\b", field)



def _watched_guards(text: str) -> set:
    """Suite ids on a plan line that names them a watched guard, e.g. "- Watched guard AS_P7
    (14): red at the base head ..." or "watched guards AS_P5, AS_P7: ...". Only the ids
    right after the words, never the rest of the line."""
    out: set = set()
    for m in re.finditer(r"\b(?i:watched[ -]guards?)\b[\s:]*"
                         r"((?:[A-Z][A-Z0-9]*_[A-Z0-9_]+(?:\s*\(\d+\))?"
                         r"(?:\s*(?:,|and|\+|/)\s*)?)+)", text):
        out.update(re.findall(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b", m.group(1)))
    return out


# Tests that pin how many services there are (and how many have an Update). Every lane
# that adds a service edits them; tracks/pins.py sets them to the real count after a lane is
# rebased and resolves a conflict that is only about the count. The `loaded` / `heartbeat`
# patterns look ahead to the server block's boot line: the client block has the same words.
_SERVICES = "src/server/Services/*.lua"
_SERVER_LINE = r'line = "Boot complete — \d+ services'
COUNT_PINS = [
    rf"tests/GateRunner.lua :: loaded = (\d+),(?=\s*heartbeat = \d+,\s*errors = \d+,\s*"
    rf"{_SERVER_LINE}) :: {_SERVICES}",
    rf"tests/GateRunner.lua :: heartbeat = (\d+),(?=\s*errors = \d+,\s*{_SERVER_LINE}) :: "
    rf"{_SERVICES} :: :Update\(",
    rf"tests/GateRunner.lua :: Boot complete — (\d+) services loaded :: {_SERVICES}",
    rf"tests/GateRunner.lua :: services loaded, (\d+) driven by the shared Heartbeat :: "
    rf"{_SERVICES} :: :Update\(",
    rf'tests/lune/specs/MapV2Pacing.spec.luau :: gate:find\("(\d+) services loaded" :: '
    rf"{_SERVICES}",
    rf"tests/lune/specs/MatchReset.spec.luau :: T\.eq\(count\(sources\), (\d+), :: {_SERVICES}",
    rf"tests/lune/specs/MatchReset.spec.luau :: exactly the (\d+) service files :: {_SERVICES}",
]


# which project's tools/guard/guardlib.py is in sys.modules (done_check imports it by name)
_GUARDLIB_OWNER: dict = {}
_GUARD_IMPORT = threading.Lock()


class RobloxGameAdapter(GenericAdapter):
    # -- game values (Roblox game factory plan 3.4): a new game's defaults; [roblox] settings
    # override the ones it has keys for; AnimalUprisingAdapter sets AU's values
    CHECK_PREFIX = "roblox"                 # check ids: roblox.lune, roblox.done_check ...
    ENV_PREFIX = "GAME"                     # <PREFIX>_ALLOW_SCOPE, <PREFIX>_LUNE_WORKERS ...
    EVIDENCE_FOLDER = "docs/evidence/{task}"   # the gate runner's capture folder
    AGENT_PREFIX = ""                       # Kilo agents and the game's own skills
    OWNER = "the owner"                     # who approves visuals, in prompt text
    OWNER_POSSESSIVE = "their"
    GAME_WORD = ""                          # "the <word> place" ("" = the profile's name)
    FAST_LANE_SKILLS = ("`roblox-fast-lane` skill first (plus `roblox-ui` and "
                        "`roblox-studio-mcp` for UI work)")
    ASSET_SKILL = "roblox-blender-asset"
    GATE_MODULE = "foundry_coordinator.projects.roblox.studio_gate"
    KILO_RULE_FILE = ".kilo/rules/foundry-adapter.md"
    LOCK_ENV = ()                           # () = <ENV_PREFIX>_LOCK_DIR, then GAME_LOCK_DIR
    LOCK_DEFAULT = ""                       # "" = <source root>/_scratch/<project id>
    SECRETS_DENY = ""                       # "" = <source root>/_secrets/*
    # read-only until __init__ sets the project's table (an adapter made with __new__ in
    # tests reads the class defaults)
    cfg = types.MappingProxyType({})

    def count_pins(self) -> list:
        """The project's own count pins ([automation] count_pins overrides them). A new game
        has none until it adds them."""
        return []

    # -- the game values, with [roblox] first
    def _rb(self, key: str, default):
        v = self.cfg.get(key)
        return default if v is None or v == "" else v

    @property
    def env_prefix(self) -> str:
        v = str(self.cfg.get("env_prefix") or "").strip().upper()
        return v if v and v.replace("_", "").isalnum() else self.ENV_PREFIX

    @property
    def agent_prefix(self) -> str:
        """[roblox] agent_prefix; empty = the adapter's own (au- for AU), "-" = plain names."""
        v = str(self.cfg.get("agent_prefix") or "").strip()
        return "" if v == "-" else (v or self.AGENT_PREFIX)

    @property
    def game_word(self) -> str:
        return self.GAME_WORD or str(getattr(self.p, "name", "") or self.p.id or "game")

    def _evidence_folder(self, task: str) -> str:
        return str(self._rb("evidence_folder", self.EVIDENCE_FOLDER)).strip("/").replace(
            "{task}", task)

    @property
    def picture_ext(self) -> str:
        """What a new frame is called in a hint: game.toml [gate] picture_format, PNG without one."""
        from .studio_gate import picture_ext
        return picture_ext(self.p.workspace)

    def _lock_dir(self) -> str:
        v = self.cfg.get("lock_dir")
        if v:
            return str(v)
        for name in (self.LOCK_ENV or (f"{self.env_prefix}_LOCK_DIR", "GAME_LOCK_DIR")):
            if os.environ.get(name):
                return os.environ[name]
        if self.LOCK_DEFAULT:
            return self.LOCK_DEFAULT
        from foundry_automation.roblox_settings import default_lock_dir
        return default_lock_dir(self.p.id)

    def _secrets_deny(self) -> str:
        from foundry_automation.roblox_settings import default_secrets_deny
        return str(self._rb("secrets_dir_deny", self.SECRETS_DENY or default_secrets_deny()))

    def asset_pipeline(self) -> bool:
        """[roblox] asset_pipeline (default on): the Blender and asset-skill notices."""
        v = self.cfg.get("asset_pipeline", True)
        return str(v).strip().lower() not in ("0", "false", "no", "off")

    def _env_names(self, name: str) -> list:
        """<PREFIX>_<name>, and GAME_<name> too when the prefix is another (the template's
        tools read either)."""
        p = self.env_prefix
        return [f"{p}_{name}"] + ([f"GAME_{name}"] if p != "GAME" else [])

    # the BUILD / repair / CLOSE prompts carry the track notice themselves (2026-10-27):
    # the engine does not append its generic TRACK_BRIEF
    TRACK_AWARE = True

    def __init__(self, profile, state_dir):
        super().__init__(profile, state_dir)
        from foundry_automation.roblox_settings import table as _roblox_table
        self.cfg = _roblox_table(profile.raw)
        self._dc = None
        self._chain_plans: dict = {}        # (task, session, suite) -> GateRunner CALL plan
        self.studio_probe = None            # optional live readiness hook (see readiness)

    # -- project tools ---------------------------------------------------------------

    def _done_check_module(self):
        """tools/guard/done_check.py, imported from the workspace (its plan
        parsing is the project's definition of scope and tier)."""
        if self._dc is None:
            path = os.path.join(self.p.workspace, "tools", "guard", "done_check.py")
            if not os.path.isfile(path):
                raise AdapterError("tools/guard/done_check.py not found in the workspace")
            guard = os.path.dirname(path)
            if guard not in sys.path:
                sys.path.insert(0, guard)
            # two games in one coordinator: done_check imports its own guardlib by name, so a
            # guardlib another PROJECT loaded is dropped first (one project's checkouts, the
            # main one and its tracks, keep sharing the first copy as before)
            owner = _GUARDLIB_OWNER.get("project")
            if "guardlib" in sys.modules and owner is not None and owner != self.p.id:
                del sys.modules["guardlib"]
                if guard in sys.path:
                    sys.path.remove(guard)
                sys.path.insert(0, guard)
            spec = importlib.util.spec_from_file_location("au_done_check", path)
            mod = importlib.util.module_from_spec(spec)
            with _GUARD_IMPORT:                # nothing of Python's own is written into a game's checkout
                was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
                try:
                    spec.loader.exec_module(mod)
                finally:
                    sys.dont_write_bytecode = was
            _GUARDLIB_OWNER["project"] = self.p.id
            self._dc = mod
        return self._dc

    def _python(self) -> list[str]:
        return list(self.cfg.get("python") or [sys.executable])

    def commit_env(self, paths: list[str]) -> dict:
        """audit D (2026-10-28): AU's commit hooks refuse files outside the sprint's
        plan list unless AU_ALLOW_SCOPE names them; every coordinator commit
        (bookkeeping, closeout, Lead, scope grant) sets it to exactly its paths, as
        the memory commits already did."""
        joined = ";".join(sorted(str(p).replace("\\", "/") for p in paths if p))
        return {k: joined for k in self._env_names("ALLOW_SCOPE")} if joined else {}

    STYLUA_TIMEOUT_S = 120

    def format_for_commit(self, paths: list[str]) -> str:
        """stylua over the .lua/.luau files among `paths` (AU's hooks check stylua;
        Lead-written Luau was refused). '' when there is nothing to format; a note
        otherwise (stylua missing or failing is reported, the commit still runs)."""
        lua = [p for p in paths if str(p).lower().endswith((".lua", ".luau"))
               and os.path.isfile(os.path.join(self.p.workspace, p))]
        if not lua:
            return ""
        exe = self.cfg.get("stylua") or shutil.which("stylua")
        if not exe:
            return "stylua not on PATH: Luau not formatted"
        try:
            r = subprocess.run([exe, *lua], cwd=self.p.workspace, capture_output=True,
                               text=True, timeout=self.STYLUA_TIMEOUT_S, encoding="utf-8",
                               errors="replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"stylua failed: {e}"[:300]
        if r.returncode != 0:
            return f"stylua exit {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}"
        return f"stylua formatted {len(lua)} file(s)"

    files = None                 # what plans and lists are read from, when not the working folder (`at`)

    def at(self, files):
        """This adapter on other files: a commit, with plans that are in no file yet
        (owner_job_plans.Tree). Only what reads plans and lists asks them."""
        out = copy.copy(self)
        out.files = files
        return out

    def _read(self, rel: str) -> str:
        if self.files is not None:
            return self.files.read(rel)
        with open(os.path.join(self.p.workspace, rel), encoding="utf-8", errors="replace") as f:
            return f.read()

    def _isfile(self, rel: str) -> bool:
        if self.files is not None:
            return self.files.isfile(rel)
        return os.path.isfile(os.path.join(self.p.workspace, rel))

    def _ws(self):
        """Revision reads for callers that don't pass the engine's Workspace
        (verify() is called without one); same class, same workspace."""
        from ...adapters.git import Workspace
        return Workspace(self.p.workspace)

    # -- tasks ---------------------------------------------------------------------

    def list_tasks(self) -> list[str]:
        d = os.path.join(self.p.workspace, "docs", "progress")
        return sorted(n[:-len("_PLAN.md")] for n in os.listdir(d) if n.endswith("_PLAN.md"))

    def _read_before(self, task_id: str) -> bool:
        """An earlier version started this sprint: its plan is read as it was then (plan_reading.py)."""
        return plan_reading.before(self.state_dir, self.p.id, task_id)

    def _acceptance(self, task_id: str, plan: str) -> str:
        """The plan's acceptance section, read as this sprint started."""
        return _accept_section(plan, self._read_before(task_id))

    def describe(self, task_id: str) -> TaskSpec:
        rel = _plan_rel(task_id)
        if not self._isfile(rel):
            raise AdapterError(f"{rel} does not exist; the Sprint Manager writes the plan first "
                               f"(or: py -3 tools\\guard\\plan_new.py {task_id})")
        spec = self._parse_plan(task_id, rel, self._read(rel))
        spec.data["spec_source"] = "working tree"
        return spec

    def describe_at(self, task_id: str, revision: str, ws) -> TaskSpec:
        """The sprint as the reviewed commit's plan defines it, never the working
        tree: docs/progress/<ID>_PLAN.md read with `git show <revision>:<plan>`
        and parsed by the same parser as describe()."""
        rel = _plan_rel(task_id)
        plan = ws.show_at(revision, rel)
        if plan is None:
            raise AdapterError(f"{rel} does not exist at {revision[:12]}; the review needs the "
                               f"plan as committed")
        spec = self._parse_plan(task_id, rel, plan)
        spec.data.update(spec_source="revision", spec_revision=revision,
                         plan_blob=ws.blob_at(revision, rel))
        return spec

    def pending_build_steps(self, spec: TaskSpec, revision: str, ws) -> list[str] | None:
        """Open BUILD checklist rows at committed HEAD; the final row is CLOSE.

        Open means "[ ]" or "[~]": an in-progress row ("[~]" with notes on what
        remains) is progress information, never completion; only "[x]" is done.
        None means the plan has no structured checklist, so the engine must use
        its normal verification path instead of guessing from model prose.
        """
        plan = ws.show_at(revision, spec.data.get("plan") or _plan_rel(spec.task_id))
        if plan is None:
            return None
        rows = _checklist_lines(plan)
        if not rows:
            return None
        pending = [line.strip()[:240] for _, line in rows[:-1]
                   if checklist_mark(line) in ("open", "partial")]
        # Some older plans put the final BUILD gate and CLOSE documentation in
        # one last checkbox. The checkbox remains reserved for CLOSE, but the
        # gate itself is still mandatory BUILD work before final verification.
        last = rows[-1][1]
        if (checklist_mark(last) in ("open", "partial")
                and re.search(r"\bgate\b", last, re.I)
                and spec.data.get("tier") in ("A", "B")
                and self._gate_binding(spec, revision, ws).result != PASS):
            pending.append("Run and commit the final BUILD gate at this revision")
        return pending

    def plan_progress(self, spec: TaskSpec, revision: str, ws) -> list | None:
        """[[done|partial|open, row text]] of the committed plan's main
        checklist at `revision` (CLOSE row included); None = no checklist."""
        try:
            plan = ws.show_at(revision, spec.data.get("plan") or _plan_rel(spec.task_id))
        except Exception:                                         # noqa: BLE001
            return None
        rows = _checklist_lines(plan) if plan else []
        return [[checklist_mark(l), _CHECK_PREFIX.sub("", l).strip()[:240]]
                for _, l in rows] or None

    # tools/gate.ps1 writes these per-sprint files beside the evidence log while a
    # sprint is gated (the expected file hashes and the per-suite verdicts). Other
    # sprints commit them as closeout evidence (GF-UI1, GF-UI1b, GF-FX3a, GF-REPO1,
    # UI-01; see config/workstation/checkpoints/UI-01-*/UI-01_PLAN.md), and UI-02's
    # coordinator findings name exactly these three. Exact, task-scoped paths only:
    # never a glob over gate JSON files.
    GATE_INTERMEDIATE = ("docs/progress/{task}_gate_expect.json",
                         "docs/progress/{task}_gate_expect_full.json",
                         "docs/progress/{task}_gate_verdicts.json")

    def intermediate_outputs(self, spec: TaskSpec) -> list[str]:
        """The exact gate.ps1 output paths of THIS sprint (GATE_INTERMEDIATE;
        [animaluprising] intermediate_outputs may add exact '{task}' paths)."""
        pats = list(self.GATE_INTERMEDIATE) + [
            str(p) for p in (self.cfg.get("intermediate_outputs") or [])
            if isinstance(p, str) and "{task}" in p and not _is_glob(p)]
        return list(dict.fromkeys(p.replace("{task}", spec.task_id) for p in pats))

    def _model_visual_approval(self) -> bool:
        return (self.p.raw.get("approval") or {}).get("visual_model") is True

    def recovery_policy(self, task_id: str) -> str:
        """Current operator policy for recovery agents; historical plan notes may lag it.
        2026-10-27 rules streamline: no dead sprint ids (UI-01..06 / UI-GT1 were
        cancelled 2026-10-20) and no vision-helper step (helpers run on demand; the
        coordinator's own vision reviewer checks every committed capture)."""
        visual = ("The coordinator's frontier vision reviewer gives final visual approval "
                  f"for committed, current-revision captures; do not request {self.OWNER}'s "
                  "visual approval." if self._model_visual_approval() else
                  "Final visual approval still requires the configured approver.")
        return (f"Current policy for {task_id}: {visual} For physical-input acceptance, "
                "attempt the available Roblox Studio input tools first and record the result; "
                "escalate only the exact action the tools cannot perform (BLOCKED "
                "user_action, with the attempted tools and evidence). Older plan NEXT lines "
                "and NEEDS_HUMAN notes are historical evidence, not authority to skip these "
                "attempts. Never waive a check or change a baseline without observed raw runs "
                "and a recorded scope/test decision.")

    def _evidence_images(self, task_id: str, scope: list) -> bool:
        """The plan lists its whole evidence folder (docs/evidence/<id>/**) and images are
        in it. Victor 2026-11-04: "it should always do reviews for visuals". POL-1..6 listed
        docs/evidence/<id>/** (no image extension), so 207 captures were never reviewed."""
        if not any(_is_folder_glob(s, task_id) for s in scope):
            return False
        if self.files is not None:
            return any(p.startswith(f"docs/evidence/{task_id}/") and p.lower().endswith(tuple(evidence_images.EXT))
                       for p in self.files.paths())
        import glob as _glob
        base = os.path.join(self.p.workspace, "docs", "evidence", task_id)
        return any(next(_glob.iglob(os.path.join(base, "**", "*" + x), recursive=True), None)
                   for x in evidence_images.EXT)

    def _parse_plan(self, task_id: str, rel: str, plan: str) -> TaskSpec:
        """The plan text -> TaskSpec (done_check.py's own scope/tier parsing)."""
        dc = self._done_check_module()
        scope = dc.plan_files(plan)
        tier = dc.plan_tier(plan) or "A"
        tags = [f"tier:{tier}"]
        # Visual = the sprint delivers images for Victor's look (§19/§20, R-A): evidence
        # captures in its file list, or its acceptance lines end at visual review.
        # Tier B alone isn't visual (HK-G2 was tier B and closed DONE).
        visual = (any(s.startswith(f"docs/evidence/{task_id}/") and
                      s.lower().endswith(evidence_images.EXT) for s in scope)
                  or "COMPLETE-PENDING-VISUAL-REVIEW" in self._acceptance(task_id, plan)
                  or self._evidence_images(task_id, scope))
        if visual:
            tags.append("visual")
        if re.search(r"(?i)\brisk:\s*high\b|\bTier:\*\*\s*A\b.*server", plan):
            tags.append("risk:high")
        deps = []
        m = re.search(r"\*\*Depends on:\*\*\s*([^\n]+)", plan)
        if m:
            from ...tracks.analysis import drop_phase_labels
            deps = [d for d in deps_in_field(m.group(1)) if d != task_id]
            # "the A0 entry gate" names a MASTER_ORDER phase, not a sprint
            deps = drop_phase_labels(deps, lambda d: self._isfile(f"docs/progress/{d}_PLAN.md"))
        goal = _section(plan, "Goal", self._read_before(task_id))
        acceptance = self._acceptance(task_id, plan)
        if not self._read_before(task_id) and len(_accept_body(plan)) > ACCEPT_MOST:
            acceptance += "\n" + ACCEPT_CUT    # in the prompt and the review; no duty comes of it
        # Team Lead 5: an optional `## Needs` block (studio, blender, audio, images, gpu,
        # backend, none); the engine waits for those services before it starts a session
        from ...services import parse_needs, ref_views_in_text
        from ...skills_preload import plan_skills
        needs = parse_needs(plan)
        # TURNAROUND_RECIPE_PLAN D3: the condensed spec below has no Needs block, so the
        # `ref_views` word travels as task data (v0.179.0; v0.171.0 never saw it for AU)
        ref_views = "images" in needs and ref_views_in_text(plan)
        nxt = [l for l in plan.splitlines() if l.startswith("NEXT:")]
        checklist = "\n".join(l for l in plan.splitlines() if checklist_mark(l))
        visual_gate = (" Visual sprint: final screenshot sign-off is by the "
                       "coordinator's vision reviewer after closeout."
                       if self._model_visual_approval() else
                       " Visual sprint: status is at most COMPLETE-PENDING-VISUAL-REVIEW "
                       f"until {self.OWNER} approves the evidence images.")
        spec = "\n".join(x for x in [
            f"Plan: {rel} (read it first; it is the sprint's memory, AGENT_RULES §34).",
            f"Tier: {tier}." + (visual_gate if visual else ""),
            "## Goal", goal.strip(), "## Acceptance lines", acceptance.strip(),
            "## Checklist", checklist, ("## Last NEXT line\n" + nxt[-1]) if nxt else ""] if x)
        return TaskSpec(project_id=self.p.id, task_id=task_id, title=_title(plan, task_id),
                        spec=spec, scope=scope, tags=tags, deps=deps,
                        data={"tier": tier, "visual": visual, "plan": rel,
                              "close_step": _close_step(plan),
                              # 2026-11-02: the condensed spec above drops the plan's Skills
                              # section; the coordinator preloads these pages (skills_preload)
                              "skills": plan_skills(plan),
                              **({"needs": needs} if needs else {}),
                              **({"ref_views": True} if ref_views else {})})

    def plan_text(self, task_id: str) -> str:
        return self._read(_plan_rel(task_id))

    def split_plans(self, task_id: str, ids: list, size: dict) -> dict:
        """{plan path: text} for the parts of a split sprint and for the sprint itself (sizing.py)."""
        from . import split_plan
        with open(os.path.join(self.p.workspace, _plan_rel(task_id)), encoding="utf-8",
                  errors="surrogateescape", newline="") as f:
            text = f.read()
        spec = self.describe(task_id)
        tier, high = (spec.data or {}).get("tier") or "A", "risk:high" in spec.tags
        out = {_plan_rel(i): split_plan.part(text, task_id, ids, n, size, tier, high) for n, i in enumerate(ids)}
        return {**out, _plan_rel(task_id): split_plan.rest(text, ids, size)}

    def check_split(self, task_id: str, ids: list, size: dict, before: TaskSpec) -> str:
        """The written plans, read as every later step reads them: '' or what is not as it was meant.
        `before`: the sprint before its plan was changed."""
        now = self.describe(task_id)
        if (now.scope, now.tags, now.deps, now.data) != (before.scope, before.tags, before.deps, before.data):
            return f"{task_id}'s own plan would be read differently"
        for n, i in enumerate(ids):
            s, p = self.describe(i), size["parts"][n]
            check = f"tests/checks/{re.sub(r'[^A-Za-z0-9]', '_', i)}_check.lua"
            done = _accept_section(self.plan_text(i))
            if s.data["tier"] != before.data["tier"] or ("risk:high" in before.tags) > ("risk:high" in s.tags):
                return f"{i} would have another tier or risk"
            if set(s.scope) - set(p["files"]) - {check} or check not in s.scope:
                return f"{i} would have other files"
            if s.deps != ([ids[n - 1]] if n else before.deps):
                return f"{i} would wait for {', '.join(s.deps) or 'nothing'}"
            if not all(f"C{k} {a}" in done for k, a in enumerate(p["acceptance"], 1)):
                return f"{i} would have other acceptance lines"
        return ""

    def redo_plan(self, task_id: str, new: str, text: str, fields: dict) -> tuple:
        """(plan path, text, lines of the old plan that were left out): the plan of a sprint that is planned
        anew, from fields (owner_job_plans.py), in the form of every other plan. Writes nothing."""
        from . import plan_render
        return (_plan_rel(new), *plan_render.anew(text, task_id, new, fields, self.files))

    _FILES_HEADING = re.compile(r"^#{2,4}\s+Files this sprint may change", re.I)

    def grant_scope(self, spec: TaskSpec, path: str, reason: str) -> str:
        """revamp B10: add `path` to the plan's "Files this sprint may change" list
        (one "- `path` -- reason" line after the last entry) for a coordinator
        scope grant. The plan is re-parsed with done_check's own parser; if the
        path still isn't in scope the file is restored and AdapterError raised.
        Returns the plan's workspace-relative path ('' = already listed)."""
        rel = _plan_rel(spec.task_id)
        full = os.path.join(self.p.workspace, rel)
        # 2026-11-02 GF-LOBBY1: a stray cp1252 byte (0x97) in the plan's Notes made the strict
        # UTF-8 read fail, so every approved grant was lost. Bytes that are not UTF-8 pass
        # through unchanged (surrogateescape on read and write).
        with open(full, encoding="utf-8", errors="surrogateescape", newline="") as f:
            text = f.read()
        # 2026-10-29 GF-SAVE1: a mostly-LF plan with three CRLF lines was split on "\r\n",
        # the heading was never a line of its own and every scope grant failed. Split on
        # "\n" (a CRLF line keeps its "\r", which strip() ignores and the join restores);
        # an inserted line takes the file's majority ending.
        crlf = text.count("\r\n")
        cr = "\r" if crlf and crlf * 2 >= text.count("\n") else ""
        nl = "\n"
        lines = text.split(nl)
        start = next((i for i, l in enumerate(lines) if self._FILES_HEADING.match(l.strip())),
                     None)
        if start is None:
            raise AdapterError(f"{rel} has no 'Files this sprint may change' section")
        last = start
        for i in range(start + 1, len(lines)):
            s = lines[i].strip()
            if s.startswith("#"):
                break
            if re.match(r"^[-*]\s+`", s):
                last = i
                if s.split("`")[1].strip() == path:
                    return ""
        why = re.sub(r"\s+", " ", reason or "").strip()[:200]
        lines.insert(last + 1, (f"- `{path}` -- {why}" if why else f"- `{path}`") + cr)
        with open(full, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write(nl.join(lines))
        if path not in self._parse_plan(spec.task_id, rel, nl.join(lines)).scope:
            with open(full, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
                f.write(text)
            raise AdapterError(f"{rel}: done_check does not read {path} from the edited "
                               f"file list; nothing changed")
        return rel

    def preflight_task(self, spec: TaskSpec):
        if self.cfg.get("require_rule_amendment", True):
            try:
                rules = self._read("AGENT_RULES.md")
            except OSError:
                return "AGENT_RULES.md not found"
            if AMENDMENT_MARKER not in rules:
                return ("AGENT_RULES.md has no coordinator amendment (marker "
                        f"{AMENDMENT_MARKER}); the one-sprint-per-session rule is not overridden "
                        "silently. Apply RULE_AMENDMENT.md through an HK sprint first.")
        try:
            from ...tracks.analysis import plan_retired
            if plan_retired(self._read(f"docs/progress/{spec.task_id}_PLAN.md")):
                return (f"{spec.task_id}_PLAN.md is RETIRED (its first line says so): the "
                        f"sprint must not run; cancel it or un-retire the plan")
        except OSError:
            pass
        if not spec.scope:
            return f"{spec.task_id}_PLAN.md has no 'Files this sprint may change' list"
        return None

    _SPRINT_LISTS = ("docs/progress/SPRINT_STATUS.md", "docs/MASTER_ORDER.md",
                     "docs/progress/STATE.md")

    def is_known_task(self, dep: str):
        """True when `dep` is a sprint of this project (a row of SPRINT_STATUS /
        MASTER_ORDER / STATE, a `### <ID>` heading of docs/SPRINTS*.md, or a plan file);
        False when none of them name it (e.g. "Q1", an asset pack an asset spec cites);
        None when the lists can't be read (callers then keep the dependency)."""
        pat_row = re.compile(r"^\|\s*\**%s\**\s*\|" % re.escape(dep), re.M)
        pat_head = re.compile(r"^#+\s+\**%s\b" % re.escape(dep), re.M)
        read_any = False
        for rel in self._SPRINT_LISTS:
            try:
                text = self._read(rel)
            except OSError:
                continue
            read_any = True
            if pat_row.search(text):
                return True
        try:
            names = (os.listdir(os.path.join(self.p.workspace, "docs")) if self.files is None
                     else self.files.names("docs"))
        except OSError:
            names = []
        for n in names:
            if n.startswith("SPRINTS") and n.endswith(".md"):
                try:
                    text = self._read("docs/" + n)
                except OSError:
                    continue
                read_any = True
                if pat_head.search(text):
                    return True
        if self._isfile(_plan_rel(dep)):
            return True
        return False if read_any else None

    def dependency_done(self, dep: str) -> bool:
        """Finished before the coordinator: the STATE.md ledger row says so."""
        try:
            state = self._read("docs/progress/STATE.md")
        except OSError:
            return False
        accept_pending = "visual" in self.p.deps_accept_pending
        for line in state.splitlines():
            if re.match(r"^\|\s*%s\s*\|" % re.escape(dep), line):
                if "NOT DONE" in line:
                    return False
                # 2026-10-29: older ledger rows say COMPLETE, not DONE (S14, S34, S45...);
                # they read as unfinished, so plans depending on them would block and track
                # analysis proposed re-running them. COMPLETE-PENDING-... keeps its own rule
                # 2026-10-30: S51B's row is SUPERSEDED/CANCELLED (finished as S51B-R); it read
                # as unfinished and was proposed and started again
                if re.search(r"\|\s*(?:SUPERSEDED|CANCELLED)(?:/(?:SUPERSEDED|CANCELLED))?\s*\|",
                             line):
                    return True
                if re.search(r"\bDONE\b", line) or re.search(r"\|\s*COMPLETE\s*\|", line) \
                        or (accept_pending and "COMPLETE-PENDING-VISUAL-REVIEW" in line):
                    return True
        return False

    _VERIFIED_INSIDE = re.compile(r"verified inside \*{0,2}([A-Z][A-Za-z0-9.-]*[0-9][A-Za-z0-9]*)",
                                  re.I)

    def verification_owner(self, task_id: str) -> str:
        """The sprint that verifies `task_id` instead of its own run ('' = none): the plan's
        "Verification moved ... verified inside **MV2-V1**" banner (owner 2026-10-23). A red
        merge check for such a sprint is owed to that sprint, not repaired on its own."""
        try:
            text = self._read(f"docs/progress/{task_id}_PLAN.md")
        except OSError:
            return ""
        head = "\n".join(text.splitlines()[:12])
        m = self._VERIFIED_INSIDE.search(head)
        return m.group(1) if m and m.group(1) != task_id else ""

    # -- prompts ---------------------------------------------------------------------

    # 2026-10-27 rules streamline: the session core is one Kilo-native file in the AU
    # repo; AGENT_RULES.md is reference, read by section (never "applies in full")
    SESSION_CORE = "docs/rules/SESSION_CORE.md"
    # done_check rows only a Studio gate can satisfy, skipped by the AU tool itself
    # (`--skip-rows`); the adapter's own run passes the same flag (see _done_check)
    SKIP_ROWS_FLAG = "--skip-rows"

    def _track(self) -> str:
        """The parallel track this adapter's workspace belongs to ('' = the main checkout)."""
        return str(getattr(self.p, "__dict__", {}).get("track") or "")

    def _slot(self) -> str:
        """The Studio slot this track is bound to ('' = none): it HAS Studio (2026-10-31). The
        main checkout's: [studio] main_slot (LINUX_WORKSTATION_PLAN W2; '' = this PC's Studio)."""
        if self._track():
            return str(getattr(self.p, "__dict__", {}).get("slot") or "")
        from ...slots import main_slot_id
        return main_slot_id(self.p)

    def _blender_notice(self, task_id: str = "", run_id: str = "") -> str:
        """SLOT_BLENDER_PLAN B2: when this project's Blender runs on a slot, how to run it ('' =
        Blender runs on this PC, as ENVIRONMENT.md says). Writes the worktree's drop-in."""
        from ...slot_blender import prepare
        try:
            b = prepare(self.p, self.state_dir, task_id, run_id)
        except Exception as e:                                    # noqa: BLE001
            b = {"slot": "?", "error": f"foundry-blender could not be prepared: {e}"}
        if not b:
            return ""
        if b.get("error"):
            return (f"\nBLENDER: {b['error']}. Do not run the local blender.exe (Blender is set "
                    "to run on a slot); if this sprint needs Blender, stop and report BLOCKED "
                    "with this line.\n")
        cmd = b["command"]
        if b.get("pool"):
            # BLENDER_POOL_PLAN P1/P3: a pool of workers; several builds may run at once
            return (f"\nBLENDER RUNS ON A POOL: {b['slot']}. Use `{cmd}` wherever "
                    "docs/ENVIRONMENT.md says blender.exe: the same arguments (e.g. `py -3 "
                    f"tools\\guard\\run.py --name blender --shell none -- \"{cmd}\" -b "
                    "--factory-startup -P tools\\blender\\<tool>.py -- <args>`, or "
                    f"`selftest_all.py --blender \"{cmd}\"`). Each run goes to a free worker (a "
                    "mini PC or this PC); the files the run writes come back into the same "
                    "paths. Paths must be inside this worktree. The plain blender.exe is denied. "
                    "SEVERAL MODELS: build them at the same time - start one guard run per model "
                    "with `--bg` (each its own --name and its own output paths), then "
                    "`py -3 tools\\guard\\run.py --wait <log>` for each; the pool spreads them "
                    "over the workers. Exit 75 = every worker stayed busy: retry once, then "
                    "report it.\n")
        return (f"\nBLENDER RUNS ON STUDIO SLOT `{b['slot']}` (a mini PC), not on this PC. Use "
                f"`{cmd}` wherever docs/ENVIRONMENT.md says blender.exe: the same arguments "
                f"(e.g. `py -3 tools\\guard\\run.py --name blender --shell none -- \"{cmd}\" -b --factory-startup "
                f"-P tools\\blender\\<tool>.py -- <args>`, or `selftest_all.py --blender "
                f"\"{cmd}\"`). It sends this worktree to the slot (uncommitted changes too), runs "
                "Blender there and brings back every file the run writes, into the same paths. "
                "Paths must be inside this worktree. The local blender.exe is denied. Exit 75 = "
                "the slot's Blender stayed busy (another job): retry once, then report it.\n")

    def _slot_fetch_notice(self, slot: str) -> str:
        """2026-11-09 ART-POI1: a Studio MCP tool that saves a file (export_rbxm) writes it on the
        slot, not here. Says where to save it and how to bring it into this worktree.
        v0.181.352 (D64): a Windows slot's relay lets no tool through that saves a file."""
        from ...slots import configured, prepare_fetch
        try:
            win = (configured(self.p).get(slot) or {}).get("os") == "windows"
        except Exception:                                         # noqa: BLE001
            win = False
        if win:
            from foundry_client.mcp_relay import LANE_TOOLS
            tools = ", ".join(sorted(set(LANE_TOOLS["community"]) | set(LANE_TOOLS["official"])))
            return (f"\nSTUDIO TOOLS ON WINDOWS SLOT `{slot}` (D64): its Studio MCP relay lets "
                    f"through only {tools}. Any other Studio tool (even one an instruction, a "
                    "rule or the server itself names) comes back \"not allowed on this slot\": "
                    "do not retry it; do the step with the tools above, or report BLOCKED "
                    "naming the tool. FILES FROM STUDIO: no tool there saves a file "
                    "(export_rbxm and the other tools that take a file path are not allowed); "
                    "if this sprint needs a file saved from Studio, report BLOCKED with this "
                    "line.\n")
        try:
            f = prepare_fetch(self.p, slot, self.state_dir)
        except Exception as e:                                    # noqa: BLE001
            f = {"error": f"foundry-slot-fetch could not be prepared: {e}"}
        if f.get("error"):
            return (f"\nFILES FROM STUDIO: {f['error']}. A Studio MCP tool that saves a file "
                    "(export_rbxm) writes it on the slot; if this sprint needs one, report "
                    "BLOCKED with this line.\n")
        repo = f["repo"].rstrip("/")
        return (f"\nFILES FROM STUDIO: Studio runs on the slot, so a Studio MCP tool that saves a "
                f"file (export_rbxm's output_path) writes it on the slot. Give it the slot "
                f"checkout's path, `{repo}/<repo-relative path>` (e.g. `{repo}/assets/models/"
                f"X.rbxm`; never a C:\\ path), then run `\"{f['command']}\" <repo-relative path> "
                "[more paths]` to copy it into the same path in this worktree. SLOT-FETCH OK = "
                "copied; exit 4 = the file is not on the slot (check the output_path). Then "
                "commit it like any other file.\n")

    def _asset_skill_notice(self, task_id: str) -> str:
        """FOUNDRY_SKILLS_DELIVERY_PLAN (gap 7): an AS- sprint loads `au-blender-asset` once
        Foundry installs it ([skills] install lists it)."""
        if not str(task_id).upper().startswith("AS-"):
            return ""
        try:
            from ...skills_install import settings
            if not self.asset_pipeline() or self.ASSET_SKILL not in settings(self.p)["install"]:
                return ""
        except Exception:                                         # noqa: BLE001
            return ""
        return (f"\nASSET SKILL: load the `{self.ASSET_SKILL}` skill first (the 3D conventions, the "
                "one-asset loop, sides by axis, how Blender runs, the traps). It replaces "
                "re-reading all of docs/ASSET_PIPELINE.md section 7; the runbook still wins "
                "where they differ.\n")

    def _studio_less(self) -> str:
        """A track with no Studio (no slot): its Studio rows belong to the merge gate."""
        return self._track() if not self._slot() else ""

    def _done_check_cmd(self, task_id: str, skip: tuple = ()) -> str:
        flag = f" {self.SKIP_ROWS_FLAG} {','.join(skip)}" if skip else ""
        if os.path.isfile(os.path.join(self.p.workspace, ".foundry", "kit.lock")):
            return f"python tools/guard/done_check.py {task_id}{flag}"      # a kit game's own words
        return f"py -3 tools\\guard\\done_check.py {task_id}{flag}"

    def _prework_on(self, task_id: str) -> bool:
        """The prework lane writes notes and drafts only when it runs; under
        `helpers = "on_demand"` (the default) it never does."""
        try:
            from types import SimpleNamespace
            from ...lanes import lane_on, settings
            return lane_on(settings(SimpleNamespace(profile=self.p), task_id), "prework")
        except Exception:                                         # noqa: BLE001
            return False

    SHORT_RULES = "docs/rules/short/"
    RULE_FILES = ("docs/rules/SESSION_CORE.md", "AGENT_RULES.md", "docs/playbooks/PB1_WORKFLOW.md")

    def short_files(self) -> list:
        """The rule files that have a short version in this game."""
        return [f for f in self.RULE_FILES if os.path.isfile(os.path.join(
            self.p.workspace, *self.SHORT_RULES.split("/")[:-1], f.split("/")[-1]))]

    def rule_texts(self, which: str = "full") -> str:
        """The rules a building session goes by, as one text (replayset.py): the long files, or
        the short ones where there are any ("" = this game has none)."""
        short = self.short_files()
        if which == "short" and not short:
            return ""
        out = []
        for f in self.RULE_FILES:
            rel = self.SHORT_RULES + f.split("/")[-1] if which == "short" and f in short else f
            if os.path.isfile(os.path.join(self.p.workspace, *rel.split("/"))):
                out.append(f"<!-- {f} -->\n" + self._read(rel))
        return "\n\n".join(out)

    def _short_rules(self) -> str:
        """[automation] short_rules: which files are read in their short version."""
        from types import SimpleNamespace
        from ...automation import get
        short = self.short_files() if get(SimpleNamespace(profile=self.p), "short_rules") else []
        return "" if not short else (
            " This game goes by the short rules: wherever a document names "
            + ", ".join(short) + f", read the file of the same name in {self.SHORT_RULES} instead, "
            "never the long one.")

    def rules_text(self, spec: TaskSpec) -> str:
        ws = self.p.workspace
        where = (f"Your workspace is `{ws}`: every path in the rules (AGENT_RULES' project root "
                 f"included) means this directory; never cd to or write another checkout.")
        if os.path.isfile(os.path.join(ws, *self.SESSION_CORE.split("/"))):
            core = (f"Project rules: {self.SESSION_CORE} is the session core; read it first. "
                    "AGENT_RULES.md is reference: read only the sections the session core, a "
                    "skill or the plan points to.")
        else:
            core = ("Project rules: the Kilo-loaded core (docs/rules/CLINERULES_CORE.md, "
                    ".kilo/rules); AGENT_RULES.md is reference: read only the sections you "
                    "need.")
        return (f"{core}{self._short_rules()} The coordinator amendment (marker {AMENDMENT_MARKER}) applies. You run "
                f"exactly one sprint in this session: {spec.task_id}. {where}")

    # -- fast lane (UI-T0, [fast_lane] in the profile) ---------------------------------

    FAST_LANE_RULES = "docs/rules/FAST_LANE_RULES.md"

    def _fast_lane(self, task_id: str) -> bool:
        fn = getattr(self.p, "fast_lane_task", None)
        return bool(fn(task_id)) if callable(fn) else False

    # -- scripted Studio gate ([studio_calls], 2026-10-27) --------------------------------

    def _studio_calls(self, spec: TaskSpec) -> bool:
        fn = getattr(self.p, "studio_calls_task", None)
        try:
            return bool(fn(spec.task_id, spec.data.get("tier", "A"))) if callable(fn) else False
        except Exception:                                         # noqa: BLE001
            return False

    def scripted_gate_text(self, spec: TaskSpec) -> str:
        """The prompt paragraph of a sprint whose gate's Studio half the coordinator runs
        (SESSION_CORE §5): the session ends its turn with a STUDIO_GATE block instead of
        running gate.ps1, the CALLs or -Finish itself."""
        t, tier = spec.task_id, spec.data.get("tier", "A")
        return (f"SCRIPTED STUDIO GATE (on for this sprint, SESSION_CORE §5): the coordinator runs "
                f"the gate. Never run tools/gate.ps1, a gate CALL, a gate playtest or -Finish "
                f"yourself, and never take studio.lock for it. When the BUILD work is committed, "
                f"end your turn with exactly one block (your coordinator-report block follows it):\n"
                f"```STUDIO_GATE\n{{\"suites\": \"<this sprint's own suite ids>\", "
                f"\"regression\": \"<none | full | subset:<name> | ids>\", \"tier\": \"{tier}\", "
                f"\"rerun\": \"failed\"}}\n```\n"
                f"The coordinator runs the host half, every CALL and -Finish at your HEAD, commits "
                f"docs/progress/{t}_studio_lines.txt and the evidence log, and sends you only the "
                f"failing rows (passed rows are carried). Rows that need two players (players > 1, "
                f"e.g. S17) are MANUAL: never run by the script, never a red gate; run just those "
                f"with multiplayer_playtest when the coordinator asks.")

    def fast_lane_prompt(self, spec: TaskSpec, ctx: dict) -> str:
        """The BUILD prompt of a fast-lane sprint: the rules card and the
        au-fast-lane skill instead of the AGENT_RULES ceremony, the one-page plan,
        the studio_gate runner loop. The coordinator runs the full gate itself as
        the verify step and sends red gates / vision findings into this session."""
        from types import SimpleNamespace
        from ...fast_lane import is_local_primary, settings
        t = spec.task_id
        P = SimpleNamespace(profile=self.p)
        gm = settings(P).get("gate_module") or self.GATE_MODULE
        runner = f"py -m {gm} --repo {self.p.workspace}"
        # v0.181.367: the session's own runs are held to the project's place ids too (none set,
        # AnimalUprising today = the command as it was)
        from foundry_automation.roblox_settings import format_place_ids, place_ids
        from . import place_rule
        place_rule.keep(self.p)
        pids = format_place_ids(place_ids(self.p))
        if pids:
            runner += f" --place-ids {pids}"
        sync_note = ""
        if self.studio_sync != "rojo":
            # v0.181.299: the runner pushes HEAD itself (mcp_push) or checks the copy (manual)
            runner += f" --sync {self.studio_sync}"
            sync_note = ("\nStudio holds COMMITTED code only here (studio_sync = "
                         f"{self.studio_sync}, no Rojo): "
                         + ("the runner pushes HEAD into Studio before stories, so commit "
                            "before each stories run."
                            if self.studio_sync == "mcp_push" else
                            "copy the committed file content at HEAD into the mapped DataModel "
                            "path from default.project.json before each stories run; never edit "
                            "in Studio first."))
        local = is_local_primary(P, t)
        prework = self._prework_on(t)
        authorship = (
            "This sprint's primary is LOCAL (training-eligible): helpers give guidance, "
            "interfaces, stories, fixtures, wiring checks, API notes and reviews; you write the "
            "implementation. Never request, copy or paraphrase a helper's implementation. A "
            "helper-drafted step is its own commit with `(helper:<unit>)` in the message. After "
            "repeated red full gates the coordinator may hand the sprint to the frontier "
            "primary in this same session; you never switch models yourself."
            if local else
            "This sprint's primary is FRONTIER: a helper patch may be applied after you verify "
            "it (plan files only, compiles at HEAD, its story/spec passes).")
        drafts = f" Helper drafts and notes: .plan/tmp/prework/{t}/." if prework else ""
        return f"""BUILD session for fast-lane sprint {t} — {spec.title} (coordinator run {ctx.get('run_id')}, attempt {ctx.get('attempt')}).

Fast lane: load the {self.FAST_LANE_SKILLS}. The rules card {self.FAST_LANE_RULES}, that skill and the one-page plan replace the AGENT_RULES ceremony for this task. {self.rules_text(spec)}
Plan (the whole spec, read all of it): docs/progress/{t}_PLAN.md. Gate manifest (stories, sizes, wiring checks): docs/progress/{t}_gate.json.{drafts}

{spec.spec}

{authorship}

Runner (flags fixed by UI-T0; run `--help` once if one is rejected):
  {runner} doctor
  {runner} stories --sprint {t} [--story NAME ...]      # Edit-mode stories, the fast inner loop
Inner loop: write code -> stories -> fix -> repeat; Lune specs for the models you touched. Run stories and Lune only: never run `sprint` (or `regression`) yourself, not even after a fix. The coordinator runs the one full gate when you report DONE, re-runs only checks whose inputs changed, reads the verdict JSON under .plan/tmp/gate/{t}/ and sends any red check or vision finding back into THIS session. Commit by explicit path from the plan's file list, message starting "{t}: " (no --no-verify, force, rebase, amend or tag). The runner writes captures under {self._evidence_folder(t)}/ and its evidence log; the coordinator commits those itself, so leave them uncommitted.
While a gate holds Studio, do not call Studio tools yourself. Put scratch files under `.plan/tmp/` (git-ignored; you may write there).{sync_note}
Do NOT write {t}_SUMMARY.md, the STATE.md row or the MASTER_ORDER status, and never push: a short CLOSE session writes those after a green gate, the vision approval and the review, and the coordinator pushes master after the CLOSE checks.
The coordinator refreshes `{self.LIVE_CHECKPOINT}` (read-only) while you work; never call the Kilo server or port 4096 yourself.
Stop BLOCKED only for a contract the plan doesn't settle or a product decision (`product`, with 2-4 options and the one you recommend), a doctor failure you can't fix (`tooling`, no options), or something only the owner can physically do (`user_action`). A needed file outside the file list is a SCOPE_REQUEST block, not a stop. A routine red check is not a stop. Vision CHANGES come back into this session once; after that the coordinator accepts with notes.

{report_instructions()}
"""

    def _menu_actions(self, spec: TaskSpec) -> str:
        if not (spec.task_id.startswith("UI-") or any(
                path.startswith("src/client/UI/") for path in spec.scope)):
            return ""
        return """
For Studio client menu setup and functional button tests, use
`require(game.Players.LocalPlayer.PlayerScripts.Client.UI.ButtonActions)`:
`List()` gives current names/paths, `Click(nameOrPath)` invokes the same handler,
and `Unbound()` exposes buttons missing a callable handler. Open each relevant
menu, inspect `List()` and require `Unbound()` to be empty; never guess an
ambiguous path or bypass a hidden/disabled button. Every new menu click handler
must use `ButtonActions.Bind` or the kit's `Widgets.button` callback, with a
stable descriptive name. The headless ButtonActions spec guards this contract.
Named handler calls are for setup and functional menu tests. They do not prove
pointer hit testing, dragging, or actual mouse/touch/controller input.
"""

    def _planning(self) -> str:
        if not self.p.roles.get("planner"):
            return ""
        sign_off = (f"{self.OWNER[:1].upper() + self.OWNER[1:]} delegated final screenshot "
                    "sign-off to the coordinator vision reviewer; submit current committed frames "
                    "for that review instead of waiting for "
                    f"{self.OWNER_POSSESSIVE} visual approval. ") if self._model_visual_approval() \
            else ""
        # final sign-off is delegated only when [approval] visual_model is on;
        # otherwise the operator's visual approval still closes the sprint
        return f"""
The approved plan and its checklist are this attempt's plan: do not spawn planner or vision subagents (only the read-only `explore` subagent is available; the coordinator plans, and its own vision reviewer checks every committed capture). Integrate any advice into the approved BUILD work in this Code session; advice is never acceptance evidence or permission to widen scope. The primary alone writes and controls Studio. Record measured validity lines for each capture and recapture invalid, stale, occluded or wrong-subject frames; an inability of this primary model to see images is not a human blocker. Use Studio MCP to attempt physical input tests only when this sprint's current plan requires them. {sign_off}Never waive a failed/unknown gate or weaken a test to avoid a stop.
"""

    def _studio_sync_notice(self) -> str:
        """v0.181.299 (Rojo optional): how this checkout's code reaches the workstation's
        Studio when it is not Rojo ('' in rojo mode: the prompts are as before)."""
        mode = self.studio_sync
        if mode == "mcp_push":
            return ("\nSTUDIO GETS COMMITTED CODE ONLY (studio_sync = mcp_push, no Rojo): before "
                    "every scripted gate the coordinator pushes the scripts committed at HEAD "
                    "into Studio (default.project.json decides where each file goes) and the "
                    "pre-play check proves Studio holds HEAD. Commit before asking for "
                    "STUDIO_GATE; uncommitted edits never reach Studio. Never edit scripts in "
                    "Studio and never set Source through execute_luau: the push overwrites it "
                    "and the gate's check fails on anything that is not HEAD.\n")
        if mode == "manual":
            return ("\nSTUDIO SYNC IS MANUAL (studio_sync = manual, no Rojo, no push): copy the "
                    "committed file content at HEAD into the mapped DataModel path from "
                    "default.project.json; never edit in Studio first; then ask for STUDIO_GATE; "
                    "the pre-play check proves the copy. Use the community robloxstudio-mcp "
                    "edit_script_lines with expected_revision and an operation_id for small "
                    "changes and set_script_source for whole files (read the revision with "
                    "get_script_source first); create a missing script with the right class "
                    "(*.server.lua(u) = Script, *.client.lua(u) = LocalScript, other .lua(u) = "
                    "ModuleScript; init.* is the folder itself). Copy every committed file the "
                    "gate checks, not only the ones you changed, if Studio was reopened (it "
                    "reverts to the saved place). Never set Source through execute_luau.\n")
        return ""

    def _session_prompt(self, spec: TaskSpec, ctx: dict, findings=None) -> str:
        """The BUILD prompt (findings None) or the repair prompt (findings given) of a
        non-fast-lane sprint. 2026-10-27 rules streamline: track-aware (a track never
        gets Studio steps or the main checkout's path), a repair reruns only the
        affected checks (never rerun passed work), nobody pushes, no dead prompt text."""
        t = spec.task_id
        tier = spec.data.get("tier", "A")
        track = self._studio_less()          # a slot-bound track has Studio (in the slot)
        slot_track, slot = self._track(), self._slot()
        repair = findings is not None
        head = ("REPAIR" if repair else "BUILD") + f" session for sprint {t} — {spec.title}"
        notice = ""
        if slot and not slot_track:
            # LINUX_WORKSTATION_PLAN W2: the main checkout's Studio is a slot's ([studio] main_slot)
            notice = (f"\nMAIN SPRINT, STUDIO ON SLOT `{slot}`: this project's Studio is the "
                      f"containerised Studio on slot `{slot}`, not one on this PC. Your Studio MCP "
                      "tools reach the slot. The slot's Rojo serves COMMITTED code only: the "
                      "coordinator moves the slot to your HEAD for each scripted gate, so commit "
                      "before asking for it. studio.lock and this PC's Studio are not used.\n")
        elif slot:
            notice = (f"\nTRACK SPRINT ON STUDIO SLOT `{slot}` (track `{slot_track}`, worktree "
                      f"`{self.p.workspace}`): this track's Studio is a separate containerised "
                      "Studio, not the main one. Your Studio MCP tools reach the slot. The slot's "
                      "Rojo serves COMMITTED code only: the coordinator moves the slot to your HEAD "
                      "for each scripted gate, so commit before asking for it. Never touch the main "
                      "checkout or studio.lock.\n")
        if slot:
            notice += self._slot_fetch_notice(slot)
            # 2026-11-09 VQ-10: the session left ASSET_CHECK "owed to the coordinator" twice
            notice += ("\nSTUDIO CHECKS ARE YOURS: a plan step that names an in-Studio check "
                       "(ASSET_CHECK, REGISTER, a capture, a playtest row) is yours to run with "
                       "your Studio MCP tools on the slot, logged as `PASS:` lines in the "
                       "evidence log. The scripted gate runs only the test suites; nothing else "
                       "runs that check for you, so never leave it owed to the coordinator.\n")
        if not track and not slot:
            notice += self._studio_sync_notice()
        if track and not slot:
            from foundry_automation.studio_sync import owner_words
            notice = (f"\nTRACK SPRINT (track `{track}`, worktree `{self.p.workspace}`): no Studio "
                      f"here. The main sprint owns {owner_words(self.cfg)}. Never run tools/gate.ps1, a "
                      "playtest or a boot check, never take or wait for studio.lock, never touch "
                      "the main checkout. The coordinator runs the Studio gate on the merge "
                      "result when this track merges.\n")
        if self.asset_pipeline():
            notice += self._blender_notice(spec.task_id, str(ctx.get("run_id") or ""))
        notice += self._asset_skill_notice(spec.task_id)
        from ...builder import notice as builder_notice
        notice += builder_notice(self.p, spec.task_id)
        a = ctx.get("assignment") if isinstance(ctx.get("assignment"), dict) else {}
        rerun = [str(x) for x in (a.get("affected_checks_to_rerun") or [])][:20]
        rerun_txt = (", ".join(rerun) if rerun else "the checks the findings below name")
        studio_free = (f"the Lune specs for the modules you touched and "
                       f"`{self._done_check_cmd(t, STUDIO_ROWS)}` (GATE, BOOT and EVIDENCE come "
                       f"from the merge gate)")
        if track and not repair:
            job = (f"This session's job: the plan's remaining BUILD steps, each committed by "
                   f"explicit path with a message starting \"{t}: \", then the Studio-free checks "
                   f"only: {studio_free}.")
        elif track:
            job = (f"This repair session's job: fix the findings below (each fix committed by "
                   f"explicit path, message starting \"{t}: \"), then rerun only the Studio-free "
                   f"checks they affect ({rerun_txt}) and {studio_free}. Checks that already "
                   f"passed are carried: never rerun passed work.")
        elif not repair and self._studio_calls(spec):
            job = (f"This session's job: the plan's remaining BUILD steps, each committed by "
                   f"explicit path with a message starting \"{t}: \", then ask for the gate on "
                   f"the committed code with the STUDIO_GATE block below.\n"
                   + self.scripted_gate_text(spec))
        elif not repair:
            job = (f"This session's job: the plan's remaining BUILD steps, each committed by "
                   f"explicit path with a message starting \"{t}: \", then the gate on committed "
                   f"code:\n  pwsh -NoProfile -File tools/gate.ps1 -Sprint {t} -Files <files "
                   f"under test> -Tier {tier} ...\nincluding its Studio steps and -Finish, so the "
                   f"evidence log ends with \"GATE {t} PASS|FAIL\" (boot lines first).")
        elif self._studio_calls(spec):
            job = (f"This repair session's job: fix the findings below, each fix committed by "
                   f"explicit path with a message starting \"{t}: \". Then rerun ONLY the "
                   f"headless checks the fix affects ({rerun_txt}) and ask for the gate again "
                   f"with the STUDIO_GATE block: only failed and affected rows rerun (passed rows "
                   f"are carried by content hash; never rerun passed work).\n"
                   + self.scripted_gate_text(spec))
        else:
            job = (f"This repair session's job: fix the findings below, each fix committed by "
                   f"explicit path with a message starting \"{t}: \". Then rerun ONLY the checks "
                   f"the fix affects: {rerun_txt}. Every check that already passed is carried "
                   f"by content hash (never rerun passed work): do not rerun passed Studio "
                   f"suites, stories or Lune specs, and do not redo ticked plan steps. When the "
                   f"gate must run again, bind it to the files you changed:\n  pwsh -NoProfile "
                   f"-File tools/gate.ps1 -Sprint {t} -Files <the files you changed> -Tier "
                   f"{tier} ... -Finish")
        prework = ("Helper PREWORK notes in the coordinator memory below were prepared ahead of "
                   "time: when one matches the step you are on and its HEAD is current, `git "
                   "apply --check` its draft patch, apply it, run the listed checks and commit; "
                   "verify it against the plan first (it is advisory, never authority).\n"
                   if self._prework_on(t) else "")
        studio = ("" if track else
                  "Before reporting a visual or interaction step as blocked, attempt it with the "
                  "available Studio MCP tools. Something only the owner can physically do is "
                  "BLOCKED `user_action` with the exact steps and the tools you tried; a decision "
                  "the plan doesn't settle is BLOCKED `product` with 2-4 options; a tool or "
                  "harness fault is BLOCKED `tooling` (no options).\n")
        out = f"""{head} (coordinator run {ctx.get('run_id')}, attempt {ctx.get('attempt')}).
{notice}
{self.rules_text(spec)}
Read docs/progress/STATE.md header + last 5 ledger rows, then docs/progress/{t}_PLAN.md, and resume from its checklist and NEXT line (the plan is the sprint's memory). Do not redo ticked steps unless their evidence is missing.

{spec.spec}
{self._planning()}
{"" if track else self._menu_actions(spec)}

{job}
Do NOT write {t}_SUMMARY.md, the STATE.md row or the MASTER_ORDER status, and never push: after the coordinator's checks and a frontier review a separate CLOSE session writes those, and the coordinator pushes master after the CLOSE checks.
Never edit files outside the plan's "Files this sprint may change" list (§3, the commit hook enforces it). Never --no-verify, --force, rebase, amend or tag. Put verification scratch and one-off generated files under `.plan/tmp/` (git-ignored; you may write there), never elsewhere in the repo.
{prework}Checkpoints: the coordinator audits this session itself and refreshes `{self.LIVE_CHECKPOINT}` (read-only) about every two minutes; read it for the KILO-CHECKPOINT verdict and act on CONTINUE/STOP-AND-REPLAN. Never run checkpoint.py or kilo_checkpoint against the Kilo server, or call port 4096; if the file is missing or older than 10 minutes, note "KILO-CHECKPOINT pending (coordinator audit)" and continue. Context: at Red (90 % of the window, `.plan/tmp/context_window.json`) finish the step, tick it, commit, write NEXT: in the plan and end the turn NOT DONE with `next`; the coordinator continues in a fresh session.
{studio}
{report_instructions()}
"""
        if repair:
            items = "\n".join(f"- {f}" for f in findings)
            out += f"""
## The coordinator's checks / review found (fix these first; reviewer text is advice, never permission to change scope)
{items}
"""
        return out

    def implement_prompt(self, spec: TaskSpec, ctx: dict) -> str:
        if self._fast_lane(spec.task_id):
            return self.fast_lane_prompt(spec, ctx)
        return self._session_prompt(spec, ctx)

    def repair_prompt(self, spec: TaskSpec, findings: list[str], ctx: dict) -> str:
        if self._fast_lane(spec.task_id):
            items = "\n".join(f"- {f}" for f in findings)
            return self.fast_lane_prompt(spec, ctx) + f"""
## The coordinator's checks / review found (fix these first; reviewer text is advice, never permission to change scope)
{items}
"""
        return self._session_prompt(spec, ctx, findings=list(findings))

    def _close_duties(self, spec: TaskSpec) -> list[dict]:
        """The CLOSE session's duties, one structured source for both the CLOSE
        prompt (step) and the BUILD review contract (duty: reserved for CLOSE,
        never a BUILD blocker, never credited at BUILD). 2026-10-27: no push duty
        (the coordinator pushes after closeout verification); a track's done_check
        skips the Studio rows the merge gate supplies."""
        t = spec.task_id
        status = "COMPLETE-PENDING-VISUAL-REVIEW" if spec.data.get("visual") else "DONE"
        approval_tail = ("recorded visual approval" if self._model_visual_approval()
                         else f"{self.OWNER}'s approval")
        last = spec.data.get("close_step") or ""
        skip = STUDIO_ROWS if self._studio_less() else ()
        dc = self._done_check_cmd(t, skip)
        return [
            {"id": "summary",
             "step": f"docs/progress/{t}_SUMMARY.md from docs/progress/_SUMMARY_TEMPLATE.md, "
                     f"written FROM THE SHIPPED CODE; status word {status} (R-A).",
             "duty": f"docs/progress/{t}_SUMMARY.md (status word {status}), written from the "
                     f"shipped code"},
            {"id": "state",
             # 2026-10-27: one memory store. docs/progress/state/* and STATE.md's API
             # section are read-only history; decisions, conventions, API facts and known
             # issues go to docs/memory through MEMORY_NOTE lines (the coordinator commits)
             "step": "The STATE.md ledger row (<= 600 characters, measure it) and the "
                     "MASTER_ORDER status line if the plan lists it; edit, never rewrite. "
                     "Decisions, API-surface facts, conventions and known issues go to "
                     "docs/memory as MEMORY_NOTE lines in your final message: never append to "
                     "docs/progress/state/* or STATE.md's API section (read-only history).",
             "duty": "The docs/progress/STATE.md ledger row, and the sprint's decisions / "
                     "API facts recorded as MEMORY_NOTE lines (docs/memory)"},
            {"id": "master_order",
             "step": None,                    # part of step 2 in the prompt
             "duty": "The docs/MASTER_ORDER.md status line (if the plan lists it)"},
            {"id": "plan_close_step",
             "step": "Tick the plan's last step with its evidence line.",
             "duty": "Ticking the plan's final CLOSE step" + (f" ({last})" if last else "")
                     + " with its evidence line"},
            {"id": "done_check",
             "step": f"{dc} until it prints DONE-CHECK {t} PASS; paste its output into the "
                     f"evidence log.",
             "duty": f"tools/guard/done_check.py {t} printing DONE-CHECK {t} PASS (its output "
                     f"pasted into the evidence log)"},
            {"id": "commit",
             "step": f'Commit only those closeout files by explicit path, message "{t}: '
                     f'closeout". Never push: the coordinator pushes master after its closeout '
                     f"checks" + (" (a track never pushes; its merge publishes)" if self._track()
                                  else "")
                     + f". No tags (the Sprint Manager issues tags after DONE / "
                       f"{approval_tail}).",
             "duty": f'The "{t}: closeout" commit (the coordinator pushes it)'},
        ]

    def closeout_duties(self, spec: TaskSpec) -> list[str]:
        return [d["duty"] for d in self._close_duties(spec)]

    def review_contract(self, spec: TaskSpec) -> dict:
        """BUILD review (AGENT_RULES §34 BUILD/CLOSE): the CLOSE session runs only
        after this review approves, so its duties are deferred, not missing."""
        t = spec.task_id
        last = spec.data.get("close_step") or ""
        reviewed = [
            f"The BUILD implementation: the code and test changes of {t} up to the reviewed commit",
            "The completed BUILD checklist items in the plan as committed (ticked lines must be "
            "backed by evidence; the final CLOSE step" + (f" ({last})" if last else "")
            + " stays unticked at BUILD)",
            f"Revision-bound tests and gate: GATE {t} PASS in docs/progress/{t}_EVIDENCE_RAW.log "
            f"at the reviewed commit, with proper suite verdicts/tallies",
            "Scope: only files in the plan's 'Files this sprint may change' list changed",
        ]
        if spec.data.get("visual") or any(s.startswith(f"docs/evidence/{t}/") for s in spec.scope):
            approver = ("the coordinator's vision reviewer" if self._model_visual_approval()
                        else self.OWNER)
            reviewed.append(f"The required evidence captures under docs/evidence/{t}/ at the "
                            f"reviewed commit (final visual approval is recorded later by "
                            f"{approver})")
        return {"phase": "build", "reviewed": reviewed, "deferred": self.closeout_duties(spec)}

    def diff_priority(self, path: str, spec: TaskSpec) -> int:
        """0 src, 1 tests, 2 the plan / tools / config in scope, 5 other docs,
        8 evidence logs and docs/evidence, 9 binary."""
        p = (path or "").replace("\\", "/")
        if is_binary_path(p):
            return 9
        if (p.startswith("docs/progress/") and p.endswith(".log")) or p.startswith("docs/evidence/"):
            return 8
        if p.startswith("src/"):
            return 0
        if p.startswith("tests/"):
            return 1
        if p == spec.data.get("plan", f"docs/progress/{spec.task_id}_PLAN.md"):
            return 2
        if not p.startswith("docs/") and (p in spec.scope or p.startswith("tools/")):
            return 2 if p in spec.scope else 3
        if p.startswith("docs/") or p.endswith(".md"):
            return 5
        return 4

    def closeout_prompt(self, spec: TaskSpec, ctx: dict) -> str:
        retry =(f"\nAn earlier CLOSE attempt was incomplete; the coordinator saw: "
                 f"{ctx['retry_reason']}\n") if ctx.get("retry_reason") else ""
        steps = "\n".join(f"{i}. {step}" for i, step in
                          enumerate((d["step"] for d in self._close_duties(spec) if d["step"]), 1))
        track = self._studio_less()
        passed = ("the Studio-free checks passed (the merge gate runs Studio when the track "
                  "merges)" if track else "the gate passed")
        studio = (" No Studio, gate, playtest or studio.lock in this session." if track else "")
        return f"""CLOSE session for sprint {spec.task_id} — {spec.title}.
{self.rules_text(spec)}
The code is committed, {passed} and a frontier review approved commit {ctx.get('base', '')[:12]}. Do only closeout (§9, §31, §34 CLOSE):
{steps}
Change no code or test file in this session; if one needs changing, stop and report BLOCKED.{studio}{retry}

{report_instructions()}
"""

    # -- verification ------------------------------------------------------------------

    # E (2026-10-28): the check_progress names whose PASS lets the engine start the code
    # review while Lune still runs (engine._review_beside_checks)
    EARLY_REVIEW_CHECKS = ("done_check", "gate binding")

    def verify(self, spec: TaskSpec, phase: str, revision: str, base: str, ws=None) -> list:
        # done_check, the gate binding and Lune run side by side; rows keep this order
        from ...check_progress import track
        pid, tid = self.p.id, spec.task_id
        jobs = [lambda: track(pid, tid, "done_check",
                              lambda: self._done_check(spec, phase, revision))]
        if phase == "verify":
            jobs.append(lambda: [self._plan_steps(spec, revision, ws)])
        if phase == "verify" and spec.data.get("tier") in ("A", "B"):
            # tier C has no gate (§30): its proof is the empty src/tests diff in done_check
            jobs += [lambda: track(pid, tid, "gate binding",
                                   lambda: [self._gate_binding(spec, revision, ws)]),
                     lambda: self._lune(spec, revision)]
        out = [r for rows in _concurrently(jobs) for r in rows]
        out += super().verify(spec, phase, revision, base)       # extra profile checks
        return out

    def verify_track(self, spec: TaskSpec, phase: str, revision: str, base: str, ws=None) -> list:
        """A sprint running on a parallel track (its git worktree, no Studio):
        done_check, Lune and the profile checks, without the gate binding. The
        Studio gate of the merge result runs in the main checkout when the track
        merges (foundry_coordinator/tracks/merge.py).

        The done_check rows only a Studio gate can satisfy (GATE, BOOT,
        EVIDENCE) are left to that merge gate, in verify and in closeout: before
        0.145.0 a track sprint failed them every time, its session then tried to
        run the gate itself, hit the main sprint's Studio lock and went BLOCKED
        (GF-NAME1, 2026-10-27)."""
        from ...check_progress import track
        pid, tid = self.p.id, spec.task_id
        jobs = [lambda: track(pid, tid, "done_check",
                              lambda: self._done_check(spec, phase, revision, skip=STUDIO_ROWS))]
        if phase == "verify":
            jobs.append(lambda: [self._plan_steps(spec, revision, ws)])
        if phase == "verify" and spec.data.get("tier") in ("A", "B"):
            jobs.append(lambda: self._lune(spec, revision))
        out = [r for rows in _concurrently(jobs) for r in rows]
        out += GenericAdapter.verify(self, spec, phase, revision, base)
        return out

    STUDIO_LOCK_GRACE_S = 120

    def studio_lock_holder(self) -> dict | None:
        """AU's studio.lock as {owner, sprint, line, age_s}, or None when free."""
        p = os.path.join(self._lock_dir(), "studio.lock")
        try:
            with open(p, encoding="utf-8") as f:
                line = f.read().strip()
            age = time.time() - os.path.getmtime(p)
        except OSError:
            return None
        if not line:
            return None
        parts = line.split(" ", 3)
        return {"owner": parts[0], "sprint": parts[2] if len(parts) > 2 else "",
                "line": line[:300], "age_s": age, "path": p}

    def release_studio_lock(self, holder: dict) -> bool:
        """Remove studio.lock if it still holds exactly `holder`'s line."""
        try:
            with open(holder["path"], encoding="utf-8") as f:
                if f.read().strip()[:300] != holder["line"]:
                    return False
            os.remove(holder["path"])
            return True
        except OSError:
            return False

    def studio_in_play(self) -> bool | None:
        """2026-11-13: is the workstation Studio in Play? True / False / None (cannot
        tell). Asked before a studio.lock is released (studio_calls.playtest_keeps_lock):
        a bot match plays on after its session ended. Read-only, 5 s at most, never
        raises (studio_gate.studio_in_play: one get_studio_state per open place)."""
        try:
            from . import studio_gate
            return studio_gate.studio_in_play()
        except Exception:                                         # noqa: BLE001
            return None

    def studio_ready(self) -> tuple:
        """("ok" | "no_studio" | "play" | "unknown", why): is a Studio with the TEST place
        connected on this workstation? What the coordinator asks before it restarts a
        sprint that stopped for want of Studio (autoheal.fault_present, v0.181.229):
        "no_studio" keeps the sprint waiting, anything else lets the retry go. Read-only
        (studio_gate.studio_preflight: list_roblox_studios and get_studio_state), 8 s at
        most, never raises."""
        try:
            from ...studio_calls import gate_place
            from . import studio_gate
            return studio_gate.studio_preflight(gate_place())
        except Exception as e:                                    # noqa: BLE001
            return "unknown", f"{type(e).__name__}: {e}"[:200]

    def studio_busy(self, task_id: str) -> str:
        """'' when AU's shared studio.lock (tools/coord/lock.py) is free or held for
        `task_id` itself, else who holds it: a Studio auto-reopen (0.145.0) never
        pulls Studio from under another sprint's playtest or gate."""
        p = os.path.join(self._lock_dir(), "studio.lock")
        try:
            with open(p, encoding="utf-8") as f:
                line = f.read().strip()
        except FileNotFoundError:
            return ""
        except OSError as e:
            return f"studio.lock unreadable: {e}"[:200]
        if not line:
            return ""
        parts = line.split(" ", 3)               # "<owner> <ISO time> <SPRINT> <what>"
        if len(parts) >= 3 and parts[2] == task_id:
            return ""
        return f"studio.lock is held: {line[:160]}"

    @staticmethod
    def _run_log(edir: str, name: str) -> str:
        """E (2026-10-28): every check run writes its own log (a run left over from a
        restart can't write into the new run's file)."""
        import uuid
        return os.path.join(edir, f"{name}.{time.strftime('%Y%m%d-%H%M%S')}-"
                                  f"{uuid.uuid4().hex[:6]}.log")

    def _tree_key(self, revision: str, *extra: str) -> str:
        """What done_check reads besides the revision: HEAD must be the revision, plus
        the working tree's status (every changed / untracked file with size and mtime)
        and tools/guard's own files. '' = not cacheable now."""
        import hashlib
        ws = self.p.workspace
        try:
            head = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD"], capture_output=True,
                                  text=True, timeout=60).stdout.strip()
            if not head or head != revision:
                return ""
            st = subprocess.run(["git", "-C", ws, "status", "--porcelain=v1", "-uall", "-z"],
                                capture_output=True, timeout=120)
            if st.returncode != 0:
                return ""
        except (OSError, subprocess.TimeoutExpired):
            return ""
        h = hashlib.sha256("\0".join((revision,) + extra).encode())
        for ent in (st.stdout or b"").split(b"\0"):
            if len(ent) < 4:
                continue
            rel = ent[3:].decode("utf-8", "replace")
            h.update(ent)
            try:
                s_ = os.stat(os.path.join(ws, rel))
                h.update(f"{s_.st_size}:{s_.st_mtime_ns}".encode())
            except OSError:
                h.update(b"-")
        guard = os.path.join(ws, "tools", "guard")
        try:
            for name in sorted(os.listdir(guard)):
                fp = os.path.join(guard, name)
                if os.path.isfile(fp):
                    s_ = os.stat(fp)
                    h.update(f"{name}:{s_.st_size}:{s_.st_mtime_ns}".encode())
        except OSError:
            pass
        return h.hexdigest()[:32]

    def _done_check(self, spec: TaskSpec, phase: str, revision: str,
                    skip: tuple = ()) -> list:
        # E (2026-10-28): finished rows are kept across a restart (check_cache)
        ikey = self._tree_key(revision, phase, ",".join(skip))
        kind = f"done_check:{phase}"
        hit = check_cache.get(self.state_dir, self.p.id, spec.task_id, kind, revision,
                              ikey) if ikey else None
        if hit is not None:
            return hit
        rows = self._done_check_run(spec, phase, revision, skip)
        if ikey:
            check_cache.put(self.state_dir, self.p.id, spec.task_id, kind, revision, ikey,
                            rows)
        return rows

    def _done_check_run(self, spec: TaskSpec, phase: str, revision: str,
                        skip: tuple = ()) -> list:
        base_cmd = self._python() + [os.path.join("tools", "guard", "done_check.py"),
                                     spec.task_id]
        # 2026-10-27: AU's done_check skips the Studio rows itself (`--skip-rows
        # GATE,BOOT,EVIDENCE`); an older checkout without the flag is run without it,
        # and the post-filter below drops those rows as before
        cmd = base_cmd + ([self.SKIP_ROWS_FLAG, ",".join(skip)] if skip else [])
        t0 = time.time()
        log = self._run_log(evidence_dir(self.state_dir, self.p.id, spec.task_id, revision),
                            f"done_check-{phase}")
        try:
            # E: procjob ties the run to the coordinator (killed with it on a restart)
            r = procjob.run(cmd, cwd=self.p.workspace, capture_output=True, text=True,
                            timeout=600, encoding="utf-8", errors="replace")
            if skip and r.returncode == 2 and "unrecognized arguments" in (r.stderr or ""):
                cmd = base_cmd
                r = procjob.run(cmd, cwd=self.p.workspace, capture_output=True, text=True,
                                timeout=600, encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            return [VerificationResult(f"{self.CHECK_PREFIX}.done_check", UNKNOWN, True, "", str(e), revision)]
        text = r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr.strip() else "")
        with open(log, "w", encoding="utf-8") as f:
            f.write(f"$ {' '.join(cmd)}\n{text}\n# exit {r.returncode}\n")
        wanted = tuple(r for r in (VERIFY_ROWS if phase == "verify" else CLOSEOUT_ROWS)
                       if r not in skip)
        res, seen = [], set()
        for line in text.splitlines():
            m = _ROW.match(line.strip())
            if not m or m.group(1) == "NOTE":
                continue
            name = m.group(2)
            if name not in wanted:
                continue
            key = f"{self.CHECK_PREFIX}.done_check.{name}"
            # several rows can share a name (e.g. TEST); any FAIL fails it
            prev = next((x for x in res if x.check == key), None)
            if prev:
                if m.group(1) == "FAIL":
                    prev.result = FAIL
                prev.detail += "\n" + m.group(3)
                continue
            seen.add(name)
            res.append(VerificationResult(key, m.group(1), True, log, m.group(3), revision,
                                          duration_ms=int((time.time() - t0) * 1000)))
        forgiven = self._forgive_memory_scope(spec, res)
        if phase == "closeout":
            final = re.search(r"^DONE-CHECK %s (PASS|FAIL)" % re.escape(spec.task_id), text, re.M)
            verdict = final.group(1) if final else UNKNOWN
            detail = final.group(0) if final else "no DONE-CHECK verdict line"
            fails = [m.group(2) for m in (_ROW.match(x.strip()) for x in text.splitlines())
                     if m and m.group(1) == "FAIL"]
            left = [f for f in fails if f not in skip and not (f == "SCOPE" and forgiven)]
            if verdict == FAIL and fails and not left:
                why = []
                if forgiven and "SCOPE" in fails:
                    why.append("SCOPE from docs/memory, the coordinator's")
                if any(f in skip for f in fails):
                    why.append("Studio rows (" + ", ".join(sorted({f for f in fails if f in skip}))
                               + ") checked by the merge gate")
                verdict, detail = PASS, detail + " (only " + "; ".join(why) + ")"
            res.append(VerificationResult(f"{self.CHECK_PREFIX}.done_check", verdict, True, log, detail, revision))
        if not res:
            res.append(VerificationResult(f"{self.CHECK_PREFIX}.done_check", UNKNOWN, True, log,
                                          "done_check printed no rows: " + text[-300:], revision))
        return res

    def _forgive_memory_scope(self, spec: TaskSpec, res: list) -> bool:
        """done_check's SCOPE counts every '<ID>: ...' commit, the coordinator's
        own docs/memory note commits included, and no plan lists docs/memory. A
        SCOPE FAIL whose out-of-scope files are all docs/memory files touched
        only by coordinator memory commits becomes a PASS. True when it did."""
        row = next((x for x in res if x.check == f"{self.CHECK_PREFIX}.done_check.SCOPE"), None)
        if row is None or row.result != FAIL:
            return False
        m = re.search(r"outside the plan list: (.+)$", row.detail or "", re.M)
        if not m:
            return False
        files = [f.strip() for f in m.group(1).split(",") if f.strip()]
        # done_check lists at most 6: a full list may hide files past the 6th
        if not files or len(files) >= 6 or not all(f.startswith("docs/memory/") for f in files):
            return False
        # 0.145.1: docs/memory is the coordinator's in any case. A sprint commit that
        # touched it (GF-GATE1 reverted the coordinator's notes to get past this very
        # check) is reported by coordinator.memory_direct_edit, advisory, not here.
        row.result = PASS
        row.detail += ("\nPASS by the coordinator: the only out-of-scope files are docs/memory "
                       "(project memory, the coordinator's)")
        return True

    # Files every AU CLOSE session writes (SESSION_CORE CLOSE: SUMMARY, STATE row,
    # SPRINT_STATUS, done_check). 2026-10-29 HK-STORE1: SPRINT_STATUS.md was missing from the
    # profile's closeout exempt list; each CLOSE edit voided the review, 5 review rounds in
    # 25 min, review budget used, BLOCKED. Always exempt, whatever the profile lists.
    CLOSE_DOCS = ("docs/progress/SPRINT_STATUS.md",)

    def exempt_paths(self, spec: TaskSpec) -> list[str]:
        out = super().exempt_paths(spec)
        return out + [p for p in self.CLOSE_DOCS if p not in out]

    def gate_noncode(self, spec: TaskSpec) -> list:
        """Paths that never unbind a gate from the code it ran on: closeout-exempt files, the
        sprint's own progress files, its captures, memory and plan files. ONE list for the
        binding check and the review/submission evidence check (2026-10-29 AS-P5: the two
        lists drifted; the frame fix reached one, the other sent the sprint back)."""
        t = spec.task_id
        kinds = [x for x in evidence_images.EXT if x != ".webp" or self.picture_ext == ".webp"]
        return (self.exempt_paths(spec) + [f"docs/progress/{t}_*", *(f"docs/evidence/{t}/*{x}" for x in kinds),
                                           f"{self._evidence_folder(t)}/**"]
                + list(GATE_NONCODE_PATHS))

    def _plan_steps(self, spec: TaskSpec, revision: str, ws=None) -> VerificationResult:
        """<prefix>.plan_steps: every BUILD step of the plan is ticked at the submitted revision
        (the CLOSE row excepted). A sprint reaches review only with its steps done."""
        rel = spec.data.get("plan") or f"docs/progress/{spec.task_id}_PLAN.md"
        try:
            if ws is not None:
                text = ws.show_at(revision, rel)
            else:
                text = subprocess.run(["git", "-C", self.p.workspace, "show", f"{revision}:{rel}"],
                                      capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=60).stdout
        except Exception as e:                                    # noqa: BLE001
            return VerificationResult(f"{self.CHECK_PREFIX}.plan_steps", UNKNOWN, True, "", f"{rel}: {e}", revision)
        if not text:
            # no plan at this revision: done_check's PLAN row owns that failure
            return VerificationResult(f"{self.CHECK_PREFIX}.plan_steps", PASS, False, "",
                                      f"{rel} not at {revision[:12]} (done_check PLAN decides)",
                                      revision)
        left = unticked_build_steps(text)
        if not left:
            return VerificationResult(f"{self.CHECK_PREFIX}.plan_steps", PASS, True, "",
                                      f"{rel}: every BUILD step ticked", revision)
        return VerificationResult(
            f"{self.CHECK_PREFIX}.plan_steps", FAIL, True, "",
            f"{rel}: {len(left)} BUILD step(s) not ticked: "
            + " | ".join(x[:120] for x in left[:5])
            + ". Finish each step and tick it with its evidence (commit sha / evidence line). "
              "A step you cannot finish is a BLOCKED or SCOPE_REQUEST line, never a tick.",
            revision)

    def _gate_binding(self, spec: TaskSpec, revision: str, ws=None) -> VerificationResult:
        """The binding (below), kept across a restart: it reads only the revision and the
        exempt paths, so (task, revision, exempt list) is its whole input."""
        import hashlib
        exempt = self.exempt_paths(spec)
        # "noncode2": v0.157.56 one shared non-code list (gate_noncode); old results not reused
        ikey = hashlib.sha256(("\0".join([self.p.workspace, "noncode2"] + list(exempt))).encode()
                              ).hexdigest()[:32] if ws is None else ""
        hit = check_cache.get(self.state_dir, self.p.id, spec.task_id, "gate_binding",
                              revision, ikey) if ikey else None
        if hit:
            return hit[0]
        row = self._gate_binding_run(spec, revision, ws)
        if ikey:
            check_cache.put(self.state_dir, self.p.id, spec.task_id, "gate_binding", revision,
                            ikey, [row])
        return row

    def _gate_binding_run(self, spec: TaskSpec, revision: str, ws=None) -> VerificationResult:
        """The last gate verdict must be PASS and the gate must have run at the
        reviewed code: only closeout-exempt files (the evidence log itself,
        studio lines) may change between the gate's HEAD and this revision.
        The log is read at `revision` (git show), never from the working tree:
        a dirty, uncommitted log line can't make the committed code pass."""
        rel = f"docs/progress/{spec.task_id}_EVIDENCE_RAW.log"
        ev = (ws or self._ws()).show_at(revision, rel)
        if ev is None:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, "",
                                      f"{rel} missing at {revision[:12]}", revision)
        last, heads = _gate_verdict_and_heads(ev, spec.task_id)
        if last is None:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, rel,
                                      f"no 'GATE {spec.task_id} PASS|FAIL' line", revision)
        if last.group(1) != "PASS":
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, rel,
                                      f"last gate verdict is {last.group(0)}", revision)
        if not heads:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, rel,
                                      "no 'PASS: GATE HEAD <sha>' before the verdict", revision)
        gate_head = heads[-1]
        try:
            full = subprocess.run(["git", "-C", self.p.workspace, "rev-parse", gate_head],
                                  capture_output=True, text=True).stdout.strip()
            changed = self._ws().changed_files(full, revision) if full else []
        except (OSError, GitError) as e:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", UNKNOWN, True, rel, str(e), revision)
        if not full:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, rel,
                                      f"gate HEAD {gate_head} is not a commit here", revision)
        # 0.145.3: docs/memory is the coordinator's project memory, not code. Its own
        # memory-notes commit after a passed gate failed GF-GATE1 here on 2026-10-27.
        # 2026-10-28 (audit A): docs/progress/**, docs/memory/** and .plan/** are never
        # code; a commit touching only those (evidence, memory, plan) keeps the gate bound.
        exempt = self.gate_noncode(spec)
        code = [c for c in changed if not matches_any(c, exempt)]
        if code:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", FAIL, True, rel,
                                      f"the gate ran at {gate_head}, but these files changed "
                                      f"since: {', '.join(code[:8])} — re-run the gate on the "
                                      f"committed code (R-C)", revision)
        if not changed:
            return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", PASS, True, rel,
                                      f"GATE {spec.task_id} PASS at {gate_head}; nothing changed "
                                      f"since", revision)
        return VerificationResult(f"{self.CHECK_PREFIX}.gate_bound_to_head", PASS, True, rel,
                                  f"GATE {spec.task_id} PASS at {gate_head}; only evidence/memory/"
                                  f"plan files changed since the gate: {', '.join(changed[:8])}"
                                  + (f" (+{len(changed) - 8} more)" if len(changed) > 8 else ""),
                                  revision)

    # one `lune run tests/lune/run.luau` took ~12 min on the workstation (1588 specs,
    # 2026-10-27, with sessions running beside it); 600 s timed out and made the
    # required au.lune check UNKNOWN on every verify. [animaluprising] lune_timeout_s
    LUNE_TIMEOUT_S = 1800

    def _lune_timeout(self) -> int:
        try:
            return max(60, int(self.cfg.get("lune_timeout_s") or self.LUNE_TIMEOUT_S))
        except (TypeError, ValueError):
            return self.LUNE_TIMEOUT_S

    def _lune_reuse(self) -> bool:
        """[animaluprising] lune_reuse (default true): carry a Lune PASS to a
        revision whose Lune inputs are the same (lune_cache.py)."""
        v = self.cfg.get("lune_reuse", True)
        return str(v).strip().lower() not in ("0", "false", "no", "off", "")

    def _lune_workers(self) -> int | None:
        """[animaluprising] lune_workers: AU_LUNE_WORKERS for run.luau's parallel
        mode; unset leaves the environment alone."""
        try:
            n = int(self.cfg.get("lune_workers") or 0)
        except (TypeError, ValueError):
            return None
        return n if n >= 1 else None

    # the whole summary line is the row's detail: with AU's per-spec cache it says how
    # many were reused, e.g. "LUNE 1588/1588 PASS (9120 ms) (1490 cached, 98 run)"
    @property
    def LUNE_RUNS(self):
        return ((f"{self.CHECK_PREFIX}.lune", "normal", [], r"^LUNE \d+/\d+ PASS[^\r\n]*"),
                (f"{self.CHECK_PREFIX}.lune_negative", "negative", ["--", "--negative"],
                 r"^NEGATIVE CONTROL PASS[^\r\n]*"))

    def _lune(self, spec: TaskSpec, revision: str) -> list:
        """The Lune suite and its negative control, side by side. A PASS whose
        inputs are unchanged is carried instead of run again."""
        lune = self.cfg.get("lune") or shutil.which("lune")
        if not lune:
            return [VerificationResult(f"{self.CHECK_PREFIX}.lune", UNKNOWN, True, "", "lune not on PATH (rokit "
                                       "install)", revision)]
        edir = evidence_dir(self.state_dir, self.p.id, spec.task_id, revision)
        cpath = lune_cache.cache_path(self.state_dir, self.p.id)
        version = self._lune_version(lune) if self._lune_reuse() else ""
        info = lune_cache.input_key(self.p.workspace, revision, version) if version else None
        out, todo = [None] * len(self.LUNE_RUNS), []
        from ...check_progress import carried, track
        label = {"normal": "Lune suite", "negative": "Lune negative control"}
        for i, (name, mode, args, pat) in enumerate(self.LUNE_RUNS):
            key = lune_cache.mode_key(info, mode)
            hit = self._lune_carried(name, pat, key, cpath, edir, revision) if key else None
            if hit is not None:
                carried(self.p.id, spec.task_id, label.get(mode, name))
                out[i] = hit
            else:
                todo.append((i, name, mode, args, pat, key))
        workers = self._lune_workers()
        jobs = []
        for i, name, mode, args, pat, key in todo:
            n = workers
            if n and len(todo) > 1:
                # the negative control is small: one worker, the suite the rest
                n = 1 if mode == "negative" else max(1, n - 1)
            lab = label.get(mode, name)
            jobs.append(lambda name=name, mode=mode, args=args, pat=pat, n=n, lab=lab: track(
                self.p.id, spec.task_id, lab,
                lambda: [self._lune_run(lune, name, args, pat, n, edir, revision,
                                        progress=self._lune_progress(spec.task_id, lab,
                                                                     mode))]))
        for (i, *_), rows in zip(todo, _concurrently(jobs)):
            out[i] = rows[0]
        if any(t[5] for t in todo):
            self._lune_store(todo, out, info, cpath, revision, version)
        return out

    def try_broken_lines(self, base: str, head: str, files: list, count: int) -> dict:
        """[automation] broken_lines: would the Lune specs notice a wrong line? (broken_lines.py)"""
        from . import broken_lines
        return broken_lines.try_lines(self, base, head, files, count)

    def fixed_tasks(self):
        """[automation] fixed_tasks: small test tasks cut from this game's past (fixed_tasks.py)"""
        from . import fixed_tasks
        return fixed_tasks.Game(self)

    def _lune_version(self, lune: str) -> str:
        try:
            r = subprocess.run([lune, "--version"], capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return (r.stdout or "").strip() if r.returncode == 0 else ""

    def _lune_carried(self, name, pat, key, cpath, edir, revision):
        """This revision's row from a cached PASS with the same key, or None."""
        e = lune_cache.get(cpath, key)
        # v0.181.370: only a PASS stored under the last-line-and-exit-code rule; one stored
        # before it was judged by any matching line and is run again
        if not e or e.get("rule") != LUNE_PASS_RULE or e.get("result") != PASS:
            return None
        src = e.get("log") or ""
        try:
            with open(src, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return None                          # its log is gone: run again
        if self._lune_result(name, pat, text, 0, src, revision, time.time()).result != PASS:
            return None                          # its runner's own last line is not a pass
        rev = str(e.get("rev") or "")[:12]
        log = os.path.join(edir, name + ".log")
        if os.path.normcase(os.path.abspath(src)) != os.path.normcase(os.path.abspath(log)):
            with open(log, "w", encoding="utf-8") as f:
                f.write(f"# carried from {src} (run at {rev}, same Lune inputs, "
                        f"key {key[:16]})\n{text}")
        detail = (f"carried from a run at {rev} with the same inputs (key {key[:16]}): "
                  f"{e.get('detail', '')}; original log {src}")
        return VerificationResult(name, PASS, True, log, detail, revision)

    def _lune_progress(self, task_id: str, label: str, mode: str):
        """A callback that turns the log's lines so far into live counts
        (check_progress.counts), with the last full run's total while it runs."""
        from ... import check_progress, live_tests
        key = "lune:negative" if mode == "negative" else "lune:full"

        def cb(c, final: bool = False):
            row = c.row()
            if mode == "negative":
                # every spec must FAIL here: a FAIL line is the expected outcome and
                # a PASS line is the problem
                row["pass"], row["fail"] = row["fail"] + c.expected, row["pass"]
            if final:
                if c.result and row.get("total"):
                    live_tests.remember_total(self.state_dir, key, row["total"])
            elif row.get("total") is None:
                row["total"] = live_tests._known_total(self.state_dir, key)
                row["estimated"] = row["total"] is not None or None
                if row["total"] is not None and row["done"] > row["total"]:
                    row["total"] = row["estimated"] = None
            check_progress.counts(self.p.id, task_id, label, row)
        return cb

    LUNE_POLL_S = 1.0

    def _lune_watch(self, log: str, progress, stop):
        """Read the log as Lune writes it and report the counts every second."""
        import threading
        from ...live_tests import read

        def loop():
            while not stop.wait(self.LUNE_POLL_S):
                c = read(log)
                if c is not None:
                    progress(c)
        th = threading.Thread(target=contextvars.copy_context().run, args=(loop,), daemon=True,
                              name="lune-progress")
        th.start()
        return th

    def _lune_run(self, lune, name, args, pat, workers, edir, revision, progress=None):
        """One Lune run. Its output goes straight to the evidence log, so the
        control center can count the tests while it runs (2026-10-27)."""
        host = str(getattr(self.p, "__dict__", {}).get("lane_host") or "")
        if host:                    # Distributed Foundry phase c: a lane on a slot runs it there
            return self._lune_run_remote(host, name, args, pat, workers, edir, revision, progress)
        import threading
        log = self._run_log(edir, name)
        env = dict(os.environ, **{k: str(workers) for k in self._env_names("LUNE_WORKERS")}) \
            if workers else None
        # 2026-11-14 item 24b: only with shared_lune_cache AND shared_lune_cache_workstation: the same
        # spec cache folder as the gate's host half (run.luau's AU_LUNE_CACHE_DIR)
        from ...studio_calls import shared_lune_env
        extra = shared_lune_env(self.p, self.state_dir)
        if extra:
            env = dict(env if env is not None else os.environ, **extra)
        t0 = time.time()
        stop, th = threading.Event(), None
        try:
            with open(log, "w", encoding="utf-8") as out:
                if progress:
                    th = self._lune_watch(log, progress, stop)
                try:
                    # E: its own job object (killed with the coordinator), its own log
                    r = procjob.run([lune, "run", "tests/lune/run.luau", *args],
                                    cwd=self.p.workspace, stdout=out,
                                    stderr=subprocess.STDOUT, env=env,
                                    timeout=self._lune_timeout())
                finally:
                    stop.set()
            if r.stdout is not None or r.stderr is not None:
                text = _text(r.stdout) + _text(r.stderr)     # a runner that captured it
                with open(log, "w", encoding="utf-8") as f:
                    f.write(text)
            else:
                with open(log, encoding="utf-8", errors="replace") as f:
                    text = f.read()
        except (OSError, subprocess.TimeoutExpired) as e:
            stop.set()
            return VerificationResult(name, UNKNOWN, True, "", str(e), revision)
        finally:
            if th is not None:
                th.join(timeout=5)
        if progress:
            from ...live_tests import Counts
            c = Counts()
            c.feed(text + "\n")
            progress(c, final=True)
        return self._lune_result(name, pat, text, r.returncode, log, revision, t0)

    @staticmethod
    def _lune_result(name, pat, text, rc, log, revision, t0):
        """PASS needs both: the runner's line and its exit code 0. A run that printed the line and
        then failed is not a pass."""
        # the runner's own line is the last one of that form: a spec can print one too
        last = [m for m in re.finditer(pat.replace("PASS", "(?:PASS|FAIL)"), text, re.M)]
        ok = re.match(pat, last[-1].group(0)) if last else None
        detail = last[-1].group(0) if last else text[-500:]
        if ok and rc != 0:
            detail = f"exit code {rc} after: {detail}"
        return VerificationResult(name, PASS if ok and rc == 0 else FAIL, True, log, detail,
                                  revision, duration_ms=int((time.time() - t0) * 1000))

    def _lune_run_remote(self, host, name, args, pat, workers, edir, revision, progress=None):
        """Distributed Foundry phase c: a lane whose worktree is on a slot runs its Lune rows on
        that slot (the lane agent's `lune` job, with the lane's own warm spec cache), so the
        CPU stays off this machine. The log, the verdict and the live counts are made here
        exactly as for a local run; a slot that does not finish is UNKNOWN, never PASS."""
        from ... import lane_tunnel
        from ...adapters.remote_git import LaneAgent
        from ...lane_fetch import wait_job
        log = self._run_log(edir, name)
        agent = LaneAgent(lambda: lane_tunnel.MANAGER.endpoint(host, "agent"), name=host)
        lane = str(self.p.__dict__.get("track") or "")
        timeout = self._lune_timeout()
        t0 = time.time()
        jargs = {"args": [str(a) for a in args], "workers": workers or 0, "timeout": timeout}
        prefixes = [n[:-len("_LUNE_WORKERS")] for n in self._env_names("LUNE_WORKERS")]
        if prefixes != ["AU"]:                    # v0.181.304: a kit game's env names
            jargs["env_prefixes"] = prefixes
        job = wait_job(agent, self.p.id, lane, "lune", jargs, wait_s=float(timeout) + 120)
        text = (job.get("output") or "").replace("\r\n", "\n")
        with open(log, "w", encoding="utf-8") as f:
            f.write(text)
        if job.get("state") in ("unreachable", "waiting") or job.get("rc") in (None, 124, 127):
            return VerificationResult(name, UNKNOWN, True, log,
                                      f"Lune on {host} did not finish ({job.get('state')}, rc "
                                      f"{job.get('rc')}): {text[-300:]}", revision)
        if progress:
            from ...live_tests import Counts
            c = Counts()
            c.feed(text + "\n")
            progress(c, final=True)
        return self._lune_result(name, pat, text, job.get("rc"), log, revision, t0)

    def _lune_store(self, todo, out, info, cpath, revision, version):
        """Cache the PASS rows; a PASS only when the inputs didn't move while it
        ran. FAIL/UNKNOWN drop the key."""
        after = lune_cache.input_key(self.p.workspace, revision, version)
        same = bool(after.get("key")) and after.get("key") == (info or {}).get("key")
        for i, name, mode, args, pat, key in todo:
            res = out[i]
            if not key or (res.result == PASS and not same):
                continue
            try:
                lune_cache.put(cpath, key, {"result": res.result, "rev": revision,
                                            "log": res.evidence, "detail": res.detail,
                                            "check": name, "lune": version,
                                            "rule": LUNE_PASS_RULE})
            except OSError:
                pass

    # what a session's runs write as they go: AU's command runner (tools/guard/run.py)
    # logs every Lune / gate run there, and the Studio half of a gate writes its raw CALL
    # lines to the sprint's studio_lines file (SESSION_CORE: append as each CALL returns)
    LIVE_TEST_SOURCES = ("tmp/guard/cmd/*.log", "tmp/guard/lune/*.log", "docs/progress/{task}_studio_lines.txt")

    def live_test_sources(self, task_id: str) -> list:
        v = self.cfg.get("live_test_sources")
        return list(v) if isinstance(v, list) else list(self.LIVE_TEST_SOURCES)

    def session_audit(self, spec: TaskSpec, session_id: str, transcript: list,
                      revision: str) -> list:
        """checkpoint.py's own rules over the Kilo session (advisory: a STOP is
        shown to the reviewer and in the findings, the code checks decide)."""
        if not transcript:
            return []
        from .kilo_checkpoint import audit
        try:
            text, level = audit(self.p.workspace, session_id, transcript)
        except Exception as e:                                    # noqa: BLE001
            return [VerificationResult(f"{self.CHECK_PREFIX}.kilo_checkpoint", UNKNOWN, False, "",
                                       f"checkpoint adapter failed: {e}", revision)]
        log = os.path.join(evidence_dir(self.state_dir, self.p.id, spec.task_id, revision),
                           f"kilo_checkpoint-{session_id}.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write(text)
        verdict = text.strip().splitlines()[-1] if text.strip() else "VERDICT UNKNOWN"
        return [VerificationResult(f"{self.CHECK_PREFIX}.kilo_checkpoint", FAIL if level >= 2 else PASS, False, log,
                                   verdict + "\n" + "\n".join(text.splitlines()[1:8]), revision)]

    LIVE_CHECKPOINT = ".plan/tmp/kilo_checkpoint.txt"

    def live_session_audit(self, session_id: str, transcript: list, revision: str) -> str:
        """The same audit while the session works, written for the implementer
        to read (git-ignored, read-only): it never calls the Kilo server itself,
        which needs the coordinator's password. Returns the path written."""
        from .kilo_checkpoint import audit
        text, _level = audit(self.p.workspace, session_id, transcript)
        path = os.path.join(self.p.workspace, *self.LIVE_CHECKPOINT.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        body = (f"# KILO-CHECKPOINT written by the coordinator for session kilo:{session_id}\n"
                f"# at {stamp} (HEAD {revision[:12]}); refreshed while the session works.\n"
                f"# Read-only: do not edit, and do not call the Kilo server for this.\n\n"
                + text.rstrip() + "\n")
        tmp = path + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        if os.path.exists(path):
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)   # Windows: a read-only file can't be replaced
        os.replace(tmp, path)
        os.chmod(path, stat.S_IREAD)
        return path

    def closeout_mode(self) -> str:
        return "session"

    # B7 (2026-10-21): the coordinator templates the CLOSE duties itself; the CLOSE
    # session above runs only when this fails (closeout_template.py, engine._closing)
    def closeout_template(self, spec: TaskSpec, ctx: dict) -> dict:
        from . import closeout_template
        return closeout_template.build(self, spec, ctx)

    def closeout_template_finish(self, spec: TaskSpec, ctx: dict) -> dict:
        from . import closeout_template
        return closeout_template.finish(self, spec, ctx)

    def review_extra(self, spec: TaskSpec, revision: str) -> str:
        parts = []
        rel = f"docs/progress/{spec.task_id}_EVIDENCE_RAW.log"
        try:
            ev = self._read(rel)
            i = ev.rfind("=== GATE FINISH ===")
            parts.append(f"### Last gate summary ({rel})\n```\n{ev[i:i + 6000] if i >= 0 else ev[-4000:]}\n```")
        except OSError:
            parts.append(f"{rel}: missing")
        return "\n\n".join(parts)

    # -- review evidence bound to the reviewed commit -----------------------------------

    def review_evidence(self, spec: TaskSpec, revision: str, ws) -> list[dict]:
        """Evidence for the BUILD review, read ONLY from `revision` (git show /
        ls-tree), never the working tree: the last gate block and raw suite
        verdict/tally lines of the evidence log, the captures the plan requires
        vs. those committed, and the plan's BUILD checklist. Raw lines are quoted
        with their line numbers; nothing is summarised into a verdict. Missing
        files are explicit items, stale gate bindings are marked stale, and cut
        text is flagged truncated."""
        t = spec.task_id
        cap = int(self.cfg.get("review_evidence_item_chars") or EVIDENCE_ITEM_CHARS)
        items: list[dict] = []
        plan_rel = spec.data.get("plan") or f"docs/progress/{t}_PLAN.md"
        plan = ws.show_at(revision, plan_rel)
        plan_blob = ws.blob_at(revision, plan_rel) if plan is not None else ""
        items += self._log_evidence(spec, revision, ws, cap)
        items += self._capture_evidence(spec, revision, ws, plan, cap)
        if plan is None:
            items.append(evidence_item(f"{t} plan BUILD checklist", path=plan_rel,
                                       revision=revision, status="missing", priority=0,
                                       note=f"{plan_rel} does not exist at {revision[:12]}"))
        else:
            items.append(self._checklist_evidence(spec, revision, plan_rel, plan_blob, plan, cap))
        return items

    def _log_evidence(self, spec: TaskSpec, revision: str, ws, cap: int) -> list[dict]:
        t = spec.task_id
        rel = f"docs/progress/{t}_EVIDENCE_RAW.log"
        ev = ws.show_at(revision, rel)
        if ev is None:
            note = f"{rel} does not exist at {revision[:12]}: no gate or suite evidence"
            return [evidence_item(f"{t} last gate block", path=rel, revision=revision,
                                  status="missing", priority=0, note=note),
                    evidence_item(f"{t} suite verdict lines", path=rel, revision=revision,
                                  status="missing", priority=1, note=note)]
        blob = ws.blob_at(revision, rel) or ""
        lines = _lines(ev)
        head = f"# {rel}@{revision} blob {blob} (raw lines, 1-based line numbers)"
        out = []

        # a. the last === GATE FINISH === block
        start = max((i for i, l in enumerate(lines) if "=== GATE FINISH ===" in l), default=-1)
        if start < 0:
            body, cut, _ = bound_text(_numbered(lines, range(max(0, len(lines) - 40), len(lines))),
                                      cap, keep="tail")
            out.append(evidence_item(f"{t} last gate block", path=rel, revision=revision, blob=blob,
                                     lines=f"{max(1, len(lines) - 39)}-{len(lines)}",
                                     text=head + "\n" + body, status="missing", truncated=cut,
                                     priority=0, note="no '=== GATE FINISH ===' marker in the log "
                                     "at this revision; the last 40 raw lines are shown instead"))
        else:
            verdict_re = re.compile(r"^GATE %s (PASS|FAIL)\b" % re.escape(t))
            # gate.ps1 may append the current session's Studio transcript between
            # its FINISH rows and final verdict. Admit that one explicitly named
            # transcript only when its task and HEAD agree with this gate; a
            # generic/new session remains a boundary, never a source of a later
            # verdict for an incomplete finish block.
            preamble = max((i for i in range(start)
                            if re.match(r"^=== GATE (?:RUN|START|FINISH)\b", lines[i])
                            or re.match(r"^GATE RUN\b", lines[i])
                            or re.match(r"^GATE \S+ (?:PASS|FAIL)\b", lines[i])), default=-1)
            gate_heads = re.findall(r"^PASS: GATE HEAD ([0-9a-f]{7,40})",
                                    "\n".join(lines[preamble + 1:start]), re.M)
            inline_studio = re.compile(
                r"^SESSION\s+\d+\s+studio lines\s+\(coordinator run "
                + re.escape(t) + r"-a\d+-[\w-]+ attempt \d+\), HEAD ([0-9a-f]{7,40})\b")
            admitted_studio = False
            end = min(len(lines) - 1, start + 300)
            for j in range(start + 1, end + 1):
                if verdict_re.match(lines[j].strip()):
                    end = j
                    break
                if _SESSION.match(lines[j]):
                    # Inline Studio transcripts label quoted historical verdict
                    # lines with dashed headings; those are attribution inside
                    # the current transcript, not a new session/run boundary.
                    if admitted_studio and re.match(r"^--- SESSION\b.*---\s*$", lines[j]):
                        continue
                    embedded = inline_studio.match(lines[j])
                    named = embedded.group(1) if embedded else ""
                    bound = gate_heads[-1] if gate_heads else ""
                    if (not admitted_studio and named and bound
                            and (named.startswith(bound) or bound.startswith(named))):
                        admitted_studio = True
                        continue
                    end = j - 1
                    break
                if (lines[j].startswith("=== GATE")
                        or re.match(r"^GATE RUN\b", lines[j])
                        or re.match(r"^PASS: GATE HEAD\b", lines[j])
                        or re.match(r"^GATE \S+ (?:PASS|FAIL)\b", lines[j])):
                    end = j - 1
                    break
            body, cut, omitted = bound_text(_numbered(lines, range(start, end + 1)), cap)
            status, notes = self._gate_staleness(spec, ev, lines[start:end + 1], revision, ws)
            if not verdict_re.match(lines[end].strip()):
                notes.append(f"this block has no 'GATE {t} PASS|FAIL' line")
                if status == "ok":
                    status = "unverified"
            if cut:
                notes.append(f"{omitted} lines of the block cut")
            scripted = next((m for m in (_SCRIPTED_RUN.match(x) for x in lines[start:end + 1])
                             if m and m.group(1) == t), None)
            if scripted:
                # [studio_calls]: the review sees who ran the Studio half
                notes.append(f"scripted Studio half: executor studio_gate, run {scripted.group(3)} "
                             f"at {scripted.group(2)[:12]}; the coordinator ran every CALL and "
                             f"-Finish with no session watching and recorded verified ledger "
                             f"records carrying the lines file's sha256 (provenance)")
            out.append(evidence_item(f"{t} last gate block", path=rel, revision=revision, blob=blob,
                                     lines=f"{start + 1}-{end + 1}", text=head + "\n" + body,
                                     status=status, truncated=cut, priority=0,
                                     note="; ".join(notes)))

        # b. suite verdict / tally material, quoted raw
        hits = [i for i, l in enumerate(lines) if _suite_line(l, t)]
        max_lines = int(self.cfg.get("review_suite_lines") or 400)
        kept = hits[-max_lines:]
        body, cut, omitted = bound_text(_numbered(lines, kept), cap, keep="tail")
        cut = cut or len(kept) < len(hits)
        shown = len(kept) - omitted
        note = (f"{len(hits)} SESSION / suite verdict / tally lines of {len(lines)} quoted raw; "
                "no verdict is inferred from individual PASS lines")
        if cut:
            note += f"; only the last {shown} matching lines are shown"
        out.append(evidence_item(f"{t} suite verdict lines", path=rel, revision=revision,
                                 blob=blob,
                                 lines=f"{kept[-shown] + 1}-{kept[-1] + 1}" if shown else "",
                                 text=head + "\n" + body if shown else head,
                                 status="ok" if hits else "missing", truncated=cut, priority=1,
                                 note=note if hits else "no SESSION, suite verdict or tally "
                                 "lines in the log at this revision"))
        return out

    def _gate_staleness(self, spec: TaskSpec, ev: str, block: list[str], revision: str,
                        ws) -> tuple[str, list[str]]:
        """Is the gate bound to the reviewed commit? The same rule as
        _gate_binding (only closeout-exempt files may change since the gate's
        HEAD), plus: every revision the gate names (GATE HEAD, a source /
        baseline sha in the block) must be the reviewed commit or its ancestor."""
        t = spec.task_id
        last, heads = _gate_verdict_and_heads(ev, t)
        notes = [f"last verdict line: {last.group(0)}" if last else
                 f"no 'GATE {t} PASS|FAIL' verdict line in the log"]
        named = ([("GATE HEAD", heads[-1])] if heads else [])
        for line in block:
            for m in _BASELINE.finditer(line):
                if all(m.group(1) != s for _, s in named):
                    named.append((m.group(0).split(m.group(1))[0].strip(" :=") or "baseline",
                                  m.group(1)))
        if not heads:
            notes.append("no 'PASS: GATE HEAD <sha>' before the verdict: the gate is not bound "
                         "to a revision")
        status = "ok" if heads else "unverified"
        exempt = self.gate_noncode(spec)
        for label, sha in named:
            full = ws.run("rev-parse", "--verify", "--quiet", sha + "^{commit}",
                          check=False).strip()
            if not full:
                status = "stale"
                notes.append(f"{label} {sha} is not a commit in this repository")
                continue
            if full != revision and not ws.is_ancestor(full, revision):
                status = "stale"
                notes.append(f"{label} {sha} is not the reviewed commit {revision[:12]} or an "
                             f"ancestor of it")
                continue
            code = [c for c in ws.changed_files(full, revision) if not matches_any(c, exempt)]
            if code:
                status = "stale"
                notes.append(f"{label} {sha}: these files changed since: "
                             f"{', '.join(code[:8])}" + (" ..." if len(code) > 8 else ""))
            else:
                notes.append(f"{label} {sha} is bound to {revision[:12]} (only closeout-exempt "
                             f"files changed since)")
        return status, notes

    def _capture_evidence(self, spec: TaskSpec, revision: str, ws, plan, cap: int) -> list[dict]:
        t = spec.task_id
        d = f"docs/evidence/{t}"
        present = dict(ws.ls_tree_at(revision, d))
        required = [s for s in spec.scope if s.startswith(d + "/") and not _is_glob(s)
                    and s.lower().endswith(evidence_images.EXT)]
        globs = [s for s in spec.scope if s.startswith(d + "/") and _is_glob(s)]
        if plan:
            for m in re.finditer(r"docs/evidence/%s/[\w./-]+\.(?:png|jpe?g|webp)" % re.escape(t),
                                 self._acceptance(t, plan), re.I):
                if m.group(0) not in required:
                    required.append(m.group(0))
        missing = [r for r in required if r not in present]
        listing = "\n".join(f"{p}  blob {b}" + ("  (required)" if p in required else "")
                            for p, b in sorted(present.items()))
        body, cut, omitted = bound_text(f"# {d}/ @ {revision}\n" + (listing or "(no files)"), cap)
        notes = [f"{len(present)} files committed, {len(required)} required by the plan's file "
                 f"list / acceptance lines, {len(missing)} missing"]
        if globs:
            notes.append("scope globs (not checked file by file): " + ", ".join(globs))
        if cut:
            notes.append(f"{omitted} listing lines cut")
        status = "ok"
        if not present and (required or spec.data.get("visual")):
            status = "missing"
            if not required:
                # 2026-11-02 GF-LIVE2: a visual sprint whose plan names no frame got "0 files
                # committed, 0 required ..., 0 missing" three attempts running; the session read
                # it as nothing missing and the Lead was called. Say what is needed.
                notes.insert(0, f"VISUAL SPRINT WITH NO CAPTURE: commit at least one screenshot "
                                f"under {d}/ of the screen(s) the acceptance lines describe "
                                f"(the check prints `CAPTURE_READY {d}/<name>_<WxH>{self.picture_ext} "
                                f"runtime=playtest`); the plan names no frame file, so any "
                                f"name is accepted, but none may be absent")
        out = [evidence_item(f"{t} evidence captures", path=d + "/", revision=revision,
                             text=body, status=status, truncated=cut, priority=2,
                             note="; ".join(notes))]
        for r in missing:
            out.append(evidence_item(f"Required capture {r}", path=r, revision=revision,
                                     status="missing", priority=0,
                                     note=f"required by the plan; not in the tree at "
                                          f"{revision[:12]}"))
        return out

    def _checklist_evidence(self, spec: TaskSpec, revision: str, rel: str, blob: str,
                            plan: str, cap: int) -> dict:
        main = _checklist_lines(plan)
        section = bool(main)
        if not main:
            main = [(i, l) for i, l in enumerate(_lines(plan)) if _TICK.match(l)]
        ticked = sum(1 for _, l in main if checklist_mark(l) == "done")
        partial = sum(1 for _, l in main if checklist_mark(l) == "partial")
        body, cut, omitted = bound_text(
            f"# {rel}@{revision} blob {blob}\n" + "\n".join(f"{i + 1}: {l}" for i, l in main), cap)
        notes = [f"{ticked} of {len(main)} items ticked"
                 + (f"; {partial} in progress ([~]: partly done, still open)" if partial else "")
                 + ("" if section else " (no '## Checklist' section; all checkbox lines shown)")]
        if main:
            notes.append(f"the final item (line {main[-1][0] + 1}) is the CLOSE step, reserved for "
                         "the CLOSE session; it is not expected ticked at BUILD")
        if cut:
            notes.append(f"{omitted} lines cut")
        return evidence_item(f"{spec.task_id} plan BUILD checklist", path=rel, revision=revision,
                             blob=blob,
                             lines=f"{main[0][0] + 1}-{main[-1][0] + 1}" if main else "",
                             text=body, status="ok" if main else "missing", truncated=cut,
                             priority=1, note="; ".join(notes) if main else
                             f"no checklist lines in {rel} at {revision[:12]}")

    def session_permissions(self, spec: TaskSpec, phase: str) -> list[dict]:
        rules = super().session_permissions(spec, phase)
        # never: credentials folder, force pushes, hooks bypass (also blocked by the hooks)
        rules += [{"permission": "read", "pattern": self._secrets_deny(), "action": "deny"},
                  {"permission": "bash", "pattern": "git push --force*", "action": "deny"},
                  {"permission": "bash", "pattern": "git push -f*", "action": "deny"},
                  {"permission": "bash", "pattern": "git commit --no-verify*", "action": "deny"},
                  {"permission": "bash", "pattern": "git push --tags*", "action": "deny"},
                  {"permission": "bash", "pattern": "git tag*", "action": "deny"},
                  # 2026-10-27 (Victor): the coordinator pushes master after closeout
                  # verification; no session pushes, in any phase (CLOSE included)
                  {"permission": "bash", "pattern": "git push*", "action": "deny"}]
        # gap 9: a matching AS- implementer may call the au-builder subagent (after the role
        # rules, so their `task` deny doesn't win)
        from ...builder import session_rules as builder_rules
        rules += builder_rules(self.p, spec.task_id, self.ROLE_OF_PHASE.get(phase, "implementer"))
        return rules

    def doctor(self) -> list:
        out = []
        try:
            rules = self._read("AGENT_RULES.md")
            out.append((PASS if AMENDMENT_MARKER in rules else "WARN", "rule amendment",
                        "present" if AMENDMENT_MARKER in rules else
                        f"missing ({AMENDMENT_MARKER}); sprints won't start until it is applied"))
        except OSError as e:
            out.append((FAIL, "AGENT_RULES.md", str(e)))
        try:
            self._done_check_module()
            out.append((PASS, "done_check.py", "importable (plan parsing)"))
        except Exception as e:                                    # noqa: BLE001
            out.append((FAIL, "done_check.py", str(e)))
        for rel in ("kilo.jsonc", self.KILO_RULE_FILE, "tools/gate.ps1",
                    "tests/GateRunner.lua", "tests/lune/run.luau"):
            ok = os.path.exists(os.path.join(self.p.workspace, rel))
            out.append((PASS if ok else ("WARN" if rel.startswith(("kilo", ".kilo")) else FAIL),
                        rel, "present" if ok else "missing"))
        hooks = subprocess.run(["git", "-C", self.p.workspace, "config", "core.hooksPath"],
                               capture_output=True, text=True).stdout.strip()
        out.append((PASS if hooks == "tools/hooks" else "WARN", "commit hooks",
                    f"core.hooksPath = {hooks or '(unset)'}"))
        out.append((PASS if shutil.which("lune") else "WARN", "lune",
                    shutil.which("lune") or "not on PATH (Lune checks will be UNKNOWN)"))
        out.extend(self.port_drift())
        out.extend(self.id_drift())
        return out

    def id_drift(self) -> list:
        """v0.181.367: the gate plays only the TEST place and never LIVE; the ids are kept in the
        project's [roblox] settings and in game.toml [ids]. A WARN when the two differ, or name
        one place as both TEST and LIVE (nothing for a game with no game.toml and no ids, such as
        AnimalUprising)."""
        from . import place_rule as PR
        got = PR.notes(self.p)
        if got is None:
            return []
        if got:
            return [("WARN", "place ids", "; ".join(got))]
        return [(PASS, "place ids", "the project's place ids are set and agree with game.toml "
                                    "where it has them")]

    def port_drift(self) -> list:
        """v0.181.340 (gap audit): the game's tools read game.toml [ports]; the project's
        [roblox] rojo_port and push_bridge_port are what the router counts as taken when it
        picks a new game's ports. A WARN when they differ (nothing for a game with no
        game.toml, such as AnimalUprising)."""
        path = os.path.join(self.p.workspace, "game.toml")
        if not os.path.exists(path):
            return []
        try:
            import tomllib
            with open(path, "rb") as f:
                ports = tomllib.load(f).get("ports") or {}
        except (OSError, ValueError) as e:
            return [("WARN", "ports", f"game.toml could not be read ({e})")]
        if not isinstance(ports, dict):
            return [("WARN", "ports", "game.toml [ports] is not a table")]
        from foundry_coordinator.newgame import DEFAULT_PUSH_BRIDGE_PORT, DEFAULT_ROJO_PORT
        gaps = []
        for key, setting, default in (("rojo", "rojo_port", DEFAULT_ROJO_PORT),
                                      ("push_bridge", "push_bridge_port",
                                       DEFAULT_PUSH_BRIDGE_PORT)):
            want = self.cfg.get(setting, default)
            have = ports.get(key)
            if have is not None and str(have) != str(want):
                gaps.append(f"game.toml [ports] {key} = {have}, the project's roblox.{setting} "
                            f"= {want}")
        if gaps:
            return [("WARN", "ports", "; ".join(gaps) + ": the game's tools use game.toml; set "
                     "the project setting to match (Project settings -> Roblox) so the router "
                     "never gives another game the same port")]
        return [(PASS, "ports", "game.toml [ports] match the project settings")]

    # -- evidence / lifecycle contract (v0.122; every hook optional, engine uses getattr) ----
    #
    # Check ids:   suite:<SUITE>       GateRunner.tally verdict (SUITE .. VERDICT) or the
    #                                  explicit "PASS:|FAIL:|SKIP: GATE suite <SUITE>" line
    #              regression:<SUITE>  "GATE regression <SUITE> - pass= skip= fail=" tally
    #              gate:<TASK>         gate.ps1 "GATE <TASK> PASS|FAIL" (+ GATE HEAD before it)
    #              boot:server|client  GateRunner.boot() "BOOT(vm) loaded= errors=" + PASS:/FAIL:
    #              call:<SUITE>:<seq>  one GateRunner CALL of a stateful chain (seq from the
    #                                  run(<SUITE>) CALL plan; call:<SUITE>:<fn> when unknown)
    #              plan:<SUITE>        the run(<SUITE>) CALL plan itself (result NA)
    #              runtime:verify_live GateRunner.verifyLive VERIFY tally (loaded source vs map)
    #              lune                "LUNE n/m PASS|FAIL"
    #              capture:<path>      capture-window.ps1 "Saved: <path>" (+ VALID=)
    # A result comes only from such verdict / tally lines. Individual PASS:/FAIL: lines give
    # UNKNOWN with counts, never PASS. A PASS its own counts contradict (fail > 0, or
    # pass != expect) is UNKNOWN. Verdict sources (_source_exclusion): a Studio/runtime MCP
    # tool, or a shell chain (&& ; | and powershell/pwsh/cmd/sh wrappers unwrapped) that
    # ran tools/gate.ps1 (or `lune run`, for the lune tally only) and reads no file outside
    # a pipe; anything else is read_only_command / not_verdict_source. A verdict line found
    # in the input, verbatim or as string literals holding all its verdict words, is
    # verdict_in_input. Boot and verifyLive use the last report in the output.

    def classify_tool_result(self, view: dict, ctx: dict | None = None) -> list[dict]:
        """One completed tool call -> check records (pure parsing; never infers a
        verdict from prose or from individual PASS lines)."""
        ctx = ctx or {}
        view = view or {}
        task = ctx.get("task_id") or ""
        inp = _view_input(view)
        tool = str(view.get("tool") or "")
        lines, _structured = _decode_output(view.get("output"))
        text = "\n".join(lines)
        recs: list[dict] = []

        def rec(check_id, kind, result=UNKNOWN, **kw):
            r = {"check_id": check_id, "check_kind": kind, "chain_id": None, "seq": None,
                 "prereqs": [], "result": result, "counts": None, "exclusion": None,
                 "runtime_hint": None, "artifact_path": None, "lines": []}
            r.update(kw)
            if kind in ("suite", "regression", "lune"):          # counts must agree with it
                r["result"], why = _count_check(r["result"], r["counts"])
                if why:
                    r["note"] = why
            recs.append(r)
            return r

        # 1. explicit suite verdicts (GateRunner.tally) and GATE suite lines
        suites: dict[str, dict] = {}
        for i, l in enumerate(lines):
            s = l.strip()
            m = _SUITE_VERDICT.match(s)
            if m:
                counts = {"pass": int(m.group(2)), "fail": int(m.group(3))}
                if m.group(4) is not None:
                    counts["expect"] = int(m.group(4))
                if m.group(5) is not None:
                    counts["designed_fails"] = int(m.group(5))
                suites[m.group(1)] = rec(f"suite:{m.group(1)}", "suite", m.group(6),
                                         counts=counts, chain_id=m.group(1), lines=[s])
                continue
            m = _GATE_SUITE.match(s)
            if m:
                verdict = {"PASS": PASS, "FAIL": FAIL}.get(m.group(1), "NA")
                r = suites.get(m.group(2))
                if r is None:
                    suites[m.group(2)] = rec(f"suite:{m.group(2)}", "suite", verdict,
                                             chain_id=m.group(2), lines=[s])
                else:
                    r["lines"].append(s)
                    if r["result"] != verdict:            # the two verdict lines disagree
                        r["result"] = UNKNOWN
                        r["note"] = "; ".join(x for x in (
                            r.get("note"), "SUITE verdict and GATE suite line disagree") if x)
                continue
            m = _GATE_REGRESSION.match(s)
            if m:
                rec(f"regression:{m.group(1)}", "regression",
                    _regression_verdict(lines, m.group(1)),
                    counts={"pass": int(m.group(2)), "skip": int(m.group(3)),
                            "fail": int(m.group(4))}, lines=[s])
                continue
            m = _SHORT_TALLY.match(s)
            if m and m.group(1) not in suites:
                suites[m.group(1)] = rec(f"suite:{m.group(1)}", "suite", m.group(2),
                                         counts={"pass": int(m.group(3)),
                                                 "expect": int(m.group(4))},
                                         chain_id=m.group(1), lines=[s])
                continue
            m = _LUNE.match(s)
            if m:
                rec("lune", "lune", m.group(3),
                    counts={"pass": int(m.group(1)), "expect": int(m.group(2))}, lines=[s])

        # 2. the gate verdict (gate.ps1), bound to the GATE HEAD printed before it
        verdicts = [(i, m) for i, l in enumerate(lines)
                    for m in [_GATE_VERDICT.match(l.strip())]
                    if m and m.group(1) not in _GATE_WORDS and (not task or m.group(1) == task)]
        if verdicts:
            i, m = verdicts[-1]
            heads = [h.group(1) for h in (_GATE_HEAD.match(l.strip()) for l in lines[:i]) if h]
            rec(f"gate:{m.group(1)}", "gate", m.group(2), lines=[m.group(0)],
                gate_head=heads[-1] if heads else None,
                note="" if heads else "no 'PASS: GATE HEAD <sha>' before the verdict")

        # 3. boot (CALL 1-2 of every GateRunner plan); the LAST report in the output wins
        for vm in ("server", "client"):
            boot = ([m for m in (_BOOT.match(l.strip()) for l in lines)
                     if m and m.group(1) == vm] or [None])[-1]
            if not boot:
                continue
            verdict = ([v.group(1) for v in (_BOOT_VERDICT.match(l.strip()) for l in lines)
                        if v and v.group(2) == vm] or [None])[-1]
            rec(f"boot:{vm}", "boot", verdict or UNKNOWN, chain_id="boot",
                seq=1 if vm == "server" else 2, prereqs=[] if vm == "server" else ["boot:server"],
                counts={"loaded": int(boot.group(2)), "errors": int(boot.group(3))},
                lines=[boot.group(0)])

        # 4. the loaded-source check (GateRunner.verifyLive); the LAST report wins
        vl = ([m for m in (_VERIFY_LIVE.match(l.strip()) for l in lines) if m] or [None])[-1]
        if vl:
            ok = int(vl.group(3)) == 0 and int(vl.group(4)) == 0 and vl.group(1) == vl.group(2)
            rec("runtime:verify_live", "runtime", PASS if ok else FAIL,
                counts={"matched": int(vl.group(1)), "total": int(vl.group(2)),
                        "mismatched": int(vl.group(3)), "unresolved": int(vl.group(4)),
                        "skipped": int(vl.group(5) or 0)}, lines=[vl.group(0)])

        # 5. a GateRunner CALL plan (run(<SUITE>)): remembered for seq of later calls
        plan = [m for m in (_CALL_PLAN.match(l.strip()) for l in lines) if m]
        if plan:
            suite = _plan_suite(inp, text)
            steps = [{"seq": int(m.group(1)), "vm": m.group(2), "tool": m.group(4),
                      "code": _norm_code(m.group(5))} for m in plan]
            if suite:
                self._chain_plans[(task, view.get("session_id") or "", suite)] = steps
                rec(f"plan:{suite}", "plan", "NA", chain_id=suite, chain_plan=steps)

        # 6. one CALL of a stateful chain (a <SUITE>_check module function)
        step = _check_call(inp)
        if step and not suites and not plan:
            suite, fn = step
            steps = ((ctx.get("chain_plans") or {}).get(suite)
                     or self._chain_plans.get((task, view.get("session_id") or "", suite))
                     or self._latest_plan(task, suite))
            seq = _match_call(steps, inp, tool)
            p_, f_ = _step_counts(lines)
            rec(f"call:{suite}:{seq if seq else fn}", "call", UNKNOWN, chain_id=suite, seq=seq,
                prereqs=([f"call:{suite}:{seq - 1}"] if seq and seq > 3 else
                         ["boot:server", "boot:client"]),
                counts={"pass": p_, "fail": f_}, step=fn,
                note="individual PASS/FAIL lines: the suite verdict comes from GateRunner.tally")

        # 7. captures (capture-window.ps1's own record)
        from ...artifacts import parse_capture_output
        for c in parse_capture_output(text):
            path = self._rel_path(c["path"])
            rec(f"capture:{path}", "capture",
                PASS if c.get("valid") == "ok" else (FAIL if c.get("valid") == "invalid"
                                                     else UNKNOWN),
                artifact_path=path, lines=c.get("lines", [])[:10],
                note=c.get("reason") or "")

        # 7b. captures a GateRunner check took in the playtest (2026-10-29 AS-P5: its A10 leg
        # printed "CAPTURE <path> runtime=playtest ..." + "PASS: A10" at every scripted run,
        # but only capture-window.ps1's record format was read, so the plan's capture never
        # had a fresh record and the sprint cycled for a day). The next PASS:/FAIL: line
        # after it is the leg's verdict; the record rides the run's runtime like the suite.
        seen_caps = {r["check_id"] for r in recs}
        for i, l in enumerate(lines):
            m = _GATE_CAPTURE.match(l.strip())
            if not m:
                continue
            path = self._rel_path(m.group(1))
            if f"capture:{path}" in seen_caps:
                continue
            nxt = next((x.group(1) for x in (_STEP_RESULT.match(y.strip())
                                              for y in lines[i + 1:i + 6]) if x), None)
            rec(f"capture:{path}", "capture", {"PASS": PASS, "FAIL": FAIL}.get(nxt, UNKNOWN),
                artifact_path=path, lines=[l.strip()] + ([f"{nxt}: (next leg line)"]
                                                         if nxt else []),
                note="" if nxt else "no PASS/FAIL line after the CAPTURE line")
            seen_caps.add(f"capture:{path}")

        # 8. individual PASS/FAIL lines with no verdict at all: UNKNOWN with counts
        if not recs:
            p_, f_ = _step_counts(lines)
            tags = sorted({m.group(1) for m in (_TAGGED_STEP.match(l.strip()) for l in lines)
                           if m})
            if p_ or f_:
                sid = tags[0] if len(tags) == 1 else None
                rec(f"suite:{sid}" if sid else "unattributed", "steps", UNKNOWN,
                    chain_id=sid, counts={"pass": p_, "fail": f_},
                    note="individual PASS/FAIL lines without a suite verdict")
        if not recs:
            return []

        # exclusions and runtime binding, applied to every record of this call
        exclusion = self._exclusion(view, inp, tool, text, recs, ctx)
        hint = self.runtime_identity(view) or ctx.get("runtime_hint")
        for r in recs:
            r["exclusion"] = exclusion or _source_exclusion(tool, inp, r["check_kind"])
            r["runtime_hint"] = hint
            r["truncated"] = bool(view.get("truncated"))
            if r["truncated"] and r["check_kind"] != "capture":
                r["note"] = ((r.get("note") or "") + "; output truncated: never credited above "
                             "observed").lstrip("; ")
            if r["lines"]:
                r["lines"] = r["lines"][:20]
        return recs

    def _latest_plan(self, task: str, suite: str):
        for (t, _s, su), steps in reversed(list(self._chain_plans.items())):
            if t == task and su == suite:
                return steps
        return None

    def _rel_path(self, path: str) -> str:
        p = (path or "").replace("\\", "/").strip().strip('"')
        root = (self.p.workspace or "").replace("\\", "/").rstrip("/")
        if root and p.lower().startswith(root.lower() + "/"):
            p = p[len(root) + 1:]
        return p

    def _exclusion(self, view, inp, tool, text, recs, ctx) -> str | None:
        status = str(view.get("status") or "completed")
        if status == "error":
            return "tool_error"
        if status not in ("completed",):
            return "aborted"
        if _read_only(tool, inp):
            return "read_only_command"
        if any(_built_in_input(l, inp) for r in recs if r["check_kind"] in _VERDICT_KINDS
               for l in r["lines"]):
            return "verdict_in_input"           # the "result" was typed / built in the input
        if ctx.get("runtime_void") or self.void_runtime(view):
            return "void_runtime"
        if ctx.get("parallel") or _overlaps(view, ctx.get("concurrent") or []):
            return "parallel"
        if ctx.get("duplicate"):
            return "duplicate"
        return None

    def void_runtime(self, view: dict) -> bool:
        """This call reports that its Studio runtime is not a valid test VM: a
        playtest that didn't start or tear down cleanly, a bridge/VM error, or no
        player in the world. Calls made earlier in that VM are the ledger's to
        void (it knows the session order); this answers for one view only."""
        view = view or {}
        tool = str(view.get("tool") or "")
        if not re.search(r"(?i)studio|roblox|luau|runtime|playtest", tool):
            return False
        raw = view.get("output")
        body = None
        if isinstance(raw, dict):
            body = raw
        elif isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
        if isinstance(body, dict):
            if body.get("timedOut") or body.get("playtestTaskPending") or \
                    body.get("editModeReady") is False:
                return True
            if "playtest" in tool and body.get("success") is False:
                return True
            if body.get("bridge") not in (None, "ok") or (body.get("ok") is False and
                                                          "bridge" in body):
                return True
        lines, _ = _decode_output(raw)
        # quoted code (a CALL plan, a NOTE, an error("...") literal) is not a report
        said = [l for l in lines if not re.match(r"^\s*(?:CALL|NOTE)\b", l)
                and "error(" not in l]
        text = "\n".join(said) + "\n" + str(view.get("error") or "")
        return bool(_VOID_TEXT.search(text))

    def runtime_identity(self, view_or_text) -> dict | None:
        """What the Studio runtime reported about itself: BOOT counts per VM, the
        place id, the GATE HEAD, and GateRunner.verifyLive's per-file live
        source hashes (FNV-1a 32 of each ModuleScript's Source). `loaded_fp`
        is a manifest hash over those live per-file hashes, i.e. a fingerprint of
        the code the VM actually loaded, for the files it was asked about. None
        when the text carries no runtime line."""
        if isinstance(view_or_text, dict):
            lines, _ = _decode_output(view_or_text.get("output"))
        else:
            lines, _ = _decode_output(view_or_text)
        ident: dict = {}
        boots = {}
        for l in lines:
            s = l.strip()
            m = _BOOT.match(s)
            if m:
                boots[m.group(1)] = {"loaded": int(m.group(2)), "errors": int(m.group(3))}
            m = _GATE_HEAD.match(s)
            if m:
                ident["gate_head"] = m.group(1)
            m = _PLACE.search(s)
            if m:
                ident["place_id"] = m.group(1)
        files, inconsistent = {}, []
        for l in lines:
            m = _LIVE_FILE.match(l.strip())
            if m and m.group(1) in ("MATCH", "MISMATCH"):
                vals = set(m.group(3).split("/"))
                if len(vals) > 1:
                    inconsistent.append(m.group(2))
                files[m.group(2)] = m.group(3)
        vl = next((m for m in (_VERIFY_LIVE.match(l.strip()) for l in lines) if m), None)
        if boots:
            ident["boot"] = boots
        if vl:
            ident["verify"] = {"matched": int(vl.group(1)), "total": int(vl.group(2)),
                               "mismatched": int(vl.group(3)), "unresolved": int(vl.group(4))}
        if files:
            ident["files"] = files
            ident["loaded_fp"] = None if inconsistent else _manifest_fp(files)
            if inconsistent:
                ident["inconsistent"] = inconsistent    # server and client VMs differ
        if not ident:
            return None
        ident["kind"] = "roblox_studio"
        # a stable id for the evidence ledger (ev_runtimes): what the VM loaded
        # when known, else its place/boot identity; never a dict repr
        import hashlib
        if ident.get("loaded_fp"):
            basis = "fp:" + str(ident["loaded_fp"])
        else:
            basis = "id:" + json.dumps({k: ident.get(k) for k in ("place_id", "boot", "gate_head")
                                        if ident.get(k)}, sort_keys=True, default=str)
        ident["runtime_id"] = "roblox_studio:" + hashlib.sha256(basis.encode()).hexdigest()[:16]
        return ident

    def runtime_expected_files(self, spec: TaskSpec, revision: str, ws=None,
                               paths=None) -> dict | None:
        """{path: fnv1a32 of the committed blob} for the runtime manifest (or
        `paths`). Assumption, unconfirmed offline: GateRunner hashes the
        ModuleScript Source bytes exactly as committed (no line-ending
        rewrite). Callers must treat a mismatch caused by that assumption as
        stale, never as fresh."""
        ws = ws or self._ws()
        paths = list(paths) if paths is not None else self._runtime_manifest(spec)
        if not paths:
            return None
        out = {}
        for rel in paths:
            data = _blob_bytes(ws, revision, rel)
            if data is not None:
                out[rel] = "%08x" % _fnv1a32(data)
        return out or None

    def runtime_expected(self, spec: TaskSpec, revision: str) -> str | None:
        """The loaded_fp `revision` should produce, over the runtime manifest
        (the plan's non-glob src/ and tests/ Lua files + tests/GateRunner.lua).
        Returned only when the profile opts in ([animaluprising]
        runtime_fingerprint = "fnv1a32-blob"): the hash rule is not verifiable
        offline, and it equals runtime_identity's loaded_fp only when the
        agent's verifyLive map covered exactly that manifest. Otherwise None:
        freshness then rests on the dependency fingerprint ("runtime
        unverified"). Use runtime_matches for a per-file comparison."""
        if self.cfg.get("runtime_fingerprint") != "fnv1a32-blob":
            return None
        files = self.runtime_expected_files(spec, revision)
        return _manifest_fp(files) if files else None

    def runtime_matches(self, identity: dict | None, spec: TaskSpec, revision: str,
                        ws=None) -> tuple:
        """(True|False|None, reason): every file the runtime reported hashes the
        same as at `revision`. None when the runtime reported no files."""
        files = (identity or {}).get("files") or {}
        if not files:
            return None, "the runtime reported no per-file source hashes (runtime unverified)"
        want = self.runtime_expected_files(spec, revision, ws, paths=list(files)) or {}
        bad = [p for p, live in files.items()
               if p in want and want[p] not in str(live).split("/")]
        absent = [p for p in files if p not in want]
        if bad:
            return False, "runtime loaded other code for: " + ", ".join(sorted(bad)[:8])
        if absent:
            return None, "not at the revision (cannot compare): " + ", ".join(sorted(absent)[:8])
        return True, f"{len(files)} loaded files match {revision[:12]}"

    def _runtime_manifest(self, spec: TaskSpec) -> list[str]:
        out = [s for s in spec.scope if not _is_glob(s) and s.startswith(("src/", "tests/"))
               and s.lower().endswith((".lua", ".luau"))]
        if out and "tests/GateRunner.lua" not in out:
            out.append("tests/GateRunner.lua")
        return sorted(out)

    # -- required checks / dependencies / obligations, from the plan at the revision ----

    def _plan_text(self, spec: TaskSpec, ws=None) -> str | None:
        rel = spec.data.get("plan") or f"docs/progress/{spec.task_id}_PLAN.md"
        rev = spec.data.get("spec_revision")
        if rev:
            return (ws or self._ws()).show_at(rev, rel)
        try:
            return self._read(rel)
        except OSError:
            return None

    def _plan_requirements(self, spec: TaskSpec, ws=None) -> dict:
        """Suites, gate and captures the plan requires. Read from the plan's
        Acceptance / Checklist / test-gate sections and its file list, with
        every NEXT: line removed: a stop note never adds, drops or moves one."""
        t = spec.task_id
        plan = self._plan_text(spec, ws) or ""
        body = _drop_next(plan)
        secs = _sections(body)
        wanted = "\n".join(v for k, v in secs if _REQ_SECTION.search(k))
        own = re.sub(r"[-.]", "_", t)
        # a suite is required by list / table structure or a run / verdict verb, never by a
        # bare mention in prose (_required_suites has the rule)
        suites = [s for s in _required_suites(wanted) if s != own and self._is_suite(s, spec)]
        # 2026-11-17 ORI-2: a suite the plan names a "watched guard" (red at the base head,
        # compared with its base line) is not owed as PASS; four decisions retired AS_P7 and
        # the seeder re-listed it from the plan every time
        guards = _watched_guards(body)
        suites = [s for s in suites if s not in guards]
        if (re.search(r"\b%s\b" % re.escape(own), wanted)
                or any(s.startswith(f"tests/{own}_check.") for s in spec.scope)):
            suites.insert(0, own)
        captures = self._required_captures(spec, body)
        tier = spec.data.get("tier") or "A"
        return {"suites": suites, "gate": tier in ("A", "B"), "captures": captures,
                "acceptance": self._acceptance(t, body), "plan": plan,
                "lune": bool(re.search(r"\bLUNE\b|\blune\b", wanted))}

    def watched_guards(self, spec: TaskSpec, ws=None) -> set:
        """Suite ids the plan names as watched guards (not owed as a PASS)."""
        return _watched_guards(_drop_next(self._plan_text(spec, ws) or ""))

    def expectation_rows(self, path: str, text: str) -> dict | None:
        """second_look: what each row of the test index expects. None: not the index."""
        if path != "tests/RegressionIndex.lua":
            return None
        from . import studio_gate
        beside: list = []
        try:
            idx = studio_gate.parse_regression_index(text, beside)
        except (ValueError, IndexError, TypeError, RecursionError):
            return {}                    # unreadable: every row is gone
        steps = lambda v: [str(s) for s in (v if isinstance(v, list) else [v] if v else [])]    # noqa: E731
        known = ("id", "expectPass", "designedFails", "steps", "notes")
        out = {str(e["id"]): {"expects": e.get("expectPass"), "fails": e.get("designedFails"),
                              "steps": steps(e.get("steps")),
                              "rest": {k: v for k, v in e.items() if k not in known}}
               for e in idx["entries"] if isinstance(e, dict) and e.get("id")}
        subsets = idx["subsets"] if isinstance(idx["subsets"], dict) else {"(all)": idx["subsets"]}
        for name, ids in subsets.items():
            out[f"subset {name}"] = {"expects": None, "fails": None, "steps": steps(ids), "rest": {}}
        out["(the code beside the tables)"] = {"expects": None, "fails": None, "steps": [],
                                               "rest": {"code": "".join(beside)}}
        return out

    def expected_lines(self, path: str, text: str) -> list | None:
        """second_look: the lines a Studio check says it prints (EXPECTS), None = no list."""
        from . import studio_gate
        return studio_gate.expects_list(text) if path.endswith((".lua", ".luau")) else None

    # -- checks first (checks_first.py): what a sprint's checks are in a Roblox game ---------

    CHECKS_INDEX = "tests/RegressionIndex.lua"
    _LUNE_CHECK = re.compile(r"^tests/lune/(?:specs|negative)/[A-Za-z0-9_][A-Za-z0-9_.-]*\.luau\Z")

    def acceptance_lines(self, spec: TaskSpec) -> list:
        """The plan's acceptance lines, one text each, read as the sprint's duties read them."""
        return _acceptance_items(self._acceptance(spec.task_id, self.plan_text(spec.task_id)))

    def checks_files(self, spec: TaskSpec) -> list:
        """What the sprint's checks session may edit: its check file, the Lune specs and negative
        controls its plan lists by name, and the test index."""
        out = [f"tests/checks/{re.sub(r'[^A-Za-z0-9]', '_', spec.task_id)}_check.lua"]
        out += [p for p in (str(x).replace("\\", "/") for x in spec.scope) if self._LUNE_CHECK.match(p)]
        return out + [self.CHECKS_INDEX]

    def checks_prompt(self, spec: TaskSpec) -> str:
        return ("## In this game\n"
                "- The sprint's check file is the `tests/checks/..._check.lua` named above. The gate "
                "runs it in Studio after the build; it is not run now. Each check prints its `PASS:` "
                "line; put the acceptance line's label into that line.\n"
                "- What can be tested without Studio goes into the Lune specs the plan lists "
                "(`tests/lune/specs/*.spec.luau`). Where the coordinator can run the new ones now, "
                "it does: in each new spec at least one test must fail.\n"
                f"- Add this sprint's row to `{self.CHECKS_INDEX}` as the comments in that file say. "
                "Change no other row.\n")

    def checks_index_row(self, spec: TaskSpec, head: str) -> dict | None:
        """What the test index expects of this sprint's check file at `head`: the row whose
        `file` is that check (a row's id is the suite's name, not the sprint's). None: no row."""
        text = self._ws().show_at(head, self.CHECKS_INDEX)
        rows = self.expectation_rows(self.CHECKS_INDEX, text or "") or {}
        want = f"checks/{re.sub(r'[^A-Za-z0-9]', '_', spec.task_id)}_check"
        for rid, row in rows.items():
            if isinstance(row, dict) and (str((row.get("rest") or {}).get("file") or "") == want
                                          or rid == spec.task_id):
                return {"id": rid, **{k: row.get(k) for k in ("expects", "fails", "steps")}}
        return None

    def checks_red_first(self, spec: TaskSpec, base: str, head: str, files: list) -> list:
        """The Lune specs the checks session added, run before anything is built. A new spec
        in which every test passes now proves nothing of this sprint (a spec may also hold
        tests of what must stay as it is: those pass). Problems as sentences; [] = each new
        spec has a failing test, as it must. A run that cannot be made is a result row
        (UNKNOWN), never a problem."""
        ws = self._ws()
        new = [p for p in files if p.startswith("tests/lune/specs/") and p.endswith(".spec.luau")
               and ws.show_at(base, p) is None]
        name = f"{self.CHECK_PREFIX}.lune_checks_first"
        if not new:
            return [VerificationResult(name, UNKNOWN, False, "", "the checks session added no Lune "
                                       "spec: nothing was run before the build", head)]
        if str(getattr(self.p, "__dict__", {}).get("lane_host") or ""):
            return [VerificationResult(name, UNKNOWN, False, "", "the checkout is on a slot: the "
                                       "new Lune specs were not run before the build", head)]
        lune = self.cfg.get("lune") or shutil.which("lune")
        if not lune:
            return [VerificationResult(name, UNKNOWN, False, "", "lune not on PATH", head)]
        names = [os.path.basename(p)[:-len(".spec.luau")] for p in new]
        edir = evidence_dir(self.state_dir, self.p.id, spec.task_id, head)
        log = self._run_log(edir, name)
        try:
            with open(log, "w", encoding="utf-8") as out:
                procjob.run([lune, "run", "tests/lune/run.luau", "--", *names], cwd=self.p.workspace,
                            stdout=out, stderr=subprocess.STDOUT, timeout=self._lune_timeout())
            with open(log, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except (OSError, subprocess.TimeoutExpired) as e:
            return [VerificationResult(name, UNKNOWN, False, "", str(e)[:300], head)]
        ran = re.findall(r"(?m)^(PASS|FAIL): (\S+) :: ([^\r\n]*)", text)
        if not ran:
            return [VerificationResult(name, UNKNOWN, False, log, "the run printed no test line", head)]
        # the runner's filter takes every spec whose name holds the word: count only the new ones
        green = [n for n in names if any(s == n for _, s, _ in ran)
                 and not any(r == "FAIL" and s == n for r, s, _ in ran)]
        return (["every test of these new Lune specs passes before anything is built, so they "
                 "test nothing of this sprint: " + ", ".join(green[:12])[:600]
                 + ". At least one test of each must fail now"] if green else [])

    def checks_outcomes(self, spec: TaskSpec, head: str, want: dict, results: list,
                        track: bool = False, run_as: str = "") -> dict:
        """checks_done.py: how the sprint's agreed checks came out at `head`. `want` = {file:
        {label: does its code name the label, or only a comment}}; the answer is {(file, label):
        (PASS | FAIL | UNKNOWN | OWED, why)}. A Lune spec or negative control: its own lines in the
        log of the run that was just made here (`results`). The sprint's Studio check: its own
        lines in the last gate that is bound to `head`; a track without that gate owes it to the
        merge, whose run may have been made under another sprint's name (`run_as`). Files of other
        kinds are left out. Nothing printed is never a pass. A third part of an answer is the
        commit a pass was carried over from."""
        from . import checks_outcomes as CO
        return CO.outcomes(self, spec, head, want, results, track, run_as)

    def checks_missing_run(self, spec: TaskSpec, head: str, paths: list, results: list):
        """checks_done.py: a run these agreed files still need at `head`, as a call that returns
        its result rows; None when the sprint's own verification ran them."""
        from . import checks_outcomes as CO
        return CO.missing_run(self, spec, head, paths, results)

    def checks_behind(self, paths: list) -> list:
        """checks_done.py: the files (or folders, with a slash at the end) that run these checks."""
        from . import checks_outcomes as CO
        return list(CO.BEHIND)

    def _is_suite(self, sid: str, spec: TaskSpec) -> bool:
        """2026-10-31 AS-D19: a plan line "suites S1-S4" (labels of merge-owed Studio checks)
        became required suites S1..S4 and the session ran the network suites S01-S04 instead.
        A required suite is a RegressionIndex row, or a check file the sprint has or adds;
        when the index cannot be read nothing is dropped."""
        try:
            index = self._read("tests/RegressionIndex.lua")
        except OSError:
            return True
        if re.search(r'\bid\s*=\s*"%s"' % re.escape(sid), index):
            return True
        check = f"tests/{sid}_check."
        return any(str(s).startswith(check) for s in spec.scope) or any(
            os.path.isfile(os.path.join(self.p.workspace, "tests", f"{sid}_check{ext}"))
            for ext in (".lua", ".luau"))

    def _required_captures(self, spec: TaskSpec, plan_body: str) -> list[str]:
        """The same rule as _capture_evidence: non-glob image paths under
        docs/evidence/<task>/ in the file list, plus those the Acceptance lines name."""
        t = spec.task_id
        d = f"docs/evidence/{t}"
        out = [s for s in spec.scope if s.startswith(d + "/") and not _is_glob(s)
               and s.lower().endswith(evidence_images.EXT)]
        for m in re.finditer(r"docs/evidence/%s/[\w./-]+\.(?:png|jpe?g|webp)" % re.escape(t),
                             self._acceptance(t, plan_body), re.I):
            if m.group(0) not in out:
                out.append(m.group(0))
        return out

    def required_checks(self, spec: TaskSpec, phase: str = "BUILD", ws=None) -> list[dict]:
        """[{check_id, chain_id, seq, prereqs, runtime, min_tier}] for `phase`,
        derived from the plan at the spec's revision (describe_at) and the
        acceptance lines; never from NEXT lines or summaries."""
        phase = (phase or "BUILD").upper()
        t = spec.task_id
        if phase == "BUILD" and self._fast_lane(t):
            # fast lane: the studio_gate verdict (one `fast_lane.gate` record bound to
            # the revision) is the BUILD evidence; the runner covers suites,
            # captures and boot itself
            # runtime False: the runner verifies the live Studio fingerprint itself (a mock
            # sprint has none) and the record never carries a ledger runtime identity
            return [{"check_id": "fast_lane.gate", "chain_id": None, "seq": None,
                     "prereqs": [], "runtime": False, "min_tier": "verified"}]
        if phase == "CLOSE":
            return [{"check_id": f"done_check:{t}", "chain_id": None, "seq": None,
                     "prereqs": [], "runtime": False, "min_tier": "verified"}]
        if phase != "BUILD":
            return []
        req = self._plan_requirements(spec, ws)
        out: list[dict] = []
        studio = [s for s in req["suites"]]
        boot = ["boot:server", "boot:client"] if (studio or req["captures"]) else []
        if boot:
            out.append({"check_id": "boot:server", "chain_id": "boot", "seq": 1, "prereqs": [],
                        "runtime": True, "min_tier": "verified"})
            out.append({"check_id": "boot:client", "chain_id": "boot", "seq": 2,
                        "prereqs": ["boot:server"], "runtime": True, "min_tier": "verified"})
        for s in studio:
            out.append({"check_id": f"suite:{s}", "chain_id": s, "seq": None,
                        "prereqs": list(boot), "runtime": True, "min_tier": "verified"})
        for c in req["captures"]:
            out.append({"check_id": f"capture:{c}", "chain_id": None, "seq": None,
                        "prereqs": list(boot), "runtime": True, "min_tier": "observed"})
        if req["gate"]:
            out.append({"check_id": f"gate:{t}", "chain_id": None, "seq": None,
                        "prereqs": [f"suite:{s}" for s in studio], "runtime": False,
                        "min_tier": "verified"})
        return out

    def check_dependencies(self, spec: TaskSpec, check_id: str) -> list[str] | None:
        """Path globs whose content a check's result depends on (resolved at a
        revision by the ledger). None = unknown (freshness 'unknown')."""
        kind, _, ref = (check_id or "").partition(":")
        code = ["src/**", "tests/**", "default.project.json"]
        if kind == "fast_lane.gate":
            return code                    # captures/evidence commits don't stale it
        sid = ref.split(".")[-1] if kind == "regression" else ref
        if kind in ("suite", "regression") and re.fullmatch(r"[A-Za-z0-9_]+", sid or ""):
            # 2026-10-30 GF-LOOP1: with tests/** every edit to the sprint's own check staled
            # S06/S07/S27/S28/S32/S50 (6 attempts, then again after the reset). A suite runs
            # its own tests/<SID>_*.lua through the harness; other sprints' checks are not
            # its inputs (the gate runner's carry rule says the same).
            return ["src/**", "default.project.json", "tests/GateRunner.lua",
                    "tests/RegressionIndex.lua", "tests/lib/**", f"tests/{sid}_*",
                    f"tests/checks/{sid}_*"]
        if kind in ("suite", "regression", "boot", "call", "plan", "runtime"):
            return code
        if kind == "lune":
            return ["src/**", "tests/**"]
        if kind == "gate":
            return code + ["tools/gate.ps1"]
        if kind == "capture":
            src = [s for s in spec.scope if s.startswith("src/")]
            ui = [s for s in src if re.search(r"(?i)/ui/|ui[^/]*\.lua", s)]
            deps = ui or src
            if not deps:
                return None
            # 2026-10-29 AS-P5: the sprint's own tests/*_check.lua is no capture dependency;
            # the session edits it right after capturing (ticking the capture row) and every
            # fresh screenshot went stale at once (00:33, 00:40, 00:59; 8 attempts). The gate
            # re-runs the check at the reviewed head, so a scene-setup change is still caught.
            return sorted(set(deps + ["default.project.json"]))
        if kind == "done_check":
            return None                    # reads the whole repo state: not path-bounded
        return None

    def obligations(self, spec: TaskSpec, ws=None) -> list[dict]:
        """BUILD: acceptance lines, required captures, suites, gate. CLOSE: the
        _close_duties (close.<id>). APPROVAL: recorded visual approval for
        visual sprints. Ids come from plan structure (paths, suite ids, duty
        ids, explicit acceptance labels); unlabeled acceptance lines use a hash
        of their text. A NEXT line never changes a phase."""
        t = spec.task_id
        req = self._plan_requirements(spec, ws)
        plan_rel = spec.data.get("plan") or f"docs/progress/{t}_PLAN.md"
        log_rel = f"docs/progress/{t}_EVIDENCE_RAW.log"
        out: list[dict] = []

        def ob(oid, phase, title, source, required_evidence, deps=(), acceptance="", **kw):
            d = {"obligation_id": oid, "phase": phase, "title": title, "source": source,
                 "deps": list(deps), "acceptance": acceptance,
                 "required_evidence": list(required_evidence)}
            d.update(kw)
            out.append(d)

        if self._fast_lane(t):
            # fast lane: ONE BUILD obligation, the studio gate verdict at the
            # reviewed code (the runner's own checks are its rows); CLOSE and the
            # visual approval below are unchanged
            ob("build.gate", "BUILD", f"GATE {t} PASS (studio_gate verdict) bound to the "
               f"reviewed code", f"plan:{plan_rel}",
               [{"kind": "check", "ref": "fast_lane.gate"}],
               acceptance=f"studio_gate sprint --sprint {t} verdict PASS at the revision")
            req = {**req, "suites": [], "captures": [], "acceptance": "", "gate": False}
        for s in req["suites"]:
            ob(f"build.suite.{s}", "BUILD", f"Suite {s} verdict (GateRunner.tally) at the "
               f"reviewed commit", f"plan:{plan_rel}", [{"kind": "check", "ref": f"suite:{s}"}],
               acceptance=f"SUITE {s} ... VERDICT PASS")
        for c in req["captures"]:
            ob(f"build.capture.{c}", "BUILD", f"Capture {c} from the runtime at the reviewed "
               f"code", f"plan:{plan_rel}",
               [{"kind": "check", "ref": f"capture:{c}"}, {"kind": "path", "ref": c}],
               acceptance=f"{c} committed, captured from a runtime bound to the revision")
        for line in _acceptance_items(req["acceptance"]):
            label = _accept_label(line)
            refs = [{"kind": "check", "ref": f"suite:{s}"} for s in req["suites"]
                    if re.search(r"\b%s\b" % re.escape(s), line)]
            refs += [{"kind": "path", "ref": p} for p in req["captures"] if p in line]
            deps = [f"build.capture.{p}" for p in req["captures"] if p in line]
            ob(f"build.accept.{label}", "BUILD", line[:200], f"plan:{plan_rel}#Acceptance",
               refs, deps=deps, acceptance=line[:600])
        if req["gate"]:
            ob("build.gate", "BUILD", f"GATE {t} PASS bound to the reviewed commit",
               f"plan:{plan_rel}", [{"kind": "check", "ref": f"gate:{t}"},
                                    {"kind": "log_marker", "ref": f"{log_rel}::GATE {t} PASS"}],
               deps=[o["obligation_id"] for o in out if o["obligation_id"].startswith(
                   ("build.suite.", "build.capture."))],
               acceptance=f"GATE {t} PASS with 'PASS: GATE HEAD <sha>' bound to the commit")
        evidence_for = {
            "summary": [{"kind": "path", "ref": f"docs/progress/{t}_SUMMARY.md"}],
            "state": [{"kind": "blob_changed", "ref": "docs/progress/STATE.md"}],
            "master_order": [],
            "plan_close_step": [{"kind": "blob_changed", "ref": plan_rel}],
            "done_check": [{"kind": "check", "ref": f"done_check:{t}"},
                           {"kind": "log_marker", "ref": f"{log_rel}::DONE-CHECK {t} PASS"}],
            "push": [],
        }
        build_ids = [o["obligation_id"] for o in out]
        for d in self._close_duties(spec):
            ob(f"close.{d['id']}", "CLOSE", d["duty"], f"adapter:close.{d['id']}",
               evidence_for.get(d["id"], []), deps=build_ids if d["id"] == "summary" else (),
               acceptance=d["step"] or d["duty"])
        if spec.data.get("visual"):
            model_approval = self._model_visual_approval()
            approver = "Coordinator vision reviewer" if model_approval else self.OWNER
            ob("approval.visual", "APPROVAL", f"{approver}'s visual approval of the {t} "
               f"evidence images", "adapter:visual",
               [{"kind": "path", "ref": c} for c in req["captures"]],
               deps=[f"build.capture.{c}" for c in req["captures"]],
               acceptance=f"Final visual approval by {approver} on current committed images",
               status="pending_model" if model_approval else "pending_human")
        return out

    # -- live infrastructure before a session (W1.8; infra.preflight) ---------------------

    INFRA_CHECKS_DEFAULT = ("rojo",)

    @property
    def studio_sync(self) -> str:
        """[animaluprising] studio_sync: rojo (default) | mcp_push | manual (v0.181.299).
        Read from the LIVE profile (a deploy updates it in place; self.cfg is a copy taken
        at start), as every other reader of the key does."""
        from foundry_automation.studio_sync import mode_of
        return mode_of(self.p)

    def studio_sync_for(self, spec: TaskSpec, phase: str) -> str:
        """Permissions: the manual lift only for the main checkout's implementer on this
        PC's Studio. A track (its profile copies the main table) and a slot (its own Rojo
        syncs it) get "rojo", like closeout and every non-implement phase."""
        if self._track() or self._slot():
            return "rojo"
        # the project's mode only for the main implementer session (phase "implement");
        # every other phase (closeout, repair, helper, lead, review) gets "rojo"
        from foundry_automation.studio_sync import mode_of
        return mode_of(self.p) if phase == "implement" else "rojo"

    def infra_checks_default(self) -> list:
        """v0.181.299: the default follows studio_sync; Rojo is checked only when it is used."""
        return list(self.INFRA_CHECKS_DEFAULT) if self.studio_sync == "rojo" else []

    def infra_checks(self) -> list[dict]:
        """[{name, ok, detail}] live checks infra.preflight runs before an
        implementer session (a failure starts nothing and costs nothing; the task
        waits with a backoff). `[animaluprising] infra_checks` lists them:
          rojo    Rojo's HTTP API on the project's servePort (default.project.json,
                  34872 by default): down = a Studio sync outage, not the code
          studio  the live Studio probe when one is configured (studio_probe); not
                  checkable offline, so ok=None (ignored) without one
        Unset: ["rojo"] when studio_sync is rojo, [] otherwise (an explicit list wins)."""
        names = self.cfg.get("infra_checks")
        if names is None:
            names = self.infra_checks_default()
        out = []
        for name in names:
            name = str(name).strip().lower()
            if name == "rojo":
                out.append(self._rojo_check())
            elif name == "studio":
                out.append(self._studio_check())
        return out

    def _rojo_check(self) -> dict:
        import urllib.error
        import urllib.request
        from .studio_gate import rojo_port
        port = rojo_port(self.p.workspace)
        url = f"http://127.0.0.1:{port}/api/rojo"
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                ok = int(getattr(r, "status", 200)) < 500
                return {"name": "rojo", "ok": ok, "detail": f"rojo serve on {port}" if ok
                        else f"{url}: HTTP {r.status}"}
        except urllib.error.HTTPError as e:
            return {"name": "rojo", "ok": e.code < 500, "detail": f"{url}: HTTP {e.code}"}
        except (OSError, ValueError) as e:
            return {"name": "rojo", "ok": False,
                    "detail": f"rojo serve not reachable on port {port}: {e}"[:300]}

    def _studio_check(self) -> dict:
        probe = self.studio_probe
        if not callable(probe):
            return {"name": "studio", "ok": None, "detail": "no live Studio probe configured"}
        try:
            live = probe(None) or {}
        except Exception as e:                                    # noqa: BLE001
            return {"name": "studio", "ok": False, "detail": f"Studio probe failed: {e}"[:300]}
        ok = live.get("connected")
        return {"name": "studio", "ok": None if ok is None else bool(ok),
                "detail": str(live.get("error") or ("Studio connected" if ok else
                                                    "Studio/Rojo not connected"))[:300]}

    # -- readiness (GAP_C design; read-only, offline-first) -------------------------------

    def readiness(self, spec: TaskSpec, phase: str = "implement", ctx: dict | None = None,
                  ws=None) -> list[dict]:
        """[{name, check, ok, cls, detail, blocking, required, remedy}] before a
        session. Classes: scope, tooling, environment, runtime_sync (never a
        product failure, never an attempt). ok=None means not checkable here."""
        ctx = ctx or {}
        ws = ws or self._ws()
        out: list[dict] = []

        def res(name, cls, ok, detail, blocking=True, remedy=""):
            out.append({"name": name, "check": name, "cls": cls, "ok": ok,
                        "detail": str(detail)[:600], "blocking": bool(blocking),
                        "required": bool(blocking), "remedy": remedy})

        t = spec.task_id
        rel = spec.data.get("plan") or f"docs/progress/{t}_PLAN.md"
        try:
            at_head = ws.show_at("HEAD", rel)
            head_err = None
        except Exception as e:                                    # noqa: BLE001 (not a repo)
            at_head, head_err = None, e
        if head_err is not None:
            res(f"{self.CHECK_PREFIX}.plan_at_head", "scope", None, f"HEAD not readable: {head_err}",
                remedy=f"run in the {self.game_word} workspace git repository")
        elif at_head is None:
            res(f"{self.CHECK_PREFIX}.plan_at_head", "scope", False, f"{rel} is not committed at HEAD",
                remedy="commit the approved plan before the sprint starts")
        else:
            try:
                files = self._done_check_module().plan_files(at_head) if at_head else []
            except Exception as e:                                # noqa: BLE001 (tooling)
                files = None
                res(f"{self.CHECK_PREFIX}.plan_at_head", "scope", None,
                    f"{rel} is committed at HEAD; its scope can't be parsed: {e}",
                    blocking=False)
                res(f"{self.CHECK_PREFIX}.plan_scope_parser", "tooling", False,
                    f"done_check.plan_files unavailable: {e}",
                    remedy="restore tools/guard/done_check.py in the workspace")
            if files is not None:
                res(f"{self.CHECK_PREFIX}.plan_at_head", "scope", bool(files),
                    f"{rel} committed at HEAD with {len(files)} scope entries" if files else
                    f"{rel} at HEAD has no 'Files this sprint may change' list")
        why = self.preflight_task(spec)
        res(f"{self.CHECK_PREFIX}.rule_amendment_and_scope", "scope", why is None, why or "ok")
        if spec.deps:
            undone = [d for d in spec.deps if not self.dependency_done(d)]
            res(f"{self.CHECK_PREFIX}.deps_ledger", "scope", True if not undone else None,
                "all dependencies DONE in STATE.md" if not undone else
                "not DONE in the STATE.md ledger (the coordinator queue decides): "
                + ", ".join(undone), blocking=False)
        for tool in ("tools/gate.ps1", "tests/GateRunner.lua", "tests/lune/run.luau",
                     "tools/guard/done_check.py"):
            ok = os.path.isfile(os.path.join(self.p.workspace, tool))
            res(f"{self.CHECK_PREFIX}.tool.{tool}", "tooling", ok, "present" if ok else "missing",
                remedy="" if ok else f"restore {tool} in the workspace")
        try:
            self._done_check_module()
            res(f"{self.CHECK_PREFIX}.done_check_importable", "tooling", True, "importable")
        except Exception as e:                                    # noqa: BLE001
            res(f"{self.CHECK_PREFIX}.done_check_importable", "tooling", False, str(e))
        lune = self.cfg.get("lune") or shutil.which("lune")
        res(f"{self.CHECK_PREFIX}.lune", "tooling", bool(lune), lune or "lune not on PATH",
            blocking=spec.data.get("tier") in ("A", "B"), remedy="" if lune else "rokit install")
        # v0.181.298: the agent backend's own config (an OpenCode project reads
        # opencode.jsonc), both Studio servers, and one community version everywhere
        oc = str((getattr(self.p, "client", None) or {}).get("kind") or "") == "opencode"
        cfg_name = "opencode.jsonc" if oc else "kilo.jsonc"
        ok, detail = _kilo_mcp_studio(os.path.join(self.p.workspace, cfg_name))
        oc_studio_off = False
        if oc and not ok:
            try:
                from ...agent_config import local_mcp_allowed
                oc_studio_off = not local_mcp_allowed(self.p).get("Roblox_Studio", False)
            except Exception:                                     # noqa: BLE001
                oc_studio_off = False
        if oc_studio_off:
            res(f"{self.CHECK_PREFIX}.mcp.roblox_studio_configured", "environment", None,
                f"OpenCode sessions have the Studio servers off ([automation] "
                f"opencode_mcp_studio; the gate starts its own clients): {detail}",
                blocking=False)
        elif ctx.get("track") and not ok:
            # 2026-10-28 AS-D13: a track worktree's kilo.jsonc turns Studio off by design
            # (Studio belongs to the main checkout; a track's gate gets a Studio lease at
            # merge), so a track session is never blocked on it
            res(f"{self.CHECK_PREFIX}.mcp.roblox_studio_configured", "environment", None,
                f"track {ctx['track']}: Studio is off in track worktrees by design ({detail})",
                blocking=False)
        else:
            res(f"{self.CHECK_PREFIX}.mcp.roblox_studio_configured", "environment", ok, detail,
                remedy="" if ok else f"add (and enable) both Roblox Studio MCP servers, "
                                     f"Roblox_Studio and robloxstudio-mcp, in {cfg_name}")
        # Studio answers HTTP 426 plugin_version_mismatch when robloxstudio-mcp servers of
        # different versions share its port (3.4.4+): every config and the gate's own client
        # must name the same version (never blocking: the gate itself pins its own)
        try:
            from ...mcp_stdio import COMMUNITY_PACKAGE
        except Exception:                                         # noqa: BLE001
            COMMUNITY_PACKAGE = ""
        vers = _community_versions([os.path.join(self.p.workspace, n)
                                    for n in ("kilo.jsonc", "opencode.jsonc")])
        gate_ver = COMMUNITY_PACKAGE.rsplit("@", 1)[-1] if "@" in COMMUNITY_PACKAGE[1:] else ""
        if gate_ver:
            vers["studio gate"] = gate_ver
        if len(vers) > 1:
            same = len(set(vers.values())) == 1 and "unpinned" not in vers.values()
            shown = ", ".join(f"{k} {v}" for k, v in sorted(vers.items()))
            # v0.181.303: the detail names every version and the rule (the pin moved to
            # 3.6.0; the game's own kilo.jsonc warns here until it moves too)
            res(f"{self.CHECK_PREFIX}.mcp.studio_community_version", "environment", True if same else False,
                ("one version: " + shown) if same else
                ("versions differ: " + shown + ". Every Studio MCP client (each "
                 "robloxstudio-mcp on this Studio: the gate's, kilo.jsonc, opencode.jsonc, "
                 "Claude Code's) must use the same version: Studio refuses mixed versions "
                 "with HTTP 426 plugin_version_mismatch"),
                blocking=False,
                remedy="" if same else f"pin every robloxstudio-mcp command to "
                                       f"{gate_ver or 'one version'}"
                                       + (" (the studio gate's, install/pins.env MCP_VERSION)"
                                          if gate_ver else "")
                                       + ", close every MCP client and restart Studio")
        probe = ctx.get("studio_probe") or self.studio_probe
        if probe is None:
            res(f"{self.CHECK_PREFIX}.studio.live_sync", "runtime_sync", None,
                "Studio/Rojo connection and the loaded-source hash cannot be checked offline; "
                "the gate's VERIFY/GATE HEAD lines prove it after the fact", blocking=False)
        else:
            try:
                live = probe(spec) or {}
            except Exception as e:                                # noqa: BLE001
                live = {"connected": None, "error": str(e)}
            if not live.get("connected"):
                res(f"{self.CHECK_PREFIX}.studio.live_sync", "runtime_sync",
                    None if live.get("connected") is None else False,
                    live.get("error") or "Studio/Rojo not connected",
                    remedy=f"open the {self.game_word} place in Studio and start `rojo serve`"
                    if self.studio_sync == "rojo" else
                    f"open the {self.game_word} place in Studio (studio_sync = " + self.studio_sync
                    + ": no Rojo; " + ("the gate pushes HEAD before each run)"
                                       if self.studio_sync == "mcp_push" else
                                       "the implementer copies HEAD into Studio)"))
            else:
                try:
                    head = ws.head() if hasattr(ws, "head") else "HEAD"
                    m, why = self.runtime_matches({"files": live.get("files") or {}}, spec,
                                                  head, ws)
                except GitError as e:                     # a probe, but no repository here
                    m, why = None, f"HEAD not readable: {e}"
                # v0.181.299: without Rojo, Studio becomes HEAD only after the session (the
                # gate's push, or the implementer's copy), so a mismatch cannot block a start
                res(f"{self.CHECK_PREFIX}.studio.live_sync", "runtime_sync", m, why,
                    blocking=m is False and self.studio_sync == "rojo")
        return out


def _concurrently(jobs: list) -> list:
    """Run each job (a no-arg callable) in its own thread; results in job order.
    A job's exception is raised here after every job has finished."""
    if len(jobs) <= 1:
        return [j() for j in jobs]
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = [ex.submit(contextvars.copy_context().run, j) for j in jobs]
        wait(futs)
    return [f.result() for f in futs]


def _view_input(view: dict) -> str:
    inp = view.get("input")
    if isinstance(inp, dict):
        for k in ("command", "cmd", "code", "script", "filePath", "path", "pattern"):
            if isinstance(inp.get(k), str):
                return inp[k]
        return json.dumps(inp, ensure_ascii=False)
    return str(inp or view.get("command") or "")


def _decode_output(out) -> tuple[list[str], bool]:
    """A tool output as physical lines in source order: nested JSON envelopes
    (returnValue | result | content | text | output | message, string -> JSON
    again, arrays element by element) are unwrapped; nothing is sorted."""
    lines: list[str] = []
    structured = False

    def walk(v, depth):
        nonlocal structured
        if depth > 6:
            lines.extend(_lines(str(v)))
            return
        if isinstance(v, str):
            s = v.strip()
            if s[:1] in "[{" and s[-1:] in "]}":
                try:
                    parsed = json.loads(s)
                except ValueError:
                    parsed = None
                if isinstance(parsed, (list, dict)):
                    structured = True
                    walk(parsed, depth + 1)
                    return
            lines.extend(_lines(v))
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)
        elif isinstance(v, dict):
            for k in ("returnValue", "result", "content", "text", "output", "message", "logs"):
                if v.get(k) not in (None, "", [], {}):
                    walk(v[k], depth + 1)
                    return
        elif v is not None:
            lines.append(str(v))

    walk(out, 0)
    return lines, structured


def _regression_verdict(lines: list[str], suite: str) -> str:
    for l in lines:
        m = _GATE_REG_VERDICT.match(l.strip())
        if m and m.group(2) == suite:
            return {"PASS": PASS, "FAIL": FAIL}.get(m.group(1), "NA")
    return UNKNOWN


def _step_counts(lines: list[str]) -> tuple[int, int]:
    p = f = 0
    for l in lines:
        m = _STEP_LINE.match(l.strip())
        if m and not _GATE_SUITE.match(l.strip()) and not l.strip().startswith(
                ("PASS: GATE", "FAIL: GATE", "PASS: BOOT", "FAIL: BOOT")):
            if m.group(1) == "PASS":
                p += 1
            elif m.group(1) == "FAIL":
                f += 1
    return p, f


def _norm_code(code: str) -> str:
    return re.sub(r"\s+", " ", (code or "").replace('\\"', '"')).strip()


def _check_call(code: str):
    """(SUITE, function) when the call runs one function of a <SUITE>_check
    module, else None."""
    m = _CHECK_MODULE.search(code or "")
    if not m:
        return None
    suite = m.group(1) or m.group(2)
    var = re.search(r"local\s+(\w+)\s*=\s*require\([^\n]*?%s_check" % re.escape(suite), code)
    fn = None
    if var:
        f = re.search(r"\b%s\s*[.:]\s*(\w+)\s*\(" % re.escape(var.group(1)), code)
        fn = f.group(1) if f else None
    if not fn:
        f = re.search(r"%s_check\W*\)*\s*[.:]\s*(\w+)\s*\(" % re.escape(suite), code)
        fn = f.group(1) if f else None
    return (suite, fn) if fn else None


def _plan_suite(code: str, text: str) -> str | None:
    m = re.search(r"\.run\(\s*\\?[\"']([A-Za-z0-9_]+)\\?[\"']", code or "")
    if m:
        return m.group(1)
    m = re.search(r"^REGRESSION PLAN\s+(\S+)", text or "", re.M)
    return m.group(1) if m else None


def _view_vm(tool: str, code_or_input) -> str | None:
    if re.search(r"eval_server_runtime$", tool):
        return "server"
    if re.search(r"eval_client_runtime$", tool):
        return "client"
    if re.search(r"execute_luau$", tool):
        if isinstance(code_or_input, dict):
            return "edit" if code_or_input.get("target") == "edit" else None
        return "edit" if re.search(r"[\"']?target[\"']?\s*[:=]\s*[\"']edit",
                                   str(code_or_input or "")) else None
    return None


def _match_call(steps, code: str, tool: str):
    if not steps:
        return None
    """The plan step this call ran: an exact code match, else the step whose
    code is the longest prefix of the call's, else the one step whose code the
    (truncated) call is a prefix of. Ambiguous -> None (never the first hit)."""
    c = _norm_code(code)
    if not c:
        return None
    vm = _view_vm(tool, "")
    cand = [st for st in steps if st.get("code") and (vm is None or st.get("vm") in (None, vm))]
    exact = {st.get("seq") for st in cand if st["code"] == c}
    if exact:
        return exact.pop() if len(exact) == 1 else None
    longer = [st for st in cand if c.startswith(st["code"])]       # the call extends the step
    shorter = [st for st in cand if st["code"].startswith(c)]      # the call is a prefix of it
    if longer and shorter:
        return None
    if longer:
        best = max(len(st["code"]) for st in longer)
        seqs = {st.get("seq") for st in longer if len(st["code"]) == best}
        return seqs.pop() if len(seqs) == 1 else None
    seqs = {st.get("seq") for st in shorter}
    return seqs.pop() if len(seqs) == 1 else None


def _overlaps(view: dict, others: list) -> bool:
    s, e = view.get("started_ts"), view.get("ended_ts")
    if s is None or e is None:
        return False
    vm = _view_vm(str(view.get("tool") or ""), view.get("input"))
    for o in others:
        if o is view or (o.get("part_id") and o.get("part_id") == view.get("part_id")):
            continue
        os_, oe = o.get("started_ts"), o.get("ended_ts")
        if os_ is None or oe is None or not re.search(r"(?i)runtime|luau",
                                                     str(o.get("tool") or "")):
            continue
        ovm = _view_vm(str(o.get("tool") or ""), o.get("input"))
        if (vm is None or ovm is None or vm == ovm) and os_ < e and s < oe:
            return True
    return False


def _split_chain(cmd: str) -> list[tuple[str, str]]:
    """[(separator before, segment)] of a shell command line, split on && || ;
    | and newlines outside quotes."""
    out, buf, q, sep, i, n = [], [], None, "", 0, len(cmd)

    def flush(nsep):
        nonlocal buf, sep
        s = "".join(buf).strip()
        if s:
            out.append((sep, s))
        buf, sep = [], nsep

    while i < n:
        c = cmd[i]
        if q:
            buf.append(c)
            if c in "\\`" and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            i += 1
            continue
        if c in "\"'":
            q = c
            buf.append(c)
        elif cmd.startswith(("&&", "||"), i):
            flush(cmd[i:i + 2])
            i += 2
            continue
        elif c in ";|\n\r":
            flush(c if c != "\r" else "\n")
        else:
            buf.append(c)
        i += 1
    flush("")
    return out


def _unquote(s: str) -> str:
    s = (s or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    return s


def _shell_segments(cmd: str, depth: int = 0) -> list[tuple[str, str]]:
    """The chain's commands with wrappers unwrapped: powershell/pwsh -Command
    and -File, cmd /c, sh/bash -c, '& { ... }' blocks and the & / . operators."""
    out: list[tuple[str, str]] = []
    for sep, seg in _split_chain(cmd or ""):
        s = re.sub(r"^(?:&|\.)\s+", "", seg.strip())
        b = re.match(r"^\{(.*)\}$", s, re.S)
        if b and depth < 6:
            out += _shell_segments(b.group(1), depth + 1)
            continue
        if depth < 6:
            m = re.match(r"(?i)^[\"']?(?:[\w:.\\/ -]*?[\\/])?(?:powershell|pwsh)(?:\.exe)?[\"']?"
                         r"(\s.*)?$", s, re.S)
            if m:
                rest = m.group(1) or ""
                c = re.search(r"(?i)(?:^|\s)-(c|command|f|file)\s+(.*)$", rest, re.S)
                if c and c.group(1).lower() in ("c", "command"):
                    out += _shell_segments(_unquote(c.group(2)), depth + 1)
                elif c:
                    out.append((sep, c.group(2).strip()))
                else:
                    pos = re.sub(r"(?i)^(?:\s*-(?:ExecutionPolicy|WindowStyle|WorkingDirectory"
                                 r"|OutputFormat|InputFormat|ConfigurationName|ep)\s+\S+"
                                 r"|\s*-\w+)*", "", rest).strip()
                    out += _shell_segments(pos, depth + 1) if pos else [(sep, s)]
                continue
            # AU's command runner: py -3 tools/guard/run.py [opts] -- <cmd> runs <cmd> and
            # prints its log tail, so a gate run through it is a gate run (2026-10-27:
            # every GF-GATE1 gate run through it was excluded as a file read)
            m = re.match(r"(?i)^(?:py(?:\.exe)?(?:\s+-3)?|python3?(?:\.exe)?)\s+[\"']?"
                         r"(?:[\w:.\\/ -]*?[\\/])?tools[\\/]guard[\\/]run\.py[\"']?\s"
                         r"(?:.*?\s)?--\s+(.*)$", s, re.S)
            if m:
                out += _shell_segments(m.group(1), depth + 1)
                continue
            m = re.match(r"(?i)^(?:[\w:.\\/-]*[\\/])?cmd(?:\.exe)?\s+/[ck]\s+(.*)$", s, re.S)
            if m:
                out += _shell_segments(_unquote(m.group(1)), depth + 1)
                continue
            m = re.match(r"^(?:[\w./-]*/)?(?:ba|z|da)?sh\s+(?:-\w+\s+)*-c\s+(.*)$", s, re.S)
            if m:
                out += _shell_segments(_unquote(m.group(1)), depth + 1)
                continue
        out.append((sep, s))
    return out


def _shell_runs(cmd: str) -> set[str]:
    """What a shell command line actually ran: 'gate' (tools/gate.ps1), 'lune'
    (lune run), 'capture' (capture-window.ps1), plus 'read' when it also reads a
    file outside a pipe (cat/Get-Content/git show ... <path>: old output)."""
    runs: set[str] = set()
    for sep, s in _shell_segments(cmd):
        if _RUN_GATE.match(s):
            runs.add("gate")
        elif _RUN_LUNE.match(s):
            runs.add("lune")
        elif _RUN_CAPTURE.match(s):
            runs.add("capture")
        elif sep != "|" and _READ_CMD.match(s) and re.search(r"\s[^-\s][^\s]*[\\/.:]\S*", s):
            runs.add("read")
    return runs


def _read_only(tool: str, cmd: str) -> bool:
    """A read tool, or a shell command line that runs no gate / test runner /
    capture anywhere in its chain (cd X && cat log, git -C . show, python -c ...)."""
    t = (tool or "").lower()
    if t in _READ_TOOLS:
        return True
    if t not in _SHELL_TOOLS:
        return False
    return not (_shell_runs(cmd) & {"gate", "lune", "capture"})


def _source_exclusion(tool: str, cmd: str, kind: str) -> str | None:
    """Gate / suite / regression / lune / boot / runtime verdicts come only from
    a Studio/runtime MCP tool, or from a shell command line that actually ran
    tools/gate.ps1 (any verdict) or `lune run` (the lune tally only) and reads
    no file outside a pipe. Everything else is read_only_command (shell, read
    tools) or not_verdict_source (any other tool)."""
    if kind not in _VERDICT_KINDS:
        return None
    t = (tool or "").lower()
    if t in _READ_TOOLS:
        return "read_only_command"
    if t in _SHELL_TOOLS:
        runs = _shell_runs(cmd)
        if "read" in runs:
            return "read_only_command"
        if "gate" in runs or ("lune" in runs and kind == "lune"):
            return None
        return "read_only_command"
    if _STUDIO_TOOL.search(t):
        return None
    return "not_verdict_source"


def _built_in_input(line: str, inp: str) -> bool:
    """The verdict line is the input's own text: verbatim, or every verdict word
    of it (SUITE / GATE / VERDICT / PASS / pass= ...) sits in the input's string
    literals (built by concatenation or formatting)."""
    if not line or not inp:
        return False
    if line in inp:
        return True
    words = {w.group(0) for w in _VERDICT_WORDS.finditer(line)}
    if not words:
        return False
    lit = "\n".join(g for m in _LITERAL.finditer(inp) for g in (m.group(1), m.group(2),
                                                                 m.group(4)) if g)
    return bool(lit) and all(w in lit for w in words)


def _count_check(verdict: str, counts: dict | None) -> tuple[str, str]:
    """A PASS whose own counts contradict it is UNKNOWN: fail > designedFails (the
    suite's deliberate negative-control FAILs; 2026-10-29 HK-TEST1: `pass=10 fail=1
    expect=10 designedFails=1 VERDICT PASS` was recorded UNKNOWN on every run and the
    sprint was parked), or pass != expect where expect is known. FAIL stays FAIL."""
    if verdict != PASS or not counts:
        return verdict, ""
    p, f, e = counts.get("pass"), counts.get("fail"), counts.get("expect")
    designed = int(counts.get("designed_fails") or 0)
    if f and f > designed:
        return UNKNOWN, f"verdict PASS with fail={f} (designedFails={designed})"
    if e is not None and p is not None and p != e:
        return UNKNOWN, f"verdict PASS with pass={p} != expect={e}"
    return verdict, ""


def _manifest_fp(files: dict) -> str:
    import hashlib
    body = "\n".join(f"{p}={str(h).split('/')[0]}" for p, h in sorted(files.items()))
    return "fnv1a32-manifest:" + hashlib.sha256(body.encode()).hexdigest()[:24]


def _fnv1a32(data: bytes) -> int:
    h = 2166136261
    for b in data:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _blob_bytes(ws, revision: str, rel: str) -> bytes | None:
    r = subprocess.run(["git", "-C", ws.path, "cat-file", "blob", f"{revision}:{rel}"],
                       capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else None


def _sections(text: str) -> list[tuple[str, str]]:
    """[(heading, body)] of '## ' sections (deeper headings stay in their body)."""
    out, name, buf = [], "", []
    for l in _lines(text):
        m = re.match(r"^##\s+(.+?)\s*$", l)
        if m:
            out.append((name, "\n".join(buf)))
            name, buf = m.group(1), []
        else:
            buf.append(l)
    out.append((name, "\n".join(buf)))
    return [(k, v) for k, v in out if k]


def _acceptance_items(text: str) -> list[str]:
    """Acceptance lines as items: bullets / numbered lines when the section
    has them (continuations folded in), else one item per non-empty line."""
    lines = [l for l in _lines(text) if l.strip()]
    if any(re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", l) for l in lines):
        return duty_bullets(text)
    return [l.strip() for l in lines]


def _accept_label(line: str) -> str:
    m = re.match(r"^\W*([A-Za-z]{0,3}\d+[a-z]?)\s*[:.)\]—-]\s", line)
    if m:
        return m.group(1)
    import hashlib
    return "h" + hashlib.sha1(re.sub(r"\s+", " ", line.strip().lower()).encode()).hexdigest()[:10]


_COMMUNITY_MCP_RE = re.compile(r"(?i)robloxstudio[\s_-]*mcp")
_OFFICIAL_MCP_RE = re.compile(r"(?i)roblox[\s_-]*studio")
_COMMUNITY_VER_RE = re.compile(r"(?i)robloxstudio-mcp(?:@([^\s\"']+))?")


def _read_mcp(path: str) -> tuple:
    """(mcp dict or None, error text) of a kilo.jsonc / opencode.jsonc."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return None, f"{name} missing"
    try:
        # v0.181.294: the shared parser every other kilo.jsonc reader uses (the
        # private stripper refused a BOM and rewrote ",}" inside strings)
        from foundry_automation import jsonc
        cfg = jsonc.parse(raw)
    except ValueError as e:                    # jsonc.JsoncError is a ValueError
        return None, f"{name} does not parse: {e}"
    mcp = cfg.get("mcp") if isinstance(cfg, dict) else None
    if isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict):   # OpenCode 2.x form
        mcp = {**{k: v for k, v in mcp.items() if k != "servers"}, **mcp["servers"]}
    if not isinstance(mcp, dict) or not mcp:
        return None, f"{name} has no 'mcp' servers"
    return mcp, ""


def _studio_kind(name: str, srv) -> str:
    """'community' (robloxstudio-mcp), 'official' (Roblox_Studio / mcp.bat / StudioMCP) or ''."""
    cmd = " ".join(str(x) for x in (srv.get("command") or [])) if isinstance(srv, dict) and \
        isinstance(srv.get("command"), list) else ""
    if _COMMUNITY_MCP_RE.search(name) or _COMMUNITY_MCP_RE.search(cmd):
        return "community"
    if _OFFICIAL_MCP_RE.search(name) or re.search(r"(?i)mcp\.bat|StudioMCP", cmd):
        return "official"
    return ""


def _srv_on(srv) -> bool:
    return not (isinstance(srv, dict) and (srv.get("enabled") is False
                                           or srv.get("disabled") is True))


def _kilo_mcp_studio(path: str, need: tuple = ("official", "community")) -> tuple:
    """(ok, detail): the config file lists every Roblox Studio MCP server in `need`, enabled.
    v0.181.298: both by default, the official Roblox_Studio server and the community
    robloxstudio-mcp (the gate's preflight resolves both; one alone passed before)."""
    name = os.path.basename(path) or "kilo.jsonc"
    mcp, err = _read_mcp(path)
    if mcp is None:
        return False, err
    kinds: dict = {"official": [], "community": []}
    for k, v in mcp.items():
        kind = _studio_kind(k, v)
        if kind:
            kinds[kind].append(k)
    if not kinds["official"] and not kinds["community"]:
        return False, f"no Roblox Studio server in {name} mcp: " + ", ".join(sorted(mcp))[:300]
    label = {"official": "the official Roblox_Studio server",
             "community": "the community robloxstudio-mcp server"}
    missing, off, on = [], [], []
    for kind in need:
        names = kinds[kind]
        enabled = [k for k in names if _srv_on(mcp[k])]
        if not names:
            missing.append(label[kind])
        elif not enabled:
            off.append(", ".join(names))
        else:
            on += enabled
    if missing or off:
        parts = []
        if missing:
            parts.append(f"{name} lacks " + " and ".join(missing))
        if off:
            parts.append("Roblox Studio MCP configured but disabled: " + "; ".join(off))
        return False, "; ".join(parts)
    return True, "configured: " + ", ".join(on)


def _community_versions(paths) -> dict:
    """{label: version} of the community robloxstudio-mcp command in each config file that
    lists one ('unpinned' when the command names no @version)."""
    out: dict = {}
    for path in paths:
        mcp, _ = _read_mcp(path)
        for k, v in (mcp or {}).items():
            if _studio_kind(k, v) != "community" or not isinstance(v, dict):
                continue
            cmd = " ".join(str(x) for x in (v.get("command") or []))
            m = _COMMUNITY_VER_RE.search(cmd)
            if m:
                out[f"{os.path.basename(path)} {k}"] = m.group(1) or "unpinned"
    return out


_SPRINT_ID = re.compile(r"^[A-Z][A-Za-z0-9.-]{1,30}$")
_SESSION = re.compile(r"^\W*SESSION\s+\d+")
_TICK = re.compile(r"^\s*-\s\[[ xX~]\]")          # [~] = in progress: open, not done
_CHECK_PREFIX = re.compile(r"^\s*-\s\[[ xX~]\]\s*")
_SUITE = re.compile(r"\bS\d{1,3}[a-z]?\b.*\b(?:PASS|FAIL|PASSED|FAILED)\b"
                    r"|\b(?:PASS|FAIL)\b.*\bS\d{1,3}[a-z]?\b")
_TALLY = re.compile(r"(?i)\b\d+\s+(?:passed|failed|errors?)\b|\b\d+\s*/\s*\d+\s+(?:PASS|FAIL)"
                    r"|\b(?:passed|failed)\s*[:=]\s*\d+|\bLUNE\s+\d+/\d+|^PASS: GATE HEAD\b")
_BASELINE = re.compile(r"(?i)\b(?:source|baseline)\b[^\n]{0,40}?\b(?=[0-9a-f]*\d)([0-9a-f]{7,40})\b")

# evidence contract: explicit verdict / tally lines printed by gate.ps1 and GateRunner
_SUITE_VERDICT = re.compile(r"^SUITE\s+(\S+)\s+pass=(\d+)\s+fail=(\d+)(?:\s+expect=(\d+))?"
                            r"(?:\s+designedFails=(\d+))?\b.*?\bVERDICT\s+(PASS|FAIL)\b")
_GATE_SUITE = re.compile(r"^(PASS|FAIL|SKIP):\s+GATE suite\s+(\S+)")
_GATE_REGRESSION = re.compile(r"^GATE regression\s+(\S+)\b.*?\bpass=(\d+)\s+skip=(\d+)\s+"
                              r"fail=(\d+)")
_GATE_REG_VERDICT = re.compile(r"^(PASS|FAIL|SKIP):\s+GATE regression\s+(\S+)")
_SHORT_TALLY = re.compile(r"^(S\d{1,3}[a-z]?|[A-Z]{1,5}_[A-Za-z0-9]+)\s+(PASS|FAIL)\s+(\d+)/(\d+)"
                          r"\s*$")
_LUNE = re.compile(r"^LUNE\s+(\d+)/(\d+)\s+(PASS|FAIL)\b")
_GATE_VERDICT = re.compile(r"^GATE\s+(\S+)\s+(PASS|FAIL)\b")
# the header line studio_gate's `calls` mode writes first in the lines file ([studio_calls])
_SCRIPTED_RUN = re.compile(r"^(\S+) scripted Studio run at HEAD ([0-9a-f]{40}) \(studio_gate "
                           r"calls, run_id (\S+?);")
_GATE_WORDS = {"regression", "suite", "HEAD", "RUN", "FINISH", "START"}
_GATE_HEAD = re.compile(r"^PASS: GATE HEAD ([0-9a-f]{7,40})")
_BOOT = re.compile(r"^BOOT\((server|client)\)\s+loaded=(\d+)\s+errors=(\d+)")
# a capture a GateRunner check took in the playtest: "CAPTURE <path> runtime=playtest ..."
# (no WxH: that form is capture-window.ps1's, parsed by artifacts.parse_capture_output)
_GATE_CAPTURE = re.compile(r"^CAPTURE\s+(\S+\.(?:png|jpe?g|webp))\s+runtime=(\S+)", re.I)
_STEP_RESULT = re.compile(r"^(PASS|FAIL):")
_BOOT_VERDICT = re.compile(r"^(PASS|FAIL):\s+BOOT\b.*?\((server|client)\b")
_VERIFY_LIVE = re.compile(r"^VERIFY\s+matched=(\d+)/(\d+)\s+mismatched=(\d+)\s+unresolved=(\d+)"
                          r"(?:\s+skipped=(\d+))?")
_LIVE_FILE = re.compile(r"^(MATCH|MISMATCH|UNRESOLVED)\s+(\S+)\s+live=(\S+)(?:\s+head=(\S+))?")
_STEP_LINE = re.compile(r"^(PASS|FAIL|SKIP):\s")
_TAGGED_STEP = re.compile(r"^(?:PASS|FAIL):\s+(S\d{1,3}[a-z]?|[A-Z]{1,5}_[A-Za-z0-9]+)\b")
_CALL_PLAN = re.compile(r"^CALL\s+(\d+)\s+\[vm=(\w+)\]\s+(\S+)\s+(\S+)\s+::\s+(.*)$")
_CHECK_MODULE = re.compile(r"WaitForChild\(\s*[\"']([A-Za-z0-9]+(?:_[A-Za-z0-9]+)*?)_check[\"']"
                           r"|\b([A-Za-z0-9]+(?:_[A-Za-z0-9]+)*?)_check\b")
_PLACE = re.compile(r"placeId:\s*(\d+)")
_VOID_TEXT = re.compile(r"(?i)teardown did not (?:complete|settle)|no player in world"
                        r"|DataModel (?:was )?(?:reset|closed)|playtest (?:is )?not running"
                        r"|\bVM (?:was )?(?:restarted|reset)\b|bridge (?:not connected|disconnected)")
_READ_CMD = re.compile(r"(?i)^(?:&\s*)?(?:cat|type|more|less|head|tail|grep|egrep|rg|findstr"
                       r"|Get-Content|gc|Select-String|sls|sed\s+-n|awk|wc|echo|printf"
                       r"|Write-Output|Write-Host|git\s+(?:show|log|diff|grep|blame))\b")
# a NEXT: stop note, any case, plain / bulleted / numbered / checkbox / bold; group 1 = indent
_NEXT = re.compile(r"(?i)^([ \t]*)(?:(?:[-*+]|\d+[.)])\s+)?(?:\[[ xX~]\]\s*)?[*_]*NEXT[*_]*\s*:")
_REQ_SECTION = re.compile(r"(?i)acceptance|checklist|regress|test|gate|verif|suite")
_SUITE_ID = re.compile(r"\b(S\d{1,3}[a-z]?|[A-Z]{1,5}_[A-Z]?\d+[A-Za-z0-9]*)\b")
# a suite id in prose is required only next to a run / verdict verb ...
_SUITE_VERB = re.compile(r"(?i)\b(?:re-?run|runs?|ran|execut(?:e|es|ed|ing)|pass(?:es|ed|ing)?"
                         r"|green|verdict|tally|gate)\b")
# ... and never right after a contrast / exclusion word ("unlike S9", "except S12")
_SUITE_NEG = re.compile(r"(?i)\b(?:unlike|except|excluding|without|not|no|skip(?:ping|s)?"
                        r"|besides|other\s+than|instead\s+of|vs\.?|versus)\s+(?:the\s+)?"
                        r"(?:suites?\s+)?[`*_]*$")
# "Acceptance", "Acceptance lines" or "Acceptance criteria", alone or with a note in brackets after
# it ("Acceptance lines (each = one PASS:/FAIL: line in tests/checks/<id>_check.lua)", as the kit's
# tools/guard/plan_new.py writes it). Other words after it make another heading ("Acceptance tests
# of the old gate", "Acceptance (old) see below")
_HEADING_NOTE = r"(?:[ \t]*\([^\n]*\)[ \t]*[.:]?)?[ \t\r]*$"
# characters of the section: before v0.181.380; now. The review packet shows 12,000 characters of
# a sprint's text (review.SPEC_CHARS), so more lines than these would be duties no reviewer reads
ACCEPT_BEFORE, ACCEPT_MOST = 3000, 8000
ACCEPT_CUT = ("(This acceptance section is longer than 8,000 characters. The lines after this one are not read "
              "and the sprint does not owe them: split the sprint.)")
_ACCEPT_HEADING = re.compile(r"(?im)^##[ \t]+acceptance(?:[ \t]+(?:lines|criteria))?" + _HEADING_NOTE)
_ACCEPT_HEADING_BEFORE = re.compile(r"(?im)^##[ \t]+acceptance(?:[ \t]+(?:lines|criteria))?[ \t]*$")
# shell tools: a gate / suite / boot verdict is credited only when the command ran a runner
_SHELL_TOOLS = ("bash", "shell", "powershell", "pwsh", "cmd", "sh")
_READ_TOOLS = ("read", "grep", "glob", "list", "ls", "view", "webfetch", "codesearch")
_STUDIO_TOOL = re.compile(r"(?i)studio|roblox|luau|runtime|playtest")
_VERDICT_KINDS = ("suite", "gate", "regression", "lune", "boot", "runtime")
_RUN_GATE = re.compile(r"(?i)^[\"']?(?:\.?[\\/])?(?:[\w:.\\/ -]*?[\\/])?tools[\\/]gate\.ps1[\"']?"
                       r"(?:\s|$)")
_RUN_LUNE = re.compile(r"(?i)^[\"']?(?:[\w:.\\/ -]*?[\\/])?lune(?:\.exe)?[\"']?\s+run\b")
_RUN_CAPTURE = re.compile(r"(?i)^[\"']?(?:\.?[\\/])?(?:[\w:.\\/ -]*?[\\/])?capture-window\.ps1"
                          r"[\"']?(?:\s|$)")
# the words a verdict line is made of: all of them in the input's string literals = typed in
_VERDICT_WORDS = re.compile(r"\b(?:SUITE|GATE|LUNE|BOOT|VERIFY|VERDICT|PASS|FAIL)\b"
                            r"|\b(?:pass|fail|expect|loaded|errors|matched|mismatched"
                            r"|unresolved)=")
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|\[(=*)\[(.*?)\]\3\]',
                      re.S)


def _plan_rel(task_id: str) -> str:
    if not _SPRINT_ID.match(task_id or ""):
        raise AdapterError(f"{task_id!r} is not a sprint id")
    return f"docs/progress/{task_id}_PLAN.md"


def _lines(text: str) -> list[str]:
    """Physical lines (\\n only, as grep / editors number them)."""
    return [l.rstrip("\r") for l in (text or "").split("\n")]


def _numbered(lines: list[str], idx) -> str:
    return "\n".join(f"{i + 1}: {lines[i]}" for i in idx)


def _is_glob(path: str) -> bool:
    return any(c in path for c in "*?[")


def _suite_line(line: str, task_id: str) -> bool:
    return bool(_SESSION.match(line) or _SUITE.search(line) or _TALLY.search(line)
                or re.search(r"\bGATE %s (?:PASS|FAIL)\b" % re.escape(task_id), line))


def _gate_verdict_and_heads(ev: str, task_id: str):
    """(last 'GATE <task> PASS|FAIL' match or None, ['PASS: GATE HEAD' shas before it])."""
    verdicts = list(re.finditer(r"^GATE %s (PASS|FAIL)\b" % re.escape(task_id), ev, re.M))
    if not verdicts:
        return None, re.findall(r"^PASS: GATE HEAD ([0-9a-f]{7,40})", ev, re.M)
    last = verdicts[-1]
    return last, re.findall(r"^PASS: GATE HEAD ([0-9a-f]{7,40})", ev[:last.start()], re.M)


def _checklist_lines(plan: str) -> list[tuple[int, str]]:
    """[(0-based line index, line)] of the plan's main '## Checklist' section."""
    out, on = [], False
    for i, line in enumerate(_lines(plan)):
        if re.match(r"^##\s+Checklist\b", line):
            if out:                                 # first section only
                break
            on = True
            continue
        if on and line.startswith("## "):
            break
        if on and _TICK.match(line):
            out.append((i, line))
    return out


def _close_step(plan: str) -> str:
    main = _checklist_lines(plan)
    return _CHECK_PREFIX.sub("", main[-1][1]).strip()[:160] if main else ""


def _section(text: str, name: str, as_before: bool = False) -> str:
    """The section '## <name>', alone or with a note in brackets after the name
    ("## Steps (tick `[x]` as each finishes)"). `as_before`: the heading alone, as before v0.181.380."""
    m = re.search(r"^## %s(?:\s*$%s)(.*?)(?=^## |\Z)" % (re.escape(name), "" if as_before else "|" + _HEADING_NOTE),
                  text, re.M | re.S)
    return m.group(1).strip()[:3000] if m else ""


def _accept_section(text: str, as_before: bool = False) -> str:
    """The acceptance section: '## Acceptance lines', '## Acceptance criteria' or
    '## Acceptance' (any case), alone or with a note in brackets after it; the first one
    present. All of it, up to ACCEPT_MOST characters and then up to a whole line: the
    prompt, the review and the duties read the same lines. `as_before`: as before
    v0.181.380, for a sprint that an earlier version started: the heading alone, and the
    first 3000 characters."""
    body = _accept_body(text, as_before)
    if as_before:
        return body[:ACCEPT_BEFORE]
    if len(body) <= ACCEPT_MOST:
        return body
    # it ends at a whole line (half a line would become a duty of its own); the prompt says
    # that the rest is not read (ACCEPT_CUT)
    cut = body.rfind("\n", 0, ACCEPT_MOST + 1)
    return body[:cut if cut > 0 else ACCEPT_MOST].rstrip()


def _accept_body(text: str, as_before: bool = False) -> str:
    m = (_ACCEPT_HEADING_BEFORE if as_before else _ACCEPT_HEADING).search(text or "")
    if not m:
        return ""
    end = re.compile(r"^## ", re.M).search(text, m.end())
    return text[m.end():end.start() if end else len(text)].strip()


def _drop_next(text: str) -> str:
    """The text without its NEXT blocks: each NEXT: line (any case; plain,
    bulleted or numbered) and every following line indented deeper than it
    (blank lines inside the block included)."""
    out, depth = [], None
    for l in _lines(text):
        if depth is not None:
            if not l.strip() or len(l.expandtabs(4)) - len(l.expandtabs(4).lstrip()) > depth:
                continue
            depth = None
        m = _NEXT.match(l)
        if m:
            depth = len(m.group(1).expandtabs(4))
            continue
        out.append(l)
    return "\n".join(out)


def _required_suites(text: str) -> list[str]:
    """Suite ids a requirement section requires. Rule: an id counts when it is
    structural -- the leading id(s) of a bullet / numbered item, or a whole cell
    of a table row -- or when its sentence has a run / verdict verb (run, rerun,
    execute, pass, green, verdict, tally, gate) and the id isn't right after a
    contrast word (unlike, except, without, not, skip, ...). A bare mention in
    prose ("the layout differs, unlike S9") is not a requirement."""
    out: list[str] = []

    def add(sid):
        if sid not in out:
            out.append(sid)

    ids = r"S\d{1,3}[a-z]?|[A-Z]{1,5}_[A-Z]?\d+[A-Za-z0-9]*"          # as _SUITE_ID
    lead = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX~]\]\s*)?((?:[`*_]*(?:%s)(?![\w])[`*_]*"
                      r"(?:\s*(?:,|/|\+|&|\band\b)\s*)?)+)" % ids)
    for line in _lines(text):
        m = lead.match(line)
        if m:
            for s in _SUITE_ID.finditer(m.group(1)):
                add(s.group(1))
        if line.lstrip().startswith("|"):
            for cell in line.strip().strip("|").split("|"):
                c = cell.strip().strip("`*_ ")
                if _SUITE_ID.fullmatch(c):
                    add(c)
        for sentence in re.split(r"(?<=[.;!?])\s+", line):
            if not _SUITE_VERB.search(sentence):
                continue
            for s in _SUITE_ID.finditer(sentence):
                if not _SUITE_NEG.search(sentence[:s.start()]):
                    add(s.group(1))
    return out


def _title(plan: str, task_id: str) -> str:
    first = plan.splitlines()[0] if plan else ""
    m = re.match(r"#\s*%s\s*[—-]\s*(.+?)(?:\s*[—-]\s*PLAN)?\s*$" % re.escape(task_id), first)
    return (m.group(1) if m else first.lstrip("# "))[:120]
