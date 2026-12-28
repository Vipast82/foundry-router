"""v0.181.372 (12/C1): the control center sees the sessions that run on a track.

The agent server keeps status, events and questions per folder, and a track's sessions run in
the track's own checkout. The bridge asked about the main checkout only: a busy track session
showed as idle, its transcript froze at the first look, and its questions did not appear.
Through the real engine, bridge and control center, against the fake agent server, which now
answers per folder as Kilo does."""

import json

from tests.coordinator.test_control_bridge import env  # noqa: F401  (fixture)


def _track_session(env, folder, data):                        # noqa: F811
    fake, store = env["fake"], env["store"]
    sid = fake.new_session(title="game T1 track", directory=str(folder))
    fake.add_message(sid, "user", [{"type": "text", "text": "start the track work"}])
    fake.set_status(sid, "busy")
    store.add_session(sid, "game", "T1", "r-track", "implementer", "implement", 1, "kilo",
                      "Foundry-Kilo-Local", data)
    return sid


def _count(cc, sid):
    return len(cc.session(sid, [])["messages"])


def test_a_busy_track_session_is_busy_and_its_new_messages_arrive(env, tmp_path):  # noqa: F811
    fake, cc, bridge = env["fake"], env["cc"], env["bridge"]
    folder = tmp_path / "tracks" / "ui"
    folder.mkdir(parents=True)
    sid = _track_session(env, folder, {"directory": str(folder)})
    # the fake answers per folder: the main checkout does not list it
    main = env["c"].projects["game"].profile.workspace
    assert sid not in env["c"].projects["game"].client._req(
        "GET", "/session/status", query={"directory": main})
    bridge.step()
    s = cc.session(sid, [])
    assert s["status"] == "busy" and s["status_source"] == "kilo /session/status"
    assert _count(cc, sid) == 1
    fake.add_message(sid, "assistant", [{"type": "text", "text": "second step"}], completed=False)
    bridge.step()
    assert _count(cc, sid) == 2
    # it settles: read once more, idle
    fake.finish(sid, "done")
    bridge.step()
    assert cc.session(sid, [])["status"] == "idle" and _count(cc, sid) == 3


def test_a_track_sessions_question_reaches_the_control_center(env, tmp_path):  # noqa: F811
    fake, cc, bridge, app = env["fake"], env["cc"], env["bridge"], env["app"]
    folder = tmp_path / "tracks" / "ui"
    folder.mkdir(parents=True)
    sid = _track_session(env, folder, {"directory": str(folder)})
    bridge.step()
    rid = fake.ask_permission(sid, "edit", ["src/ui/x.lua"])
    bridge.step()
    rows = app.state.services.db.query("SELECT request_id, session_id FROM cc_pending "
                                       "WHERE request_id=?", (rid,))
    assert rows and rows[0]["session_id"] == sid


def test_a_session_recorded_before_this_release_finds_its_tracks_folder(env, tmp_path):  # noqa: F811
    """Older rows have the track's name only: the tracks table gives the folder."""
    cc, bridge, store = env["cc"], env["bridge"], env["store"]
    folder = tmp_path / "tracks" / "assets"
    folder.mkdir(parents=True)
    store.x("INSERT INTO tracks (project_id, name, kind, worktree, branch, state, data) "
            "VALUES ('game', 'assets', 'track', ?, 'track/assets', 'active', ?)",
            (str(folder), json.dumps({})))
    sid = _track_session(env, folder, {"prompt_track": "assets"})
    bridge.step()
    assert cc.session(sid, [])["status"] == "busy"


def test_a_main_line_session_is_asked_where_it_always_was(env):  # noqa: F811
    """A session with no folder of its own (older rows, the main line) uses the checkout."""
    fake, cc, bridge, sid = env["fake"], env["cc"], env["bridge"], env["sid"]
    assert env["store"].session(sid)["data"].get("directory") == \
        env["c"].projects["game"].profile.workspace
    fake.set_status(sid, "busy")
    bridge.step()
    assert cc.session(sid, [])["status"] == "busy"
