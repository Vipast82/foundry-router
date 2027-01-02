"""The nightly copy of the capture store on the training archive: at every moment the one before or the
new one is there whole under a name that is written down, whatever the share refuses and wherever it
breaks off. The next run finishes what it finds."""
import errno
import hashlib
import json
import sqlite3
import time
import uuid

import pytest

from foundry_router import archive_rolling as R, training_archive as ta, training_vault as tv
from tests.test_training_archive import FakeSmb, _fill, _svc

OPS = ("makedirs", "listdir", "open_file", "replace", "rename", "remove", "stat")


class Gone(Exception):
    """The connection is lost."""


class Share(FakeSmb):
    """A made-up share that stops answering at the n-th operation on a file of the copy; a file that is
    being written then is left half written. `no_replace`: it opens an existing file for no rename over it."""
    def __init__(self, root, no_replace):
        super().__init__(root, samba=no_replace)
        self.at, self.n, self.dead = 0, 0, False

    def count(self, path, what=""):
        if self.dead:
            raise Gone("no answer")
        if "capture" in path and "capture-media" not in path:
            self.n += 1
            if self.at and self.n >= self.at:
                self.dead = True
                raise Gone(f"lost at {what} {path[-30:]}")

    def open_file(self, p, mode="rb"):
        try:
            self.count(p, "open " + mode)
        except Gone:
            if "w" in mode and self.n == self.at:
                self._local(p).write_bytes(b"{\"half")
            raise
        return super().open_file(p, mode)


def _counted(name):
    def call(self, p, *a, **k):
        self.count(p, name)
        return getattr(FakeSmb, name)(self, p, *a, **k)
    return call


for _name in OPS:
    if _name != "open_file":
        setattr(Share, _name, _counted(_name))


class Kit:
    """A router with an archive of one of three kinds, and what the tests ask about it."""
    def __init__(self, tmp_path, monkeypatch, kind):
        self.kind, self.mp, self.n = kind, monkeypatch, 0
        self.root = tmp_path / "nas" / "share" / "arc"
        self.root.mkdir(parents=True)
        if kind == "folder":
            self.svc, _ = _svc(tmp_path, str(self.root), archive_prepared=False, archive_datasets=False)
            self.dead = self.at = 0
            self._folder()
        else:
            self.share = Share(tmp_path / "nas", kind == "samba")
            self.svc, _ = _svc(tmp_path, archive_type="smb", archive_smb_server="192.0.2.9", archive_smb_share="share",
                               archive_smb_path="arc", archive_smb_user="u", archive_prepared=False, archive_datasets=False)
            real = ta.Smb.__init__
            monkeypatch.setattr(ta.Smb, "__init__", lambda s, *a, **k: real(s, *a, client=self.share, **k))
        _fill(self.svc, tmp_path)
        self.cap = self.root / "capture"

    def waiting(self):
        """Where a new copy waits for its name."""
        return self.cap / f"capture.new.{R.facts(self.svc.capture.store)['store'][:8]}.sqlite"

    def _folder(self):
        """A mounted share: can be gone at the n-th operation."""
        def count(name, real):
            def call(d, *a, **k):
                if self.dead:
                    raise Gone("no answer")
                if "capture-media" not in str(a) and "capture" in str(a):
                    self.n += 1
                    if self.at and self.n >= self.at:
                        self.dead = True
                        if name == "write_text":
                            (self.root / a[0]).write_text('{"half')
                        raise Gone(f"lost at {name}")
                return real(d, *a, **k)
            return call
        for name in ("there", "when", "names", "take_away", "move", "sync", "write_text", "open_read"):
            self.mp.setattr(ta.Folder, name, count(name, getattr(ta.Folder, name)))

    def breaks_at(self, n):
        """At the n-th operation from now on; 0: never, and the share answers again."""
        if self.kind == "folder":
            self.n, self.at, self.dead = 0, n, False
        else:
            self.share.n, self.share.at, self.share.dead = 0, n, False

    def ops(self):
        return self.n if self.kind == "folder" else self.share.n

    def call(self):
        """One more captured call, so that the next copy is another one."""
        self.svc.capture.store.insert({"record_uid": uuid.uuid4().hex, "ts": time.time(), "kind": "received", "project_id": "p",
                                       "body": "{}", "bytes": 2, "truncated": 0, "redaction": "{}", "purpose": "agent_turn"})

    def run(self):
        return ta.run(self.svc)

    def files(self):
        return sorted(p.name for p in self.cap.iterdir() if p.is_file()) if self.cap.is_dir() else []

    def state(self):
        return json.loads(self.svc.db.kv_get(R.KV + tv.remembered_id(self.svc.db)) or "{}")


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""


def rows(p):
    con = sqlite3.connect(p)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return con.execute("SELECT COUNT(*) FROM capture_records").fetchone()[0]
    finally:
        con.close()


def whole(p):
    try:
        return p.is_file() and rows(p) > 0
    except (sqlite3.Error, AssertionError):
        return False


@pytest.fixture(params=["samba", "smb", "folder"])
def kit(tmp_path, monkeypatch, request):
    return Kit(tmp_path, monkeypatch, request.param)


def _good(kit, n):
    """All is as after a run without trouble."""
    assert kit.files() == ["CAPTURE.json", "capture.sqlite"] and rows(kit.cap / "capture.sqlite") == n
    said = json.loads((kit.cap / "CAPTURE.json").read_text())
    assert (said["copy"], said["sha256"], said["rows"]) == (R.NAME, sha(kit.cap / "capture.sqlite"), n)
    st = kit.state()
    assert st["parts"] == [] and st["new"] is None and st["now"]["sha256"] == said["sha256"]


def test_a_new_copy_takes_the_place_of_the_one_before(kit):
    for n in (5, 6, 7):
        out = kit.run()
        assert out["ok"], out["errors"]
        assert out["capture"]["rows"] == n and out["capture"]["bytes"] == (kit.cap / "capture.sqlite").stat().st_size
        _good(kit, n)
        kit.call()


def test_it_may_break_off_at_any_operation(kit):
    """Every one in turn: what is there afterwards is whole and written down, and the next run ends well."""
    assert kit.run()["ok"]
    kit.call()
    kit.breaks_at(0)
    assert kit.run()["ok"]
    ops, n = kit.ops(), 6
    assert ops > 15
    for at in range(1, ops + 1):
        kit.call()
        n += 1
        before = sha(kit.cap / "capture.sqlite")
        kit.breaks_at(at)
        out = kit.run()
        kit.breaks_at(0)
        assert not out["ok"], at
        now, new = kit.cap / "capture.sqlite", kit.waiting()
        assert whole(now) or whole(new), (at, kit.files())
        if now.is_file():
            assert sha(now) == before or rows(now) == n, at
        else:                                      # the new one, under the name the note and the database say
            said = json.loads((kit.cap / "CAPTURE.json").read_text())
            assert (said["copy"], said["sha256"]) == ("capture/" + new.name, sha(new)) and kit.state()["new"]["sha256"] == sha(new), at
        out = kit.run()
        assert out["ok"], (at, out["errors"])
        _good(kit, n)


def test_it_may_break_off_twice_and_go_on(kit):
    assert kit.run()["ok"]
    n = 5
    for first in range(3, 24, 4):
        for second in range(1, 24, 3):
            kit.call()
            n += 1
            for at in (first, second):
                kit.breaks_at(at)
                kit.run()
                assert whole(kit.cap / "capture.sqlite") or whole(kit.waiting()), (first, second)
            kit.breaks_at(0)
            assert kit.run()["ok"]
            _good(kit, n)


def _forget(kit):
    """The router's database was put back from before, or is a new one."""
    kit.svc.db.execute("DELETE FROM kv WHERE key LIKE 'training_archive.rolling:%'")


@pytest.mark.parametrize("note", ["right", "half", "none", "other"])
@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("now", [True, False])
@pytest.mark.parametrize("good", [True, False])
def test_both_are_there(kit, note, known, now, good, monkeypatch):
    """A run that stopped between the two renames. Whatever is known of the new one: it is finished, or
    stays until another one was read back whole, and then only the copy is left."""
    assert kit.run()["ok"]
    a, b, said = kit.cap / "capture.sqlite", kit.waiting(), kit.cap / "CAPTURE.json"
    entry = {k: v for k, v in kit.state()["now"].items()}
    b.write_bytes(a.read_bytes())
    if not good:
        b.write_bytes(a.read_bytes()[:-100] + b"x" * 100)
    if not now:
        a.unlink()
    if note == "none":
        said.unlink()
    else:
        said.write_text({"right": json.dumps({**entry, "copy": "capture/" + b.name}), "half": '{"copy": "capture/cap', "other": "[1]"}[note])
    aid = json.loads((kit.root / ".foundry-archive.json").read_text())["id"]
    if known:
        kit.svc.db.kv_set(R.KV + aid, json.dumps({"parts": [], "new": {**entry, "part": "capture/none.part"}, "now": entry}))
    else:
        _forget(kit)
    gone, real = [], (ta.Folder if kit.kind == "folder" else ta.Smb).take_away

    def take_away(d, rel):
        left = [x for x in (a, b, *kit.cap.glob("*.part")) if x.is_file() and x != kit.root / rel]
        gone.append((rel, any(whole(x) for x in left)))
        real(d, rel)
    monkeypatch.setattr(ta.Folder if kit.kind == "folder" else ta.Smb, "take_away", take_away)
    kit.call()
    assert kit.run()["ok"]
    _good(kit, 6)
    assert all(ok for _, ok in gone), gone         # nothing went while no whole one was beside it


def test_the_part_of_an_earlier_version_stays_until_the_new_one_is_in_place(kit):
    """It may be the only copy on the day of the update."""
    assert kit.run()["ok"]
    (kit.cap / "capture.sqlite").rename(kit.cap / "capture.sqlite.part")
    (kit.cap / "CAPTURE.json").unlink()
    _forget(kit)
    only = sha(kit.cap / "capture.sqlite.part")
    for at in range(1, 200):
        kit.breaks_at(at)
        out = kit.run()
        kit.breaks_at(0)
        if out["ok"]:
            break
        assert sha(kit.cap / "capture.sqlite.part") == only or whole(kit.cap / "capture.sqlite"), at
        if whole(kit.cap / "capture.sqlite"):      # again from where the update began
            break
    assert at > 8 and kit.run()["ok"]
    _good(kit, 5)


def test_a_part_goes_by_its_name_and_no_other_does(kit):
    assert kit.run()["ok"]
    other = kit.cap / "capture.sqlite.0badc0de.part"
    other.write_bytes(b"somebody else's")
    kit.call()
    kit.breaks_at(6)
    assert not kit.run()["ok"]
    kit.breaks_at(0)
    assert kit.run()["ok"]
    assert [x for x in kit.files() if x.endswith(".part")] == [other.name]


def test_a_copy_that_reads_back_differently_changes_nothing(kit, monkeypatch):
    assert kit.run()["ok"]
    before = sha(kit.cap / "capture.sqlite")
    kit.call()
    with monkeypatch.context() as m:
        if kit.kind == "folder":                   # SQLite wrote it there: it looks through it
            real = ta._backup_to

            def damaged(store, target, progress):
                n = real(store, target, progress)
                with open(target, "rb+") as f:
                    f.seek(4096)
                    f.write(b"\xff" * 4096)
                return n
            m.setattr(ta, "_backup_to", damaged)
        else:
            m.setattr(R, "read_back", lambda d, rel, **k: ("0" * 64, 1, None) if rel.endswith(".part") else ("", 0, None))
        out = kit.run()
    assert not out["ok"] and out["errors"][0].startswith("capture store: ")
    assert sha(kit.cap / "capture.sqlite") == before and kit.files() == ["CAPTURE.json", "capture.sqlite"]
    assert kit.run()["ok"]
    _good(kit, 6)


def test_an_archive_that_is_no_longer_mounted_loses_nothing(kit, monkeypatch):
    """The folder looks empty then: that is not "the old copy is gone"."""
    assert kit.run()["ok"]
    kit.call()
    before, marker, real = sha(kit.cap / "capture.sqlite"), kit.root / ".foundry-archive.json", R.checked

    def meanwhile(store, copy):
        n = real(store, copy)
        marker.rename(marker.with_name("away"))
        return n
    with monkeypatch.context() as m:
        m.setattr(R, "checked", meanwhile)
        out = kit.run()
    assert not out["ok"] and "nothing was removed" in out["errors"][0]
    assert sha(kit.cap / "capture.sqlite") == before
    marker.with_name("away").rename(marker)
    assert kit.run()["ok"]
    _good(kit, 6)


def test_a_share_that_does_not_answer_is_not_an_empty_one(tmp_path):
    share = Share(tmp_path, True)
    (tmp_path / "share").mkdir()
    d = ta.Smb("192.0.2.9", "share", "", "u", "", client=share)
    assert d.there("capture/x") is None
    share.dead = True
    with pytest.raises(Gone):
        d.there("capture/x")
    import smbclient                                               # noqa: F401  the real library's answers
    from smbprotocol.exceptions import SMBOSError
    from smbprotocol.header import NtStatus
    for status, there in ((NtStatus.STATUS_OBJECT_NAME_NOT_FOUND, None), (NtStatus.STATUS_OBJECT_PATH_NOT_FOUND, None),
                          (NtStatus.STATUS_ACCESS_DENIED, "error"), (NtStatus.STATUS_SHARING_VIOLATION, "error")):
        share.dead = False
        share.count = lambda *a, s=status: (_ for _ in ()).throw(SMBOSError(s, "x"))
        try:
            assert d.there("capture/x") is there
        except SMBOSError:
            assert there == "error"


# a copy that is older, of another store, or larger than what is there now ----------------------------

def _second(kit, tmp_path, n=3):
    """Another router with a store of its own on the same archive."""
    home = tmp_path / f"router{n}"
    home.mkdir()
    if kit.kind == "folder":
        svc, _ = _svc(home, str(kit.root), archive_prepared=False, archive_datasets=False)
    else:
        svc, _ = _svc(home, archive_type="smb", archive_smb_server="192.0.2.9", archive_smb_share="share", archive_smb_path="arc",
                      archive_smb_user="u", archive_prepared=False, archive_datasets=False)
    _fill(svc, home, n)
    return svc


def _dated(kit):
    return [p for p in kit.cap.iterdir() if R.ASIDE.fullmatch(p.name)]


def _old_way(kit, n):
    """What the version before did: a copy beside it, then the name."""
    con = sqlite3.connect(kit.svc.capture.store.path)
    to = sqlite3.connect(kit.cap / "capture.sqlite.part")
    con.backup(to)
    to.close()
    con.close()
    (kit.cap / "capture.sqlite").unlink(missing_ok=True)
    (kit.cap / "capture.sqlite.part").rename(kit.cap / "capture.sqlite")
    assert rows(kit.cap / "capture.sqlite") == n


def test_an_older_copy_that_waits_never_replaces_a_newer_one(kit, monkeypatch):
    """Broken off, back to the version before for some nights, and then updated again."""
    assert kit.run()["ok"]
    kit.call()
    for at in range(10, 200):                      # until the new copy waits beside the one before
        kit.breaks_at(at)
        kit.run()
        kit.breaks_at(0)
        if kit.waiting().is_file() and (kit.cap / "capture.sqlite").is_file():
            break
    assert rows(kit.waiting()) == 6
    time.sleep(0.02)
    for _ in range(4):
        kit.call()
    _old_way(kit, 10)
    with monkeypatch.context() as m:               # no room for a new copy: what is there stays
        for cls in (ta.Folder, ta.Smb):
            m.setattr(cls, "free", lambda d: 5)
        out = kit.run()
        assert "free on the archive" in out["errors"][0]
        assert rows(kit.cap / "capture.sqlite") == 10 and rows(kit.waiting()) == 6
    with monkeypatch.context() as m:               # nor while the store waits to be cleaned once more
        m.setattr(type(kit.svc.capture.store), "again_left", lambda s: True)
        assert kit.run()["capture"]["bytes"] is None and rows(kit.cap / "capture.sqlite") == 10
    assert kit.run()["ok"]
    _good(kit, 10)
    assert not _dated(kit)


def test_uploads_that_break_off_leave_no_parts_behind(kit):
    """On an archive that has no copy yet, too."""
    for _ in range(5):
        for at in (6, 7, 8):
            kit.breaks_at(at)
            assert not kit.run()["ok"]
        kit.breaks_at(0)
        assert len(kit.files()) <= 1
    (kit.cap / "capture.sqlite.0badc0de.part").write_bytes(b"somebody else's")
    out = kit.run()
    assert out["ok"] and out["beside"] == {"aside": [], "unknown": ["capture.sqlite.0badc0de.part"]}
    (kit.cap / "capture.sqlite.0badc0de.part").unlink()
    _good(kit, 5)


def test_a_part_that_was_read_back_is_not_forgotten_when_the_archive_is_away(kit):
    assert kit.run()["ok"]
    kit.call()
    marker = kit.root / ".foundry-archive.json"
    roll = R.Rolling(kit.svc.db, ta.destination(kit.svc), json.loads(marker.read_text())["id"], R.facts(kit.svc.capture.store))
    roll._save(new={**kit.state()["now"], "sha256": "0" * 64, "part": "capture/capture.sqlite.11111111.part"})
    marker.rename(marker.with_name("away"))
    with pytest.raises(OSError, match="nothing was removed"):
        roll.first()
    assert kit.state()["new"]
    marker.with_name("away").rename(marker)
    assert kit.run()["ok"]
    _good(kit, 6)


def _alerts(monkeypatch):
    from foundry_router import training_alerts
    got = []
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, *a: got.append(("raised", key)))
    monkeypatch.setattr(training_alerts, "resolve", lambda svc, key, why: got.append(("over", key)))
    return got


def test_the_copy_of_another_store_is_set_aside_and_stays(kit, tmp_path, monkeypatch):
    said = _alerts(monkeypatch)
    for _ in range(40):
        kit.call()
    assert kit.run()["ok"]
    before = sha(kit.cap / "capture.sqlite")
    other = _second(kit, tmp_path)
    for _ in range(3):
        out = ta.run(other)
        assert out["ok"], out["errors"]
        (a,) = _dated(kit)
        assert sha(a) == before and rows(a) == 45 and rows(kit.cap / "capture.sqlite") == 3
        assert out["beside"] == {"aside": [a.name], "unknown": []}
    assert said == [("raised", R.ALERT + "capture/" + a.name)]
    told = [r["message"] for r in other.db.query("SELECT message FROM event_log WHERE source='training'")]
    assert sum("another capture store" in t for t in told) == 1
    # the first router is still there: the two do not take turns for ever
    mine = sha(kit.cap / "capture.sqlite")
    assert kit.run()["ok"]
    assert {sha(x) for x in _dated(kit)} == {before, mine}
    for svc in (other, kit.svc, other):
        now = sha(kit.cap / "capture.sqlite")
        out = ta.run(svc)
        if svc is other:
            assert "Give each its own. If not, remove or move away capture/capture.20" in out["errors"][0]
            assert out["errors"][0].endswith(".sqlite") and sha(kit.cap / "capture.sqlite") == now
    assert len(_dated(kit)) == 2
    # the owner removes one: that ends its alert, and nothing else does
    a.unlink()
    ta.run(other)
    assert said[-1] == ("over", R.ALERT + "capture/" + a.name) and len([x for x in said if x[0] == "over"]) == 1


def test_a_store_that_was_lost_or_emptied_does_not_replace_its_copy(kit, monkeypatch):
    for _ in range(40):
        kit.call()
    assert kit.run()["ok"]
    full = sha(kit.cap / "capture.sqlite")
    con = sqlite3.connect(kit.svc.capture.store.path)
    con.execute("DELETE FROM capture_records")
    con.commit()
    con.close()
    out = kit.run()
    assert out["ok"], out["errors"]
    assert [sha(x) for x in _dated(kit)] == [full] and rows(kit.cap / "capture.sqlite") == 0


def test_an_older_backup_of_the_store_does_not_replace_the_newer_copy(kit):
    path = kit.svc.capture.store.path
    R.facts(kit.svc.capture.store)
    con = sqlite3.connect(path)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    top = con.execute("SELECT seq FROM sqlite_sequence WHERE name='capture_records'").fetchone()[0]
    for _ in range(4):
        kit.call()
    assert kit.run()["ok"]
    newer = sha(kit.cap / "capture.sqlite")
    con.execute("DELETE FROM capture_records WHERE id>?", (top,))
    con.execute("UPDATE sqlite_sequence SET seq=? WHERE name='capture_records'", (top,))
    con.commit()
    con.close()
    assert kit.run()["ok"]
    assert [sha(x) for x in _dated(kit)] == [newer] and rows(kit.cap / "capture.sqlite") == 5


def test_rows_that_retention_removed_are_no_reason(kit):
    for _ in range(40):
        kit.call()
    assert kit.run()["ok"]
    con = sqlite3.connect(kit.svc.capture.store.path)
    con.execute("DELETE FROM capture_records WHERE id<=20")
    con.commit()
    con.close()
    assert kit.run()["ok"]
    _good(kit, 25)
    assert not _dated(kit)


def test_a_copy_without_a_note_is_this_routers_when_it_copied_here_before(kit, tmp_path):
    """As the version before left it."""
    assert kit.run()["ok"]
    _old_way(kit, 5)
    (kit.cap / "CAPTURE.json").unlink()
    _forget(kit)
    kit.call()
    assert kit.run()["ok"]                          # its last run says so
    _good(kit, 6)
    (kit.cap / "CAPTURE.json").unlink()
    kept = sha(kit.cap / "capture.sqlite")
    assert ta.run(_second(kit, tmp_path))["ok"]     # a new router cannot know whose it is
    assert [sha(x) for x in _dated(kit)] == [kept]


def test_another_router_may_copy_at_any_moment(tmp_path, monkeypatch):
    """The whole copy of one router between any two operations of the other: never without a whole one, and
    nothing that is there whole is lost but the copies each made before."""
    done, real = [], Share.count
    for at in range(1, 200):
        home = tmp_path / str(at)
        home.mkdir()
        with monkeypatch.context() as m:
            kit = Kit(home, m, "samba")
            other = _second(kit, home)
            when = ta.Smb.when
            m.setattr(ta.Smb, "when", lambda d, rel: when(d, rel) * 10_000)      # as if hours lay between two files
            assert kit.run()["ok"]
            kit.call()
            busy = []

            def count(share, path, what=""):
                real(share, path, what)
                if not busy and share.n == at:
                    busy.append(1)
                    share.at = 0
                    try:                           # not run(): one process has one lock, these are two
                        ta._archive_capture(other, ta.destination(other), other.capture.store, {"errors": []})
                        done.append(at)
                    except OSError as e:           # it found itself between two renames of the first: it says so
                        assert "renamed" in str(e) or "already" in str(e) or "other router" in str(e), e
            m.setattr(Share, "count", count)
            kit.share.n = 0
            kit.run()
            if not busy:                           # it has no more operations than that
                break
            all_ = [p for p in kit.cap.iterdir() if p.name.endswith((".sqlite", ".old", ".part")) and whole(p)]
            assert whole(kit.cap / "capture.sqlite") or whole(kit.waiting()), at
            assert {rows(p) for p in all_} >= {3} or done[-1:] != [at], (at, kit.files())
            m.setattr(Share, "count", real)
            for svc in (kit.svc, other):
                ta.run(svc)
                assert whole(kit.cap / "capture.sqlite"), at
    assert len(done) > 30, len(done)


@pytest.mark.parametrize("what", ["rename", "remove"])
def test_a_yes_that_did_nothing_is_an_error(tmp_path, monkeypatch, what):
    """A share that answers well to the n-th renaming or removing and did not do it."""
    for n in range(1, 9):
        home = tmp_path / str(n)
        home.mkdir()
        with monkeypatch.context() as m:
            kit = Kit(home, m, "samba")
            assert kit.run()["ok"]
            kit.call()
            left, real = [n], getattr(Share, what)

            def call(share, p, *a):
                if "capture" in p and "media" not in p:
                    left[0] -= 1
                    if left[0] == 0:
                        return None
                return real(share, p, *a)
            m.setattr(Share, what, call)
            out = kit.run()
            if left[0] > 0:
                break
            assert not out["ok"], (what, n)
            assert whole(kit.cap / "capture.sqlite") or whole(kit.waiting())
            assert kit.run()["ok"]
            _good(kit, 6)
    assert n > (3 if what == "rename" else 1)


def test_what_it_says_holds_no_address(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    kit = Kit(tmp_path, monkeypatch, "samba")
    roll = R.Rolling(kit.svc.db, ta.destination(kit.svc), "x", R.facts(kit.svc.capture.store))
    roll._save(parts=["capture/capture.sqlite.1.part"])
    monkeypatch.setattr(ta.Smb, "there", lambda d, rel: (_ for _ in ()).throw(OSError("lost \\\\192.0.2.9\\share")))
    roll.drop()
    assert "OSError" in caplog.text and "192.0.2.9" not in caplog.text


def test_a_half_copy_of_the_version_before_is_named_when_there_is_no_room(kit, monkeypatch):
    assert kit.run()["ok"]
    (kit.cap / "capture.sqlite.part").write_bytes(b"x" * 100)
    for cls in (ta.Folder, ta.Smb):
        monkeypatch.setattr(cls, "free", lambda d: 5)
    assert "capture.sqlite.part is" in kit.run()["errors"][0] and (kit.cap / "capture.sqlite.part").is_file()


def test_while_it_waits_for_the_owner_he_is_told_and_nothing_is_pruned(kit, tmp_path, monkeypatch):
    from foundry_router import storage, training_alerts
    low = [""]
    monkeypatch.setattr(storage, "low_now", lambda svc: low[0])
    assert kit.run()["ok"]
    other = _second(kit, tmp_path)
    for svc in (other, kit.svc, other):
        out = ta.run(svc)
    assert not out["ok"]
    told = []
    with monkeypatch.context() as m:
        m.setattr(training_alerts, "raise_", lambda svc, key, sev, title, text: told.append((key, text)))
        training_alerts.check(other)
    assert [x for k, x in told if k == "training:archive_failed" and "Two routers on one folder?" in x and "remove or move away" in x]
    con = sqlite3.connect(other.capture.store.path)
    con.execute("UPDATE capture_records SET ts=ts-90*86400")
    con.commit()
    con.close()
    for owner in (True, False):
        g = tv.Gate(other, owner=owner)
        assert g.mode == "archive" and g.capture(other.capture.store, 30) == 0 and "capture" in g.held
        assert g.sweep(other.capture.store)["state"] == "held"
    assert rows(other.capture.store.path) == 3
    # on a low disk what was read back from the archive leaves all the same, and it says so
    low[0] = "1.0 GB free"
    con = sqlite3.connect(other.capture.store.path)
    con.execute("UPDATE capture_records SET ts=? WHERE id>1", (time.time(),))
    con.commit()
    con.close()
    g = tv.Gate(other)
    assert g.capture(other.capture.store, 30) == 1 and rows(other.capture.store.path) == 2
    g.finish()
    said = [r["message"] for r in other.db.query("SELECT message FROM event_log WHERE source='training'")]
    assert sum("because the disk is low: 1.0 GB free" in t for t in said) == 1
    assert len([1 for ln in (kit.root / tv.MANIFEST).read_text().splitlines() if '"kind": "capture"' in ln]) == 1
    low[0] = ""
    con = sqlite3.connect(other.capture.store.path)
    con.execute("UPDATE capture_records SET ts=ts-90*86400")
    con.commit()
    con.close()
    assert tv.Gate(other).capture(other.capture.store, 30) == 0
    for x in _dated(kit):                           # the owner moves it away: on as ever
        x.rename(tmp_path / x.name)
    assert ta.run(other)["ok"] and R.waits(other.db, tv.remembered_id(other.db)) == ""
    assert tv.Gate(other).capture(other.capture.store, 30) == 2


@pytest.mark.parametrize("between", ["waits", "away"])
def test_a_run_that_only_waits_does_not_make_it_forget_its_own_copy(kit, monkeypatch, between):
    """After an update from the version before: that one left no note, only what its last run says."""
    assert kit.run()["ok"]
    _old_way(kit, 5)
    (kit.cap / "CAPTURE.json").unlink()
    _forget(kit)
    for _ in range(2):
        with monkeypatch.context() as m:
            if between == "waits":
                m.setattr(type(kit.svc.capture.store), "again_left", lambda s: 7)
                assert kit.run()["capture"]["bytes"] is None
            else:
                m.setattr(ta.Folder if kit.kind == "folder" else ta.Smb, "check", lambda d: "no answer")
                assert not kit.run()["ok"]
    kit.call()
    assert kit.run()["ok"]
    _good(kit, 6)
    assert not _dated(kit)


@pytest.mark.parametrize("note", [True, False])
def test_what_retention_put_into_the_archive_is_not_lost(kit, note):
    """More than half leaves the store, twice, each record read back from the archive's own pieces first."""
    for left in (20, 5):
        for _ in range(100):
            kit.call()
        out = kit.run()
        assert out["ok"], out["errors"]
        con = sqlite3.connect(kit.svc.capture.store.path)
        n = con.execute("SELECT COUNT(*) FROM capture_records").fetchone()[0]
        con.execute("UPDATE capture_records SET ts=ts-90*86400 WHERE id<=(SELECT MAX(id)-? FROM capture_records)", (left,))
        con.commit()
        con.close()
        assert tv.Gate(kit.svc).capture(kit.svc.capture.store, 30) == n - left
        if not note:                                # the one before is of a version that left none
            (kit.cap / "CAPTURE.json").unlink()
        out = kit.run()
        assert out["ok"] and not _dated(kit), out["errors"]
        _good(kit, left)
    # what leaves it without a copy in the archive is another matter
    for _ in range(300):
        kit.call()
    assert kit.run()["ok"]
    kit.svc.db.execute("DELETE FROM archive_segments WHERE kind='capture'")
    full = sha(kit.cap / "capture.sqlite")
    con = sqlite3.connect(kit.svc.capture.store.path)
    con.execute("DELETE FROM capture_records WHERE id<(SELECT MAX(id) FROM capture_records)")
    con.commit()
    con.close()
    assert kit.run()["ok"] and [sha(x) for x in _dated(kit)] == [full]


def test_a_break_right_before_the_dated_name_is_no_second_router(kit, tmp_path, monkeypatch):
    assert kit.run()["ok"]
    before = sha(kit.cap / "capture.sqlite")
    other = _second(kit, tmp_path)
    cls = ta.Folder if kit.kind == "folder" else ta.Smb
    with monkeypatch.context() as m:
        real = cls.move

        def move(d, a, b):
            if R.ASIDE.fullmatch(b.rsplit("/", 1)[1]):
                m.setattr(cls, "there", lambda d, rel: (_ for _ in ()).throw(OSError("lost")))    # and no answer since
                raise OSError("lost")
            return real(d, a, b)
        m.setattr(cls, "move", move)
        assert "lost" in ta.run(other)["errors"][0]
    assert not _dated(kit) and sha(kit.cap / "capture.sqlite") == before
    out = ta.run(other)
    assert out["ok"], out["errors"]
    assert [sha(x) for x in _dated(kit)] == [before] and rows(kit.cap / "capture.sqlite") == 3


def test_an_alert_that_was_not_raised_comes_at_the_next_run(kit, tmp_path, monkeypatch):
    from foundry_router import training_alerts
    assert kit.run()["ok"]
    other = _second(kit, tmp_path)
    with monkeypatch.context() as m:
        m.setattr(training_alerts, "raise_", lambda *a: (_ for _ in ()).throw(SystemExit("killed")))
        with pytest.raises(SystemExit):
            ta.run(other)
    said = _alerts(monkeypatch)
    for _ in range(2):
        assert ta.run(other)["ok"]
    assert said == [("raised", R.ALERT + "capture/" + _dated(kit)[0].name)]


def test_the_address_is_on_the_page_only(tmp_path, monkeypatch, caplog):
    """Not in the log, an event or an alert: where the share fails, whatever the library says of it."""
    from foundry_router import training_alerts
    caplog.set_level("DEBUG")
    kit = Kit(tmp_path, monkeypatch, "samba")
    assert ta.init(kit.svc)["where"] == "\\\\192.0.2.9\\share\\arc"
    told = []
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, sev, title, text: told.append(title + text))
    said = "[Errno 5] lost: '\\\\\\\\192.0.2.9\\\\share\\\\arc\\\\x' and \\\\192.0.2.9\\share\\arc\\y of 192.0.2.9:445"

    def lost(*a, **k):
        raise OSError(said)
    for where in ("check", "there", "move", "open_read", "write_text"):
        with monkeypatch.context() as m:
            m.setattr(ta.Smb, where, lost)
            out = kit.run()
            assert not out["ok"] and "the archive" in " ".join(out["errors"]), where
            training_alerts.check(kit.svc)
            con = sqlite3.connect(kit.svc.capture.store.path)
            con.execute("UPDATE capture_records SET ts=ts-90*86400")
            con.commit()
            con.close()
            g = tv.Gate(kit.svc)
            g.capture(kit.svc.capture.store, 30)
            g.finish()
    with monkeypatch.context() as m:
        m.setattr(ta.Smb, "check", lambda d: d.describe() + ": OSError: " + said)
        kit.run()
        training_alerts.check(kit.svc)
    events = " ".join(r["message"] for r in kit.svc.db.query("SELECT message FROM event_log"))
    assert "lost" in caplog.text and "lost" in events and told
    for text in (caplog.text, events, " ".join(told), json.dumps(ta.last(kit.svc)["errors"])):
        assert "192.0.2.9" not in text, text[max(0, text.find("192.0.2.9") - 200):][:400]


def test_only_the_address_goes():
    d = ta.Smb("nas", "share", "a", "u", "")
    for text, left in (("\\\\NAS\\share\\a\\x", "the archive\\x"), ("//x nas: no answer", "//x the archive: no answer"),
                       ("nas-2 and bananas", "nas-2 and bananas"), ("", "")):
        assert ta.no_address(d, text) == left
    assert ta.no_address(ta.Folder("C:/arc"), "C:/arc/x") == "C:/arc/x" and ta.no_address(None, "x") == "x"


def test_the_error_is_never_cut_off():
    d = type("D", (), {"there": lambda s, r: 5, "when": lambda s, r: 1.0})()
    db = type("Db", (), {"kv_get": lambda s, k: "", "kv_set": lambda s, k, v: None, "execute": lambda s, *a: None,
                         "query_one": lambda s, *a: None})()
    roll = R.Rolling(db, d, "x", {"store": "a" * 32, "rows": 0, "top": 0, "bytes": 0})
    roll.st["aside"] = [{"name": "capture/capture.2027-01-01.abcd.sqlite", "at": time.time()}]
    for was in ({"store": "b"}, {"store": "a" * 32, "top": 99_999_999, "rows": 1}, {"store": "a" * 32, "top": 0, "rows": 99_999_999}):
        roll.saw = None
        roll._is_now = lambda w=was: w
        with pytest.raises(OSError) as e:
            roll.may()
        assert len(str(e.value)) <= 200, str(e.value)
