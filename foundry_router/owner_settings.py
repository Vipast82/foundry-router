"""A project's settings for its owner (v0.181.318, Roblox game factory plan 6 and 10.3, D17).

The Automation page's settings API for a control-center session: the project's owner (a
user who is not an admin, or a key of such a user) reads and edits their own projects'
settings here, but changes only the owner-editable fields (schema OWNER_EDITABLE_KEYS, an
allow-list; every other path is `admin_only`). Admins keep /admin/api/automation.

Every change a limited session makes is checked under the config store's lock against
what is stored at that moment:
- saving the draft: no admin-only path may differ from the current draft;
- resetting the draft: the same, against what it resets to;
- deploying: no admin-only path may differ between the draft and what is deployed (an
  admin's unfinished admin-only edits wait for an admin; a project's first deploy is an
  admin's);
- rolling back: no admin-only path may differ from what is deployed, nor (with
  reset_draft) from the draft.
A settings key with a dot in it is refused (it would flatten onto another path), and so is
any change of the role rules. The router-wide document (_router) is never reachable here;
an operator key that belongs to no user only reads.
"""

from __future__ import annotations

import functools
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from foundry_automation import ROUTER_DOC
from foundry_automation.document import canonical, flatten
from foundry_automation.schema import is_admin_only, owner_value_problem

from .automation_store import StoreError, check_project
from .control_api import ControlError, _err as _cerr, _op

router = APIRouter()
P = "/control/api/automation/projects"
MAX_BODY = 1_000_000                    # a project document is a few tens of KB
_MISSING = object()


def _guard(fn):
    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except ControlError as e:
            return _cerr(e)
        except StoreError as e:
            return JSONResponse({"error": str(e), "code": e.code, **e.extra},
                                status_code=e.status)
    return wrap


def _st(request: Request):
    return request.app.state.services.automation


def _full(s: dict) -> bool:
    """An admin: an admin user's session, or an admin-scoped key limited to no projects and
    owned by no user. Only such a session changes admin-only settings here."""
    return ("admin" in (s.get("scopes") or []) and s.get("role") != "user"
            and not s.get("projects"))


def _limited(s: dict) -> bool:
    return not _full(s)


def _may_write(s: dict) -> None:
    """Writes need an admin or a project's owner (a user's session or a user's key); an
    operator key that belongs to no user only reads."""
    if not (_full(s) or s.get("role") == "user"):
        raise ControlError("settings are changed by an admin or the project's owner",
                           "admin_only", 403)


def _project(request: Request, s: dict, project: str) -> str:
    project = check_project(project)
    if project == ROUTER_DOC:
        raise ControlError("the router-wide settings are for admins, on the admin API",
                           "admin_only", 403)
    if s.get("projects") and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    # a name nobody stored or owns is not made here (reading a draft would create it)
    if project not in (s.get("projects") or []) and \
            project not in {r.get("project") for r in _st(request).projects()}:
        raise ControlError("unknown project", "not_found", 404)
    return project


def _dotted(node, path="") -> list[str]:
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if "." in str(k):
                out.append(here)
            out.extend(_dotted(v, here))
    return out


def _same(a, b) -> bool:
    # canonical JSON, so True and 1, or 5 and 5.0, differ; a missing value differs from null
    if a is _MISSING or b is _MISSING:
        return a is b
    return canonical(a) == canonical(b)


def admin_only_changes(before, after) -> list[str]:
    """The admin-only paths whose value differs between two documents (a missing path and
    a null differ). Any change of the role rules counts as admin-only, and so does a
    settings key with a dot in it (it would flatten onto another path), a new roblox table
    (it would hide the legacy one, never-publish ids included) and an owner-editable value
    out of its bounds (reported as path: why)."""
    a = before if isinstance(before, dict) else {}
    b = after if isinstance(after, dict) else {}
    sa, sb = a.get("settings") or {}, b.get("settings") or {}
    if not isinstance(sa, dict) or not isinstance(sb, dict):
        return ["settings"]
    dots = _dotted(sb)
    if dots:
        return [f"{p} (a key with a dot)" for p in dots]
    fa, fb = flatten(sa), flatten(sb)
    out = []
    for p in sorted(set(fa) | set(fb)):
        old, new = fa.get(p, _MISSING), fb.get(p, _MISSING)
        if _same(old, new):
            continue
        if is_admin_only(p):
            out.append(p)
        elif new is not _MISSING:
            why = owner_value_problem(p, new)
            if why:
                out.append(f"{p} ({why})")
    if "roblox" in sb and "roblox" not in sa:
        out.append("roblox (a new table)")
    if not _same(a.get("role_rules", _MISSING), b.get("role_rules", _MISSING)):
        out.append("role_rules")
    return out


def _refuse(paths: list, what: str) -> None:
    if paths:
        shown = ", ".join(paths[:8]) + (" and more" if len(paths) > 8 else "")
        raise ControlError(f"{what} is refused (settings only an admin changes, or values past "
                           f"an owner's bounds): {shown}",
                           "admin_only", 403)


async def _read_body(request: Request) -> dict:
    try:
        size = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise ControlError("bad content-length") from None
    if size > MAX_BODY:
        raise ControlError("the request is too large", "too_large", 413)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise ControlError("the request is too large", "too_large", 413)
    def _no_constant(c):
        raise ValueError(c)
    try:
        b = json.loads(raw or b"{}", parse_constant=_no_constant)
    except ValueError:
        raise ControlError("body must be JSON") from None
    if not isinstance(b, dict):
        raise ControlError("body must be a JSON object")
    return b


def _call(fn, *a, **k):
    return run_in_threadpool(functools.partial(fn, *a, **k))


# ------------------------------------------------------------------------------- reads

@router.get("/control/api/automation/schema")
@_guard
async def schema(request: Request):
    s = _op(request)
    out = _st(request).schema()
    out["you_may_change_admin_only"] = not _limited(s)
    # v0.181.341 (gap audit, plan 8.3): with agent assignments enforced the router decides how
    # many agents run; the claude_* caps stay a local ceiling only
    try:
        out["agent_leases_enforce"] = bool(
            request.app.state.services.config_store.config.agent_leases.enforce)
    except Exception:                                            # noqa: BLE001
        out["agent_leases_enforce"] = False
    return out


@router.get(P)
@_guard
async def projects(request: Request):
    s = _op(request)
    rows = await _call(_st(request).projects)
    if s.get("projects"):
        rows = [r for r in rows if r.get("project") in s["projects"]]
    rows = [r for r in rows if r.get("project") != ROUTER_DOC]
    return {"projects": rows, "you_may_change_admin_only": not _limited(s)}


@router.get(P + "/{project}/draft")
@_guard
async def get_draft(request: Request, project: str):
    s = _op(request)
    return await _call(_st(request).draft, _project(request, s, project), s["actor"])


@router.get(P + "/{project}/revisions")
@_guard
async def revisions(request: Request, project: str, limit: int = 50):
    s = _op(request)
    return {"revisions": await _call(_st(request).revisions, _project(request, s, project),
                                     max(1, min(int(limit), 200)))}


@router.get(P + "/{project}/revisions/{rev}")
@_guard
async def revision(request: Request, project: str, rev: int):
    s = _op(request)
    return await _call(_st(request).revision, _project(request, s, project), rev)


@router.get(P + "/{project}/diff")
@_guard
async def diff(request: Request, project: str, to: str = "draft"):
    s = _op(request)
    return await _call(_st(request).diff, _project(request, s, project),
                       request.query_params.get("from", "deployed"), to)


@router.get(P + "/{project}/audit")
@_guard
async def audit(request: Request, project: str, limit: int = 100):
    s = _op(request)
    return {"audit": await _call(_st(request).audit, _project(request, s, project),
                                 max(1, min(int(limit), 500)))}


@router.get(P + "/{project}/applied")
@_guard
async def applied(request: Request, project: str, limit: int = 50):
    s = _op(request)
    return {"applied": await _call(_st(request).applied, _project(request, s, project),
                                   max(1, min(int(limit), 200)))}


# ------------------------------------------------------------------------------- writes

def _guard_for(s: dict, what: str):
    """The store's guard for a limited session: refuses a change of any admin-only path,
    checked under the store's lock against what is stored at that moment."""
    if not _limited(s):
        return None

    def check(before, after):
        if before is None:
            raise ControlError("a project's first deploy is an admin's", "admin_only", 403)
        _refuse(admin_only_changes(before, after), what)
    return check


async def _write(request: Request, s: dict, project: str):
    _may_write(s)
    return _project(request, s, project), await _read_body(request), _st(request)


@router.put(P + "/{project}/draft")
@_guard
async def put_draft(request: Request, project: str):
    s = _op(request, mutate=True)
    project, b, st = await _write(request, s, project)
    return await _call(st.save_draft, project, b.get("doc"), str(b.get("etag") or ""),
                       s["actor"], guard=_guard_for(s, "this draft"))


@router.post(P + "/{project}/draft/reset")
@_guard
async def reset_draft(request: Request, project: str):
    s = _op(request, mutate=True)
    project, b, st = await _write(request, s, project)
    rev = b.get("rev")
    try:
        rev = int(rev) if rev is not None else None
    except (TypeError, ValueError):
        raise ControlError("rev must be a number") from None
    return await _call(st.reset_draft, project, rev, s["actor"],
                       guard=_guard_for(s, "this reset (it would undo an admin's edits)"))


@router.post(P + "/{project}/validate")
@_guard
async def validate(request: Request, project: str):
    s = _op(request, mutate=True)
    project = _project(request, s, project)
    b = await _read_body(request)
    return await _call(_st(request).validate, project, b.get("doc"))


async def _router_notes(request: Request, s: dict, out: dict) -> dict:
    # a limited session changes no budget mode or cutoff, so nothing router-wide moves
    if _limited(s):
        return out
    from .automation_api import _apply_router_doc
    notes = await _apply_router_doc(request)
    if notes:
        out["router_notes"] = notes
    return out


@router.post(P + "/{project}/deploy")
@_guard
async def deploy(request: Request, project: str):
    s = _op(request, mutate=True)
    project, b, st = await _write(request, s, project)
    out = await _call(st.deploy, project, str(b.get("etag") or ""), str(b.get("note") or "")[:500],
                      s["actor"],
                      guard=_guard_for(s, "deploying this draft (an admin's edits wait for an admin)"))
    return out if out.get("unchanged") else await _router_notes(request, s, out)


@router.post(P + "/{project}/rollback")
@_guard
async def rollback(request: Request, project: str):
    s = _op(request, mutate=True)
    project, b, st = await _write(request, s, project)
    try:
        rev = int(b.get("rev"))
    except (TypeError, ValueError):
        raise ControlError("rollback needs {\"rev\": <number>}") from None
    out = await _call(st.rollback, project, rev, str(b.get("note") or "")[:500], s["actor"],
                      reset_draft=bool(b.get("reset_draft", True)),
                      guard=_guard_for(s, f"rolling back to revision {rev}"))
    return await _router_notes(request, s, out)
