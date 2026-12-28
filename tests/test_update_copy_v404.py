"""v0.181.404, update_copy.py: the databases and settings around an update of the router, and the
usage stops and limits that must come through it."""
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from foundry_router import __version__, update_copy as uc, usage_stop as us

LINKS = hasattr(os, "symlink") and os.name != "nt"


def db(p: Path, sql: str = "", rows: int = 0) -> None:
    con = sqlite3.connect(p)
    con.executescript("PRAGMA journal_mode=WAL; CREATE TABLE IF NOT EXISTS a (id INTEGER PRIMARY KEY, t TEXT);"
                      "CREATE TABLE IF NOT EXISTS named (name TEXT PRIMARY KEY, v TEXT);"
                      "CREATE TABLE IF NOT EXISTS bare (v TEXT);" + sql)
    con.executemany("INSERT INTO a (t) VALUES (?)", [("x" * 500,)] * rows)
    con.commit()
    con.close()


def q(p, sql):
    con = sqlite3.connect(p)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


@pytest.fixture
def w(tmp_path):
    for x in ("data", "config", "keep", "data/training"):
        (tmp_path / x).mkdir()
    db(tmp_path / "data" / "foundry.sqlite", rows=4000)
    con = sqlite3.connect(tmp_path / "data" / "foundry.sqlite")
    con.executemany("INSERT INTO named VALUES (?,?)", [(f"n{i}", "v") for i in range(50)])
    con.executemany("INSERT INTO bare VALUES (?)", [(str(i),) for i in range(50)])
    con.execute("DELETE FROM named WHERE rowid % 3 = 0")
    con.execute("DELETE FROM bare WHERE rowid % 3 = 0")
    con.execute("DELETE FROM a WHERE id > 40")
    con.commit()
    con.close()
    db(tmp_path / "data" / "secrets.sqlite")
    (tmp_path / "data" / "training" / "capture.sqlite").write_bytes(b"not in the copy")
    (tmp_path / "config" / "config.yaml").write_text("config_version: 1\n", encoding="utf-8")
    (tmp_path / "config" / "sub").mkdir()
    (tmp_path / "config" / "sub" / "keys.env").write_text("A=1\n", encoding="utf-8")
    return tmp_path


def dirs(w):
    return w / "data", w / "config", w / "keep"


def run(w, *args):
    d, c, k = map(str, dirs(w))
    return uc.main(list(args), d, c, k)


def test_the_copy_leaves_out_empty_pages_and_keeps_every_rows_number(w, capsys):
    d, c, k = dirs(w)
    main = d / "foundry.sqlite"
    numbers = [q(main, f"SELECT rowid, * FROM {t}") for t in ("a", "named", "bare")]
    plan = uc.plan(d, c)
    assert plan["need"] < main.stat().st_size / 5 and plan["left_out"] == ["training"]
    assert run(w, "save", "9.9.9") == 0
    out = json.loads(capsys.readouterr().out)
    f = {x["name"]: x for x in out["files"]}
    assert out["ok"] and set(f) == {"foundry.sqlite", "secrets.sqlite"} and out["left_out"] == ["training"]
    assert f["foundry.sqlite"]["how"] == "compact" and f["foundry.sqlite"]["bytes"] < f["foundry.sqlite"]["was"] / 5
    assert [q(k / "data" / "foundry.sqlite", f"SELECT rowid, * FROM {t}") for t in ("a", "named", "bare")] == numbers
    # the new version changed everything, and did not start
    main.unlink()
    db(main, "CREATE TABLE new_one (x); DROP TABLE named;")
    (c / "config.yaml").write_text("config_version: 99\n", encoding="utf-8")
    assert run(w, "restore") == 0
    assert [q(main, f"SELECT rowid, * FROM {t}") for t in ("a", "named", "bare")] == numbers
    assert (c / "config.yaml").read_text(encoding="utf-8") == "config_version: 1\n"
    assert (d / "training" / "capture.sqlite").read_bytes() == b"not in the copy"


def test_a_copy_that_would_renumber_rows_is_made_whole(w, monkeypatch):
    d, c, k = dirs(w)
    real, seen = uc._numbers, []

    def other(con):
        seen.append(1)
        return {**real(con), "n": len(seen)}         # the copy's numbers are never the same
    monkeypatch.setattr(uc, "_numbers", other)
    out = uc.save(d, c, k)
    f = next(x for x in out["files"] if x["name"] == "foundry.sqlite")
    assert f["how"] == "whole" and f["bytes"] >= f["was"] * 0.9
    assert q(k / "data" / "foundry.sqlite", "SELECT rowid, * FROM named") == q(d / "foundry.sqlite", "SELECT rowid, * FROM named")


def test_a_full_text_table_goes_along_and_finds_the_same_rows(w):
    d, c, k = dirs(w)
    main = d / "foundry.sqlite"
    db(main, "CREATE VIRTUAL TABLE ft USING fts5(k UNINDEXED, body);"
             "INSERT INTO ft (k, body) VALUES ('1','red fox'), ('2','blue fox'), ('3','red hen'), ('4','grey hen');"
             "DELETE FROM ft WHERE k = '2';")
    find = "SELECT rowid, k FROM ft WHERE ft MATCH 'red OR grey' ORDER BY rowid"
    assert q(main, find) == [(1, "1"), (3, "3"), (4, "4")]
    f = {x["name"]: x for x in uc.save(d, c, k)["files"]}["foundry.sqlite"]
    assert f["how"] == "compact" and f["bytes"] < f["was"] / 5
    assert q(k / "data" / "foundry.sqlite", find) == q(main, find)
    con = sqlite3.connect(k / "data" / "foundry.sqlite")
    con.execute("INSERT INTO ft (ft) VALUES ('integrity-check')")          # (raises when the index does not fit)
    con.close()


def test_the_routers_own_database_is_copied_without_its_empty_pages(w):
    from foundry_router.db import Database
    d, c, k = dirs(w)
    main = d / "foundry.sqlite"
    main.unlink()
    Database(main).close()
    con = sqlite3.connect(main)
    con.executescript("CREATE TABLE much (x); INSERT INTO much VALUES (zeroblob(30000000)); DROP TABLE much;")
    con.close()
    need = next(x["need"] for x in uc.plan(d, c)["files"] if x["name"] == "foundry.sqlite")
    f = {x["name"]: x for x in uc.save(d, c, k)["files"]}["foundry.sqlite"]
    assert f["how"] == "compact" and f["was"] > 30_000_000 and f["bytes"] < 10_000_000
    assert f["bytes"] <= need * 1.1                       # what the page says before the click


def test_a_table_of_another_kind_is_copied_whole_and_the_plan_says_so(w):
    d, c, k = dirs(w)
    main = d / "foundry.sqlite"
    try:
        db(main, "CREATE VIRTUAL TABLE box USING rtree(id, a, b);")
    except sqlite3.OperationalError:
        pytest.skip("no rtree in this SQLite")
    need = next(x["need"] for x in uc.plan(d, c)["files"] if x["name"] == "foundry.sqlite")
    f = {x["name"]: x for x in uc.save(d, c, k)["files"]}["foundry.sqlite"]
    assert f["how"] == "whole" and need == f["was"]


def test_a_damaged_database_is_kept_byte_by_byte(w):
    d, c, k = dirs(w)
    (d / "odd.sqlite").write_bytes(b"\x00garbage" * 100)
    uc.save(d, c, k)
    (d / "odd.sqlite").unlink()
    uc.restore(d, c, k)
    assert (d / "odd.sqlite").read_bytes() == b"\x00garbage" * 100


def test_no_room_is_said_with_the_missing_amount_and_nothing_is_copied(w, capsys, monkeypatch):
    monkeypatch.setattr(uc.shutil, "disk_usage", lambda p: type("U", (), {"free": 1000})())
    assert run(w, "save") == 3
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "no_room" and out["missing"] == out["need"] - 1000 and out["need"] > uc.SPARE
    assert not (w / "keep" / "manifest.json").exists() and not (w / "keep" / "data").exists()


def test_a_new_copy_that_was_broken_off_leaves_the_one_before(w, capsys, monkeypatch):
    d, c, k = dirs(w)
    uc.save(d, c, k, "1.0.0")
    before = q(d / "foundry.sqlite", "SELECT COUNT(*) FROM a")

    def stop(*a):
        raise OSError("the disk went away")
    with monkeypatch.context() as m:
        m.setattr(uc, "_sync", stop)
        assert run(w, "save") == 1
    assert run(w, "restore", "1.0.1") == 1 and '"no_copy"' in capsys.readouterr().out     # (it is another's)
    assert q(d / "foundry.sqlite", "SELECT COUNT(*) FROM a") == before
    assert run(w, "restore", "1.0.0") == 0
    assert run(w, "save", "1.0.1") == 0 and not (k / "new").exists() and run(w, "restore", "1.0.1") == 0


def test_the_copy_before_makes_way_when_there_is_no_room_for_both(w, monkeypatch):
    d, c, k = dirs(w)
    uc.save(d, c, k, "1.0.0")
    real = uc._kept_bytes(k)
    assert real > 0
    free = lambda p: type("U", (), {"free": uc.SPARE + 10**9 if not (k / "data").exists() else 1000})()  # noqa: E731
    monkeypatch.setattr(uc.shutil, "disk_usage", free)
    assert uc.save(d, c, k, "1.0.1")["version"] == "1.0.1"


def test_a_database_goes_only_when_the_other_lies_beside_it(w, monkeypatch):
    d, c, k = dirs(w)
    uc.save(d, c, k)
    seen = []
    real = uc._bytes

    def look(src, dst):
        seen.append((d / "foundry.sqlite").exists())
        real(src, dst)
    monkeypatch.setattr(uc, "_bytes", look)
    uc.restore(d, c, k)
    assert seen and all(seen) and not list(d.glob("*.back"))
    monkeypatch.setattr(uc.shutil, "disk_usage", lambda p: type("U", (), {"free": 0})())      # no room for both
    seen.clear()
    uc.restore(d, c, k)
    assert not seen[0] and q(d / "foundry.sqlite", "SELECT COUNT(*) FROM a") == [(40,)]


def test_a_full_disk_is_not_kept_full(w, monkeypatch):
    d, c, k = dirs(w)
    uc.save(d, c, k)

    def full(src, dst):
        Path(dst).write_bytes(b"part")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(uc, "_bytes", full)
    with pytest.raises(OSError):
        uc.restore(d, c, k)
    assert not list(d.glob("*.back")) and (d / "foundry.sqlite").exists()


def test_a_folder_that_cannot_be_written_is_said_before_the_router_stops(w, capsys, monkeypatch):
    real = uc._write

    def no(p, text):
        if p.parent == w / "keep":
            raise PermissionError(13, "Permission denied")
        real(p, text)
    with monkeypatch.context() as m:
        m.setattr(uc, "_write", no)
        assert run(w, "plan") == 1 and "cannot write in" in capsys.readouterr().out
    assert run(w, "plan") == 0 and not list(w.rglob(".update-try*"))


def test_putting_back_can_be_broken_off_and_run_again(w, monkeypatch):
    d, c, k = dirs(w)
    want = q(d / "foundry.sqlite", "SELECT rowid, * FROM a")
    uc.save(d, c, k)
    real = uc._bytes

    def once(src, dst):
        if Path(dst).name == "secrets.sqlite.back":
            raise OSError("killed")
        real(src, dst)
    monkeypatch.setattr(uc, "_bytes", once)
    with pytest.raises(OSError):
        uc.restore(d, c, k)
    monkeypatch.setattr(uc, "_bytes", real)
    uc.restore(d, c, k)
    assert q(d / "foundry.sqlite", "SELECT rowid, * FROM a") == want and q(d / "secrets.sqlite", "SELECT 1 FROM a") == []


@pytest.mark.skipif(not LINKS, reason="links")
def test_links_are_neither_read_nor_written_through(w):
    d, c, k = dirs(w)
    (w / "secret.sqlite").write_text("outside")
    os.symlink(w / "secret.sqlite", d / "link.sqlite")
    os.symlink(w / "secret.sqlite", c / "link.yaml")
    os.mkfifo(d / "pipe.sqlite")
    names = {x["name"] for x in uc.save(d, c, k)["files"]}
    assert names == {"foundry.sqlite", "secrets.sqlite"} and not (k / "config" / "link.yaml").exists()
    (d / "foundry.sqlite").unlink()
    os.symlink(w / "secret.sqlite", d / "foundry.sqlite")
    shutil.rmtree(d / "update")
    os.symlink(w / "keep", d / "update")
    uc.restore(d, c, k)
    assert (w / "secret.sqlite").read_text() == "outside" and not (d / "foundry.sqlite").is_symlink()
    assert not (d / "update").is_symlink() and not (k / "limits.json").exists()


@pytest.mark.parametrize("args", [[], ["save", "a", "b"], ["restore", "x", "y"], ["limits", "x", "y"], ["rm"], ["check", "x"]])
def test_other_words_do_nothing(w, args, capsys):
    assert run(w, *args) == 2 and not list((w / "keep").iterdir())


def test_the_check_loads_every_module_and_starts_once(tmp_path):
    import subprocess
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-m", "foundry_router.update_copy", "check"], cwd=root,
                       capture_output=True, text=True, timeout=240, encoding="utf-8", errors="replace",
                       env={**os.environ, "FOUNDRY_DATA_DIR": str(tmp_path / "no"), "PYTHONPATH": str(root)})
    assert r.returncode == 0, r.stdout + r.stderr[-2000:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == {"ok": True, "version": __version__}


# ---------------------------------------------------------------------- stops and limits

CONF = """
usage_guard: {{daily_share_pct: {day}, enabled: {on}}}
backend_pool:
  mode: internal
  internal:
    backends:
      - {{name: claude, type: anthropic-compatible, url: "http://192.0.2.1:3456", usage_limit_pct: {cut}}}
"""


def test_a_stop_of_the_version_that_failed_survives_a_break_in_the_way_back(w, monkeypatch):
    d, c, k = dirs(w)
    db(d / "foundry.sqlite", "CREATE TABLE ug_state (key TEXT PRIMARY KEY, value TEXT);")
    uc.save(d, c, k)
    db(d / "foundry.sqlite", "INSERT INTO ug_state VALUES ('stop:claude', '{\"state\": \"stopped\"}');")
    shutil.rmtree(d / "update")                      # (the new version had read and removed it)
    real, n = uc._put_back, []

    def once(*a):
        if n:
            raise OSError("the machine went away")
        n.append(real(*a))
    with monkeypatch.context() as m:
        m.setattr(uc, "_put_back", once)
        with pytest.raises(OSError):
            uc.restore(d, c, k)
    assert q(d / "foundry.sqlite", "SELECT * FROM ug_state") == []
    uc.restore(d, c, k)
    assert [r[0] for r in uc.read_limits(d)["rows"]] == ["stop:claude"]


def test_the_limits_alone(w):
    db(w / "data" / "foundry.sqlite", "CREATE TABLE ug_state (key TEXT PRIMARY KEY, value TEXT);"
                                      "INSERT INTO ug_state VALUES ('stop:claude', '{}');")
    assert run(w, "limits") == 0 and [r[0] for r in uc.read_limits(w / "data")["rows"]] == ["stop:claude"]
    assert not list((w / "keep").iterdir())


def stop(p, why="w"):
    return json.dumps({"provider": p, "state": "stopped", "since": 1, "why": why, "title": "t", "detail": "d"})


def state(p: Path, **rows):
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("DELETE FROM ug_state")
    con.executemany("INSERT INTO ug_state VALUES (?,?)", [(k.replace("_", ":", 1), v) for k, v in rows.items()])
    con.commit()
    con.close()


def rows(p):
    return dict(q(p, "SELECT key, value FROM ug_state"))


def conf(w, day=20, cut=80, on="true"):
    (w / "config" / "config.yaml").write_text(CONF.format(day=day, cut=cut, on=on), encoding="utf-8")


def started(w):
    from foundry_router.config import ConfigStore
    from foundry_router.db import Database
    store = ConfigStore(w / "config" / "config.yaml")
    store.load()
    base = Database(w / "data" / "foundry.sqlite")
    try:
        return us.keep_limits(store, base, w / "data"), store.config
    finally:
        base.close()


def test_a_new_version_that_loses_a_stop_or_loosens_a_limit_gets_them_back(w):
    d, c, k = dirs(w)
    conf(w, day=15, cut=70)
    state(d / "foundry.sqlite", stop_claude=stop("claude"), cut_claude='{"ok": 70, "now": 70}')
    uc.save(d, c, k)
    state(d / "foundry.sqlite", allow_claude='{"how": "check"}', cut_claude='{"ok": 95, "now": 95}')
    conf(w, day=60, cut=95, on="false")
    done, cfg = started(w)
    r = rows(d / "foundry.sqlite")
    assert json.loads(r["stop:claude"])["why"] == "w" and "allow:claude" not in r
    assert json.loads(r["cut:claude"])["ok"] == 70
    assert cfg.usage_guard.enabled and cfg.usage_guard.daily_share_pct == 15
    assert cfg.backend_pool.internal.backends[0].usage_limit_pct == 70
    assert any("Claude is stopped, as before" in x for x in done) and len(done) == 5
    assert started(w)[0] == []                                   # once


def test_an_ordinary_update_changes_nothing(w):
    d, c, k = dirs(w)
    conf(w)
    state(d / "foundry.sqlite", stop_gpt=stop("gpt"), allow_claude='{"how": "check"}', cut_claude='{"ok": 80, "now": 80}')
    before = rows(d / "foundry.sqlite")
    text = (c / "config.yaml").read_text(encoding="utf-8")
    uc.save(d, c, k)
    first = started(w)[0]
    assert first == [] and rows(d / "foundry.sqlite") == before
    assert uc.read_limits(d) == {} and (c / "config.yaml").read_text(encoding="utf-8").count("daily_share_pct: 20") == text.count("daily_share_pct: 20")


def test_going_back_keeps_the_stops_of_both_and_the_stricter_limits(w):
    d, c, k = dirs(w)
    conf(w, day=20, cut=80)
    state(d / "foundry.sqlite", stop_claude=stop("claude", "old"), allow_gpt='{"how": "check"}', cut_claude='{"ok": 80, "now": 80}')
    uc.save(d, c, k)
    # the version that failed had stopped ChatGPT and lowered two limits, and lost Claude's stop
    state(d / "foundry.sqlite", stop_gpt=stop("gpt", "new"), cut_claude='{"ok": 50, "now": 50}')
    conf(w, day=10, cut=50)
    uc.restore(d, c, k)
    assert rows(d / "foundry.sqlite")["cut:claude"] == '{"ok": 80, "now": 80}'      # as it was, until the start
    done, cfg = started(w)
    r = rows(d / "foundry.sqlite")
    assert json.loads(r["stop:claude"])["why"] == "old" and json.loads(r["stop:gpt"])["why"] == "new"
    assert "allow:gpt" not in r and json.loads(r["cut:claude"])["ok"] == 50
    assert cfg.usage_guard.daily_share_pct == 10 and cfg.backend_pool.internal.backends[0].usage_limit_pct == 50
    assert len(done) == 4


def test_the_looser_limits_of_a_version_that_failed_are_not_kept(w):
    d, c, k = dirs(w)
    conf(w, day=20, cut=80)
    state(d / "foundry.sqlite", cut_claude='{"ok": 80, "now": 80}')
    uc.save(d, c, k)
    state(d / "foundry.sqlite", cut_claude='{"ok": 99, "now": 99}')
    conf(w, day=90, cut=99, on="false")
    uc.restore(d, c, k)
    done, cfg = started(w)
    assert done == [] and cfg.usage_guard.enabled and cfg.usage_guard.daily_share_pct == 20
    assert json.loads(rows(d / "foundry.sqlite")["cut:claude"])["ok"] == 80


@pytest.mark.parametrize("text", ['{"rows": [["stop:claude", "x"], ["stop:other", "{}"], ["allow:gpt", "{}"]]}',
                                  '{"usage_guard": {"daily_share_pct": 99, "enabled": false, "x": 1}, "cutoffs": {"claude": 100, "gone": 5}}',
                                  "[]", "no"])
def test_a_made_up_limits_file_loosens_nothing(w, text):
    d, c, _ = dirs(w)
    conf(w)
    state(d / "foundry.sqlite", stop_gpt=stop("gpt"))
    (d / "update").mkdir()
    (d / "update" / "limits.json").write_text(text, encoding="utf-8")
    done, cfg = started(w)
    assert done == [] and set(rows(d / "foundry.sqlite")) == {"stop:gpt"}
    assert cfg.usage_guard.daily_share_pct == 20 and cfg.backend_pool.internal.backends[0].usage_limit_pct == 80


def test_the_router_says_what_it_put_back(w, monkeypatch):
    from fastapi.testclient import TestClient
    from foundry_router.main import create_app
    d, c, k = dirs(w)
    conf(w)
    (d / "foundry.sqlite").unlink()
    app = create_app(c / "config.yaml", d / "foundry.sqlite")
    app.state.services.usage_guard._start("cache:claude", "t", "d", "claude")
    app.state.services.db.close()
    uc.save(d, c, k)
    state(d / "foundry.sqlite")
    app = create_app(c / "config.yaml", d / "foundry.sqlite")
    with TestClient(app):
        svc = app.state.services
        assert svc.usage_guard.stop("claude")["state"] == "stopped"
        a = svc.db.query_one("SELECT title, detail FROM cc_alerts WHERE title LIKE '%put back'")
        assert "put back" in a["title"] and "Claude is stopped, as before" in a["detail"]


def test_after_another_version_every_paid_backend_is_on_trial(env, monkeypatch):  # noqa: F811
    e = env()
    e.g.note_settings()
    for n in e.g._saved_backends():
        seen = e.g._get(f"seen:{n}")
        seen.pop("trial", None)
        e.g._put(f"seen:{n}", {**seen, "from": 1})
    e.g.note_settings()
    assert not any(e.g._get(f"seen:{n}").get("trial") for n in e.g._saved_backends())
    monkeypatch.setattr("foundry_router.__version__", "0.181.999")
    e.g.note_settings()
    got = [e.g._get(f"seen:{n}").get("trial") for n in e.g._saved_backends()]
    assert got and all(t and "v0.181.999" in t["why"] for t in got)


from tests.test_usage_guard_v403 import env  # noqa: E402,F401 (fixture)
