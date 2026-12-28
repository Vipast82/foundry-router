"""v0.181.383, the "Owner" agent for Kilo and OpenCode (foundry_automation/owner_agent.py):
three entries in the user's own config, written in place with a backup, removed again on
request, and never a key in a file. Through the writer's own entry points (apply / run), the
client's routes, the command and the page.

Checked by hand against the programs on the build machine (Kilo 7.8.32, OpenCode 2.3.2), in a
throwaway config folder: `kilo config check`, `kilo debug agent owner`, `opencode debug
agents` and both `mcp list` against a throwaway router. What they resolved is pinned here as
the order of the rules, since "last match wins" is the whole rule in both."""
import fnmatch
import json
import os
import pathlib
import re
import types

import pytest
from fastapi.testclient import TestClient

from foundry_automation import jsonc
from foundry_automation import owner_agent as OA

ROUTER = "http://192.168.1.10:11435"
MINE = ('{\r\n  // my own settings\r\n  "$schema": "https://app.kilo.ai/config.json",\r\n'
        '  "model": "x/y", /* mine */\r\n  "mcp": {\r\n'
        '    "mine": {"type": "local", "command": ["x"], "enabled": false} // keep\r\n  },\r\n}\r\n')


@pytest.fixture()
def xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv(OA.KEY_ENV, raising=False)
    return tmp_path / "xdg"


def _file(xdg, kind, text=None, name=None):
    f = xdg / kind / (name or OA.FILES[kind][0])
    if text is not None:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text.encode("utf-8"))
    return f


def _decide(perm: dict, tool: str, what: str = "*") -> str:
    """As both programs do it: every rule in the order written, the last one that fits wins."""
    hit = None
    for key, val in perm.items():
        if not fnmatch.fnmatchcase(tool, key):
            continue
        for pat, action in (val.items() if isinstance(val, dict) else [("*", val)]):
            if fnmatch.fnmatchcase(what, pat):
                hit = action
    return hit


# ------------------------------------------------------------------ what is written

def test_the_reading_tools_are_the_routers_own_list(tmp_path):
    """The agent may call these unasked, so the list must be exactly what the router calls
    read-only. A tool that changes its class, or a new one, fails here until the list follows."""
    from foundry_router import owner_door as OD
    from tests.test_owner_door_v382 import _app
    app = _app(tmp_path)
    with TestClient(app):
        # the whole catalog: the goal tools are listed only while goals are on
        app.state.services.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(goals=True))
        tools = OD.mcp_tools(app.state.services)
        cls = {t.name: t.cls for t in OD.offered(app.state.services.chat)}
    read_only = sorted(t.name for t in tools if t.annotations.readOnlyHint)
    assert list(OA.READ_TOOLS) == read_only
    assert {cls[n] for n in OA.READ_TOOLS} == {"read", "preview"}
    # every other tool of the door asks at the agent, the drafts too (they run at once there)
    perm = OA.permission()
    for t in tools:
        want = "allow" if t.name in OA.READ_TOOLS else "ask"
        assert _decide(perm, f"{OA.NAME}_{t.name}") == want, t.name
    # the names the files point at are the router's own
    from foundry_router.db import OWNER_PERSONA
    assert OA.PERSONA == OWNER_PERSONA["virtual_name"]
    base = (app.state.services.config_store.config.mcp_aggregator.base_path or "/mcp").rstrip("/")
    assert OA.MCP_PATH == base + "/owner" and OD.PAGE


def test_what_the_agent_may_do_unasked():
    perm = OA.permission()
    assert list(perm)[0] == "*" and perm["*"] == "ask"           # everything asks first
    keys = list(perm)
    assert keys.index(OA.NAME + "_*") < min(keys.index(f"{OA.NAME}_{t}") for t in OA.READ_TOOLS)
    for tool, what, want in (
            ("read", "src/a.lua", "allow"), ("read", ".env", "ask"), ("read", "x/.env.local", "ask"),
            ("read", ".env.example", "allow"), ("glob", "*", "allow"), ("grep", "*", "allow"),
            ("list", "*", "allow"), ("todowrite", "*", "allow"), ("question", "*", "allow"),
            ("edit", "src/a.lua", "ask"), ("write", "a", "ask"), ("bash", "rm -rf x", "ask"),
            ("bash", "ls", "ask"), ("webfetch", "*", "ask"), ("task", "*", "ask"),
            ("cron_create", "*", "ask"), ("external_directory", "C:/x", "ask"),
            ("some-server_delete_everything", "*", "ask"),
            (OA.NAME + "_owner_brief", "*", "allow"), (OA.NAME + "_get_queue", "*", "allow"),
            (OA.NAME + "_set_cutoffs", "*", "ask"), (OA.NAME + "_owner_memory_add", "*", "ask"),
            (OA.NAME + "_set_settings", "*", "ask"), (OA.NAME + "_a_tool_of_next_year", "*", "ask"),
            (OA.NAME + "_owner_memory", "*", "allow")):
        assert _decide(perm, tool, what) == want, (tool, what)
    assert "deny" not in json.dumps(perm) and set(json.dumps(perm).count(x) and x for x in ("allow", "ask")) == {"allow", "ask"}


def test_the_three_entries_and_no_key_in_them():
    e = OA.entries(ROUTER)
    assert list(e) == list(OA.OWN) == [("provider", "foundry-owner"), ("mcp", "foundry-owner"),
                                       ("agent", "owner")]
    prov, mcp, agent = e.values()
    assert prov["options"] == {"baseURL": ROUTER + "/v1", "apiKey": "{env:FOUNDRY_OWNER_KEY}"}
    assert list(prov["models"]) == ["Foundry-Owner"] and prov["npm"] == "@ai-sdk/openai-compatible"
    assert mcp == {"type": "remote", "url": ROUTER + "/mcp/owner", "enabled": True, "oauth": False,
                   "timeout": 30000, "headers": {"Authorization": "Bearer {env:FOUNDRY_OWNER_KEY}"}}
    assert agent["model"] == "foundry-owner/Foundry-Owner" and agent["mode"] == "primary"
    assert agent["prompt"] == OA.PROMPT and "owner_brief" in OA.PROMPT and "owner_inbox" in OA.PROMPT
    assert "owner_card" in OA.PROMPT and "Nothing has changed yet" in OA.PROMPT
    text = json.dumps(list(e.values()))
    assert "fnd_" not in text and text.count("{env:FOUNDRY_OWNER_KEY}") == 2
    # the form both programs read: no OpenCode-2-only names (Kilo refuses them)
    assert not {"permissions", "system", "providers", "agents"} & (set(agent) | set(prov) | set(mcp))
    assert OA.entries(ROUTER, "/tools/owner")[("mcp", "foundry-owner")]["url"] == ROUTER + "/tools/owner"


@pytest.mark.parametrize("typed,want", [
    ("http://192.168.1.10:11435", ROUTER), ("192.168.1.10:11435", ROUTER),
    (" http://192.168.1.10:11435/ ", ROUTER), ("http://192.168.1.10:11435/v1", ROUTER),
    ("http://192.168.1.10:11435/mcp/owner/", ROUTER), ("https://router.example.com", "https://router.example.com"),
    ("http://[fd00::5]:11435", "http://[fd00::5]:11435"), ("http://my_pc:11435", "http://my_pc:11435"),
    ("HTTP://Router.Example.com:8443", "http://Router.Example.com:8443"), ("localhost:1", "http://localhost:1")])
def test_the_routers_address_as_typed(typed, want):
    assert OA.router_base(typed) == want


@pytest.mark.parametrize("typed", [
    "", "   ", "ftp://x", "file:///c:/x", "http://", "http://user:pw@host:1", "http://key@host",
    "http://host:1/?key=fnd_abc", "http://host:1/#x", "http://host:1/some/page", "http://host:port",
    "http://ho st:1", "http://{env:X}:1", "http://host:1\nx", "http://[::1", "http://[zz]:1",
    "http://host＠evil.example", "http://evil.example\\.good.example", "http://host:1@evil.example",
    "http://-host:1", "http://host:999999", "http://host.:1"])
def test_an_address_that_could_carry_a_key_or_is_none_is_refused(typed, xdg):
    with pytest.raises(OA.OwnerAgentError):
        OA.router_base(typed)
    r = OA.run("write", ["kilo"], typed)
    assert not r["ok"] and r["error"] and not (xdg / "kilo").exists()


def test_a_path_is_only_a_path():
    assert OA.mcp_path("") == "/mcp/owner" and OA.mcp_path("tools/owner/") == "/tools/owner"
    for bad in ("/mcp/owner?x=1", "/a b", "/../x#y", "//", "/mcp/{env:X}"):
        with pytest.raises(OA.OwnerAgentError):
            OA.mcp_path(bad)


# ------------------------------------------------------------------ the file

def test_where_each_program_reads_its_config(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "x")}
    assert OA.config_dir("kilo", env) == tmp_path / "x" / "kilo"
    assert OA.config_dir("opencode", {}, home=str(tmp_path)) == tmp_path / ".config" / "opencode"
    assert OA.config_file("kilo", env).name == "kilo.jsonc"                   # a new file
    (tmp_path / "x" / "opencode").mkdir(parents=True)
    (tmp_path / "x" / "opencode" / "opencode.json").write_text("{}", encoding="utf-8")
    assert OA.config_file("opencode", env).name == "opencode.json"            # the one that is there
    (tmp_path / "x" / "opencode" / "opencode.jsonc").write_text("{}", encoding="utf-8")
    assert OA.config_file("opencode", env).name == "opencode.jsonc"
    with pytest.raises(OA.OwnerAgentError):
        OA.config_dir("cline", env)


def test_no_test_reaches_a_real_config_folder(monkeypatch, tmp_path):
    """tests/conftest.py: with XDG_CONFIG_HOME not set by the test, the writer looks in an
    empty folder of the test run, never under the home folder."""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for xdg_value in (None, "   "):
        if xdg_value:
            monkeypatch.setenv("XDG_CONFIG_HOME", xdg_value)
        for kind in OA.KINDS:
            d = OA.config_dir(kind)
            assert pathlib.Path(os.path.expanduser("~")) / ".config" not in [d, *d.parents]
            assert not OA.config_file(kind).exists()


def test_a_first_write_makes_the_file_and_a_preview_makes_nothing(xdg):
    r = OA.run("write", ["kilo", "opencode"], ROUTER, dry_run=True)
    assert r["ok"] and r["changed"] and r["dry_run"] and not xdg.exists()
    for x in r["results"]:
        assert x["diff"].startswith("--- ") and '+    "foundry-owner": {' in x["diff"]
        assert set(x["state"].values()) == {"missing"} and "backup" not in x
    r = OA.run("write", ["kilo", "opencode"], ROUTER)
    assert r["ok"] and r["changed"] and r["key_env"] == "FOUNDRY_OWNER_KEY" and r["key_set"] is False
    for kind in OA.KINDS:
        f = _file(xdg, kind)
        data = json.loads(f.read_text(encoding="utf-8"))                      # plain JSON too
        assert list(data) == ["$schema", "provider", "mcp", "agent"]
        assert data["$schema"] == OA.SCHEMA[kind]
        assert data["provider"]["foundry-owner"] == OA.provider_block(ROUTER)
        assert data["mcp"]["foundry-owner"] == OA.mcp_block(ROUTER)
        assert data["agent"]["owner"] == OA.agent_block()
        assert OA.secrets_in(f.read_text(encoding="utf-8")) == []
        assert [p.name for p in f.parent.iterdir()] == [f.name]               # no backup of nothing
        # the rules stand in the file in the order that is the rule
        assert list(data["agent"]["owner"]["permission"]) == list(OA.permission())
        assert list(data["agent"]["owner"]["permission"]["read"]) == ["*", "*.env", "*.env.*", "*.env.example"]
    again = OA.run("write", ["kilo", "opencode"], ROUTER)
    assert again["ok"] and not again["changed"]
    assert all(set(x["state"].values()) == {"same"} and not x["diff"] for x in again["results"])


def test_an_existing_file_keeps_everything_that_is_not_foundrys(xdg):
    f = _file(xdg, "kilo", MINE)
    r = OA.apply("kilo", "write", ROUTER)
    assert r["ok"] and r["changed"], r
    new = f.read_bytes().decode("utf-8")
    assert "\n" not in new.replace("\r\n", "")                    # its own line ends, throughout
    for kept in ("// my own settings", '"model": "x/y", /* mine */',
                 '"mine": {"type": "local", "command": ["x"], "enabled": false}, // keep'):
        assert kept in new
    data = jsonc.parse(new)
    assert data["model"] == "x/y" and data["mcp"]["mine"]["command"] == ["x"]
    assert data["mcp"]["foundry-owner"] == OA.mcp_block(ROUTER) and data["agent"]["owner"]["mode"] == "primary"
    bak = pathlib.Path(r["backup"])
    assert bak.read_bytes() == MINE.encode() and bak.parent == f.parent
    assert re.fullmatch(r"kilo\.jsonc\.foundry-owner-\d{8}-\d{6}\.bak", bak.name)
    # a preview of the removal leaves no copy and no change
    names = sorted(p.name for p in f.parent.iterdir())
    r = OA.apply("kilo", "remove", dry_run=True)
    assert r["ok"] and r["changed"] and "backup" not in r
    assert sorted(p.name for p in f.parent.iterdir()) == names and f.read_bytes().decode() == new
    # and Remove gives the file back byte for byte, with a copy of what it took out of
    r = OA.apply("kilo", "remove")
    assert r["ok"] and r["changed"] and set(r["state"].values()) == {"there"}
    assert f.read_bytes() == MINE.encode()
    assert pathlib.Path(r["backup"]).read_bytes().decode() == new
    assert any("given back as it was" in n for n in r["notes"])
    assert OA.apply("kilo", "remove")["changed"] is False


SHAPES = [
    "", "  \n", "\ufeff",                                       # a file with nothing in it yet
    "{}", "{}\n", '{"model": "x/y"}', '{"a": 1,}',
    '{\n  "mcp": {"mine": {"enabled": false}}\n}\n',
    '{\n  "mcp": {},\n  "x": 1\n}\n',
    '{\n  "provider": {}, "agent": {}, "mcp": {}\n}',
    '{\n  "a": 1 /* c */ }\n',
    '{\n    "a": {\n        "b": 1 }\n  }\n',
    '{\r\n\t"agent": {"build": {"mode": "primary"}},\r\n\t"x": [1, 2]\r\n}',
    '// only a comment in front\n{"x": 1}\n// and one behind\n',
    "\ufeff{\n  \"x\": 1\n}\n",
]


@pytest.mark.parametrize("kind,name", [("kilo", "kilo.jsonc"), ("kilo", "kilo.json"),
                                       ("opencode", "opencode.json")])
@pytest.mark.parametrize("text", SHAPES)
def test_remove_gives_a_file_back_as_it_was_whatever_its_shape(xdg, kind, name, text):
    f = _file(xdg, kind, text, name)
    was = f.read_bytes()
    r = OA.apply(kind, "write", ROUTER)
    assert r["ok"] and r["changed"] and r["file"].endswith(name), r
    data = jsonc.parse(f.read_bytes().decode("utf-8-sig"))
    assert all(jsonc.get(data, p) for p in OA.OWN)
    assert f.read_bytes().startswith(OA.BOM) == was.startswith(OA.BOM)      # the mark stays
    assert OA.status(kind, ROUTER)["state"] == "written"
    assert OA.apply(kind, "remove", dry_run=True)["ok"]
    r = OA.apply(kind, "remove")
    assert r["ok"] and f.read_bytes() == was, (r, f.read_bytes())
    # and a second round: the copy of the first one is not in the way
    assert OA.apply(kind, "write", ROUTER)["ok"]
    r = OA.apply(kind, "remove")
    assert r["ok"] and f.read_bytes() == was, (r, f.read_bytes())


def test_a_write_for_another_router_in_between_and_remove_still_gives_the_file_back(xdg):
    f = _file(xdg, "kilo", MINE)
    assert OA.apply("kilo", "write", "http://10.0.0.1:1")["ok"]
    with_a = f.read_bytes()
    r = OA.apply("kilo", "write", ROUTER)
    assert r["ok"] and any("mcp.foundry-owner is in the file with other content and is replaced" in n
                           for n in r["notes"]), r["notes"]
    assert pathlib.Path(r["backup"]).read_bytes() == with_a      # the newest copy holds the entries
    r = OA.apply("kilo", "remove")
    assert r["ok"] and f.read_bytes() == MINE.encode()           # ... and is not what comes back
    # the copy of before has gone out of the five: the entries are taken out, the rest stays
    assert OA.apply("kilo", "write", ROUTER)["ok"]
    for p in OA.backups(f):
        p.unlink()
    r = OA.apply("kilo", "remove")
    assert r["ok"] and jsonc.parse(f.read_text(encoding="utf-8")) == jsonc.parse(MINE)
    assert "// my own settings" in f.read_text(encoding="utf-8")


def test_the_second_file_of_a_program_does_not_hide_the_entries(xdg):
    j = _file(xdg, "kilo", '{"x": 1}', "kilo.json")
    assert OA.apply("kilo", "write", ROUTER)["file"].endswith("kilo.json")
    c = _file(xdg, "kilo", '{\n  // came later\n}\n', "kilo.jsonc")
    assert OA.status("kilo", ROUTER)["state"] == "written" and OA.status("kilo")["file"].endswith("kilo.json")
    assert OA.apply("kilo", "write", ROUTER)["changed"] is False              # not a second set
    r = OA.apply("kilo", "remove")
    assert r["ok"] and r["file"].endswith("kilo.json") and j.read_text(encoding="utf-8") == '{"x": 1}'
    assert c.read_text(encoding="utf-8") == '{\n  // came later\n}\n'
    assert OA.apply("kilo", "write", ROUTER, dry_run=True)["file"].endswith("kilo.jsonc")   # the usual one again


def test_a_read_only_file(xdg):
    f = _file(xdg, "kilo", MINE)
    os.chmod(f, 0o444)
    try:
        r = OA.apply("kilo", "write", ROUTER)
        if os.name == "nt":                              # Windows will not replace it
            assert not r["ok"] and "it is as it was" in r["error"] and f.read_bytes() == MINE.encode()
        else:                                            # elsewhere the folder decides: it stays read-only
            assert r["ok"] and (os.stat(f).st_mode & 0o777) == 0o444
        assert not list(f.parent.glob("*.tmp"))
    finally:
        os.chmod(f, 0o644)
    r = OA.apply("kilo", "write", "http://10.0.0.3:1")           # and nothing of the try is in the way
    assert r["ok"] and not list(f.parent.glob("*.tmp"))
    for _ in range(OA.BACKUPS_KEPT + 2):                         # read-only copies of it go too
        assert OA.apply("kilo", "remove")["ok"] and OA.apply("kilo", "write", ROUTER)["ok"]
    assert len(OA.backups(f)) == OA.BACKUPS_KEPT


def test_remove_after_the_file_changed_takes_the_entries_and_keeps_the_rest(xdg):
    f = _file(xdg, "kilo", '{\n  "mcp": {},\n  "x": 1\n}\n')
    assert OA.apply("kilo", "write", ROUTER)["ok"]
    mine = f.read_text(encoding="utf-8").replace('"x": 1', '"x": 2, // changed by me\n  "y": [3]')
    f.write_text(mine, encoding="utf-8")
    r = OA.apply("kilo", "remove")
    assert r["ok"] and any("has changed since" in n for n in r["notes"])
    out = f.read_text(encoding="utf-8")
    assert jsonc.parse(out) == {"x": 2, "y": [3]} and "// changed by me" in out
    assert pathlib.Path(r["backup"]).read_text(encoding="utf-8") == mine
    # a file Foundry made itself: its $schema line is left, and said
    g = _file(xdg, "opencode")
    assert OA.apply("opencode", "write", ROUTER)["ok"]
    r = OA.apply("opencode", "remove")
    assert r["ok"] and any("Foundry made this file" in n for n in r["notes"])
    assert json.loads(g.read_text(encoding="utf-8")) == {"$schema": OA.SCHEMA["opencode"]}
    # nothing in it at all
    g.write_text("  \n", encoding="utf-8")
    r = OA.apply("opencode", "remove")
    assert r["ok"] and not r["changed"] and "empty" in r["notes"][0] and g.read_text(encoding="utf-8") == "  \n"


def test_rules_in_another_order_are_not_the_same_rules(xdg):
    f = _file(xdg, "kilo")
    assert OA.apply("kilo", "write", ROUTER)["ok"]
    d = json.loads(f.read_text(encoding="utf-8"))
    read = d["agent"]["owner"]["permission"]["read"]
    d["agent"]["owner"]["permission"]["read"] = {k: read[k] for k in ("*.env", "*.env.*", "*.env.example", "*")}
    assert d["agent"]["owner"] == OA.agent_block()               # equal as a dict, and yet:
    f.write_text(json.dumps(d, indent=2), encoding="utf-8")
    assert _decide(d["agent"]["owner"]["permission"], "read", ".env") == "allow"
    assert OA.status("kilo", ROUTER)["state"] == "written, differs from this version"
    r = OA.apply("kilo", "write", ROUTER)
    assert r["ok"] and r["changed"] and r["state"]["agent.owner"] == "different"
    now = json.loads(f.read_text(encoding="utf-8"))["agent"]["owner"]["permission"]
    assert _decide(now, "read", ".env") == "ask" and OA.status("kilo", ROUTER)["state"] == "written"


def test_an_entry_that_stands_twice_goes_twice(xdg):
    text = ('{\n  "mcp": {\n    "foundry-owner": {"type": "remote"},\n    "mine": {"a": 1},\n'
            '    "foundry-owner": {"type": "local"}\n  }\n}\n')
    f = _file(xdg, "kilo", text)
    r = OA.apply("kilo", "remove")
    assert r["ok"] and jsonc.parse(f.read_text(encoding="utf-8")) == {"mcp": {"mine": {"a": 1}}}
    assert "foundry-owner" not in f.read_text(encoding="utf-8")
    t = '{"a": 1, "b": 2, "c": 3, "b": 4}'
    once = jsonc.remove_key(t, ("b",))
    assert jsonc.parse(once) == {"a": 1, "b": 2, "c": 3}
    assert jsonc.parse(jsonc.remove_key(once, ("b",))) == {"a": 1, "c": 3}
    assert jsonc.remove_key('{"a": {"k": 1}, "a": {"j": 2}}', ("a", "k")) == '{"a": {"k": 1}, "a": {"j": 2}}'


def test_a_preview_shows_only_the_names_of_what_is_not_foundrys(xdg):
    """Any line of the user's can hold a key, under any name: in an address, a list, a comment."""
    text = ('{\n  "provider": {\n    "mine": {"options": {"apiKey": "sk-live-0123456789abcdef"}}\n  },\n'
            '  "mcp": {\n    "db": {"url": "https://mcp.example.com/mcp?apiKey=qqq111", "x": 5},\n'
            '    "other": {"command": ["npx", "--api-key", "zzz222"], "environment": {"GITHUB_PAT": "ghp_333"},\n'
            '              "headers": {"Cookie": "sid=444", "Authorization": "Bearer abc.def.ghi"}} // pw: 555\n'
            '  }\n}\n')
    f = _file(xdg, "kilo", text)
    r = OA.apply("kilo", "write", ROUTER, dry_run=True)
    assert r["ok"] and r["diff"]
    for secret in ("sk-live", "qqq111", "zzz222", "ghp_333", "sid=444", "abc.def.ghi", "555", "npx"):
        assert secret not in r["diff"], secret
    assert '"GITHUB_PAT": "***"' in r["diff"] and '"command": ["***", "***", "***"]' in r["diff"]
    assert "// ***" in r["diff"] and '"x": 5' in r["diff"]                  # names and numbers stay
    # Foundry's own lines are whole
    assert '"apiKey": "{env:FOUNDRY_OWNER_KEY}"' in r["diff"]
    assert '"Authorization": "Bearer {env:FOUNDRY_OWNER_KEY}"' in r["diff"]
    assert f'"url": "{ROUTER}/mcp/owner"' in r["diff"] and '"foundry-owner_owner_brief": "allow"' in r["diff"]
    # nothing of a fresh file is hidden, and the removal shows what goes
    fresh = OA.apply("opencode", "write", ROUTER, dry_run=True)["diff"]
    assert "***" not in fresh and OA.SCHEMA["opencode"] in fresh
    assert OA.apply("kilo", "write", ROUTER)["ok"]
    gone = OA.apply("kilo", "remove", dry_run=True)["diff"]
    assert f'-      "url": "{ROUTER}/mcp/owner",' in gone and "ghp_333" not in gone and "zzz222" not in gone
    assert OA._mask('+  "a": "b\\"c", /* k: v */ "d": ""\n', set()) == '+  "a": "***", /* *** */ "d": ""\n'


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX; on Windows the folder's rights apply")
def test_the_file_and_its_copies_keep_the_files_rights(xdg):
    f = _file(xdg, "opencode", '{"provider": {"mine": {"options": {"apiKey": "literal"}}}}')
    os.chmod(f, 0o600)
    r = OA.apply("opencode", "write", ROUTER)
    assert r["ok"] and (os.stat(f).st_mode & 0o777) == 0o600
    assert (os.stat(r["backup"]).st_mode & 0o777) == 0o600
    r = OA.apply("opencode", "remove")
    assert (os.stat(f).st_mode & 0o777) == 0o600 and (os.stat(r["backup"]).st_mode & 0o777) == 0o600


def test_a_link_stays_a_link(xdg, tmp_path):
    real = tmp_path / "dotfiles" / "kilo.jsonc"
    real.parent.mkdir()
    real.write_text(MINE, encoding="utf-8", newline="")
    f = _file(xdg, "kilo")
    f.parent.mkdir(parents=True)
    try:
        os.symlink(real, f)
    except (OSError, NotImplementedError):
        pytest.skip("this account may not make links")
    r = OA.apply("kilo", "write", ROUTER)
    assert r["ok"] and f.is_symlink() and any("is a link" in n for n in r["notes"])
    assert "foundry-owner" in real.read_text(encoding="utf-8")
    assert pathlib.Path(r["backup"]).parent == real.parent
    assert OA.apply("kilo", "remove")["ok"] and f.is_symlink() and real.read_bytes() == MINE.encode()


def test_a_folder_where_the_file_should_be(xdg):
    (xdg / "kilo" / "kilo.jsonc").mkdir(parents=True)
    r = OA.apply("kilo", "write", ROUTER)                        # the .jsonc is no file: a new one
    assert not r["ok"] and r["error"] and (xdg / "kilo" / "kilo.jsonc").is_dir()


def test_an_entry_that_differs_is_put_right_and_others_of_its_kind_stay(xdg):
    old = OA.with_entries(None, "opencode", "http://10.0.0.9:1")
    data = json.loads(old)
    data["agent"]["build"] = {"mode": "primary"}
    data["agent"]["owner"]["permission"]["bash"] = "allow"                     # someone loosened it
    data["provider"]["other"] = {"npm": "x"}
    f = _file(xdg, "opencode", json.dumps(data, indent=2) + "\n")
    st = OA.status("opencode", ROUTER)
    assert st["state"] == "written, differs from this version" and st["tools_url"] == "http://10.0.0.9:1/mcp/owner"
    r = OA.apply("opencode", "write", ROUTER, dry_run=True)
    assert r["state"] == {"provider.foundry-owner": "different", "mcp.foundry-owner": "different",
                          "agent.owner": "different"}
    assert f.read_text(encoding="utf-8") == json.dumps(data, indent=2) + "\n"   # a preview only
    assert OA.apply("opencode", "write", ROUTER)["ok"]
    now = json.loads(f.read_text(encoding="utf-8"))
    assert now["agent"]["owner"] == OA.agent_block() and now["agent"]["build"] == {"mode": "primary"}
    assert now["provider"]["other"] == {"npm": "x"} and OA.status("opencode", ROUTER)["state"] == "written"
    assert OA.apply("opencode", "remove")["ok"]
    left = json.loads(f.read_text(encoding="utf-8"))
    assert left == {"$schema": OA.SCHEMA["opencode"], "provider": {"other": {"npm": "x"}},
                    "agent": {"build": {"mode": "primary"}}}                   # "mcp" was only ours


@pytest.mark.parametrize("text,word", [
    ('{"mcp": [1, 2]}', '"mcp" in this file is not an object'),
    ('{"agent": null}', '"agent" in this file is not an object'),
    ('{"provider": "x"}', "not an object"),
    ("[1, 2]", "does not hold a JSON object"),
    ('{"a": 1,, }', "not valid JSON with comments"),
    ('{"a": 1} trailing', "not valid JSON with comments")])
def test_a_file_it_cannot_edit_safely_is_left_alone(xdg, text, word):
    f = _file(xdg, "kilo", text)
    for action in ("write", "remove"):
        r = OA.apply("kilo", action, ROUTER)
        if action == "remove" and "not an object" in word and not text.startswith("["):
            assert r["ok"] and not r["changed"]                  # nothing of ours is in it
        else:
            assert not r["ok"] and word in r["error"] and "nothing was changed" in r["error"], r
        assert f.read_text(encoding="utf-8") == text
        assert [p.name for p in f.parent.iterdir()] == [f.name]
    assert OA.run("write", ["kilo", "opencode"], ROUTER, dry_run=True)["ok"] is False


def test_other_encodings_and_a_byte_order_mark(xdg):
    f = _file(xdg, "kilo")
    f.parent.mkdir(parents=True)
    f.write_bytes(b'{"name": "caf\xe9"}')
    r = OA.apply("kilo", "write", ROUTER)
    assert not r["ok"] and "not UTF-8" in r["error"] and f.read_bytes() == b'{"name": "caf\xe9"}'
    f.write_bytes(b"\xef\xbb\xbf" + '{"name": "café"}\n'.encode("utf-8"))
    r = OA.apply("kilo", "write", ROUTER)
    assert r["ok"] and f.read_bytes().startswith(b"\xef\xbb\xbf")          # the mark stays
    assert jsonc.parse(f.read_bytes().decode("utf-8-sig"))["name"] == "café"
    assert pathlib.Path(r["backup"]).read_bytes().startswith(b"\xef\xbb\xbf")


def test_a_write_that_goes_wrong_puts_the_file_back(xdg, monkeypatch):
    f = _file(xdg, "kilo", MINE)

    real, calls = OA._write, []

    def half(path, data):                                # a write that breaks off in the file
        calls.append(len(data))
        if len(calls) == 1:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data[:40])
            raise OSError("disk full")
        real(path, data)
    monkeypatch.setattr(OA, "_write", half)
    r = OA.apply("kilo", "write", ROUTER)
    assert not r["ok"] and "it is as it was" in r["error"] and f.read_bytes() == MINE.encode()
    assert pathlib.Path(r["backup"]).read_bytes() == MINE.encode()            # and the copy is named
    # a file that did not exist is not left behind half written
    calls.clear()
    g = _file(xdg, "opencode")
    r = OA.apply("opencode", "write", ROUTER)
    assert not r["ok"] and "it is as it was" in r["error"] and not g.exists() and g.parent.is_dir()
    # written, but it reads back differently
    calls.clear()
    monkeypatch.setattr(OA, "_write", lambda path, data: real(path, data + b" ") if not calls
                        and not calls.append(1) else real(path, data))
    r = OA.apply("kilo", "write", ROUTER)
    assert not r["ok"] and f.read_bytes() == MINE.encode()


def test_the_real_write_failing_changes_nothing_and_leaves_no_file_behind(xdg, monkeypatch):
    """The writer's own step that puts the new file in place fails (a locked file, no room)."""
    f = _file(xdg, "kilo", MINE)
    tried = []

    def refuse(a, b):
        tried.append(b)
        raise PermissionError("in use")
    monkeypatch.setattr(OA.os, "replace", refuse)
    r = OA.apply("kilo", "write", ROUTER)
    assert not r["ok"] and "could not write the file, it is as it was" in r["error"] and "in use" in r["error"]
    assert f.read_bytes() == MINE.encode()
    assert len(tried) == 1                               # the file was never touched: nothing to put back
    left = sorted(p.name for p in f.parent.iterdir())
    assert left == sorted(["kilo.jsonc", pathlib.Path(r["backup"]).name])     # no .tmp
    out = []
    from foundry_client.__main__ import cmd_owner_agent
    a = types.SimpleNamespace(kilo=True, opencode=False, router=ROUTER, path="", remove=False, dry_run=False)
    assert cmd_owner_agent({"client": {}}, a, out=out.append) == 1
    assert any("the copy of before:" in line for line in out)


def test_backups_one_before_each_change_and_only_the_last_few_are_kept(xdg):
    f = _file(xdg, "kilo", MINE)
    t = [1_800_000_000.0]
    seen = []
    for i in range(OA.BACKUPS_KEPT + 3):
        t[0] += 61
        r = OA.apply("kilo", "write", f"http://10.0.0.{i + 1}:1", clock=lambda: t[0])
        assert r["ok"] and r["changed"]
        seen.append(pathlib.Path(r["backup"]).name)
    left = sorted(p.name for p in f.parent.glob("*.bak"))
    assert left == sorted(seen[-OA.BACKUPS_KEPT:])
    # two in the same second do not write over each other
    a = OA.apply("kilo", "write", "http://10.0.1.1:1", clock=lambda: t[0])
    b = OA.apply("kilo", "write", "http://10.0.1.2:1", clock=lambda: t[0])
    assert a["backup"] != b["backup"] and pathlib.Path(b["backup"]).exists()
    # a file of the user's that only looks like one is not touched
    mine = f.parent / "kilo.jsonc.bak"
    mine.write_text("mine", encoding="utf-8")
    for i in range(OA.BACKUPS_KEPT + 2):
        t[0] += 61
        OA.apply("kilo", "write", f"http://10.0.2.{i + 1}:1", clock=lambda: t[0])
    assert mine.read_text(encoding="utf-8") == "mine"


def test_remove_where_there_is_nothing(xdg):
    r = OA.run("remove", ["kilo", "opencode"])
    assert r["ok"] and not r["changed"] and not xdg.exists()
    f = _file(xdg, "kilo", '{\n  "agent": {"owner": {"mode": "all"}},\n  "x": 1\n}\n')
    # an agent called owner that somebody else wrote is still the name Foundry owns
    r = OA.apply("kilo", "remove", dry_run=True)
    assert r["ok"] and r["changed"] and '-  "agent": {"owner": {"mode": "***"}},' in r["diff"]
    assert f.read_text(encoding="utf-8").count("owner") == 1


def test_the_second_file_of_a_program_is_said(xdg):
    _file(xdg, "opencode", "{}", "opencode.jsonc")
    _file(xdg, "opencode", '{"mcp": {}}', "opencode.json")
    r = OA.apply("opencode", "write", ROUTER, dry_run=True)
    assert r["ok"] and r["file"].endswith("opencode.jsonc")
    assert any("opencode.json is in the same folder too" in n for n in r["notes"])
    assert any("unencrypted" in n for n in r["notes"])
    assert not any("unencrypted" in n for n in
                   OA.apply("opencode", "write", "https://router.example.com", dry_run=True)["notes"])


def test_a_key_in_foundrys_own_entries_is_found():
    text = OA.with_entries(None, "kilo", ROUTER)
    assert OA.secrets_in(text) == []
    d = json.loads(text)
    d["provider"]["foundry-owner"]["options"]["apiKey"] = "fnd_a_real_key_1234567890"
    d["mcp"]["foundry-owner"]["headers"]["Authorization"] = "Bearer fnd_a_real_key_1234567890"
    assert OA.secrets_in(json.dumps(d)) == ["provider.foundry-owner.options.apiKey",
                                            "mcp.foundry-owner.headers.Authorization"]


def test_status_for_the_page(xdg):
    assert [OA.status(k, ROUTER)["state"] for k in OA.KINDS] == ["not written", "not written"]
    OA.apply("kilo", "write", ROUTER)
    st = OA.status("kilo", ROUTER)
    assert (st["state"], st["exists"], st["label"]) == ("written", True, "Kilo")
    assert st["entries"] == ["provider.foundry-owner", "mcp.foundry-owner", "agent.owner"]
    assert st["tools_url"] == ROUTER + "/mcp/owner" and st["router"] == ROUTER
    assert OA.status("kilo", "http://10.9.9.9:1")["state"] == "written for another router"
    # written by the command for another path: its own path counts, not the default
    OA.apply("kilo", "write", ROUTER, "/tools/owner")
    assert OA.status("kilo", ROUTER)["state"] == "written"
    assert OA.status("kilo", ROUTER)["tools_url"] == ROUTER + "/tools/owner"
    OA.apply("kilo", "write", ROUTER)
    f = _file(xdg, "kilo")
    f.write_text(jsonc.remove_key(f.read_text(encoding="utf-8"), ("agent",)), encoding="utf-8")
    assert OA.status("kilo", ROUTER)["state"] == "partly written"
    f.write_text("{ nope", encoding="utf-8")
    st = OA.status("kilo", ROUTER)
    assert st["state"] == "cannot be read" and st["error"]
    assert OA.run("write", [], ROUTER) == {"ok": False, "error": "choose Kilo, OpenCode or both",
                                           "results": []}
    assert OA.run("write", ["cline"], ROUTER)["ok"] is False


# ------------------------------------------------------------------ taking a key out of JSONC

@pytest.mark.parametrize("text", [
    '{"a": 1, "b": 2, "c": 3}',
    '{\n  "a": 1,\n  "b": {"x": [1,2]}, // note b\n  "c": 3\n}\n',
    '{\n  // head\n  "a": 1, /* why */\n  "b": 2,\n  "c": 3,\n}\n',
    '{\r\n  "a": {\r\n    "k": 1\r\n  },\r\n  "b": 2\r\n}\r\n',
    '{"a": {"x": 1}}',
    '{\n  "a": 1\n  // tail comment\n}',
    '{ "a": 1 /* c */ , "b": 2 }',
    '{\n\t"a": "x,}",\n\t"b": [\n\t\t{"k": "//not a comment"}\n\t],\n\t"c": null\n}',
    '{\n  "a": 1, // first\n  "b": 2  // last, no comma\n}\n',
    '{"a":1,"b":2}', '{\n"a": 1\n,\n"b": 2\n}'])
def test_remove_key_takes_one_member_and_leaves_valid_text(text):
    data = jsonc.parse(text)
    for k in data:
        out = jsonc.remove_key(text, (k,))
        assert jsonc.parse(out) == {x: v for x, v in data.items() if x != k}, (k, out)
        assert out.count("//") + out.count("/*") <= text.count("//") + text.count("/*")
    assert jsonc.remove_key(text, ("not there",)) == text
    assert jsonc.remove_key(text, ()) == text


def test_remove_key_inside_and_what_stays_around_it():
    t = ('{\n  // top\n  "mcp": {\n    "keep": {"a": 1}, // mine\n    "foundry-owner": {\n'
         '      "type": "remote"\n    }\n  },\n  "z": [1]\n}\n')
    out = jsonc.remove_key(t, ("mcp", "foundry-owner"))
    assert out == '{\n  // top\n  "mcp": {\n    "keep": {"a": 1} // mine\n  },\n  "z": [1]\n}\n'
    assert jsonc.remove_key(t, ("mcp", "keep", "a")) == t.replace('{"a": 1}', "{}")
    assert jsonc.remove_key(t, ("z", 0)) == t                    # only members of objects
    with pytest.raises(jsonc.JsoncError):
        jsonc.remove_key('{"a": 1', ("a",))


# ------------------------------------------------------------------ the client: routes, command, page

@pytest.fixture()
def client(tmp_path, monkeypatch, xdg):
    import copy

    from foundry_client import api, config, secrets
    from foundry_client.manager import Manager
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"].update(state_dir=str(tmp_path / "state"), backend_url=ROUTER)
    m = Manager(cfg, popen=lambda argv, **kw: None)
    c = TestClient(api.create_app(m, "t" * 40), base_url="http://127.0.0.1")
    c.headers.update({"X-Client-Token": "t" * 40})
    return types.SimpleNamespace(c=c, m=m, cfg=cfg, xdg=xdg)


def test_the_clients_routes_preview_write_and_remove(client, monkeypatch):
    c = client.c
    anon = TestClient(c.app, base_url="http://127.0.0.1")
    assert anon.get("/api/owner-agent").status_code == 401
    assert anon.post("/api/owner-agent", json={"action": "write", "kilo": True}).status_code == 401
    st = c.get("/api/owner-agent").json()
    assert (st["router"], st["key_env"], st["key_set"], st["path"]) == (ROUTER, "FOUNDRY_OWNER_KEY",
                                                                       False, "/mcp/owner")
    assert [(p["label"], p["state"]) for p in st["programs"]] == [("Kilo", "not written"),
                                                                  ("OpenCode", "not written")]
    for body in ({}, {"action": "delete", "kilo": True}, {"action": "write"},
                 {"action": "write", "kilo": "yes"}, [1]):
        r = c.post("/api/owner-agent", json=body)
        assert r.status_code == 400 and r.json()["ok"] is False, body
    assert not client.xdg.exists()
    r = c.post("/api/owner-agent", json={"action": "preview", "kilo": True, "opencode": True})
    assert r.status_code == 200 and r.json()["dry_run"] and r.json()["changed"]
    assert not client.xdg.exists() and client.m.events == []
    r = c.post("/api/owner-agent", json={"action": "write", "kilo": True})
    assert r.status_code == 200 and r.json()["changed"] and len(r.json()["results"]) == 1
    assert _file(client.xdg, "kilo").is_file() and not _file(client.xdg, "opencode").exists()
    assert [(e["component"], e["text"].split(" to ")[0]) for e in client.m.events] == [
        ("kilo", "Owner agent written")]
    # the variable: only whether it is set, never what it holds
    monkeypatch.setenv("FOUNDRY_OWNER_KEY", "fnd_real_looking_key_1234567890")
    st = c.get("/api/owner-agent").json()
    assert st["key_set"] is True and "fnd_real" not in json.dumps(st)
    assert [p["state"] for p in st["programs"]] == ["written", "not written"]
    assert c.get("/api/owner-agent?router=http://10.1.1.1:5").json()["programs"][0]["state"] == \
        "written for another router"
    assert c.get("/api/owner-agent?router=http://[::1").status_code == 200   # never a 500
    r = c.post("/api/owner-agent", json={"action": "write", "kilo": True, "opencode": True,
                                         "router": "https://router.example.com/"})
    out = r.json()
    assert r.status_code == 200 and out["key_set"] is True and "fnd_real" not in r.text
    assert "fnd_real" not in _file(client.xdg, "kilo").read_text(encoding="utf-8")
    assert json.loads(_file(client.xdg, "opencode").read_text(encoding="utf-8"))["mcp"][
        "foundry-owner"]["url"] == "https://router.example.com/mcp/owner"
    # a bad address: 400, with each program's own answer, and nothing changed
    before = _file(client.xdg, "kilo").read_bytes()
    r = c.post("/api/owner-agent", json={"action": "write", "kilo": True, "router": "http://u:p@h:1"})
    assert r.status_code == 400 and "password" in r.json()["results"][0]["error"]
    assert _file(client.xdg, "kilo").read_bytes() == before
    r = c.post("/api/owner-agent", json={"action": "remove", "kilo": True, "opencode": True})
    assert r.status_code == 200 and r.json()["changed"]
    assert [p["state"] for p in c.get("/api/owner-agent").json()["programs"]] == ["not written"] * 2


def test_the_command_works_without_a_running_client(xdg, monkeypatch, capsys):
    from foundry_client.__main__ import main
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(xdg.parent / "client.toml"))
    monkeypatch.setenv("APPDATA", str(xdg.parent / "appdata"))
    assert main(["owner-agent", "--dry-run", "--router", ROUTER]) == 0
    out = capsys.readouterr().out
    assert "Kilo: " in out and "OpenCode: " in out and "would change" in out and "+++ " in out
    assert "FOUNDRY_OWNER_KEY" in out and "not set in this window" in out and not xdg.exists()
    assert main(["owner-agent", "--opencode", "--router", ROUTER]) == 0
    out = capsys.readouterr().out
    assert "OpenCode: " in out and "Kilo: " not in out and " changed" in out
    assert _file(xdg, "opencode").is_file() and not _file(xdg, "kilo").exists()
    assert main(["owner-agent", "--router", "ftp://x"]) == 1
    assert "http://" in capsys.readouterr().out
    assert main(["owner-agent", "--router", "http://[::1"]) == 1
    assert "cannot be read" in capsys.readouterr().out
    # with the variable set: said, and never shown
    monkeypatch.setenv("FOUNDRY_OWNER_KEY", "fnd_real_looking_key_1234567890")
    assert main(["owner-agent", "--opencode", "--router", "http://10.0.0.7:1"]) == 0
    out = capsys.readouterr().out
    assert "It is set in this window" in out and "fnd_real" not in out
    assert "fnd_real" not in _file(xdg, "opencode").read_text(encoding="utf-8")
    monkeypatch.delenv("FOUNDRY_OWNER_KEY")
    assert main(["owner-agent", "--remove"]) == 0
    assert "variable" not in capsys.readouterr().out             # nothing to set for a removal
    assert OA.status("opencode")["state"] == "not written"
    # with no --router: the client's own router
    assert main(["owner-agent", "--kilo"]) == 0
    assert json.loads(_file(xdg, "kilo").read_text(encoding="utf-8"))["mcp"]["foundry-owner"][
        "url"] == "http://127.0.0.1:11435/mcp/owner"


def test_the_page_has_the_owner_agent_section():
    import foundry_client
    page = (pathlib.Path(foundry_client.__file__).parent / "static" / "client.html").read_text(
        encoding="utf-8")
    for piece in ("function ownerAgentHtml()", 'data-do="oa-preview"', 'data-do="oa-write"',
                  'data-do="oa-remove"', 'data-do="oa-router"', 'data-oa="kilo"',
                  'data-oa="opencode"', 'api("owner-agent", "POST", {action, kilo: o.kilo, opencode: o.opencode, router: o.router})',
                  "The key is never written into a file", "Nothing is written until you press Write",
                  "${ownerAgentHtml()}", "Write the Owner agent for the router ${to} into",
                  '" · Owner tools at " + esc(p.tools_url)', "S.oa.st = null; S.oa.err = e.message;",
                  "Could not ask the client: ${esc(o.err)}", "the copy of before: ${x.backup}",
                  'if (action !== "remove" && !to) return toast(',
                  "if ((!S.oa.st || S.oa.n % 5 === 0) && !S.oa.asking)"):
        assert piece in page, piece
    # everything that comes from the client or a file goes through esc() into the page
    body = page[page.index("function ownerAgentHtml()"):page.index("function ownerAgentText(")]
    for raw in re.findall(r"\$\{([^{}]*?(?:p\.|o\.err|o\.router|o\.out|st\.)[^{}]*?)\}", body):
        assert "esc(" in raw or "?" in raw or raw.strip() in ("rows",), raw
    # a write and a remove are asked about first, a preview is not
    assert page.count('if (action === "write" && !confirm(') == 1
    assert page.count("if (action === \"remove\" && !confirm(") == 1
