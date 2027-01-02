"""foundry_training/cleaning_count.py counts what the cleaning would take out: made-up files, one
made-up secret of each kind."""
import gzip
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import time
import zlib
from pathlib import Path

import pytest

from foundry_training import cleaning_count as cc
from foundry_training.blobs import BlobStore
from foundry_training.redact import Redactor

V = "Ab3xQ9zK7mP2vT5w"                # all of these are made up
W = "Zq8Lr4Nc6Yd1Bt9Jk2Hs"
OWN = "Kx7Vn3Qe9Rw5Mz1Uy8Ti"          # one the process knows by value
CLIENT = "fnd_" + "Gd4Pw8Fa2Xo6Cj9Le3Sb7Hv1Nk5Rm0Tq"
MAIL = "joan.orchard@fruit-trees" + ".zz"     # no such country, so nobody's; example.com counts as made up
ALL = (V, W, OWN, CLIENT, MAIL)
DAY = 1_790_000_000.0                 # 2026-09-21


class _Q:
    def __init__(self, conn):
        self.conn = conn

    def q(self, sql, args=()):
        self.conn.row_factory = sqlite3.Row
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def many(self, sql, rows):
        return self.conn.executemany(sql, rows).rowcount


def _db(p: Path, wal=False):
    c = sqlite3.connect(p, isolation_level=None)
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    return c


def _fill(root: Path) -> None:
    c = _db(root / "foundry.sqlite")
    c.execute("CREATE TABLE tool_call_log (id INTEGER PRIMARY KEY, ts TEXT, arguments TEXT, error TEXT)")
    c.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO kv VALUES ('sign-in', ?)", (json.dumps({"password": W}),))
    c.execute("INSERT INTO tool_call_log (ts, arguments) VALUES ('2026-09-21 10:00:00', ?)",
              (json.dumps({"env": {"DB_PASSWORD": V}, "n": 1}),))
    c.execute("INSERT INTO tool_call_log (ts, arguments) VALUES ('2026-10-01 10:00:00', ?)",
              (json.dumps({"cmd": f"tool --password {V}", "password": "changeme-please"}),))
    c.execute("INSERT INTO tool_call_log (ts, arguments, error) VALUES ('2026-11-01T10:00:00Z', ?, ?)",
              (json.dumps({"q": f"with {CLIENT}"}), f"refused {OWN}"))
    c.execute("INSERT INTO tool_call_log (ts, arguments) VALUES ('2026-11-02', ?)",
              (json.dumps({"password": "[REDACTED:secret]", "a": "Authorization: Bearer [REDACTED:bearer]"}),))
    c.close()
    c = _db(root / "capture.sqlite")
    c.execute("CREATE TABLE blobs (sha TEXT PRIMARY KEY, z BLOB NOT NULL, n INTEGER NOT NULL) WITHOUT ROWID")
    c.execute("CREATE TABLE capture_records (id INTEGER PRIMARY KEY, ts REAL, body TEXT)")
    msgs = [{"role": "user", "content": f"line {i} " * 40} for i in range(40)]
    msgs[3]["content"] += f' {{"api_key": "{W}"}}'
    b = BlobStore(_Q(c))
    for i in range(3):
        c.execute("INSERT INTO capture_records (ts, body) VALUES (?, ?)",
                  (DAY + i * 86400, json.dumps(b.pack({"messages": msgs + [{"role": "user", "content": str(i)}]}))))
    c.close()
    logs = root / "logs"
    logs.mkdir()
    (logs / "a.log").write_text(f"start\nmail from {MAIL}\n-----BEGIN PRIVATE KEY-----\n{V}\n-----END PRIVATE KEY-----\n")
    os.utime(logs / "a.log", (DAY, DAY))
    with gzip.open(logs / "b.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps({"ts": DAY + 86400, "text": f"https://joe:{W}@example.com"}) + "\n")
    (root / "secrets.json").write_text(json.dumps({"k": W}))
    (root / "old.fbak").write_bytes(b"x" * 50)
    (root / "picture.png").write_bytes(b"\x89PNG" + W.encode())
    (root / f"note-{CLIENT}.txt").write_text("nothing")


def _prints(root: Path) -> dict:
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def _clean(text: str) -> None:
    for s in ALL:
        for i in range(len(s) - 5):
            assert s[i:i + 6] not in text, "a piece of a secret stands in what was written"


@pytest.fixture(autouse=True)
def _in_this_process(monkeypatch):
    """The command runs alone; here it shares its process with other tests, and leaves it as it was."""
    monkeypatch.setattr(cc, "gentle", lambda: None)
    was = logging.root.manager.disable, signal.getsignal(signal.SIGTERM)
    yield
    assert (logging.root.manager.disable, signal.getsignal(signal.SIGTERM)) == was


@pytest.fixture
def run(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    _fill(root)

    def go(**kw):
        said = []
        c = cc.Count(kw.pop("roots", [root]), tmp_path / "count.json", {OWN: "pool.backends[one].api_key"},
                     {"sha256:" + hashlib.sha256(CLIENT.encode()).hexdigest(): "client key of laptop"},
                     say=said.append, sleep=kw.pop("sleep", lambda s: None), **kw)
        code = c.run()
        return c, code, "\n".join(said)
    go.root, go.state = root, tmp_path / "count.json"
    return go


def _line(out: str, place: str, kind: str) -> str:
    part = out[out.index("FOUND"):]
    part = part[part.index(place):]
    return re.search(rf"^      {kind}: .*$", part, re.M).group(0)


def test_it_counts_by_place_and_kind_and_names_what_is_known(run):
    before = _prints(run.root)
    c, code, out = run()
    assert code == 0 and _prints(run.root) == before                # not a byte, not a file more
    known = out[out.index("KNOWN BY VALUE"):out.index("FOUND")]
    assert "pool.backends[one].api_key" in known and "client key of laptop" in known and "2026-11-01" in known
    assert out.index("KNOWN BY VALUE") < out.index("FOUND") < out.index("NOT READ")
    f = _line(out, "foundry.sqlite: tool_call_log", "field")
    assert "2 pieces; 1 / 1; 2026-09-21 to 2026-10-01" in f
    assert "1 pieces; 1 / 0; 2026-10-01" in _line(out, "foundry.sqlite: tool_call_log", "option")
    # the date of a text comes from the records that point to it
    assert "1 pieces; 1 / 0; 2026-09-21 to 2026-09-23" in _line(out, "capture.sqlite: blobs", "assignment")
    assert "1 pieces; 1 / 0; 2026-09-21" in _line(out, "logs/*.log", "email")
    assert "private-key: 1 pieces" in out and "1 pieces; 1 / 0; 2026-09-22" in _line(out, "logs/*.jsonl.gz", "login")
    left = out[out.index("NOT READ"):]
    for x in ("foundry.sqlite: kv: holds secrets on purpose", "secrets.json: holds secrets on purpose",
              "old.fbak: a backup, encrypted", "1 files .png"):
        assert x in left, x


def test_nothing_it_writes_holds_a_secret_or_a_piece_of_one(run, caplog, capsys, monkeypatch):
    with caplog.at_level(logging.DEBUG):
        _, _, out = run()
        real = cc.Count.look

        def breaks(self, t, v, *a, **k):
            real(self, t, v, *a, **k)
            raise ValueError(f"could not read {v!r}")
        monkeypatch.setattr(cc.Count, "look", breaks)
        _, _, broken = run(again=True)
    assert "pieces failed (ValueError)" in broken
    io = capsys.readouterr()
    _clean(out + broken + caplog.text + io.out + io.err + run.state.read_text(encoding="utf-8"))
    for s in ALL:                                                    # and no hash that would tell it
        for h in (hashlib.sha256, hashlib.sha1, hashlib.md5):
            assert h(s.encode()).hexdigest()[:12] not in run.state.read_text(encoding="utf-8") + out


def test_an_error_at_the_top_says_its_kind_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cc, "pc_side", lambda: ([tmp_path], {OWN: "x"}, {}, {}))
    monkeypatch.setattr(cc.Count, "run", lambda self: (_ for _ in ()).throw(RuntimeError(f"at {OWN}")))
    assert cc.main(["--pc"]) == 1
    io = capsys.readouterr()
    assert "RuntimeError" in io.out and "Traceback" not in io.out + io.err
    _clean(io.out + io.err)


def test_it_reads_beside_a_writer_and_does_not_hold_the_log(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "PIECE_S", 60.0)               # a slow machine reads the same piece
    p = tmp_path / "live.sqlite"
    w = _db(p, wal=True)
    w.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    w.executemany("INSERT INTO t (x) VALUES (?)", [("a " * 50,)] * 500)
    r = cc.Reader(p)
    tb = cc.Table(r, "t")
    rows, at = tb.piece(0, tb.top())
    assert len(rows) == 500 and r.live
    w.execute("INSERT INTO t (x) VALUES ('more')")
    assert w.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0        # the reader was no hindrance
    assert Path(str(p) + "-wal").stat().st_size == 0
    assert r.q("SELECT COUNT(*) FROM t")[0][0] == 501
    with pytest.raises(sqlite3.Error):
        r._open().execute("DELETE FROM t")
    r.close()
    w.close()
    for x in ("-wal", "-shm"):
        Path(str(p) + x).unlink(missing_ok=True)
    before = sorted(x.name for x in tmp_path.iterdir())
    r = cc.Reader(p)
    assert r.q("SELECT COUNT(*) FROM t")[0][0] == 501 and not r.live
    r.close()
    assert sorted(x.name for x in tmp_path.iterdir()) == before


def test_a_read_is_short_however_big_the_rows_are(tmp_path, monkeypatch):
    c = _db(tmp_path / "a.sqlite")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    c.executemany("INSERT INTO t (x) VALUES (?)", [("b " * 300_000,)] * 12)
    c.close()
    r = cc.Reader(tmp_path / "a.sqlite")
    tb, at, n = cc.Table(r, "t"), 0, []
    while at < tb.top():
        rows, at = tb.piece(at, tb.top())
        n.append(len(rows))
    r.close()
    assert sum(n) == 12 and max(n) <= 4


def test_it_stops_and_goes_on_where_it_was(run, monkeypatch):
    c = _db(run.root / "big.sqlite")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, ts REAL, x TEXT)")
    c.executemany("INSERT INTO t (ts, x) VALUES (?, ?)",
                  [(DAY, json.dumps({"password": V if i % 2 else W})) for i in range(40)])
    c.close()
    monkeypatch.setattr(cc, "ROWS", 10)
    monkeypatch.setattr(cc, "PIECE_S", 60.0)
    monkeypatch.setattr(cc, "PART_S", -1.0)                # every piece closes a part
    left = [2]
    real = cc.Table.piece

    def piece(self, at, top):
        if self.name == "t" and self.db.path.name == "big.sqlite":
            left[0] -= 1
            if left[0] == -1:
                raise KeyboardInterrupt
        return real(self, at, top)
    monkeypatch.setattr(cc.Count, "rough", lambda self, todo: None)
    monkeypatch.setattr(cc.Table, "piece", piece)
    _, code, out = run()
    assert code == 3 and "goes on where it was" in out and "(not finished)" in out
    st = json.loads(run.state.read_text(encoding="utf-8"))["places"]
    big = next(v for k, v in st.items() if k.endswith("big.sqlite: t"))
    assert (big["at"], big["done"], len(big["parts"])) == (20, False, 2)
    left[0] = 99
    c, code, out = run()
    assert code == 0 and not any(k.endswith("capture.sqlite: blobs") for k in c.whole)      # finished places stay
    assert "1 pieces; 1 / 0; date not known" in _line(out, "capture.sqlite: blobs", "assignment")
    line = _line(out, "big.sqlite: t", "field")
    assert "40 pieces; 2 to 8 / 0 to 0" in line                 # different ones: per part, and it says so
    _, _, out = run(again=True)
    assert "40 pieces; 2 / 0" in _line(out, "big.sqlite: t", "field")


def test_it_says_how_long_gives_way_and_names_a_missing_folder(run, tmp_path):
    slept = []
    _, _, out = run(roots=[run.root, tmp_path / "not-there"], sleep=slept.append, pace=3.0)
    assert re.search(r"About [\d.]+ GB to read in \d+ places: roughly \d+ s", out.splitlines()[0])
    assert "not-there: there is no such folder here" in out
    assert slept and min(slept) >= 0.02 and "%, " in out


@pytest.mark.parametrize("v, kind, fake", [
    (V, "field", False), (W, "assignment", False), (CLIENT, "foundry-key", False), ("QmFzZTY0IGtleXM5Nw==", "field", False),
    ("changeme-now", "field", True), ("get_token(request)", "assignment", True), ("aaaaaaaaaaaaaaaa", "field", True),
    ("sk-" + "test-1234567890abcdef", "openai-key", True), ("config.api.token", "assignment", True),
    ("joe@example.com", "email", True), (MAIL, "email", False), ("expected", "assignment", True), ("${DB}", "field", True),
])
def test_likely_real_and_likely_made_up(v, kind, fake):
    assert cc.made_up(v, kind) is fake


def test_the_router_side_gives_names_and_says_what_it_could_not_compare(tmp_path, monkeypatch):
    from foundry_router.secret_store import SecretStore
    (tmp_path / "config.yaml").write_text(json.dumps({
        "config_version": 6, "clients": [{"name": "laptop", "key_hash": "sha256:" + "0" * 64}],
        "training_capture": {"archive_type": "smb", "archive_smb_server": "nas.example.com"}}))
    (tmp_path / "provider-keys.env").write_text(f"OTHER_API_KEY={OWN}\n")
    monkeypatch.setenv("FOUNDRY_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("FOUNDRY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GAME_TOKEN", V)
    st = SecretStore(tmp_path / "secrets.sqlite")
    st.initialize("correct horse battery")
    st.define("game", "DEPLOY", "deploy.txt")
    st.set_value("game", "DEPLOY", W)
    st.conn.close()
    before = _prints(tmp_path)
    roots, names, hashes, missed = cc.router_side()
    assert roots == [tmp_path] and names[OWN] == "OTHER_API_KEY" and names[V] == "GAME_TOKEN"
    assert hashes == {"sha256:" + "0" * 64: "client key of laptop"} and "--folder" in missed["the training archive"]
    assert "the secrets in the settings" not in missed
    assert W not in names and "game/DEPLOY" in missed["the secret store"]
    got = cc.router_side(lambda: "correct horse battery")
    assert got[1][W] == "game/DEPLOY (secret store)" and "the secret store" not in got[3]
    assert _prints(tmp_path) == before


def test_the_pc_side_reads_the_stored_secrets_by_name(tmp_path, monkeypatch):
    from foundry_client import config as FC, secrets as FS
    monkeypatch.setattr(FC, "peek", lambda *a: {"components": {"kilo": {"secrets": ["GAME_KEY"]}}})
    monkeypatch.setattr(FS, "configure", lambda c: None)
    monkeypatch.setattr(FS, "get", lambda n: OWN if n == "GAME_KEY" else None)
    monkeypatch.setenv("FOUNDRY_TRAINING_STORE", str(tmp_path / "store"))
    roots, names, _, missed = cc.pc_side()
    assert names[OWN] == "GAME_KEY" and roots[0] == tmp_path / "store"
    assert any("only the router" in w for w in missed.values())
    monkeypatch.setattr(FS, "get", lambda n: {}[OWN])
    said = cc.pc_side()[3]["the client's stored secrets"]
    assert "KeyError" in said
    _clean(said)


@pytest.mark.parametrize("o", [
    {"api_key": OWN}, {"Authorization": f"Bearer {OWN}"}, {"password": ["another", OWN]}, ["--token", OWN],
    {"apiKey": CLIENT}, {"headers": {"x-foundry-key": CLIENT}}, {"headers": {"x-foundry-key": [OWN]}}, f"Authorization: Bearer {CLIENT}",
    json.dumps({"api_key": OWN}), f"https://joe:{OWN}@example.com", {"credentials": {"x": f"a:{OWN}"}}, f"say {OWN}",
    json.dumps({"a": json.dumps({"Cookie": f"sid={OWN}"})}),
], ids=range(13))
def test_a_known_one_is_named_wherever_it_stands(o):
    t = cc.Tally(b"salt", {}, {OWN: "mine"}, {"sha256:" + hashlib.sha256(CLIENT.encode()).hexdigest(): "mine"})
    Redactor([OWN]).obj(o, f=t)
    assert set(t.named) == {"mine"}


def _count(tmp_path, root, names=None, **kw):
    said = []
    c = cc.Count([root], tmp_path / "count.json", names or {}, kw.pop("hashes", {}), say=said.append, sleep=lambda s: None, **kw)
    c.run()
    return c, "\n".join(said)


def test_a_word_right_behind_a_mark_is_a_kind_of_its_own(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    c = _db(root / "foundry.sqlite")
    c.execute("CREATE TABLE tool_call_log (id INTEGER PRIMARY KEY, ts TEXT, arguments TEXT)")
    mark, low = "x-api-key : [REDACTED:auth-" + "header]", "qwe7rty" + "u8iop"
    for day, t in (("2026-09-21", f"{mark}\n{V}"), ("2026-09-25", f"{mark} {V}"), ("2026-10-02", f"{mark}\n   {low} more"), ("2026-10-05", f"{mark}\n{low}"),
                   ("2026-11-01", f"{mark}\nHost: example.com"), ("2026-11-02", f"{mark}\nplain words")):
        c.execute("INSERT INTO tool_call_log (ts, arguments) VALUES (?, ?)", (day, json.dumps({"q": t})))
    c.close()
    _, out = _count(tmp_path, root)
    assert re.search(r"beside-a-mark: 4 pieces; 2 / 0; 2026-09-21 to 2026-10-05", _line(out, "tool_call_log", "beside-a-mark"))
    assert V not in out and low not in out and V not in (tmp_path / "count.json").read_text()


def _known(out):
    return out[out.index("KNOWN BY VALUE"):out.index("FOUND")]


def test_a_later_run_with_more_secrets_counts_again_and_never_says_none_for_what_it_did_not_compare(run, tmp_path):
    left = {"the secret store": "locked, 1 not compared by value: game/DEPLOY"}
    _, out = _count(tmp_path, run.root, uncompared=left)
    assert "not compared, for no secret is known here" in _known(out) and "none of" not in _known(out)
    assert "NOT COMPARED: the secret store: locked" in _known(out)
    _, out = _count(tmp_path, run.root, {V: "one"}, uncompared=left)
    assert "  one\n" in _known(out) and "NOT COMPARED: the secret store" in _known(out)
    _, out = _count(tmp_path, run.root, {V: "one", OWN: "game/DEPLOY (secret store)"})      # unlocked, without --again
    assert "game/DEPLOY (secret store)\n" in _known(out) and "foundry.sqlite: tool_call_log" in _known(out)
    c, out = _count(tmp_path, run.root, {V: "one", OWN: "game/DEPLOY (secret store)"})
    assert not c.whole and "game/DEPLOY (secret store)\n" in _known(out)                  # nothing new: nothing read
    _, out = _count(tmp_path, run.root, {V * 2: "two"}, only="tool_call_log")               # the others were not
    assert "counted by an earlier run, with fewer secrets" in out and "places in part" in _known(out)
    _, out = _count(tmp_path, run.root, {V * 2: "two"}, again=True)
    assert "none of the 1 that were compared was found in what was read" in _known(out)
    assert "not all was read" in _known(out)                                                # a picture, a backup
    _clean(run.state.read_text(encoding="utf-8") + out)


def test_a_changed_value_is_not_called_not_found(run, tmp_path):
    """The new value stands in a place that was counted with the old one."""
    _count(tmp_path, run.root, {V * 2: "box.key", "maple" * 3: "other.key"})
    _, out = _count(tmp_path, run.root, {V * 2: "box.key", "maple" * 3: "other.key"})
    assert "none of the 2 that were compared" in _known(out) and "NOT COMPARED" not in _known(out)
    _, out = _count(tmp_path, run.root, {V: "box.key", "maple" * 3: "other.key"})
    assert "none of" not in _known(out) and "secrets have changed since the count" in _known(out)
    assert "changed or taken away since places were counted (20" in _known(out)
    _, out = _count(tmp_path, run.root, {V * 2: "box.key", "maple" * 3: "other.key"})      # back: the count still stands
    assert "none of the 2 that were compared" in _known(out)
    _, out = _count(tmp_path, run.root, {V: "box.key"}, again=True)
    assert "  box.key\n" in _known(out) and "NOT COMPARED" not in _known(out)
    _, out = _count(tmp_path, run.root, {V: "box.key"})
    assert "  box.key\n" in _known(out) and "NOT COMPARED" not in _known(out)
    kept = json.loads(run.state.read_text(encoding="utf-8"))
    assert len(kept["list"]["hash"]) == 4                          # one hash of two bytes, none for a secret
    assert all(set(s) <= {"at", "top", "done", "parts", "with", "list", "rules", "day", "kind", "errors", "unread"}
               and type(s["list"]) is int for s in kept["places"].values())


def test_an_archive_folder_that_is_not_there_was_not_counted(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(json.dumps({"config_version": 6, "training_capture": {
        "archive_dir": str(tmp_path / "away")}}))
    monkeypatch.setenv("FOUNDRY_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("FOUNDRY_DATA_DIR", str(tmp_path))
    roots, _, _, missed = cc.router_side()
    assert roots == [tmp_path] and missed["the training archive"] == "there is no such folder here"
    (tmp_path / "away").mkdir()
    roots, _, _, missed = cc.router_side()
    assert roots == [tmp_path, tmp_path / "away"] and "the training archive" not in missed


def test_it_says_whether_the_archives_copy_was_counted(run, tmp_path, monkeypatch, capsys):
    for left, want in (({"the training archive": "on a network share"}, "COPY: not looked at (on a network share)"), ({}, "COPY: counted as well, in the places")):
        monkeypatch.setattr(cc, "router_side", lambda u, left=left: ([run.root, run.root], {OWN: "x"}, {}, dict(left)))
        cc.main(["--router", "--pace", "0", "--again", "--only", "tool_call_log", "--state", str(tmp_path / "s.json")])
        assert want in capsys.readouterr().out


@pytest.mark.parametrize("end, code", [(None, 0), (KeyboardInterrupt, 3), (RuntimeError, 1)])
def test_it_is_quiet_while_it_runs_and_puts_logging_back(tmp_path, monkeypatch, capsys, end, code):
    was, seen = signal.getsignal(signal.SIGTERM), []

    def one(self):
        seen.append((logging.getLogger("x").isEnabledFor(logging.CRITICAL), signal.getsignal(signal.SIGTERM) is was))
        if end:
            raise end("x")
        return 0
    monkeypatch.setattr(cc, "pc_side", lambda: ([tmp_path], {OWN: "x"}, {}, {}))
    monkeypatch.setattr(cc.Count, "run", one)
    assert cc.main(["--pc"]) == code and seen == [(False, False)]
    assert logging.getLogger("x").isEnabledFor(logging.CRITICAL) and signal.getsignal(signal.SIGTERM) is was


def test_texts_of_two_bytes_a_letter_and_packed_twice_are_read_or_named(tmp_path):
    import gzip
    import zlib
    t = f"password = {V} " + "and some words " * 20
    for b in (t.encode("utf-16-le"), t.encode("utf-16-be"), t.encode("utf-16"), zlib.compress(gzip.compress(t.encode())),
              gzip.compress(t.encode("utf-16-le"))):
        assert cc._text_of(b) == (t, "")
    for b in (b"\x89PNG\0\0\0\x0d" * 40, zlib.compress(b"\x89PNG\0\0\0\x0d" * 40)):
        assert cc._text_of(b) == ("", cc.NO_TEXT)
    root = tmp_path / "r"
    root.mkdir()
    (root / "a.log").write_bytes(t.encode("utf-16-le"))
    (root / "b.txt").write_bytes(b"\0\1\2\3" * 400)
    (root / "c.log.gz").write_bytes(gzip.compress(gzip.compress(t.encode())))
    _, out = _count(tmp_path, root, {V: "box.key"})
    assert "  box.key\n" in _known(out) and out.count("pieces not read (" + cc.NO_TEXT) == 2


def test_places_counted_with_another_cleaning_are_counted_again(run, tmp_path, monkeypatch):
    _count(tmp_path, run.root)
    c, _ = _count(tmp_path, run.root)
    assert not c.whole
    monkeypatch.setattr(cc, "rules", lambda: "another")
    c, _ = _count(tmp_path, run.root)
    assert len(c.whole) >= 4


def test_what_it_cannot_read_is_counted_and_named(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    c = _db(root / "a.sqlite")
    c.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, x BLOB)")
    for i, x in ((-5, b"password=" + V.encode()), (0, gzip.compress(b"password=" + W.encode())), (1, b"\x89PNG\0\xff"),
                 (2, zlib.compress(b"password=" + OWN.encode()))):
        c.execute("INSERT INTO b VALUES (?, ?)", (i, x))
    c.execute("CREATE TABLE note_extra (id INTEGER PRIMARY KEY, x TEXT)")
    c.execute("INSERT INTO note_extra VALUES (1, ?)", (f"password={V}",))
    c.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    c.execute("INSERT INTO meta VALUES ('a', ?)", (f"password={V}",))
    try:
        c.execute("CREATE VIRTUAL TABLE note USING fts5(x)")
        c.execute("INSERT INTO note (x) VALUES (?)", (f"password={V}",))
        fts = True
    except sqlite3.OperationalError:
        fts = False
    c.close()
    (root / "wide.log").write_text(f"one\npassword={V}\n", encoding="utf-16")
    (root / "many.json").write_text(json.dumps({"element": "Password", "text": W}, indent=2), encoding="utf-8")
    (root / ("dump." + V)).write_text("x")
    _, out = _count(tmp_path, root, {V: "v", W: "w", OWN: "own"})
    known = _known(out)
    for place, names in (("a.sqlite: b", "v w own"), ("a.sqlite: note_extra", "v"), ("a.sqlite: meta", "v"), ("*.log", "v"),
                         ("*.json", "w")) + ((("a.sqlite: note_content", "v"),) if fts else ()):
        for n in names.split():
            part = known[known.index(f"  {n}\n"):].split("\n  ", 1)[0] + known[known.index(f"  {n}\n"):]
            assert place in part, (place, n, known)
    assert "a.sqlite: b, 1 pieces not read (bytes that are no text" in out
    assert "1 files of other endings" in out and (not fts or "note_data: a search index" in out)
    _clean(out)


def test_a_link_is_named_and_not_followed(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / "there.log").write_text("x")
    try:
        (root / "link.log").symlink_to(tmp_path / "there.log")
    except OSError:
        pytest.skip("no links here")
    _, out = _count(tmp_path, root)
    assert "link.log: a link, not followed" in out


def test_a_database_without_a_log_is_read_beside_its_writer(tmp_path):
    w = _db(tmp_path / "s.sqlite")
    w.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    r = cc.Reader(tmp_path / "s.sqlite")
    r.q("SELECT COUNT(*) FROM t")
    assert r.live                                                    # never `immutable` while it can change
    w.execute("INSERT INTO t (x) VALUES ('more')")
    assert r.q("SELECT COUNT(*) FROM t")[0][0] == 1
    r.close()
    w.close()


def test_a_wrong_passphrase_is_said_at_once(tmp_path, monkeypatch, capsys):
    import getpass
    from foundry_router.secret_store import SecretStore
    st = SecretStore(tmp_path / "secrets.sqlite")
    st.initialize("correct horse battery")
    st.define("game", "DEPLOY", "deploy.txt")
    st.set_value("game", "DEPLOY", W)
    st.conn.close()
    monkeypatch.setenv("FOUNDRY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FOUNDRY_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(getpass, "getpass", lambda *a: "another")
    monkeypatch.setattr(cc.Count, "run", lambda self: 1 / 0)
    assert cc.main(["--router", "--unlock"]) == 2
    assert "does not open the secret store" in capsys.readouterr().out


def test_the_pc_side_looks_where_the_client_keeps_its_state(tmp_path, monkeypatch):
    from foundry_client import config as FC, secrets as FS
    monkeypatch.setattr(FC, "peek", lambda *a: {"client": {"state_dir": str(tmp_path / "state")}})
    monkeypatch.setattr(FS, "configure", lambda c: None)
    monkeypatch.setattr(FS, "get", lambda n: None)
    monkeypatch.setenv("FOUNDRY_COORD_STATE", str(tmp_path / "other"))
    roots = cc.pc_side()[0]
    assert tmp_path / "state" in roots and tmp_path / "other" in roots


def test_the_counter_sees_what_the_cleaning_takes_out():
    o = {"a": {"password": V}, "b": f"x {CLIENT} y {MAIL}", "headers": {"Authorization": "Bearer " + W}}
    t = cc.Tally(b"salt", {}, {}, {})
    _, f = Redactor().obj(o)
    Redactor().obj(o, f=t)
    assert sum(k[0] for k in t.kinds_.values()) == f.count == 4
    assert all(set(i) == {"kind", "path"} for i in f.items)        # the cleaning itself keeps no value
