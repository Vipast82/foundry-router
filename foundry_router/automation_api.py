"""HTTP surface of the automation config store (automation_store.py).

  GUI / admin   /admin/api/automation/*  (the admin key when protect_admin is on).
                Every PUT/POST needs `X-Foundry-Automation: 1`: a custom header
                forces a CORS preflight, so another site can't post here.
  coordinator   GET  /v1/foundry/control/config?project=   the deployed revision
                POST /v1/foundry/control/config/applied     what it applied
                (orchestration scope, checked by client_auth for /v1/foundry/*)

Contract: side-session notes revamp/config_api.md.
"""

from __future__ import annotations

import functools
import logging
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from foundry_automation import ROUTER_DOC
from foundry_automation import role_rules as RR

from . import client_auth
from .automation_store import StoreError, check_project

log = logging.getLogger(__name__)
router = APIRouter()
P = "/admin/api/automation"


def _st(request: Request):
    return request.app.state.services.automation


def _err(e: StoreError) -> JSONResponse:
    return JSONResponse({"error": str(e), "code": e.code, **e.extra}, status_code=e.status)


def _guard(fn):
    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except StoreError as e:
            return _err(e)
    return wrap


def _actor(request: Request) -> str:
    try:
        cc = request.app.state.services.control
        s = cc.op_session(request.cookies.get("fr_cc", ""))
        if s and s.get("actor"):
            return str(s["actor"])[:80]
    except Exception:                                            # noqa: BLE001
        pass
    c = client_auth.current()
    cid = c.get("client_id") or ""
    if cid and cid != "anonymous":
        return cid[:80]
    hdr = (request.headers.get("x-foundry-actor") or "").strip()
    return hdr[:80] or "admin-ui"


def _own_guard(what: str):
    """The store's guard for an admin key limited to projects: in its projects' settings it changes
    what the project's owner may change (owner_settings.py). None for everybody else."""
    held = client_auth.held_to()
    if not held:
        return None
    from .control_center import ControlError
    from .owner_settings import _guard_for
    check = _guard_for({"scopes": ["admin"], "projects": held}, what)

    def guard(before, after):
        try:
            check(before, after)
        except ControlError as e:
            raise StoreError(str(e), e.code, e.status) from None
    return guard


def _mutating(request: Request) -> None:
    if (request.headers.get("x-foundry-automation") or "").strip() != "1":
        raise StoreError("missing X-Foundry-Automation: 1 header", "csrf", 403)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        raise StoreError("body must be JSON") from None
    if not isinstance(b, dict):
        raise StoreError("body must be a JSON object")
    return b


async def _apply_router_doc(request: Request, doc: Optional[dict] = None) -> list[str]:
    """The cutoffs in force -> each backend's usage_limit_pct in config.yaml, then rebuild
    the pool: the _router document's per-backend cutoffs, lowered by a project's budget
    mode (budget_caps.py). `doc` None = a project document changed, read _router's. A key limited
    to projects changes no budget mode, so nothing moves."""
    if client_auth.held_to():
        return []
    from . import budget_caps
    return await budget_caps.apply(request.app.state.services, doc)


# --------------------------------------------------------------------------- admin (GUI)

@router.get(P + "/schema")
async def get_schema(request: Request):
    out = _st(request).schema()
    # v0.181.341: the admin's Project settings shows "decided by the router" beside the
    # claude_* caps while agent assignments are enforced (plan 8.3)
    try:
        out["agent_leases_enforce"] = bool(
            request.app.state.services.config_store.config.agent_leases.enforce)
    except Exception:                                            # noqa: BLE001
        out["agent_leases_enforce"] = False
    return out


@router.get(P + "/projects")
async def list_projects(request: Request):
    held = client_auth.held_to()
    return {"projects": [p for p in _st(request).projects()
                         if not held or p.get("project") in (*held, ROUTER_DOC)]}


@router.get(P + "/projects/{project}/draft")
@_guard
async def get_draft(request: Request, project: str):
    return _st(request).draft(project, _actor(request))


@router.put(P + "/projects/{project}/draft")
@_guard
async def put_draft(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    return _st(request).save_draft(project, b.get("doc"), str(b.get("etag") or ""),
                                   _actor(request), guard=_own_guard("this draft"))


@router.post(P + "/projects/{project}/draft/reset")
@_guard
async def reset_draft(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    rev = b.get("rev")
    return _st(request).reset_draft(project, int(rev) if rev is not None else None,
                                    _actor(request), guard=_own_guard(
                                        "this reset (it would undo an admin's edits)"))


@router.post(P + "/projects/{project}/validate")
@_guard
async def validate(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    return _st(request).validate(project, b.get("doc"))


@router.post(P + "/projects/{project}/import")
@_guard
async def import_profile(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    text = b.get("toml")
    if not isinstance(text, str) or not text.strip():
        raise StoreError("send the profile text as {\"toml\": \"...\"}", "bad_toml")
    return _st(request).import_profile(project, text, _actor(request),
                                       dry_run=bool(b.get("dry_run")),
                                       guard=_own_guard("this import"))


@router.post(P + "/projects/{project}/deploy")
@_guard
async def deploy(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    st = _st(request)
    out = st.deploy(project, str(b.get("etag") or ""), str(b.get("note") or ""),
                    _actor(request), guard=_own_guard(
                        "deploying this draft (an admin's edits wait for an admin)"))
    if check_project(project) == ROUTER_DOC and not out.get("unchanged"):
        out["router_notes"] = await _apply_router_doc(request, st.deployed(project)["doc"])
    elif not out.get("unchanged"):
        # a project's budget mode lowers the router's cutoffs (budget_caps.py)
        notes = await _apply_router_doc(request)
        if notes:
            out["router_notes"] = notes
    return out


@router.get(P + "/projects/{project}/revisions")
@_guard
async def revisions(request: Request, project: str, limit: int = 50):
    return {"revisions": _st(request).revisions(project, limit)}


@router.get(P + "/projects/{project}/revisions/{rev}")
@_guard
async def revision(request: Request, project: str, rev: int):
    return _st(request).revision(project, rev)


@router.post(P + "/projects/{project}/rollback")
@_guard
async def rollback(request: Request, project: str):
    _mutating(request)
    b = await _body(request)
    try:
        rev = int(b.get("rev"))
    except (TypeError, ValueError):
        raise StoreError("rollback needs {\"rev\": <number>}") from None
    st = _st(request)
    out = st.rollback(project, rev, str(b.get("note") or ""), _actor(request),
                      reset_draft=bool(b.get("reset_draft", True)),
                      guard=_own_guard(f"rolling back to revision {rev}"))
    if check_project(project) == ROUTER_DOC:
        out["router_notes"] = await _apply_router_doc(request, st.deployed(project)["doc"])
    else:
        notes = await _apply_router_doc(request)
        if notes:
            out["router_notes"] = notes
    return out


@router.get(P + "/projects/{project}/diff")
@_guard
async def diff(request: Request, project: str, to: str = "draft"):
    frm = request.query_params.get("from", "deployed")
    return _st(request).diff(project, frm, to)


@router.get(P + "/projects/{project}/audit")
@_guard
async def audit(request: Request, project: str, limit: int = 100):
    return {"audit": _st(request).audit(project, limit)}


@router.get(P + "/projects/{project}/applied")
@_guard
async def applied(request: Request, project: str, limit: int = 50):
    return {"applied": _st(request).applied(project, limit)}


def _rules_for(request: Request, b: dict) -> tuple[str, dict]:
    role = str(b.get("role") or "")
    if role not in RR.RULE_ROLES:
        raise StoreError(f"role must be one of {', '.join(RR.RULE_ROLES)}", "unknown_role")
    rules = b.get("rules")
    if rules is None and b.get("project"):
        held = client_auth.held_to()
        if held and check_project(b["project"]) not in (*held, ROUTER_DOC):
            raise StoreError("unknown project", "not_found", 404)
        doc = _st(request).draft(str(b["project"]))["doc"]
        rules = (doc.get("role_rules") or {}).get(role)
    errs, _ = RR.validate({role: rules or {}})
    if errs:
        raise StoreError("the role rules do not validate", "invalid", 422,
                         validation={"ok": False, "errors": errs, "warnings": []})
    return role, RR.normalize(role, rules)


@router.post(P + "/role-rules/preview")
@_guard
async def role_rules_preview(request: Request):
    _mutating(request)
    b = await _body(request)
    role, rules = _rules_for(request, b)
    ws = str(b.get("workspace") or "")
    return {"role": role, "rules": rules,
            "session_permission": RR.session_rules(role, rules, ws),
            "agent": rules.get("agent") or "",
            "agent_permission": RR.agent_block(role, rules, ws),
            "hard_denies_applied": [dict(h) for h in RR.HARD_DENIES]}


@router.post(P + "/role-rules/test-path")
@_guard
async def role_rules_test(request: Request):
    _mutating(request)
    b = await _body(request)
    role, rules = _rules_for(request, b)
    op = str(b.get("op") or "edit")
    value = b.get("command") if op == "bash" else b.get("path")
    if not isinstance(value, str) or not value.strip():
        raise StoreError("give path (read/edit/write) or command (bash)")
    return RR.test(role, rules, op, value, str(b.get("workspace") or ""))


# --------------------------------------------------------------------------- repo changes
# Self-driving part 3: the coordinator's prep queue (foundry_coordinator/prep_queue.py).
# Reads come from the coordinator heartbeat's `prep_queue` block; edits are typed
# control actions (prep_add / prep_remove / prep_reorder / prep_run_now) that the
# coordinator claims and applies on its next tick (control_center.py PREP_ACTIONS).

PREP_VERBS = {"add": "prep_add", "remove": "prep_remove", "reorder": "prep_reorder",
              "run_now": "prep_run_now"}


def _control(request: Request):
    return request.app.state.services.control


def _control_err(e) -> JSONResponse:
    return JSONResponse({"error": str(e), "code": getattr(e, "code", "invalid"),
                         **(getattr(e, "extra", None) or {})},
                        status_code=getattr(e, "status", 400))


@router.get(P + "/prep")
@_guard
async def prep_list(request: Request, project: str = ""):
    return _control(request).prep_view(client_auth.held_to(), project.strip())


@router.post(P + "/prep/actions")
@_guard
async def prep_action(request: Request):
    from .control_center import ControlError
    _mutating(request)
    b = await _body(request)
    verb = str(b.get("action") or "")
    if verb not in PREP_VERBS:
        raise StoreError(f"action must be one of {', '.join(PREP_VERBS)}", "invalid")
    body = {k: v for k, v in b.items() if k not in ("action", "kind")}
    body.update(kind=PREP_VERBS[verb], project_id=str(b.get("project") or ""),
                idempotency_key=str(b.get("idempotency_key") or ""))
    held = client_auth.held_to()
    try:            # with its scopes, a key limited to projects queues what such an operator may
        return _control(request).create_action(_actor(request), held, body,
                                               scopes=["admin"] if held else None)
    except ControlError as e:
        return _control_err(e)


@router.get(P + "/prep/actions/{action_id}")
@_guard
async def prep_action_status(request: Request, action_id: str):
    a = _control(request).action_view(action_id, with_log=False)
    held = client_auth.held_to()
    if not a or not str(a.get("kind") or "").startswith("prep_") or (
            held and a.get("project_id") not in held):
        raise StoreError("no such repo-change action", "not_found", 404)
    return a


# --------------------------------------------------------------------------- coordinator

def _coord_project(project: str, svc=None) -> str:
    p = check_project(project)
    c = client_auth.current()
    if not {"orchestration", "admin"} & set(c.get("scopes") or []):
        raise StoreError("needs the orchestration scope", "forbidden", 403)
    from .project_limits import allowed as _allowed
    if not _allowed(svc, p, c):         # its own list, and its owner's (v0.181.322)
        raise StoreError(f"this key may not read project {p!r}", "forbidden", 403)
    return p


@router.get("/v1/foundry/control/config")
@_guard
async def coordinator_config(request: Request, project: str = ""):
    p = _coord_project(project, request.app.state.services)
    dep = _st(request).deployed(p)
    if not dep:
        raise StoreError(f"nothing deployed for {p!r}", "no_revision", 404)
    etag = f'"{dep["hash"]}"'
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304, headers={"ETag": etag})
    body = {"project": p, "rev": dep["rev"], "hash": dep["hash"], "ts": dep["ts"],
            "actor": dep["actor"], "format": dep["doc"].get("format"), "doc": dep["doc"]}
    return JSONResponse(body, headers={"ETag": etag})


@router.post("/v1/foundry/control/config/applied")
@_guard
async def coordinator_applied(request: Request):
    b = await _body(request)
    p = _coord_project(str(b.get("project") or ""), request.app.state.services)
    return _st(request).record_applied(
        p, str(b.get("source_id") or client_auth.current().get("client_id") or ""),
        b.get("rev"), str(b.get("hash") or ""), str(b.get("status") or ""),
        str(b.get("detail") or ""), b.get("restart_needed") if isinstance(
            b.get("restart_needed"), list) else None)
