"""v0.181.367: a new Roblox game starts with AnimalUprising's automation, minus AU's own values,
with the kit's skills and all three parts of the 3D assets (D10). Seeds and the New Roblox game
page only: a game that is deployed already gets nothing new, not even from a new workstation."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_automation import schema as S
from foundry_coordinator import asset_judge, newgame as NG, services, skills_install
from foundry_coordinator.profile import from_raw

ROOT = Path(__file__).resolve().parents[2]
AU = tomllib.loads((ROOT / "foundry_coordinator/projects/animaluprising/project.example.toml")
                   .read_text(encoding="utf-8"))

OLD_ROLES = {"implementer", "planner", "reviewer", "deep_reviewer", "visual_reviewer"}


def raw_of(client="opencode", assets=True, **ids):
    return NG.project_raw(project_id="crash", name="Crash", workspace="C:/g", branch="main",
                          url="u", push_url="", studio_sync="mcp_push", client=client,
                          assets=assets, env_prefix="CRASH", ids=ids, rojo_port=34872,
                          push_bridge_port=34873)


@pytest.mark.parametrize("client", ["opencode", "kilo"])
@pytest.mark.parametrize("assets", [True, False])
def test_the_draft_loads_and_every_value_is_one_the_settings_know(client, assets):
    from foundry_automation.document import import_profile
    from foundry_automation.document import validate
    raw = raw_of(client, assets)
    prof = from_raw(raw, "crash")
    assert prof.lead_manager_on() and prof.lifecycle_on() and prof.fast_lane["enabled"]
    assert prof.fast_lane["gate_module"] == "foundry_coordinator.projects.roblox.studio_gate"
    doc, dropped, _notes = import_profile(raw, "crash")
    errors = [e for e in validate(doc).get("errors") or []]
    assert errors == [], errors


def test_everything_the_audit_names_is_on():
    raw = raw_of()
    for k in ("lifecycle", "lead_manager", "helpers", "lanes", "fast_lane", "frontier_primary",
              "retry_guidance", "training"):
        assert raw[k]["enabled"] is True, k
    lanes = {k for k, v in raw["lanes"].items() if isinstance(v, dict)}
    assert lanes == {k for k, v in AU["lanes"].items() if isinstance(v, dict)}
    assert all(raw["lanes"][k]["enabled"] for k in lanes)


# what differs from AU's example on purpose: AU's own values, and what new games need instead
AU_ONLY = ("helpers.agent", "helpers.worker_client", "lanes.visual.reference_globs",
           "training.sources", "training.local_models", "training.split.seed",
           "training.export.allow_frontier_targets", "automation.preflight_endpoints",
           "lead_manager.enabled", "limits.live_checkpoint_seconds",
           "limits.question_withdrawn_grace_seconds")


def _flat(p, x):
    for k, v in x.items():
        if isinstance(v, dict):
            yield from _flat(f"{p}.{k}" if p else k, v)
        else:
            yield (f"{p}.{k}" if p else k), v


def test_the_values_are_aus_and_nothing_of_aus_own_is_there():
    fields = {f.key: f for f in S.FIELDS}
    mine, au = dict(_flat("", raw_of())), dict(_flat("", AU))
    for k, v in au.items():
        top = k.split(".")[0]
        if top not in ("helpers", "lanes", "lifecycle", "frontier_primary", "retry_guidance",
                       "training", "automation", "lead_manager", "telemetry", "limits",
                       "review") or k in AU_ONLY:
            continue
        got = mine.get(k, fields[k].default if k in fields else None)
        if k.endswith("capture_globs"):                  # v0.181.379: a new game may write its pictures as WebP
            assert [x for x in got if x.endswith(".webp")]
            got = [x for x in got if not x.endswith(".webp")]
        assert got == v, (k, got, v)
    text = json.dumps(raw_of()).lower()
    for word in ("animaluprising", "animal uprising", "au-helper", "au-v1", "victor", "ui-0",
                 "final-boss", "192.168.", "34872/api"):
        assert word not in text, word


# ---- the skills ------------------------------------------------------------------------

KIT_TEXT = [ROOT / "kits/roblox/template", ROOT / "foundry_coordinator/projects/roblox"]


def _named(root: Path) -> set:
    shipped = {p.name for p in (ROOT / "contrib/skills").iterdir() if (p / "SKILL.md").is_file()}
    out = set()
    for p in root.rglob("*"):
        if p.is_file() and p.suffix in (".md", ".py", ".toml", ".ps1", ".json", ".jsonc", ".lua",
                                        ".luau") and p.name != "project.example.toml":
            words = set(re.findall(r"roblox-[a-z0-9]+(?:-[a-z0-9]+)*",
                                   p.read_text(encoding="utf-8", errors="replace")))
            out |= words & shipped
    return out


def test_every_skill_the_kit_names_is_installed_in_a_new_game():
    named = set().union(*(_named(r) for r in KIT_TEXT))
    assert {"roblox-luau", "roblox-fast-lane", NG.ASSET_SKILL} <= named      # the scan works
    prof = from_raw(raw_of(), "crash")
    got = set(skills_install.settings(prof)["install"])
    assert named <= got, named - got
    # and each one is there to install, in the folder the client reads
    for n in got:
        assert skills_install.find_source("crash", n), n
    assert skills_install.settings(prof)["target"] == ".opencode/skills"
    assert skills_install.settings(from_raw(raw_of("kilo"), "crash"))["target"] == ".kilo/skills"
    # a skill the kit's rules send a session to by name in backticks exists at all
    rules = (ROOT / "kits/roblox/template/.kilo/rules/roblox-development-skills.md").read_text(
        encoding="utf-8")
    assert set(re.findall(r"`(roblox-[a-z-]+)`", rules)) <= got


# ---- the three asset parts ----------------------------------------------------------------

def _P(raw):
    return SimpleNamespace(profile=from_raw(raw, "crash"), id="crash")


def test_assets_on_is_blender_media_gen_and_the_judge():
    raw = raw_of()
    P = _P(raw)
    assert raw["roblox"]["asset_pipeline"] is True and NG.ASSET_SKILL in raw["skills"]["install"]
    assert services.models3d_allowed(P, ["blender"]) is True and asset_judge.enabled(P)
    [rule] = [r for r in raw["approval"]["rules"] if r.get("rubric") == "asset"]
    [au] = [r for r in AU["approval"]["rules"] if r.get("rubric") == "asset"]
    assert rule["asset_from"] == au["asset_from"] and rule["scope_any"] == au["scope_any"]
    assert re.match(rule["asset_from"][0], "assets/source/props/CR-BARREL-01/x.blend").group(1) \
        == "CR-BARREL-01"


def test_assets_off_is_none_of_them():
    raw = raw_of(assets=False)
    P = _P(raw)
    assert raw["roblox"]["asset_pipeline"] is False
    assert NG.ASSET_SKILL not in raw["skills"]["install"] and raw["skills"]["install"]
    assert not services.models3d_allowed(P, ["blender"]) and not asset_judge.enabled(P)
    assert [r["match"] for r in raw["approval"]["rules"]] == ["visual"]


def test_the_switch_rules_the_other_two_later_too():
    """Turned off in the settings of a game that has all three on."""
    raw = raw_of()
    raw["roblox"]["asset_pipeline"] = False
    P = _P(raw)
    assert not services.models3d_allowed(P, ["blender"]) and not asset_judge.enabled(P)
    raw["roblox"]["asset_pipeline"] = True
    raw["approval"]["asset_judge"] = False          # on: each still has its own switch
    raw["automation"]["media_gen_3d"] = "deny"
    P = _P(raw)
    assert not services.models3d_allowed(P, ["blender"]) and not asset_judge.enabled(P)


def test_a_project_without_the_switch_is_as_before():
    for raw in ({"approval": {"asset_judge": True}},
                {"animaluprising": {"studio_sync": "rojo"}, "approval": {"asset_judge": True}}):
        P = SimpleNamespace(profile=SimpleNamespace(raw=raw, automation={}), id="x")
        assert asset_judge.enabled(P) and services.models3d_mode(P) == "allow"


# ---- what the owner is told ---------------------------------------------------------------------

def test_the_summary_says_what_is_on_and_what_is_left_to_set():
    got = NG.summary(raw_of())
    on, todo = "\n".join(got["on"]), "\n".join(got["set"])
    for w in ("the Lead", "helpers", "lanes", "the fast lane", "the sprint lifecycle",
              "the frontier hand-off", "retry guidance", "training capture", "asset judge"):
        assert w in on, w
    for w in ("roblox.test_place_id", "live_universe_id", "Foundry-Kilo-Lead-Manager",
              "Foundry-Kilo-Sonnet", "Foundry-Kilo-Opus", "Foundry-Kilo-Helper-GPT",
              "helpers.order", "fast_lane.tasks", "studio_calls.enabled",
              "approval.visual_model"):
        assert w in todo, w
    got = NG.summary(raw_of(assets=False, test_place=5, live_place=6))
    assert "3D assets off" in "\n".join(got["on"])
    assert "test_place_id" not in "\n".join(got["set"])
    assert "LIVE place" not in "\n".join(got["set"])


# ---- an owner who may use only some personas (D45) ---------------------------------------------

def test_what_needs_a_persona_the_owner_may_not_use_is_off():
    raw = raw_of()
    every = NG.named_personas(raw)
    assert NG.limit_personas(raw, every) == [] and raw == raw_of()
    local = {v for k, v in raw["roles"].items() if k in OLD_ROLES}
    said = " ".join(NG.limit_personas(raw, local))
    assert not raw["helpers"]["enabled"] and not raw["helpers"]["order"]
    assert not raw["frontier_primary"]["enabled"] and not raw["retry_guidance"]["enabled"]
    assert not raw["lead_manager"]["enabled"] and raw["lanes"]["visual"]["enabled"]
    assert set(NG.named_personas(raw)) <= local, NG.named_personas(raw)
    for p in set(every) - local:
        assert p in said, p
    # one helper backend left: the helpers stay on with it
    raw = raw_of()
    NG.limit_personas(raw, local | {"Foundry-Kilo-Helper-GPT"})
    assert raw["helpers"]["enabled"] and raw["helpers"]["order"] == ["cliproxyapi"]
    # a role the game cannot do without is named, not emptied
    raw = raw_of()
    assert "roles.implementer" in " ".join(NG.limit_personas(raw, []))
    assert raw["roles"]["implementer"] and not raw["lanes"]["visual"]["enabled"]


# ---- a workstation's local copy ------------------------------------------------------------------

def test_a_new_workstation_gives_a_deployed_game_no_new_switches():
    from foundry_automation.document import overlay
    from foundry_client import workstation as W
    kit = {"game": {"name": "Crash", "project_id": "crash", "env_prefix": "CR",
                    "studio_sync": "mcp_push", "kit_version": "1.0.0"}}
    enr = {"project": "crash", "game": {"branch": "main"}, "router_http": "http://r:11435",
           "client_kind": "opencode"}
    text = W.project_toml(NG.EXAMPLE.read_text(encoding="utf-8"), enr,
                          W.layout("/srv/foundry", "crash"), 4120, kit)
    # a game deployed before v0.181.367: its settings name none of these tables
    raw = overlay(tomllib.loads(text), {"settings": {"roblox": {"studio_sync": "mcp_push"}}})
    prof = from_raw(raw, "crash")
    assert not prof.lead_manager_on() and not prof.lifecycle_on()
    assert not prof.fast_lane["enabled"] and not (raw.get("helpers") or {}).get("enabled")
    for k in ("lanes", "training", "skills", "frontier_primary", "retry_guidance", "automation"):
        assert k not in raw, k
    assert not asset_judge.enabled(SimpleNamespace(profile=prof))
    # nothing else either: every table of the local copy is one it had before this release
    assert set(tomllib.loads(text)["roles"]) == OLD_ROLES
    assert not {"asset_judge", "visual_model"} & set(tomllib.loads(text).get("approval") or {})
    # a new game's settings bring them
    new = {k: v for k, v in raw_of().items() if k not in ("id", "name", "version", "adapter",
                                                         "schema_version", "workspace")}
    prof = from_raw(overlay(tomllib.loads(text), {"settings": new}), "crash")
    assert prof.lead_manager_on() and prof.lifecycle_on() and prof.fast_lane["enabled"]
