"""v0.181.354 fix round 1 (D62, B-06): the relay's reopen reads the place from client.toml ON
DISK at each request.

account-setup.ps1 -PlaceOnly runs at every reseed, as the Studio account, and only rewrites
client.toml (`python -P -m foundry_client workstation settings --settings <file> --report-change
--force-all`); the running client never reloads it (it reloads only on an API save). The reopen
used to compare the request with the client's settings in memory, so after a same-owner place
change every reopen was refused until the client restarted, and the job would have opened the
old place. Now the relay's check and the job (StudioReopen._reopen) both read the place, universe
and never-open list from the file through the client's own loader, and use the in-memory
settings only when the file cannot be read (the client's log says so, once per reason).

Through the entry points: a real Manager built from a real client.toml (FOUNDRY_CLIENT_CONFIG in
tmp_path), the client's own relay start (_start) and the connector (R.reopen), the file changed by
the real `foundry_client workstation settings --force-all` CLI. Studio is a stand-in (no Studio
is closed or started on this PC)."""
import copy
import json
import sys

import pytest

from foundry_client import config, secrets
from foundry_client import mcp_relay as R
from foundry_client import studio as ST
from foundry_client.manager import Manager
from tests.client.test_studio_slot_w2b_v345 import FakeStudio


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)
    monkeypatch.setattr(R, "lock_file", lambda p, *a: "")          # no ACL change on this PC
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    for n in c["components"]:
        c["components"][n]["enabled"] = False
    c["studio"].update(auto_reopen=True, place_id=5, universe_id=6, title_match="[SLOT-",
                       never_place_ids=[9], idle_minutes=0, max_per_hour=20)
    config.save(c)
    return c


def _manager(tmp_path, be):
    """The client as it starts: settings loaded from client.toml once, then kept in memory."""
    m = Manager(config.load())
    r = m.studio
    now = [1_000_000.0]                     # the job's own clock: its waits pass at once

    def nap(s):
        now[0] += s
    r.backend_factory, r.sleep, r.clock = (lambda: be), nap, (lambda: now[0])
    r.plugin_settings_dir = str(tmp_path / "plugins")
    r.autorecovery_dirs = [str(tmp_path / "autosaves")]
    f = tmp_path / "relay" / "mcp-relay.json"
    notes = []
    assert R._start(m, {"studio": {"mcp_relay_file": str(f)}}, notes.append), notes
    return m, f


def _env(tmp_path, place=None, universe=None):
    parts = "roblox-studio:1+launchmode:edit+task:EditPlace"
    if place is not None:
        parts += f"+placeId:{place}"
    if universe is not None:
        parts += f"+universeId:{universe}"
    p = tmp_path / "slot.env"
    p.write_text(f"STUDIO_OPEN='{parts}'\nROJO_NEVER_PLACE_IDS=''\n", encoding="utf-8")
    return str(p)


def _account_setup_place_only(tmp_path, place, universe, never=(9,)):
    """What account-setup.ps1 -PlaceOnly runs as the Studio account: the real CLI."""
    from foundry_client.__main__ import main
    want = tmp_path / "studio-client-settings.json"
    want.write_text(json.dumps({"studio": {"place_id": place, "universe_id": universe,
                                           "never_place_ids": list(never)}}), encoding="utf-8")
    return main(["workstation", "settings", "--settings", str(want), "--report-change",
                 "--force-all"])


def _launches(be):
    return [c[1] for c in be.calls if c[0] == "launch"]


def _uri(place, universe):
    st = dict(ST.DEFAULTS)
    st.update(place_id=place, universe_id=universe)
    return ST.launch_uri(st)


def test_a_place_changed_on_disk_is_followed_by_the_running_client(cfg, tmp_path):
    be = FakeStudio()
    m, f = _manager(tmp_path, be)
    out = []
    try:
        assert R.reopen(str(f), _env(tmp_path, 5, 6), out=out.append, err=out.append) == 0, out
        assert _launches(be) == [_uri(5, 6)]
        # the reseed's account-setup -PlaceOnly: client.toml changes, the client is not told
        assert _account_setup_place_only(tmp_path, 7, 8) == 10
        assert m.cfg["studio"]["place_id"] == 5                  # memory not reloaded
        # the old place is refused before any reopen (and counted); the new one is accepted
        assert R.reopen(str(f), _env(tmp_path, 5, 6), out=out.append, err=out.append) == 2
        assert "(7)" in out[-1] and _launches(be) == [_uri(5, 6)], out
        assert R.reopen(str(f), _env(tmp_path, 7, 8), out=out.append, err=out.append) == 0, out
        # and the job opens the new place, read from the file too (not the one in memory)
        assert _launches(be) == [_uri(5, 6), _uri(7, 8)]
        # a request naming no place takes the file's place as well
        assert R.reopen(str(f), str(tmp_path / "none.env"), out=out.append,
                        err=out.append) == 0, out
        assert _launches(be)[-1] == _uri(7, 8)
        assert m.mcp_relay.status()["tools_refused"] == 1
    finally:
        m.mcp_relay.stop()
    assert not [e for e in m.events if "could not be read" in e["text"]]


def test_the_never_list_on_disk_applies(cfg, tmp_path):
    """The never-open list comes from the file too (the job adds a request's to it, and Rojo's
    saved connections for those places are dropped before Studio opens)."""
    be = FakeStudio()
    m, f = _manager(tmp_path, be)
    out = []
    try:
        assert _account_setup_place_only(tmp_path, 7, 8, never=(9, 77)) == 10
        assert m.cfg["studio"]["never_place_ids"] == [9]
        assert m.studio.reopen_settings()["never_place_ids"] == [9, 77]
        assert R.reopen(str(f), _env(tmp_path, 7, 8), out=out.append, err=out.append) == 0, out
        assert _launches(be) == [_uri(7, 8)]
    finally:
        m.mcp_relay.stop()


@pytest.mark.parametrize("damage", ["garbage", "missing"])
def test_a_file_that_cannot_be_read_falls_back_to_memory_and_says_so_once(cfg, tmp_path, damage):
    be = FakeStudio()
    m, f = _manager(tmp_path, be)
    p = tmp_path / "client.toml"
    out = []
    try:
        assert _account_setup_place_only(tmp_path, 7, 8) == 10
        if damage == "garbage":
            p.write_text("[studio\nplace_id = = 7\n", encoding="utf-8")
        else:
            p.unlink()
        # the in-memory settings (place 5) are used; the file's last place (7) is not known
        assert R.reopen(str(f), _env(tmp_path, 7, 8), out=out.append, err=out.append) == 2
        assert "(5)" in out[-1], out
        assert R.reopen(str(f), _env(tmp_path, 5, 6), out=out.append, err=out.append) == 0, out
        assert _launches(be) == [_uri(5, 6)]
    finally:
        m.mcp_relay.stop()
    said = [e for e in m.events if "could not be read" in e["text"]]
    assert len(said) == 1 and said[0]["component"] == "client", m.events   # once per reason
    assert "client.toml" in said[0]["text"] and "settings the client started with" in said[0]["text"]
    # the file readable again: followed again, and a later failure is said again
    good = copy.deepcopy(cfg)
    good["studio"].update(place_id=7, universe_id=8)
    config.save(good)
    assert m.studio.reopen_settings()["place_id"] == 7
    p.write_text("not toml [", encoding="utf-8")
    assert m.studio.reopen_settings()["place_id"] == 5
    assert len([e for e in m.events if "could not be read" in e["text"]]) == 2


def test_the_manager_reads_its_own_settings_file(cfg, tmp_path, monkeypatch):
    """The reader follows the path the client loads from (FOUNDRY_CLIENT_CONFIG here, or the
    Manager's cfg_path when given), through config.peek (the file is never written by it)."""
    m = Manager(config.load())
    assert m._studio_on_disk()["place_id"] == 5
    other = tmp_path / "other.toml"
    c = config.load()
    c["studio"]["place_id"] = 42
    config.save(c, other)
    m2 = Manager(config.load(), cfg_path=other)
    assert m2._studio_on_disk()["place_id"] == 42
    before = (tmp_path / "client.toml").read_bytes()
    m.studio.reopen_settings()
    assert (tmp_path / "client.toml").read_bytes() == before
    assert sys.modules["foundry_client.studio"].PLACE_KEYS == ("place_id", "universe_id",
                                                               "never_place_ids")
