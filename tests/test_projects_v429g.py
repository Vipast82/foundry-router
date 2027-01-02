"""Projects that are not games, the router's side (v0.181.432): the kind of a project, its
[software] table, and that a game's settings and page stay as they are."""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_automation import document as D
from foundry_automation import project_kind as PK
from foundry_automation import schema as S

P = "/admin/api/automation/projects"
HDR = {"X-Foundry-Automation": "1"}
PAGE = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "automation.html"
ROLES = {"implementer": "P-Build", "reviewer": "P-Review"}
TOOL = {"name": "tool", "roles": ROLES, "software": {"kind": "python", "env": "python"},
        "verify": {"checks": [{"name": "tests", "command": ["{python}", "-m", "pytest"]}]}}
GAME = {"name": "game", "roles": ROLES, "roblox": {"env_prefix": "GAME"}}


def put(client, project, settings, base=None):
    d = client.get(f"{P}/{project}/draft").json()
    doc = copy.deepcopy(base or d["doc"])
    doc["settings"] = copy.deepcopy(settings)
    return client.put(f"{P}/{project}/draft", json={"doc": doc, "etag": d["etag"]}, headers=HDR)


def deploy(client, project):
    etag = client.get(f"{P}/{project}/draft").json()["etag"]
    return client.post(f"{P}/{project}/deploy", json={"etag": etag, "note": ""}, headers=HDR)


def errors(r) -> list:
    return [e["path"] for e in r.json()["validation"]["errors"]]


# ------------------------------------------------------------------ the kind

def test_every_project_without_the_table_is_a_game():
    for raw in ({}, GAME, {"animaluprising": {}}, {"name": "x", "tasks": {"source": "json"}}, None):
        assert PK.kind_of(raw) == "game" and not PK.is_software(raw)
    assert PK.kind_of(TOOL) == "python"
    assert PK.kind_of({"software": {"kind": "blank"}}) == "blank"


def test_a_project_s_settings_save_and_deploy(client):
    r = put(client, "tool", TOOL)
    assert r.status_code == 200 and r.json()["validation"]["ok"], r.text
    assert deploy(client, "tool").status_code == 200
    # every setting of the table is taken by the server, each at a value that is not its default
    other = {"env": "none", "setup_command": ["{python}", "setup.py"], "setup_files": ["req.txt"],
             "setup_timeout_seconds": 60, "check_env": ["JAVA_HOME"], "git_hooks": "off",
             "fresh_copy": False, "locked_files": ["Makefile", "ci/"], "acceptance": "require",
             "acceptance_dir": "checks", "output_max_kb": 64, "try_text": "python -m tool",
             "sprints_at_once": 3}
    assert set(other) | {"kind"} == set(S.SOFTWARE_DEFAULTS)
    r = put(client, "tool", {**TOOL, "software": {"kind": "python", **other}})
    assert r.status_code == 200 and r.json()["validation"]["ok"], r.text
    assert deploy(client, "tool").status_code == 200
    doc = client.get(f"{P}/tool/draft").json()["doc"]
    assert doc["settings"]["software"] == {"kind": "python", **other}


def test_a_game_never_becomes_something_else_and_a_project_never_a_game(client):
    assert put(client, "g1", GAME).status_code == 200 and deploy(client, "g1").status_code == 200
    plain = {k: v for k, v in GAME.items() if k != "roblox"}      # a game whose table is only local
    assert put(client, "g2", plain).status_code == 200
    for project, settings in (("g1", GAME), ("g2", plain)):
        before = client.get(f"{P}/{project}/draft").json()
        r = put(client, project, {**settings, "software": {"kind": "python"}})
        assert r.status_code == 422 and r.json()["code"] == "project_kind", r.text
        assert client.get(f"{P}/{project}/draft").json() == before
    toml = 'schema_version = 1\nid = "g1"\n[roles]\nimplementer = "P-Build"\n[software]\nkind = "blank"\n'
    r = client.post(f"{P}/g1/import", json={"toml": toml}, headers=HDR)
    assert r.status_code == 422 and r.json()["code"] == "project_kind"

    assert put(client, "tool", TOOL).status_code == 200 and deploy(client, "tool").status_code == 200
    for s in (GAME, {k: v for k, v in TOOL.items() if k != "software"},
              {**TOOL, "software": {"kind": "blank"}}):
        r = put(client, "tool", s)
        assert r.status_code == 422 and r.json()["code"] == "project_kind"


def test_the_first_settings_come_in_by_import(client):
    toml = ('schema_version = 1\nid = "tool"\n[adapter]\nmodule = "%s"\n[workspace]\npath = "/x"\n'
            'allowed_dirs = ["src"]\n[roles]\nimplementer = "P-Build"\n[software]\nkind = "blank"\n'
            '[[verify.checks]]\nname = "t"\ncommand = ["npm", "test"]\n' % PK.ADAPTER)
    r = client.post(f"{P}/tool/import", json={"toml": toml}, headers=HDR)
    assert r.status_code == 200 and r.json()["validation"]["ok"], r.text
    assert r.json()["doc"]["settings"]["software"] == {"kind": "blank"}
    assert "adapter.module" in r.json()["dropped_local"]


@pytest.mark.parametrize("change,path", [
    ({"software": {"kind": "ruby"}}, "software.kind"),
    ({"software": {"kind": "python", "colour": "red"}}, "software"),
    ({"software": {"kind": "python", "git_hooks": True}}, "software.git_hooks"),
    ({"software": {"kind": "python", "output_max_kb": 1}}, "software.output_max_kb"),
    ({"software": {"kind": "python", "setup_command": ["{home}"]}}, "software.setup_command"),
    ({"software": {"kind": "python", "setup_files": ["../x"]}}, "software.setup_files"),
    ({"software": {"kind": "python", "locked_files": ["C:/x"]}}, "software.locked_files"),
    ({"software": {"kind": "python", "acceptance_dir": "/etc"}}, "software.acceptance_dir"),
    ({"software": {"kind": "python", "acceptance_dir": "."}}, "software.acceptance_dir"),
    ({"software": {"kind": "python", "acceptance_dir": "tests//acceptance"}}, "software.acceptance_dir"),
    ({"software": {"kind": "python", "acceptance_dir": "tests/./acceptance"}}, "software.acceptance_dir"),
    ({"software": {"kind": "python", "locked_files": ["./x"]}}, "software.locked_files"),
    ({"software": {"kind": "python", "check_env": ["FOUNDRY_URL"]}}, "software.check_env"),
    ({"software": {"kind": "python", "check_env": ["MY_API_KEY"]}}, "software.check_env"),
    ({"roblox": {}}, "software"),
    ({"verify": {"checks": [{"name": "t", "command": "npm test"}]}}, "verify.checks"),
    ({"verify": {"checks": [{"name": "t", "command": ["x", "{task.__class__}"]}]}}, "verify.checks"),
    ({"verify": {"checks": [{"name": "t", "command": ["x", "{"]}]}}, "verify.checks"),
])
def test_what_cannot_be_used_is_named(client, change, path):
    r = put(client, "tool", {**TOOL, **change})
    assert r.status_code == 200 and path in errors(r), r.text
    assert deploy(client, "tool").status_code == 422


def test_a_game_s_checks_keep_their_old_rules():
    # a command as one text, and a brace the coordinator does not know, were taken before
    doc = D.empty("g")
    doc["settings"] = {**GAME, "verify": {"checks": [{"name": "t", "command": "run {x}"}]}}
    assert D.validate(doc, "g")["ok"]


# ------------------------------------------------------------------ the page

def _fn(name: str) -> str:
    s = PAGE.read_text(encoding="utf-8")
    i = s.index(f"function {name}(")
    return s[i:s.index("\nfunction ", i + 5)] if name == "schemaFields" else s[i:s.index("\n", i)]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_a_game_s_page_draws_what_it_drew_before(tmp_path):
    js = ("const esc = x => String(x);\nlet D = null; const doc = () => D;\n"
          f"const S = {{schema: {json.dumps(S.schema_json())}}};\n"
          + "\n".join(_fn(n) for n in ("schemaFields", "software", "ofThisKind", "kindPill")) + "\n"
          "const out = {};\n"
          f"for (const [k, d] of Object.entries({json.dumps({'none': None, 'game': {'settings': GAME}, 'tool': {'settings': TOOL}})}))\n"
          "  { D = d; out[k] = [schemaFields().filter(ofThisKind).map(f => f.key), kindPill()]; }\n"
          "console.log(JSON.stringify(out));\n")
    f = tmp_path / "t.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:2000]
    out = json.loads(r.stdout)
    mine = {f"software.{k}" for k in S.SOFTWARE_DEFAULTS}
    assert out["game"] == out["none"] and out["game"][1] == ""
    assert not [k for k in out["game"][0] if k.startswith("software")]
    assert set(out["tool"][0]) - set(out["game"][0]) == mine            # each one has a control
    assert "python" in out["tool"][1]


def test_the_page_uses_the_filter():
    s = PAGE.read_text(encoding="utf-8")
    assert "schemaFields().filter(ofThisKind)" in s and "${pj}${kindPill()} ${live}" in s
    assert re.search(r"locked", s)
    assert S.FIELDS_BY_KEY["software.kind"].locked
    assert all(S.FIELDS_BY_KEY[f"software.{k}"].admin_only for k in S.SOFTWARE_DEFAULTS)


def test_finding_a_setting_shows_a_game_what_it_showed_before(app, client):
    st = app.state.services.automation
    assert st.software_projects() == []
    put(client, "g1", GAME)
    assert st.software_projects() == []
    put(client, "tool", TOOL)
    assert st.software_projects() == ["tool"]
