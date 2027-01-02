"""v0.181.295: every router setting can be changed in the GUI.

The owner's rule: every config.yaml field needs a UI control AND an entry in
the allow-list of the handler that page saves through. This file walks every
AppConfig field (nested models, list items as ``[]``, dict-of-model values as
``{}``) and checks each against an explicit OWNERS table:

* every field has an owner, or is on EXEMPT (by design) or KNOWN_GAPS (with a
  reason). A field added to config.py without an owner fails
  test_every_field_has_an_owner.
* handler side, behavioural: one POST per owner with EVERY owned field set to
  a value other than the current one, then each must have landed in
  config_store.raw (a silent drop, a missing allow-list entry or a wrong key
  fails). Owners whose handler needs an operator session or the unlocked
  secret store are checked statically against the handler's own key list.
* page side, static: the keys the page's save call sends, read out of the
  code between two anchors in the page; each owned field's name must be among
  them. A JSON editor that posts the whole list (backends, budget rules ...)
  covers every leaf under it.
"""

from __future__ import annotations

import importlib
import inspect
import pathlib
import re
import types
import typing
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional

import pytest
from pydantic import BaseModel

from foundry_router.config import AppConfig

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"
_PAGES: dict[str, str] = {}


def _page(name: str) -> str:
    if name not in _PAGES:
        _PAGES[name] = (STATIC / name).read_text(encoding="utf-8")
    return _PAGES[name]


# --------------------------------------------------------------------------- fields

@dataclass
class Leaf:
    path: str              # "agent_brain.api_key", "mcp_servers[].url", "queue.classes{}.wait_factor"
    annotation: Any
    finfo: Any
    model_default: Any


def _unwrap(t):
    if typing.get_origin(t) in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(t) if a is not type(None)]
        if len(args) == 1:
            return _unwrap(args[0])
    return t


def _is_model(t) -> bool:
    return isinstance(t, type) and issubclass(t, BaseModel)


def walk(model=AppConfig, prefix: str = "") -> list[Leaf]:
    out = []
    for name, f in model.model_fields.items():
        t = _unwrap(f.annotation)
        p = prefix + name
        origin = typing.get_origin(t)
        if _is_model(t):
            out += walk(t, p + ".")
            continue
        if origin is list and typing.get_args(t) and _is_model(_unwrap(typing.get_args(t)[0])):
            out += walk(_unwrap(typing.get_args(t)[0]), p + "[].")
            continue
        if origin is dict and len(typing.get_args(t)) == 2 and _is_model(_unwrap(typing.get_args(t)[1])):
            out += walk(_unwrap(typing.get_args(t)[1]), p + "{}.")
            continue
        default = f.default_factory() if f.default_factory is not None else f.default
        out.append(Leaf(p, f.annotation, f, default))
    return out


LEAVES = walk()
BY_PATH = {x.path: x for x in LEAVES}


# --------------------------------------------------------------------------- exemptions

# By design: not a GUI setting. Reason per entry.
EXEMPT = {
    "alerts.ways[].webhook_token": "typed on the page as `secret`, kept in provider-keys.env "
                                   "(test_alert_ways_v407.py)",
    "config_version": "migration stamp written by the loader",
    "server.host": "the container's bind address; set by compose / env, a UI change would break the published port",
    "server.port": "the container's bind port; set by compose / env, a UI change would break the published port",
    "clients[].key": "made by New key (rotate); the legacy ${VAR} form, never typed into a page",
    "clients[].key_hash": "made by New key (rotate): the hash of the key shown once",
    "clients[].key_hint": "made by New key (rotate): the last characters of the key shown once",
    "clients[].created": "stamped when the key is made or rotated",
    "agents[].kind": "single-value Literal ('hermes')",
    "registry.research.search.url_param": "unused half of the shared ResearchToolRef: research_agent reads only query_param for search",
    "registry.research.fetch.query_param": "unused half of the shared ResearchToolRef: research_agent reads only url_param for fetch",
}

# Real gaps that this release could not close. A gap that gets fixed must leave
# this list (test_known_gaps_are_still_gaps), so the list stays honest.
KNOWN_GAPS: dict = {}


# --------------------------------------------------------------------------- owners

@dataclass
class Region:
    page: str
    start: str
    end: Optional[str] = None      # None: the next `window` characters
    window: int = 1500


@dataclass
class Owner:
    key: str                                   # a field path, or the prefix of a group of them
    route: tuple                               # (method, path)
    regions: list = field(default_factory=list)
    page_keys: bool = True                     # False: a JSON editor posts the whole object / list
    attr_keys: tuple = ()                      # data-* attributes whose values are keys (data-qf)
    page_rx: tuple = ()                        # more patterns of a key within the regions
    static: Optional[Callable[[], str]] = None # handler source / key list, for owners not POSTed here
    body: Optional[Callable[[dict, dict], Any]] = None   # (values by relative path, ctx) -> body
    read: Optional[Callable[[dict], dict]] = None         # raw -> the object the fields land in
    pre: tuple = ()                            # requests sent first: ((method, path, body), ...)
    static_only: dict = field(default_factory=dict)       # leaf -> reason it is checked statically
    admin_key: bool = False                    # v0.181.357: strict admin (an admin-scoped key sent)


def _uconn(ctx: dict, paid: bool) -> str:
    """A connection to give a user: one of its own, or one that is paid per call and has a price."""
    if paid:
        ctx["svc"].registry.db.execute("INSERT OR REPLACE INTO models (id, display_name, cost_per_1k_input, "
                                       "cost_per_1k_output) VALUES ('dear', 'dear', 0.001, 0.002)")
    b = {"name": "gui-paid", "type": "openai-compatible", "url": "https://api.example.com/v1",
         "models": ["dear"]} if paid else {
        "name": "gui-parity", "type": "openai-compatible", "url": "http://192.0.2.9", "flavor": "llamacpp"}
    ctx["svc"].config_store.save(lambda raw: raw["backend_pool"]["internal"].update(backends=[b]))
    return b["name"]


def _nest(values: dict) -> dict:
    out: dict = {}
    for rel, v in values.items():
        cur = out
        parts = rel.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = v
    return out


def _src(*objs) -> Callable[[], str]:
    def get():
        parts = []
        for o in objs:
            parts.append(" ".join(repr(x) for x in o) if isinstance(o, (tuple, list, set, dict))
                         else inspect.getsource(o))
        return "\n".join(parts)
    return get


def _helper_policy_src():
    from foundry_router import control_api
    return " ".join(repr(x) for x in control_api.HELPER_POLICY_FIELDS)


def _secrets_src():
    from foundry_router import secrets_api
    return " ".join(repr(x) for x in secrets_api.SETTINGS)


def _machines_src():
    from foundry_router import machines
    return inspect.getsource(machines.machine_settings)


def _operator_chat_src():
    from foundry_router import chat_api, chat_router_tools
    return inspect.getsource(chat_api.put_settings) + inspect.getsource(chat_router_tools.apply_chat_routes)


def _owner_tools_src():
    from foundry_router import chat_api
    return inspect.getsource(chat_api.owner_settings)


def _owner_watch_src():
    # the handler takes exactly the model's fields (owner_watch.save); that each one lands is
    # test_owner_watch_v418.test_the_page_saves_every_setting_and_shows_it_again
    from foundry_router import owner_watch
    from foundry_router.config import OwnerWatchProject
    assert "OwnerWatchProject.model_fields" in inspect.getsource(owner_watch.save)
    routes = typing.get_args(OwnerWatchProject.model_fields["routes"].annotation)[0]
    return " ".join(repr(k) for m in (OwnerWatchProject, routes) for k in m.model_fields)


def _owner_jobs_src():
    # the same for the big jobs (owner_jobs.save): each one lands is test_owner_jobs_v430o
    from foundry_router import owner_jobs
    from foundry_router.config import OwnerJobsProject
    assert "_as_it_would_be(" in inspect.getsource(owner_jobs.save)
    assert "OwnerJobsProject.model_fields" in inspect.getsource(owner_jobs._as_it_would_be)
    pick = OwnerJobsProject.model_fields["reader"].annotation
    routes = typing.get_args(pick.model_fields["routes"].annotation)[0]
    return " ".join(repr(k) for m in (OwnerJobsProject, pick, routes) for k in m.model_fields)


def _nightly_src():
    from foundry_router import nightly_api
    return " ".join(repr(k) for k in nightly_api.SETTABLE)


def _client_auth_src():
    from foundry_router.ui import setup_routes
    return inspect.getsource(setup_routes.set_client_auth)


def _first(lst, **match):
    for x in lst or []:
        if isinstance(x, dict) and all(x.get(k) == v for k, v in match.items()):
            return x
    raise AssertionError(f"no entry {match} in {lst!r}")


def _profile_id():
    from foundry_router import profiles
    return next(iter(profiles.PROFILES))


I = "index.html"
OWNERS = [
    Owner("server", ("POST", "/admin/api/config/server"), [
        Region(I, '$("#srv-cors-save").onclick', '$("#nc-preset").onchange'),
        Region(I, '$("#save-global").onclick', '$("#cc-save").onclick')]),
    Owner("agent_brain", ("POST", "/admin/api/config/brain"), [
        Region(I, '$("#save-routing").onclick', '$("#cc-save").onclick')]),
    Owner("backend_pool", ("POST", "/admin/api/config/pool"), [
        Region(I, '$("#save-pool").onclick', '$("#save-routing").onclick')]),
    Owner("backend_pool.mode", ("POST", "/admin/api/config/pool_mode"), [
        Region(I, '$("#save-mode").onclick', '$("#save-pool").onclick')]),
    Owner("backend_pool.request_timeout_seconds", ("POST", "/admin/api/config/backend-timeout"), [
        Region(I, '$("#save-rto").onclick', "/* ---------------------------------------------------------------- models -- */")]),
    Owner("backend_pool.internal.backends[]", ("POST", "/admin/api/config/backends"), [
        Region(I, '$("#save-backends").onclick', '$("#save-mode").onclick')], page_keys=False,
        # `belongs_to` on a second connection, one with a subscription: only that can be one person's own
        body=lambda v, c: [{k: x for k, x in v.items() if k != "belongs_to"},
                           {"name": "gui-plan", "type": "anthropic-compatible", "url": "http://127.0.0.1:8",
                            "belongs_to": v["belongs_to"]}],
        read=lambda raw: {**raw["backend_pool"]["internal"]["backends"][0], **{
            k: b[k] for b in raw["backend_pool"]["internal"]["backends"][1:] for k in ("belongs_to",) if k in b}}),
    Owner("guardrails", ("POST", "/admin/api/config/guardrails"), [
        Region(I, '$("#g-save").onclick', "await renderTurnAssistCard();")]),
    Owner("meridian", ("POST", "/admin/api/config/meridian"), [
        Region(I, '$("#m-save").onclick', '$("#g-save").onclick'),
        Region(I, '$("#mer-auth-save").onclick', '$("#save-backends").onclick')]),
    Owner("subscription_usage", ("POST", "/admin/api/config/subscription_usage"), [
        Region(I, "function bindSubUsageCard()", '$("#su-refresh").onclick')]),
    Owner("usage_guard", ("PUT", "/admin/api/usage-guard"), [
        Region(I, "const UG_FIELDS = [", "function usageFoundHtml("),
        Region(I, "function usageGuardCard(", "// The places alerts go to (alert_ways.py)")],
        # the controls are written by box("key", ...), from the UG_FIELDS table and as data-ug="key"
        page_rx=(r'(?:box\(|^ *\[)"([a-z_]+)"',), attr_keys=("data-ug",)),
    Owner("helper_policy", ("PUT", "/control/api/helpers/policy"), [
        Region("control.html", '$("#hp-save").onclick', 'api("helpers/policy", {method: "PUT"')],
        static=_helper_policy_src),
    Owner("registry.openrouter_poll_hours", ("POST", "/admin/api/config/registry"), [
        Region(I, '$("#or-poll-save").onclick', 'if ($("#or-add"))')]),
    Owner("registry.research", ("POST", "/admin/api/config/research"), [
        Region(I, '$("#re-save").onclick', '$("#re-test").onclick')]),
    Owner("mcp_servers[]", ("POST", "/admin/api/mcp_servers"), [
        Region(I, '$("#mcp-add").onclick', 'a[data-cleartoken]')],
        read=lambda raw: _first(raw["mcp_servers"], name="gui-parity")),
    Owner("mcp_servers[].enabled", ("POST", "/admin/api/mcp_servers/toggle"), [
        Region(I, 'run(api("mcp_servers/toggle"', window=200)],
        pre=(("POST", "/admin/api/mcp_servers", {"name": "gui-parity", "url": "http://127.0.0.1:9/mcp"}),),
        body=lambda v, c: {"name": "gui-parity", **v},
        read=lambda raw: _first(raw["mcp_servers"], name="gui-parity")),
    Owner("tool_sync", ("POST", "/admin/api/config/tool_sync"), [
        Region(I, '$("#ts-save").onclick', window=300)]),
    Owner("semantic_cache", ("POST", "/admin/api/config/semantic_cache"), [
        Region(I, '$("#sc-save").onclick', '$("#sc-test").onclick')]),
    Owner("turn_assist", ("POST", "/admin/api/config/turn_assist"), [
        Region(I, '$("#ta-save").onclick', '$("#ta-reset").onclick')]),
    Owner("data_retention", ("POST", "/admin/api/config/data_retention"), [
        Region(I, '$("#st-save").onclick', "// Logs -> Storage (v0.181.411"),
        Region(I, '$("#dx-save").onclick', "bindOpsCards();")]),
    Owner("history", ("POST", "/admin/api/config/history"), [
        Region(I, '$("#hf-save").onclick', "// Configuration operations (configops.py)")]),
    Owner("backups", ("POST", "/admin/api/backup/nightly/settings"), [
        Region(I, 'on("#nb-save"', 'on("#nb-spset"')], static=_nightly_src,
        static_only={"enabled": "needs a stored password first (test_nightly_v429m.py switches it on)"}),
    Owner("storage", ("POST", "/admin/api/config/storage"), [
        # two save buttons: the clean-ups' (v0.181.414), and the alerts and limits'
        Region(I, '$("#ds-psave").onclick = () => {', '$("#ds-save").onclick = () => {'),
        Region(I, 'keepTyped(i => !_dsOfBase(i) && !["ds-pics", "ds-pdays"].includes(i.id));', "async function tabData()")]),
    Owner("mcp_aggregator", ("POST", "/admin/api/mcp-aggregator"), [
        Region(I, '$("#save-agg").onclick', '$("#restart-foundry").onclick')]),
    Owner("agents[]", ("POST", "/admin/api/agents"), [
        Region(I, '$("#ag-save").onclick', '$("#ag-clear").onclick')],
        read=lambda raw: _first(raw["agents"], name="gui-parity")),
    Owner("logging", ("POST", "/admin/api/config/logging"), [
        Region(I, '$("#dev-setlevel-save").onclick', '$("#dev-level").onchange')]),
    Owner("clients[]", ("PATCH", "/admin/api/setup/clients/gui-parity"), [
        Region(I, '$("#nc-create").onclick', 'document.querySelectorAll("[data-rotate]")'),
        Region(I, '$("#ed-save", body).onclick', 'const rc = $("#rej-clear");')],
        pre=(("POST", "/admin/api/setup/clients", {"name": "gui-parity", "scopes": ["inference"]}),
             ("POST", "/admin/api/users", {"name": "gui-owner", "role": "user"})),
        body=lambda v, c: {k: x for k, x in v.items() if k != "name"},
        read=lambda raw: _first(raw["clients"], name="gui-parity")),
    Owner("client_auth", ("POST", "/admin/api/setup/client_auth"), [
        Region(I, '$("#ca-save").onclick', '$("#nc-preset").onchange')],
        static_only={"protect_admin": "switching it on needs an admin key in the request "
                                      "(the lock-out guard), checked in the handler source"}),
    Owner("secrets", ("POST", "/admin/api/secrets/settings"), [
        Region(I, '$("#sx-save").onclick', window=500)], static=_secrets_src),
    Owner("machines", ("POST", "/admin/api/machines/settings"), [
        Region(I, '$("#mc-save").onclick', window=300),
        Region(I, '$("#mc-userkeys").onchange', window=500)], static=_machines_src),
    Owner("setup", ("POST", "/admin/api/setup/wizard"), [
        Region("setup.html", 'api("setup/wizard", {method: "POST"', window=120)]),
    Owner("media", ("POST", "/admin/api/config/media"), [
        Region(I, "function bindMediaCard()", 'const audioRow = $("#md-audio-row");')]),
    Owner("persona_profiles", ("POST", "/admin/api/config/persona_profiles"), [
        Region(I, "window.setProfileAtStart", "window.applyProfile")],
        read=lambda raw: raw),
    Owner("budgets", ("POST", "/admin/api/config/budgets"), [
        Region(I, "window.saveBudgetRules", "// Image jobs (media.py)")]),
    Owner("budgets.rules[]", ("POST", "/admin/api/config/budgets"), [
        Region(I, 'id="bg-rules" data-jform="budgetRules"', window=200)], page_keys=False,
        body=lambda v, c: {"rules": [v]}, read=lambda raw: raw["budgets"]["rules"][0]),
    Owner("training_capture", ("POST", "/admin/api/training/capture"), [
        Region(I, '$("#cap-save").onclick', 'if ($("#cap-compact"))'),
        Region(I, 'if ($("#arc-save"))', 'if ($("#arc-test"))'),
        Region(I, 'if ($("#prep-save"))', 'if ($("#prep-run"))'),
        Region(I, 'if ($("#sweep-save"))', 'if ($("#sweep-run"))')]),
    Owner("a2a", ("POST", "/admin/api/a2a"), [
        Region(I, '$("#a2a-save").onclick', '$("#a2a-test").onclick')]),
    Owner("a2a.agents[]", ("POST", "/admin/api/a2a"), [
        Region(I, 'id="a2a-agents" data-jform="a2aAgents"', window=200)], page_keys=False,
        body=lambda v, c: {"agents": [v]}, read=lambda raw: raw["a2a"]["agents"][0]),
    Owner("code_checks", ("POST", "/admin/api/code-checks"), [
        Region(I, '$("#cc-save").onclick', '$("#cc-test").onclick')]),
    Owner("code_checks.rules[]", ("POST", "/admin/api/code-checks"), [
        Region(I, 'id="cc-rules" data-jform="codeChecks"', window=200)], page_keys=False,
        body=lambda v, c: {"enabled": False, "rules": [v]}, read=lambda raw: raw["code_checks"]["rules"][0]),
    Owner("recall", ("POST", "/admin/api/config/recall"), [
        Region(I, 'if ($("#rc-save"))', 'if ($("#rc-build"))')]),
    Owner("lessons", ("POST", "/admin/api/config/lessons"), [
        Region(I, 'if ($("#ls-save"))', 'if ($("#ls-mine"))')]),
    Owner("evals", ("POST", "/admin/api/config/evals"), [
        Region(I, '$("#ev-timeout-save").onclick', window=700)]),
    Owner("bench", ("POST", "/admin/api/config/bench"), [
        Region(I, 'api("config/bench", {method: "POST", body: {parallel_runs', window=300),
        Region(I, '$("#ld-save").onclick', 'loadLadder(); }'),
        Region(I, 'if ($("#useful-save"))', 'if ($("#bench-heldrule"))')]),
    Owner("perf", ("POST", "/admin/api/config/perf"), [
        Region(I, 'await api("config/perf", {method: "POST"', window=300)]),
    Owner("health", ("POST", "/admin/api/config/health"), [
        Region(I, "window.saveHealthSettings", "window.resetBreaker")]),
    Owner("operator_chat", ("PUT", "/control/api/chat/settings"), [
        Region("automation.html", "$(\"[data-save-auto]\", d).onclick", window=500),
        Region("automation.html", "$$(\"[data-cb-be]\", box)", window=300)], static=_operator_chat_src),
    # v0.181.382 the Owner door (owner_door.py): Automation -> Chat -> Owner
    Owner("owner_tools", ("PUT", "/control/api/chat/owner/settings"), [
        Region("automation.html", "$(\"[data-save-owner]\", d).onclick", window=400)],
        static=_owner_tools_src),
    # v0.181.418 the Owner that watches (owner_watch.py): Automation -> Status -> Log and settings
    Owner("owner_watch.projects{}", ("PUT", "/control/api/owner-watch/settings"), [
        Region("owner_watch.js", "W.body = (form, routes) =>", "let seq = 0"),
        Region("owner_watch.js", "routes.push({backend, model})", window=60)],
        page_rx=(r'"([a-z_]+)"',), static=_owner_watch_src),
    # v0.181.434 its big jobs (owner_jobs.py): the card -> Big jobs -> Settings
    Owner("owner_watch.jobs{}", ("PUT", "/control/api/owner-watch/jobs/settings"), [
        Region("owner_jobs.js", "J.body = (form, routes) =>", "J.topHtml ="),
        Region("owner_jobs.js", "mine.push({backend, model})", window=60)],
        page_rx=(r'"([a-z_]+)"',), static=_owner_jobs_src),
    Owner("alerts", ("PUT", "/admin/api/alerts/settings"), [
        Region(I, '$("#al-save").onclick', '$("#al-test").onclick')]),
    # v0.181.407: the places; the token is typed as `secret` and lands in provider-keys.env
    Owner("alerts.ways[]", ("PUT", "/admin/api/alerts/settings"), [
        Region(I, "function alertWaysBody()", "async function tabAlerts(")],
        page_rx=(r'"([a-z_]+)"',),
        body=lambda v, c: {"ways": [{"name": "gui", "kind": "email", **v}]},
        read=lambda raw: raw["alerts"]["ways"][0]),
    Owner("queue", ("POST", "/admin/api/setup/queue"), [
        Region(I, 'run(api("setup/queue", {method: "POST"', window=300)]),
    Owner("queue.classes{}", ("POST", "/admin/api/setup/queue"), [
        Region(I, 'document.querySelectorAll("input[data-qc]")', 'run(api("setup/queue"')],
        attr_keys=("data-qf",),
        body=lambda v, c: {"classes": {"B": v}}, read=lambda raw: raw["queue"]["classes"]["B"]),
    # v0.181.309 Access → Agent assignments (agent_leases.py)
    Owner("agent_leases", ("POST", "/admin/api/config/agent_leases"), [
        Region(I, '$("#aa-save").onclick', window=1400)],
        body=lambda v, c: {**_nest(v), "confirm_zero": True}),
    Owner("agent_leases.groups[]", ("POST", "/admin/api/config/agent_leases"), [
        Region(I, '$("#aa-save").onclick', window=1400)],
        body=lambda v, c: {"groups": [v]}, read=lambda raw: raw["agent_leases"]["groups"][0]),
    Owner("agent_leases.assignments[]", ("POST", "/admin/api/config/agent_leases"), [
        Region(I, '$("#aa-save").onclick', window=1400)],
        body=lambda v, c: {"groups": [{"name": v["group"], "backends": []}], "assignments": [v]},
        read=lambda raw: raw["agent_leases"]["assignments"][0]),
    # v0.181.320: a row is for a project or for a user (one of them): the user field is sent
    # in a row of its own, for a user made first
    Owner("agent_leases.assignments[].user", ("POST", "/admin/api/config/agent_leases"), [
        Region(I, '$("#aa-save").onclick', window=1400)],
        pre=(("POST", "/admin/api/users", {"name": "guiparity", "role": "user",
                                            "password": "correct horse battery"}),),
        body=lambda v, c: {"groups": [{"name": "gui-parity", "backends": []}],
                           "assignments": [{"user": v["user"], "group": "gui-parity",
                                            "count": 1}]},
        read=lambda raw: raw["agent_leases"]["assignments"][0]),
    # v0.181.426 Access → Users → "What each user may use" (user_access_api.py): the numbers of a
    # user's row for one connection, on a grant's own save
    *(Owner(f"agent_leases.assignments[].{k}", ("POST", "/admin/api/config/user_access"), [
        Region(I, "function _accessWire(", "// v0.181.316 (owners.py)")],
        pre=(("POST", "/admin/api/users", {"name": "guiparity", "role": "user",
                                            "password": "correct horse battery"}),),
        body=lambda v, c, k=k: {"user": "guiparity", "connection": _uconn(c, "usd" in k),
                                **({"max_usd_day": 5} if "usd" in k else {}), **({k: v[k]} if k != "connection" else {})},
        read=lambda raw: raw["agent_leases"]["assignments"][0])
      for k in ("connection", "models", "max_calls_day", "max_tokens_day", "max_usd_day", "max_usd_month")),
    # v0.181.332 Access → Git servers (git_servers.py): the alert thresholds (+ mirrors, .333)
    Owner("git_servers", ("POST", "/admin/api/config/git_servers"), [
        Region(I, '$("#gs-save", m).onclick', window=700)]),
    Owner("machine_specs", ("POST", "/admin/api/config/machine_specs"), [
        Region(I, "const MS_KINDS = {", '$("#ms-defaults").onclick')]),
    # v0.181.357 (R1) Fleet → Setup → Releases (releases.py, release_source.py): a changed GitHub
    # repository needs the name typed again (D68); R1 saves only github as the source (D67)
    Owner("releases", ("POST", "/admin/api/config/releases"), [
        Region(I, "const REL_MODES = {", '$("#rel-check-btn").onclick')],
        body=lambda v, c: {**v, "confirm_github_repo": v["release_github_repo"]},
        static_only={"release_source": "R1 saves only github (local and both answer 409 "
                                       "not_ready, D67), checked in the handler source"},
        admin_key=True),
    # v0.181.404 Overview → Update (self_update.py): switching "by itself" on needs the owner's proof
    Owner("updates", ("PUT", "/admin/api/config/updates"), [
        Region("update.js", 'const n = v.newest', 'function ask(v)')],
        page_rx=(r'data-upd="([a-z_]+)"',), admin_key=True),
    # v0.181.315 Access → Users (users.py): turning users on needs an admin user with a
    # password and the HTTPS listener, so `enabled` is checked in the handler source
    Owner("users_auth", ("POST", "/admin/api/config/users_auth"), [
        Region(I, '$("#ua-save").onclick', window=800)],
        static_only={"enabled": "turning users on needs an admin key in the page, an admin "
                                "user with a password and the HTTPS listener running, "
                                "checked in the handler source"}),
    Owner("audio", ("POST", "/admin/api/config/audio"), [
        Region(I, '$("#au-save").onclick', '}).catch(() => { audioRow.innerHTML')]),
]
OWNER_BY_KEY = {o.key: o for o in OWNERS}


def _matches(key: str, path: str) -> bool:
    return path == key or path.startswith(key + ".") or path.startswith(key + "[]") \
        or path.startswith(key + "{}")


def owner_of(path: str) -> Optional[Owner]:
    hits = [o for o in OWNERS if _matches(o.key, path)]
    return max(hits, key=lambda o: len(o.key)) if hits else None


def owned(o: Owner) -> list[Leaf]:
    return [x for x in LEAVES if owner_of(x.path) is o and x.path not in EXEMPT
            and x.path not in KNOWN_GAPS]


def rel(o: Owner, path: str) -> str:
    r = path[len(o.key):].lstrip(".")
    r = r.lstrip("[]{}.") if r.startswith(("[]", "{}")) else r
    return r or path.rsplit(".", 1)[-1]          # the owner is the field itself


# --------------------------------------------------------------------------- values

# A valid value other than the default, where the generic rule cannot pick one.
def _values(ctx: dict) -> dict:
    tmp = ctx["tmp"]
    return {
        "server.cors_origins": ["https://chat.example.com"],
        "git_servers.mirror_hosts": ["codeberg.org"],               # v0.181.333: public names
        "users_auth.allowlist": ["10.9.0.0/16"],
        # v0.181.338: turning the host name check on must keep the saving page's own name
        "users_auth.host_names": ["testserver", "router.home.lan"],
        "users_auth.keyless_personas": ["Foundry-Chat"],            # v0.181.371: one that exists
        "updates.auto_at": "05:30",                                 # v0.181.404: a time of day
        "usage_guard.gpt_daily_share_pct": 50.0,                    # v0.181.412: not set, and at least 1
        "agent_brain.routing_mode": "brain",
        "agent_brain.provider": "openrouter",
        "agent_brain.endpoint": "http://127.0.0.1:8",
        "agent_brain.keep_alive": "10m",
        "agent_brain.reasoning_effort": "high",
        "agent_brain.worker_keep_alive": "1h",
        "agent_brain.sampling_defaults": {"temperature": 0.5},
        "agent_brain.options": {"num_ctx": 8192},
        "backend_pool.mode": "litellm",
        "backend_pool.olla.url": "http://127.0.0.1:40115",
        "backend_pool.litellm.url": "http://127.0.0.1:4001",
        "backend_pool.internal.backends[].name": "gui-parity",
        "backend_pool.internal.backends[].type": "openai-compatible",
        "backend_pool.internal.backends[].url": "http://127.0.0.1:7",
        "backend_pool.internal.backends[].flavor": "llamacpp",
        "backend_pool.internal.backends[].models": ["m1"],
        "meridian.usage_credits": "last_resort",
        "registry.research.model": "research-model",
        "registry.research.extra_queries": ["{model} benchmark"],
        "mcp_servers[].name": "gui-parity",
        "mcp_servers[].url": "http://127.0.0.1:9/mcp",
        "mcp_servers[].headers": {"X-Test": "value"},
        "mcp_servers[].call_defaults": {"cpus": 2},
        "mcp_servers[].enabled": False,
        "semantic_cache.embed_url": "http://127.0.0.1:5",
        "semantic_cache.category_ttls": {"coding": 1},
        "turn_assist.defaults": {"judge_threshold": 3},
        "turn_assist.block_rules": [{"pattern": "rm -rf", "message": "no"}],
        "turn_assist.fix_rules": [{"pattern": "x", "replace": "y"}],
        "turn_assist.error_patterns": ["Traceback"],
        "data_retention.days": {"interventions": 181, "assist_turns": 91},
        "history.keep_days": 90,
        "backups.target_dir": "/gui-parity",
        "storage.free_limit_gb": {"pc:desk": 50},
        "storage.item_limits_gb": {"pc:desk|kilo/db": 12},
        "mcp_aggregator.advertise_url": "http://192.0.2.1:11435",
        "mcp_aggregator.profiles": {"music": ["acestep-music"]},
        "mcp_aggregator.base_path": "/mcp2",
        "agents[].name": "gui-parity",
        "agents[].url": "http://127.0.0.1:4",
        "agents[].timeout_seconds": 1801,
        "agents[].tool_wait_seconds": 601,
        "logging.level": "WARNING",
        "clients[].name": "gui-parity",
        "clients[].scopes": ["inference", "media"],
        "clients[].queue_class": "B",
        "clients[].media_players": True,
        "clients[].mcp_with_client_tools": "off",
        "clients[].owner": "gui-owner",          # v0.181.316: a user made by the pre step
        "client_auth.keyless_mcp_with_client_tools": "off",
        "setup.completed": False,
        "media.models": ["img-a", "img-b"],
        "media.default_model": "img-a",
        "media.draft_model": "img-b",
        "media.attachments_upload_url": "http://127.0.0.1:3/upload",
        "media.public_base_url": "https://foundry.example.com",
        "media.model_viewer_url": "https://cdn.example.com/viewer.js",
        "media.tool_notes": {"create_comic": "a note"},
        "media.core_tools": ["generate_image"],
        "media.tool_fetch_hosts": ["files.example.com"],
        "media.attachments_fetch_hosts": ["chat.example.com"],
        "media.fallback_libraries": {"coordinator": "game"},
        "persona_profiles": [_profile_id()],
        "budgets.rules[].name": "gui-parity",
        "budgets.rules[].match": {"persona": "Foundry-Chat"},
        "training_capture.archive_dir": str(tmp / "archive"),
        "training_capture.store_path": str(tmp / "capture.sqlite"),
        "training_capture.archive_type": "smb",
        "a2a.default_persona": "Foundry-Research",
        "a2a.public_url": "http://192.0.2.1:11435",
        "a2a.agents[].name": "gui-parity",
        "a2a.agents[].url": "http://127.0.0.1:2",
        "code_checks.rules[].name": "gui-parity",
        "code_checks.rules[].kind": "service",
        "code_checks.rules[].url": "http://127.0.0.1:1",
        "code_checks.rules[].languages": ["luau"],
        "recall.tiers": ["verified", "ok"],
        "bench.suite_weights": {"protocol": 2},
        "bench.ladder_thresholds": {"protocol": 60},
        "bench.local_ladders": {"Foundry-Chat": ["qwen-local"]},
        "bench.ladder_families": {"coding": ["protocol"]},
        "bench.run_groups": {"gpu0": ["b1", "b2"]},
        "bench.judge_model": "claude-haiku-5-5",
        "bench.permissive_judge_model": "gpt-5.5",
        "perf.subscription_rates": [{"match": "cliproxy*", "usd_per_call": 0.01}],
        "alerts.ways[].name": "gui-parity",
        "alerts.ways[].kind": "email",
        "alerts.ways[].webhook_url": "https://ntfy.example.com/foundry",
        "alerts.ways[].server": "smtp.example.com",
        "alerts.ways[].sender": "router@example.com",
        "alerts.ways[].to": "me@example.com",
        "alerts.ways[].classes": {"product_decision": False},
        "alerts.ways[].critical_only": False,
        "alerts.ways[].digest": True,
        "alerts.quiet_from": "21:30",
        "alerts.quiet_to": "06:30",
        "alerts.page_url": "http://192.0.2.10:11435/ui",
        "alerts.money_steps": [1.0, 2.0],
        "queue.default_class": "B",
        "agent_leases.groups[].name": "gui-parity",
        "agent_leases.assignments[].project": "gui-parity",
        "agent_leases.assignments[].user": "guiparity",
        "agent_leases.assignments[].group": "gui-parity",
        "agent_leases.assignments[].count": 3,
        "agent_leases.assignments[].low_count": 1,
        "agent_leases.assignments[].low_over_pct": 80,
        "agent_leases.assignments[].connection": "gui-parity",
        "agent_leases.assignments[].models": ["claude-sonnet-5-6"],
        "agent_leases.assignments[].max_calls_day": 30,
        "agent_leases.assignments[].max_tokens_day": 4000,
        "agent_leases.assignments[].max_usd_day": 7.0,
        "agent_leases.assignments[].max_usd_month": 70.0,
        "audio.speech_servers": {"media-gen": "Media_Gen", "other": "Other_Server"},
        "audio.speech_aliases": {"tts-1": "other"},
        "audio.default_speech": "other",
        "audio.voices": {"alloy": "warm narrator"},
        "audio.job_servers": ["Other_Server"],
        "audio.fetch_hosts": ["files.example.com"],
        # v0.181.357 (R1): shapes release_source.validate accepts
        "releases.release_github_repo": "gui-parity/foundry-router",
        "releases.release_local_url": "https://192.0.2.10:3000",
        "releases.release_local_repo": "gui-parity/foundry-router",
        "releases.release_local_fingerprint": "ab" * 32,
    }


def _bounds(finfo):
    lo = hi = None
    for m in getattr(finfo, "metadata", []) or []:
        lo = getattr(m, "ge", lo) if getattr(m, "ge", None) is not None else lo
        hi = getattr(m, "le", hi) if getattr(m, "le", None) is not None else hi
    return lo, hi


def gen(leaf: Leaf, current, overrides: dict):
    """A valid value other than `current`."""
    if leaf.path in overrides:
        return overrides[leaf.path]
    t = _unwrap(leaf.annotation)
    origin = typing.get_origin(t)
    if origin is Literal:
        return next(a for a in typing.get_args(t) if a != current)
    if t is bool:
        return not current
    lo, hi = _bounds(leaf.finfo)
    if t is int:
        n = max(5, lo or 0) if current is None else current + 1
        return current - 1 if hi is not None and n > hi else n
    if t is float:
        c = current or 0.0
        tries = [c + 0.5] if c > 1 or current is None or c == 0 else [round(c / 2 + 0.01, 4)]
        tries += [round(c + 0.05, 4), round(c - 0.05, 4)] + [float(x) for x in (lo, hi) if x is not None]
        return next(n for n in tries if n != current and (lo is None or n >= lo)
                    and (hi is None or n <= hi))
    if t is str:
        return f"gui-parity-{leaf.path.rsplit('.', 1)[-1]}"
    if origin is list:
        return ["gui-parity"]
    if t is dict or origin is dict:
        return {"gui-parity": 1}
    raise AssertionError(f"no test value for {leaf.path} ({leaf.annotation}): add it to _values")


def _dig(obj, dotted: str):
    for p in dotted.split("."):
        obj = (obj or {}).get(p) if isinstance(obj, dict) else None
    return obj


def _current(svc, leaf: Leaf):
    if "[]" in leaf.path or "{}" in leaf.path:
        return leaf.model_default
    cur = svc.config_store.config
    for p in leaf.path.split("."):
        cur = getattr(cur, p)
    return cur.model_dump() if isinstance(cur, BaseModel) else cur


# --------------------------------------------------------------------------- page keys

_KEY_RES = (re.compile(r"\b([A-Za-z_]\w*)\s*:"),                  # {key: value}
            re.compile(r"[{,]\s*([A-Za-z_]\w*)\s*(?=[,}])"),       # {key, other}
            re.compile(r"\.([A-Za-z_]\w*)\s*=(?!=)"),              # body.key = value
            re.compile(r"\[\s*[\"']([A-Za-z_]\w*)[\"']\s*\]\s*=(?!=)"))


def region_text(r: Region) -> str:
    html = _page(r.page)
    assert html.count(r.start) == 1, f"{r.page}: anchor {r.start!r} found {html.count(r.start)} times"
    i = html.index(r.start)
    if r.end is None:
        return html[i:i + r.window]
    j = html.find(r.end, i + len(r.start))
    assert j > i, f"{r.page}: end anchor {r.end!r} not found after {r.start!r}"
    assert j - i < 12000, f"{r.page}: region {r.start!r}..{r.end!r} is {j - i} chars"
    return html[i:j]


def page_keys(o: Owner) -> set:
    keys: set = set()
    for r in o.regions:
        text = region_text(r)
        for rx in _KEY_RES:
            keys |= set(rx.findall(text))
        for rx in o.page_rx:
            keys |= set(re.findall(rx, text, re.M))
    for attr in o.attr_keys:
        for r in o.regions:
            keys |= set(re.findall(attr + r'="([A-Za-z_]\w*)"', _page(r.page)))
    return keys


def static_keys(o: Owner) -> str:
    return o.static() if o.static else ""


# --------------------------------------------------------------------------- tests

def test_every_field_has_an_owner():
    """A field added to config.py without an owner (a handler + a page save call),
    an exemption or a known gap fails here."""
    missing = [x.path for x in LEAVES
               if owner_of(x.path) is None and x.path not in EXEMPT and x.path not in KNOWN_GAPS]
    assert not missing, ("router settings with no GUI owner (add a control + allow-list entry "
                         "and an OWNERS row): " + ", ".join(missing))


def test_exempt_and_known_gaps_name_real_fields():
    stale = [p for p in list(EXEMPT) + list(KNOWN_GAPS) if p not in BY_PATH]
    assert not stale, f"exempt / known-gap paths that are no longer fields: {stale}"
    assert not set(EXEMPT) & set(KNOWN_GAPS)
    assert all(r.strip() for r in list(EXEMPT.values()) + list(KNOWN_GAPS.values()))


def test_every_owner_owns_something():
    idle = [o.key for o in OWNERS if not owned(o)]
    assert not idle, f"OWNERS rows that own no field (stale): {idle}"
    assert len(OWNER_BY_KEY) == len(OWNERS), "two OWNERS rows with the same key"


def test_owner_routes_exist(app):
    have = [(m, re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", r.path) + "$"))
            for r in app.routes for m in (getattr(r, "methods", None) or ())]
    missing = [o.route for o in OWNERS
               if not any(m == o.route[0] and rx.match(o.route[1]) for m, rx in have)]
    assert not missing, f"handlers named in OWNERS that the app does not serve: {missing}"


@pytest.mark.parametrize("o", [o for o in OWNERS if o.page_keys], ids=lambda o: o.key)
def test_page_save_call_sends_every_owned_field(o):
    keys = page_keys(o)
    missing = [x.path for x in owned(o) if x.path.rsplit(".", 1)[-1] not in keys]
    assert not missing, (f"{o.key}: the page's save call does not send {missing} "
                         f"(regions: {[r.start for r in o.regions]})")


@pytest.mark.parametrize("o", [o for o in OWNERS if not o.page_keys], ids=lambda o: o.key)
def test_json_editor_owners_have_their_editor(o):
    for r in o.regions:
        region_text(r)


@pytest.mark.parametrize("o", [o for o in OWNERS if o.static], ids=lambda o: o.key)
def test_static_owner_handler_lists_every_owned_field(o):
    src = static_keys(o)
    missing = [x.path for x in owned(o)
               if f'"{x.path.rsplit(".", 1)[-1]}"' not in src
               and f"'{x.path.rsplit('.', 1)[-1]}'" not in src]
    assert not missing, f"{o.key}: the handler does not accept {missing}"


def test_known_gaps_are_still_gaps():
    """A gap closed must leave KNOWN_GAPS."""
    fixed = []
    for path in KNOWN_GAPS:
        o = owner_of(path)
        leaf = path.rsplit(".", 1)[-1]
        assert o is not None and o.static, f"{path}: known gaps are checked on static owners only"
        src = static_keys(o)
        in_handler = f'"{leaf}"' in src or f"'{leaf}'" in src
        if in_handler and leaf in page_keys(o):
            fixed.append(path)
    assert not fixed, f"these are not gaps any more; take them off KNOWN_GAPS: {fixed}"


POST_OWNERS = [o for o in OWNERS if not o.static]


@pytest.mark.parametrize("o", POST_OWNERS, ids=lambda o: o.key)
def test_handler_accepts_every_owned_field(o, client, tmp_path, monkeypatch):
    """Every owned field changed in one request lands in config_store.raw."""
    import logging
    svc = client.app.state.services
    # v0.181.403: a looser limit of a subscription is the owner's to save, as the page asks
    monkeypatch.setattr("foundry_router.usage_stop.the_owner", lambda: "the owner")
    ctx = {"tmp": tmp_path, "svc": svc}
    overrides = _values(ctx)
    leaves = [x for x in owned(o) if rel(o, x.path).rsplit(".", 1)[-1] not in o.static_only]
    values, wanted = {}, {}
    for x in leaves:
        cur = _current(svc, x)
        v = gen(x, cur, overrides)
        assert v != cur, f"{x.path}: the test value equals the current one"
        values[rel(o, x.path)] = v
        wanted[x.path] = cur
    for method, path, b in o.pre:
        r = client.request(method, path, json=b)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:300]}"
    body = o.body(values, ctx) if o.body else _nest(values)
    headers = {}
    if o.admin_key:
        # v0.181.357: a strict-admin handler (machines._admin_caller's rule) takes an admin's
        # sign-in or an admin-scoped key, never the keyless default
        from foundry_router.client_keys import hash_key
        key = "fnd_guiparity_admin_key_123456"
        svc.config_store.save(lambda raw: raw.__setitem__("clients", (raw.get("clients") or []) + [
            {"name": "gui-parity-admin", "key_hash": hash_key(key), "scopes": ["admin"],
             "enabled": True}]))
        headers = {"Authorization": "Bearer " + key}
    if o.key == "releases":
        # v0.181.357 (fix round): another GitHub repository saves only once REPO_READY is on
        # (a later release; 409 not_ready in R1), and non-default values only with admin
        # protection on (409 protection_off): both set here so every owned field is sent
        from foundry_router import release_source as RS
        monkeypatch.setattr(RS, "REPO_READY", True)
        svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).__setitem__(
            "protect_admin", True))
    root_level = logging.getLogger().level
    try:
        r = client.request(o.route[0], o.route[1], json=body, headers=headers)
    finally:
        logging.getLogger().setLevel(root_level)
    assert r.status_code == 200, f"{o.route}: {r.status_code} {r.text[:500]}"
    data = r.json()
    assert not (isinstance(data, dict) and data.get("error")), data
    raw = svc.config_store.raw
    target = o.read(raw) if o.read else raw
    dropped = []
    for x in leaves:
        relp = rel(o, x.path)
        landed = _dig(target, relp) if o.read else _dig(raw, x.path)
        if landed is None or landed == wanted[x.path]:
            dropped.append(f"{x.path} (sent {values[relp]!r}, stored {landed!r})")
    assert not dropped, f"{o.route}: settings sent but not saved: {dropped}"
    for leaf, reason in o.static_only.items():
        src = _client_auth_src() if o.key == "client_auth" else (
            inspect.getsource(importlib.import_module("foundry_router.users"))
            if o.key == "users_auth" else
            inspect.getsource(importlib.import_module("foundry_router.releases"))
            + inspect.getsource(importlib.import_module("foundry_router.release_source"))
            if o.key == "releases" else _nightly_src() if o.key == "backups" else "")
        assert f'"{leaf}"' in src, f"{o.key}.{leaf} ({reason}) is not in the handler"


# --------------------------------------------------------------------------- the new handlers

def test_masked_or_blank_secrets_keep_the_raw_reference(client):
    """A masked echo or a blank key keeps what config.yaml holds, ${VAR} included."""
    svc = client.app.state.services

    def put_raw(m):
        m.setdefault("agent_brain", {})["api_key"] = "${GUI_PARITY_BRAIN_KEY}"
        m.setdefault("backend_pool", {}).setdefault("litellm", {})["api_key"] = "${GUI_PARITY_LITELLM}"
        m.setdefault("semantic_cache", {})["embed_api_key"] = "${GUI_PARITY_EMBED}"
        m["mcp_servers"] = [{"name": "hdr", "url": "http://127.0.0.1:9/mcp",
                             "headers": {"X-Api-Key": "${GUI_PARITY_HDR}"}}]
    svc.config_store.save(put_raw)
    for body in ({"api_key": "ab***"}, {"api_key": ""}, {"api_key": "***"}):
        assert client.post("/admin/api/config/brain", json=body).status_code == 200
    for lit in ({"api_key": "ab***"}, {"api_key": ""}):
        assert client.post("/admin/api/config/pool",
                           json={"litellm": {"url": "http://127.0.0.1:4000", **lit}}).status_code == 200
    assert client.post("/admin/api/config/semantic_cache", json={"embed_api_key": ""}).status_code == 200
    assert client.post("/admin/api/mcp_servers", json={
        "name": "hdr", "url": "http://127.0.0.1:9/mcp",
        "headers": {"X-Api-Key": "***", "X-New": "plain"}}).status_code == 200
    raw = svc.config_store.raw
    assert raw["agent_brain"]["api_key"] == "${GUI_PARITY_BRAIN_KEY}"
    assert raw["backend_pool"]["litellm"]["api_key"] == "${GUI_PARITY_LITELLM}"
    assert raw["semantic_cache"]["embed_api_key"] == "${GUI_PARITY_EMBED}"
    hdr = _first(raw["mcp_servers"], name="hdr")["headers"]
    assert hdr == {"X-Api-Key": "${GUI_PARITY_HDR}", "X-New": "plain"}
    # an unset ${VAR} is shown as "" in the edit form; saving that back keeps the reference
    shown = _first(client.get("/admin/api/mcp_servers").json()["servers"], name="hdr")["headers"]
    assert shown["X-Api-Key"] in ("", "***") or shown["X-Api-Key"].endswith("***")
    assert client.post("/admin/api/mcp_servers", json={
        "name": "hdr", "url": "http://127.0.0.1:9/mcp",
        "headers": {"X-Api-Key": "", "X-New": "plain"}}).status_code == 200
    assert _first(svc.config_store.raw["mcp_servers"], name="hdr")["headers"]["X-Api-Key"] \
        == "${GUI_PARITY_HDR}"
    # clearing is explicit
    assert client.post("/admin/api/config/brain", json={"api_key_clear": True}).status_code == 200
    assert svc.config_store.raw["agent_brain"]["api_key"] is None


@pytest.mark.parametrize("path,body,word", [
    ("/admin/api/config/health", {"probe_minutes": "soon"}, "probe_minutes"),
    ("/admin/api/config/health", {"probe_paid": "yes"}, "probe_paid"),
    ("/admin/api/config/health", {"fresh_minutes": 0}, "fresh_minutes"),
    ("/admin/api/config/pool", {"failure_threshold": 0}, "failure_threshold"),
    ("/admin/api/config/pool", {"olla": {"url": "localhost:1"}}, "olla.url"),
    ("/admin/api/config/server", {"cors_origins": ["chat.example.com"]}, "cors_origins"),
    ("/admin/api/config/server", {"list_embedding_models": 1}, "list_embedding_models"),
    ("/admin/api/config/logging", {"level": "LOUD"}, "level"),
    ("/admin/api/config/tool_sync", {"periodic_seconds": 5}, "periodic_seconds"),
    ("/admin/api/config/registry", {"openrouter_poll_hours": "daily"}, "openrouter_poll_hours"),
    ("/admin/api/config/persona_profiles", {"persona_profiles": ["no-such-profile"]}, "no-such-profile"),
    ("/admin/api/config/brain", {"keep_alive": True}, "keep_alive"),
    ("/admin/api/config/brain", {"options": "num_ctx=8"}, "options"),
    ("/admin/api/config/brain", {"max_tokens": 0}, "max_tokens"),
    ("/admin/api/config/subscription_usage", {"fail_closed": "true"}, "fail_closed"),
    ("/admin/api/config/media", {"max_input_mb": "big"}, "max_input_mb"),
    ("/admin/api/config/media", {"fallback_libraries": "no colon"}, "fallback_libraries"),
    ("/admin/api/config/audio", {"speech_servers": {"a": "S"}, "default_speech": "b"}, "default_speech"),
    ("/admin/api/config/audio", {"job_poll_seconds": "x"}, "job_poll_seconds"),
    ("/admin/api/config/budgets", {"retention_days": 0}, "retention_days"),
    ("/admin/api/config/bench", {"suite_weights": {"protocol": -1}}, "suite_weights"),
    ("/admin/api/training/capture", {"store_path": "relative/capture.sqlite"}, "full path"),
    ("/admin/api/mcp_servers", {"name": "x", "url": "http://127.0.0.1:9/mcp", "headers": {"A": 1}}, "headers"),
])
def test_bad_values_are_refused_with_a_reason(client, path, body, word):
    before = __import__("copy").deepcopy(client.app.state.services.config_store.raw)
    r = client.post(path, json=body)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    msg = err["message"] if isinstance(err, dict) else err
    assert word in msg
    assert client.app.state.services.config_store.raw == before


def test_health_pool_and_logging_apply_live(client):
    import logging
    svc = client.app.state.services
    r = client.post("/admin/api/config/health", json={"probe_minutes": 0, "fresh_minutes": 30})
    assert r.status_code == 200
    assert svc.health.cfg.probe_minutes == 0 and svc.health.cfg.fresh_minutes == 30
    r = client.post("/admin/api/config/pool", json={"failure_threshold": 7, "cooldown_seconds": 5})
    assert r.status_code == 200
    assert svc.pool.cfg.failure_threshold == 7 and svc.pool.cfg.cooldown_seconds == 5
    level = logging.getLogger().level
    try:
        assert client.post("/admin/api/config/logging", json={"level": "error"}).status_code == 200
        assert logging.getLogger().level == logging.ERROR
        assert svc.config_store.raw["logging"]["level"] == "ERROR"
    finally:
        logging.getLogger().setLevel(level)


def test_cors_change_says_restart(client):
    r = client.post("/admin/api/config/server", json={"cors_origins": ["https://a.example.com/"]})
    assert r.status_code == 200 and r.json()["restart_required"] is True
    assert client.app.state.services.config_store.raw["server"]["cors_origins"] == ["https://a.example.com"]
    r = client.post("/admin/api/config/server", json={"list_embedding_models": False})
    assert r.json()["restart_required"] is False


def test_views_carry_the_values_the_new_controls_show(client):
    """Each new control is filled from a GET that carries its setting."""
    assert "probe_timeout_seconds" in client.get("/admin/api/health/functional").json()
    assert "settings" in client.get("/admin/api/subscription-usage").json()
    assert "periodic_seconds" in client.get("/admin/api/tools").json()
    assert "log_level" in client.get("/admin/api/devlog").json()
    assert "at_start" in client.get("/admin/api/profiles").json()
    assert "retention_days" in client.get("/admin/api/budgets").json()
    t = client.get("/admin/api/training").json()
    assert "store_path" in t["capture"]
    assert {"hybrid", "max_chars"} <= set(t["recall"])


def test_capture_save_no_longer_wipes_the_exclusions():
    """The Capture card used to send exclude_*: [] on every save."""
    text = region_text(Region(I, '$("#cap-save").onclick', 'if ($("#cap-compact"))'))
    for k in ("exclude_backends", "exclude_personas", "exclude_purposes"):
        assert re.search(k + r":\s*csv\(", text), k
        assert not re.search(k + r":\s*\[\]", text), k
