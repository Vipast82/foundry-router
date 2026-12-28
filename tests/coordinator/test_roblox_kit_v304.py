"""v0.181.304: the Roblox kit (game factory plan phase 1, items 1.1-1.3).

The adapter and its runners moved to foundry_coordinator/projects/roblox/ with AnimalUprising
shims (tests/coordinator/test_au_golden.py proves AU's output is byte-identical). These tests
cover what is new: the [roblox] table with [animaluprising] read as its alias, the kit's
generic game values, the profile loader's module defaults, and the core fixes that took AU
names out of core code (agent and skill names, memory commit env, builder, the preset rename,
the Studio sync hook)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from foundry_automation import roblox_settings as RS
from foundry_automation.studio_sync import mode_of
from foundry_coordinator import agent_names as AN

KIT_ADAPTER = "foundry_coordinator.projects.roblox.adapter:RobloxGameAdapter"
AU_ADAPTER = "foundry_coordinator.projects.animaluprising.adapter:AnimalUprisingAdapter"
KIT_GATE = "foundry_coordinator.projects.roblox.studio_gate"
AU_GATE = "foundry_coordinator.projects.animaluprising.studio_gate"


# ----------------------------------------------------------------------- [roblox] table

def test_roblox_table_overlays_the_animaluprising_alias():
    raw = {"animaluprising": {"studio_sync": "manual", "lune_workers": 4,
                              "require_rule_amendment": True},
           "roblox": {"studio_sync": "mcp_push"}}
    t = RS.table(raw)
    assert t["studio_sync"] == "mcp_push"                  # [roblox] wins
    assert t["lune_workers"] == 4                          # the alias still counts
    assert RS.has_table(raw) and RS.has_table({"adapter": {"module": KIT_ADAPTER}})
    assert not RS.has_table({"adapter": {"module": "x.y:Generic"}})
    assert RS.table({"animaluprising": {"python": ["py"]}}) == {"python": ["py"]}
    assert RS.table(SimpleNamespace(profile=SimpleNamespace(raw=raw)))["studio_sync"] == \
        "mcp_push"
    assert RS.table(None) == {}


def test_studio_sync_reads_the_merged_table():
    assert mode_of({"roblox": {"studio_sync": "manual"}}) == "manual"
    assert mode_of({"animaluprising": {"studio_sync": "mcp_push"}}) == "mcp_push"
    assert mode_of({"animaluprising": {"studio_sync": "manual"},
                    "roblox": {"studio_sync": "rojo"}}) == "rojo"
    assert mode_of({}) == "rojo"
    assert mode_of({"studio_sync": "manual"}) == "manual"     # the bare table itself


def test_env_names_lock_dir_and_secrets_defaults(monkeypatch):
    assert RS.env_names({"roblox": {"env_prefix": "crash"}}, "LUNE_CACHE_DIR") == \
        ["CRASH_LUNE_CACHE_DIR", "GAME_LUNE_CACHE_DIR"]
    assert RS.env_names({"adapter": {"module": KIT_ADAPTER}}, "X") == ["GAME_X"]
    assert RS.env_names({"adapter": {"module": AU_ADAPTER}}, "X") == ["AU_X"]
    assert RS.env_names({}, "X") == ["AU_X"]                 # any other project: as before
    assert RS.env_prefix({"roblox": {"env_prefix": "bad prefix!"}}) == "GAME"
    import os
    if os.name == "nt":
        assert RS.default_lock_dir("crash") == "C:/Roblox/_scratch/crash"
        assert RS.default_secrets_deny() == "C:/Roblox/_secrets/*"


# ----------------------------------------------------------------------- agent names

def _P(raw=None, adapter=None):
    return SimpleNamespace(id="g", profile=SimpleNamespace(raw=raw or {}, id="g", name="Crash"),
                           adapter=adapter)


def test_agent_prefix_rules():
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    from foundry_coordinator.adapters.project import GenericAdapter
    kit = RobloxGameAdapter.__new__(RobloxGameAdapter)
    au = AnimalUprisingAdapter.__new__(AnimalUprisingAdapter)
    gen = GenericAdapter.__new__(GenericAdapter)
    assert AN.prefix(_P(adapter=au)) == "au-" and AN.agent(_P(adapter=au), "helper") == "au-helper"
    assert AN.prefix(_P(adapter=kit)) == "" and AN.agent(_P(adapter=kit), "helper") == "helper"
    assert AN.prefix(_P(adapter=gen)) == "au-"           # matches role_rules default agents
    # a bare profile: its [adapter] module decides; an explicit agent_prefix always wins
    assert AN.prefix(SimpleNamespace(raw={"adapter": {"module": KIT_ADAPTER}})) == ""
    assert AN.prefix(SimpleNamespace(raw={"adapter": {"module": AU_ADAPTER}})) == "au-"
    assert AN.prefix(_P({"roblox": {"agent_prefix": "cr-"}}, kit)) == "cr-"
    # empty is unset, like every [roblox] key (a cleared UI box must not rename AU's agents);
    # "-" asks for plain names
    assert AN.prefix(_P({"roblox": {"agent_prefix": ""}}, au)) == "au-"
    assert AN.prefix(_P({"roblox": {"agent_prefix": "-"}}, au)) == ""
    au.cfg = {"agent_prefix": ""}
    assert au.agent_prefix == "au-"
    au.cfg = {"agent_prefix": "-"}
    assert au.agent_prefix == ""
    assert AN.child_purposes(_P(adapter=kit)) == {
        "planner": "planning", "review": "review", "deep-review": "review",
        "visual-review": "review"}
    assert AN.skills(_P(adapter=au))["luau"] == "au-luau-development"
    assert AN.skills(_P(adapter=kit))["luau"] == "roblox-luau"
    assert AN.skills(_P(adapter=gen))["asset"] == "au-blender-asset"
    assert AN.skill(SimpleNamespace(raw={"adapter": {"module": KIT_ADAPTER}}), "asset") == \
        "roblox-blender-asset"


def test_helpers_and_lanes_defaults_follow_the_project():
    from foundry_coordinator.helpers import HelperManager
    from foundry_coordinator import lanes as L
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    kit = _P({"automation": {}}, RobloxGameAdapter.__new__(RobloxGameAdapter))
    au = _P({"automation": {}}, AnimalUprisingAdapter.__new__(AnimalUprisingAdapter))
    hk, ha = HelperManager.settings(kit), HelperManager.settings(au)
    assert hk["agent"] == "helper" and ha["agent"] == "au-helper"
    assert "planner" in hk["child_purposes"] and "au-planner" in ha["child_purposes"]
    explicit = _P({"helpers": {"agent": "my-helper", "child_purposes": {"x": "review"}}},
                  kit.adapter)
    hs = HelperManager.settings(explicit)
    assert hs["agent"] == "my-helper" and hs["child_purposes"] == {"x": "review"}
    lk, la = L.settings(kit), L.settings(au)
    assert lk["lanes"]["proposer"]["skills"] == ["roblox-luau", "roblox-architecture"]
    assert lk["lanes"]["prework"]["ui_skills"] == ["roblox-ui"]
    assert lk["lanes"]["visual"]["skills"] == ["roblox-ui"] and lk["code_skills"][0] == \
        "roblox-luau"
    assert la["lanes"]["proposer"]["skills"] == ["au-luau-development", "au-roblox-development"]
    assert la["lanes"]["visual"]["skills"] == ["au-ui-review"]
    own = _P({"lanes": {"proposer": {"skills": ["mine"]}}}, kit.adapter)
    assert L.settings(own)["lanes"]["proposer"]["skills"] == ["mine"]


def test_helper_guidance_names_the_projects_helper_agent():
    from foundry_coordinator.helpers import HelperManager
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    P = _P({}, RobloxGameAdapter.__new__(RobloxGameAdapter))
    text = HelperManager.request_guidance(SimpleNamespace(settings=HelperManager.settings), P)
    assert "Don't start helper through your task tool" in text and "au-helper" not in text


def test_builder_values_come_from_the_project():
    from foundry_coordinator import builder as B
    au = SimpleNamespace(raw={"adapter": {"module": AU_ADAPTER}, "builder": {"enabled": True}},
                         id="animaluprising", name="AnimalUprising")
    kit = SimpleNamespace(raw={"adapter": {"module": KIT_ADAPTER}, "builder": {"enabled": True},
                               "roblox": {"secrets_dir_deny": "D:/keys/*"}},
                          id="crash", name="Crashmageddon")
    sa, sk = B.settings(au), B.settings(kit)
    assert (sa["agent"], sa["skill"], sa["game"]) == ("au-builder", "au-blender-asset",
                                                       "Animal Uprising")
    assert (sk["agent"], sk["skill"], sk["game"], sk["secrets_deny"]) == (
        "builder", "roblox-blender-asset", "Crashmageddon", "D:/keys/*")
    ba, bk = B.agent_block(au, None, "C:/w"), B.agent_block(kit, None, "C:/w")
    assert ba["prompt"] == B.PROMPT                         # AU's prompt is unchanged
    assert "of Crashmageddon." in bk["prompt"] and "roblox-blender-asset skill" in bk["prompt"]
    assert "Animal Uprising" not in bk["prompt"]
    assert bk["permission"]["read"]["D:/keys/*"] == "deny"
    assert bk["permission"]["skill"]["roblox-blender-asset"] == "allow"
    own = SimpleNamespace(raw={"builder": {"enabled": True, "agent": "b2", "game": "G",
                                           "skill": "s", "secrets_deny": "X/*"}}, id="x")
    assert B.settings(own)["agent"] == "b2" and B.settings(own)["game"] == "G"
    assert B.notice(kit, "AS-1").count("`builder`") == 2


def test_media_gen_3d_brief_names_the_projects_asset_skill(monkeypatch):
    from foundry_coordinator import services as SV
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    monkeypatch.setattr(SV, "models3d_allowed", lambda P, needs: True)
    monkeypatch.setattr(SV, "media_gen_upload_url", lambda: "http://m/upload")
    kit = _P({}, RobloxGameAdapter.__new__(RobloxGameAdapter))
    assert "the roblox-blender-asset rules" in SV.models3d_brief(kit, ["blender"])
    assert "the au-blender-asset rules" in SV.models3d_brief(_P({}, None), ["blender"])


def test_advisory_preflight_looks_for_the_projects_planner():
    import inspect
    from foundry_coordinator import advisory
    src = inspect.getsource(advisory.AdvisoryMixin._preflight)
    assert 'agent_names.agent(P, "planner")' in src and '"au-planner" in' not in src


# ----------------------------------------------------------------------- profile loader

def _profile(tmp_path, adapter, extra=""):
    from foundry_coordinator.profile import load
    from tests.coordinator.helpers import write_profile
    n = len(list((tmp_path / "profiles").glob("p*"))) if (tmp_path / "profiles").is_dir() else 0
    (tmp_path / "ws").mkdir(exist_ok=True)
    f = write_profile(tmp_path, f"p{n}", tmp_path / "ws",
                      extra=f'[adapter]\nmodule = "{adapter}"\n' + extra)
    return load(str(f))


def test_loader_module_defaults_keep_au_and_give_a_kit_game_the_kit(tmp_path):
    au = _profile(tmp_path, AU_ADAPTER, "[fast_lane]\nenabled = true\n"
                                        "[studio_calls]\nenabled = true\n")
    assert au.fast_lane["gate_module"] == AU_GATE
    assert au.studio_calls["runner_module"] == AU_GATE
    assert au.fast_lane["runner_captures"] == ["docs/evidence/UI-v3/{task}/**"]
    kit = _profile(tmp_path, KIT_ADAPTER, "[fast_lane]\nenabled = true\n"
                                          "[studio_calls]\nenabled = true\n"
                                          "[roblox]\nevidence_folder = \"docs/ev/{task}\"\n")
    assert kit.fast_lane["gate_module"] == KIT_GATE
    assert kit.studio_calls["runner_module"] == KIT_GATE
    assert kit.fast_lane["runner_captures"] == ["docs/ev/{task}/**"]
    bare = _profile(tmp_path, KIT_ADAPTER, "[fast_lane]\nenabled = true\n")
    assert bare.fast_lane["runner_captures"] == ["docs/evidence/{task}/**"]
    other = _profile(tmp_path, "foundry_coordinator.adapters.project:GenericAdapter",
                     "[fast_lane]\nenabled = true\n")
    assert other.fast_lane["gate_module"] == AU_GATE      # any other profile: unchanged
    assert other.fast_lane["runner_captures"] == ["docs/evidence/UI-v3/{task}/**"]
    own = _profile(tmp_path, AU_ADAPTER, "[fast_lane]\nenabled = true\n"
                                         f'gate_module = "{KIT_GATE}"\n')
    assert own.fast_lane["gate_module"] == KIT_GATE         # an explicit value wins


# ----------------------------------------------------------------------- Studio sync hook

def test_studio_sync_hook_is_the_kits(tmp_path):
    from foundry_coordinator.adapters.project import GenericAdapter
    from foundry_coordinator.adapters.base import TaskSpec
    spec = TaskSpec(project_id="g", task_id="T1", title="t", spec="", scope=[])
    gen = GenericAdapter.__new__(GenericAdapter)
    gen.p = SimpleNamespace(raw={"roblox": {"studio_sync": "manual"}})
    assert gen.studio_sync_for(spec, "implement") == "rojo"     # no Studio: lifts nothing
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    kit = RobloxGameAdapter.__new__(RobloxGameAdapter)
    kit.p = type("Pr", (), {})()
    kit.p.raw, kit.p.id = {"roblox": {"studio_sync": "manual"}}, "g"
    assert kit.studio_sync_for(spec, "implement") == "manual"
    assert kit.studio_sync_for(spec, "closeout") == "rojo"


# ----------------------------------------------------------------------- other readers

def test_shared_lune_env_uses_the_games_names(tmp_path):
    from foundry_coordinator.studio_calls import shared_lune_env
    sc = {"shared_lune_cache": True, "shared_lune_cache_workstation": True}
    au = SimpleNamespace(id="animaluprising", studio_calls=sc,
                         raw={"adapter": {"module": AU_ADAPTER}})
    kit = SimpleNamespace(id="crash", studio_calls=sc,
                          raw={"adapter": {"module": KIT_ADAPTER}, "roblox": {"env_prefix": "CR"}})
    assert list(shared_lune_env(au, str(tmp_path))) == ["AU_LUNE_CACHE_DIR"]
    assert sorted(shared_lune_env(kit, str(tmp_path))) == ["CR_LUNE_CACHE_DIR",
                                                           "GAME_LUNE_CACHE_DIR"]


def test_lane_lune_job_sets_the_games_env(tmp_path, monkeypatch):
    from foundry_client import lane as LN
    seen = {}
    agent = LN.LaneHost.__new__(LN.LaneHost)
    monkeypatch.setattr(agent, "worktree_of", lambda p, l: str(tmp_path), raising=False)
    monkeypatch.setattr(agent, "_wait_toolchain", lambda *a: None, raising=False)
    monkeypatch.setattr(agent, "_tool_path", lambda: "", raising=False)
    monkeypatch.setattr(agent, "key", lambda p, l: f"{p}/{l}", raising=False)
    monkeypatch.setattr(LN.shutil, "which", lambda *a, **k: "lune")
    monkeypatch.setattr(LN, "LUNE_CACHE", str(tmp_path / "cache"))

    def sub(argv, run, log, **kw):
        seen.update(kw["env"])
        return 0
    monkeypatch.setattr(agent, "_sub", sub, raising=False)
    say = lambda s: None                                         # noqa: E731
    agent._lune("crash", "t1", {"workers": 3, "env_prefixes": ["CR", "GAME"]}, say,
                {"cancel": False}, None)
    assert set(seen) == {"CR_LUNE_CACHE_DIR", "GAME_LUNE_CACHE_DIR", "CR_LUNE_WORKERS",
                         "GAME_LUNE_WORKERS"}
    seen.clear()
    agent._lune("au", "t1", {"workers": 2}, say, {"cancel": False}, None)
    assert set(seen) == {"AU_LUNE_CACHE_DIR", "AU_LUNE_WORKERS"}       # AU: as before
    seen.clear()
    agent._lune("x", "t1", {"env_prefixes": ["bad name;"]}, say, {"cancel": False}, None)
    assert set(seen) == {"AU_LUNE_CACHE_DIR"}


def test_resources_and_doctor_know_the_kit(tmp_path):
    from foundry_client import resources
    assert resources.classify("python", f"python -m {KIT_GATE} --repo x calls") == \
        "studio_check"
    assert resources.classify("python", f"python -m {AU_GATE} --repo x calls") == \
        "studio_check"
    from foundry_client import doctor as D
    root = tmp_path / "projects"
    (root / "crash").mkdir(parents=True)
    (root / "crash" / "project.toml").write_text(
        f'id = "crash"\n[adapter]\nmodule = "{KIT_ADAPTER}"\n[roblox]\nstudio_sync = "manual"\n',
        encoding="utf-8")
    (root / "other").mkdir()
    (root / "other" / "project.toml").write_text(
        'id = "other"\n[adapter]\nmodule = "x.y:Generic"\n', encoding="utf-8")
    cfg = {"workspace": {"profiles": str(root)}, "client": {"state_dir": str(tmp_path / "s")}}
    modes = D._project_sync_modes(cfg)
    assert modes == {"crash": "manual"}


def test_kilo_track_never_hides_the_kit_core_skills():
    from foundry_coordinator import kilo_config as K
    assert K.KIT_CORE_SKILLS >= {"roblox-fast-lane", "roblox-runtime-gate",
                                 "roblox-sprint-resume", "roblox-blender-asset"}
    import inspect
    src = inspect.getsource(K)
    assert "k not in KIT_CORE_SKILLS" in src


def test_slot_stop_kills_both_runner_names(monkeypatch):
    from foundry_coordinator import slots
    sent = []
    monkeypatch.setattr(slots, "_docker", lambda slot, cmd, timeout=0: sent.append(cmd))
    slots.stop({"name": "slot-1"})
    assert "projects.animaluprising.studio_gate" in sent[0]
    assert "projects.roblox.studio_gate" in sent[0]


# ----------------------------------------------------------------------- the kit's runner

_GATE_KEYS = ("MODULE", "ENV_PREFIX", "DEVICES", "SIZE_NAMES", "DESKTOP_DEVICE", "RUN_LAST",
              "EVIDENCE_FOLDER", "LOCK_ENV", "LOCK_DEFAULT", "PROJECT_ID", "PLACE_WORD")


@pytest.fixture()
def gate(monkeypatch):
    m = importlib.import_module(KIT_GATE)
    saved = {k: getattr(m, k) for k in _GATE_KEYS}
    monkeypatch.setenv("FOUNDRY_GATE_BRIDGE_PORT", "x")       # records the undo
    monkeypatch.delenv("FOUNDRY_GATE_BRIDGE_PORT")
    for k in ("GAME_LOCK_DIR", "CR_LOCK_DIR", "AU_LOCK_DIR"):
        monkeypatch.delenv(k, raising=False)
    m.apply_profile(module=m.GENERIC_MODULE, env_prefix="GAME", devices=[], run_last=[],
                    evidence_folder="docs/evidence/{task}", lock_env=("GAME_LOCK_DIR",),
                    lock_default="", project_id="", place_word="the game's")
    yield m
    for k, v in saved.items():
        setattr(m, k, v)
    m._build_snippets()


def test_kit_runner_generic_profile_and_game_toml(gate, tmp_path):
    m = gate
    assert m.MODULE == KIT_GATE and m.ENV_PREFIX == "GAME"
    assert [d[0] for d in m.DEVICES][:1] == ["GAME_1920x1080"] or \
        all(d[0].startswith("GAME_") for d in m.DEVICES)
    assert m.RUN_LAST == set()
    assert m.evidence_dir("R", "UI-1").replace("\\", "/") == "R/docs/evidence/UI-1"
    (tmp_path / "game.toml").write_text(
        '[game]\nname = "Crash"\nproject_id = "crash"\nenv_prefix = "CR"\n'
        '[ports]\npush_bridge = 34999\n'
        '[gate]\nrun_last_suites = ["S9"]\nevidence_folder = "docs/ev/{task}"\n',
        encoding="utf-8")
    m.configure_from(str(tmp_path))
    import os
    assert m.ENV_PREFIX == "CR" and m.PROJECT_ID == "crash" and m.RUN_LAST == {"S9"}
    assert all(d[0].startswith("CR_") for d in m.DEVICES)
    assert m.LOCK_ENV == ("CR_LOCK_DIR", "GAME_LOCK_DIR")
    assert os.environ["FOUNDRY_GATE_BRIDGE_PORT"] == "34999"
    if os.name == "nt":
        assert m.lock_dir() == "C:/Roblox/_scratch/crash"
    os.environ["GAME_LOCK_DIR"] = str(tmp_path)
    try:
        assert m.lock_dir() == str(tmp_path)
    finally:
        del os.environ["GAME_LOCK_DIR"]
    a = SimpleNamespace(env_prefix="", devices="X_100x200", run_last="", evidence_folder="",
                        lock_dir=str(tmp_path / "l"))
    m.configure_from(str(tmp_path), a)
    assert m.DEVICES == [("X_100x200", 100, 200)] and m.RUN_LAST == set()
    assert m.lock_dir() == str(tmp_path / "l")


def test_au_shim_profile_is_aus(gate):
    m = gate
    m.apply_profile(**m.AU_PROFILE)
    assert m.MODULE == AU_GATE and m.RUN_LAST == {"S46"}
    assert all(d[0].startswith("AU_") for d in m.DEVICES)
    assert m.EVIDENCE_FOLDER == "docs/evidence/UI-v3/{task}"
    assert m.lock_dir() == "C:/Roblox/_scratch"


# ----------------------------------------------------------------------- schema + preset

def test_schema_has_the_roblox_table_and_alias_fields():
    from foundry_automation import schema as S
    fields = {f.key: f for f in S.FIELDS}
    rb = [k for k in fields if k.startswith("roblox.")]
    assert len(rb) >= 25 and "roblox.agent_prefix" in fields and "roblox.env_prefix" in fields
    assert fields["animaluprising.studio_sync"].alias_of == "roblox.studio_sync"
    # v0.181.335: every game reads it from [roblox]; AU's name is an alias now
    assert fields["animaluprising.require_rule_amendment"].alias_of == "roblox.require_rule_amendment"
    for k, f in fields.items():
        if f.alias_of:
            assert f.alias_of in fields, k
    assert fields["helpers.agent"].default == "" and fields["builder.agent"].default == ""
    for k in ("builder.game", "builder.skill", "builder.secrets_deny"):
        assert k in fields
    # the schema defaults stay AU's (every existing profile keeps them); a kit game gets the
    # kit's in the loader
    assert S.FAST_LANE_DEFAULTS["gate_module"] == AU_GATE


def test_preset_rename_keeps_the_old_id():
    from foundry_router import profiles
    assert "kilo-default" in profiles.PROFILES and "animaluprising-kilo" not in profiles.PROFILES
    assert profiles.canonical("animaluprising-kilo") == "kilo-default"
    assert profiles.PROFILES["kilo-default"]["stamp_id"] == "animaluprising-kilo"


# ----------------------------------------------------------------------- review fixes

def test_a_real_profile_of_a_kit_game_gets_kit_names(tmp_path):
    """A loaded Profile's .adapter is the module path string, not an adapter object."""
    from foundry_coordinator import builder as B
    kit = _profile(tmp_path, KIT_ADAPTER, "[builder]\nenabled = true\n")
    au = _profile(tmp_path, AU_ADAPTER, "[builder]\nenabled = true\n")
    assert AN.prefix(kit) == "" and AN.skill(kit, "asset") == "roblox-blender-asset"
    assert AN.prefix(au) == "au-" and AN.skill(au, "asset") == "au-blender-asset"
    sk, sa = B.settings(kit), B.settings(au)
    assert sk["agent"] == "builder" and sk["skill"] == "roblox-blender-asset"
    assert "Animal Uprising" not in sk["game"]
    assert sa["agent"] == "au-builder" and sa["game"] == "Animal Uprising"


def test_runner_flags_only_for_set_keys():
    assert RS.runner_flags({"animaluprising": {"studio_sync": "manual"}}) == []
    assert RS.runner_flags({"roblox": {"run_last_suites": [], "devices": [],
                                       "evidence_folder": "", "lock_dir": ""}}) == []
    assert RS.runner_flags({"roblox": {"env_prefix": "cr", "devices": ["X_10x20"],
                                       "run_last_suites": ["S1", "S2"],
                                       "evidence_folder": "docs/e/{task}",
                                       "lock_dir": "D:/locks"}}) == [
        "--env-prefix", "CR", "--devices", "X_10x20", "--run-last", "S1,S2",
        "--evidence-folder", "docs/e/{task}", "--lock-dir", "D:/locks"]


def test_runner_commands_carry_the_game_flags(tmp_path, monkeypatch):
    from foundry_coordinator import studio_calls as SC
    from foundry_coordinator.fast_lane import FastLane
    au = SimpleNamespace(id="au", profile=SimpleNamespace(
        raw={"adapter": {"module": AU_ADAPTER}}, workspace="W", fast_lane={}, studio_calls={}))
    lk = SimpleNamespace(id="au", profile=SimpleNamespace(
        raw={"adapter": {"module": AU_ADAPTER}, "roblox": {"lock_dir": "D:/l"}}, workspace="W",
        fast_lane={}, studio_calls={}))
    assert SC.game_flags(au) == [] and SC.game_flags(lk) == ["--lock-dir", "D:/l"]
    monkeypatch.setattr("foundry_coordinator.fast_lane.settings",
                        lambda P: {"gate_module": AU_GATE})
    fl = FastLane.__new__(FastLane)
    assert "--lock-dir" not in fl._runner(au, "r1")
    cmd = fl._runner(lk, "r1")
    assert cmd[cmd.index("--lock-dir") + 1] == "D:/l"
    # the pipeline passes them on to the runner it starts, before the subcommand
    a = SimpleNamespace(game_flags='["--lock-dir", "D:/l"]')
    assert SC._flags_of(a) == ["--lock-dir", "D:/l"]
    assert SC._flags_of(SimpleNamespace(game_flags="")) == []
    assert SC._flags_of(SimpleNamespace(game_flags="not json")) == []
    p = SC._pipeline_parser().parse_args(["pipeline", "--repo", "R", "--sprint", "T1",
                                          "--run-id", "x", "--game-flags", '["--lock-dir","D"]'])
    assert SC._flags_of(p) == ["--lock-dir", "D"]


def test_the_coordinator_reads_the_projects_own_lock(tmp_path, monkeypatch):
    from foundry_coordinator import studio_calls as SC
    m = importlib.import_module(KIT_GATE)
    ad = SimpleNamespace(_lock_dir=lambda: str(tmp_path))
    assert SC._lock_file(SimpleNamespace(adapter=ad)) == str(tmp_path / "studio.lock")
    assert SC._lock_file(SimpleNamespace(adapter=None)) == ""
    lf = str(tmp_path / "studio.lock")
    (tmp_path / "studio.lock").write_text(f"{m.STUDIO_LOCK_OWNER} 2026 T1 calls\n",
                                          encoding="utf-8")
    assert m.studio_lock_read(lf).split()[2] == "T1"
    assert not m.studio_lock_release("T2", path=lf)
    assert m.studio_lock_release("T1", path=lf) and not (tmp_path / "studio.lock").exists()


def test_au_runner_captures_follow_a_set_evidence_folder(tmp_path):
    au = _profile(tmp_path, AU_ADAPTER, "[fast_lane]\nenabled = true\n"
                                        "[roblox]\nevidence_folder = \"docs/x/{task}\"\n")
    assert au.fast_lane["runner_captures"] == ["docs/x/{task}/**"]
    assert au.fast_lane["gate_module"] == AU_GATE


def test_guardlib_is_dropped_only_for_another_project(tmp_path, monkeypatch):
    import sys
    from foundry_coordinator.projects.roblox import adapter as RA
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter

    def ws(name):
        g = tmp_path / name / "tools" / "guard"
        g.mkdir(parents=True)
        (g / "guardlib.py").write_text(f"WHO = {name!r}\n", encoding="utf-8")
        (g / "done_check.py").write_text("import guardlib\nWHO = guardlib.WHO\n",
                                         encoding="utf-8")
        return str(tmp_path / name)

    def adapter(pid, root):
        a = RobloxGameAdapter.__new__(RobloxGameAdapter)
        a.p, a._dc = SimpleNamespace(id=pid, workspace=root), None
        return a

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "guardlib", raising=False)
    monkeypatch.setattr(RA, "_GUARDLIB_OWNER", {})
    main, track, other = ws("main"), ws("track"), ws("other")
    assert adapter("au", main)._done_check_module().WHO == "main"
    assert adapter("au", track)._done_check_module().WHO == "main"     # same project: shared
    assert adapter("crash", other)._done_check_module().WHO == "other"  # another game: its own
    sys.modules.pop("guardlib", None)
