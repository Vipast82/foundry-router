"""v0.181.330: models live in the place (Roblox game factory plan 11 R3).

A game without Rojo keeps its models in Studio. tests/place_instances.json names the instances
its tests need from the place; with studio_sync mcp_push or manual, a Studio step checks them
through the MCP before testing (host.place_instances). rojo games, and games without the file,
are unchanged.
"""
from __future__ import annotations

import json
import re

import pytest

from tests.coordinator.test_studio_edits_v327 import HashStudio
from tests.coordinator.test_studio_sync_v299 import LONG, G, game, git, write  # noqa: F401


class PlaceStudio(HashStudio):
    """The fake Studio with models in the place: `models` holds the name paths of non-script
    instances; the instances snippet reports the ones missing."""

    def __init__(self, models=()):
        super().__init__()
        self.models = {tuple(m) for m in models}

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        kind = code.split("\n", 1)[0].replace("-- foundry-sync:", "")
        if kind == "instances":
            items = json.loads(re.search(r"HS:JSONDecode\(" + LONG + r"\)", code, re.S).group(2))
            self.calls.append(("instances", items))
            miss = [i for i, n in enumerate(items, 1)
                    if tuple(n) not in self.models and self._find(n) is None]
            return {"text": json.dumps({"missing": miss}), "is_error": False}
        return super().execute_luau(code, datamodel, timeout)


def _list(repo, rows):
    write(repo, "tests/place_instances.json", json.dumps({"instances": rows}))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "place instances")


def _gate(repo, fake, sync):
    return G.Gate(str(repo), "R3", "sprint", official=fake, community=object(),
                  create_dir=False, sync=sync)


def _row(g):
    return [c for c in g.checks if c["id"] == "host.place_instances"]


def test_the_list_reads_name_lists_and_dotted_paths(game):
    assert G.place_instances(str(game)) is None                  # no file: nothing to check
    _list(game, [["Workspace", "Map", "Arena"], "ServerStorage.Enemies"])
    assert G.place_instances(str(game)) == [["Workspace", "Map", "Arena"],
                                            ["ServerStorage", "Enemies"]]


@pytest.mark.parametrize("text, why", [
    ("not json", "is not JSON"),
    ('{"instances": "Workspace.Map"}', 'needs an "instances" list'),
    ('{"instances": [["Workspace", ""]]}', "is not an instance path"),
    ('{"instances": [5]}', "is not an instance path"),
    ('[]', 'needs an "instances" list'),
    (json.dumps({"instances": ["Workspace.M%d" % i for i in range(501)]}), "at most 500"),
])
def test_a_list_that_cannot_be_read_stops_the_gate_as_tooling(game, text, why):
    write(game, "tests/place_instances.json", text)
    git(game, "add", "-A")
    git(game, "commit", "-qm", "bad list")
    with pytest.raises(G.GateTooling, match=re.escape(why)):
        G.place_instances(str(game))


def test_mcp_push_checks_the_place_after_the_push(game):
    _list(game, [["Workspace", "Map"], "ServerStorage.Enemies"])
    fake = PlaceStudio(models=[("Workspace", "Map"), ("ServerStorage", "Enemies")])
    g = _gate(game, fake, "mcp_push")
    try:
        G.push_studio(g, "mcp_push")
        [c] = _row(g)
        assert c["result"] == "PASS" and c["required"] and "all 2 instance(s)" in c["detail"]
        kinds = [c[0] for c in fake.calls if isinstance(c, tuple)]
        assert kinds[-1] == "instances"                          # after the push
    finally:
        g.close()


def test_a_missing_model_stops_the_gate_for_the_owner_not_a_rework(game, monkeypatch):
    _list(game, [["Workspace", "Map"], "ServerStorage.Enemies", ["Workspace", "A.B"]])
    fake = PlaceStudio(models=[("Workspace", "Map")])
    g = _gate(game, fake, "mcp_push")
    try:
        with pytest.raises(G.GateTooling) as e:
            G.push_studio(g, "mcp_push")
        [c] = _row(g)
        assert c["result"] == "FAIL" and not c["required"]          # a place problem, recorded
        assert "2 of 3" in c["detail"] and "ServerStorage.Enemies" in c["detail"]
        assert '["Workspace", "A.B"]' in c["detail"]                # a dotted name stays a name
        assert "add them in Studio" in str(e.value) and "nothing was tested" in str(e.value)
        # a slot names its own Studio
        monkeypatch.setenv("FOUNDRY_STUDIO_ID", "slot-1")
        with pytest.raises(G.GateTooling, match="slot-1's Studio"):
            G.check_place_instances(g)
    finally:
        g.close()


def test_manual_checks_the_place_and_pushes_nothing(game):
    _list(game, ["Workspace.Map"])
    fake = PlaceStudio()
    g = _gate(game, fake, "manual")
    try:
        with pytest.raises(G.GateTooling):
            G.push_studio(g, "manual")
        assert [c[0] for c in fake.calls if isinstance(c, tuple)] == ["instances"]
        assert _row(g)[0]["result"] == "FAIL"
    finally:
        g.close()
    fake = PlaceStudio(models=[("Workspace", "Map")])
    g = _gate(game, fake, "manual")
    try:
        assert G.push_studio(g, "manual") is None and _row(g)[0]["result"] == "PASS"
    finally:
        g.close()


def test_rojo_games_and_games_without_a_list_are_unchanged(game):
    _list(game, ["Workspace.Map"])
    fake = PlaceStudio()
    g = _gate(game, fake, "rojo")
    try:
        assert G.push_studio(g, "rojo") is None and fake.calls == [] and _row(g) == []
    finally:
        g.close()
    git(game, "rm", "-q", "tests/place_instances.json")
    git(game, "commit", "-qm", "no list")
    fake = PlaceStudio()
    g = _gate(game, fake, "manual")
    try:
        assert G.push_studio(g, "manual") is None and fake.calls == [] and _row(g) == []
    finally:
        g.close()


def test_the_list_is_read_at_the_commit_under_test(game):
    _list(game, ["Workspace.Map"])
    old = git(game, "rev-parse", "HEAD")
    _list(game, ["Workspace.Map", "Workspace.Arena"])
    assert len(G.place_instances(str(game), old)) == 1
    fake = PlaceStudio(models=[("Workspace", "Map")])
    g = _gate(game, fake, "manual")
    g.head = old                                                    # the gate's commit
    try:
        assert G.check_place_instances(g) == []
    finally:
        g.close()


def test_a_git_failure_is_never_read_as_no_list(game, monkeypatch):
    _list(game, ["Workspace.Map"])
    monkeypatch.setattr(G, "show_at", lambda *a: None)
    with pytest.raises(G.GateTooling, match="could not be read"):
        G.place_instances(str(game))
    with pytest.raises(G.GateTooling):
        G.place_instances(str(game), "no-such-rev")


def test_the_calls_run_of_a_manual_game_checks_the_place():
    from pathlib import Path
    src = Path(G.__file__).read_text(encoding="utf-8")
    i = src.index('elif g.sync == "manual":\n            g.emit("NOTE studio_sync = manual')
    assert "check_place_instances(g)" in src[i:i + 400]
    assert "game:FindService(names[1])" in G.SYNC_INSTANCES


def test_a_model_file_under_test_says_where_models_live(game):
    with pytest.raises(G.GateTooling) as e:
        g = _gate(game, PlaceStudio(), "mcp_push")
        try:
            G.sync_head(g, under_test=["assets/Tree.rbxm"])
        finally:
            g.close()
    assert "Models live in the place" in str(e.value) and G.PLACE_INSTANCES_FILE in str(e.value)
