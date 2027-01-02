"""Regenerate kilo.jsonc agent permission blocks from the deployed role rules.

    foundry-coordinator kilo-config PROJECT            dry run: what would change
    foundry-coordinator kilo-config PROJECT --apply    back up, write, verify

Only `agent.<name>.permission` of agents named by role rules is touched (the
value is replaced in place, so comments elsewhere survive). Generated keys
replace existing keys where they stand; new keys are added after them, except
a generated "*" catch-all, which goes first (Kilo: the last match wins). An
agent missing from kilo.jsonc is reported and never created. After writing,
the file is parsed again and every block compared; on any mismatch the backup
is restored.

Kilo caches its config per workspace instance: the new blocks take effect for
sessions created after Kilo reloads (it reloads on its own instance dispose,
which the coordinator never forces mid-session).

Team Lead piece 5: `track_kilo_config(track)` writes a kilo.jsonc into a track's
worktree (kilo.jsonc is untracked, so a fresh worktree has none). It starts from
the main file's text (comments, providers and models survive), turns every MCP
server a need controls on or off by the track's needs, regenerates the agent
blocks from the role rules for that worktree (Studio tools denied without the
`studio` need, Blender / audio / image tools denied without theirs), sets
`"snapshot": false`, and validates the result by parsing it back. Servers no need
controls (git, context7 ...) stay as the source has them. A stub
`{"enabled": true}` for a server the main file only knows from the global Kilo
config relies on Kilo merging project over global config.
"""

from __future__ import annotations

import copy
import re
import os
import shutil
import time
from typing import Optional

from foundry_automation import agent_backends as AB
from foundry_automation import jsonc
from foundry_automation import role_rules as RR
from foundry_automation import service_map as SM


class KiloConfigError(RuntimeError):
    pass


# 2026-10-27 rules streamline: instruction files no session may load any more.
# KILO_MCP_PROFILES.md told every session to run a profile switcher that rewrites the
# shared kilo.jsonc and named five retired MCP servers; the coordinator sets the MCP set
# per sprint from the plan's `## Needs`.
RETIRED_INSTRUCTIONS = ("KILO_MCP_PROFILES.md",)


# the Kilo-native session core (rules streamline phase 2, AU repo); once the workspace
# has it, it replaces the Cline-era core in `instructions`
SESSION_CORE = "docs/rules/SESSION_CORE.md"
OLD_CORE = "CLINERULES_CORE.md"


def drop_retired_instructions(text: str, data: Optional[dict] = None,
                              workspace: str = "") -> tuple[str, list]:
    """(new text, removed entries): `instructions` without the retired files, and, when
    `workspace` holds docs/rules/SESSION_CORE.md, with the session core in place of the
    old CLINERULES_CORE.md entry (added when neither is listed)."""
    data = jsonc.parse(text) if data is None else data
    ins = (data or {}).get("instructions") if isinstance(data, dict) else None
    if not isinstance(ins, list):
        return text, []

    def norm(x):
        return x.replace("\\", "/").lower() if isinstance(x, str) else ""
    gone = [x for x in ins if any(r.lower() in norm(x) for r in RETIRED_INSTRUCTIONS)]
    keep = [x for x in ins if x not in gone]
    if workspace and os.path.isfile(os.path.join(workspace, *SESSION_CORE.split("/"))):
        old = [x for x in keep if norm(x).endswith(OLD_CORE.lower())]
        gone += old
        have = any(norm(x).endswith(SESSION_CORE.lower()) for x in keep)
        out = []
        for x in keep:
            if x in old:
                if not have:
                    out.append(SESSION_CORE)
                    have = True
                continue
            out.append(x)
        if not have:
            out.append(SESSION_CORE)
        if out != keep:
            keep = out
    if keep == ins:
        return text, []
    return jsonc.replace_value(text, ("instructions",), keep), gone


def _skill_map(agents: dict, name: str) -> Optional[dict]:
    perm = (agents.get(name) or {}).get("permission") if isinstance(agents.get(name), dict) \
        else None
    sk = perm.get("skill") if isinstance(perm, dict) else None
    return dict(sk) if isinstance(sk, dict) else None


def with_skill_maps(blocks: dict, agents: dict, role_rules: Optional[dict]) -> dict:
    """Generated blocks with the skill maps the source file holds: each agent keeps its
    own `skill` map (generated skill rules, e.g. the foundry-images deny, win), and the
    lead agent gets the implementer's map, so it can load the Luau / Roblox baseline
    skills its rules require (AU audit H13: it inherited the global map, which allows
    neither)."""
    impl = RR.normalize("implementer", (role_rules or {}).get("implementer")).get("agent")
    lead = RR.normalize("lead", (role_rules or {}).get("lead")).get("agent")
    out = {}
    for agent, gen in blocks.items():
        base = _skill_map(agents, agent)
        if agent == lead and impl:
            base = {**(_skill_map(agents, impl) or {}), **(base or {})} or None
        gen = dict(gen)
        if base is not None:
            mine = gen.get("skill")
            mine = mine if isinstance(mine, dict) else ({"*": mine} if isinstance(mine, str)
                                                        else {})
            merged = {k: v for k, v in base.items() if k not in mine}
            merged.update(mine)
            gen["skill"] = merged
        out[agent] = gen
    return out


def kilo_path(profile) -> str:
    """The agent config file the coordinator edits: [config_pull] kilo_config, else the
    project's own file for its [client] kind (`kilo.jsonc`; an OpenCode project:
    `opencode.jsonc`, which takes the same agent / permission / mcp / instructions keys)."""
    cp = (getattr(profile, "raw", None) or {}).get("config_pull") or {}
    p = str(cp.get("kilo_config") or "")
    if p:
        return p
    kind = (getattr(profile, "client", None) or {}).get("kind", "kilo")
    return os.path.join(profile.workspace, AB.spec(kind).config_name)


def agent_config_paths(profile) -> list[str]:
    """Every agent config file of the project: kilo_path(), then the files of the servers
    [clients.<name>] adds (an OpenCode server beside Kilo reads opencode.jsonc)."""
    out = [kilo_path(profile)]
    extra = (getattr(profile, "raw", None) or {}).get("clients") or {}
    for t in extra.values() if isinstance(extra, dict) else ():
        if isinstance(t, dict) and t.get("kind") in AB.SPECS:
            f = str(t.get("config") or "") or os.path.join(profile.workspace,
                                                           AB.spec(t["kind"]).config_name)
            if f not in out:
                out.append(f)
    return out


def merge_block(old: Optional[dict], generated: dict) -> dict:
    out: dict = {}
    if "*" in generated and not (isinstance(old, dict) and "*" in old):
        out["*"] = generated["*"]
    for k, v in (old or {}).items() if isinstance(old, dict) else ():
        out[k] = generated[k] if k in generated else v
    for k, v in generated.items():
        if k not in out:
            out[k] = v
    return out


def _write_agents(new: str, data: dict, extra_agents: Optional[dict], out: dict) -> str:
    """Whole agents Foundry owns (gap 9: the builder subagent, au-builder for AU), written when they
    differ; recorded in out["changed"] / out["blocks"] (their permission) for the read-back."""
    agents = (data or {}).get("agent") or {}
    for name, blk in (extra_agents or {}).items():
        out["blocks"][name] = blk["permission"]
        if agents.get(name) == blk:
            out.setdefault("unchanged", []).append(name)
            continue
        new = jsonc.replace_value(new, ("agent", name), blk)
        out.setdefault("changed", []).append(name)
    return new


def extra_agents(profile, role_rules: Optional[dict], workspace: str) -> dict:
    """{name: agent object} Foundry writes whole into kilo.jsonc ({} while all are off)."""
    from . import builder
    blk = builder.agent_block(profile, role_rules, workspace) if profile is not None else None
    return {builder.settings(profile)["agent"]: blk} if blk else {}


def plan(text: str, role_rules: Optional[dict], workspace: str,
         extra: Optional[dict] = None) -> dict:
    """{"text": new text, "changed": [agents], "unchanged": [...], "missing": [...],
    "blocks": {agent: merged block}}"""
    data = jsonc.parse(text)
    agents = (data or {}).get("agent") or {}
    blocks = with_skill_maps(RR.agent_blocks(role_rules, workspace), agents, role_rules)
    out = {"changed": [], "unchanged": [], "missing": [], "blocks": {}}
    new, out["instructions_removed"] = drop_retired_instructions(text, data, workspace)
    out["instructions_changed"] = new != text
    # W1.1: Kilo's snapshot question is a question to a person; the top-level
    # `snapshot: false` turns it off (the key is absent from the hand-written file)
    out["snapshot_changed"] = False
    if isinstance(data, dict) and data.get("snapshot") is not False:
        new = jsonc.replace_value(new, ("snapshot",), False)
        out["snapshot_changed"] = True
    for agent, gen in blocks.items():
        if agent not in agents or not isinstance(agents[agent], dict):
            out["missing"].append(agent)
            continue
        old = agents[agent].get("permission")
        merged = merge_block(old if isinstance(old, dict) else None, gen)
        out["blocks"][agent] = merged
        if old == merged and list((old or {}).keys()) == list(merged.keys()):
            out["unchanged"].append(agent)
            continue
        new = jsonc.replace_value(new, ("agent", agent, "permission"), merged)
        out["changed"].append(agent)
    if extra and isinstance(data, dict) and isinstance(data.get("agent"), dict):
        new = _write_agents(new, data, extra, out)
    out["text"] = new
    return out


def with_extra(role_rules: Optional[dict], extra: list) -> Optional[dict]:
    """The role rules with `extra` raw Kilo rules added to every role (e.g. the local
    blender.exe denied while Blender runs on a slot: slot_blender.deny_rules)."""
    if not extra or not role_rules:
        return role_rules
    out = copy.deepcopy(role_rules)
    for role in RR.RULE_ROLES:
        r = RR.normalize(role, out.get(role))
        have = list(r.get("extra") or [])
        r["extra"] = have + [x for x in extra if x not in have]
        out[role] = r
    return out


def regenerate(profile, role_rules: Optional[dict] = None, apply: bool = False,
               path: str = "", store=None, clock=time.time) -> dict:
    """Dry run (default) or apply. Returns a JSON-able result."""
    path = path or kilo_path(profile)
    rules = role_rules if role_rules is not None else (
        (getattr(profile, "raw", None) or {}).get("role_rules"))
    if not rules:
        raise KiloConfigError("no role rules: deploy role rules from the router GUI first "
                              "(or put [role_rules] in the profile)")
    from .skills_install import allow_rules
    from .slot_blender import deny_rules
    rules = with_extra(rules, deny_rules(profile) + allow_rules(profile))
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise KiloConfigError(f"cannot read {path}: {e}") from None
    from .session_search_config import with_deny
    try:
        rules = with_deny(text, rules)
        p = plan(text, rules, profile.workspace,
                 extra_agents(profile, rules, profile.workspace))
    except jsonc.JsoncError as e:
        raise KiloConfigError(f"{path} is not valid JSONC: {e}") from None
    result = {"path": path, "changed": p["changed"], "unchanged": p["unchanged"],
              "missing": p["missing"], "applied": False, "backup": "",
              "snapshot": "set false" if p.get("snapshot_changed") else "already false",
              "instructions_removed": p.get("instructions_removed") or []}
    if not apply or not (p["changed"] or p.get("snapshot_changed")
                         or p.get("instructions_changed")):
        return result
    backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S', time.localtime(clock()))}"
    shutil.copy2(path, backup)
    result["backup"] = backup
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(p["text"])
        os.replace(tmp, path)
        with open(path, encoding="utf-8") as f:
            back = jsonc.parse(f.read())
        for agent in p["changed"]:
            if back["agent"][agent].get("permission") != p["blocks"][agent]:
                raise KiloConfigError(f"agent {agent}: the written block reads back differently")
        if p.get("snapshot_changed") and back.get("snapshot") is not False:
            raise KiloConfigError("snapshot: the written value reads back differently")
    except Exception as e:                                       # noqa: BLE001
        shutil.copy2(backup, path)
        result["error"] = f"{type(e).__name__}: {e}"[:500]
        result["restored"] = True
        if store is not None:
            store.event(profile.id, "", "kilo_config_failed", detail=result)
        raise KiloConfigError(f"kilo.jsonc not changed (backup restored): {result['error']}"
                              ) from None
    result["applied"] = True
    if store is not None:
        store.event(profile.id, "", "kilo_config_applied", detail=result)
    return result


def sync_opencode_mcp(profile, apply: bool = True, clock=time.time) -> list[dict]:
    """v0.181.256: the local MCP servers in each OpenCode config file of the project
    (kilo.jsonc files are never touched) follow the [automation] opencode_mcp_* switches:
    `enabled` true while the switch is on, false while it is off (the default: Kilo is using
    them). Only servers the file already has a full block for are changed (agent-config
    writes them). Returns one {path, changed: [names], backup} per file that changed (or
    would, without apply)."""
    from .agent_config import local_mcp_allowed
    allowed = local_mcp_allowed(profile)
    out: list[dict] = []
    for path in agent_config_paths(profile):
        if not AB.is_opencode_config(path) or not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            text = f.read()
        try:
            data = jsonc.parse(text)
        except jsonc.JsoncError as e:
            raise KiloConfigError(f"{path} is not valid JSONC: {e}") from None
        mcp = (data or {}).get("mcp") if isinstance(data, dict) else None
        new, changed = text, []
        for name, on in allowed.items():
            blk = (mcp or {}).get(name)
            if not isinstance(blk, dict) or not blk.get("type"):
                continue
            if blk.get("enabled") is not on:
                new = jsonc.replace_value(new, ("mcp", name, "enabled"), on)
                changed.append(name)
        if not changed:
            continue
        rec = {"path": path, "changed": changed,
               "enabled": [n for n in changed if allowed[n]], "backup": ""}
        if apply:
            backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S', time.localtime(clock()))}"
            shutil.copy2(path, backup)
            rec["backup"] = backup
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            os.replace(tmp, path)
            with open(path, encoding="utf-8") as f:
                back = (jsonc.parse(f.read()) or {}).get("mcp") or {}
            if any((back.get(n) or {}).get("enabled") is not allowed[n] for n in changed):
                shutil.copy2(backup, path)
                raise KiloConfigError(f"{path}: mcp enabled reads back differently "
                                      f"(backup restored)")
        out.append(rec)
    return out


# --------------------------------------------------------------------------- per-track file

def _attr(track, name: str, default=None):
    if isinstance(track, dict):
        return track.get(name, default)
    return getattr(track, name, default)


def track_rules(role_rules: Optional[dict], needs: list,
                hide_unused_builtins: bool = False) -> Optional[dict]:
    """The role rules narrowed to a track's needs: Studio tools denied without `studio`,
    each other tool family denied without its need. None stays None (no rules).
    `hide_unused_builtins` also denies RR.UNUSED_SESSION_TOOLS for the implementer and lead
    (a track's kilo.jsonc is rewritten and reloaded at a safe point of its own, so this
    needs no project-wide role_rules revision, which waits for no live session at all)."""
    if not role_rules:
        return None
    out: dict = {}
    for role in RR.RULE_ROLES:
        r = copy.deepcopy(RR.normalize(role, role_rules.get(role)))
        if "studio" not in needs:
            r["permissions"]["studio_read"] = "deny"
            r["permissions"]["studio_write"] = "deny"
        deny = list(r.get("deny_tools") or [])
        if hide_unused_builtins and role in ("implementer", "lead"):
            deny += [t for t in RR.UNUSED_SESSION_TOOLS if t not in deny]
        for need, tools in SM.NEEDS_TOOLS.items():
            if need not in needs:
                deny += [t for t in tools if t not in deny]
        r["deny_tools"] = deny
        if "images" not in needs:
            # the foundry-images skill drives foundry-media: off with the image tools
            skill = {"permission": "skill", "pattern": SM.FOUNDRY_IMAGES_SKILL, "action": "deny"}
            r["extra"] = list(r.get("extra") or []) + [skill]
        out[role] = r
    return out


# 2026-11-07 token savings: the official Studio MCP server's tool definitions (36 tools,
# about 20.8k tokens then; 41 tools on Studio build version-7f4fdf0456f844a4, 2026-12-12, not
# re-measured) are resent on every turn, and VR asset sessions called it once in 90
# minutes. With [automation] studio_official_mcp_on_demand a track gets it only when
# one of its sprint plans names the server or one of its own tools.
# The two Studio servers do different jobs (Victor 2026-11-07): the official one generates
# (mesh, scene, avatar, material, texture, animation), captures the screen, searches and
# stores Creator Store assets and images, drives navigation and user input, and runs Studio
# skills and Open Cloud; the community one (robloxstudio-mcp) runs playtests, runtime eval,
# logs, screenshots, the device simulator, profilers and rbxm import/export. Every tool only
# the official server has counts (its tools/list minus the community one's), except words a
# plan uses for other things (skill, subagent, multi_edit is also a Kilo tool).
# v0.181.298: refreshed from the local build's 41 tools (list_skills is gone; list_roblox_skills,
# get_roblox_skill, list_plugin_actions, open_plugin, save_place, submit_feedback and
# video_capture are new) plus open_place / list_place / close_place, which the current docs
# (create.roblox.com/docs/studio/mcp) list for other builds. execute_luau and insert_asset are
# on both servers, so they do not count.
OFFICIAL_STUDIO_MCP = "Roblox_Studio"
OFFICIAL_ONLY_TOOLS = (
    "auto_setup_avatar", "character_navigation", "create_skill", "edit_skill",
    "generate_animation", "generate_avatar", "generate_material", "generate_mesh",
    "generate_procedural_model", "generate_scene", "generate_texture", "get_console_output",
    "get_roblox_skill", "get_studio_state", "http_get", "inspect_instance",
    "list_plugin_actions", "list_roblox_skills", "list_roblox_studios", "open_cloud_invoke",
    "open_plugin", "save_place", "screen_capture", "script_grep", "script_read",
    "script_search", "search_asset", "search_game_tree", "segment_mesh", "start_stop_play",
    "store_image", "submit_feedback", "upload_image", "user_keyboard_input", "user_mouse_input",
    "video_capture", "wait_job_finished",
    # listed by the current docs page, not in the 2026-12-12 local build
    "open_place", "list_place", "close_place")
OFFICIAL_STUDIO_RE = re.compile(
    r"\bRoblox_Studio\b|\bofficial (?:Roblox )?(?:Studio )?MCP\b|\b(?:"
    + "|".join(OFFICIAL_ONLY_TOOLS) + r")\b", re.I)


def plans_need_official_studio(worktree: str, sprints) -> bool:
    """True when any of the track's sprint plans names the official Studio MCP server or one
    of its own tools. An unreadable or missing plan counts as needing it (fail open)."""
    for sid in sprints or []:
        path = os.path.join(worktree, "docs", "progress", f"{sid}_PLAN.md")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                if OFFICIAL_STUDIO_RE.search(f.read()):
                    return True
        except OSError:
            return True
    return False


# 2026-11-07 token savings, cut 2: the roblox-docs server (27 tools, ~3.9k tokens a turn)
# repeats a lookup robloxstudio-mcp already has (get_roblox_docs), and VR asset sessions
# never called it. A Blender track gets it only when one of its plans names it.
DOCS_MCP = "roblox-docs"
DOCS_RE = re.compile(r"\broblox-docs\b|\broblox_docs\b", re.I)
# cut 3: the generic roblox-* skills a track's plans do not name are hidden from the skill
# list (~120 tokens each in every system prompt; no session loaded one on its own since they
# were installed 2026-11-02). The project's own au-* skills always stay listed.
HIDEABLE_SKILL_PREFIX = "roblox-"
# v0.181.304: a kit game's own core skills are roblox-* too; they always stay listed
KIT_CORE_SKILLS = frozenset({"roblox-fast-lane", "roblox-runtime-gate", "roblox-sprint-resume",
                             "roblox-blender-asset"})


def _plans(worktree: str, sprints) -> list:
    """(sprint id, plan text or None when unreadable) for each sprint of a track."""
    out = []
    for sid in sprints or []:
        path = os.path.join(worktree, "docs", "progress", f"{sid}_PLAN.md")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                out.append((sid, f.read()))
        except OSError:
            out.append((sid, None))
    return out


def plans_need_docs_mcp(worktree: str, sprints) -> bool:
    """True when a plan names the roblox-docs server (an unreadable plan: True)."""
    return any(t is None or DOCS_RE.search(t) for _, t in _plans(worktree, sprints))


def track_skills(profile, worktree: str, sprints) -> Optional[set]:
    """Skills a track's sessions may need: every plan's `## Skills`, the per-task preload map
    and `[skills] preload_always`. None (hide nothing) when a plan is unreadable."""
    from . import skills_preload as SP
    keep: set = set()
    for sid, text in _plans(worktree, sprints):
        if text is None:
            return None
        keep.update(SP.plan_skills(text))
        if profile is not None:
            keep.update(SP.task_skills(profile, sid))
    if profile is not None:
        keep.update(SP.settings(profile)["preload_always"])
    return keep


def _narrow_skills(block: dict, keep: set) -> dict:
    """The block with every allowed roblox-* skill the track does not need set to deny."""
    sk = block.get("skill")
    if not isinstance(sk, dict):
        return block
    sk = {k: ("deny" if v == "allow" and k.startswith(HIDEABLE_SKILL_PREFIX) and k not in keep
              and k not in KIT_CORE_SKILLS else v) for k, v in sk.items()}
    return {**block, "skill": sk}


def track_text(text: str, needs, role_rules: Optional[dict], workspace: str,
               extra: Optional[dict] = None, official_studio: bool = True,
               docs_mcp: bool = True, skills_keep: Optional[set] = None,
               hide_unused_builtins: bool = False, mcp_off: frozenset = frozenset()) -> dict:
    """Pure part of `track_kilo_config`: {"text", "mcp": {name: enabled}, "blocks": {agent: block},
    "missing": [agents]}. Raises JsoncError on an unparseable source. `official_studio`
    False keeps the official Studio MCP server off even with the `studio` need; `docs_mcp`
    False turns roblox-docs off; `skills_keep` (a set) hides the other roblox-* skills.
    `mcp_off` (v0.181.256, OpenCode files only) names servers that stay off whatever the
    needs: the local ones whose [automation] opencode_mcp_* switch is off."""
    needs = SM.normalize_needs(needs)
    data = jsonc.parse(text)
    if not isinstance(data, dict):
        raise jsonc.JsoncError("kilo.jsonc is not an object")
    new = text
    if data.get("snapshot") is not False:
        new = jsonc.replace_value(new, ("snapshot",), False)
    new, _ = drop_retired_instructions(new, workspace=workspace)
    want = set(SM.mcp_for(needs))
    if not official_studio:
        want.discard(OFFICIAL_STUDIO_MCP)
    want -= set(mcp_off)
    mcp = data.get("mcp") if isinstance(data.get("mcp"), dict) else None
    flags: dict = {}
    from .slots import REFUSED_MCP_COMMAND
    for name in list(SM.CONTROLLED_MCP) + [m for m in mcp_off if m not in SM.CONTROLLED_MCP]:
        on = name in want
        cur = (mcp or {}).get(name)
        if isinstance(cur, dict) and cur.get("command") == REFUSED_MCP_COMMAND:
            # v0.181.347 (D60): a block switched off for a Windows slot with no lanes account
            # (copied from the main kilo.jsonc): one the needs want stays off, marked, until its
            # slot has its lanes account (slots.patch_kilo_config); one they do not want loses
            # the mark, so it is never switched on
            if not on:
                new = jsonc.replace_value(new, ("mcp", name), {
                    "type": "local", "enabled": False, "command": ["foundry-studio-not-needed"]})
            elif cur.get("enabled") is not False:
                new = jsonc.replace_value(new, ("mcp", name, "enabled"), False)
            flags[name] = False
        elif isinstance(cur, dict):
            if cur.get("enabled") is not on:
                new = jsonc.replace_value(new, ("mcp", name, "enabled"), on)
            flags[name] = on
        elif on:                                   # the server lives in the global config only
            if "mcp" in jsonc.parse(new):
                new = jsonc.replace_value(new, ("mcp", name), {"enabled": True})
            else:
                new = jsonc.replace_value(new, ("mcp",), {name: {"enabled": True}})
            flags[name] = True
    if not docs_mcp and isinstance((mcp or {}).get(DOCS_MCP), dict):
        if mcp[DOCS_MCP].get("enabled") is not False:
            new = jsonc.replace_value(new, ("mcp", DOCS_MCP, "enabled"), False)
        flags[DOCS_MCP] = False
    out = {"mcp": flags, "blocks": {}, "missing": []}
    rules = track_rules(role_rules, needs, hide_unused_builtins)
    if rules:
        agents = data.get("agent") or {}
        # only the building agents' skill lists narrow; reviewers keep every skill
        narrow = {RR.normalize(r, (role_rules or {}).get(r)).get("agent")
                  for r in ("implementer", "lead")} - {"", None}
        for agent, gen in with_skill_maps(RR.agent_blocks(rules, workspace), agents,
                                          role_rules).items():
            if agent not in agents or not isinstance(agents[agent], dict):
                out["missing"].append(agent)
                continue
            if skills_keep is not None and agent in narrow:
                gen = _narrow_skills(gen, skills_keep)
            # a track's block is the generated one outright: no stale key of the main file survives
            if agents[agent].get("permission") != gen:
                new = jsonc.replace_value(new, ("agent", agent, "permission"), gen)
            out["blocks"][agent] = gen
    if extra and isinstance(data.get("agent"), dict):
        new = _write_agents(new, data, extra, out)
    out["text"] = new
    return out


def track_kilo_config(track, *, profile=None, role_rules: Optional[dict] = None, source: str = "",
                      workspace: str = "", clock=time.time) -> str:
    """Write `<track worktree>/kilo.jsonc` for the track's needs and return its path.

    track: object or dict with `.worktree`, `.needs`, optionally `.name`.
    profile: a coordinator Profile; supplies `source` (kilo_path) and `role_rules` when those
    are not given. Raises KiloConfigError when the source is unreadable or invalid, or the
    written file reads back differently (an existing target is restored from its backup)."""
    wt = str(_attr(track, "worktree") or "")
    if not wt:
        raise KiloConfigError("the track has no worktree")
    needs = SM.normalize_needs(_attr(track, "needs") or [])
    source = source or (kilo_path(profile) if profile is not None else "")
    if not source:
        raise KiloConfigError("no source kilo.jsonc: pass source= or profile=")
    if role_rules is None and profile is not None:
        role_rules = (getattr(profile, "raw", None) or {}).get("role_rules")
    if profile is not None:
        # gap 7: the skills Foundry installs are allowed (before track_rules adds its denies)
        from .skills_install import allow_rules
        role_rules = with_extra(role_rules, allow_rules(profile))
    # SLOT_BLENDER_PLAN B2: a track bound to a slot (or a project whose Blender is on a slot)
    # never runs the local blender.exe (on Linux the local `blender`: before v0.181.364 a Linux
    # workstation got only the Windows patterns here)
    from . import slot_blender
    data = _attr(track, "data")
    tslot = str(_attr(track, "slot") or (data.get("slot") if isinstance(data, dict) else "") or "")
    if tslot or (profile is not None and slot_blender.pooled(profile)):
        role_rules = with_extra(role_rules, [{"permission": "bash", "pattern": p, "action": "deny"}
                                             for p in slot_blender.local_patterns()])
    try:
        with open(source, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise KiloConfigError(f"cannot read {source}: {e}") from None
    from .session_search_config import for_track
    try:
        text, role_rules = for_track(text, role_rules, workspace or wt,
                                     lane=bool(isinstance(data, dict) and data.get("host")))
    except jsonc.JsoncError as e:
        raise KiloConfigError(f"{source}: {e}") from None
    official = True
    if profile is not None and "studio" in needs:
        from .automation import get as auto_get
        try:
            on_demand = bool(auto_get(profile, "studio_official_mcp_on_demand"))
        except Exception:                                         # noqa: BLE001
            on_demand = False
        if on_demand:
            official = plans_need_official_studio(wt, _attr(track, "sprints") or [])
    docs, keep, builtins = True, None, False
    if profile is not None:
        from .automation import get as auto_get
        sprints = _attr(track, "sprints") or []
        try:
            trim = bool(auto_get(profile, "track_trim_unused_tools"))
        except Exception:                                         # noqa: BLE001
            trim = False
        builtins = trim
        if trim and sprints:
            if "blender" in needs:
                docs = plans_need_docs_mcp(wt, sprints)
            keep = track_skills(profile, wt, sprints)
    # v0.181.256: an OpenCode project's track gets an opencode.jsonc (OpenCode never reads a
    # kilo.jsonc), and its local MCP servers stay off unless [automation] opencode_mcp_* allows
    is_oc = AB.is_opencode_config(source)
    mcp_off: frozenset = frozenset()
    if is_oc and profile is not None:
        from .agent_config import local_mcp_allowed
        try:
            mcp_off = frozenset(n for n, on in local_mcp_allowed(profile).items() if not on)
        except Exception:                                         # noqa: BLE001
            mcp_off = frozenset(n for names in AB.OPENCODE_LOCAL_MCP.values() for n in names)
    try:
        p = track_text(text, needs, role_rules, workspace or wt,
                       extra_agents(profile, role_rules, workspace or wt),
                       official_studio=official, docs_mcp=docs, skills_keep=keep,
                       hide_unused_builtins=builtins, mcp_off=mcp_off)
    except (jsonc.JsoncError, RR.RuleError) as e:
        raise KiloConfigError(f"{source}: {e}") from None
    target = os.path.join(wt, os.path.basename(source) if is_oc else "kilo.jsonc")
    os.makedirs(wt, exist_ok=True)
    backup = ""
    if os.path.exists(target):
        with open(target, encoding="utf-8") as f:
            if f.read() == p["text"]:
                return target                        # idempotent: nothing to rewrite
        backup = f"{target}.bak-{time.strftime('%Y%m%d-%H%M%S', time.localtime(clock()))}"
        shutil.copy2(target, backup)
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(p["text"])
        os.replace(tmp, target)
        with open(target, encoding="utf-8") as f:
            back = jsonc.parse(f.read())
        if back.get("snapshot") is not False:
            raise KiloConfigError("snapshot: the written value reads back differently")
        for name, on in p["mcp"].items():
            if ((back.get("mcp") or {}).get(name) or {}).get("enabled") is not on:
                raise KiloConfigError(f"mcp {name}: the written value reads back differently")
        for agent, gen in p["blocks"].items():
            if back["agent"][agent].get("permission") != gen:
                raise KiloConfigError(f"agent {agent}: the written block reads back differently")
    except Exception as e:                                       # noqa: BLE001
        if backup:
            shutil.copy2(backup, target)
        else:
            try:
                os.remove(target)
            except OSError:
                pass
        raise KiloConfigError(f"track kilo.jsonc not written: {type(e).__name__}: {e}"[:500]
                              ) from None
    return target


# 2026-11-09 session trims: the track cuts above reach only a track's kilo.jsonc, and the main
# checkout's file is also the source every track's file is built from, so it is never trimmed
# in place. Kilo leaves a tool out of the list it sends when the session's own permission rules
# deny it outright (checked against Kilo 7.8.8 with a recording fake model: a session `bash`
# deny took 96 tools to 95, and a `re*` deny removed `read`). So every implementer session, on
# the main checkout and on tracks, starts with the same cuts as its rules, per sprint, with no
# file rewrite and no Kilo reload. The set is fixed for the session's life (prompt cache safe).
def _skill_text(c, P, spec) -> str:
    """The SKILL.md bodies of the skills this sprint's sessions preload ('' on any error)."""
    from . import skills_preload as SP
    out = []
    try:
        for name in SP.wanted(P, spec):
            d = SP.find(c, P, name)
            if d:
                try:
                    out.append(SP._page(d))
                except OSError:
                    pass
    except Exception:                                             # noqa: BLE001
        return ""
    return "\n".join(out)


def session_tool_denies(c, P, spec, needs) -> list[dict]:
    """Deny rules for an implementer session of `spec` ([automation] session_trim_unused_tools):
    Kilo built-ins no session uses; the official Studio server unless the plan or a skill page
    it preloads names it or one of its own tools ([automation] studio_official_mcp_on_demand);
    roblox-docs for a Blender sprint unless the plan or a preloaded skill names it."""
    from .automation import get as auto_get
    try:
        if not bool(auto_get(P, "session_trim_unused_tools")):
            return []
    except Exception:                                             # noqa: BLE001
        return []
    deny = list(RR.UNUSED_SESSION_TOOLS)
    plan = str(getattr(spec, "spec", "") or "")
    text = plan + "\n" + _skill_text(c, P, spec)
    try:
        on_demand = bool(auto_get(P, "studio_official_mcp_on_demand"))
    except Exception:                                             # noqa: BLE001
        on_demand = False
    if on_demand and plan.strip() and not OFFICIAL_STUDIO_RE.search(text):
        deny.append(f"{OFFICIAL_STUDIO_MCP}_*")
    if "blender" in SM.normalize_needs(needs or []) and plan.strip() and not DOCS_RE.search(text):
        deny += [f"{DOCS_MCP}_*", "roblox_docs_*"]
    return [{"permission": n, "pattern": "*", "action": "deny"} for n in deny]
