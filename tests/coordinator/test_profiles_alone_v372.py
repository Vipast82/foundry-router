"""v0.181.372 (12/C2): one bad project file no longer stops every project at the next start."""
from types import SimpleNamespace

import pytest

from foundry_coordinator import cli, config_pull
from foundry_coordinator.profile import ProfileError
from tests.coordinator.helpers import make_repo, write_profile

T1 = {"id": "T1", "title": "t", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]}


def _three(tmp_path):
    a, _ = make_repo(tmp_path, "ga", [T1])
    b, _ = make_repo(tmp_path, "gb", [T1])
    c, _ = make_repo(tmp_path, "gc", [T1])
    write_profile(tmp_path, "ga", a)
    write_profile(tmp_path, "gb", b)
    bad = write_profile(tmp_path, "gc", c)
    return tmp_path / "profiles", bad, a


def test_a_broken_project_file_is_left_out_and_the_others_start(tmp_path):
    root, bad, _ = _three(tmp_path)
    bad.write_text(bad.read_text().replace("reviewer = ", "wizard = "))
    refused, said = [], []
    got = cli.load_profiles([str(root)], str(tmp_path / "state"), log=said.append, refused=refused)
    assert [p.id for p in got] == ["ga", "gb"]
    assert len(refused) == 1 and "unknown roles" in refused[0]
    assert any(m.startswith("project not started:") for m in said)
    bad.write_text("this is = = not toml")
    refused = []
    assert [p.id for p in cli.load_profiles([str(root)], str(tmp_path / "s2"), refused=refused)] \
        == ["ga", "gb"] and len(refused) == 1


def test_a_stored_overlay_that_no_longer_loads_falls_back_to_the_local_file(tmp_path, monkeypatch):
    root, _, _ = _three(tmp_path)
    real = config_pull.startup_overlay

    def overlay(sd, raw):
        if raw.get("id") == "gb":                  # a setting a newer release refuses
            return {**raw, "roles": {**raw.get("roles", {}), "wizard": "x"}}, {"rev": 7}
        return real(sd, raw)
    monkeypatch.setattr(config_pull, "startup_overlay", overlay)
    said, back = [], []
    got = cli.load_profiles([str(root)], str(tmp_path / "state"), log=said.append, fell_back=back)
    assert [p.id for p in got] == ["ga", "gb", "gc"]
    assert len(back) == 1 and back[0][0] == "gb" and "revision 7" in back[0][1]
    assert any("gb: the stored router settings (revision 7) no longer load" in m and
               "local project file" in m for m in said)


def test_a_workspace_clash_or_a_repeated_id_refuses_only_the_later_project(tmp_path):
    root, bad, a = _three(tmp_path)
    bad.write_text(bad.read_text().replace(str(tmp_path / "gc").replace("\\", "/"),
                                           str(a).replace("\\", "/")))
    refused = []
    got = cli.load_profiles([str(root)], str(tmp_path / "state"), refused=refused)
    assert [p.id for p in got] == ["ga", "gb"] and "share a workspace" in refused[0]
    dup = write_profile(tmp_path, "gd", tmp_path / "gc")
    dup.write_text(dup.read_text().replace('id = "gd"', 'id = "ga"'))
    bad.write_text(bad.read_text().replace(str(a).replace("\\", "/"), "x-unused"))
    refused = []
    got = cli.load_profiles([str(root)], str(tmp_path / "s2"), refused=refused)
    assert "ga" in [p.id for p in got] and any("two profiles use the id 'ga'" in m for m in refused)


def test_text_where_a_table_belongs_leaves_out_only_that_project(tmp_path):
    root, bad, _ = _three(tmp_path)
    head = bad.read_text().split("[workspace]")[0]
    bad.write_text('workspace = "D:/game"\n' + head)
    refused = []
    got = cli.load_profiles([str(root)], str(tmp_path / "state"), refused=refused)
    assert [p.id for p in got] == ["ga", "gb"] and len(refused) == 1


def test_a_project_whose_adapter_does_not_load_is_left_out_and_an_alert_says_so(tmp_path, monkeypatch):
    from foundry_coordinator.telemetry import digest_event
    root, _, _ = _three(tmp_path)
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(cli, "_state_dir", lambda a: str(sd))
    monkeypatch.setattr(cli, "_profile_paths", lambda a: [str(root)])
    real = cli.build_project

    def build(p, sd_, client=None, foundry=None):
        if p.id == "gb":
            raise ModuleNotFoundError("No module named 'my_adaptr'")
        return real(p, sd_, client=client or object(), foundry=foundry)
    monkeypatch.setattr(cli, "build_project", build)
    a = SimpleNamespace(max_writers=None, playbook="")
    c = cli.build(a)
    try:
        assert sorted(c.projects) == ["ga", "gc"]
        notices = lambda: [e for e in c.store.events("ga", 50)               # noqa: E731
                           if e["kind"] == "operator_notice"]
        assert not notices()                       # every command loads the projects: only `run` tells
        cli._tell_start(c)
        cli._tell_start(c)
        rows = notices()
        # ga's users may not be gb's: they read that something is wrong, not what
        said = str(rows[0]["detail"])
        assert len(rows) == 1 and "gb" not in said and "my_adaptr" not in said and "log" in said
        assert any("my_adaptr" in str(e["detail"]) for e in c.store.events("", 50))
        c.start_notes = (c.start_notes[0], [], [])
        cli._tell_start(c)                         # started well: the next failure is told again
        c.start_notes = (c.start_notes[0], ["gb: again"], [])
        cli._tell_start(c)
        assert len(notices()) == 2
        assert digest_event("operator_notice", rows[0]["detail"])           # it leaves this machine
    finally:
        c.store.close() if hasattr(c.store, "close") else None


def test_the_coordinator_starts_with_the_good_projects_and_records_why(tmp_path, monkeypatch):
    root, bad, _ = _three(tmp_path)
    bad.write_text(bad.read_text().replace("reviewer = ", "wizard = "))
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(cli, "_state_dir", lambda a: str(sd))
    monkeypatch.setattr(cli, "_profile_paths", lambda a: [str(root)])
    monkeypatch.setattr(cli, "build_project",
                        lambda p, sd, client=None, foundry=None: SimpleNamespace(id=p.id))
    told = []
    monkeypatch.setattr(cli, "Coordinator",
                        lambda store, projects, sd, **kw: SimpleNamespace(
                            store=store, projects=projects, _owner_notice=lambda *x: told.append(x)))
    c = cli.build(SimpleNamespace(max_writers=None, playbook=""))
    assert [p.id for p in c.projects] == ["ga", "gb"] and not told
    cli._tell_start(c)
    assert len(told) == 1 and "unknown roles" not in told[0][3] + told[0][5]
    rows = c.store.q("SELECT detail FROM events WHERE kind='warning'")
    assert any("project_not_started" in r["detail"] and "unknown roles" in r["detail"] for r in rows)
    # nothing loads at all: the start still stops, with every reason
    for p in root.iterdir():
        f = p / "project.toml"
        f.write_text(f.read_text().replace("reviewer = ", "wizard = "))
    with pytest.raises(ProfileError, match="no project could start"):
        cli.build(SimpleNamespace(max_writers=None, playbook=""))


@pytest.mark.parametrize("text", ["{half a file", '{"doc": 3}', '{"rev": 4, "doc": {"format": "?"}}'])
def test_stored_router_settings_that_cannot_be_used_are_said(tmp_path, text):
    """They were dropped without a word and the project ran on its local file."""
    root, _, _ = _three(tmp_path)
    cfg = tmp_path / "state" / "config"
    cfg.mkdir(parents=True)
    (cfg / "gb.json").write_text(text, encoding="utf-8")
    said, back = [], []
    got = cli.load_profiles([str(root)], str(tmp_path / "state"), log=said.append, fell_back=back)
    assert [p.id for p in got] == ["ga", "gb", "gc"]
    assert [b[0] for b in back] == ["gb"] and "stored router settings" in back[0][1]
    assert any(m.startswith("gb: ") and "local project file" in m for m in said)
