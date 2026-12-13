"""v0.181.303: Studio's submit_feedback hard-denied, OpenCode's default port 4120 with
existing setups kept on 4097, and the Studio gate's playtest start/stop settling a
robloxstudio-mcp 3.6.0 `pending` reply.

1  submit_feedback is denied for every role and mode, like open_cloud_invoke: role rules,
   floor rules, the manual studio_sync lift, the lead's write mode, OpenCode 2.x rules.
2  Victor: "new default outside Kilo's 4097-4116 range (e.g. 4120); his existing project
   keeps 4097 until he changes it in its settings." A client.toml whose [components.opencode]
   names no port keeps 4097; a new one gets 4120; an explicit port is never rewritten. The
   client hands its OpenCode port to the coordinator (FOUNDRY_OPENCODE_PORT), which a project
   with no url and no [automation] opencode_port follows; without it, 4097 as before.
3  start_playtest / stop_playtest / the stop-playtest command collect a pending reply with
   get_request_status and never treat it as finished.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest
import tomli_w

from foundry_automation import agent_backends as AB
from foundry_automation import role_rules as RR
# the real reader: tests/conftest.py replaces AB.client_opencode_port with "no client.toml"
from foundry_automation.agent_backends import client_opencode_port as REAL_CLIENT_PORT

FEEDBACK = "Roblox_Studio_submit_feedback"


# ============================================================================ 1 submit_feedback

def test_submit_feedback_is_a_hard_deny_for_every_role():
    assert "*submit_feedback" in RR.STUDIO_NEVER_ALWAYS
    assert "*submit_feedback" in RR.STUDIO_NEVER
    assert "*submit_feedback" not in RR.STUDIO_SCRIPT_WRITE      # no setting lifts it
    assert any(h["permission"] == "*submit_feedback" for h in RR.HARD_DENIES)
    for role in RR.RULE_ROLES:
        for mode in ("", "rojo", "mcp_push", "manual"):
            rules = RR.session_rules(role, studio_sync=mode)
            assert RR.decide(rules, FEEDBACK, "*")[0] == "deny", (role, mode)
            assert RR.decide(RR.floor_rules(role, studio_sync=mode), FEEDBACK, "*")[0] == \
                "deny", (role, mode)
    assert any(h["permission"] == "*submit_feedback"
               for h in RR.hard_denies("implementer", "manual"))


def test_an_allow_for_submit_feedback_is_overridden_and_flagged():
    allow = {"permissions": {"studio_write": "allow"},
             "extra": [{"permission": FEEDBACK, "pattern": "*", "action": "allow"}]}
    rules = RR.session_rules("implementer", allow)
    assert RR.decide(rules, FEEDBACK, "*")[0] == "deny"
    # the community server has no such tool; the agents' own tools are untouched
    assert RR.decide(rules, "robloxstudio-mcp_get_runtime_logs", "*")[0] != "deny"
    assert not any(RR.wildcard("feedback", h["permission"]) for h in RR.HARD_DENIES)


def test_the_lead_write_session_and_opencode_rules_deny_it_too():
    from foundry_coordinator import lead
    assert any(h["permission"] == "*submit_feedback" and h["action"] == "deny"
               for h in lead._hard_denies())
    oc2 = AB.oc2_rules(RR.session_rules("implementer"))
    hits = [r for r in oc2 if r["action"] == "*submit_feedback"]
    assert hits and all(r["effect"] == "deny" for r in hits)
    # the deny comes after every allow it could meet (last match wins)
    last = max(i for i, r in enumerate(oc2) if RR.wildcard(FEEDBACK, r["action"]))
    assert oc2[last]["effect"] == "deny"


def test_the_docs_list_it_with_the_hard_denies():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "docs", "AUTOMATION_CONFIG.md"), encoding="utf-8") as f:
        text = f.read()
    line = next(ln for ln in text.splitlines() if ln.startswith("- the Studio tools no role"))
    assert "submit_feedback" in line and "open_cloud_invoke" in line


# ============================================================================ 2 port

def test_the_new_default_is_4120_outside_kilos_range():
    assert AB.OPENCODE.default_port == 4120
    assert AB.OPENCODE.default_port not in AB.KILO_DAEMON_SCAN
    assert list(AB.KILO_DAEMON_SCAN) == list(range(4097, 4117))
    assert AB.OPENCODE_LEGACY_PORT == 4097


def test_fallback_port_order():
    f = AB.opencode_fallback_port
    assert f(4300, {}) == 4300                                   # [automation] opencode_port
    assert f(4300, {AB.OPENCODE_PORT_ENV: "4120"}) == 4300       # the project's own wins
    assert f(0, {AB.OPENCODE_PORT_ENV: "4120"}) == 4120          # the Foundry Client's
    assert f(0, {AB.OPENCODE_PORT_ENV: "4097"}) == 4097
    assert f(0, {}) == 4097                                      # neither: as before
    for bad in ("", "x", "0", "70000", "-1"):
        assert f(None, {AB.OPENCODE_PORT_ENV: bad}) == 4097, bad
    assert f(70000, {}) == 4097


def _write(path, doc):
    path.write_bytes(tomli_w.dumps(doc).encode("utf-8"))
    return path


def test_client_toml_with_an_opencode_table_and_no_port_keeps_4097(tmp_path):
    from foundry_client import config
    p = _write(tmp_path / "client.toml",
               {"workspace": {"game": "C:/g", "profiles": "C:/p"},
                "components": {"opencode": {"enabled": True, "path": "C:/npm/opencode.cmd"}}})
    cfg = config.load(p)
    assert cfg["components"]["opencode"]["port"] == 4097
    assert cfg["components"]["opencode"]["enabled"] is True
    # load never writes the file; the next save writes the kept port out explicitly
    assert "port" not in p.read_text(encoding="utf-8")
    config.save(cfg, p)
    assert config.load(p)["components"]["opencode"]["port"] == 4097


def test_client_toml_explicit_ports_are_never_rewritten(tmp_path):
    from foundry_client import config
    for port in (4097, 4120, 4300):
        p = _write(tmp_path / f"c{port}.toml", {"components": {"opencode": {"port": port}}})
        assert config.load(p)["components"]["opencode"]["port"] == port


def test_a_new_client_toml_gets_4120(tmp_path):
    from foundry_client import config
    assert config.load(tmp_path / "missing.toml")["components"]["opencode"]["port"] == 4120
    # a file from before OpenCode support (no opencode table) never ran OpenCode: new default
    p = _write(tmp_path / "old.toml", {"components": {"kilo": {"port": 4096}}})
    assert config.load(p)["components"]["opencode"]["port"] == 4120
    assert config.DEFAULTS["components"]["opencode"]["port"] == 4120


def _stack_cfg(tmp_path, oc: dict) -> dict:
    from foundry_client import config
    cfg = json.loads(json.dumps(config.DEFAULTS))
    cfg["workspace"]["game"] = cfg["workspace"]["profiles"] = str(tmp_path)
    cfg["components"]["opencode"].update(oc)
    return cfg


def test_the_client_hands_its_opencode_port_to_the_coordinator(tmp_path):
    from foundry_client import components as C
    specs = C.build(_stack_cfg(tmp_path, {"port": 4097}))
    assert specs["coordinator"].env[AB.OPENCODE_PORT_ENV] == "4097"
    assert "4097" in specs["opencode"].argv
    specs = C.build(_stack_cfg(tmp_path, {}))
    assert specs["coordinator"].env[AB.OPENCODE_PORT_ENV] == "4120"
    assert "4120" in specs["opencode"].argv
    # an operator's own value in components.coordinator.env wins
    cfg = _stack_cfg(tmp_path, {"port": 4097})
    cfg["components"]["coordinator"]["env"] = {AB.OPENCODE_PORT_ENV: "4555", "X": "1"}
    env = C.coordinator_env(cfg)
    assert env[AB.OPENCODE_PORT_ENV] == "4555" and env["X"] == "1"


def test_the_coordinator_follows_the_client_and_keeps_4097_without_it(monkeypatch):
    from foundry_coordinator import adapters as A

    def prof(automation=None):
        raw = {"automation": automation} if automation is not None else {}
        return SimpleNamespace(raw=raw, automation={}, secret=lambda t, k: "", id="p")

    monkeypatch.delenv(AB.OPENCODE_PORT_ENV, raising=False)
    # an existing project with no url and no opencode_port, started by an older client or
    # from the shell: the port it used before
    assert A.opencode_url(prof()) == "http://127.0.0.1:4097"
    assert A.opencode_url(prof({})) == "http://127.0.0.1:4097"
    # started by the Foundry Client: its OpenCode port (legacy file 4097, new install 4120)
    monkeypatch.setenv(AB.OPENCODE_PORT_ENV, "4120")
    assert A.opencode_url(prof()) == "http://127.0.0.1:4120"
    assert A.build_one(prof(), {"kind": "opencode"}).url == "http://127.0.0.1:4120"
    # a project's own setting and a client url are never moved
    assert A.opencode_url(prof({"opencode_port": 4097})) == "http://127.0.0.1:4097"
    assert A.build_one(prof(), {"kind": "opencode", "url": "http://127.0.0.1:4097"}).url == \
        "http://127.0.0.1:4097"


def test_telemetry_and_training_use_the_same_port(tmp_path, monkeypatch):
    from foundry_coordinator import telemetry as TM
    from foundry_training import auto
    monkeypatch.delenv(AB.OPENCODE_PORT_ENV, raising=False)
    o = TM.observer_for({"kind": "opencode", "api": "oc2"}, lambda t: "")
    assert o.url.endswith(":4097")
    o = TM.observer_for({"kind": "opencode", "api": "oc2"}, lambda t: "",
                        "http://127.0.0.1:4120")
    assert o.url.endswith(":4120")
    prof = tmp_path / "project.toml"
    prof.write_text('[client]\nkind = "opencode"\n[automation]\nopencode_port = 4300\n',
                    encoding="utf-8")
    assert auto.auto_settings(SimpleNamespace(path=str(prof)))["opencode_url"] == \
        "http://127.0.0.1:4300"
    prof.write_text('[client]\nkind = "opencode"\n', encoding="utf-8")
    monkeypatch.setenv(AB.OPENCODE_PORT_ENV, "4120")
    assert auto.auto_settings(SimpleNamespace(path=str(prof)))["opencode_url"] == \
        "http://127.0.0.1:4120"


def test_a_new_workstation_project_names_the_machines_opencode_port(tmp_path):
    from foundry_client import workstation as W
    from tests.client.test_workstation_install import _enr, _release
    import tomllib
    root = _release(tmp_path)
    (root / "game" / "ocnew").mkdir()
    # a new install (no client.toml yet): 4120
    out = W.write_profile(_enr("ocnew", client_kind="opencode"), str(root),
                          cfg_path=str(tmp_path / "none.toml"))
    with open(out["project_toml"], "rb") as f:
        assert tomllib.load(f)["client"]["url"] == "http://127.0.0.1:4120"
    # a workstation set up before v0.181.303 (opencode table, no port): its 4097
    # (with a retired table load() would migrate: the installer only reads, never writes it)
    legacy = _write(tmp_path / "legacy.toml", {"components": {"opencode": {"enabled": True},
                                                              "media": {"enabled": False}}})
    before = legacy.read_bytes()
    (root / "game" / "ocold").mkdir()
    out = W.write_profile(_enr("ocold", client_kind="opencode"), str(root),
                          cfg_path=str(legacy))
    with open(out["project_toml"], "rb") as f:
        assert tomllib.load(f)["client"]["url"] == "http://127.0.0.1:4097"
    assert legacy.read_bytes() == before
    assert not (tmp_path / "legacy.toml.before-migration").exists()


def test_kilo_warnings_still_name_the_range(monkeypatch):
    from foundry_client import components as C
    monkeypatch.setattr(C, "kilo_password", lambda: "pw")
    monkeypatch.setattr(C, "get_json", lambda url, auth, t: (200, {"version": "7.8.40"}, ""))
    why = C._kilo_on_port(4097)
    assert "taken by a Kilo server 7.8.40" in why and "4097-4116" in why


# ============================================================================ 3 gate pending

from foundry_coordinator import mcp_stdio as _M  # noqa: E402


class _Server(_M.McpClient):
    """A raw community MCP client (an McpClient, as mcp_stdio.connect returns one, so the
    gate wraps it in CommunityStudio exactly as in a live run; no process is started):
    playtest start/stop answer `pending` first."""

    def __init__(self, settle=None, players="1"):           # noqa: D401 - no super(): no process
        self.calls = []
        self.settle = settle or {"state": "completed", "result": {"success": True}}
        self.players = players
        self.tools = [{"name": n, "inputSchema": {"properties": {}}} for n in (
            "solo_playtest", "multiplayer_playtest", "get_request_status",
            "eval_server_runtime")]

    def tool_names(self):
        return [t["name"] for t in self.tools]

    def call_tool(self, name, args=None, timeout=120.0):
        self.calls.append((name, dict(args or {})))
        if name == "get_request_status":
            body = self.settle
        elif name == "eval_server_runtime":
            return {"text": self.players, "images": [], "is_error": False, "raw": {}}
        else:
            body = {"state": "pending", "requestId": f"req-{len(self.calls)}"}
        return {"text": json.dumps(body), "images": [], "is_error": False, "raw": {}}

    def close(self):
        pass


def _gate(tmp_path, server, players=1):
    from foundry_coordinator import mcp_stdio as M
    from foundry_coordinator.projects.animaluprising import studio_gate as G
    g = G.Gate(str(tmp_path), "P303", "regression", community=server,
               call_timeout=60, create_dir=False, out=lambda *a: None)
    assert isinstance(g.community, M.CommunityStudio)          # the live wrapping
    g.players = players
    return g


def test_the_gate_start_and_stop_collect_a_pending_reply(tmp_path, monkeypatch):
    from foundry_coordinator.projects.animaluprising import studio_gate as G
    monkeypatch.setattr(G, "SETTLE_S", 0.0)
    for players, tool in ((1, "solo_playtest"), (2, "multiplayer_playtest")):
        srv = _Server(players=str(players))
        g = _gate(tmp_path, srv, players)
        assert g.start_playtest(wait=5) is True, g.checks
        g.stop_playtest()
        names = [c[0] for c in srv.calls]
        starts = [i for i, c in enumerate(srv.calls) if c[0] == tool and
                  c[1].get("action") == "start"]
        stops = [i for i, c in enumerate(srv.calls) if c[0] == tool and
                 c[1].get("action") in ("stop", "end")]
        assert len(starts) == 1 and len(stops) == 1, names
        # each pending reply was followed by get_request_status for its own requestId
        for i in starts + stops:
            nxt = srv.calls[i + 1]
            assert nxt[0] == "get_request_status" and nxt[1]["request_id"] == f"req-{i + 1}"


def test_a_start_that_settles_as_failed_is_not_a_running_playtest(tmp_path, monkeypatch):
    from foundry_coordinator.projects.animaluprising import studio_gate as G
    monkeypatch.setattr(G, "SETTLE_S", 0.0)
    srv = _Server(settle={"state": "failed", "error": "studio_test_in_progress"})
    g = _gate(tmp_path, srv)
    assert g.start_playtest(wait=5) is False
    assert g.checks[-1]["result"] == "UNKNOWN" and not g._playing
    # it was stopped again, and that stop was settled too
    assert [c[1].get("action") for c in srv.calls if c[0] == "solo_playtest"] == \
        ["start", "stop"]
    assert sum(1 for c in srv.calls if c[0] == "get_request_status") == 2


def test_the_stop_playtest_command_settles_and_reports_a_failed_stop(tmp_path):
    from foundry_coordinator.projects.animaluprising import studio_gate as G
    out = []
    srv = _Server()
    assert G.stop_playtest_cmd(str(tmp_path), None, out=out.append, community=srv) == 0
    assert out[-1].startswith("STOPPED") and srv.calls[-1][0] == "get_request_status"
    out = []
    srv = _Server(settle={"state": "failed", "error": "no playtest"})
    assert G.stop_playtest_cmd(str(tmp_path), None, out=out.append, community=srv) == 1
    assert out[-1].startswith("STOP FAILED")


# ============================================================================ review fixes

def test_a_coordinator_without_the_env_reads_this_machines_client_toml(tmp_path, monkeypatch):
    """M3: the shell, a pilot coordinator or a pre-v0.181.303 client start the coordinator
    without FOUNDRY_OPENCODE_PORT: it reads client.toml (legacy rule included)."""
    legacy = _write(tmp_path / "legacy.toml", {"components": {"opencode": {"enabled": True}}})
    new = _write(tmp_path / "new.toml", {"components": {"opencode": {"port": 4120}}})
    before = legacy.read_bytes()
    assert REAL_CLIENT_PORT(str(legacy)) == 4097
    assert REAL_CLIENT_PORT(str(new)) == 4120
    assert legacy.read_bytes() == before                         # peek never writes
    # no file, an unreadable one: 0 (then 4097)
    assert REAL_CLIENT_PORT(str(tmp_path / "missing.toml")) == 0
    bad = tmp_path / "bad.toml"
    bad.write_text("this is [not toml", encoding="utf-8")
    assert REAL_CLIENT_PORT(str(bad)) == 0
    # the client's own path (FOUNDRY_CLIENT_CONFIG) when none is given
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(new))
    assert REAL_CLIENT_PORT() == 4120
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "missing.toml"))
    assert REAL_CLIENT_PORT() == 0
    # where foundry_client is not importable (the router image), it is simply not used
    import sys
    monkeypatch.setitem(sys.modules, "foundry_client", None)
    assert REAL_CLIENT_PORT(str(new)) == 0


def test_the_fallback_order_with_the_client_toml(monkeypatch):
    from foundry_coordinator import adapters as A
    f = AB.opencode_fallback_port
    assert f(0, {}, client_port=4120) == 4120                    # client.toml, no env
    assert f(0, {AB.OPENCODE_PORT_ENV: "4097"}, client_port=4120) == 4097   # env first
    assert f(4300, {}, client_port=4120) == 4300                 # the project's own first
    assert f(0, {}, client_port=0) == 4097                       # no client.toml
    monkeypatch.delenv(AB.OPENCODE_PORT_ENV, raising=False)
    monkeypatch.setattr(AB, "client_opencode_port", lambda path=None: 4120)
    prof = SimpleNamespace(raw={}, automation={}, secret=lambda t, k: "", id="p")
    assert A.opencode_url(prof) == "http://127.0.0.1:4120"


def test_import_keeps_the_moved_projects_opencode_port(tmp_path):
    """M2: apply wrote a fresh client.toml (4120), then import put back a project.toml whose
    url names 4097: the OpenCode server moves to 4097 with it."""
    from foundry_client import config, move
    old = '[client]\nkind = "opencode"\nurl = "http://127.0.0.1:4097"\n'
    assert move.moved_opencode_ports(old) == [4097]
    cfgp = tmp_path / "client.toml"
    cfg = config._merge(config.DEFAULTS, {"workspace": {"game": "C:/g", "profiles": "C:/p"}})
    config.save(cfg, cfgp)
    logs = []
    res = move.keep_moved_opencode_port(old, cfg, cfgp, logs.append)
    assert res["changed"] and res["client_before"] == 4120 and res["client_after"] == 4097
    assert config.load(cfgp)["components"]["opencode"]["port"] == 4097
    assert logs and "4097" in logs[0]
    # a port someone set here is left alone, and the mismatch said
    cfg["components"]["opencode"]["port"] = 4300
    res = move.keep_moved_opencode_port(old, cfg, None, logs.append)
    assert not res["changed"] and res["client_after"] == 4300 and "4300" in res["note"]
    # nothing local or no OpenCode: nothing to do
    assert move.keep_moved_opencode_port('[client]\nkind = "kilo"\n', cfg, None) == {}
    remote = '[client]\nkind = "opencode"\nurl = "http://10.0.0.5:4097"\n'
    assert move.moved_opencode_ports(remote) == []
    # [clients.*] tables and [automation] opencode_port count; several ports change nothing
    two = ('[client]\nkind = "kilo"\n[clients.oc]\nkind = "opencode"\n'
           'url = "http://localhost:4097"\n[automation]\nopencode_port = 4098\n')
    assert move.moved_opencode_ports(two) == [4097, 4098]
    cfg["components"]["opencode"]["port"] = 4120
    res = move.keep_moved_opencode_port(two, cfg, None, logs.append)
    assert not res["changed"] and "several" in res["note"]
    # the same port already: nothing changes, nothing logged
    n = len(logs)
    assert move.keep_moved_opencode_port(
        '[client]\nkind = "opencode"\nurl = "http://127.0.0.1:4120"\n', cfg, None,
        logs.append)["changed"] is False and len(logs) == n


def test_opencode_port_has_a_maximum():
    from foundry_automation import schema as S
    f = next(x for x in S.FIELDS if x.key == "automation.opencode_port")
    assert f.min == 0 and f.max == 65535
    assert S.check_value(f, 70000) and S.check_value(f, 4120) is None
    assert S.check_value(f, 0) is None
    with pytest.raises(S.SettingsError, match="opencode_port"):
        S.automation_table("p", {"opencode_port": 70000})
    assert S.automation_table("p", {"opencode_port": 65535})["opencode_port"] == 65535
    # the restart note in the help texts (a port change reaches a running coordinator late)
    assert "after the coordinator restarts" in S._AUTO_DESC["opencode_port"]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "foundry_client", "static", "client.html"),
              encoding="utf-8") as fh:
        html = fh.read()
    line = next(ln for ln in html.splitlines() if '"components.opencode.port"' in ln)
    assert "after the coordinator restarts" in line
