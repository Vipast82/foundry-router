"""v0.181.298 agent servers and Studio MCP safety.

A  OpenCode / Kilo: location[directory] beside the header (A1), "automations": false in the
   generated opencode.jsonc and in preflight (A2), OpenCode 2.4+ built-ins denied first in
   every 2.x session (A3), TESTED_VERSIONS warnings in preflight and doctor (A4), form
   `title` (A5), [automation] opencode_port, Kilo kept off the OpenCode port and a Kilo
   server on it named (A6), docs no longer say Kilo 7.8.27 is installed (A7).
B  Studio MCP: open_cloud_invoke and the official `subagent` hard-denied (B8), the write
   globs complete for a read-only Studio role (B9), the official-only tool list from the
   41-tool build (B10), the AU preflight wants both servers, reads opencode.jsonc and warns
   on a community version mismatch (B11), robloxstudio-mcp 3.6.0 `pending` replies settled
   with get_request_status (B12).
"""

from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

import pytest

from foundry_automation import agent_backends as AB
from foundry_automation import jsonc
from foundry_automation import role_rules as RR

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ============================================================================ A1 location

@pytest.fixture
def oc2():
    from foundry_coordinator.adapters.oc2 import Oc2Client
    from foundry_coordinator.devtools.fake_opencode import FakeOpenCode2
    fake = FakeOpenCode2(password="pw")
    url = fake.start()
    yield fake, Oc2Client(url, password="pw")
    fake.stop()


def test_a1_every_folder_call_sends_the_query_and_the_header(oc2):
    fake, c = oc2
    sid = c.start_session(directory="C:/work/pilot", title="t", persona="P", agent="build",
                          metadata={}, permissions=[])
    c.prompt(sid, "hi", directory="C:/work/pilot", persona="P", agent="build")
    c.effective_config("C:/work/pilot")
    c.forms("C:/work/pilot")
    c.reload("C:/work/pilot")
    folder = [r for r in fake.requests if r["path"] != "/api/info"]
    assert folder
    for r in folder:
        assert r["header_directory"] == "C:/work/pilot", r
        if r["path"] == "/api/location/reload":          # no `location` parameter there
            assert r["query_directory"] == ""
        else:
            assert r["query_directory"] == "C:/work/pilot", r


def test_a1_event_stream_names_the_folder_both_ways(oc2):
    fake, c = oc2
    fake.sse_events = []
    assert list(c.events("/w/pilot", timeout=5)) == []
    ev = [r for r in fake.requests if r["path"] == "/api/event"][-1]
    assert ev["query_directory"] == "/w/pilot" and ev["header_directory"] == "/w/pilot"


def test_a1_query_is_the_openapi_deep_object_form():
    from foundry_coordinator.adapters.oc2 import NO_LOCATION_QUERY, location_query
    assert location_query("C:/w") == {"location[directory]": "C:/w"}
    assert location_query("") == {}
    assert "/api/location/reload" in NO_LOCATION_QUERY


# ============================================================================ A2 automations

PROV = {"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "http://r/v1"}}


@pytest.mark.parametrize("version,written", [("", True), ("2.5.1", True), ("v2.4.0", True),
                                             ("opencode 2.3.2", False), ("2.2.1", False)])
def test_a2_automations_false_from_2_4_or_unknown(version, written):
    from foundry_coordinator import agent_config as AC
    cfg = AC.opencode_config(provider=PROV, implementer="X", dialect="oc2",
                             opencode_version=version)
    assert (cfg.get("automations") is False) is written
    assert ("automations" in cfg) is written         # 2.3.x: the key does not exist


def test_a2_never_for_opencode_1x_and_no_protocol_key():
    from foundry_coordinator import agent_config as AC
    cfg = AC.opencode_config(provider=PROV, implementer="X", dialect="oc1",
                             opencode_version="2.5.1")
    assert "automations" not in cfg
    # 2.5.1's `protocol` / `pool` exist only in the new mcp.servers form (with `disabled`);
    # Foundry writes and edits the 1.x mcp.<name>.enabled form, so neither is written
    oc2 = AC.opencode_config(provider=PROV, implementer="X", dialect="oc2")
    assert "protocol" not in json.dumps(oc2["mcp"])


def test_a2_write_asks_the_installed_version(tmp_path, monkeypatch):
    from foundry_coordinator import agent_config as AC
    src = tmp_path / "kilo.jsonc"
    src.write_text(json.dumps({"provider": {"foundry": PROV}}), encoding="utf-8")

    class P:
        workspace, client, raw, id = str(tmp_path), {"kind": "opencode"}, {}, "p"

        def persona(self, r, t):
            return "X"
    monkeypatch.setattr(AC, "installed_version", lambda: "2.3.2")
    out = AC.write(P(), provider_from=str(src), mcp_from=str(tmp_path / "none.jsonc"))
    assert '"automations"' not in out["text"]
    out = AC.write(P(), provider_from=str(src), mcp_from=str(tmp_path / "none.jsonc"),
                   opencode_version="2.5.1")
    assert jsonc.parse(out["text"].split("\n", 1)[1])["automations"] is False


def test_a2_preflight_warns_without_automations_false(oc2):
    fake, c = oc2
    rows = {r[1]: r for r in c.preflight("/w")}
    # the fake reports "fake-2.3.2": automations are opt-in there
    assert rows["automations"][0] == "PASS" and "before 2.4.0" in rows["automations"][2]
    fake.config_docs[0]["info"]["automations"] = True
    c.health = lambda: {"healthy": True, "version": "2.5.1"}
    assert {r[1]: r for r in c.preflight("/w")}["automations"][0] == "WARN"
    fake.config_docs[0]["info"]["automations"] = False
    assert {r[1]: r for r in c.preflight("/w")}["automations"][0] == "PASS"


# ============================================================================ A3 built-ins

def test_a3_builtins_are_denied_first_in_every_2x_session(oc2):
    fake, c = oc2
    sid = c.start_session(directory="/w", title="t", persona="P", agent="build", metadata={},
                          permissions=[{"permission": "bash", "pattern": "git push*",
                                        "action": "deny"}])
    perms = fake.sessions[sid]["permissions"]
    n = len(AB.OPENCODE_BUILTIN_DENY)
    assert [p["action"] for p in perms[:n]] == ["generate_image", "generate_video",
                                                "artifact_publish", "automation*", "browser"]
    assert all(p["effect"] == "deny" and p["resource"] == "*" for p in perms[:n])
    assert perms[n] == {"action": "shell", "resource": "git push*", "effect": "deny"}


def test_a3_a_role_extra_allow_wins_and_the_rest_stay_denied():
    rules = list(AB.OPENCODE_BUILTIN_DENY) + RR.session_rules("implementer", {
        "extra": [{"permission": "generate_image", "pattern": "*", "action": "allow"}]})
    assert RR.decide(rules, "generate_image", "foundry/img")[0] == "allow"
    assert RR.decide(rules, "artifact_publish", "*")[0] == "deny"
    assert RR.decide(rules, "automation_create", "*")[0] == "deny"
    assert RR.decide(rules, "generate_video", "x")[0] == "deny"
    plain = list(AB.OPENCODE_BUILTIN_DENY) + RR.session_rules("implementer")
    assert RR.decide(plain, "generate_image", "foundry/img")[0] == "deny"
    # Code Mode and the subagent tool are not touched
    assert RR.decide(plain, "execute", "*")[0] is None


def test_a3_opencode_1x_and_kilo_sessions_unchanged():
    src = _read("foundry_coordinator/adapters/opencode.py")
    assert "OPENCODE_BUILTIN_DENY" not in src
    assert "OPENCODE_BUILTIN_DENY" not in _read("foundry_coordinator/adapters/oc1.py")


# ============================================================================ A4 versions

@pytest.mark.parametrize("product,ver,status,word", [
    # v0.181.303: the ranges moved to the new pins (Kilo 7.8.40, OpenCode 2.5.1, 3.6.0)
    ("kilo", "7.8.40", "PASS", "tested"), ("kilo", "7.8.44", "WARN", "newer"),
    ("kilo", "7.8.32", "WARN", "older"), ("opencode", "v2.5.1", "PASS", "tested"),
    ("opencode", "opencode 2.6.0", "WARN", "newer"), ("opencode", "2.3.2", "WARN", "older"),
    ("opencode", None, "WARN", "unknown"),
    ("robloxstudio-mcp", "3.6.2", "WARN", "newer"), ("robloxstudio-mcp", "3.6.0", "PASS", ""),
    ("robloxstudio-mcp", "3.4.2", "WARN", "older")])
def test_a4_tested_version_check(product, ver, status, word):
    st, name, detail = AB.tested_version_check(product, ver)
    assert st == status and name == f"{product} version" and word in detail


def test_a4_tested_versions_match_the_pins():
    pins = dict(re.findall(r"^(\w+)=(\S*)", _read("install/pins.env"), re.M))
    assert AB.TESTED_VERSIONS["kilo"] == (pins["KILO_VERSION"],) * 2
    assert AB.TESTED_VERSIONS["opencode"] == (pins["OPENCODE_VERSION"],) * 2
    from foundry_coordinator.mcp_stdio import COMMUNITY_PACKAGE
    assert AB.TESTED_VERSIONS["robloxstudio-mcp"][1] == COMMUNITY_PACKAGE.rsplit("@", 1)[1]


def test_a4_preflight_rows_for_both_servers(oc2):
    _, c = oc2
    rows = {r[1]: r for r in c.preflight("/w")}
    # fake-2.3.2 is older than the pinned 2.5.1 (v0.181.303)
    assert rows["opencode version"][0] == "WARN" and "older" in rows["opencode version"][2]
    c.health = lambda: {"healthy": True, "version": "2.5.1"}
    assert {r[1]: r for r in c.preflight("/w")}["opencode version"][0] == "PASS"
    from foundry_coordinator.adapters.oc1 import Oc1Client
    k = Oc1Client.__new__(Oc1Client)
    k.provider = "foundry"
    k.health = lambda: {"version": "7.8.40"}
    k.effective_config = lambda d: {"provider": {"foundry": {}},
                                    "enabled_providers": ["foundry"], "subagent_depth": 1}
    assert {r[1]: r for r in k.preflight("/w")}["kilo version"][0] == "PASS"
    k.health = lambda: {"version": "7.8.44"}
    k.effective_config = lambda d: {"provider": {"foundry": {}},
                                    "enabled_providers": ["foundry"], "subagent_depth": 1}
    rows = {r[1]: r for r in k.preflight("/w")}
    assert rows["kilo version"][0] == "WARN" and "newer" in rows["kilo version"][2]


def test_a4_client_doctor_shows_versions(monkeypatch):
    from foundry_client import doctor
    monkeypatch.setattr(doctor, "_version", lambda exe: "2.6.0")
    mgr = SimpleNamespace(procs={"opencode": SimpleNamespace(spec=SimpleNamespace(
        argv=["C:/npm/opencode.cmd", "serve"], problem=""))})
    rows = doctor._opencode_checks(mgr, {"opencode": {"enabled": True, "port": 4097}})
    by = {r["id"]: r for r in rows}
    assert by["opencode_bin"]["status"] == "ok"
    assert by["opencode_version"]["status"] == "warn" and "newer" in by["opencode_version"]["detail"]
    assert by["opencode_port_range"]["status"] == "info"
    assert doctor._opencode_checks(mgr, {"opencode": {"enabled": False}}) == []
    rows = doctor._opencode_checks(mgr, {"opencode": {"enabled": True, "port": 4200}})
    assert "opencode_port_range" not in {r["id"] for r in rows}
    # v0.181.303: the default port (4120) is outside the Kilo daemon range: no note
    for oc in ({"enabled": True}, {"enabled": True, "port": 4120}):
        assert "opencode_port_range" not in {r["id"] for r in doctor._opencode_checks(
            mgr, {"opencode": oc})}
    note = {r["id"]: r for r in doctor._opencode_checks(
        mgr, {"opencode": {"enabled": True, "port": 4097}})}["opencode_port_range"]
    assert "4097-4116" in note["detail"] and "4120" in note["detail"]
    assert doctor._tested_check("kilo", "7.8.40")["status"] == "ok"
    assert doctor._tested_check("kilo", "7.8.32")["status"] == "warn"


# ============================================================================ A5 forms

def test_a5_form_field_title_or_label():
    from foundry_coordinator.adapters.oc2 import _form_answer, _form_question
    f = {"id": "frm_1", "title": "Pick", "fields": [
        {"key": "choice", "type": "string", "title": "Which one?",
         "options": [{"value": "a", "title": "Alpha"}, {"value": "b", "label": "Beta"}]},
        {"key": "old", "type": "string", "label": "Old label"}]}
    q = _form_question(f)
    assert "Which one?" in q["text"] and "Old label" in q["text"] and "choice" not in q["text"]
    assert q["options"][0] == ["Alpha", "Beta"]
    assert _form_answer(f, [["Alpha"], ["x"]]) == {"choice": "a", "old": "x"}


# ============================================================================ A6 port

def test_a6_opencode_port_setting_is_in_the_schema_and_drawn():
    from foundry_automation import schema as S
    # v0.181.303: 0 = the Foundry Client's OpenCode port (4120 new, 4097 before), else 4097
    assert S.AUTOMATION_DEFAULTS["opencode_port"] == 0
    f = next(x for x in S.FIELDS if x.key == "automation.opencode_port")
    assert f.type == "int" and f.default == 0 and f.apply == "restart"
    assert f.scope not in ("local", "router")                  # automation.html draws it
    desc = S._AUTO_DESC["opencode_port"]
    assert "4097-4116" in desc and "4120" in desc and "0 (default)" in desc


def test_a6_the_coordinator_uses_the_port_when_no_url_is_set(monkeypatch):
    from foundry_coordinator import adapters as A
    from foundry_coordinator import automation as AU
    monkeypatch.delenv(AB.OPENCODE_PORT_ENV, raising=False)
    monkeypatch.setattr(AU, "get", lambda P, k: 4300 if k == "opencode_port" else None)
    assert A.opencode_url(object()) == "http://127.0.0.1:4300"
    c = A.build_one(SimpleNamespace(secret=lambda t, k: ""), {"kind": "opencode"})
    assert c.url == "http://127.0.0.1:4300"
    c = A.build_one(SimpleNamespace(secret=lambda t, k: ""),
                    {"kind": "opencode", "url": "http://10.0.0.2:5000"})
    assert c.url == "http://10.0.0.2:5000"
    monkeypatch.setattr(AU, "get", lambda P, k: 0)
    assert A.opencode_url(object()) == "http://127.0.0.1:4097"


def test_a6_kilo_never_starts_on_the_opencode_port():
    from foundry_client.components import kilo_port
    assert kilo_port({"kilo": {"port": 4096}, "opencode": {"enabled": True, "port": 4097}}) == 4096
    assert kilo_port({"kilo": {"port": 4097}, "opencode": {"enabled": True, "port": 4097}}) == 4096
    assert kilo_port({"kilo": {"port": 4096}, "opencode": {"enabled": True, "port": 4096}}) == 4095
    assert kilo_port({"kilo": {"port": 0}, "opencode": {"enabled": False}}) == 4096
    assert kilo_port({"kilo": {"port": 4097}, "opencode": {"enabled": False}}) == 4097
    # v0.181.303: an OpenCode table with no port is on the new default 4120
    assert kilo_port({"kilo": {"port": 4120}, "opencode": {"enabled": True}}) == 4096


def test_a6_a_kilo_server_on_the_opencode_port_is_named(monkeypatch):
    from foundry_client import components as C
    monkeypatch.setattr(C, "port_open", lambda p: True)
    monkeypatch.setattr(C, "opencode_password", lambda: "oc")
    monkeypatch.setattr(C, "kilo_password", lambda: "kp")

    def gj(url, auth, timeout):
        kilo_auth = auth == C.basic_auth("kp", username="kilo")
        if url.endswith("/global/health") and kilo_auth:
            return 200, {"healthy": True, "version": "7.8.40"}, ""
        return 401, None, ""
    monkeypatch.setattr(C, "get_json", gj)
    ok, why = C.opencode_health(4097)
    assert not ok and "taken by a Kilo server 7.8.40" in why and "4097-4116" in why
    monkeypatch.setattr(C, "get_json", lambda url, auth, t: (401, None, ""))
    ok, why = C.opencode_health(4097)
    assert not ok and "rejects the OpenCode server password" in why


# ============================================================================ A7 docs

def test_a7_docs_no_longer_say_7_8_27_installed():
    for rel in ("docs/CLIENT_COMPAT_2026-12.md", "docs/plans/OPENCODE_BACKEND_PLAN.md"):
        text = _read(rel)
        assert "7.8.27 installed" not in text and "Kilo 7.8.27 is installed" not in text
        assert "7.8.40" in text


# ============================================================================ B8 / B9 Studio rules

def test_b8_open_cloud_and_subagent_are_hard_denied_for_every_role():
    for role in RR.RULE_ROLES:
        rules = RR.session_rules(role)
        for tool in ("Roblox_Studio_open_cloud_invoke", "Roblox_Studio_subagent"):
            assert RR.decide(rules, tool, "*")[0] == "deny", (role, tool)
        floor = RR.floor_rules(role)
        assert RR.decide(floor, "Roblox_Studio_open_cloud_invoke", "*")[0] == "deny"
    # the agents' own subagent tools are not caught by the Studio deny
    impl = RR.session_rules("implementer")
    assert RR.decide(impl, "task", "explore")[0] == "allow"
    assert not any(RR.wildcard("subagent", h["permission"]) for h in RR.HARD_DENIES)
    assert not any(RR.wildcard("task", h["permission"]) for h in RR.HARD_DENIES)
    assert "open_cloud_invoke" in RR.STUDIO_WRITE_TOOLS


WRITE_TOOLS = [
    "robloxstudio-mcp_eval_server_runtime", "robloxstudio-mcp_eval_client_runtime",
    "robloxstudio-mcp_solo_playtest", "robloxstudio-mcp_multiplayer_playtest",
    "robloxstudio-mcp_manage_instance", "robloxstudio-mcp_simulate_keyboard_input",
    "robloxstudio-mcp_simulate_mouse_input", "robloxstudio-mcp_generate_model",
    "robloxstudio-mcp_breakpoints", "robloxstudio-mcp_reset_simulation_state",
    "robloxstudio-mcp_export_rbxm", "robloxstudio-mcp_set_network_profile",
    "Roblox_Studio_user_keyboard_input", "Roblox_Studio_user_mouse_input",
    "Roblox_Studio_character_navigation", "Roblox_Studio_generate_mesh",
    "Roblox_Studio_generate_scene", "Roblox_Studio_auto_setup_avatar",
    "Roblox_Studio_segment_mesh", "Roblox_Studio_store_image", "Roblox_Studio_edit_skill",
    "Roblox_Studio_create_skill", "Roblox_Studio_open_plugin", "Roblox_Studio_save_place",
    "Roblox_Studio_video_capture", "Roblox_Studio_submit_feedback",
    "Roblox_Studio_start_stop_play", "Roblox_Studio_execute_luau",
    "robloxstudio-mcp_capture_video", "Roblox_Studio_open_place"]
READ_TOOLS = [
    "robloxstudio-mcp_get_runtime_logs", "robloxstudio-mcp_capture_screenshot",
    "robloxstudio-mcp_get_script_source", "robloxstudio-mcp_search_objects",
    "robloxstudio-mcp_get_request_status", "robloxstudio-mcp_get_connected_instances",
    "Roblox_Studio_script_read", "Roblox_Studio_search_game_tree",
    "Roblox_Studio_screen_capture", "Roblox_Studio_get_console_output",
    "Roblox_Studio_inspect_instance", "Roblox_Studio_list_roblox_studios"]


def test_b9_a_read_only_studio_role_cannot_change_studio():
    ro = {"permissions": {"studio_read": "allow", "studio_write": "deny"}}
    rules = RR.session_rules("visual_reviewer", ro)
    for t in WRITE_TOOLS:
        assert RR.decide(rules, t, "*")[0] == "deny", t
    for t in READ_TOOLS:
        assert RR.decide(rules, t, "*")[0] == "allow", t


def test_b9_the_implementer_keeps_playtests_and_eval():
    rules = RR.session_rules("implementer")
    for t in ("robloxstudio-mcp_solo_playtest", "robloxstudio-mcp_eval_server_runtime",
              "Roblox_Studio_execute_luau", "Roblox_Studio_generate_mesh",
              "robloxstudio-mcp_get_runtime_logs"):
        assert RR.decide(rules, t, "*")[0] == "allow", t


# ============================================================================ B10 official-only

OFFICIAL_41 = {
    "auto_setup_avatar", "character_navigation", "create_skill", "edit_skill", "execute_luau",
    "generate_animation", "generate_avatar", "generate_material", "generate_mesh",
    "generate_procedural_model", "generate_scene", "generate_texture", "get_console_output",
    "get_roblox_skill", "get_studio_state", "http_get", "insert_asset", "inspect_instance",
    "list_plugin_actions", "list_roblox_skills", "list_roblox_studios", "multi_edit",
    "open_cloud_invoke", "open_plugin", "save_place", "screen_capture", "script_grep",
    "script_read", "script_search", "search_asset", "search_game_tree", "segment_mesh",
    "start_stop_play", "store_image", "subagent", "submit_feedback", "upload_image",
    "user_keyboard_input", "user_mouse_input", "video_capture", "wait_job_finished"}
COMMUNITY = {
    "breakpoints", "capture_device_matrix", "capture_micro_profiler", "capture_screenshot",
    "capture_script_profiler", "delete_script_lines", "edit_script_lines",
    "eval_client_runtime", "eval_server_runtime", "execute_luau", "export_rbxm",
    "find_and_replace_in_scripts", "generate_model", "get_asset_details",
    "get_asset_thumbnail", "get_attributes", "get_connected_instances",
    "get_device_simulator_state", "get_instance_properties", "get_memory_breakdown",
    "get_place_info", "get_project_structure", "get_request_status", "get_roblox_docs",
    "get_roblox_skills", "get_runtime_logs", "get_scene_analysis", "get_script_source",
    "get_simulation_state", "grep_scripts", "import_rbxm", "insert_asset",
    "insert_script_lines", "manage_experience", "manage_instance", "manage_monetization",
    "multiplayer_playtest", "preview_asset", "reset_simulation_state", "search_assets",
    "search_objects", "selection", "set_device_simulator", "set_network_profile",
    "set_properties", "set_script_source", "simulate_keyboard_input", "simulate_mouse_input",
    "solo_playtest", "upload_asset"}


def test_b10_official_only_tools_from_the_41_tool_build():
    from foundry_coordinator import kilo_config as K
    assert len(OFFICIAL_41) == 41
    want = (OFFICIAL_41 - COMMUNITY - {"subagent", "multi_edit"}) | {
        "open_place", "list_place", "close_place"}
    assert set(K.OFFICIAL_ONLY_TOOLS) == want
    assert "list_skills" not in K.OFFICIAL_ONLY_TOOLS
    assert K.OFFICIAL_STUDIO_RE.search("call save_place after the push")
    assert K.OFFICIAL_STUDIO_RE.search("record with video_capture")
    assert not K.OFFICIAL_STUDIO_RE.search("run solo_playtest and read get_runtime_logs")


# ============================================================================ B11 AU preflight

OFFICIAL = {"type": "local", "command": ["cmd.exe", "/d", "/c", "C:/U/AppData/Local/Roblox/mcp.bat"]}


def _community(ver="3.6.0"):
    return {"type": "local", "command": ["cmd.exe", "/d", "/c", "npx.cmd", "-y",
                                         f"@chrrxs/robloxstudio-mcp@{ver}"]}


def _cfg(path, mcp):
    path.write_text(json.dumps({"mcp": mcp}), encoding="utf-8")
    return str(path)


def test_b11_both_servers_are_required(tmp_path):
    from foundry_coordinator.projects.animaluprising.adapter import _kilo_mcp_studio
    p = tmp_path / "kilo.jsonc"
    ok, d = _kilo_mcp_studio(_cfg(p, {"Roblox_Studio": OFFICIAL, "robloxstudio-mcp": _community()}))
    assert ok and d == "configured: Roblox_Studio, robloxstudio-mcp"
    ok, d = _kilo_mcp_studio(_cfg(p, {"Roblox_Studio": OFFICIAL}))
    assert not ok and "lacks the community robloxstudio-mcp server" in d
    ok, d = _kilo_mcp_studio(_cfg(p, {"robloxstudio-mcp": _community()}))
    assert not ok and "lacks the official Roblox_Studio server" in d
    ok, d = _kilo_mcp_studio(_cfg(p, {"Roblox_Studio": OFFICIAL,
                                      "robloxstudio-mcp": {**_community(), "enabled": False}}))
    assert not ok and "disabled: robloxstudio-mcp" in d
    # recognised by command too (any server name)
    ok, _ = _kilo_mcp_studio(_cfg(p, {"studio": OFFICIAL, "rsm": _community()}))
    assert ok
    # OpenCode 2.x mcp.servers form with `disabled`
    q = tmp_path / "opencode.jsonc"
    ok, d = _kilo_mcp_studio(_cfg(q, {"servers": {"Roblox_Studio": OFFICIAL,
                                                  "robloxstudio-mcp": {**_community(),
                                                                       "disabled": True}}}))
    assert not ok and "disabled: robloxstudio-mcp" in d


def test_b11_community_versions_per_file(tmp_path):
    from foundry_coordinator.projects.animaluprising.adapter import _community_versions
    k = _cfg(tmp_path / "kilo.jsonc", {"Roblox_Studio": OFFICIAL,
                                       "robloxstudio-mcp": _community("3.4.2")})
    o = _cfg(tmp_path / "opencode.jsonc", {"robloxstudio-mcp": _community("3.6.0")})
    u = {"type": "local", "command": ["npx", "-y", "@chrrxs/robloxstudio-mcp"]}
    n = _cfg(tmp_path / "other.jsonc", {"robloxstudio-mcp": u})
    assert _community_versions([k, o, n]) == {"kilo.jsonc robloxstudio-mcp": "3.4.2",
                                              "opencode.jsonc robloxstudio-mcp": "3.6.0",
                                              "other.jsonc robloxstudio-mcp": "unpinned"}


from tests.coordinator.test_au_review_evidence import T, repo  # noqa: E402,F401


def _res(items, name):
    return next((i for i in items if i["name"] == name), None)


def test_b11_readiness_reads_the_backend_file_and_warns_on_versions(repo):  # noqa: F811
    a, w, ws = repo["a"], repo["w"], repo["ws"]
    spec = a.describe_at(T, repo["head"], w)
    _cfg(ws / "kilo.jsonc", {"Roblox_Studio": OFFICIAL, "robloxstudio-mcp": _community()})
    r = a.readiness(spec)
    assert _res(r, "au.mcp.roblox_studio_configured")["ok"] is True
    v = _res(r, "au.mcp.studio_community_version")
    assert v["ok"] is True and not v["blocking"] and "studio gate 3.6.0" in v["detail"]
    # v0.181.303: a game kilo.jsonc still on 3.4.2 warns, naming both versions and the rule
    _cfg(ws / "kilo.jsonc", {"Roblox_Studio": OFFICIAL, "robloxstudio-mcp": _community("3.4.2")})
    v = _res(a.readiness(spec), "au.mcp.studio_community_version")
    assert v["ok"] is False and not v["blocking"] and "426" in v["detail"]
    assert "kilo.jsonc robloxstudio-mcp 3.4.2" in v["detail"]
    assert "studio gate 3.6.0" in v["detail"]
    assert "Every Studio MCP client" in v["detail"] and "same version" in v["detail"]
    assert "3.6.0" in v["remedy"] and "MCP_VERSION" in v["remedy"]
    _cfg(ws / "kilo.jsonc", {"Roblox_Studio": OFFICIAL})
    m = _res(a.readiness(spec), "au.mcp.roblox_studio_configured")
    assert m["ok"] is False and m["blocking"] and "robloxstudio-mcp" in m["remedy"]
    # an OpenCode project reads opencode.jsonc
    a.p.client = {"kind": "opencode"}
    a.p.raw = {"automation": {"opencode_mcp_studio": True}}
    _cfg(ws / "opencode.jsonc", {"Roblox_Studio": OFFICIAL, "robloxstudio-mcp": _community()})
    assert _res(a.readiness(spec), "au.mcp.roblox_studio_configured")["ok"] is True
    # its Studio servers are off by design while [automation] opencode_mcp_studio is off
    _cfg(ws / "opencode.jsonc", {"Roblox_Studio": {**OFFICIAL, "enabled": False},
                                 "robloxstudio-mcp": {**_community(), "enabled": False}})
    a.p.raw = {"automation": {"opencode_mcp_studio": False}}
    m = _res(a.readiness(spec), "au.mcp.roblox_studio_configured")
    assert m["ok"] is None and not m["blocking"] and "opencode_mcp_studio" in m["detail"]


# ============================================================================ B12 pending

class _FakeCommunity:
    """A community MCP client whose lifecycle calls answer `pending` first."""

    def __init__(self, statuses, first=None):
        self.statuses = list(statuses)
        self.calls = []
        self.first = first or {"state": "pending", "requestId": "req-1"}
        self.tools = [{"name": "solo_playtest", "inputSchema": {"properties": {}}},
                      {"name": "get_request_status", "inputSchema": {"properties": {}}}]

    def tool_names(self):
        return [t["name"] for t in self.tools]

    def call_tool(self, name, args=None, timeout=120.0):
        self.calls.append((name, dict(args or {}), timeout))
        if name == "get_request_status":
            st = self.statuses.pop(0)
            return {"text": json.dumps(st), "images": [], "is_error": False, "raw": {}}
        return {"text": json.dumps(self.first), "images": [], "is_error": False, "raw": {}}


def test_b12_a_pending_start_is_settled_with_get_request_status():
    from foundry_coordinator import mcp_stdio as M
    fake = _FakeCommunity([{"state": "pending"}, {"state": "completed",
                                                  "result": {"success": True}}])
    com = M.CommunityStudio(fake)
    r = com.call_tool("solo_playtest", {"action": "start", "mode": "play"}, timeout=120)
    assert not r["is_error"] and '"completed"' in r["text"] and r["request_id"] == "req-1"
    st = [c for c in fake.calls if c[0] == "get_request_status"]
    assert len(st) == 2 and st[0][1]["request_id"] == "req-1" and st[0][1]["wait_ms"] > 0


def test_b12_a_failed_or_never_settled_request_is_an_error(monkeypatch):
    from foundry_coordinator import mcp_stdio as M
    fake = _FakeCommunity([{"state": "failed", "error": "studio_test_in_progress"}])
    r = M.CommunityStudio(fake).call_tool("solo_playtest", {"action": "stop"}, timeout=60)
    assert r["is_error"]
    fake = _FakeCommunity([{"executionOutcome": "tool_failed: Connection closed"}])
    r = M.settle_pending(fake, fake.call_tool("solo_playtest"), 60)
    assert r["is_error"] and "Connection closed" in r["text"]
    # still pending when the time is up: never reported as done
    clock = iter(range(0, 10000, 50))
    monkeypatch.setattr(M.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    fake = _FakeCommunity([{"state": "pending"}] * 100)
    r = M.settle_pending(fake, fake.call_tool("solo_playtest"), 60)
    assert r["is_error"] and "still pending" in r["text"]


def test_b12_other_replies_pass_through_untouched():
    from foundry_coordinator import mcp_stdio as M
    plain = {"text": '{"success": true, "state": "started"}', "images": [], "is_error": False,
             "raw": {}}
    assert M.settle_pending(None, plain, 30) is plain
    assert M.pending_request_id({"text": "not json", "is_error": False}) == ""
    assert M.pending_request_id({"text": '{"state":"pending","requestId":"r"}',
                                 "is_error": True}) == ""
    sc = {"text": "", "is_error": False,
          "raw": {"structuredContent": {"state": "pending", "requestId": "r9"}}}
    assert M.pending_request_id(sc) == "r9"


def test_b12_pin_is_3_6_0():
    # v0.181.303 (Victor): raised with no separate pilot, every copy in one change
    from foundry_coordinator.mcp_stdio import COMMUNITY_PACKAGE
    assert COMMUNITY_PACKAGE == "@chrrxs/robloxstudio-mcp@3.6.0"
