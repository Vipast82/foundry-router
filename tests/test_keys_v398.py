"""v0.181.398: components, checks and tools get the keys they name. Made-up values throughout."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from foundry_platform import keys as K
from tests.client.test_client_w5 import cfg, mk            # noqa: F401  (cfg: a fixture)

MINE = {"FOUNDRY_COORDINATOR_KEY": "v-coord", "FOUNDRY_CLIENT_KEY": "v-client", "FOUNDRY_OWNER_KEY": "v-owner",
        "FOUNDRY_KEY": "v-media", "FOUNDRY_KEY_KILO": "v-kilo", "FOUNDRY_TRAINING_KEY": "v-train",
        "KILO_SERVER_PASSWORD": "v-kpw", "OPENCODE_SERVER_PASSWORD": "v-opw"}


@pytest.fixture(autouse=True)
def _my_keys(monkeypatch):
    for k in [k for k in os.environ if K.is_key(k)]:                # this machine's own
        monkeypatch.delenv(k)
    for k, v in MINE.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SOME_SETTING", "kept")
    monkeypatch.setattr(K, "_HELD", {})


def _keys_in(env) -> set:
    return {k for k in MINE if k in env}


# ---- the names

@pytest.mark.parametrize("name, is_one", [(n, True) for n in MINE] + [
    ("FOUNDRY_MCP_TOKEN", True), ("FOUNDRY_KEY_OPENCODE", True), ("foundry_client_key", True),
    ("KILO_SERVER_USERNAME", False), ("FOUNDRY_COORD_STATE", False), ("FOUNDRY_CLIENT_SECRET_STORE", False),
    ("FOUNDRY_CLIENT_SECRET_KILO_SERVER_PASSWORD", True), ("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX", False),
    ("FOUNDRY_MCP_TOKEN_FILE", False), ("FOUNDRY_KEY_ENV", False), ("FOUNDRY_TOKENS_MAX", False),
    ("PATH", False), ("GAME_KEY", False), ("", False)])
def test_which_variables_hold_a_key(name, is_one):
    assert K.is_key(name) is is_one


def test_without_and_keep():
    env = K.without(keep=("FOUNDRY_KEY",))
    assert _keys_in(env) == {"FOUNDRY_KEY"} and env["SOME_SETTING"] == "kept" and "PATH" in {k.upper() for k in env}
    assert K.without({"FOUNDRY_KEY": "a", "B": "c"}) == {"B": "c"}
    assert _keys_in(os.environ) == set(MINE)                       # this process's own is untouched


def test_hold_takes_them_out_and_get_still_reads_them(monkeypatch):
    monkeypatch.setenv("GAME_FOUNDRY_KEY", "v-named")
    taken = K.hold(["GAME_FOUNDRY_KEY", "", "NOT_SET_AT_ALL"])
    try:
        assert set(MINE) | {"GAME_FOUNDRY_KEY"} == set(taken)
        assert not _keys_in(os.environ) and "GAME_FOUNDRY_KEY" not in os.environ
        assert K.get("FOUNDRY_COORDINATOR_KEY") == "v-coord" and K.get("GAME_FOUNDRY_KEY") == "v-named"
        assert K.get("NOT_SET_AT_ALL") == "" and K.get("", "d") == "d"
        assert K.held()["KILO_SERVER_PASSWORD"] == "v-kpw"
        os.environ["FOUNDRY_KEY"] = "newer"                         # set again later: that one counts
        assert K.get("FOUNDRY_KEY") == "newer"
    finally:
        for n in taken:
            os.environ[n] = {**MINE, "GAME_FOUNDRY_KEY": "v-named"}[n]   # (the fixture's patcher ends it)


# ---- the client's components

class _Popen:
    pid = 4242

    def __init__(self, argv, **kw):
        _Popen.env = kw["env"]

    def poll(self):
        return None


def _started(cfg, name, monkeypatch, tmp_path, config: str = "", own: str = "") -> dict:
    """The environment the real Manager hands a component."""
    from foundry_client import secrets
    monkeypatch.setattr(secrets, "env_for", lambda names: {n: f"stored-{n}" for n in names or []})
    monkeypatch.setattr(secrets, "get", lambda n: "x")
    if config:
        (Path(cfg["workspace"]["game"]) / ("kilo.jsonc" if name == "kilo" else "opencode.jsonc")).write_text(config, encoding="utf-8")
    if own:
        d = tmp_path / "xdg" / name
        d.mkdir(parents=True)
        (d / f"{name}.jsonc").write_text(own, encoding="utf-8")
    m = mk(cfg)
    m.popen = _Popen
    pr = m.procs[name]
    pr.spec.problem = ""
    pr.spec.argv = pr.spec.argv or [sys.executable]
    m._launch(pr)
    return _Popen.env


def test_kilo_gets_its_own_keys_and_those_its_config_names(cfg, monkeypatch, tmp_path):  # noqa: F811
    env = _started(cfg, "kilo", monkeypatch, tmp_path,
                   config='{"provider": {"foundry": {"options": {"apiKey": "{env:FOUNDRY_KEY_KILO}"}}}}',
                   own='{"mcp": {"media": {"environment": {"K": "{env:FOUNDRY_KEY}"}},'
                       ' "foundry-owner": {"headers": {"Authorization": "Bearer {env:FOUNDRY_OWNER_KEY}"}}}}')
    assert _keys_in(env) == {"KILO_SERVER_PASSWORD", "FOUNDRY_KEY_KILO", "FOUNDRY_KEY"}
    assert env["KILO_SERVER_PASSWORD"] == "stored-KILO_SERVER_PASSWORD" and env["FOUNDRY_KEY_KILO"] == "v-kilo"
    assert env["SOME_SETTING"] == "kept"
    log = next((p for p in Path(mk(cfg).log_dir).glob("kilo.log")), None)
    text = log.read_text(encoding="utf-8", errors="replace")
    assert "not passed on" in text and "FOUNDRY_OWNER_KEY" in text and "FOUNDRY_CLIENT_KEY" in text
    assert not [v for v in MINE.values() if v in text]             # names, never a value


def test_a_component_that_names_nothing_gets_no_key(cfg, monkeypatch, tmp_path):  # noqa: F811
    assert _keys_in(_started(cfg, "rojo", monkeypatch, tmp_path)) == set()


def test_the_coordinator_and_the_supervisor_get_what_the_profiles_name(cfg, monkeypatch, tmp_path):  # noqa: F811
    usual = {"FOUNDRY_COORDINATOR_KEY", "FOUNDRY_TRAINING_KEY", "KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD"}
    for name in ("coordinator", "supervisor"):
        assert _keys_in(_started(cfg, name, monkeypatch, tmp_path)) == usual, name
    monkeypatch.setenv("FOUNDRY_TELEMETRY_KEY", "v-tele")
    monkeypatch.setenv("FOUNDRY_SECOND_KEY", "v-second")
    root = tmp_path / "profiles-of-this-test"
    for pid, text in (("one", '[telemetry]\nkey_env = "FOUNDRY_TELEMETRY_KEY"\n[foundry]\nkey_env = "FOUNDRY_OWNER_KEY"\n'),
                      ("two", '[clients.a]\npassword_env = "FOUNDRY_SECOND_KEY"\n'), ("bad", "not toml [")):
        (root / pid).mkdir(parents=True)
        (root / pid / "project.toml").write_text(text, encoding="utf-8")
    cfg["workspace"]["profiles"] = str(root)
    for name in ("coordinator", "supervisor"):
        env = _started(cfg, name, monkeypatch, tmp_path)
        assert _keys_in(env) == usual and env["FOUNDRY_TELEMETRY_KEY"] == "v-tele"      # not the Owner's
        assert env["FOUNDRY_SECOND_KEY"] == "v-second", name


def test_a_kilo_with_the_media_adapter_gets_its_key_and_the_doctor_agrees(cfg, monkeypatch, tmp_path):  # noqa: F811
    from foundry_client import doctor as D
    monkeypatch.setattr(D, "_user_env_has_key", lambda: True)
    plain = '{"mcp": {"other": {"command": ["x"]}}}'
    env = _started(cfg, "kilo", monkeypatch, tmp_path, config=plain)
    assert "FOUNDRY_KEY" not in env and D._key_available(["x"], {}, cfg) is False
    env = _started(cfg, "kilo", monkeypatch, tmp_path,
                   config='{"mcp": {"foundry-media": {"command": ["python", "foundry_media_mcp.py"]}}}')
    assert env["FOUNDRY_KEY"] == "v-media" and D._key_available(["x"], {}, cfg) is True


def test_config_files_in_the_programs_own_folder_count(cfg, monkeypatch, tmp_path):  # noqa: F811
    from foundry_client import components as C
    d = Path(cfg["workspace"]["game"]) / ".kilo"
    d.mkdir()
    (d / "kilo.json").write_text('{"k": "{env:FOUNDRY_KEY_KILO}", "o": "{env:FOUNDRY_OWNER_KEY}"}', encoding="utf-8")
    got = C.keys_from_the_user(cfg, "kilo")
    assert "FOUNDRY_KEY_KILO" in got and "FOUNDRY_OWNER_KEY" not in got
    assert "KILO_SERVER_PASSWORD" in got and "OPENCODE_SERVER_PASSWORD" not in got         # its own


def test_config_the_environment_points_to_or_holds_counts(cfg, monkeypatch, tmp_path):  # noqa: F811
    from foundry_client import components as C
    (tmp_path / "more").mkdir()
    (tmp_path / "more" / "kilo.json").write_text('{"k": "{env:FOUNDRY_KEY_KILO}"}', encoding="utf-8")
    monkeypatch.setenv("KILO_CONFIG_DIR", str(tmp_path / "more"))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"k": "{env:FOUNDRY_CLIENT_KEY}"}')
    assert "FOUNDRY_KEY_KILO" in C.keys_from_the_user(cfg, "kilo")
    assert "FOUNDRY_CLIENT_KEY" in C.keys_from_the_user(cfg, "opencode")


def test_settings_that_already_name_the_owners_key_do_not_pass_it_on(cfg, monkeypatch, tmp_path):  # noqa: F811
    cfg["components"]["kilo"]["secrets"] = ["KILO_SERVER_PASSWORD", "FOUNDRY_OWNER_KEY"]
    assert _keys_in(_started(cfg, "kilo", monkeypatch, tmp_path)) == {"KILO_SERVER_PASSWORD"}


@pytest.mark.skipif(os.name != "nt", reason="only Windows takes a variable's name in any case")
def test_the_owners_key_in_lower_case_is_the_owners_key_on_windows(cfg, monkeypatch, tmp_path):  # noqa: F811
    from foundry_client import config as CF
    env = _started(cfg, "kilo", monkeypatch, tmp_path, config='{"k": "{env:foundry_owner_key}"}')
    assert _keys_in(env) == {"KILO_SERVER_PASSWORD"}
    cfg["components"]["kilo"]["secrets"] = ["foundry_owner_key"]
    assert [e for e in CF.validate(cfg) if CF.OWNER_KEY in e]
    assert not {k for k in _started(cfg, "kilo", monkeypatch, tmp_path) if k.upper() == CF.OWNER_KEY}


def test_the_settings_refuse_the_owners_key_and_the_page_has_the_field(cfg):  # noqa: F811
    from foundry_automation import owner_agent as OA
    from foundry_client import config as CF
    assert CF.OWNER_KEY == OA.KEY_ENV
    before = CF.validate(cfg)
    cfg["components"]["kilo"]["secrets"] = ["KILO_SERVER_PASSWORD", CF.OWNER_KEY]
    assert [e for e in CF.validate(cfg) if e not in before and CF.OWNER_KEY in e]
    page = (Path(CF.__file__).parent / "static" / "client.html").read_text(encoding="utf-8")
    for n in CF.COMPONENTS:
        assert f'["components.{n}.secrets", ' in page


@pytest.mark.skipif(os.name != "nt", reason="only Windows takes a variable's name in any case")
def test_a_name_in_lower_case_is_found_on_windows():
    taken = K.hold(["game_foundry_x"])
    try:
        assert K.get("foundry_coordinator_key") == "v-coord"
    finally:
        os.environ.update({n: MINE[n] for n in taken})
    assert "FOUNDRY_KEY" in K.without(keep=("foundry_key",))


# ---- the coordinator

def test_a_profile_names_its_variables_and_reads_them_when_held(tmp_path):
    from foundry_coordinator.profile import Profile
    P = Profile.__new__(Profile)
    P.raw = {"foundry": {"url": "u", "key_env": "FOUNDRY_COORDINATOR_KEY"},
             "clients": {"kilo": {"password_env": "KILO_SERVER_PASSWORD", "username_env": "WHO"}},
             "list": [{"token_env": "GAME_TOKEN"}]}
    assert P.key_names() == {"FOUNDRY_COORDINATOR_KEY", "KILO_SERVER_PASSWORD", "GAME_TOKEN"}
    taken = K.hold(P.key_names())
    try:
        assert P.secret(P.raw["foundry"], "key") == "v-coord"
        assert P.secret(P.raw["clients"]["kilo"], "password") == "v-kpw" and P.secret({}, "key") == ""
    finally:
        os.environ.update({n: MINE[n] for n in taken})


def test_run_holds_the_keys_before_anything_is_started():
    import inspect
    from foundry_coordinator import cli
    src = inspect.getsource(cli)
    at = src.index('    if a.cmd == "run":\n')
    body = src[at:at + 2500]
    assert body.index("s.claim_owner(") < body.index("_hold_keys(c)") < body.index("_tell_start(c)")
    tick = src[src.index('    if a.cmd == "tick":\n'):at]
    assert tick.index("_hold_keys(c)") < tick.index("c.tick()")


def test_what_the_coordinator_holds_comes_from_its_projects(monkeypatch):
    from types import SimpleNamespace as NS
    from foundry_coordinator import cli
    monkeypatch.setenv("GAME_TOKEN", "v-game")
    cli._hold_keys(NS(projects={"p": NS(profile=NS(key_names=lambda: {"GAME_TOKEN"}))}))
    assert "GAME_TOKEN" not in os.environ and not _keys_in(os.environ)
    assert K.get("GAME_TOKEN") == "v-game" and K.get("FOUNDRY_CLIENT_KEY") == "v-client"
    for n, v in K.held().items():
        os.environ[n] = v


def test_a_check_of_the_project_starts_without_the_coordinators_keys(tmp_path):
    """Through the function that runs a project's own checks, with a real child."""
    from foundry_coordinator.adapters import verify_cmd as V
    from foundry_coordinator.profile import Check
    script = tmp_path / "check.py"
    script.write_text("import os\nprint('SEEN', sorted(k for k in os.environ if k.startswith(('FOUNDRY_', 'KILO_', "
                      "'OPENCODE_')) and ('KEY' in k or 'PASSWORD' in k)), os.environ.get('SOME_SETTING'))\n",
                      encoding="utf-8")
    taken = K.hold()
    try:
        r = V.run_check(Check("c", ["{python}", str(script)]), str(tmp_path), "T1", "a" * 40, "",
                        str(tmp_path / "state"), "p")
        text = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "state").rglob("*.log"))
        assert "SEEN [] kept" in text, (r, text)
    finally:
        os.environ.update({n: MINE[n] for n in taken})


def test_the_training_import_gets_them():
    import inspect
    from foundry_coordinator import training_hook
    assert "{**os.environ, **KEYS.held()}" in inspect.getsource(training_hook)


def test_the_studio_relay_starts_a_server_without_keys():
    import inspect
    from foundry_client import mcp_relay
    src = inspect.getsource(mcp_relay)
    at = src.index("p = subprocess.Popen(argv, stdin=subprocess.PIPE")
    assert "env=KEYS.without()" in src[at:at + 250]


# ---- the lane agent

def test_the_lane_agent_starts_its_tools_without_its_keys(tmp_path, monkeypatch):
    from foundry_client import lane as L
    seen = {}

    class P:
        returncode = 0

        def __init__(self, argv, **kw):
            seen.update(kw["env"])
            raise OSError("not started in this test")
    monkeypatch.setattr(L.subprocess, "Popen", P)
    agent = L.LaneHost.__new__(L.LaneHost)
    with open(tmp_path / "log", "w", encoding="utf-8") as log:
        for base in (None, {**os.environ, "PATH": "tools"}):
            seen.clear()
            try:
                agent._sub(["git", "status"], {"cancel": False, "log": []}, log, base_env=base)
            except OSError:
                pass
            assert seen and _keys_in(seen) == set() and seen["SOME_SETTING"] == "kept"
    # and the git of a lane, asked for by the coordinator
    asked = {}

    def run(argv, **kw):
        asked.update(kw["env"])
        raise OSError("not started in this test")
    monkeypatch.setattr(L.subprocess, "run", run)
    monkeypatch.setattr(L.LaneHost, "worktree_of", lambda self, p, n: str(tmp_path))
    monkeypatch.setattr(L.LaneHost, "lanes", lambda self: {})
    try:
        agent.git("p", "one", ["status"])
    except (OSError, L.LaneError):
        pass
    assert asked and _keys_in(asked) == set() and asked["SOME_SETTING"] == "kept"


# ---- the roles

def test_no_role_may_call_the_owner_tools_and_an_owners_rule_cannot_lift_it():
    from foundry_automation import owner_agent as OA
    from foundry_automation import role_rules as RR
    assert f"{OA.NAME}_*" in RR.OWNER_TOOLS
    for pat in RR.OWNER_TOOLS:
        assert [d for d in RR.HARD_DENIES if d["permission"] == pat and d["action"] == "deny"]
    for name in ("FOUNDRY_OWNER_KEY", "FOUNDRY_CLIENT_KEY", "FOUNDRY_KEY_KILO"):
        assert any(RR.wildcard(f"echo {name}", p) for p in RR._SECRET_BASH), name
    # an allow in the project's own rules comes before it, and the last match wins
    allow = {"extra": [{"permission": f"{OA.NAME}_get_overview", "pattern": "*", "action": "allow"}]}
    for role in ("implementer", "lead"):
        for rules in (None, allow):
            got = RR.session_rules(role, rules)
            assert rules is None or any(r["permission"].endswith("_get_overview") and r["action"] == "allow" for r in got)
            assert RR.decide(got, f"{OA.NAME}_get_overview", "*")[0] == "deny", (role, rules)
