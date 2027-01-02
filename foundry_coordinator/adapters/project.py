"""GenericAdapter: a project described entirely by its profile.

Task source: a JSON or TOML file in the workspace listing tasks
  {id, title, spec | spec_file, scope: [paths/globs], deps: [ids], tags: [..],
   allow_no_change: bool, context: [paths/globs]}
`context` (v0.181.256) lists unchanged files the reviewer is shown beside the diff; paths
the spec text names outside the scope are shown too.
Verification: the profile's [[verify.checks]].
Prompts: built-in templates, overridable with [prompts] implement / repair /
closeout (a file path relative to the profile, using {task} {title} {spec}
{scope} {findings} {rules} {report}).

A project with its own document formats or tools subclasses this in a narrow
adapter (see projects/animaluprising/adapter.py); the engine never changes.
"""

from __future__ import annotations

import glob
import json
import os
import re
import tomllib
from typing import Optional

from foundry_automation.project_words import say as project_say

from .base import (FAIL, PASS, ReviewContractDefaults, TaskSpec, VerificationResult,
                   bound_text, duty_bullets, evidence_item, report_instructions,
                   report_pointer, safe_rel, sha256_file)
from .verify_cmd import run_check


class AdapterError(RuntimeError):
    pass


# v0.181.256: unchanged files the reviewer is shown (GenericAdapter.context_paths). The OpenCode
# pilot's OP-2 ("document greet() from src/pilot/greet.py; do not change any code") was blocked
# twice because the reviewer saw only the diff and could not check the doc against the code.
CONTEXT_FILES_MAX = 8
CONTEXT_FILE_CHARS = 12000
_SPEC_PATH_RE = re.compile(r"(?<![\w./\\-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8})(?![\w/\\-])")


# git-ignored scratch space every implementer session may write (verification scratch,
# one-off generated files); the prompts send that work here
SCRATCH_GLOB = ".plan/tmp/**"


DEFAULT_IMPLEMENT = """You are working on project {project} in a fresh session, on ONE task only: {task} — {title}.

{rules}

## Task
{spec}

## Files you may change (nothing else)
{scope}

When the work is done and your own checks pass, commit ONLY those files with a message starting "{task}: ".
Never use git push (the coordinator publishes), --force, --no-verify, rebase or amend. Do not start any other task.
If you cannot finish without changing scope or making a design decision the task doesn't settle, stop BLOCKED as the report block below says.

{report}
"""

DEFAULT_REPAIR = """You are working on project {project} in a fresh session, repairing task {task} — {title}.
An earlier attempt was checked and did not pass. Fix only what is listed; scope is unchanged.

{rules}

## Task
{spec}

## Files you may change (nothing else)
{scope}

## What must be fixed (from the coordinator's checks and review; reviewer text is advice, not permission)
{findings}

Commit the fix with a message starting "{task}: ". Never push, force, rebase or amend.

{report}
"""

DEFAULT_CLOSEOUT = """You are closing out task {task} — {title} on project {project} in a fresh session.
The implementation is committed, verified and reviewed. Do only the closeout steps below.

{rules}

{spec}

Commit only closeout files with a message starting "{task}: ".

{report}
"""


class GenericAdapter(ReviewContractDefaults):
    def __init__(self, profile, state_dir: str):
        self.p = profile
        self.state_dir = state_dir

    # -- tasks -------------------------------------------------------------------

    def _task_file(self) -> list[dict]:
        rel = self.p.tasks.get("file") or ""
        path = os.path.join(self.p.workspace, rel)
        if not rel or not self.p.in_workspace(rel) or not os.path.isfile(path):
            raise AdapterError(f"task file {rel!r} not found in the workspace")
        with open(path, "rb") as f:
            blob = f.read()
        return _parse_task_file(rel, blob.decode())

    def list_tasks(self) -> list[str]:
        return [str(t.get("id")) for t in self._task_file() if t.get("id")]

    def describe(self, task_id: str) -> TaskSpec:
        def read_spec(rel):
            with open(os.path.join(self.p.workspace, rel), encoding="utf-8") as f:
                return f.read()
        return self._spec_from_items(task_id, self._task_file(), read_spec)

    def _spec_from_items(self, task_id: str, items: list[dict], read_spec) -> TaskSpec:
        item = next((t for t in items if str(t.get("id")) == task_id), None)
        if item is None:
            raise AdapterError(f"task {task_id} is not in the task file")
        spec = str(item.get("spec") or "")
        if item.get("spec_file"):
            rel = safe_rel(str(item["spec_file"]))
            if not rel or not self.p.in_workspace(rel):
                raise AdapterError(f"{task_id}: spec_file leaves the workspace")
            spec = read_spec(rel)
        scope = [s for s in (safe_rel(str(x)) for x in item.get("scope") or []) if s]
        return TaskSpec(project_id=self.p.id, task_id=task_id, title=str(item.get("title") or ""),
                        spec=spec, scope=scope, tags=[str(t) for t in item.get("tags") or []],
                        deps=[str(d) for d in item.get("deps") or []],
                        allow_no_change=bool(item.get("allow_no_change")), data=dict(item))

    def describe_at(self, task_id: str, revision: str, ws) -> TaskSpec:
        """The task as the reviewed commit defines it: the task file (and its
        spec_file) read with `git show <revision>:<path>`. A task file that
        isn't tracked at that revision falls back to the working tree, marked
        so (data["spec_source"] = "working tree")."""
        rel = safe_rel(self.p.tasks.get("file") or "")
        text = ws.show_at(revision, rel) if rel else None
        if text is None:
            spec = self.describe(task_id)
            spec.data.update(spec_source="working tree",
                             spec_note=f"task file {rel!r} is not tracked at {revision[:12]}")
            return spec
        blobs = {rel: ws.blob_at(revision, rel)}

        def read_spec(srel):
            body = ws.show_at(revision, srel)
            if body is None:
                raise AdapterError(f"{task_id}: spec_file {srel} does not exist at "
                                   f"{revision[:12]}")
            blobs[srel] = ws.blob_at(revision, srel)
            return body
        spec = self._spec_from_items(task_id, _parse_task_file(rel, text), read_spec)
        spec.data.update(spec_source="revision", spec_revision=revision, task_file=rel,
                         task_file_blob=blobs[rel], spec_blobs=blobs)
        return spec

    def dependency_done(self, dep: str) -> bool:
        """A dependency finished outside the coordinator (before it existed, or
        by hand). The generic adapter knows none."""
        return False

    def preflight_task(self, spec: TaskSpec) -> Optional[str]:
        """A reason the task can't start (missing spec, empty scope...), or None."""
        if not spec.scope and not spec.allow_no_change:
            return f"{spec.task_id} declares no files it may change"
        outside = [s for s in spec.scope if not any(
            s == d or s.startswith(d + "/") for d in self.p.allowed_dirs)]
        if outside:
            return (f"{spec.task_id} scope {outside} is outside the project's allowed_dirs "
                    f"{self.p.allowed_dirs}; the coordinator never widens scope")
        return None

    # -- prompts -------------------------------------------------------------------

    def _template(self, key: str, default: str) -> str:
        rel = self.p.prompts.get(key)
        if rel:
            path = os.path.join(os.path.dirname(self.p.path), rel)
            with open(path, encoding="utf-8") as f:
                return f.read()
        return default

    def rules_text(self, spec: TaskSpec) -> str:
        return str(self.p.prompts.get("rules_text") or "")

    def _fill(self, tpl: str, spec: TaskSpec, findings: str = "", extra: str = "") -> str:
        return tpl.format(project=self.p.name, task=spec.task_id, title=spec.title,
                          spec=(spec.spec + ("\n\n" + extra if extra else "")).strip(),
                          scope="\n".join(f"- {s}" for s in spec.scope) or "- (none)",
                          findings=findings or "- (none)", rules=self.rules_text(spec),
                          report=project_say(self.p, report_instructions()))

    def implement_prompt(self, spec: TaskSpec, ctx: dict) -> str:
        return self._fill(self._template("implement", DEFAULT_IMPLEMENT), spec)

    def repair_prompt(self, spec: TaskSpec, findings: list[str], ctx: dict) -> str:
        return self._fill(self._template("repair", DEFAULT_REPAIR), spec,
                          findings="\n".join(f"- {f}" for f in findings))

    def closeout_prompt(self, spec: TaskSpec, ctx: dict) -> str:
        steps = self.p.closeout.get("steps_text") or "Run the closeout steps."
        if ctx.get("retry_reason"):
            steps += ("\n\nAn earlier closeout attempt was incomplete. The coordinator's check "
                      f"said: {ctx['retry_reason']}")
        return self._fill(self._template("closeout", DEFAULT_CLOSEOUT), spec, extra=steps)

    def continue_prompt(self, spec: TaskSpec, reason: str) -> str:
        # 2026-10-27: a continuation is always the same session, which got the full
        # report block and MEMORY_NOTE grammar in its first prompt: a short pointer only
        return (f"Continue task {spec.task_id} where you stopped ({reason}). Same scope, same rules. "
                f"{report_pointer()}")

    # -- verification ----------------------------------------------------------------

    def verify(self, spec: TaskSpec, phase: str, revision: str, base: str) -> list:
        host = str(getattr(self.p, "__dict__", {}).get("lane_host") or "")
        if host:
            # Distributed Foundry phase b: the lane's worktree is on a slot; its checks run
            # there (the lane agent's verify job), judged here as a local run is
            from .. import lane_tunnel
            from .remote_git import LaneAgent
            from .verify_cmd import run_check_remote
            agent = LaneAgent(lambda: lane_tunnel.MANAGER.endpoint(host, "agent"), name=host)
            lane = str(self.p.__dict__.get("track") or "")
            slot_wt = str(self.p.__dict__.get("remote_workspace") or self.p.workspace)
            kw = {}
            try:
                from .. import slots as SL
                if (SL.configured(self.p).get(host) or {}).get("os") == "windows":
                    kw["slot_os"] = "windows"          # {python} there is "python"
            except Exception:                                     # noqa: BLE001
                pass
            return [run_check_remote(c, agent, self.p.id, lane, slot_wt, spec.task_id,
                                     revision, base, self.state_dir, **kw)
                    for c in self.p.checks if c.phase == phase]
        return [run_check(c, self.p.workspace, spec.task_id, revision, base, self.state_dir,
                          self.p.id) for c in self.p.checks if c.phase == phase]

    def session_audit(self, spec: TaskSpec, session_id: str, transcript: list,
                      revision: str) -> list:
        """Project-specific audit of a finished coding session (advisory
        results; the generic adapter has none)."""
        return []

    def live_test_sources(self, task_id: str) -> list:
        """Files (globs relative to the workspace, `{task}` = the task id) a
        session's test runs write line by line; live_tests.py counts their
        PASS:/FAIL: lines for the control center. None by default."""
        return []

    def closeout_mode(self) -> str:
        """none (engine just publishes), commands (closeout-phase checks run
        commands that write closeout files), session (a fresh coding session)."""
        return self.p.closeout.get("mode", "none")

    def closeout_duties(self, spec: TaskSpec) -> list[str]:
        """The duties a session closeout performs (from [closeout] steps_text):
        a BUILD review must neither require nor credit them."""
        return duty_bullets(str(self.p.closeout.get("steps_text") or ""))

    def commit_env(self, paths: list[str]) -> dict:
        """Environment for a coordinator commit of exactly `paths` (the project's
        hooks read their overrides there). Generic: none."""
        return {}

    def format_for_commit(self, paths: list[str]) -> str:
        """Format `paths` the way the project's commit hooks require, before a
        coordinator commit of model-written code. Returns a note ('' = nothing done)."""
        return ""

    def exempt_paths(self, spec: TaskSpec) -> list[str]:
        # 0.147.0: docs/memory is the coordinator's project memory, never a sprint's
        # code: its memory-notes commits must not unbind a gate, stale the gate block
        # in the review packet, or invalidate a review (GF-GATE1, 2026-10-27)
        from ..memory.layout import MEMORY_DIR
        out = list(self.p.exempt(spec.task_id))
        mem = MEMORY_DIR.rstrip("/") + "/"
        return out if mem in out else out + [mem]

    # -- approvals --------------------------------------------------------------------

    def approval_artifacts(self, spec: TaskSpec, patterns: list[str]) -> dict:
        """{relative path: sha256} of the frames an approval rule covers: its own patterns,
        plus the plan's glob scope entries that fall under them. 2026-11-02 AS-P10: the plan
        named docs/evidence/AS-P10/cand_A/*.png; the rule's docs/evidence/{task}/*.png does not
        reach sub-folders, so its 16 frames were never listed and the approval found none."""
        from ..profile import matches_any
        pats = [p.replace("{task}", spec.task_id) for p in patterns]
        extra = [s.replace("\\", "/") for s in (getattr(spec, "scope", None) or [])
                 if any(ch in s for ch in "*?[") and matches_any(s.replace("\\", "/"), pats)]
        out = {}
        for pat in dict.fromkeys(pats + extra):
            for path in sorted(glob.glob(os.path.join(self.p.workspace, pat), recursive=True)):
                rel = os.path.relpath(path, self.p.workspace).replace("\\", "/")
                if os.path.isfile(path) and self.p.in_workspace(rel):
                    out[rel] = sha256_file(path)
        return out

    def review_extra(self, spec: TaskSpec, revision: str) -> str:
        """Extra project-specific context for the reviewer (evidence excerpts)."""
        return ""

    def context_paths(self, spec: TaskSpec) -> list[tuple[str, str]]:
        """[(path, why)] of files the reviewer should read beside the diff: the task's own
        `context` list (paths or globs, in the task file), then repository paths its spec
        text names that are outside its scope (OP-2: "explains greet() from
        src/pilot/greet.py"). At most CONTEXT_FILES_MAX."""
        from ..profile import matches_any
        scope = [s_.replace("\\", "/") for s_ in (spec.scope or [])]
        out: list[tuple[str, str]] = []
        seen: set = set()

        def add(rel: str, why: str) -> None:
            rel = safe_rel(rel.replace("\\", "/")) if rel else ""
            if rel and rel not in seen and self.p.in_workspace(rel) and \
                    len(out) < CONTEXT_FILES_MAX:
                seen.add(rel)
                out.append((rel, why))

        for x in (spec.data or {}).get("context") or []:
            x = str(x).replace("\\", "/")
            if any(ch in x for ch in "*?["):
                for path in sorted(glob.glob(os.path.join(self.p.workspace, x), recursive=True)):
                    if os.path.isfile(path):
                        add(os.path.relpath(path, self.p.workspace), "the task's context list")
            else:
                add(x, "the task's context list")
        for m in _SPEC_PATH_RE.findall(spec.spec or ""):
            if m in scope or (scope and matches_any(m, scope)):
                continue                       # the task changes it: the diff shows it
            add(m, "named in the task spec")
        return out

    def review_evidence(self, spec: TaskSpec, revision: str, ws) -> list[dict]:
        """review_extra's text (as before), then the files context_paths() names, each read
        from the reviewed commit (never the working tree). A context-list file missing at
        the revision is a `missing` item; a path the spec merely mentions that does not
        exist is left out."""
        items = list(super().review_evidence(spec, revision, ws))
        show = getattr(ws, "show_at", None)
        if not callable(show):
            return items
        for rel, why in self.context_paths(spec):
            try:
                body = show(revision, rel)
            except Exception:                                    # noqa: BLE001
                body = None
            if body is None:
                if why == "the task's context list":
                    items.append(evidence_item(f"Context file {rel}", path=rel,
                                               revision=revision, status="missing", priority=4,
                                               note=f"{rel} does not exist at {revision[:12]}"))
                continue
            if "\x00" in body:
                continue                                         # binary: nothing to read
            blob = ""
            try:
                blob = ws.blob_at(revision, rel) or ""
            except Exception:                                    # noqa: BLE001
                blob = ""
            text, cut, omitted = bound_text(body, CONTEXT_FILE_CHARS)
            items.append(evidence_item(
                f"Context file {rel} (as of the reviewed commit)", path=rel, revision=revision,
                blob=blob, text=f"# {rel}@{revision[:12]}\n{text}", status="ok", truncated=cut,
                priority=4, note=f"{why}; read at the reviewed commit so the reviewer can check "
                                 f"the change against it (the diff shows any change to it)"
                                 + (f"; {omitted} lines cut" if cut else "")))
        return items

    # -- session permissions -------------------------------------------------------------

    # coordinator phase -> role whose rules the session gets
    ROLE_OF_PHASE = {"helper": "helper", "lead": "lead", "repair": "coordinator"}

    def edit_scope(self, spec: TaskSpec, phase: str) -> Optional[list[str]]:
        """The files a session of this task may edit (W2.2): the sprint's own
        scope, the closeout-exempt paths, the fast-lane runner outputs and
        captures, and the paths the [automation] scope_auto_approve allow-list
        grants by itself. None = no sprint scope applies (no spec, or a
        coordinator repair session, which edits its own worktree)."""
        if spec is None or phase == "repair":
            return None
        if phase == "helper":
            return []                                   # helpers never edit
        out = list(spec.scope) + list(self.exempt_paths(spec))
        try:
            from ..fast_lane import runner_patterns
            outputs, captures = runner_patterns(self, spec.task_id)
            out += outputs + captures
        except Exception:                                # noqa: BLE001
            pass
        from ..automation import get as auto_get
        for r in auto_get(self.p, "scope_auto_approve") or []:
            from ..scope import rule_pattern
            pat = rule_pattern(r, spec.task_id)
            if pat:
                out.append(pat)
        # 2026-10-27 rules streamline: prompts send scratch work to the git-ignored
        # .plan/tmp/, so every sprint may write there. docs/memory is the coordinator's
        # (MEMORY_NOTE lines): a scope grant keeps done_check's SCOPE row green, it never
        # makes the memory files a session's to edit (the old "docs/memory/" exempt entry
        # had no wildcard and matched nothing anyway)
        from ..memory.layout import MEMORY_DIR
        out.append(SCRATCH_GLOB)
        mem = MEMORY_DIR.rstrip("/")
        out = [x for x in out if not (x.replace("\\", "/").rstrip("/") == mem
                                      or x.replace("\\", "/").startswith(mem + "/"))]
        return list(dict.fromkeys(x for x in out if x))

    @property
    def profile(self):
        """`self` doubles as a Project stand-in for modules that read P.profile."""
        return self.p

    def session_permissions(self, spec: TaskSpec, phase: str) -> list[dict]:
        """Kilo permission rules for a session. Deny by default what an
        unattended session must never do; the profile adds its own; then the
        role's rules from the router (role_rules, after a deploy) with the
        sprint's edit scope injected, or, without deployed role rules, the
        floor (sprint scope, config-file denies, hard denies). The subagent
        rule comes BEFORE the role rules, so a GUI edit of `task_agents` wins."""
        rules = [
            {"permission": "agent_manager", "pattern": "*", "action": "deny"},
            {"permission": "external_directory", "pattern": "*", "action": "deny"},
            {"permission": "webfetch", "pattern": "*", "action": "deny"},
            {"permission": "websearch", "pattern": "*", "action": "deny"},
            {"permission": "doom_loop", "pattern": "*", "action": "deny"},
        ]
        for name, action in (self.p.client.get("permissions") or {}).items():
            if isinstance(action, dict):
                for pattern, act in action.items():
                    rules.append({"permission": name, "pattern": pattern, "action": act})
            else:
                rules.append({"permission": name, "pattern": "*", "action": str(action)})
        role = self.ROLE_OF_PHASE.get(phase, "implementer")
        rules += subagent_rules(self.p, role)
        from foundry_automation.role_rules import floor_rules, session_rules
        scope = self.edit_scope(spec, phase)
        role_rules = (getattr(self.p, "raw", None) or {}).get("role_rules")
        # v0.181.299: [roblox] studio_sync = "manual" lets the implementer (only) copy
        # committed code into Studio with the script tools; rojo (default) is unchanged.
        # v0.181.304: a hook the Roblox kit adapter fills; a generic project lifts nothing
        sync = self.studio_sync_for(spec, phase)
        if isinstance(role_rules, dict):
            rules += session_rules(role, role_rules.get(role), self.p.workspace, scope=scope,
                                   studio_sync=sync)
        else:
            rules += floor_rules(role, self.p.workspace, scope, studio_sync=sync)
        return rules

    def studio_sync_for(self, spec: TaskSpec, phase: str) -> str:
        """The studio_sync the permission rules of this session use (v0.181.299). A hook
        (v0.181.304): the generic adapter has no Studio and returns "rojo", the mode that
        lifts nothing; the Roblox kit adapter (projects/roblox/adapter.py) gives the
        project's mode to its main implementer session."""
        return "rojo"

    def grant_scope(self, spec: TaskSpec, path: str, reason: str) -> str:
        """revamp B10: add `path` to this task's scope in the task source (a JSON
        task file) for a coordinator scope grant. Returns the edited file's
        workspace-relative path ('' when it already lists it). The caller
        commits it. TOML task files are not rewritten (AdapterError)."""
        rel = self.p.tasks.get("file") or ""
        if not rel.endswith(".json"):
            raise AdapterError(f"scope grants need a JSON task file (not {rel!r})")
        full = os.path.join(self.p.workspace, rel)
        with open(full, encoding="utf-8") as f:
            raw = f.read()
        data = json.loads(raw)
        items = data.get("tasks") if isinstance(data, dict) else data
        item = next((t for t in items or [] if str(t.get("id")) == spec.task_id), None)
        if item is None:
            raise AdapterError(f"task {spec.task_id} is not in {rel}")
        scope = list(item.get("scope") or [])
        if path in scope:
            return ""
        item["scope"] = scope + [path]
        notes = dict(item.get("scope_grants") or {})
        notes[path] = reason[:300]
        item["scope_grants"] = notes
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(data, indent=1) + ("\n" if raw.endswith("\n") else ""))
        return rel

    def helper_permissions(self, spec: TaskSpec) -> list[dict]:
        """A coordinator helper session is read-only: no edits, shell, delegation,
        web or Studio. (The Kilo agent definition should deny the same; these
        session rules are the second layer.)"""
        rules = self.session_permissions(spec, "helper")
        for perm in ("edit", "write", "patch", "multiedit", "bash", "task", "todowrite"):
            rules.append({"permission": perm, "pattern": "*", "action": "deny"})
        helpers = (getattr(self.p, "raw", None) or {}).get("helpers") or {}
        for tool in helpers.get("deny_tools") or ["Roblox_Studio_*", "robloxstudio-mcp_*"]:
            rules.append({"permission": tool, "pattern": "*", "action": "deny"})
        return rules

    def doctor(self) -> list[tuple[str, str, str]]:
        """Read-only project diagnostics [(PASS|FAIL|WARN, check, detail)]."""
        out = []
        try:
            n = len(self.list_tasks())
            out.append((PASS, "task source", f"{n} tasks in {self.p.tasks.get('file')}"))
        except AdapterError as e:
            out.append((FAIL, "task source", str(e)))
        return out


def subagent_rules(profile, role: str = "implementer") -> list[dict]:
    """revamp B6 / W2.4: a session may not spawn its own subagents (Kilo `task`
    tool) except the read-only ones the role's rules name (`task_agents`,
    default `explore`); without deployed role rules, [automation]
    subagents_allowed. Emitted BEFORE the role rules, so a GUI edit of the
    role's `task` permission or `task_agents` wins (Kilo: the last matching
    rule wins), but after the profile's own rules, so a legacy `task: allow`
    there can't widen it."""
    from ..automation import get as auto_get
    role_rules = (getattr(profile, "raw", None) or {}).get("role_rules")
    if isinstance(role_rules, dict):
        from foundry_automation.role_rules import normalize
        allowed = list(normalize(role, role_rules.get(role))["task_agents"])
    else:
        allowed = list(auto_get(profile, "subagents_allowed") or [])
    return ([{"permission": "task", "pattern": "*", "action": "deny"}]
            + [{"permission": "task", "pattern": a, "action": "allow"} for a in allowed])


def _parse_task_file(rel: str, text: str) -> list[dict]:
    try:
        data = tomllib.loads(text) if rel.endswith(".toml") else json.loads(text)
    except ValueError as e:
        raise AdapterError(f"{rel}: {e}") from None
    items = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise AdapterError(f"{rel}: expected a list of tasks")
    return items


def failed_findings(results: list[VerificationResult]) -> list[str]:
    out = []
    for r in results:
        if r.result != PASS and r.required:
            first = (r.detail or "").strip().splitlines()[:6]
            out.append(f"check {r.check}: {r.result}" + (" — " + " | ".join(first) if first else "")
                       + (f" (raw output: {r.evidence})" if r.evidence else ""))
    return out


__all__ = ["GenericAdapter", "AdapterError", "failed_findings", "FAIL", "PASS"]
