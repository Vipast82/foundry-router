"""v0.181.314: components follow the project (Roblox game factory plan 9.2 item 3). Rojo and its
Studio plugin are ticked by default only when the project's Studio sync is Rojo, Blender only
when its asset pipeline is on; a project the enrolment answer says nothing about (an older
router, AU today) gets them all, as before."""

import json

from foundry_client.provision import cli as CLI
from foundry_client.provision.engine import default_selection, parse_selection, project_from
from foundry_client.provision.manifest import WHENS, load_manifest


def _m():
    return load_manifest()


def test_the_manifest_names_what_follows_the_project():
    m = _m()
    assert m.validate() == []
    assert m.get("rojo").when == "rojo" and m.get("rojo-plugin").when == "rojo"
    assert m.get("blender").when == "assets"
    assert {c.when for c in m.components.values()} <= set(WHENS)


def test_unknown_projects_get_everything_as_before():
    m = _m()
    for os_name in ("windows", "linux"):
        before = default_selection(m, os_name, ["kilo"])
        assert default_selection(m, os_name, ["kilo"], {}) == before
        assert default_selection(m, os_name, ["kilo"], {"studio_sync": "rojo",
                                                        "asset_pipeline": True}) == before
        assert "blender" in before and ("rojo" in before) == (m.get("rojo").recipe(os_name) is not None)


def test_a_project_without_rojo_or_assets_leaves_them_unticked():
    m = _m()
    sel = default_selection(m, "windows", ["opencode"], {"studio_sync": "mcp_push",
                                                         "asset_pipeline": False})
    assert "rojo" not in sel and "rojo-plugin" not in sel and "blender" not in sel
    assert "opencode" in sel and "kilo" not in sel and "selene" in sel and "stylua" in sel
    # asked for by name, they still come
    sel = parse_selection(m, "windows", "default,+rojo", ["kilo"], {"studio_sync": "manual"})
    assert "rojo" in sel and "rojo-plugin" not in sel
    assert "rojo" in parse_selection(m, "windows", "all", ["kilo"], {"studio_sync": "manual"})


def test_the_enrolment_answer_feeds_the_selection(tmp_path):
    assert project_from({"studio_sync": "mcp_push", "asset_pipeline": False}) == {
        "studio_sync": "mcp_push", "asset_pipeline": False}
    assert project_from({"studio_sync": "", "asset_pipeline": "yes"}) == {}
    assert project_from(None) == {}
    enr = tmp_path / "e.json"
    enr.write_text(json.dumps({"client_kind": "kilo", "studio_sync": "manual",
                               "asset_pipeline": True}), encoding="utf-8")
    assert CLI.project_facts_from(str(enr)) == {"studio_sync": "manual", "asset_pipeline": True}
    assert CLI.project_facts_from("") == {} and CLI.project_facts_from(str(tmp_path / "x")) == {}
