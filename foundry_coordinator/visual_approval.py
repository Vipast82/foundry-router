"""Opt-in, revision-bound visual sign-off by an independent vision session.

This is a required review, separate from the optional visual-observation lane.
It never substitutes for the sprint's mechanical checks or code review. An
unavailable route, missing frame, uncertain answer or crash leaves the existing
approval gate unsatisfied.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re

from . import evidence_images
from . import model_calls, picture_labels, pictures
from .adapters.foundry import FoundryDenied, FoundryError
from .profile import matches_any

# 2026-11-09 UI-SQHP1: the judge kept failing HUD frames on Studio's viewport navigation
# widget and the Roblox core topbar, which no sprint can remove, and the sprint stopped to
# ask the owner to change Studio settings. They are the capture environment, not the product.
ENV_CHROME = ("Capture-environment chrome is never a defect: the Roblox core topbar (the "
              "menu, chat and backpack buttons Roblox draws in every experience), Studio's "
              "viewport navigation widget, view cube or axis gizmo, the device simulator's touch "
              "thumbstick and jump button, and Studio window chrome. Never report them, or "
              "anything Studio draws over the game, as defects. The game's own UI placed under "
              "the core topbar is still a defect (the topbar is in the live client too).")


def enabled(P) -> bool:
    return (P.profile.raw.get("approval") or {}).get("visual_model") is True


def _answer(text: str) -> dict:
    raw = str(text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.I)
    if fenced:
        raw = fenced.group(1)
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _required(P, spec, rule, arts: dict) -> tuple[list[tuple[str, str, bytes]], str]:
    pats = [p.replace("{task}", spec.task_id) for p in rule.artifacts]
    img = evidence_images.EXT
    named_set = set()
    for p in spec.scope:
        p = p.replace("\\", "/")
        if not p.lower().endswith(img) or not matches_any(p, pats):
            continue
        if any(ch in p for ch in "*?["):
            # 2026-11-02 AS-P10: a glob scope entry ("docs/evidence/AS-P10/*.png") was taken as
            # a literal frame path, reported "missing", and the approved sprint was sent back
            # until its review budget ran out. It requires every evidence frame it matches.
            hits = [a for a in arts if a.lower().endswith(img) and matches_any(a, [p])]
            if not hits:
                return [], f"no frame matches {p}"
            named_set.update(hits)
        else:
            named_set.add(p)
    if not named_set:
        # the sprint's own evidence folder (docs/evidence/<id>/): every image the rule covers
        # there is required, whether the plan lists the folder (2026-11-04: polish captures
        # were never reviewed) or not. 2026-11-17 FIN-5a1: a plan written before its sprint
        # was split listed docs/evidence/FIN-5a/** while the coordinator granted the frames
        # in docs/evidence/FIN-5a1/ as the sprint's own evidence; the review then found "no
        # required visual frames" for 187 captures and sent the closed sprint back until its
        # attempts ran out.
        folder = f"docs/evidence/{spec.task_id}"
        named_set.update(a for a in arts if a.lower().endswith(img)
                         and a.startswith(folder + "/"))
    named = sorted(named_set)
    if not named:
        return [], "the plan names no required visual frames"
    frames = []
    for rel in named:
        if rel not in arts:
            return [], f"required frame {rel} is missing"
        if not P.profile.in_workspace(rel):
            return [], f"required frame {rel} leaves the workspace"
        path = os.path.join(P.profile.workspace, rel)
        try:
            with open(path, "rb") as fh:
                blob = fh.read(8_000_001)
        except OSError as e:
            return [], f"cannot read {rel}: {e}"
        if len(blob) > 8_000_000 or not blob:
            return [], f"{rel} is empty or over the 8 MB review limit"
        if hashlib.sha256(blob).hexdigest() != arts[rel] and evidence_images.mime(blob):
            return [], f"{rel} changed while preparing visual review"
        mime = evidence_images.readable(blob)
        if not mime:
            return [], f"{rel} is not a readable PNG, JPEG or WebP frame"
        frames.append((rel, mime, blob))           # the file: only what is sent is unpacked (as_sent)
    return frames, ""


# Exact per-frame field values (UI-D1, 2026-10-20: the prompt named the fields but not their
# values, so a model answered validity "valid" for good frames and every one of them was
# counted as an invalid frame: 800+ bogus CHANGES findings in one round)
FRAME_FIELDS = (
    'Each frame object: "path" and "sha256" exactly as given, "image_seen": true only if you '
    'actually see the image, "subject_present": true when the expected UI is visible, '
    '"validity": exactly one of "ok", "invalid", "occluded", "missing_subject" ("ok" for a '
    'normal, readable capture, even one with defects), "observation": one line on what is '
    'visible, "findings": a list of defect strings (empty when the frame is fine).')
_OK_VALIDITY = {"ok", "valid", "good", "pass", "passed", "yes", "true"}


# B3 (2026-10-21): the structured retry of an inconclusive batch asks for this exact shape
# (Foundry passes it on as a json_schema response format)
FINDINGS_KEPT = 300                  # of one answer, in its record (the event shows ten)

VISION_SCHEMA = {
    "type": "object",
    "required": ["verdict", "frames", "limitations"],
    "additionalProperties": False,
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes_required", "uncertain"]},
        "limitations": {"type": "string"},
        "frames": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["path", "sha256", "image_seen", "subject_present", "validity",
                         "observation", "findings"],
            "properties": {
                "path": {"type": "string"}, "sha256": {"type": "string"},
                "image_seen": {"type": "boolean"}, "subject_present": {"type": "boolean"},
                "validity": {"type": "string",
                             "enum": ["ok", "invalid", "occluded", "missing_subject"]},
                "observation": {"type": "string"},
                "findings": {"type": "array", "items": {"type": "string"}}}}}},
}


# ---- clean-frame memory (v0.130.17, shared by every vision path since B3) ------------
# A frame the reviewer judged clean (seen, valid, no finding) at exact bytes is never sent
# to a vision model again for the task. The fast lane keeps its list under
# data.fast_lane.vision_clean; other paths use data.vision_clean. Both are read.

def clean_memory(t: dict) -> set:
    data = (t or {}).get("data") or {}
    return set(data.get("vision_clean") or []) | set(
        ((data.get("fast_lane") or {}).get("vision_clean")) or [])


def _task(store, pid: str, tid: str, default=None):
    fn = getattr(store, "task", None)
    return (fn(pid, tid) if callable(fn) else None) or default or {}


def remember_clean(store, pid: str, tid: str, hashes) -> None:
    hashes = [h for h in hashes if h]
    if not hashes or not callable(getattr(store, "merge_data", None)):
        return
    t = _task(store, pid, tid)
    mem = list(dict.fromkeys(list((t.get("data") or {}).get("vision_clean") or [])
                             + hashes))[-4000:]
    store.merge_data(pid, tid, vision_clean=mem)


def clean_frames(verdict: str, findings: list, rels: list) -> list:
    """The frames a verdict judged clean: all of them on approve; on changes_required only
    those no finding names, and only when every finding names a frame (a finding we can't
    place never lets a frame skip review)."""
    if verdict == "approve":
        return list(rels)
    notes = [str(f) for f in findings or []]
    if verdict != "changes_required" or not notes or \
            not all(any(rel in n for rel in rels) for n in notes):
        return []
    return [rel for rel in rels if not any(rel in n for n in notes)]


def _validity_ok(row: dict) -> bool:
    v = row.get("validity")
    if v is True:
        return True
    return isinstance(v, str) and v.strip().lower() in _OK_VALIDITY


def _valid_verdict(answer: dict, frames: list[tuple[str, str, bytes]], arts: dict) -> tuple[str, list[str]]:
    verdict = str(answer.get("verdict") or "").strip().lower().replace("-", "_").replace(" ", "_")
    verdict = {"approved": "approve", "approval": "approve", "changes": "changes_required",
               "change_required": "changes_required", "request_changes": "changes_required",
               "changes_requested": "changes_required", "unsure": "uncertain"}.get(verdict, verdict)
    if verdict not in ("approve", "changes_required", "uncertain"):
        return "uncertain", ["the vision model returned no valid verdict"]
    rows = answer.get("frames")
    if not isinstance(rows, list) or len(rows) != len(frames):
        return "uncertain", ["the vision model did not account for every required frame"]
    by_path = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            return "uncertain", ["a frame verdict has no path"]
        if row["path"] in by_path:
            return "uncertain", ["duplicate frame verdict"]
        by_path[row["path"]] = row
    if set(by_path) != {rel for rel, _, _ in frames}:
        return "uncertain", ["the frame verdicts name the wrong images"]
    findings = []
    for rel, _, _ in frames:
        row = by_path[rel]
        if row.get("sha256") != arts[rel] or row.get("image_seen") is not True:
            return "uncertain", [f"inspection of {rel} was not verified"]
        if not str(row.get("observation") or "").strip():
            return "uncertain", [f"{rel} has no visual observation"]
        if not isinstance(row.get("findings"), list):
            return "uncertain", [f"{rel} has no structured findings list"]
        for finding in row["findings"]:
            if not isinstance(finding, str) or not finding.strip():
                return "uncertain", [f"{rel} has an invalid finding"]
            findings.append(f"{rel}: {finding[:300]}")
        if row.get("subject_present") is not True or not _validity_ok(row):
            findings.append(f"{rel}: invalid, occluded or wrong UI subject: "
                            f"{row.get('observation', '')[:300]}")
    if verdict == "approve" and findings:
        return "changes_required", findings
    if verdict == "changes_required" and not findings:
        return "uncertain", ["changes required without a visible finding"]
    if verdict == "uncertain" and not findings:
        # every frame above was verified (image seen, sha256 matched, subject present,
        # validity ok, an observation) and none has a defect: that IS an approval, whatever
        # word the model put on top (UI-02a 2026-10-21: gpt-6-astra answered "uncertain" with
        # 20/20 clean frames on every retry, and the task stopped as inconclusive)
        return "approve", []
    return verdict, findings


def prior_approvals(store, pid: str, tid: str) -> list:
    fn = getattr(store, "approvals", None)
    if not callable(fn):
        return []
    try:
        return list(fn(pid, tid, "visual") or [])
    except Exception:                                            # noqa: BLE001
        return []


def accepted_hashes(store, pid: str, tid: str, t: dict) -> set:
    """W1.3: every frame sha a visual approval of this task already covers (approved,
    carried, or accepted with notes by the fast lane) plus the clean-frame memory.
    Such a frame is never sent to a vision model again."""
    out = set(clean_memory(_task(store, pid, tid, t)))
    for a in prior_approvals(store, pid, tid):
        out |= {str(v) for v in (a.get("artifacts") or {}).values() if v}
    return out


def _max_rounds(P) -> int:
    fl = getattr(P.profile, "fast_lane", None)
    try:
        return max(0, int((fl or {}).get("max_vision_rounds", 1)))
    except (TypeError, ValueError, AttributeError):
        return 1


def _file_sha(P, rel: str) -> str:
    path = os.path.join(P.profile.workspace, rel)
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def _carry_prior(c, P, t: dict, revision: str, why: str) -> bool:
    """Carry the latest visual approval to `revision` when every frame it covers
    still has the same bytes in the workspace (W1.3: the templated closeout moves
    HEAD, so an exact-revision approval from the fast lane never matched)."""
    pid, tid = P.id, t["task_id"]
    prior = prior_approvals(c.store, pid, tid)
    if not prior:
        return False
    last = prior[-1]
    arts = dict(last.get("artifacts") or {})
    if not arts:
        return False
    if any(_file_sha(P, rel) != sha for rel, sha in arts.items()):
        return False
    c.store.add_approval(pid, tid, "visual", revision, arts, last.get("approver") or "carried",
                         f"carried from the visual approval at "
                         f"{str(last.get('revision') or '')[:12]}: every frame it covers is "
                         f"byte-identical ({len(arts)} frame(s)); {why}; no model call")
    c.store.event(pid, tid, "visual_approval_carried", detail={
        "revision": revision, "from": last.get("revision"), "frames": len(arts), "why": why})
    return True


def _missing_frames(c, P, t: dict, spec, rule, revision: str, problem: str) -> None:
    """W1.3: a required frame that is missing (or a plan naming none) is a
    continuation: one recapture round in CHANGES_REQUIRED with the exact finding,
    then a stop the lead sees. Never a silent AWAITING_HUMAN forever."""
    pid, tid = P.id, t["task_id"]
    if _carry_prior(c, P, t, revision, f"the rule's frames could not be gathered ({problem})"):
        return
    data = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
    rounds = dict(data.get("visual_missing_rounds") or {})
    n = int(rounds.get(revision[:12]) or 0)
    finding = (f"visual approval: {problem}. Capture and commit the required frame(s) the plan "
               f"names (rule artifacts {list(rule.artifacts)}) at the current revision, by "
               f"explicit path; nothing else changes.")
    if n < 1 and callable(getattr(c, "reject_human", None)):
        rounds[revision[:12]] = n + 1
        if callable(getattr(c.store, "merge_data", None)):
            c.store.merge_data(pid, tid, visual_missing_rounds=rounds)
        c.store.event(pid, tid, "visual_frames_missing", detail={
            "revision": revision, "problem": problem[:300], "round": n + 1,
            "action": "recapture (CHANGES_REQUIRED)"})
        c.reject_human(pid, tid, [finding], "coordinator:visual_approval")
        return
    stop = getattr(c, "_stop", None)
    if callable(stop):
        from . import states as S
        c.store.event(pid, tid, "visual_frames_missing", detail={
            "revision": revision, "problem": problem[:300], "round": n,
            "action": "stop (after the recapture round)"})
        stop(P, _task(c.store, pid, tid, t), S.BLOCKED, {
            "blocker": f"visual approval: {problem} (still missing after the recapture round)"},
            cls="visual_frames_missing")
        return
    c.store.update_task(pid, tid, next_action=f"visual approval: {problem[:350]}")


def _accept_with_notes(c, P, t: dict, revision: str, arts: dict, actor: str, notes: list,
                       why: str) -> None:
    pid, tid = P.id, t["task_id"]
    notes = [str(n)[:400] for n in notes][:40]
    if callable(getattr(c.store, "merge_data", None)):
        cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
        c.store.merge_data(pid, tid, visual_notes=(list(cur.get("visual_notes") or [])
                                                   + notes)[-60:])
    c.store.add_approval(pid, tid, "visual", revision, arts,
                         f"coordinator:visual_approval ({actor})",
                         f"accepted with notes {why}: " + " | ".join(notes)[:1500])
    c.store.event(pid, tid, "visual_approval_accepted_with_notes", detail={
        "revision": revision, "why": why, "notes": notes[:20]})


def _approve(c, P, t: dict, revision: str, arts: dict, actor: str, note: str) -> None:
    """The approval, after what the review left to the owner was put to the owner (pictures.rest:
    nothing, unless picture_review_ends)."""
    pid, tid = P.id, t["task_id"]
    left = pictures.rest(c, P, tid, revision)
    if not left:
        c.store.add_approval(pid, tid, "visual", revision, arts, actor, note)
    elif pictures.to_owner(c, P, t, revision, arts, left, str(getattr(spec_of(P, tid), "title", ""))):
        _accept_with_notes(c, P, t, revision, arts, actor, left, "(the owner decides on these)")


def _frames_unchanged_since(P, spec, rule, revision: str) -> bool:
    """HEAD moved past the closeout revision (another sprint or a prep entry landed), but
    no commit since touched a frame the rule names: the bytes on disk are the revision's.
    2026-10-31 GF-RT1: a docs-only prep commit after its closeout left it waiting forever."""
    try:
        if not P.ws.is_ancestor(revision, P.ws.head()):
            return False
        changed = P.ws.changed_files(revision, P.ws.head())
    except Exception:                                    # noqa: BLE001 - fail closed
        return False
    pats = [p.replace("{task}", spec.task_id) for p in (rule.artifacts or [])]
    named = {p.replace("\\", "/") for p in spec.scope
             if p.lower().endswith(evidence_images.EXT)}
    return not any(path in named or (pats and matches_any(path, pats)) for path in changed)


BATCH_FRAMES = 10
BATCH_BYTES = 18 * 1024 * 1024


def _batch(P, todo: list) -> tuple:
    """The frames this call reviews: at most [approval] visual_batch_frames (10) and
    visual_batch_mb (18 MB) of image bytes, always at least one. 2026-11-04 POL: the polish
    re-audit makes ~200 captures; one request with all of them would pass the model's
    context and the API's request size. (frames, partial)."""
    cfg = P.profile.raw.get("approval") or {}
    try:
        n = max(1, int(cfg.get("visual_batch_frames") or BATCH_FRAMES))
        cap = max(1, int(float(cfg.get("visual_batch_mb") or 0) * 1024 * 1024))             if cfg.get("visual_batch_mb") else BATCH_BYTES
    except (TypeError, ValueError):
        n, cap = BATCH_FRAMES, BATCH_BYTES
    out, size = [], 0
    for f in todo:
        if out and (len(out) >= n or size + evidence_images.weight(f[2]) > cap):
            break
        out.append(f)
        size += evidence_images.weight(f[2])
    return out, len(out) < len(todo)


def step(c, P, t: dict, spec, rule, revision: str) -> None:
    """One fail-closed approval attempt; the caller rechecks artifact hashes. The model calls
    run beside the tick (model_calls): while one is out, this returns at once."""
    if not enabled(P) or rule.kind != "visual" or P.foundry is None:
        return
    if model_calls.of(c).running(P.id, t["task_id"]):
        return
    try:
        _step(c, P, t, spec, rule, revision)
    except model_calls.Pending:
        c.store.update_task(P.id, t["task_id"], next_action="visual review: waiting for the "
                            "model's answer")


def _step(c, P, t: dict, spec, rule, revision: str) -> None:
    if _inconclusive_waiting(c, P, t):
        return
    if str(getattr(rule, "rubric", "") or "").lower() == "asset":
        from . import asset_judge                    # v0.167.0: 3D model sprints
        return asset_judge.step(c, P, t, spec, rule, revision)
    pid, tid = P.id, t["task_id"]
    dirty = {path for _, path in P.ws.status()}
    if P.ws.head() != revision and not _frames_unchanged_since(P, spec, rule, revision):
        c.store.update_task(pid, tid, next_action="visual approval waits for the exact clean "
                            "closeout revision")
        return
    arts = P.adapter.approval_artifacts(spec, rule.artifacts)
    if any(path in dirty for path in arts):
        c.store.update_task(pid, tid, next_action="visual approval waits for committed "
                            "screenshot bytes")
        return
    frames, problem = _required(P, spec, rule, arts)
    if problem:
        if "missing" in problem or "names no required" in problem:
            return _missing_frames(c, P, t, spec, rule, revision, problem)
        c.store.update_task(pid, tid, next_action=f"visual approval: {problem[:350]}")
        return
    no = pictures.refused(c, P, tid, arts)
    if no:
        return _changes(c, P, t, revision, arts, "the owner's no", no, judge=False)
    # B3 / W1.3: frames already judged clean at these exact bytes (this path or the fast
    # lane), or covered by ANY earlier visual approval (approved, carried, accepted with
    # notes), are never sent again; when none is left the record itself is the approval
    mem = accepted_hashes(c.store, pid, tid, t)
    held = _held(c, pid, tid, t, revision)
    todo = [f for f in frames if arts.get(f[0]) not in mem
            and arts.get(f[0]) not in held["judged"]]
    if not todo and held["findings"]:
        # every frame of this revision has been looked at: the one complete list goes back
        return _send_held(c, P, t, revision, arts, held, held["actor"] or "model:visual")
    if not todo and pictures.rest(c, P, tid, revision):
        return _approve(c, P, t, revision, arts, held["actor"] or "coordinator:vision-memory", "")
    if not todo:
        c.store.add_approval(pid, tid, "visual", revision, arts, "coordinator:vision-memory",
                             f"every required frame was judged clean or accepted at these bytes "
                             f"earlier ({len(frames)} frame(s)); no model call")
        c.store.event(pid, tid, "visual_approval_from_memory", detail={
            "revision": revision, "frames": len(frames)})
        return
    frames, partial = _batch(P, todo)
    persona = P.profile.persona("visual_reviewer", tid)
    try:
        info = P.foundry.persona_info(persona)
    except FoundryError as e:
        c.store.update_task(pid, tid, next_action=f"visual approval route unavailable: {e}"[:500])
        return
    routes = (info or {}).get("routes") or []
    if not (info and info.get("exists", True) and info.get("enabled", True)
            and info.get("strict") is True and info.get("client_allowed") is not False
            and routes and all(r.get("vision") is True and r.get("model") for r in routes)):
        c.store.update_task(pid, tid, next_action="visual approval route is not verified "
                            "vision-capable for every possible model")
        return
    fingerprint = hashlib.sha256(json.dumps(
        [revision, arts] + ([sorted(r for r, _, _ in frames)] if partial else []),
        sort_keys=True).encode()).hexdigest()
    data0 = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
    tries = int((data0.get("visual_uncertain") or {}).get(fingerprint[:16]) or 0)
    key = f"visual-approval:{pid}:{tid}:{fingerprint}" + (f":retry{tries}" if tries else "")
    prior = c.store.op_begin(key, pid, tid, "visual_approval")
    calls, call = model_calls.of(c), (pid, tid, key)
    asked = calls.started(call)                  # made on an earlier tick: only its answer
    result: dict = {}
    if prior and not asked:
        result = prior.get("result") or {}
        if prior["status"] == "done":
            actor = f"model:{persona}/{result.get('served_model') or 'unknown'}"
            if partial and result.get("verdict") == "approve":
                # one batch of a large set: its frames join the clean memory; the set's
                # approval is recorded only once every frame is covered (v0.181.372: an
                # inconclusive one goes through _uncertain below, as an unbatched one does)
                remember_clean(c.store, pid, tid, [arts[r] for r, _, _ in frames])
                return
            if result.get("verdict") == "approve" and not c._valid_approval(
                    P, t, spec, rule, revision):
                _approve(c, P, t, revision, arts, actor,
                         f"recovered recorded model review {result.get('session_id')}; "
                         "policy visual_model v1")
            elif result.get("verdict") == "changes_required":
                _changes_or_hold(c, P, t, revision, arts, actor,
                                 list(result.get("findings") or []), frames, todo, partial)
            else:
                # W1.3: an inconclusive answer is retried once (structured), then
                # accepted with notes; never a dead end at AWAITING_HUMAN
                _uncertain(c, P, t, revision, arts, actor, fingerprint, tries,
                           list(result.get("findings") or []), frames, todo, partial)
            return
        from .lead import PROCESS_START
        if prior["status"] == "deferred" and c.clock() >= float(
                result.get("retry_at") or 0):
            pass
        elif prior["status"] == "started":
            pass                       # it broke off before the call: nothing was sent yet
        elif prior["status"] == "calling" and not result.get("restart_retry")                 and float(prior.get("created_ts") or 0) < PROCESS_START:
            # 2026-11-16 FIN-3a: a coordinator restart cut the 09:23 review off and the sprint
            # sat "outcome uncertain after restart" for good. As in asset_judge (VR-AS33): a
            # review has no side effect but its cost, so a call this process never made is
            # made once more; a second restart mid-call still waits for a human.
            result = {**result, "restart_retry": True}
            c.store.op_update(key, "calling", result)
            c.store.event(pid, tid, "visual_approval_restart_retry", detail={"key": key[:120]})
        else:
            if prior["status"] == "calling":
                c.store.update_task(pid, tid, next_action="visual review call outcome "
                                    "uncertain after restart; paid call not repeated")
                from .asset_judge import tell_uncertain
                tell_uncertain(c, pid, tid, key)
            return  # an in-flight/finished call is never paid for twice
    if not asked:
        try:
            frames = evidence_images.as_sent(frames)
        except evidence_images.Unreadable as e:
            c.store.op_update(key, "deferred", {"retry_at": c.clock() + 300, "reason": str(e)[:300]})
            c.store.update_task(pid, tid, next_action=f"visual approval: {e}"[:350])
            return
    sid = f"visual-approval-{fingerprint[:20]}"
    if not c.store.session(sid):
        c.store.add_session(sid, pid, tid, t["run_id"], "visual_reviewer", "visual_approval",
                            t["attempt"], "foundry-direct", persona,
                            {"parent": t.get("session_id"), "revision": revision})
    retry_note = ("This is the one retry of a review whose first answer could not be verified: "
                  "answer with exactly the JSON object the response schema describes, one frame "
                  "object per attached image, each sha256 copied exactly. " if tries else "")
    parts = [{"type": "text", "text": retry_note + (
        f"Review ALL {len(frames)} required current screenshots for project {pid}, task {tid}, "
        f"revision {revision}. Assess the sprint acceptance criteria below. Check the expected "
        "UI subject and state, readable text, clipping, overlap, contrast, target sizes, "
        "alignment, safe areas and visible defects in each viewport. Do not infer pixels "
        "from filenames or claim inspection without seeing each image. Return valid JSON "
        'with keys "verdict" (approve, changes_required or uncertain), "frames" (one '
        'object per image with path, sha256, image_seen, subject_present, validity, '
        'observation and findings), and "limitations". ' + FRAME_FIELDS + " "
        "Approve only if every required frame is valid, actually seen and has no visible "
        f"defect. {ENV_CHROME}{pictures.look_note(c, P, tid)}\n\nSprint criteria:\n"
        f"{spec.spec[:10000]}")}]
    room = BATCH_BYTES - sum(len(b) for _, _, b in frames)
    for rel, mime, blob in ([] if asked else frames):      # (its call was made with them)
        room -= pictures.add_earlier(c, P, tid, rel, arts[rel], parts, room)
        parts.append({"type": "text", "text": f"Required frame {rel}, SHA256 {arts[rel]}"})
        parts.append({"type": "image_url", "image_url": {
            "url": f"data:{mime};base64,{base64.b64encode(blob).decode()}"}})
    try:
        if not asked:
            P.foundry.bind(sid, pid, tid, t["run_id"], "visual_reviewer", persona,
                           parent=t.get("session_id") or "", purpose="review")
            c.store.op_update(key, "calling", {"session_id": sid, **(
                {"restart_retry": True} if result.get("restart_retry") else {})})
        kw = {"schema": VISION_SCHEMA} if tries else {}
        raw, meta = calls.get(call, lambda: P.foundry.chat(persona, [
            {"role": "system", "content": "You are a read-only, independent vision reviewer. "
             "Judge only the actual attached frames. Never waive test gates or invent evidence."},
            {"role": "user", "content": parts}], session_id=sid, max_tokens=5000, **kw))
        calls.done(call)
    except FoundryDenied as e:
        delay = max(60, int(e.retry_after or 300))
        c.store.op_update(key, "deferred", {"retry_at": c.clock() + delay,
                                            "reason": str(e)[:300]})
        c.store.update_task(pid, tid, next_action=f"visual approval deferred: {e}"[:500])
        return
    except FoundryError as e:
        c.store.op_update(key, "deferred", {"retry_at": c.clock() + 300,
                                            "reason": str(e)[:300]})
        c.store.update_task(pid, tid, next_action=f"visual approval unavailable: {e}"[:500])
        return
    served = str((meta or {}).get("served_model") or "")
    answer = _answer(raw)
    verdict, findings = _valid_verdict(answer, frames, arts)
    if served not in {r["model"] for r in routes}:
        verdict, findings = "uncertain", ["actual serving model was not verified as vision-capable"]
    # (every finding: the next tick makes the fix list and asks the judge from this record)
    c.store.op_update(key, "done", {"session_id": sid, "verdict": verdict,
                                    "served_model": served, "findings": findings[:FINDINGS_KEPT],
                                    "response_sha256": hashlib.sha256(str(raw).encode()).hexdigest()})
    c.store.update_session(sid, status="ended", outcome=verdict, ended_ts=c.clock())
    c.store.event(pid, tid, "model_visual_review", session_id=sid, detail={
        "verdict": verdict, "persona": persona, "served_model": served,
        "revision": revision, "artifacts": arts, "findings": findings[:10],
        "frames": picture_labels.frames_of(verdict, findings, [rel for rel, _, _ in frames])})
    remember_clean(c.store, pid, tid, [arts[r] for r in clean_frames(
        verdict, findings, [rel for rel, _, _ in frames])])
    if ((P.ws.head() != revision and not _frames_unchanged_since(P, spec, rule, revision)) or
            P.adapter.approval_artifacts(spec, rule.artifacts) != arts or
            any(path in {p for _, p in P.ws.status()} for path in arts)):
        c.store.update_task(pid, tid, next_action="visual review became stale; recapture "
                            "and review the current revision")
        return
    actor = f"model:{persona}/{served}"
    if partial and verdict == "approve":
        c.store.event(pid, tid, "visual_approval_batch", detail={
            "revision": revision, "frames": len(frames), "left": len(todo) - len(frames)})
        c.store.update_task(pid, tid, next_action=f"visual review: batch of {len(frames)} "
                            f"approved; {len(todo) - len(frames)} frame(s) left")
        return
    if verdict == "approve" and _held(c, pid, tid, t, revision)["findings"]:
        # the last batch is clean, earlier batches of this revision were not
        _send_held(c, P, t, revision, arts, _held(c, pid, tid, t, revision), actor)
    elif verdict == "approve":
        _approve(c, P, t, revision, arts, actor,
                 f"model visual review {sid}; policy visual_model v1")
    elif verdict == "changes_required":
        _changes_or_hold(c, P, t, revision, arts, actor, findings, frames, todo, partial)
    else:
        _uncertain(c, P, t, revision, arts, actor, fingerprint, tries, findings, frames, todo,
                   partial)


def _uncertain(c, P, t: dict, revision: str, arts: dict, actor: str, fingerprint: str,
               tries: int, findings: list, frames=(), todo=(), partial: bool = False) -> None:
    """W1.3: one structured retry of an inconclusive review, then accept with notes. A batch of
    a large set (`partial`) goes the same way, waits included (v0.181.372: a second inconclusive
    answer took its frames as clean); at the end only its frames are taken, with notes, and the
    next batch follows."""
    pid, tid = P.id, t["task_id"]
    if tries < 1 and callable(getattr(c.store, "merge_data", None)):
        cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
        unc = dict(cur.get("visual_uncertain") or {})
        unc[fingerprint[:16]] = tries + 1
        c.store.merge_data(pid, tid, visual_uncertain=unc)
        c.store.event(pid, tid, "visual_approval_retry", detail={
            "revision": revision, "why": findings[:4], "retry": tries + 1})
        c.store.update_task(pid, tid, next_action="visual review inconclusive; one structured "
                            "retry at the current revision")
        return
    waits, wait_s = _inconclusive_policy(P)
    if waits and tries < 1 + waits and callable(getattr(c.store, "merge_data", None)):
        # Review-until-clean mode: an inconclusive answer is no review. VR-AS01 2026-11-05
        # was accepted unreviewed when the Claude route was down and the local fallback
        # twice returned no valid verdict. Try again later, when a stronger route may be back.
        cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
        unc = dict(cur.get("visual_uncertain") or {})
        unc[fingerprint[:16]] = tries + 1
        until = c.clock() + wait_s
        c.store.merge_data(pid, tid, visual_uncertain=unc, visual_retry_after=until)
        c.store.event(pid, tid, "visual_approval_deferred", detail={
            "revision": revision, "why": findings[:4], "wait": tries, "of": waits,
            "retry_in_s": wait_s, "actor": actor})
        c.store.update_task(pid, tid, next_action=f"visual review inconclusive ({actor}); "
                            f"re-review in {wait_s // 60} min (wait {tries} of {waits})")
        return
    if waits:
        c.store.event(pid, tid, "visual_owner_items", detail={
            "revision": revision, "items": ["visual review stayed inconclusive after "
                                            f"{waits} deferred re-reviews"] + findings[:9]})
    held = _held(c, pid, tid, t, revision)
    if pictures.on(P):                           # what nobody could judge is the owner's, never taken
        pictures.keep_rest(c, P, tid, revision, pictures.unjudged(
            [f[0] for f in frames] or sorted(arts), findings))
    if partial and pictures.on(P):
        c.store.merge_data(pid, tid, visual_round={
            "revision": revision, "judged": sorted(held["judged"] | {arts[f[0]] for f in frames}),
            "findings": held["findings"], "actor": actor})
        c.store.event(pid, tid, "visual_approval_batch", detail={
            "revision": revision, "frames": len(frames), "left": len(todo) - len(frames),
            "notes": findings[:5], "not_judged": True})
        return
    if partial:
        remember_clean(c.store, pid, tid, [arts[r] for r, _, _ in frames])
        c.store.event(pid, tid, "visual_approval_batch", detail={
            "revision": revision, "frames": len(frames), "left": len(todo) - len(frames),
            "notes": findings[:5], "accepted_with_notes": True})
        return
    if held["findings"]:                         # v0.181.373: earlier batches of this revision were
        return _send_held(c, P, t, revision, arts, held, actor)           # not clean
    if pictures.on(P):
        return _approve(c, P, t, revision, arts, actor, "")
    _accept_with_notes(c, P, t, revision, arts, actor,
                       [f"inconclusive after one structured retry: {f}" for f in findings[:10]]
                       or ["inconclusive after one structured retry"],
                       "(inconclusive after one structured retry)")


def _inconclusive_policy(P) -> tuple:
    """([approval] visual_inconclusive_retries, visual_inconclusive_wait_s). Only in the
    review-until-clean mode (visual_rounds_max set): defaults 6 waits of 30 minutes. 0
    retries keeps the old rule (accept with notes after the one structured retry)."""
    cfg = (getattr(getattr(P, "profile", None), "raw", None) or {}).get("approval") or {}
    if "visual_rounds_max" not in cfg:
        return 0, 0
    try:
        return (max(0, int(cfg.get("visual_inconclusive_retries", 6))),
                max(60, int(cfg.get("visual_inconclusive_wait_s", 1800))))
    except (TypeError, ValueError):
        return 6, 1800


def _inconclusive_waiting(c, P, t: dict) -> bool:
    """True while a deferred re-review (see _uncertain) is not due yet."""
    d = dict((_task(c.store, P.id, t["task_id"], t) or {}).get("data") or {})
    until = float(d.get("visual_retry_after") or 0)
    if not until:
        return False
    if c.clock() < until:
        return True
    if callable(getattr(c.store, "merge_data", None)):
        c.store.merge_data(P.id, t["task_id"], visual_retry_after=None)
    return False


JUDGE_PERSONA = "Foundry-Kilo-Vision-Deep"
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"rulings": {"type": "array", "items": {
        "type": "object",
        "properties": {"finding": {"type": "string"},
                       "ruling": {"type": "string", "enum": ["real", "not_a_defect", "owner"]},
                       "instruction": {"type": "string"}},
        "required": ["finding", "ruling", "instruction"]}}},
    "required": ["rulings"]}


def _round_limits(P) -> tuple:
    """([approval] visual_rounds_before_judge, visual_rounds_max). Victor 2026-11-04: "it
    should go through as many reviews and fixes as needed ... and it should have a judge
    system". Without visual_rounds_max the old policy ([fast_lane] max_vision_rounds) holds."""
    cfg = P.profile.raw.get("approval") or {}
    if "visual_rounds_max" not in cfg:
        return None, None
    try:
        mx = max(1, int(cfg.get("visual_rounds_max") or 8))
        before = max(1, min(mx, int(cfg.get("visual_rounds_before_judge") or 2)))
    except (TypeError, ValueError):
        return 2, 8
    return before, mx


def _judge_batch(arts: dict, findings: list) -> tuple:
    """(the findings the judge rules on, the frames it sees). Frames go in the order the
    findings first name them, and a finding is sent only while its frame fits in
    BATCH_FRAMES (the rest stay real, as an unruled finding always has). 2026-11-08: the
    frames were the first BATCH_FRAMES named ones in alphabetical order, so VR-AS15's first
    findings (EN-SQUIRREL_q34_front, last alphabetically) were judged without their frame.
    A finding that names no frame (the asset judge's "N of M checklist items could not be
    judged" and "checklist C4 ..." lines) is judged on the frames left over (VR-AS40's
    judge got none on 2026-11-07 23:09)."""
    sent, named, unnamed = [], [], False
    for f in findings[:20]:
        rel = next((r for r in arts if str(f).startswith(r)), None)
        if rel is None:
            unnamed = True
        elif rel not in named:
            if len(named) >= BATCH_FRAMES:
                break
            named.append(rel)
        sent.append(f)
    if unnamed:
        named += [r for r in arts if r not in named][:max(0, BATCH_FRAMES - len(named))]
    return sent, named


def _judge(c, P, t: dict, revision: str, arts: dict, findings: list):
    """A second, independent vision model rules on each finding that came back after a
    fix round: real (fix it, with an instruction), not_a_defect, or owner. None when the
    judge cannot run (no vision route, an error): the caller keeps the fix loop going."""
    pid, tid = P.id, t["task_id"]
    personas = []
    for role, default in (("visual_judge", JUDGE_PERSONA), ("visual_reviewer", "")):
        try:
            name = P.profile.persona(role, tid)
        except Exception:                                        # noqa: BLE001
            name = default
        if name and name not in personas:
            personas.append(name)
    if P.foundry is None:
        return None
    from . import usage_hold                                     # v0.181.403: it waits
    if personas and usage_hold.why(P, personas[0]):
        raise model_calls.Pending
    sent, named = _judge_batch(arts, findings)
    head = (f"You are the judge for a disputed visual review of project {pid}, task {tid}, "
            f"revision {revision}. A vision reviewer raised the findings below and the sprint "
            "has already had at least one fix round. Look at the attached frames and rule on "
            "EACH finding: real (a defect a player would notice; give a concrete fix "
            "instruction), not_a_defect (the frame does not show it, or it is acceptable for "
            "the acceptance), or owner (it needs a design, art-direction or new-art decision). "
            "Return JSON {\"rulings\": [{\"finding\", \"ruling\", \"instruction\"}]}, one "
            "ruling per finding, in order.\n\nFindings:\n"
            + "\n".join(f"- {f}" for f in sent))
    parts = [{"type": "text", "text": head}]
    calls = model_calls.of(c)
    call = (pid, tid, "visual-judge:" + hashlib.sha256(
        json.dumps([revision, findings, personas]).encode()).hexdigest())
    for rel in ([] if calls.started(call) else named):     # (a call that was made has its frames)
        try:
            with open(os.path.join(P.profile.workspace, rel), "rb") as fh:
                blob = fh.read()
        except OSError:
            continue
        if rel.lower().endswith(".webp"):
            mime, blob = evidence_images.for_model(blob)
            if not mime:
                continue
        else:
            mime = "image/png" if rel.lower().endswith(".png") else "image/jpeg"
        parts.append({"type": "text", "text": f"Frame {rel}"})
        parts.append({"type": "image_url", "image_url": {
            "url": f"data:{mime};base64,{base64.b64encode(blob).decode()}"}})
    # The configured judge first; when the router refuses it (a persona this client key
    # may not use: VR-MAP1 2026-11-05 "may not use model 'Foundry-Kilo-Vision-Deep'") or it
    # has no vision route, the visual reviewer's persona judges, so rulings still happen.
    def ask():
        problems = []
        for persona in personas:
            try:
                info = P.foundry.persona_info(persona) or {}
                routes = info.get("routes") or []
                if not routes or not all(r.get("vision") is True for r in routes):
                    problems.append((persona, "no vision route on every model"))
                    continue
                sid = "visual-judge-" + hashlib.sha256(
                    json.dumps([revision, findings, persona]).encode()).hexdigest()[:20]
                # The router's work binding knows visual_reviewer, not visual_judge (that name
                # is only the profile role that picks the persona); VR-MAP1 got HTTP 400.
                P.foundry.bind(sid, pid, tid, t.get("run_id") or "", "visual_reviewer", persona,
                               parent=t.get("session_id") or "", purpose="review")
                raw, meta = P.foundry.chat(persona, [
                    {"role": "system", "content": "You are an impartial vision judge. Rule only "
                     "on what the attached frames show."},
                    {"role": "user", "content": parts}], session_id=sid, max_tokens=3000,
                    schema=JUDGE_SCHEMA)
                return raw, meta, persona, problems
            except Exception as e:                               # noqa: BLE001
                problems.append((persona, str(e)[:300]))
        return None, None, "", problems
    raw, meta, persona, problems = calls.get(call, ask)
    calls.done(call)
    for name, why in problems:
        c.store.event(pid, tid, "visual_judge_unavailable", detail={"persona": name,
                                                                    "error": why})
    if raw is None:
        return None
    rulings = (_answer(raw) or {}).get("rulings")
    if not isinstance(rulings, list) or not rulings:
        return None
    out = []
    for i, f in enumerate(findings[:min(len(rulings), len(sent))]):
        r = rulings[i] if isinstance(rulings[i], dict) else {}
        ruling = str(r.get("ruling") or "").lower()
        out.append({"finding": f,
                    "ruling": ruling if ruling in ("real", "not_a_defect", "owner") else "real",
                    "instruction": str(r.get("instruction") or "")[:400]})
    out += [{"finding": f, "ruling": "real", "instruction": ""} for f in findings[len(out):]]
    c.store.event(pid, tid, "visual_judge", detail={
        "revision": revision, "persona": persona,
        "served_model": str((meta or {}).get("served_model") or ""),
        "rulings": [{k: str(v)[:200] for k, v in x.items()} for x in out[:20]]})
    return out


# 2026-11 POL-7 (COORDINATOR_AUTOMATION_NEEDS item 11): three and more visual rounds a day,
# each fixing some overlaps and adding others. A large frame set is reviewed in batches, and
# the first batch with a finding sent the sprint back before the other batches were looked
# at, so every round found the next batch's problems. After [approval]
# visual_full_list_after_rounds fix rounds (default 2) every batch of the revision is
# reviewed first, ONE complete list goes back, and the fix session is told to re-capture
# and check every frame on it before it ends.
FULL_LIST_AFTER = 2
FULL_LIST_NOTE = ("COMPLETE LIST: every required frame of this revision was reviewed before "
                  "this list was sent ({n} finding(s), fix round {round}). Fix all of them in "
                  "this round. Before you end the turn, re-capture EVERY frame named below and "
                  "look at each new capture against its finding; a frame you did not "
                  "re-capture and check counts as not fixed, and the next review looks at "
                  "all of them.")


def spec_of(P, tid: str):
    try:
        return P.adapter.describe(tid)
    except Exception:                                            # noqa: BLE001 (only its title)
        return None


def _record_fix(c, P, t: dict, revision: str, findings: list, round_no: int) -> None:
    """What this visual round asked for, kept for the clash check (clash.py)."""
    if callable(getattr(c.store, "merge_data", None)):
        from . import clash
        clash.record_visual(c, P, t, revision, findings, round_no)


def _full_after(P) -> int:
    if pictures.on(P):
        return 0                                 # every look ends in one complete list
    cfg = P.profile.raw.get("approval") or {}
    try:
        return max(0, int(cfg.get("visual_full_list_after_rounds", FULL_LIST_AFTER)))
    except (TypeError, ValueError):
        return FULL_LIST_AFTER


def _held(c, pid: str, tid: str, t: dict, revision: str) -> dict:
    """This revision's findings held back while its other batches are reviewed:
    {"judged": {frame hashes}, "findings": [...], "actor"}."""
    cur = ((_task(c.store, pid, tid, t) or {}).get("data") or {}).get("visual_round") or {}
    if cur.get("revision") != revision:
        return {"judged": set(), "findings": [], "actor": ""}
    return {"judged": set(cur.get("judged") or []), "findings": list(cur.get("findings") or []),
            "actor": str(cur.get("actor") or "")}


def _changes_or_hold(c, P, t: dict, revision: str, arts: dict, actor: str, findings: list,
                     frames: list, todo: list, partial: bool) -> None:
    """A batch asked for changes. After the configured number of fix rounds, and while other
    frames of the revision are still unreviewed, its findings are held and the next batch
    follows; otherwise they go back now (with whatever was held)."""
    pid, tid = P.id, t["task_id"]
    cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
    rounds = int(cur.get("visual_changes_rounds") or 0)
    held = _held(c, pid, tid, t, revision)
    left = len(todo) - len(frames)
    kept = pictures.keep(c, P, tid, findings, revision, arts)
    if not kept and partial and left > 0:        # only notes: these frames are done
        remember_clean(c.store, pid, tid, [arts[r] for r, _, _ in frames])
        return
    if not kept and held["findings"]:
        return _send_held(c, P, t, revision, arts, held, actor)
    findings = kept or findings
    full = rounds >= _full_after(P) and callable(getattr(c.store, "merge_data", None))
    if full and partial and left > 0:
        judged = held["judged"] | {arts[r] for r, _, _ in frames}
        allf = held["findings"] + [str(f) for f in findings]
        c.store.merge_data(pid, tid, visual_round={
            "revision": revision, "judged": sorted(judged), "findings": allf[:300],
            "actor": actor})
        c.store.event(pid, tid, "visual_findings_held", detail={
            "revision": revision, "held": len(allf), "left": left, "round": rounds + 1})
        c.store.update_task(pid, tid, next_action=f"visual review: {len(allf)} finding(s) "
                            f"held; {left} frame(s) left before the one fix list goes back")
        return
    if held["findings"]:
        return _send_held(c, P, t, revision, arts,
                          {**held, "findings": held["findings"] + [str(f) for f in findings]},
                          actor)
    _changes(c, P, t, revision, arts, actor, findings,
             lead_in=FULL_LIST_NOTE.format(n=len(findings), round=rounds + 1) if full else "")


def _send_held(c, P, t: dict, revision: str, arts: dict, held: dict, actor: str) -> None:
    pid, tid = P.id, t["task_id"]
    cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
    rounds = int(cur.get("visual_changes_rounds") or 0)
    findings = list(held["findings"])

    def sending():
        c.store.merge_data(pid, tid, visual_round=None)
        c.store.event(pid, tid, "visual_full_list", detail={
            "revision": revision, "findings": len(findings), "round": rounds + 1})
    _changes(c, P, t, revision, arts, actor, findings,
             lead_in=FULL_LIST_NOTE.format(n=len(findings), round=rounds + 1), sending=sending)


def _changes(c, P, t: dict, revision: str, arts: dict, actor: str, findings: list,
             lead_in: str = "", sending=None, judge: bool = True) -> None:
    """Vision CHANGES after closeout: back into a fix round (CHANGES_REQUIRED). With
    [approval] visual_rounds_max set, rounds continue until the frames are clean; from
    visual_rounds_before_judge on, a judge model rules on each finding first; at the max
    the rest is accepted with notes and flagged for the owner. Without it, the old policy:
    at most [fast_lane] max_vision_rounds rounds (default 1), then accepted with notes."""
    pid, tid = P.id, t["task_id"]
    cur = dict((_task(c.store, pid, tid, t) or {}).get("data") or {})
    rounds = int(cur.get("visual_changes_rounds") or 0)
    before, hard = _round_limits(P)
    ends = pictures.ends(c, P, tid, arts)
    title = str(getattr(spec_of(P, tid), "title", ""))
    if ends:
        kept, rest = pictures.keep(c, P, tid, findings, revision, arts), pictures.rest(c, P, tid, revision)
        if not kept:
            if rest and not pictures.to_owner(c, P, t, revision, arts, rest, title):
                return
            return _accept_with_notes(c, P, t, revision, arts, actor, findings,
                                      "(nothing left of the agreed list)")
        findings, rounds, hard = kept, pictures.rounds_done(cur), pictures.ROUNDS
        before = min(before or hard, hard)
        if rounds >= hard and not pictures.to_owner(c, P, t, revision, arts, findings + rest, title):
            return                               # the router did not take them: again next tick
    rulings = None
    if judge and hard is not None and before <= rounds < hard:
        # first: while the judge's answer is out (Pending) nothing may have been written yet
        kept = cur.get("picture_judged") or {}
        rulings = kept["rulings"] if kept.get("revision") == revision else \
            _judge(c, P, t, revision, arts, findings)
        asks = [x["finding"] for x in rulings or [] if x["ruling"] == "owner"]
        if ends and asks and not any(x["ruling"] == "real" for x in rulings) and not pictures.to_owner(
                c, P, t, revision, arts, asks + rest, title):
            c.store.merge_data(pid, tid, picture_judged={"revision": revision, "rulings": rulings})
            return                               # asked again next tick, the judge is not
    if sending is not None:
        sending()
    if hard is not None:
        if rounds >= hard:
            c.store.event(pid, tid, "visual_rounds_exhausted", detail={
                "revision": revision, "rounds": rounds, "findings": findings[:10]})
            _accept_with_notes(c, P, t, revision, arts, actor, findings,
                               f"after {rounds} fix round(s): " + (
                                   "the owner decides on what is left" if ends
                                   else "the cap; owner to review"))
            return
        if rulings is not None:
            real = [x for x in rulings if x["ruling"] == "real"]
            owner = [x for x in rulings if x["ruling"] == "owner"]
            if not real:
                if owner:
                    c.store.event(pid, tid, "visual_owner_items", detail={
                        "revision": revision, "items": [x["finding"][:300] for x in owner]})
                _accept_with_notes(c, P, t, revision, arts, actor,
                                   [f"judge {x['ruling']}: {x['finding']}" for x in rulings],
                                   "(judge: no real defect left)")
                return
            if ends and owner:                   # asked when the review ends: these are not fixed now
                pictures.keep_rest(c, P, tid, owner=[x["finding"] for x in owner])
            findings = [x["finding"] + (f" -- judge: {x['instruction']}"
                                        if x["instruction"] else "") for x in real]
        if callable(getattr(c, "reject_human", None)):
            pictures.sent_back(c, P, tid, revision, findings, revision, arts)
            if callable(getattr(c.store, "merge_data", None)):
                c.store.merge_data(pid, tid, visual_changes_rounds=int(
                    cur.get("visual_changes_rounds") or 0) + 1)
            c.store.event(pid, tid, "visual_approval_changes", detail={
                "revision": revision, "round": rounds + 1, "of": hard,
                "findings": findings[:10], "complete_list": bool(lead_in)})
            _record_fix(c, P, t, revision, findings, rounds + 1)
            c.reject_human(pid, tid, ([lead_in] if lead_in else []) + findings, actor)
            return
    mx = _max_rounds(P)
    if rounds < mx and callable(getattr(c, "reject_human", None)):
        if callable(getattr(c.store, "merge_data", None)):
            c.store.merge_data(pid, tid, visual_changes_rounds=rounds + 1)
        c.store.event(pid, tid, "visual_approval_changes", detail={
            "revision": revision, "round": rounds + 1, "of": mx, "findings": findings[:10],
            "complete_list": bool(lead_in)})
        _record_fix(c, P, t, revision, findings, rounds + 1)
        c.reject_human(pid, tid, ([lead_in] if lead_in else []) + findings, actor)
        return
    _accept_with_notes(c, P, t, revision, arts, actor, findings,
                       f"after {rounds} CHANGES round(s)")
