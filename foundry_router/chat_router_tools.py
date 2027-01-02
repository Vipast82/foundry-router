"""Operator chat tools for personas, backends and the whole router (v0.140.0).

Registered into the chat engine's catalog by ChatEngine._build_catalog. Every
write goes through a confirm card (classes persona / backend / router_config /
admin, each switchable to auto except irreversible admin calls), takes a state
snapshot first (configops.snapshot; config.yaml changes are also versioned in
Config history) and is audited in chat_audit_log by the engine.

Personas      set_persona_routes, set_persona_fields, grant_mcp_tools, create_persona,
              grant_persona_to_client, set_client_tool_policy, run_persona_evals —
              validated by
              persona_rules (the Personas tab's rules) and route_resolve
              ("local" / "Claude" / "ChatGPT" -> concrete models); every persona
              write reminds the operator to run that persona's evals.
Backends      set_backend_enabled — the same write as the Pool / Routing switch,
              with the personas it would leave without a usable route.
Whole router  list_admin_endpoints, admin_get (any GET /admin/api/...),
              get_router_config / set_router_config (config.yaml through
              configops.apply_raw: validated, versioned, applied live where it
              can be), admin_call (any other admin write, with a deny list for
              secrets), research_status / research_models, performance_report,
              get_chat_backend / set_chat_backend (the chat's own model chain).
Full admin    (v0.181.360) an admin turns it on for one chat, for a limited time
              (ChatEngine.set_full_admin). admin_call then also reaches what WRITE_DENY
              refuses (FULL_ADMIN_KEEP excepted), as that admin, always on a card. Secrets
              are {{secret:label}} fields the admin types on the card; the model, the stored
              chat and the logs never hold them, nor the answers of these calls.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import configops, persona_rules, route_resolve, router_ops
from .chat_engine import (FILL_RE, PERSONA_CHAIN, ChatError, Ctx, _compact, _uj, fill_in,
                          fills_in)

ADMIN_PREFIX = "/admin/api/"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")

# GETs that return files, archives or secret-bearing bundles
GET_DENY = [
    (re.compile(r"^/admin/api/export"), "the export bundle can carry secrets"),
    (re.compile(r"^/admin/api/diagnostics"), "a zip download"),
    (re.compile(r"^/admin/api/data/export"), "a file download"),
    (re.compile(r"^/admin/api/media/artifacts/"), "an image download"),
    (re.compile(r"^/admin/api/training/(capture/download|datasets/[^/]+/[^/]+)"), "a file download"),
    (re.compile(r"^/admin/api/interventions/export"), "a file download"),
    (re.compile(r"^/admin/api/meridian/(auth|signin)"), "Meridian sign-in details"),
    # v0.181.351 (C-8): a Windows slot's Studio password facts (its account, owner, when it
    # was set) need an admin's own sign-in or admin key, never the chat's in-process calls
    (re.compile(r"^/admin/api/machines/[^/]+/studio-password"), "a slot's Studio password and "
     "its facts are shown on Access -> Machines (the slot's Settings)"),
    # v0.181.432: answered for an admin only, which the tool checks and this call could not
    (re.compile(r"^/admin/api/history/ask"), "ask with the `history` tool"),
]
# v0.181.357 (R1): the release source (releases.py) is set by an admin only, never the chat
RELEASES_WHY = ("the release source decides what code every machine runs: an admin sets it "
                "on Fleet → Setup → Releases")
# writes that create, show or set secrets, or that a typed tool does better
WRITE_DENY = [
    (re.compile(r"^/admin/api/setup/clients/?$"), "creating a client key shows the key; make it "
     "in Access -> Clients & Keys"),
    (re.compile(r"^/admin/api/setup/owner-chat-keys"), "a key for the chat with the Owner is made, switched and "
     "deleted in Access -> Clients & Keys"),
    (re.compile(r"^/admin/api/setup/clients/[^/]+/rotate"), "rotating a key shows the new key; do "
     "it in Access -> Clients & Keys"),
    (re.compile(r"^/admin/api/meridian/(signin|auth_config)"), "a Claude account is signed in "
     "by the owner on the page (Backends -> Claude sign-in)"),
    (re.compile(r"^/admin/api/mcp_servers/token"), "MCP tokens are secrets; set them in MCP Servers"),
    (re.compile(r"^/admin/api/import"), "an import can write secrets; use the dashboard's Import"),
    (re.compile(r"^/admin/api/config/backends$"), "this writes API keys verbatim; use "
     "set_router_config (backend_pool.internal.backends.<name>.<field>)"),
    (re.compile(r"^/admin/api/branding/logo"), "a file upload"),
    (re.compile(r"^/admin/api/restart"), "restarting the router is done from the dashboard or the "
     "host (docker compose restart)"),
    (re.compile(r"^/admin/api/personas/?$"), "use set_persona_fields / set_persona_routes / "
     "create_persona (validated, snapshotted, eval reminder)"),
    (re.compile(r"^/admin/api/personas/clone"), "use create_persona with copy_from"),
    (re.compile(r"^/admin/api/backends/enabled"), "use set_backend_enabled (shows orphaned personas)"),
    (re.compile(r"^/admin/api/config/cutoffs"), "use set_cutoffs"),
    (re.compile(r"^/admin/api/eval/run"), "use run_persona_evals"),
    (re.compile(r"^/admin/api/models/research$"), "use research_models"),
    # v0.181.294 (security review S3): the chat runs admin calls with the admin
    # scope, so an operator-only session could widen its own key's scopes, run a
    # command, or read secrets through these. They stay in the dashboard.
    (re.compile(r"^/admin/api/setup/(clients|client_auth|rejected|wizard)"),
     "client keys, their scopes and client auth are set in Access -> Clients & Keys"),
    (re.compile(r"^/admin/api/code-checks"), "a code check runs a command on the router host; "
     "set it up in the dashboard"),
    (re.compile(r"^/admin/api/secrets"), "secrets are handled in Access -> Secrets"),
    # v0.181.348 (D61): a Windows slot's Studio password is shown to an admin in the dashboard
    (re.compile(r"^/admin/api/machines/[^/]+/studio-password"), "a slot's Studio password is "
     "shown on Access -> Machines (the slot's Settings) and to its owner on My account"),
    (re.compile(r"^/admin/api/backup"), "a backup holds every secret; make or restore it in "
     "Logs -> Data -> Backup"),
    (re.compile(r"^/admin/api/ollama/push"), "sending a model to a server outside this network is "
     "done in Dashboard -> Ollama"),
    (re.compile(r"^/admin/api/training/archive/rewrite"), "older archive files are cleaned again only by "
     "the button on Logs -> Training -> Archive"),
    (re.compile(r"^/admin/api/mcp_servers/?$"), "an MCP server's URL and headers can carry "
     "credentials; edit it in MCP Servers"),
    (re.compile(r"^/admin/api/gateway/(add|config_set)"), "adding gateway servers or writing "
     "their config is done in MCP Servers"),
    # v0.181.332: a git server's code enrols a server whose admin token the router keeps
    (re.compile(r"^/admin/api/git-servers"), "git servers are added, given codes and removed "
     "on Access -> Git servers"),
    # v0.181.333: where mirrors may send a game's code, and when their alert is raised
    (re.compile(r"^/admin/api/config/git_servers"), "git server and mirror settings are set on "
     "Access -> Git servers"),
    # v0.181.335 (review): the chat reaches the router from loopback, which the allow-list
    # always lets in, so it could remove an admin's kept address or narrow the allow-list
    # past the own-address checks. Users, sign-in and the allow-list stay on Access -> Users
    (re.compile(r"^/admin/api/users"), "users, kept addresses and sessions are managed on "
     "Access -> Users"),
    (re.compile(r"^/admin/api/config/users_auth"), "signing in and the address allow-list are "
     "set on Access -> Users"),
    # v0.181.357 (R1): where every machine's code comes from, and its check; v0.181.359 (R3):
    # the release copy (POST /admin/api/releases/copy) is refused by the second line too
    (re.compile(r"^/admin/api/config/releases"), RELEASES_WHY),
    (re.compile(r"^/admin/api/releases"), RELEASES_WHY),
    # a whole config version brings back old keys' scopes, sign-in and allow-list settings
    (re.compile(r"^/admin/api/config/versions/[^/]+/restore"), "restoring a whole config is "
     "done on the dashboard (Config history)"),
    # v0.181.360: what hands out or stores a credential, says who owns what, or decides where a
    # stored key is sent. An operator-only session could mint a machine's enrollment code (its
    # key reads secrets) or take over a key through these
    (re.compile(r"^/admin/api/machines"), "machines, their codes and slots are managed on "
     "Access -> Machines"),
    (re.compile(r"^/admin/api/owners"), "who owns a key, machine or project is set on "
     "Access -> Users"),
    (re.compile(r"^/admin/api/provider-keys"), "provider keys are secrets; set them in the "
     "dashboard"),
    (re.compile(r"^/admin/api/agents/?$"), "an agent's address and keys are set in the dashboard"),
    (re.compile(r"^/admin/api/a2a"), "A2A agents' addresses and tokens are set in the dashboard"),
    (re.compile(r"^/admin/api/mcp-aggregator"), "Foundry-MCP's token and address are set in "
     "MCP Servers"),
    (re.compile(r"^/admin/api/media/webhook"), "the webhook secret is set on the Media page"),
    # v0.181.407: also connecting ntfy (it stores tokens), and what a person says: "it reached
    # me", "I have read it" (that ends the reminders)
    (re.compile(r"^/admin/api/alerts/(settings|ntfy|arrived|read)"), "where alerts go is set, a "
     "test confirmed and an alert marked as read on the Alerts page"),
    (re.compile(r"^/admin/api/usage-guard"), "what guards the subscriptions is set, and "
     "Claude let go on after a stop, on the Alerts page by an admin's own sign-in"),
    (re.compile(r"^/admin/api/(update|config/updates)(/|$)"), "the router is updated by its owner, on "
     "Overview -> Update"),
    (re.compile(r"^/admin/api/gateway/inspect_config"), "the inspect service's address and "
     "token are set in MCP Servers"),
    (re.compile(r"^/admin/api/setup/retired-names"), "a deleted key's name is freed in "
     "Access -> Clients & Keys"),
    # v0.181.371: a game's settings and its queue have their own tools and pages
    (re.compile(r"^/admin/api/automation/"), "a game's settings and queue are changed with the "
     "typed tools (or on Automation)"),
    (re.compile(r"^/admin/api/config/server"), "which pages may call this router is set in the "
     "dashboard"),
    (re.compile(r"^/admin/api/config/agent_leases"), "who may use which agents is set on "
     "Access -> Agent assignments"),
    (re.compile(r"^/admin/api/config/user_access"), "what a user may use is given on Access -> Users; "
     "the chat can take it away: {user, connection, count: 0}"),
    # v0.181.402: a layout is a picture of the page, made where it is seen
    (re.compile(r"^/admin/api/dash/"), "layouts, the first page and the router's style are set "
     "on the Dashboard page (Customize)"),
    # v0.181.421: it says which sessions the exports and the past work may use, in any project
    (re.compile(r"^/admin/api/training/grades"), "finished sprints are graded by an admin on "
     "Logs -> Training (Finished work)"),
]
# v0.181.371: every other admin write the chat may make, one per line. A write route that is on
# neither list is refused, also with Full admin: a new route starts closed. Adding one here is a
# decision (does it hand out or store a credential, decide who may do what, or run something?)
WRITE_ALLOW = """
/admin/api/agent-assignments/leases/{lease_id}/release
/admin/api/agent-runs/clear
/admin/api/agents/delete
/admin/api/agents/probe
/admin/api/alerts/digest
/admin/api/alerts/test
/admin/api/backends/test
/admin/api/backends/{name}/reset-breaker
/admin/api/bench/agent
/admin/api/bench/codereason
/admin/api/bench/codewrite
/admin/api/bench/delete
/admin/api/bench/grounded
/admin/api/bench/guard
/admin/api/bench/heldrule
/admin/api/bench/needle
/admin/api/bench/profile/delete
/admin/api/bench/profile/fold
/admin/api/bench/profile/queue/clear
/admin/api/bench/profile/resume
/admin/api/bench/profile/retry
/admin/api/bench/profile/run
/admin/api/bench/profile/stop
/admin/api/bench/profile/update-all
/admin/api/bench/protocol
/admin/api/bench/run
/admin/api/bench/steps
/admin/api/bench/structured
/admin/api/bench/suite
/admin/api/bench/summaries
/admin/api/bench/tally
/admin/api/bench/toolflow
/admin/api/bench/toolpick
/admin/api/bench/useful
/admin/api/budgets/pause
/admin/api/config/audio
/admin/api/config/backend-timeout
/admin/api/config/bench
/admin/api/config/brain
/admin/api/config/budgets
/admin/api/config/data_retention
/admin/api/config/evals
/admin/api/config/guardrails
/admin/api/config/health
/admin/api/config/history
/admin/api/config/lessons
/admin/api/config/logging
/admin/api/config/machine_specs
/admin/api/config/media
/admin/api/config/meridian
/admin/api/config/perf
/admin/api/config/persona_profiles
/admin/api/config/pool
/admin/api/config/pool_mode
/admin/api/config/recall
/admin/api/config/registry
/admin/api/config/research
/admin/api/config/semantic_cache
/admin/api/config/storage
/admin/api/config/subscription_usage
/admin/api/config/tool_sync
/admin/api/config/turn_assist
/admin/api/data/clear
/admin/api/data/prune
/admin/api/devlog/clear
/admin/api/eval/campaign
/admin/api/eval/judge-check
/admin/api/eval/pairwise
/admin/api/eval/pairwise-runs
/admin/api/eval/prompts
/admin/api/eval/prompts/delete
/admin/api/events/clear
/admin/api/feedback
/admin/api/gateway/find
/admin/api/gateway/inspect
/admin/api/gateway/remove
/admin/api/health/probe
/admin/api/host/control
/admin/api/lessons/decide
/admin/api/lessons/draft
/admin/api/lessons/mine
/admin/api/mcp-metrics/clear
/admin/api/mcp_servers/delete
/admin/api/mcp_servers/test
/admin/api/mcp_servers/toggle
/admin/api/media/jobs/{job_id}/cancel
/admin/api/models/named_benchmark/add
/admin/api/models/named_benchmark/delete
/admin/api/models/refresh
/admin/api/models/reset_benchmarks
/admin/api/models/seed
/admin/api/models/toggle
/admin/api/models/update
/admin/api/ollama/copy
/admin/api/ollama/create
/admin/api/ollama/delete
/admin/api/ollama/pull
/admin/api/ollama/rename
/admin/api/ollama/show
/admin/api/openrouter/backend
/admin/api/openrouter/pick
/admin/api/openrouter/refresh
/admin/api/perf/clear
/admin/api/perf/run-label
/admin/api/personas/delete
/admin/api/personas/setup
/admin/api/personas/validate
/admin/api/pricing
/admin/api/pricing/delete
/admin/api/pricing/settings
/admin/api/pricing/update
/admin/api/profiles/{profile_id}/apply
/admin/api/recall/build
/admin/api/recall/clear
/admin/api/recall/search
/admin/api/research/test
/admin/api/semcache/clear
/admin/api/semcache/test
/admin/api/setup/limits
/admin/api/setup/queue
/admin/api/snapshots
/admin/api/snapshots/{sid}/restore
/admin/api/storage/shrink
/admin/api/tools/sync
/admin/api/tools/toggle
/admin/api/training/archive
/admin/api/training/archive/init
/admin/api/training/capture
/admin/api/training/capture/compact
/admin/api/training/capture/sweep
/admin/api/training/events
/admin/api/training/prep
/admin/api/usage/clear
"""
_ALLOWED = [re.compile("^" + re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(p)) + "/?$")
            for p in WRITE_ALLOW.split()]
# v0.181.360, Full admin: what WRITE_DENY refuses, a Full admin chat may call (always a card,
# as the admin themself) - except these: a file goes up or comes down, or a typed tool does it
FULL_ADMIN_KEEP = re.compile(
    r"^/admin/api/(import|branding/logo|setup/owner-chat-keys|backup|personas/?$|personas/clone|backends/enabled|"
    r"config/cutoffs|eval/run|models/research$|automation/|usage-guard|update/|config/updates|"
    r"training/archive/rewrite)")
# config.yaml sections set_router_config never writes, and the route that does (its page's own
# checks: the address you are on, the last admin, the release repository's typed confirm)
ADMIN_SECTIONS = {
    "clients": ("Access -> Clients & Keys", "PATCH /admin/api/setup/clients/<name>"),
    "client_auth": ("Access -> Clients & Keys", "POST /admin/api/setup/client_auth"),
    "users_auth": ("Access -> Users", "POST /admin/api/config/users_auth"),
    "git_servers": ("Access -> Git servers", "POST /admin/api/config/git_servers"),
    "secrets": ("Access -> Secrets", "POST /admin/api/secrets/settings"),
    "machines": ("Access -> Machines", "POST /admin/api/machines/settings"),
    "code_checks": ("the dashboard", "POST /admin/api/code-checks"),
    "releases": ("Fleet -> Setup -> Releases", "POST /admin/api/config/releases"),
    "server": ("the dashboard", "POST /admin/api/config/server"),
    "updates": ("Overview -> Update", "PUT /admin/api/config/updates"),
    "agent_leases": ("Access -> Agent assignments", "POST /admin/api/config/agent_leases"),
}
# keys whose value is a secret wherever it stands (configops.is_secret_key, and these)
_SECRET_BODY_KEY = re.compile(r"(passphrase|authorization|cookie|-(key|token|secret))$", re.I)
# a field that says where something is sent; beside a stored key it decides who gets the key
_ADDRESS_KEY = re.compile(r"(url|uri|endpoint|hosts?|server|address|path|share|dest)$", re.I)
# ordinary admin routes that save or use an address a stored key goes to
_KEYED_ROUTES = re.compile(r"^/admin/api/(config/(brain|pool|pool_mode|semantic_cache|meridian)|"
                           r"semcache/test|training/capture)/?$")
# v0.181.371: fields of other ordinary routes that decide where something goes: the address the
# signed media links are built on, the internal hosts the router fetches from, where captured
# prompts are copied, and which MCP tool the research runs with a text the chat may set
_ADMIN_FIELDS = {
    "config/media": ("model_viewer_url", "attachments_upload_url", "public_base_url",
                     "tool_fetch_hosts", "attachments_fetch_hosts"),
    "config/audio": ("fetch_hosts",),
    "training/capture": ("archive_dir",),
    "config/research": ("search", "fetch"),
}
# a model name whose first part is a host ("host/name"): Ollama then loads it from that host,
# or sends it there
_MODEL_HOST = re.compile(r"^\s*(?:https?://|[^/\s]*[.:][^/\s]*/)", re.I)
_MODEL_FROM = re.compile(r"^\s*FROM\s+(\S+)", re.I | re.M)
# settings with no key beside them that an ordinary chat still may not write: the stored
# Meridian key goes to base + quota_path; the 3D page runs that script on the router's own
# address; chat attachments and all model traffic go to the other two addresses; how long Full
# admin lasts is an admin's. a2a and mcp_aggregator offer personas and tools to the network:
# their routes need Full admin too. owner_tools (v0.181.382) opens the chat's tools to an agent:
# an admin's, on the page's own Owner drawer. owner_watch says which models may wake by
# themselves and what they may use: an admin's too, on the Status tab
_ADMIN_SETTINGS = ("meridian.quota_path", "media.model_viewer_url", "media.attachments_upload_url",
                   "media.public_base_url", "media.tool_fetch_hosts",
                   "media.attachments_fetch_hosts", "audio.fetch_hosts",
                   "training_capture.archive_dir",
                   "registry.research.search", "registry.research.fetch",
                   "backend_pool.olla.url", "a2a", "mcp_aggregator",
                   "operator_chat.full_admin_minutes", "operator_chat.projects_by_talk",
                   "owner_tools", "owner_watch",
                   # who gets the alerts, and the link that stands in each of them
                   "alerts.ways", "alerts.page_url",
                   # where the router's backups go, and how many stay
                   "backups")
# routes that keep text in the database, where ${name} is never a reference (a prompt, a template)
_TEXT_ROUTES = re.compile(r"^/admin/api/(ollama/|eval/prompts|eval/pairwise|lessons/|bench/|"
                          r"feedback|recall/|pricing/?$)")
_ENV_IN = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*")
_URL_LOGIN = re.compile(r"(://[^/@\s:\"]*:)[^/@\s\"]+@")
_ENV_REF = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
# can't be undone: always a card (even with the class on auto), drawn in red
IRREVERSIBLE = re.compile(
    r"^/admin/api/(data/(clear|prune)|events/clear|usage/clear|perf/clear|mcp-metrics/clear|"
    r"agent-runs/clear|devlog/clear|semcache/clear|personas/delete|ollama/delete|"
    r"mcp_servers/delete|agents/delete|eval/prompts/delete|pricing/delete|"
    r"models/named_benchmark/delete|models/reset_benchmarks|gateway/remove|"
    r"snapshots/[^/]+/restore|recall/clear|bench/delete|bench/profile/delete)")

TEMPLATES = {
    "strict-chat": {"execution_mode": "direct", "routing": "strict", "fallback_policy": "refuse",
                    "capabilities": ["text", "tools"], "kind": "chat",
                    "benchmark_category": "general_chat", "local_bias_strength": "prefer_paid",
                    "mcp_tools_in_direct": 1},
    "flexible-chat": {"execution_mode": None, "routing": None, "fallback_policy": None,
                      "capabilities": ["text", "tools"], "kind": "chat",
                      "benchmark_category": "general_chat", "local_bias_strength": "moderate"},
}
# set_persona_fields edits these; routes and the name have their own tools
FIELD_KEYS = ("context_window", "max_output_tokens", "reasoning_effort", "force_reasoning_effort",
              "local_bias_strength", "routing", "backend", "description", "preferred_mcp_tools",
              "mcp_tools_in_direct", "mcp_with_client_tools", "mcp_tool_mode",
              "max_tool_steps", "media_attachments", "media_job_tool", "queue_class",
              "divert_when_busy", "pin_conversation",
              "fallback_policy", "execution_mode", "capabilities",
              "enabled", "benchmark_category", "expose_tool_trail", "quiet_narration",
              "output_style", "sampling_options", "escalate_when_local_busy", "outcome_judge")


def eval_reminder(name: str) -> str:
    return (f"Run {name}'s evals now (convention: evals after every persona change): say "
            f"'run its evals' here (run_persona_evals), or Dashboard -> Evals -> Run, or "
            f"POST /admin/api/eval/run {{\"persona\": \"{name}\", \"wait\": true}}.")


def _persona(svc, name: str) -> dict:
    p = svc.personas.get(name or "")
    if not p:
        raise ChatError(f"no persona {name!r} (list_personas shows them)", "not_found", 404)
    return p


def _route_text(r: dict) -> str:
    fam = route_resolve.FAMILY_LABEL.get(r.get("family"), r.get("family") or "?")
    return (f"{r['model']}@{r.get('backend') or '?'} ({fam})"
            + ("" if r.get("enabled", True) else " (off)"))


def _snapshot(ctx: Ctx, what: str) -> int:
    return configops.snapshot(ctx.svc, f"operator chat: {what} (before change by {ctx.actor})")


def _scrub(svc, obj: Any) -> Any:
    """Drop secret values from anything an admin endpoint returned."""
    secrets = configops.secret_values(svc)
    text = json.dumps(obj, default=str)
    clean = configops.scrub(text, secrets)
    return json.loads(clean) if clean != text else obj


async def admin_request(eng, method: str, path: str, query: Optional[dict] = None,
                        body: Any = None, admin: Optional[dict] = None) -> tuple[int, Any]:
    """One in-process call to the router's own admin API under the chat's internal admin
    identity. With `admin` (Full admin) it is that admin's own call: their name, their address
    and the host they reach the router by, so the routes' own checks (strict admin, never lock
    out the address you are on) hold as on the page. Its answer is not scrubbed: it goes to the
    admin, never to the model."""
    if eng.app is None:
        raise ChatError("the chat engine has no app to call the admin API through", "no_app", 503)
    import httpx
    from .client_auth import INTERNAL_ACTOR_HEADER, INTERNAL_ADMIN_HEADER, INTERNAL_ADMIN_TOKEN
    headers = {INTERNAL_ADMIN_HEADER: INTERNAL_ADMIN_TOKEN}
    transport = httpx.ASGITransport(app=eng.app)
    base = "http://foundry.internal"
    if admin is not None:
        headers[INTERNAL_ACTOR_HEADER] = admin["client_id"]
        from .proxy_trust import ASKED

        async def app(scope, receive, send):       # it came through a reverse proxy, or it did not
            await eng.app({**scope, ASKED: admin["asked"]} if admin.get("asked") else scope,
                          receive, send)
        transport = httpx.ASGITransport(app=app, client=tuple(admin["peer"]))
        base = admin["base"]
    async with httpx.AsyncClient(transport=transport, base_url=base, headers=headers,
                                 timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        r = await client.request(method, path, params={k: v for k, v in (query or {}).items()
                                                       if v is not None},
                                 json=body if method != "GET" else None)
    try:
        data = r.json()
    except ValueError:
        data = r.text[:6000]
    return r.status_code, data if admin is not None else _scrub(eng.svc, data)


def _is_secret_field(key: str, path: str = "") -> bool:
    if path.startswith("/admin/api/secrets/passphrase") and key in ("old", "new"):
        return True
    if path.startswith(("/admin/api/secrets", "/admin/api/provider-keys")) and key == "value":
        return True
    if path.startswith("/admin/api/meridian") and key == "code":
        return True
    # a mirror names a stored secret here, it does not carry one
    return key != "token_secret" and bool(configops.is_secret_key(key)
                                          or _SECRET_BODY_KEY.search(key))


def _leaves(obj: Any, key: str = "", above: tuple = ()):
    """(key, value, the keys above it) of every value in a body."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaves(v, str(k), above + ((key,) if key else ()))
    elif isinstance(obj, list):
        for v in obj:
            yield from _leaves(v, key, above)
    else:
        yield key, obj, above


def _body_reason(path: str, body: Any) -> str:
    """Why an admin route the ordinary chat may call needs Full admin with this body ("" = it
    does not): it would save a secret, put a secret of the router host (${VAR}) somewhere, or
    change an address a stored key is sent to."""
    for key, v, above in _leaves(body):
        if not isinstance(v, str) or not v.strip():
            continue
        if _ENV_IN.search(v) and not _TEXT_ROUTES.match(path):
            return "a ${VAR} puts a secret of the router host into a setting"
        if key != "key" and (_is_secret_field(key) or "headers" in above):
            return f"{key} is a secret"
        if _KEYED_ROUTES.match(path) and _ADDRESS_KEY.search(key):
            return f"{key} is an address a stored key or page trusts"
        for part, fields in _ADMIN_FIELDS.items():
            if path.startswith("/admin/api/" + part):
                hit = next((f for f in fields if f == key or f in above), "")
                if hit:
                    return f"{hit} decides where the router sends or fetches something"
        if path.startswith("/admin/api/ollama/") and key != "backend":
            names = [v] + (_MODEL_FROM.findall(v) if key == "modelfile" else [])
            if key not in ("system", "template") and any(_MODEL_HOST.match(n) for n in names):
                return "the model name holds the address of another server"
    return ""


def needs_full_admin(path: Any, method: str, body: Any = None) -> bool:
    """A write the ordinary chat refuses and a Full admin chat may make."""
    return (method != "GET" and isinstance(path, str) and not FULL_ADMIN_KEEP.search(path)
            and not _takes_away(path, method, body)
            and (any(rx.search(path) for rx, _ in WRITE_DENY) or bool(_body_reason(path, body))))


_BROKEN_FILL = re.compile(r"\{\{\s*(secret|typed)\b", re.I)


def _literal_secret(obj: Any, path: str, config: bool = False) -> str:
    """Why a Full admin body is refused ("" = fine): a secret, or a typed confirmation, that
    the model wrote itself instead of leaving it for the admin to type on the card; or a
    {{secret:..}} field where the router would not treat the value as a secret."""
    for key, v, above in _leaves(obj):
        if not isinstance(v, str) or not v.strip() or v == "-":       # "-" clears an agent's key
            continue
        if _BROKEN_FILL.search(FILL_RE.sub("", v)):
            return (f"{key}: write it exactly as {{{{secret:label}}}} or {{{{typed:label}}}}; a label "
                    "is up to 60 characters without braces")
        secret = _is_secret_field(key, path)
        if not FILL_RE.search(v):
            if secret and v.endswith("***") or configops.REDACTED in v or ":***@" in v:
                return f"{key} is a masked value: leave the field out, what is stored then stays"
            if secret and not _ENV_REF.match(v):
                return (f"{key} is a secret: write {{{{secret:label}}}} there and the admin types "
                        "it on the card")
            if _ENV_IN.search(v) and not (secret or "headers" in above) \
                    and not _TEXT_ROUTES.match(path):
                return (f"{key} is not kept as a secret, so what ${{VAR}} stands for would show in "
                        "reads: write the value itself")
            if key.lower().startswith("confirm") and not config:
                return f"{key}: write {{{{typed:label}}}} there; the admin types it on the card"
        elif any(k == "secret" for k, _ in FILL_RE.findall(v)) and not (
                secret or "headers" in above or path.startswith("/admin/api/gateway/config_set")):
            return (f"{key} is not kept as a secret, so it would show in reads: write the value "
                    "itself, or {{typed:label}}")
    return ""


# ---- what a route that saves a whole section would drop: kept, unless the body says otherwise

def _merge_named(stored: Any, given: list) -> list:
    """Items by name: named ones are changed or added, {"name": x, "remove": true} goes, the
    rest stay."""
    out = [copy.deepcopy(x) for x in stored or [] if isinstance(x, dict)]
    for g in given:
        if not isinstance(g, dict) or not str(g.get("name") or "").strip():
            raise ChatError("every item needs a name")
        names = [str(x.get("name")) for x in out]
        low = [n.lower() for n in names]            # the routes look stored keys up without case
        i = names.index(str(g["name"])) if str(g["name"]) in names else (
            low.index(str(g["name"]).lower()) if str(g["name"]).lower() in low else None)
        if g.get("remove") is True:
            if i is None:
                raise ChatError(f"there is no {g['name']!r} to remove")
            out.pop(i)
        elif i is None:
            out.append(dict(g))
        else:
            out[i] = {**out[i], **g}
    return out


def whole_body(svc, method: str, path: str, body: Any) -> tuple[Any, Any]:
    """(the body to send, what is stored now or None) for a route that replaces everything it
    saves: what the body leaves out keeps its stored value."""
    raw = svc.config_store.raw
    path = path.rstrip("/")
    if method != "POST":
        return body, None
    if path == "/admin/api/config/backends":
        if not isinstance(body, list):
            raise ChatError("the body is a list: [{\"name\": ..., the fields to change}]; "
                            "backends it does not name stay, {\"name\": x, \"remove\": true} "
                            "removes one")
        now = ((raw.get("backend_pool") or {}).get("internal") or {}).get("backends") or []
        return _merge_named(now, body), now
    if not isinstance(body, dict):
        return body, None
    if path == "/admin/api/code-checks" and "test" not in body:
        now = raw.get("code_checks") or {}
        return {**copy.deepcopy(now), **body}, now
    if path == "/admin/api/a2a" and "test" not in body:
        now = raw.get("a2a") or {}
        new = {**copy.deepcopy(now), **body}
        if isinstance(body.get("agents"), list):
            new["agents"] = _merge_named(now.get("agents"), body["agents"])
            for x in new["agents"]:         # left out, the route would give it the token a
                x.setdefault("token", "")   # removed agent of that name had
        return new, now
    for p, section in (("/admin/api/mcp_servers", "mcp_servers"), ("/admin/api/agents", "agents")):
        if path == p:
            now = next((x for x in raw.get(section) or [] if isinstance(x, dict)
                        and x.get("name") == body.get("name")), None)
            if now is None:
                return body, {}
            new = {**copy.deepcopy(now), **body}
            if isinstance(body.get("headers"), dict):     # a header set to null goes
                new["headers"] = {k: v for k, v in {**(now.get("headers") or {}),
                                                    **body["headers"]}.items() if v is not None}
            return new, now
    return body, None


def _rows(before: Any, after: Any, path: str = "") -> list:
    """[{path, before, after}] of what differs, secrets masked by name."""
    if isinstance(before, list) and isinstance(after, list) and all(
            isinstance(x, dict) and x.get("name") for x in before + after):
        before, after = ({str(x["name"]): x for x in v} for v in (before, after))
    if isinstance(before, dict) and isinstance(after, dict):
        out = []
        for k in dict.fromkeys(list(before) + list(after)):
            if before.get(k) != after.get(k):
                out += _rows(before.get(k), after.get(k), f"{path}.{k}" if path else str(k))
        return out
    return [{"path": path, "before": _shown(path, before), "after": _shown(path, after)}]


def _key_goes_along(svc, before: Any, after: Any, path: str = "") -> list:
    """Card rows for an address that changes while the key stored beside it stays: the key is
    then sent to the new address."""
    before, after = _by_name(before), _by_name(after)
    if not (isinstance(before, dict) and isinstance(after, dict)):
        return []
    out = []
    if any(before.get(k) != after.get(k) for k in {*before, *after} if _ADDRESS_KEY.search(k)):
        kept = [k for k, v in before.items() if v and v == after.get(k)
                and (_is_secret_field(k) or k == "headers")]
        if path.startswith("mcp_servers.") and before.get("name") \
                and svc.mcp.secret_meta(str(before["name"])).get("has_token"):
            kept.append("token")
        out = [{"path": f"{path}.{k}".lstrip("."), "before": "(set)",
                "after": "(kept: it is sent to the new address)"} for k in kept]
    for k, v in before.items():
        if k != "headers" and isinstance(v, (dict, list)):
            out += _key_goes_along(svc, v, after.get(k), f"{path}.{k}" if path else str(k))
    return out


def _by_name(v: Any) -> Any:
    if isinstance(v, list):
        return {str(x["name"]): x for x in v if isinstance(x, dict) and x.get("name")}
    return v


def _shown(path: str, v: Any) -> Any:
    """A value for a card: a secret by name (or any header) only says whether it is set."""
    parts = path.split(".")
    key = parts[-1]
    if isinstance(v, str) and not FILL_RE.search(v) and (
            _is_secret_field(key) or "headers" in parts[:-1]):
        return "(set)" if v else "(not set)"
    if "call_defaults" in parts and v not in (None, {}):        # values a tool call carries
        return "(set)" if not isinstance(v, (bool, int, float)) else v
    return _no_logins(configops.redact({key: v})[key])


def _no_logins(v: Any) -> Any:
    """user:password@ in an address, masked."""
    if isinstance(v, str):
        return _URL_LOGIN.sub(r"\1***@", v)
    if isinstance(v, dict):
        return {k: _no_logins(x) for k, x in v.items()}
    return [_no_logins(x) for x in v] if isinstance(v, list) else v


def _takes_away(path: str, method: str, body: Any) -> bool:
    """v0.181.426: the chat may take a connection away from a user (Access -> Users), never give one."""
    return (method == "POST" and path == "/admin/api/config/user_access" and isinstance(body, dict)
            and set(body) == {"user", "connection", "count"} and type(body["count"]) is int and body["count"] == 0)


def _admin_path_problem(path: str, method: str, full: bool = False, body: Any = None) -> str:
    if not isinstance(path, str) or not path.startswith(ADMIN_PREFIX):
        return f"only {ADMIN_PREFIX}... paths (list_admin_endpoints shows them)"
    if ".." in path or "?" in path or "#" in path:
        return "give the path without a query string (use query / body)"
    # v0.181.333: the deny lists read the path exactly as the router routes it, so nothing
    # that a URL library would rewrite (%-escapes, backslashes, "." segments, "//") gets by
    if "%" in path or "\\" in path or "//" in path or \
            any(seg in (".", "..") for seg in path.split("/")) or \
            any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return "give the path as it is, with no %-escapes, backslashes, . segments or //"
    if _takes_away(path, method, body):
        return ""
    for rx, why in (GET_DENY if method == "GET" else WRITE_DENY):
        if rx.search(path):
            lifts = needs_full_admin(path, method)
            if full and lifts:
                return ""
            return (f"{path} is not available from the chat: {why}"
                    + (" (or an admin turns on Full admin in this chat)" if lifts else ""))
    if method != "GET" and not any(rx.match(path) for rx in _ALLOWED):
        return (f"{path} is not on the list of admin calls the chat may make "
                "(list_admin_endpoints shows them); use the dashboard")
    return ""


# ---------------------------------------------------------------------------- config paths

def _walk(raw: Any, parts: list[str], create: bool = False):
    """(parent container, last key) for a dotted path; named list items
    (backends, clients, mcp_servers, agents) are addressed by name."""
    cur = raw
    for i, seg in enumerate(parts[:-1]):
        if isinstance(cur, list):
            nxt = next((x for x in cur if isinstance(x, dict) and x.get("name") == seg), None)
            if nxt is None and seg.isdigit() and int(seg) < len(cur):
                nxt = cur[int(seg)]
            if nxt is None:
                raise KeyError(f"no item named {seg!r} under {'.'.join(parts[:i]) or 'the root'}")
            cur = nxt
        elif isinstance(cur, dict):
            if seg not in cur or cur[seg] is None:
                if not create:
                    raise KeyError(f"{'.'.join(parts[:i + 1])} is not set")
                cur[seg] = {}
            cur = cur[seg]
        else:
            raise KeyError(f"{'.'.join(parts[:i + 1])} is not a section")
    return cur, parts[-1]


def _get_path(raw: dict, path: str) -> Any:
    try:
        parent, key = _walk(raw, path.split("."))
    except KeyError:
        return None
    if isinstance(parent, list):
        return next((x for x in parent if isinstance(x, dict) and x.get("name") == key), None)
    return parent.get(key) if isinstance(parent, dict) else None


def _models_in(ann: Any) -> list:
    import typing

    from pydantic import BaseModel
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        return [ann]
    return [m for a in typing.get_args(ann) for m in _models_in(a)]


def _own_secret(model) -> bool:
    return any(configops.is_secret_key(n) or n == "headers" for n in model.model_fields)


def _holds_secret(model) -> bool:
    return _own_secret(model) or any(_holds_secret(m) for f in model.model_fields.values()
                                     for m in _models_in(f.annotation))


def config_reason(path: str, value: Any) -> str:
    """Why only Full admin may set this config path ("" = the ordinary chat may). Read from the
    config's own schema, so a new section with a key in it is covered the day it is added:
    a secret; a ${VAR}; a section or list with keys in it replaced whole; and, beside a stored
    key, the address it is sent to."""
    import typing

    from .config import AppConfig
    parts = path.split(".")
    if "${" in json.dumps(value, default=str):
        return "a ${VAR} puts a secret of the router host into a setting"
    if any(_is_secret_field(p) or p == "headers" for p in parts):
        return "a secret"
    for k, v, above in _leaves(value):
        if isinstance(v, str) and v and (_is_secret_field(k) or "headers" in above):
            return "a secret"
    for a in _ADMIN_SETTINGS:
        if a == path or path.startswith(a + "."):
            return "a setting only an admin changes"
        if a.startswith(path + "."):
            return f"it holds {a}, which only an admin changes: set the other fields one by one"
    if parts[0] == "mcp_servers" and {"executes_code", "call_defaults"} & set(parts):
        return "how an MCP server may run code"
    model, item = AppConfig, False
    for i, p in enumerate(parts):
        if item:                                  # the name of an item in a list
            item = False
            if i == len(parts) - 1:
                return "a whole item with a key in it" if _holds_secret(model) else ""
            continue
        f = model.model_fields.get(p)
        inner = _models_in(f.annotation) if f is not None else []
        if i == len(parts) - 1:
            if any(_holds_secret(m) for m in inner):
                return "a whole section with keys in it (set its fields one by one)"
            if _own_secret(model) and _ADDRESS_KEY.search(p):
                return "an address the key stored beside it is sent to"
            return ""
        if not inner:
            return ""
        model = inner[0]
        item = typing.get_origin(f.annotation) in (list, dict) or any(
            typing.get_origin(a) in (list, dict) for a in typing.get_args(f.annotation))
    return ""


def plan_config(svc, changes: dict, full: bool = False) -> tuple[dict, list, list]:
    """(new raw config, [{path, before, after}], sections) — validated.
    Raises ChatError with the reason. `full`: a Full admin chat, which may also set secrets
    ({{secret:label}} values) and the addresses keys are sent to."""
    if not isinstance(changes, dict) or not changes:
        raise ChatError("give changes as {\"section.key\": value}")
    store = svc.config_store
    new = copy.deepcopy(store.raw)
    rows = []
    for path, value in changes.items():
        if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,160}", path):
            raise ChatError(f"{path!r} is not a config path (section.key, list items by name)")
        parts = path.split(".")
        if parts[0] == "config_version":
            raise ChatError("config_version is managed by Foundry")
        if parts[0] in ADMIN_SECTIONS:
            # v0.181.360: also clients, client_auth, code_checks, secrets and machines. An
            # operator-only session could give its own key the admin scope, turn admin
            # protection off or make the router run a command through this tool
            page, route = ADMIN_SECTIONS[parts[0]]
            if full:
                raise ChatError(f"{path}: use admin_call {route}, which makes that page's own "
                                "checks")
            raise ChatError((f"{path}: {RELEASES_WHY}, never through the chat"
                             if parts[0] == "releases" else
                             f"{path} is set on {page}, never through the chat")
                            + " (or an admin turns on Full admin in this chat)")
        why = config_reason(path, value)
        if why and not full:
            raise ChatError(f"{path}: {why}; it is set in the dashboard or config.yaml, never "
                            "through the chat (or an admin turns on Full admin in this chat)")
        leaf = {parts[-1]: value}
        literal = _literal_secret({"headers": leaf} if "headers" in parts[:-1] else leaf, "",
                                  config=True) if full else ""
        if literal:
            raise ChatError(f"{path}: {literal}")
        if "<redacted>" in json.dumps(value, default=str):
            raise ChatError(f"{path}: the value contains a redacted placeholder")
        try:
            parent, key = _walk(new, parts, create=True)
        except KeyError as e:
            raise ChatError(str(e).strip("'\"")) from None
        if isinstance(parent, list):
            raise ChatError(f"{path}: name a field of the item (e.g. {path}.enabled)")
        before = copy.deepcopy(parent.get(key)) if isinstance(parent, dict) else None
        parent[key] = value
        rows.append({"path": path, "before": _shown(path, before),
                     "after": _shown(path, value)})
    _valid_config(new)
    sections = configops.changed_sections(store.raw, new)
    return new, rows, sections


def _valid_config(new: dict) -> None:
    from pydantic import ValidationError

    from .config import AppConfig, _expand_env
    try:
        AppConfig.model_validate(_expand_env(copy.deepcopy(new)))
    except ValidationError as e:
        # never str(e): it quotes the value, here the secret a ${VAR} stands for
        msg = "; ".join(f"{'.'.join(map(str, x['loc']))}: {_FIXED_MSG.get(x['type'], x['msg'])}"
                        for x in e.errors(include_input=False, include_url=False,
                                          include_context=False)[:6])
        raise ChatError(f"the config would not validate: {msg[:500]}") from None
    except Exception as e:                                       # noqa: BLE001
        raise ChatError(f"the config would not validate ({type(e).__name__})") from None


# a validator's own words may quote the value
_FIXED_MSG = {"value_error": "is not a valid value", "assertion_error": "is not a valid value"}


def _only_shown(ctx: Ctx, title: str, answer: Any) -> ChatError:
    """An error that may quote what the admin typed: in full on the card, once; the model, the
    stored chat and the logs get this sentence."""
    ctx.reveals.append({"call": ctx.call_id, "title": f"{title}: failed", "answer": answer})
    return ChatError(f"{title} failed; the admin sees why on the card (it may quote what they "
                     "typed, so it is not shown to you)", "admin_error", 400)


def restart_forecast(sections: list) -> tuple[list, list]:
    live_now = {"backend_pool", "agent_brain", "guardrails", "meridian"} | configops._LIVE
    return ([s for s in sections if s in live_now], [s for s in sections if s not in live_now])


# ---------------------------------------------------------------------------- persona plans

def plan_routes(svc, name: str, routes_arg: list, backend_arg: Optional[str],
                persona: Optional[dict] = None, routing: Optional[str] = "<keep>",
                current: Optional[list] = None) -> dict:
    """Resolve and check a new route list. Raises ChatError (refusal)."""
    p = persona if persona is not None else svc.personas.get(name) or {}
    cur = current if current is not None else (route_resolve.current_routes(svc, p) if p else [])
    try:
        routes, notes = route_resolve.resolve(svc, routes_arg or [], cur)
    except route_resolve.ResolveError as e:
        raise ChatError(str(e)) from None
    if not routes:
        raise ChatError("give at least one route")
    if not any(r["enabled"] for r in routes):
        raise ChatError(f"{name} needs at least one route turned on (an empty list would allow "
                        "every model)")
    mode = p.get("routing") if routing == "<keep>" else routing
    old_backend = (p.get("backend") or "").strip() or None
    if backend_arg is not None:
        b = backend_arg.strip()
        if b and b not in persona_rules.configured_backends(svc):
            raise ChatError(f"no backend named {b!r}")
        new_backend = b or None
    else:
        new_backend = old_backend
    dead = route_resolve.strict_dead_routes(svc, routes, mode, new_backend)
    if dead:
        hint = ("pass backend=\"\" to untie it (each model then uses whichever backend serves it), "
                "or name a backend that serves them") if backend_arg is None else \
            "pick a backend that serves every enabled route, or backend=\"\""
        raise ChatError(f"{name} is a strict persona tied to backend {new_backend}, which does not "
                        f"serve {', '.join(dead)}: those routes would never be used; {hint}")
    warnings = route_resolve.reachability(svc, routes, mode, new_backend)
    fields: dict = {"pinned_models": [r["model"] for r in routes],
                    "model_allowlist": [r["model"] for r in routes if r["enabled"]]}
    if backend_arg is not None:
        fields["backend"] = new_backend
    return {"routes": routes, "notes": notes, "warnings": warnings, "fields": fields,
            "before": cur, "backend": (old_backend, new_backend)}


def _merge_mcp(current: list, add: list, remove: list) -> list:
    out = [copy.deepcopy(e) for e in current]

    def key(e):
        return e if isinstance(e, str) else (e.get("server") if isinstance(e, dict) else None)
    for e in add or []:
        k = key(e)
        if k and not any(key(x) == k for x in out):
            out.append(e)
        elif isinstance(e, dict) and e.get("tools"):
            for x in out:
                if isinstance(x, dict) and x.get("server") == k and x.get("tools") is not None:
                    x["tools"] = list(dict.fromkeys(list(x["tools"]) + list(e["tools"])))
    for r in remove or []:
        name = r if isinstance(r, str) else (r.get("server") if isinstance(r, dict) else None)
        if isinstance(r, dict) and r.get("tools"):
            for x in out:
                if isinstance(x, dict) and x.get("server") == name and x.get("tools") is not None:
                    x["tools"] = [t for t in x["tools"] if t not in r["tools"]]
            continue
        out = [x for x in out if key(x) != name]
        for x in out:               # a tool name inside a scoped grant
            if isinstance(x, dict) and x.get("tools") and name in x["tools"]:
                x["tools"] = [t for t in x["tools"] if t != name]
    return out


def plan_fields(svc, name: str, fields: dict, mcp_add=None, mcp_remove=None) -> dict:
    p = _persona(svc, name)
    fields = dict(fields or {})
    bad = [k for k in fields if k not in FIELD_KEYS]
    if bad:
        hint = (" (routes: set_persona_routes)" if {"pinned_models", "model_allowlist"} & set(bad)
                else "")
        raise ChatError(f"not editable here: {', '.join(bad)}{hint}; editable: "
                        + ", ".join(FIELD_KEYS))
    if mcp_add or mcp_remove:
        if "preferred_mcp_tools" in fields:
            raise ChatError("give preferred_mcp_tools OR mcp_add / mcp_remove, not both")
        cur = _uj(p.get("preferred_mcp_tools"), []) or []
        fields["preferred_mcp_tools"] = _merge_mcp(cur if isinstance(cur, list) else [],
                                                   mcp_add or [], mcp_remove or [])
    if not fields:
        raise ChatError("give fields to change")
    clean, errors, warnings = persona_rules.validate(svc, fields)
    if errors:
        raise ChatError("; ".join(errors))
    routing = clean.get("routing", p.get("routing")) if "routing" in clean else p.get("routing")
    backend = clean["backend"] if "backend" in clean else ((p.get("backend") or "").strip() or None)
    cur_routes = route_resolve.current_routes(svc, p)
    # only when the card changes what decides it: a persona already in that state can still be
    # given tools or another setting (v0.181.360)
    dead = (route_resolve.strict_dead_routes(svc, cur_routes, routing, backend)
            if {"routing", "backend"} & set(clean) else [])
    if dead:
        raise ChatError(f"{name} would be a strict persona tied to {backend}, which does not serve "
                        f"its routes {', '.join(dead)}; change the routes (set_persona_routes) or "
                        "the backend in the same card")
    rows = []
    for k, v in clean.items():
        before = p.get(k)
        if k in ("preferred_mcp_tools", "capabilities", "sampling_options",
                 "mcp_with_client_tools"):
            before = _uj(before, before)
        rows.append({"field": k, "before": before, "after": v})
    return {"clean": clean, "warnings": warnings, "rows": rows}


# ---------------------------------------------------------------------------- registration

def register(eng) -> None:
    """Add this module's tools. All of them read or change the whole router, so a sign-in
    limited to projects gets none of them (ChatEngine.validate_call)."""
    before = set(eng.tools)
    _register(eng)
    eng.router_wide = frozenset(set(eng.tools) - before)


def _register(eng) -> None:                   # noqa: C901 - the catalog in one place
    S = {"type": "string", "max": 120}

    def _try(fn):
        """A check hook from a plan function: '' or the refusal text."""
        def check(a, ctx):
            try:
                fn(a, ctx)
            except ChatError as e:
                return str(e)
            return ""
        return check

    # ---- personas ---------------------------------------------------------------
    def _routes_plan(a, ctx):
        _persona(ctx.svc, a["name"])
        return plan_routes(ctx.svc, a["name"], a["routes"], a.get("backend"))

    def _routes_preview(a, ctx):
        pl = _routes_plan(a, ctx)
        old_b, new_b = pl["backend"]
        return {"routes": [_route_text(r) for r in pl["routes"]],
                "before": [_route_text({**r, "family": route_resolve.family_of_model(
                    route_resolve.backends(ctx.svc), r["model"], r.get("backend", ""))})
                    for r in pl["before"]],
                "backend": f"{old_b or '(any)'} -> {new_b or '(any)'}" if old_b != new_b else None,
                "warnings": pl["warnings"], "notes": pl["notes"]}

    @eng._add("set_persona_routes", "Set a persona's route list: ordered models, each on or off "
              "(at least one on). Routes may be model ids, model@backend, a backend name, or the "
              "family words local / Claude / ChatGPT (GPT), which keep the persona's current "
              "routes of that family (so 'only local and Claude' drops the rest). Optional "
              "backend ties a strict persona to one backend (\"\" unties it); optional enabled "
              "turns the persona on/off. Snapshot first; the card shows the concrete models.",
              "persona", {"name": S, "routes": {"type": "array", "max_items": 12},
                          "backend": {"type": "string", "max": 120},
                          "enabled": {"type": "boolean"}},
              ("name", "routes"),
              summary=lambda a: f"persona {a.get('name')}: routes " + ", ".join(
                  (r.get("model") if isinstance(r, dict) else str(r))
                  + ("" if not isinstance(r, dict) or r.get("enabled", True) else " (off)")
                  for r in a.get("routes") or [])
              + ("" if a.get("backend") is None else f"; backend {a['backend'] or '(any)'}")
              + ("" if a.get("enabled") is None else
                 f"; persona {'enabled' if a['enabled'] else 'disabled'}"),
              check=_try(_routes_plan), preview=_routes_preview)
    async def set_persona_routes(ctx: Ctx, a: dict):
        p = _persona(ctx.svc, a["name"])
        pl = plan_routes(ctx.svc, a["name"], a["routes"], a.get("backend"))
        sid = _snapshot(ctx, f"routes of {p['virtual_name']}")
        fields = dict(pl["fields"])
        if a.get("enabled") is not None:
            fields["enabled"] = 1 if a["enabled"] else 0
        ctx.svc.personas.upsert(p["virtual_name"], **fields)
        on = fields["model_allowlist"]
        ctx.svc.db.log_event("info", "chat", f"persona {p['virtual_name']} routes changed by "
                             f"{ctx.actor} via operator chat: {', '.join(fields['pinned_models'])}")
        return {"result": {"snapshot": sid, "routes": [_route_text(r) for r in pl["routes"]],
                           "warnings": pl["warnings"],
                           "unknown_models": [r["model"] for r in pl["routes"]
                                              if not route_resolve.served_by(
                                                  route_resolve.backends(ctx.svc), r["model"])],
                           "evals": eval_reminder(p["virtual_name"])},
                "changed": [f"persona {p['virtual_name']}: routes {', '.join(on)} (snapshot {sid})"]}

    def _fields_plan(a, ctx):
        return plan_fields(ctx.svc, a["name"], a.get("fields") or {}, a.get("mcp_add"),
                           a.get("mcp_remove"))

    @eng._add("set_persona_fields", "Edit a persona's settings: context_window (0 = auto), "
              "max_output_tokens, reasoning_effort (off/low/medium/high/max) and "
              "force_reasoning_effort, local_bias_strength (strong/moderate/cost_aware_default/"
              "prefer_paid), routing (strict or flexible), backend, description, "
              "preferred_mcp_tools (MCP servers/tools it may use; \"*\" = every server, \"!name\" "
              "excludes a server or tool; or mcp_add / mcp_remove lists of server or tool "
              "names), mcp_tool_mode (finder = the model gets foundry_find_tools / "
              "foundry_call_tool, which reach only those granted tools, instead of every tool "
              "definition up front; full or empty = every granted tool) and "
              "mcp_tools_in_direct, mcp_with_client_tools (which "
              "of those MCP tools still ride along when the client brings its OWN tools, e.g. "
              "AnythingLLM @agent or Cline: empty = default (all), off, all, dedupe (skip ones "
              "that duplicate the client's own), or a list of server/tool names; a client "
              "key's own setting wins, see set_client_tool_policy), fallback_policy (refuse or "
              "local), execution_mode, capabilities, enabled, and a few more. Same rules as the "
              "Personas tab; snapshot first.", "persona",
              {"name": S, "fields": {"type": "object"}, "mcp_add": {"type": "array"},
               "mcp_remove": {"type": "array"}}, ("name",),
              summary=lambda a: f"persona {a.get('name')}: " + ", ".join(
                  f"{k}={_compact(v, 60)}" for k, v in (a.get("fields") or {}).items())
              + (f"; MCP +{_compact(a.get('mcp_add'), 80)}" if a.get("mcp_add") else "")
              + (f"; MCP -{_compact(a.get('mcp_remove'), 80)}" if a.get("mcp_remove") else ""),
              check=_try(_fields_plan),
              preview=lambda a, ctx: {"fields": (pl := _fields_plan(a, ctx))["rows"],
                                      "warnings": pl["warnings"]})
    async def set_persona_fields(ctx: Ctx, a: dict):
        p = _persona(ctx.svc, a["name"])
        pl = _fields_plan(a, ctx)
        sid = _snapshot(ctx, f"fields of {p['virtual_name']}")
        ctx.svc.personas.upsert(p["virtual_name"], **pl["clean"])
        ctx.svc.db.log_event("info", "chat", f"persona {p['virtual_name']} fields changed by "
                             f"{ctx.actor} via operator chat: {', '.join(pl['clean'])}")
        return {"result": {"snapshot": sid, "changed": pl["rows"], "warnings": pl["warnings"],
                           "evals": eval_reminder(p["virtual_name"])},
                "changed": [f"persona {p['virtual_name']}: {', '.join(pl['clean'])} "
                            f"(snapshot {sid})"]}

    # v0.181.360: one card for "give these personas all the MCP tools"
    def _grant_plan(a, ctx) -> list:
        svc = ctx.svc
        chat = [p for p in svc.personas.list() if (p.get("kind") or "chat") == "chat"]
        want = [str(x).strip() for x in a["personas"]]
        if [w.lower() for w in want] == ["all"]:
            names = [p["virtual_name"] for p in chat if p.get("enabled", 1)]
        else:
            names = list(dict.fromkeys(_persona(svc, w)["virtual_name"] for w in want))
        servers = [str(x).strip() for x in a["servers"]]
        everything = [s.lower() for s in servers] in (["all"], ["*"])
        known = {s.name for s in svc.config_store.config.mcp_servers or []} | {
            str(t.get("server")) for t in svc.tool_registry.status()
            if t.get("kind") == "mcp" and t.get("server")}
        missing = [s for s in servers if s not in known] if not everything else []
        if missing or not servers:
            raise ChatError(f"no MCP server named {', '.join(missing) or '(none given)'}; "
                            f"connected: {', '.join(sorted(known)) or 'none'}")
        if not names:
            raise ChatError("name at least one persona")
        out = []
        for n in names:
            p = _persona(svc, n)
            cur = _uj(p.get("preferred_mcp_tools"), []) or []
            cur = cur if isinstance(cur, list) else []
            if everything:
                # every server, and what an admin shut out of this persona stays out
                new = ["*"] + [e for e in cur if isinstance(e, str) and e.startswith("!")]
            else:
                # a whole server replaces a grant of some of its tools
                new = [e for e in cur if not (isinstance(e, dict) and e.get("server") in servers)]
                if "*" not in new:
                    new += [s for s in servers if s not in new]
            f = {} if new == cur else {"preferred_mcp_tools": new}
            mode = a.get("loading") or ("on_demand" if everything else None)
            if mode and (p.get("mcp_tool_mode") or None) != (
                    "finder" if mode == "on_demand" else None):
                f["mcp_tool_mode"] = "finder" if mode == "on_demand" else None
            flag = p.get("mcp_tools_in_direct")
            if flag is not None and not int(flag):
                f["mcp_tools_in_direct"] = 1               # off, the grant would do nothing
            if f:
                pl = plan_fields(svc, n, f)
                shut = [s for s in servers if f"!{s}" in new]
                if shut:
                    pl["warnings"].append(f"{n}: {', '.join(shut)} stays shut out (\"!name\" in "
                                          "its tools); set_persona_fields mcp_remove "
                                          f"[\"!{shut[0]}\"] lets it in")
                if str(p.get("mcp_with_client_tools") or "").strip('"') == "off":
                    pl["warnings"].append(f"{n}: a client that brings its own tools (Kilo, Cline) "
                                          "still gets none of these (mcp_with_client_tools is "
                                          "off)")
                out.append((n, pl))
        if not out:
            raise ChatError("every named persona already has those tools")
        return out

    @eng._add("grant_mcp_tools", "Give several personas MCP servers in one card. personas: names, "
              "or [\"all\"] (every enabled chat persona); servers: MCP server names, or [\"all\"]. "
              "loading: on_demand (the model gets a find and a call tool that reach every granted "
              "tool; the default with all servers, as it keeps prompts small) or up_front (every "
              "tool definition in each prompt). Adds to what they have; a server or tool shut out "
              "of a persona (\"!name\") stays out. To take tools away: set_persona_fields "
              "mcp_remove.", "persona",
              {"personas": {"type": "array", "max_items": 200},
               "servers": {"type": "array", "max_items": 100},
               "loading": {"type": "string", "enum": ["on_demand", "up_front"]}},
              ("personas", "servers"),
              summary=lambda a: f"MCP tools {_compact(a.get('servers'), 80)} for personas "
                                f"{_compact(a.get('personas'), 140)}",
              check=_try(_grant_plan),
              preview=lambda a, ctx: {
                  "fields": [{**r, "field": f"{n}: {r['field']}"}
                             for n, pl in _grant_plan(a, ctx) for r in pl["rows"]],
                  "warnings": sorted({w for _, pl in _grant_plan(a, ctx)
                                      for w in pl["warnings"]})})
    async def grant_mcp_tools(ctx: Ctx, a: dict):
        plans = _grant_plan(a, ctx)
        sid = _snapshot(ctx, f"MCP tools of {len(plans)} personas")
        for n, pl in plans:
            ctx.svc.personas.upsert(n, **pl["clean"])
        names = [n for n, _ in plans]
        ctx.svc.db.log_event("info", "chat", f"MCP tools {_compact(a['servers'], 120)} given to "
                             f"{', '.join(names)} by {ctx.actor} via operator chat")
        return {"result": {"snapshot": sid, "personas": names,
                           "evals": "Run their evals now (run_persona_evals), one by one."},
                "changed": [f"persona {n}: {', '.join(pl['clean'])} (snapshot {sid})"
                            for n, pl in plans]}

    def _create_plan(a, ctx):
        svc = ctx.svc
        name = a["name"].strip()
        if not NAME_RE.match(name):
            raise ChatError("persona name: letters, digits and . _ : - (up to 80), starting with "
                            "a letter or digit")
        if svc.personas.get(name):
            raise ChatError(f"a persona named {name!r} already exists")
        src = a.get("copy_from")
        tpl = a.get("template")
        if bool(src) == bool(tpl):
            raise ChatError("give copy_from (an existing persona) or template "
                            f"({' / '.join(TEMPLATES)}), one of them")
        base: dict = {}
        current: list = []
        if src:
            sp = _persona(svc, src)
            current = route_resolve.current_routes(svc, sp)
            base = {"routing": sp.get("routing"), "backend": sp.get("backend")}
        else:
            base = dict(TEMPLATES[tpl])
        routes = None
        if a.get("routes"):
            routes = plan_routes(svc, name, a["routes"], a.get("backend"), persona=base,
                                 routing=base.get("routing"), current=current)
        elif tpl:
            raise ChatError("a new persona from a template needs routes")
        extra = {k: v for k, v in (a.get("fields") or {}).items()}
        clean, errors, warnings = persona_rules.validate(svc, extra) if extra else ({}, [], [])
        if errors:
            raise ChatError("; ".join(errors))
        return {"name": name, "src": src, "tpl": tpl, "routes": routes, "fields": clean,
                "warnings": warnings + (routes["warnings"] if routes else []),
                "clients": router_ops.clients_missing(svc, name)}

    @eng._add("create_persona", "Create a persona: copy_from an existing one (all its settings) "
              "or template strict-chat (direct, strict routing, refuses when every route is "
              "denied) / flexible-chat; then routes (same words as set_persona_routes), "
              "optional backend, description and fields (as set_persona_fields). Starts "
              "DISABLED unless enabled is true. The result says which client keys must allow "
              "it (grant_persona_to_client).", "persona",
              {"name": S, "copy_from": S,
               "template": {"type": "string", "enum": list(TEMPLATES)},
               "routes": {"type": "array", "max_items": 12}, "backend": S,
               "description": {"type": "string", "max": 2000}, "fields": {"type": "object"},
               "enabled": {"type": "boolean"}}, ("name",),
              summary=lambda a: f"new persona {a.get('name')} from "
              + (f"copy of {a['copy_from']}" if a.get("copy_from") else f"template {a.get('template')}")
              + (f"; routes {', '.join(str(r.get('model') if isinstance(r, dict) else r) for r in a['routes'])}"
                 if a.get("routes") else "")
              + ("; enabled" if a.get("enabled") else "; disabled"),
              check=_try(_create_plan),
              preview=lambda a, ctx: (lambda pl: {
                  "routes": [_route_text(r) for r in (pl["routes"] or {}).get("routes", [])],
                  "fields": [{"field": k, "after": v} for k, v in pl["fields"].items()],
                  "warnings": pl["warnings"],
                  "clients_to_allow": [c["client"] for c in pl["clients"]],
                  "note": "starts enabled" if a.get("enabled") else "starts disabled"})(
                  _create_plan(a, ctx)))
    async def create_persona(ctx: Ctx, a: dict):
        svc = ctx.svc
        pl = _create_plan(a, ctx)
        name = pl["name"]
        sid = _snapshot(ctx, f"create persona {name}")
        if pl["src"]:
            if svc.personas.clone(pl["src"], name) is None:
                raise ChatError(f"could not copy {pl['src']}")
            fields: dict = {}
        else:
            fields = dict(TEMPLATES[pl["tpl"]])
        if pl["routes"]:
            fields.update(pl["routes"]["fields"])
        fields.update(pl["fields"])
        if a.get("description") is not None:
            fields["description"] = a["description"]
        fields["enabled"] = 1 if a.get("enabled") else 0
        svc.personas.upsert(name, **fields)
        svc.db.log_event("info", "chat", f"persona {name} created by {ctx.actor} via operator chat"
                         + (f" (copy of {pl['src']})" if pl["src"] else f" (template {pl['tpl']})"))
        clients = [c["client"] for c in pl["clients"]]
        return {"result": {
            "snapshot": sid, "persona": name, "enabled": bool(fields["enabled"]),
            "routes": [_route_text(r) for r in (pl["routes"] or {}).get("routes", [])],
            "warnings": pl["warnings"],
            "client_keys_to_allow": clients,
            "next": ([f"Client keys {', '.join(clients)} have a persona allow-list without "
                      f"{name}: calls from them are refused until it is added "
                      f"(grant_persona_to_client, one card each)."] if clients else [])
            + ([] if fields["enabled"] else [f"{name} is disabled: enable it with "
                                             f"set_persona_fields enabled=true after its evals."])
            + [eval_reminder(name)]},
            "changed": [f"persona {name} created ({'enabled' if fields['enabled'] else 'disabled'};"
                        f" snapshot {sid})"]}

    def _grant_check(a, ctx):
        cur = next((c for c in ctx.svc.config_store.config.clients or []
                    if c.name == a["client"]), None)
        if cur is None:
            return f"no client named {a['client']!r}"
        if ctx.svc.personas.get(a["persona"]) is None:
            return f"no persona {a['persona']!r}"
        if not cur.personas:
            return f"client {a['client']} has no persona allow-list: it may use every persona already"
        if a["persona"] in cur.personas:
            return f"client {a['client']} already allows {a['persona']}"
        return ""

    @eng._add("grant_persona_to_client", "Add a persona to one client key's persona allow-list "
              "(a client with a list may only use the personas on it). config.yaml, versioned.",
              "persona", {"persona": S, "client": S}, ("persona", "client"),
              summary=lambda a: f"allow persona {a.get('persona')} on client key {a.get('client')}",
              check=_grant_check)
    async def grant_persona_to_client(ctx: Ctx, a: dict):
        sid = _snapshot(ctx, f"allow {a['persona']} on {a['client']}")
        try:
            new = router_ops.grant_persona(ctx.svc, a["client"], a["persona"],
                                           f"{ctx.actor} via operator chat")
        except router_ops.OpError as e:
            raise ChatError(str(e), "invalid", e.status) from None
        return {"result": {"client": a["client"], "personas": new, "snapshot": sid},
                "changed": [f"client {a['client']}: persona {a['persona']} allowed"]}

    @eng._add("set_client_tool_policy", "Which persona MCP tools ride along when ONE client "
              "(a client key name, or 'keyless' for requests without a key, e.g. an untracked "
              "AnythingLLM) sends its own tools. value: default (follow the persona), off, all, "
              "dedupe (skip persona tools that duplicate the client's own by name or purpose), "
              "or a comma list of MCP server/tool names, e.g. 'Media_Gen, "
              "searxng'. Wins over the persona's "
              "mcp_with_client_tools; never adds tools the persona isn't granted. "
              "config.yaml, versioned.",
              "persona", {"client": S, "value": {"type": "string", "max": 600}},
              ("client", "value"),
              summary=lambda a: f"client {a.get('client')}: MCP tools with client tools = "
                                f"{a.get('value')}")
    async def set_client_tool_policy(ctx: Ctx, a: dict):
        sid = _snapshot(ctx, f"MCP tools with client tools on {a['client']}")
        try:
            out, warnings = router_ops.set_client_tool_policy(
                ctx.svc, a["client"], a["value"], f"{ctx.actor} via operator chat")
        except router_ops.OpError as e:
            raise ChatError(str(e), "invalid", e.status) from None
        from . import tool_policy
        shown = tool_policy.describe(out) if out is not None else "follow the persona"
        return {"result": {"client": a["client"], "mcp_with_client_tools": out,
                           "warnings": warnings, "snapshot": sid},
                "changed": [f"{a['client']}: MCP tools with client tools = {shown}"]}

    @eng._add("run_persona_evals", "Start a persona's eval run (its eval prompts through its real "
              "route; frontier personas spend a few subscription calls). Results land in "
              "Dashboard -> Evals; read them later with admin_get /admin/api/eval/runs.",
              "persona", {"name": S, "categories": {"type": "array", "max_items": 8}}, ("name",),
              summary=lambda a: f"run evals for {a.get('name')}",
              check=lambda a, ctx: "" if ctx.svc.personas.get(a["name"]) else
              f"no persona {a['name']!r}")
    async def run_persona_evals(ctx: Ctx, a: dict):
        svc = ctx.svc
        p = _persona(svc, a["name"])
        if getattr(svc, "evals", None) is None:
            raise ChatError("the eval harness is not running", "unavailable", 503)
        # one run per persona at a time, the same lock as the GUI and campaigns (v0.181.301)
        task = svc.evals.start(p["virtual_name"], "", a.get("categories") or None)
        if task is None:
            raise ChatError(f"an eval run for {p['virtual_name']} is already running; its "
                            "results land in Dashboard -> Evals when it finishes",
                            "conflict", 409)
        svc._eval_tasks = [t for t in getattr(svc, "_eval_tasks", []) if not t.done()] + [task]
        return {"result": {"started": True, "persona": p["virtual_name"],
                           "where": "Dashboard -> Evals, or admin_get /admin/api/eval/runs "
                                    f"with query {{\"persona\": \"{p['virtual_name']}\"}}"},
                "changed": [f"eval run started for {p['virtual_name']}"]}

    # ---- backends ---------------------------------------------------------------
    def _backend_check(a, ctx):
        names = persona_rules.configured_backends(ctx.svc)
        if a["name"] not in names:
            return f"no backend named {a['name']!r} (have: {', '.join(names) or 'none'})"
        return ""

    def _backend_preview(a, ctx):
        off = [] if a["enabled"] else [a["name"]]
        on = [a["name"]] if a["enabled"] else []
        orph = route_resolve.orphans(ctx.svc, off, on)
        b = route_resolve.backends(ctx.svc).get(a["name"]) or {}
        return {"backend": a["name"], "family": route_resolve.FAMILY_LABEL.get(b.get("family"), "?"),
                "now": "on" if b.get("enabled", True) else "off",
                "orphans": [f"{o['persona']}: {o['why']} -> {o['effect']}" for o in orph]}

    @eng._add("set_backend_enabled", "Turn a whole backend on or off (the Pool / Routing page "
              "switch: config.yaml + pool rebuild, live). The card lists every enabled persona "
              "that would be left with no usable route.", "backend",
              {"name": S, "enabled": {"type": "boolean"}}, ("name", "enabled"),
              summary=lambda a: f"backend {a.get('name')}: turn {'on' if a.get('enabled') else 'off'}",
              check=_backend_check, preview=_backend_preview)
    async def set_backend_enabled(ctx: Ctx, a: dict):
        pv = _backend_preview(a, ctx)
        sid = _snapshot(ctx, f"backend {a['name']} {'on' if a['enabled'] else 'off'}")
        try:
            await router_ops.set_backend_enabled(ctx.svc, a["name"], a["enabled"],
                                                 f"{ctx.actor} via operator chat")
        except router_ops.OpError as e:
            raise ChatError(str(e), "invalid", e.status) from None
        eng._usage_cache = (0.0, None)
        return {"result": {"backend": a["name"], "enabled": a["enabled"], "snapshot": sid,
                           "personas_without_a_route": pv["orphans"]},
                "changed": [f"backend {a['name']} {'enabled' if a['enabled'] else 'disabled'}"]}

    # ---- the whole router: reads ----------------------------------------------------
    @eng._add("list_admin_endpoints", "Every router admin API endpoint (method, path, what it "
              "does), generated from the running app: the map of everything Foundry can show "
              "or change. Optional filter (a word in the path or description).", "read",
              {"filter": {"type": "string", "max": 80}})
    async def list_admin_endpoints(ctx: Ctx, a: dict):
        if eng.app is None:
            raise ChatError("the chat engine has no app", "no_app", 503)
        f = (a.get("filter") or "").lower()
        out = []
        for r in eng.app.routes:
            path = getattr(r, "path", "")
            if not path.startswith(ADMIN_PREFIX):
                continue
            doc = ((getattr(r, "endpoint", None) and r.endpoint.__doc__) or "").strip()
            doc = " ".join(doc.split())
            for m in sorted(getattr(r, "methods", None) or []):
                if m in ("HEAD", "OPTIONS"):
                    continue
                if f and f not in path.lower() and f not in doc.lower():
                    continue
                blocked = _admin_path_problem(path, m, full=ctx.admin is not None)
                out.append((m, path, doc, " [not from chat]" if blocked else ""))
        out.sort(key=lambda x: (bool(f) and f not in x[1].lower(), x[1], x[0]))
        areas: dict = {}
        for _, path, _, _ in out:
            a0 = path[len(ADMIN_PREFIX):].split("/")[0]
            areas[a0] = areas.get(a0, 0) + 1
        long = 400 if len(out) <= 8 else 140
        res = {"endpoints": [f"{m} {p}" + (f" — {d[:long]}" if d else "") + b
                             for m, p, d, b in out[:220]], "count": len(out),
               "how": "admin_get for GET, admin_call for writes (confirm card); typed tools for "
                      "personas, backends, cutoffs, evals and research"}
        if len(out) > 25:
            # results reach the model with their keys sorted and cut: this must sort first
            res = {"areas": areas, "areas_help": "call again with a filter (an area, a word or a whole "
                   "path) to see its endpoints and their body fields", **res}
        return res

    @eng._add("admin_get", "Read any router admin GET endpoint (e.g. /admin/api/perf/advisor, "
              "/admin/api/scoreboard, /admin/api/usage, /admin/api/models, /admin/api/insights, "
              "/admin/api/events). query = its query parameters. Secrets are scrubbed.", "read",
              {"path": {"type": "string", "max": 200}, "query": {"type": "object"}}, ("path",),
              check=lambda a, ctx: _admin_path_problem(a["path"], "GET"))
    async def admin_get(ctx: Ctx, a: dict):
        status, data = await admin_request(eng, "GET", a["path"], a.get("query"))
        if status >= 400:
            raise ChatError(f"{a['path']} -> {status}: {_compact(data, 300)}", "admin_error", 400)
        return data

    @eng._add("get_router_config", "The router's config.yaml (secrets redacted): one section "
              "(agent_brain, backend_pool, guardrails, budgets, turn_assist, media, perf, "
              "operator_chat, ...) or, with no section, the list of sections.", "read",
              {"section": {"type": "string", "max": 120}})
    async def get_router_config(ctx: Ctx, a: dict):
        raw = _no_logins(configops.redact(ctx.svc.config_store.raw))
        if not a.get("section"):
            return {"sections": {k: (sorted(v)[:30] if isinstance(v, dict) else type(v).__name__)
                                 for k, v in raw.items()},
                    "how": "get_router_config(section) for one; set_router_config to change"}
        v = _get_path(raw, a["section"])
        if v is None:
            raise ChatError(f"{a['section']} is not set in config.yaml (defaults apply)", "not_found",
                            404)
        return {a["section"]: v}

    # ---- the whole router: writes ---------------------------------------------------
    def _cfg_preview(a, ctx):
        new, rows, sections = plan_config(ctx.svc, a["changes"], ctx.admin is not None)
        for x in sections:
            rows += _key_goes_along(ctx.svc, ctx.svc.config_store.raw.get(x), new.get(x), x)
        live, restart = restart_forecast(sections)
        return {"config": rows, "sections": sections, "applies_live": live,
                "restart_needed": restart}

    def _cfg_admin_only(a) -> bool:
        # the rule that refuses it without Full admin is the rule that makes it a card with it
        return any(config_reason(str(k), v) for k, v in (a.get("changes") or {}).items())

    @eng._add("set_router_config", "Change config.yaml settings: changes = {\"section.key\": "
              "value} (named list items by name, e.g. backend_pool.internal.backends.strata."
              "priority, agent_brain.worker_tool_max_steps). Validated before the card, saved "
              "as a restorable version (Config history), applied live where possible; the card "
              "says what needs a restart. Secrets are refused unless Full admin is on.",
              "router_config",
              {"changes": {"type": "object"}}, ("changes",),
              summary=lambda a: "config: " + ", ".join(
                  f"{k}={_compact(v, 50)}" for k, v in (a.get("changes") or {}).items()),
              check=_try(lambda a, ctx: plan_config(ctx.svc, a["changes"],
                                                    ctx.admin is not None)),
              preview=_cfg_preview, admin_only=_cfg_admin_only, fills=True)
    async def set_router_config(ctx: Ctx, a: dict):
        _, rows, _ = plan_config(ctx.svc, a["changes"], ctx.admin is not None)
        new = copy.deepcopy(ctx.svc.config_store.raw)
        for path, value in a["changes"].items():       # the rows above keep the unfilled text
            parent, key = _walk(new, path.split("."), create=True)
            parent[key] = fill_in(value, ctx.fill)
        sid = _snapshot(ctx, "config change")
        try:
            _valid_config(new)
            out = await configops.apply_raw(ctx.svc, new, source=f"operator chat ({ctx.actor})")
        except Exception as e:                                       # noqa: BLE001
            if not ctx.fill and "${" not in json.dumps(a["changes"], default=str):
                raise
            raise _only_shown(ctx, "config change", f"{type(e).__name__}: {e}") from None
        eng._usage_cache = (0.0, None)
        return {"result": {**out, "changes": rows, "snapshot": sid,
                           "undo": "Dashboard -> Config history -> restore the version before"},
                "changed": [f"config: {', '.join(r['path'] for r in rows)}"
                            + (f" (restart needed: {', '.join(out['restart_needed'])})"
                               if out.get("restart_needed") else "")]}

    def _call_check(a, ctx):
        m = (a.get("method") or "POST").upper()
        if m not in ("POST", "PUT", "PATCH", "DELETE"):
            return "method must be POST, PUT, PATCH or DELETE (reads: admin_get)"
        full = ctx.admin is not None
        why = _admin_path_problem(a["path"], m, full, a.get("body"))
        if why:
            return why
        if "{" in a["path"] or "<" in a["path"]:
            return "fill in the names in the path (list_admin_endpoints shows it as a pattern)"
        if not full:
            why = _body_reason(a["path"], a.get("body"))
            return (f"{a['path']}: {why}; it is set in the dashboard, or an admin turns on Full "
                    "admin in this chat") if why else ""
        if needs_full_admin(a["path"], m, a.get("body")) or fills_in(a.get("body")):
            why = _literal_secret(a.get("body"), a["path"])
            if why:
                return why
            whole_body(ctx.svc, m, a["path"], a.get("body"))           # raises what is wrong
        return ""

    def _call_preview(a, ctx):
        out = {"request": f"{a['method']} {a['path']}", "body": a.get("body"),
               "irreversible": _irreversible(a)}
        if ctx.admin is not None:
            new, now = whole_body(ctx.svc, a["method"].upper(), a["path"], a.get("body"))
            if now is not None:
                at = f"mcp_servers.{new.get('name')}" if "/mcp_servers" in a["path"] else ""
                out["rows"] = _rows(now, new) + _key_goes_along(ctx.svc, now, new, at)
        return out

    def _try_call(a, ctx):
        try:
            return _call_check(a, ctx)
        except ChatError as e:
            return str(e)

    def _irreversible(a) -> bool:
        return (str(a.get("method") or "").upper() == "DELETE"
                or bool(IRREVERSIBLE.search(str(a.get("path") or ""))))

    def _why(data):
        return (data.get("error") or data.get("detail") or data) if isinstance(data, dict) else data

    async def _as_admin(ctx: Ctx, method: str, path: str, body: Any, sid: int) -> dict:
        """A Full admin call: made as that admin, its answer shown to them once. The model and
        the stored chat get the status, the answer's field names and what changed."""
        title = f"{method} {path}"
        before = copy.deepcopy(ctx.svc.config_store.raw)
        try:
            full, _ = whole_body(ctx.svc, method, path, body)
            status, data = await admin_request(eng, method, path, None, fill_in(full, ctx.fill),
                                               admin=ctx.admin)
        except ChatError:
            raise
        except Exception as e:                                       # noqa: BLE001
            raise _only_shown(ctx, title, f"{type(e).__name__}: {e}") from None
        if status >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            why = _why(data)
            if ctx.fill or _ENV_IN.search(json.dumps(body, default=str)):     # it may quote them
                raise _only_shown(ctx, title, why)
            raise ChatError(f"{path} -> {status}: {_compact(_scrub(ctx.svc, why), 400)}",
                            "admin_error", 400)
        ctx.svc.db.log_event("warning", "chat", f"Full admin: {title} by {ctx.actor} in the "
                             "operator chat")
        ctx.reveals.append({"call": ctx.call_id, "title": title, "answer": data})
        res = {"status": status, "snapshot": sid,
               "response": "shown to the admin on the card, not to you",
               "answer_fields": sorted(map(str, data)) if isinstance(data, dict) else [],
               "config_sections_changed": configops.changed_sections(
                   before, ctx.svc.config_store.raw)}
        if isinstance(data, dict) and data.get("warnings") and not ctx.fill:
            res["warnings"] = _scrub(ctx.svc, data["warnings"])
        return {"result": res, "changed": [f"{title} (Full admin)"]}

    @eng._add("admin_call", "Any other router admin write: method POST/PUT/PATCH/DELETE, an "
              "/admin/api/... path (list_admin_endpoints) and its JSON body — e.g. toggle a "
              "model or tool, change pricing, probe a backend. Users, client keys, secrets, "
              "MCP connections and the like need Full admin. Deletes and clears cannot be "
              "undone and always need the card.", "admin",
              {"method": {"type": "string", "enum": ["POST", "PUT", "PATCH", "DELETE"]},
               "path": {"type": "string", "max": 200}, "body": {"type": "any"}},
              ("method", "path"),
              summary=lambda a: f"{a.get('method')} {a.get('path')}"
              + (f" {_compact(a.get('body'), 120)}" if a.get("body") is not None else ""),
              check=_try_call, force_confirm=_irreversible,
              admin_only=lambda a: needs_full_admin(
                  a.get("path"), str(a.get("method") or "").upper(), a.get("body")),
              fills=True,
              preview=_call_preview)
    async def admin_call(ctx: Ctx, a: dict):
        sid = _snapshot(ctx, f"{a['method']} {a['path']}")
        method = a["method"].upper()
        body = a.get("body") if a.get("body") is not None else {}
        if ctx.admin is not None and (ctx.fill or needs_full_admin(a["path"], method, body)):
            return await _as_admin(ctx, method, a["path"], body, sid)
        status, data = await admin_request(eng, method, a["path"], None, body)
        if status >= 400:
            raise ChatError(f"{a['path']} -> {status}: {_compact(_why(data), 400)}", "admin_error",
                            400)
        return {"result": {"status": status, "response": data, "snapshot": sid},
                "changed": [f"{a['method']} {a['path']}"]}

    # ---- model research -------------------------------------------------------------
    def _unresearched(svc) -> list[dict]:
        served = set()
        try:
            from .lanes import all_models as _all_models
            served = set(_all_models(svc.pool))
        except Exception:                                        # noqa: BLE001
            pass
        rows = svc.db.query("SELECT id, provider, research_status, research_note, enabled, source "
                            "FROM models ORDER BY id")
        return [{"model": r["id"], "status": r.get("research_status") or "never",
                 "note": (r.get("research_note") or "")[:120], "served_now": r["id"] in served}
                for r in rows if (r.get("research_status") or "never") in ("never", "failed")
                and r.get("enabled", 1) and r.get("source") != "openrouter_api"]

    @eng._add("research_status", "Models in the registry that were never researched (or whose "
              "research failed), whether each is served right now, and whether research can run "
              "(the research agent's prerequisites).", "read")
    async def research_status(ctx: Ctx, a: dict):
        svc = ctx.svc
        ready, why = (svc.research.prerequisites() if getattr(svc, "research", None)
                      else (False, "research agent not initialized"))
        todo = _unresearched(svc)
        return {"ready": ready, "reason": why, "count": len(todo), "models": todo[:60]}

    def _research_check(a, ctx):
        svc = ctx.svc
        if getattr(svc, "research", None) is None:
            return "the research agent is not running"
        ready, why = svc.research.prerequisites()
        if not ready:
            return f"research can't run right now: {why}"
        if not a.get("models") and not a.get("all_unresearched"):
            return "name models, or all_unresearched=true"
        return ""

    @eng._add("research_models", "Queue model research (the research agent searches the web "
              "and records benchmarks, strengths and tags): the named models, or every model "
              "never researched / failed that is served right now (all_unresearched).", "admin",
              {"models": {"type": "array", "max_items": 40},
               "all_unresearched": {"type": "boolean"}}, (),
              summary=lambda a: "research " + (", ".join(map(str, a.get("models") or []))
                                               or "every unresearched served model"),
              check=_research_check,
              preview=lambda a, ctx: {"models": [str(m) for m in a.get("models") or []]
                                      or [m["model"] for m in _unresearched(ctx.svc)
                                          if m["served_now"]]})
    async def research_models(ctx: Ctx, a: dict):
        svc = ctx.svc
        models = [str(m) for m in a.get("models") or []] or [
            m["model"] for m in _unresearched(svc) if m["served_now"]]
        queued, already = [], []
        for m in models:
            (queued if svc.research.enqueue(m) else already).append(m)
        return {"result": {"queued": queued, "already_queued": already,
                           "where": "Model Registry tab (research status per model)"},
                "changed": [f"research queued: {', '.join(queued) or 'none'}"]}

    # ---- performance ----------------------------------------------------------------
    @eng._add("performance_report", "How the router is performing over the last `hours` "
              "(default 24): requests and errors per persona, speed per model (tokens/s, time "
              "to first token, wall time), backend health, tool failures, the performance "
              "advisor's findings and brain metrics when available. Use it to answer 'how is "
              "performance' and to recommend changes.", "read", {"hours": {"type": "number"}})
    async def performance_report(ctx: Ctx, a: dict):
        return await perf_report(eng, float(a.get("hours") or 24))

    # ---- the history file (history_ask.py, v0.181.432): for an admin only --------------
    from . import history_ask as HA

    def _history_args(a: dict) -> dict:
        return {"compare": "before" if a.get("compare") else "", "q": a.get("question"),
                **{k: v for k, v in a.items() if k not in ("question", "compare")}}

    def _history_check(a: dict, ctx: Ctx) -> str:
        if ctx.projects or "admin" not in (ctx.scopes or []):
            return HA.NOT_YOU
        try:
            HA.parse(_history_args(a), HA.day_of(ctx.svc.history.clock()))
        except HA.Bad as e:
            return str(e)
        return ""

    @eng._add("history", "Look back over weeks and months of model calls (the history file; for an admin). "
              "question: cache = does the prompt cache work, tokens = what used up the week, sprint = what "
              "did a sprint cost, speed = is a model getting slower, errors = what fails. Period: days (0 = "
              "all there is), or from and to (YYYY-MM-DD). by = how to group. compare = also the same number "
              "of days right before, or give before_from and before_to. conn, model, persona, client, "
              "project, sprint, role: only this one, by its exact name. null means not known, never 0; "
              "pass the notes on. The same with charts: Monitor, History.", "read",
              {"question": {"type": "string", "enum": list(HA.QUESTIONS)}, "days": {"type": "number"},
               "by": {"type": "string", "enum": list(HA.GROUPS)}, "compare": {"type": "boolean"},
               **{k: {"type": "string", "max": 10} for k in ("from", "to", "before_from", "before_to")},
               **{k: {"type": "string", "max": 200} for k in HA.FILTERS}}, ("question",),
              check=_history_check)
    async def history(ctx: Ctx, a: dict):
        import asyncio
        try:
            return HA.short(await asyncio.to_thread(HA.answer, ctx.svc, _history_args(a)))
        except HA.NotNow as e:
            raise ChatError(str(e), "not_now", 503) from None

    # ---- recall: the work that passed before -------------------------------------------
    @eng._add("find_similar_work", "Search the recall index: requests this router answered "
              "before, found by how close they are to `query` (recall.py). Returns what was "
              "asked, what was done about it, the tools it used, how similar it is and its "
              "`tier`: verified = the work passed a gate or a review; ok or unknown = "
              "nobody checked it; failed = it was turned down. Say so when you use work that "
              "is not verified. Use it to answer 'have we done this before' and 'how did we "
              "do it last time'. Empty when the index is not built or nothing is similar "
              "enough.", "read",
              {"query": {"type": "string", "max": 4000},
               "top_k": {"type": "number"},
               "min_similarity": {"type": "number"},
               "tags": {"type": "array", "max_items": 8}},
              ("query",))
    async def find_similar_work(ctx: Ctx, a: dict):
        from . import recall
        st = recall.status(ctx.svc)
        hits = await recall.search(ctx.svc, str(a.get("query") or ""),
                                   top_k=int(a.get("top_k") or 0),
                                   min_similarity=a.get("min_similarity"),
                                   tags=[t for t in (a.get("tags") or []) if t])
        return {"indexed": st["entries"], "hits": hits,
                "note": "" if hits else ("the recall index is empty — build it under Logs → "
                                         "Training → Recall" if not st["entries"] else
                                         "nothing similar enough in the index")}

    # ---- the chat's own backend -------------------------------------------------------
    @eng._add("get_chat_backend", "The operator chat's own model chain (which backend and model "
              "answer this chat; never a persona) and the backends/models it could use.", "read")
    async def get_chat_backend(ctx: Ctx, a: dict):
        return chat_backend_view(eng)

    def _chat_routes_check(a, ctx):
        return chat_routes_problem(ctx.svc, a.get("routes"))

    @eng._add("set_chat_backend", "Set the operator chat's own model chain: routes = ordered "
              "[{backend, model}] (first that answers wins; each call pinned to its backend; "
              "the budget gate still applies). [] = the built-in chain (Claude Sonnet, GPT-6.1 "
              "Sol, local Qwen). Saved in config.yaml (operator_chat.routes).", "router_config",
              {"routes": {"type": "array", "max_items": 6}}, ("routes",),
              summary=lambda a: "chat backend: " + (", ".join(
                  f"{r.get('model')}@{r.get('backend')}" for r in a.get("routes") or []
                  if isinstance(r, dict)) or "built-in chain"),
              check=_chat_routes_check,
              preview=lambda a, ctx: {"now": chat_backend_view(eng)["chain"],
                                      "after": [f"{r['model']}@{r['backend']}" for r in a["routes"]]
                                      or ["built-in chain"]})
    async def set_chat_backend(ctx: Ctx, a: dict):
        routes = await apply_chat_routes(eng, a["routes"], f"operator chat ({ctx.actor})")
        return {"result": {"chain": chat_backend_view(eng)["chain"]},
                "changed": ["chat backend: " + (", ".join(f"{r['model']}@{r['backend']}"
                                                          for r in routes) or "built-in chain")]}


# ---------------------------------------------------------------------------- chat backend

def chat_routes_problem(svc, routes: Any) -> str:
    if not isinstance(routes, list):
        return "routes are [{backend, model}] (an empty list = the built-in chain)"
    bmap = route_resolve.backends(svc)
    for r in routes:
        if not isinstance(r, dict) or not r.get("backend") or not r.get("model"):
            return "routes are [{backend, model}] (an empty list = the built-in chain)"
        if r["backend"] not in bmap:
            return f"no backend named {r['backend']!r}"
        if r["model"] not in bmap[r["backend"]]["models"]:
            return f"{r['backend']} does not serve {r['model']} (get_chat_backend lists them)"
    return ""


async def apply_chat_routes(eng, routes: list, source: str) -> list:
    """Save operator_chat.routes (validated, versioned in Config history)."""
    why = chat_routes_problem(eng.svc, routes)
    if why:
        raise ChatError(why)
    clean = [{"backend": r["backend"], "model": r["model"]} for r in routes]
    new, _, _ = plan_config(eng.svc, {"operator_chat.routes": clean})
    await configops.apply_raw(eng.svc, new, source=source)
    eng.svc.db.log_event("info", "chat", f"chat backend set by {source}: "
                         + (", ".join(f"{r['model']}@{r['backend']}" for r in clean)
                            or "built-in chain"))
    return clean


# ---------------------------------------------------------------------------- views

def chat_backend_view(eng) -> dict:
    svc = eng.svc
    bmap = route_resolve.backends(svc)
    chain = eng.chat_routes()
    configured = bool(svc.config_store.config.operator_chat.routes)
    return {"source": "operator_chat.routes" if configured else "built-in chain "
            f"({', '.join(PERSONA_CHAIN)})",
            "chain": [f"{m}@{b}" + ("" if (bmap.get(b) or {}).get("enabled", False) else " (backend off)")
                      for b, m in chain],
            "available": {n: {"family": route_resolve.FAMILY_LABEL.get(b["family"], b["family"]),
                              "enabled": b["enabled"], "healthy": b["healthy"],
                              "models": b["models"][:40]}
                          for n, b in bmap.items()}}


def _pct(vals: list, q: float) -> Optional[float]:
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    return round(vals[min(len(vals) - 1, int(q * (len(vals) - 1) + 0.5))], 1)


async def perf_report(eng, hours: float) -> dict:
    svc = eng.svc
    hours = max(0.1, min(720.0, hours))
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    out: dict = {"hours": hours}
    reqs = svc.db.query("SELECT persona, status, outcome, duration_ms FROM request_log "
                        "WHERE ts >= ?", (since,))
    by: dict = {}
    for r in reqs:
        d = by.setdefault(r.get("persona") or "(no persona)", {"n": 0, "errors": 0, "ms": []})
        d["n"] += 1
        d["errors"] += int((r.get("status") or "ok") != "ok" or
                           (r.get("outcome") or "ok") not in ("ok", None, ""))
        d["ms"].append(r.get("duration_ms"))
    out["requests"] = {"total": len(reqs), "by_persona": sorted(
        [{"persona": k, "requests": v["n"], "errors": v["errors"],
          "p50_s": (_pct(v["ms"], .5) or 0) / 1000, "p95_s": (_pct(v["ms"], .95) or 0) / 1000}
         for k, v in by.items()], key=lambda x: -x["requests"])[:15]}
    try:
        samples = svc.db.query("SELECT model, backend, decode_tps, prefill_tps, ttft_ms, wall_ms, "
                               "prompt_tokens, completion_tokens FROM perf_samples WHERE ts >= ?",
                               (since,))
    except Exception:                                            # noqa: BLE001
        samples = []
    pm: dict = {}
    for s in samples:
        d = pm.setdefault(f"{s.get('model')}@{s.get('backend')}",
                          {"n": 0, "dec": [], "pre": [], "ttft": [], "wall": [], "pt": []})
        d["n"] += 1
        d["dec"].append(s.get("decode_tps"))
        d["pre"].append(s.get("prefill_tps"))
        d["ttft"].append(s.get("ttft_ms"))
        d["wall"].append(s.get("wall_ms"))
        d["pt"].append(s.get("prompt_tokens"))
    out["models"] = sorted([{"model": k, "calls": v["n"], "decode_tps_p50": _pct(v["dec"], .5),
                             "prefill_tps_p50": _pct(v["pre"], .5),
                             "ttft_s_p50": round((_pct(v["ttft"], .5) or 0) / 1000, 1),
                             "ttft_s_p95": round((_pct(v["ttft"], .95) or 0) / 1000, 1),
                             "wall_s_p95": round((_pct(v["wall"], .95) or 0) / 1000, 1),
                             "prompt_tokens_p95": _pct(v["pt"], .95)}
                            for k, v in pm.items()], key=lambda x: -x["calls"])[:15]
    out["backends"] = [{"name": b.get("name"), "enabled": b.get("enabled", True),
                        "healthy": b.get("healthy"), "last_error": (b.get("last_error") or "")[:120],
                        "busy": b.get("busy")} for b in svc.pool.backend_status()]
    try:
        tf = svc.db.query("SELECT server, tool, COUNT(*) AS n, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) "
                          "AS failed FROM tool_call_log WHERE ts >= ? GROUP BY server, tool "
                          "ORDER BY failed DESC LIMIT 10", (since,))
        out["tools"] = [t for t in tf if t.get("failed")]
    except Exception:                                            # noqa: BLE001
        out["tools"] = []
    try:
        ge = svc.db.query("SELECT guardrail_events FROM request_log WHERE ts >= ? AND "
                          "guardrail_events LIKE '%round cap%'", (since,))
        out["tool_round_cap_hits"] = len(ge)
    except Exception:                                            # noqa: BLE001
        pass
    for key, path, q in (("advisor", "/admin/api/perf/advisor", None),
                         ("brain", "/admin/api/brain/metrics", {"hours": hours})):
        try:
            status, data = await admin_request(eng, "GET", path, q)
            if status < 400:
                out[key] = data
        except Exception:                                        # noqa: BLE001
            pass
    if "brain" not in out:
        out["brain"] = "brain calls are not recorded in this version"
    return out
