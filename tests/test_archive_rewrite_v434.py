"""Older files of the training archive cleaned again by the button: at every moment the older or the new
file is there whole and listed, wherever it breaks off; what the router's index covers stays covered; and
nothing begins by itself."""
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from foundry_router import archive_rewrite as W, training_archive as ta, training_lock, training_prep
from foundry_router import training_vault as tv
from foundry_training.redact import RULES
from tests.test_training_archive import FakeSmb, _init, _svc

SECRET, KNOWN = "Ab3xQ9zK7mP2vT5w", "Kn0wn-s3cret-of-mine-77"
MAN = "MANIFEST.jsonl"


class Gone(Exception):
    """The connection is lost."""


class Share(FakeSmb):
    """A made-up share that stops answering at the n-th operation; what is being written then is left half written."""
    def __init__(self, root, no_replace):
        super().__init__(root, samba=no_replace)
        self.at = self.n = 0
        self.dead = False
        self.log = []

    def count(self, what, path):
        if self.dead:
            raise Gone("no answer")
        self.n += 1
        self.log.append((what, path))
        if self.at and self.n >= self.at:
            self.dead = True
            raise Gone(f"lost at {what}")

    def open_file(self, p, mode="rb"):
        try:
            self.count("open " + mode, p)
        except Gone:
            if mode != "rb" and self.n == self.at:
                with open(self._local(p), mode) as f:
                    f.write(b'{"half')
            raise
        return super().open_file(p, mode)


def _counted(name):
    def call(self, p, *a, **k):
        self.count(name, p)
        return getattr(FakeSmb, name)(self, p, *a, **k)
    return call


for _name in ("makedirs", "listdir", "replace", "rename", "remove", "stat"):
    setattr(Share, _name, _counted(_name))


def row(i, text):
    return {"table": "capture_records", "row": {"id": i, "record_uid": f"u{i}", "body": text, "n": i}}


class Kit:
    """A router and an archive with five older files: two with something in them, a table, a media job with its
    file, and one with nothing to take out."""
    def __init__(self, tmp_path, monkeypatch, kind):
        self.kind, self.mp = kind, monkeypatch
        self.root = tmp_path / "nas" / "share" / "arc"
        self.root.mkdir(parents=True)
        cfg = dict(archive_prepared=False, archive_datasets=False, archive_capture=False, archive_hours=0, prep_hours=0)
        if kind == "folder":
            self.svc, self.cfg = _svc(tmp_path, str(self.root), **cfg)
            self.n = self.at = 0
            self.dead = False
            self._folder()
        else:
            self.share = Share(tmp_path / "nas", kind == "samba")
            self.svc, self.cfg = _svc(tmp_path, archive_type="smb", archive_smb_server="192.0.2.9", archive_smb_share="share",
                                      archive_smb_path="arc", archive_smb_user="u", **cfg)
            real = ta.Smb.__init__
            monkeypatch.setattr(ta.Smb, "__init__", lambda s, *a, **k: real(s, *a, client=self.share, **k))
        self.secrets = {KNOWN}
        self.svc.capture.secrets_fn = lambda: set(self.secrets)
        _init(self.svc)
        self.d = ta.destination(self.svc)
        self.aid = tv.current_id(self.d, self.svc.db)[0]
        self.vault = tv.Vault(self.d, self.svc.db, tv.tmp_dir(self.svc), self.aid)
        pic = tmp_path / "a.png"
        pic.write_bytes(b"png")
        self.add("capture", [row(1, f"password={SECRET} x"), row(2, "nothing here and all quiet there"), row(3, f"say {KNOWN} now")])
        self.add("capture", [row(4, json.dumps({"a": f"token={SECRET}", "b": [1, 2.50]})), {"table": "capture_records", "row": {"id": 5, "body": KNOWN}}])
        self.add("capture", [row(6, "all is well"), row(7, "here too")])
        self.add("router-tool_call_log", [{"table": "tool_call_log", "rowid": i, "row": {"arguments": f"{KNOWN} {i}", KNOWN: 1}} for i in (4, 5, 9)], ids=[4, 5, 9])
        self.add("media", [{"table": "media_jobs", "row": {"id": "job-1", "params": f"password={SECRET}"}, "files": ["job-1/a.png"]}], files=[(pic, "job-1/a.png")])
        self.count, self.again, self.back = 5, 4, 0
        self.old = {s["path"]: self.read(s["path"]) for s in self.segs()}
        self.covered = self.what_is_covered()

    def more(self, n):
        """Two older files more, and a press that is the first one again; what was there before is done."""
        before = {s["path"] for s in self.segs()}
        self.add("capture", [row(100 + n, f"password={SECRET} {n}"), row(1100 + n, f"say {KNOWN} now")])
        self.add("router-tool_call_log", [{"table": "tool_call_log", "rowid": 100 + n, "row": {"arguments": f"{KNOWN} {n}"}}], ids=[100 + n])
        self.count, self.again = self.count + 2, 2
        self.old = {s["path"]: self.read(s["path"]) for s in self.segs() if s["path"] not in before}
        self.covered = self.what_is_covered()
        W._keep(self.svc.db, self.aid, first_done=False)

    def add(self, kind, rows, ids=None, files=(), vault=None):
        lines = [tv.line_of(r) for r in rows]
        keys = [r["row"].get("record_uid") or "row:" + tv._sha(ln) for r, ln in zip(rows, lines)] if kind == "capture" else \
            [r["row"]["id"] for r in rows] if kind == "media" else None
        return (vault or self.vault).write_segment(kind, lines, ids=ids or ([r["row"]["id"] for r in rows] if kind == "capture" else None),
                                                   keys=keys, files=files)

    def what_is_covered(self):
        v, keys = self.vault, [r["key"] for r in self.svc.db.query("SELECT key FROM archive_keys")]
        return (sorted(v.covered("capture", range(3000))), sorted(v.covered("router-tool_call_log", range(3000))),
                sorted(v.covered_keys("capture", keys)), sorted(v.covered_keys("media", keys)))

    def _folder(self):
        def count(name, real):
            def call(d, *a, **k):
                if self.dead:
                    raise Gone("no answer")
                self.n += 1
                if self.at and self.n >= self.at:
                    self.dead = True
                    if name in ("write_file", "append_text"):
                        with open(self.root / (a[1] if name == "write_file" else a[0]), "ab") as f:
                            f.write(b'{"half')
                    raise Gone(f"lost at {name}")
                return real(d, *a, **k)
            return call
        for name in ("there", "take_away", "move", "sync", "open_read", "write_file", "append_text", "exists"):
            self.mp.setattr(ta.Folder, name, count(name, getattr(ta.Folder, name)))

    def breaks_at(self, n):
        o = self if self.kind == "folder" else self.share
        o.n, o.at, o.dead = 0, n, False

    def ops(self):
        return (self if self.kind == "folder" else self.share).n

    def segs(self):
        return [s for s in tv.index_rows(self.svc.db) if s["path"].startswith("raw/")]

    def read(self, path):
        return gzip.decompress((self.root / path).read_bytes()).decode().splitlines()

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in (self.root / "raw").rglob("*") if p.is_file())

    def manifest(self):
        out = []
        for ln in (self.root / MAN).read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out

    def go(self, what):
        return W.run(self.svc, what)

    def st(self):
        return W.status(self.svc)

    def always(self, at=""):
        """Every older file: itself or a new one is whole and in the MANIFEST, with all of its lines."""
        man = self.manifest()
        for old, lines in self.old.items():
            good, name = [], old
            while name:
                p, e = self.root / name, next((m for m in man if m.get("path") == name), None)
                if e and p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == e["sha256"]:
                    good.append(name)
                    assert len(self.read(name)) == len(lines)
                name = next((m["path"] for m in man if m.get("replaces") == name), None)
            assert good, (at, old)
        assert len(self.segs()) == self.count and self.what_is_covered() == self.covered, at

    def finished(self, r="r2", back=False):
        """All is as after a run without trouble. After a database was put back (`back`) a file whose name only
        that one knew is left, and never one that is listed."""
        r = r"r\d" if back else r
        now = [s for s in self.segs() if re.sub(rf"\.{r}\.", ".", s["path"]) in self.old]
        text = "\n".join(ln for s in now for ln in self.read(s["path"]))
        names = {s["path"] for s in now}
        assert SECRET not in text and KNOWN not in text and text.count("[REDACTED:") >= 3
        extra = {f for f in self.files() if ".files/" not in f} ^ {s["path"] for s in self.segs()}
        listed = {m.get("path") for m in self.manifest()}
        assert not extra or back and not extra & listed and len(extra) <= self.back, extra
        assert len(now) == len(self.old) and sum(bool(re.search(rf"\.{r}\.", p)) for p in names) == self.again
        for s in now:
            p = self.root / s["path"]
            assert (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size, len(self.read(s["path"]))) == (s["sha256"], s["bytes"], s["rows"])
        gone = {m["removed"]: m["replaced_by"] for m in self.manifest() if m.get("removed") in self.old}
        assert set(gone) == set(self.old) - names and set(gone.values()) <= names
        self.always()
        st = self.st()
        assert not (st["found"] or st["beside"] or st["broken"] or st["left"]), st


@pytest.fixture(params=["samba", "smb", "folder"])
def kit(tmp_path, monkeypatch, request):
    yield Kit(tmp_path, monkeypatch, request.param)
    training_lock.release(W.NAME)


@pytest.fixture()
def one(tmp_path, monkeypatch):
    yield Kit(tmp_path, monkeypatch, "samba")
    training_lock.release(W.NAME)


def _all(kit, back=False):
    """The passes from the first press to the end, as the page offers them."""
    for _ in range(4):
        st = kit.st()
        if st["to_look"] and not st["broken"]:
            out = kit.go("look")
        elif st["found"] or st["beside"] or st["broken"]:
            out = kit.go("write")
        else:
            break
        assert not out["error"], out
    kit.finished(back=back)


def test_looking_through_them_counts_and_changes_nothing(kit):
    before = {f: (kit.root / f).read_bytes() for f in kit.files() + [MAN]}
    out = kit.go("look")
    assert not out["error"] and out["n"] == 5
    st = kit.st()
    assert (st["files"], st["looked"], st["to_look"], st["found"], st["doubts"]) == (5, 5, 0, 4, 0)
    assert ["known-secret", "arguments", 3] in st["kinds"] and sum(n for *_, n in st["kinds"]) == 11
    assert ["known-secret", "the name of a field", 3] in st["kinds"] and SECRET not in json.dumps(st) and KNOWN not in json.dumps(st)
    assert before == {f: (kit.root / f).read_bytes() for f in kit.files() + [MAN]}
    assert training_lock.holder() == "" and not W.running()


def test_the_first_ten_then_the_rest(kit, monkeypatch):
    monkeypatch.setattr(W, "FIRST", 2)
    kit.go("look")
    out = kit.go("write")
    assert not out["error"] and "first files are written (2)" in out["ended"]
    st = kit.st()
    assert (st["beside"], st["found"], st["done"], st["to_look"]) == (2, 2, 0, 0)
    assert all((kit.root / p).is_file() for p in kit.old)       # nothing was removed
    kit.always()
    out = kit.go("write")
    assert not out["error"] and not out["ended"] and out["n"] == 2
    kit.finished()
    new = {m["path"]: m for m in kit.manifest() if m.get("replaces")}
    for p, m in new.items():
        was = next(x for x in kit.manifest() if x.get("path") == m["replaces"])
        assert (m["created"], m.get("files"), m["rows"], m.get("keys")) == (was["created"], was.get("files"), was["rows"], was.get("keys"))
        assert m["replaces_sha256"] == was["sha256"] and m["rules"] == RULES
    job = next(s for s in kit.segs() if s["kind"] == "media")
    assert all((kit.root / f["path"]).is_file() for f in json.loads(job["extra"])["files"])


def test_the_older_ones_can_be_removed_alone(kit, monkeypatch):
    monkeypatch.setattr(W, "FIRST", 2)
    kit.go("look")
    kit.go("write")
    out = kit.go("remove")
    assert not out["error"] and out["n"] == 2 and kit.st()["beside"] == 0 and kit.st()["found"] == 2
    kit.always()
    _all(kit)


def test_only_the_lines_with_something_in_them_change(one):
    _all(one)
    for s in one.segs():
        old = next((m["replaces"] for m in one.manifest() if m.get("path") == s["path"] and m.get("replaces")), s["path"])
        for a, b in zip(one.old[old], one.read(s["path"])):
            assert (a == b) == (SECRET not in a and KNOWN not in a)
    texts = [json.loads(ln)["row"].get("body") for s in one.segs() if s["kind"] == "capture" for ln in one.read(s["path"])]
    assert '{"a": "token=[REDACTED:secret]", "b": [1, 2.50]}' in texts or '{"a": "token=[REDACTED:secret]", "b": [1, 2.5]}' in texts


def _break(kit, what, at):
    kit.breaks_at(at)
    out = kit.go(what)
    kit.breaks_at(0)
    return out


def _snap(kit):
    return {t: kit.svc.db.query(f"SELECT * FROM {t}") for t in ("archive_segments", "archive_keys", "archive_rewrite")}


def _put_back(kit, snap):
    """The router's database from before."""
    for t, rows in snap.items():
        kit.svc.db.execute(f"DELETE FROM {t}")
        for r in rows:
            kit.svc.db.execute(f"INSERT INTO {t} ({', '.join(r)}) VALUES ({','.join('?' * len(r))})", tuple(r.values()))


@pytest.mark.parametrize("kind, step, back", [("samba", 1, False), ("folder", 2, False), ("samba", 3, True)])
def test_it_may_break_off_at_any_operation(tmp_path, monkeypatch, kind, step, back):
    """Every one in turn: one file that stays beside its new one, then the rest. With `back` the router's
    database is the one from before the first press."""
    kit = Kit(tmp_path, monkeypatch, kind)
    monkeypatch.setattr(W, "FIRST", 1)
    monkeypatch.setattr(W.hashlib, "scrypt", lambda b, salt, **k: hashlib.sha256(salt + b).digest()[:2])    # it is slow on purpose
    _all(kit)
    for press in (1, 2):
        for at in range(1, 200, step):
            kit.more(1000 * (press - 1) + at)
            kit.go("look")
            snap = _snap(kit)
            if press == 2:
                assert not kit.go("write")["error"]
            out = _break(kit, "write", at)
            if not out["error"]:
                _all(kit, back)
                break
            kit.always((press, at))
            if back:
                _put_back(kit, snap)
                kit.back += 1
            _all(kit, back)
        assert at > 20, (press, at)


def test_it_may_break_off_again_and_again(kit):
    kit.go("look")
    for n in range(3, 60, 4):
        _break(kit, "write", n)
        kit.always(n)
        _break(kit, "look", n + 1)
        kit.always(n)
    _all(kit)


def _clean(kit, more=()):
    """Every older file is gone, one whole new one is listed for it, and no secret is left in any."""
    st = kit.st()
    assert not (st["found"] or st["beside"] or st["broken"] or st["left"] or st["to_look"]), st
    kit.always()
    text = "\n".join(ln for s in kit.segs() for ln in kit.read(s["path"]))
    assert not [s for s in (SECRET, KNOWN, *more) if s in text]
    assert {f for f in kit.files() if ".files/" not in f} == {s["path"] for s in kit.segs()}


@pytest.mark.parametrize("press", ["write", "remove"])
def test_a_secret_added_after_the_first_files_lets_it_go_on(kit, press):
    kit.go("look")
    assert "(4)" in kit.go("write")["ended"]
    kit.secrets.add("nothing here")                        # it stands in one of the new files, too
    kit.go("look")
    assert (kit.st()["found"], kit.st()["beside"]) == (1, 4)
    for op in (press, "write"):
        out = kit.go(op)
        assert not out["error"], out
    _clean(kit, ["nothing here"])


@pytest.mark.parametrize("when", ["before", "between", "broken off"])
def test_a_database_from_before_two_cleanings_finds_the_newest_file(kit, when):
    kit.go("look")
    snap = _snap(kit)
    if when == "broken off":                               # the first new file was being written then
        path = next(s["path"] for s in kit.segs() if SECRET in "".join(kit.read(s["path"])))
        row = next(r for r in snap["archive_rewrite"] if r["path"] == path)
        row.update(state="writing", part=path + ".x.part", new_path=path.replace(".jsonl.gz", ".r2.jsonl.gz"), new_sha="0", new_bytes=1)
    _all(kit)
    if when == "between":
        snap = _snap(kit)
    for text in ("nothing here", "all quiet there"):       # once more, and once more
        kit.secrets.add(text)
        kit.go("look")
        for _ in range(2):
            assert not kit.go("write")["error"]
    newest = {s["path"] for s in kit.segs()}
    _put_back(kit, snap)
    for _ in range(3):
        for op in ("look", "write"):
            out = kit.go(op)
            assert not out["error"], out
    assert {s["path"] for s in kit.segs()} == newest and [p for p in newest if ".r4." in p]
    _clean(kit, ["nothing here", "all quiet there"])


def test_the_first_files_are_the_first_until_there_are_some(one, monkeypatch):
    """A first press that wrote nothing shows nothing: the next one is the first again, and stops for the owner."""
    monkeypatch.setattr(W, "FIRST", 2)
    one.go("look")
    with monkeypatch.context() as m:
        m.setattr(ta.Smb, "write_file", lambda *a, **k: (_ for _ in ()).throw(OSError("lost")))
        assert one.go("write")["error"]
    one.secrets.add("an0ther-s3cret")
    out = one.go("write")                                  # finishes what broke off; the rest is to be looked at again
    assert not out["error"] and out["ended"] == "no file was written again" and not one.st()["first_done"]
    one.go("look")
    out = one.go("write")
    assert "(2)" in out["ended"] and one.st()["beside"] == 2 and set(one.old) <= set(one.files())
    # more of them kept than the first press writes: it writes none
    W._keep(one.svc.db, one.aid, first_done=False)
    monkeypatch.setattr(W, "FIRST", 1)
    assert one.go("write")["n"] == 0 and one.st()["beside"] == 2 and one.st()["found"] == 2
    _all(one)


def test_no_row_stays_on_the_router(kit, monkeypatch):
    """What a pass works with is as the archive has it, with all that is in it: it goes after each file and at every end."""
    home = tv.tmp_dir(kit.svc) / W.NAME
    here, worked, real = lambda: [p.name for p in home.glob("*")], [], W.Pass._through

    def through(p, *a):
        got = real(p, *a)
        worked.append(sorted(here()))
        return got
    monkeypatch.setattr(W.Pass, "_through", through)
    acquire, between = training_lock.acquire, []
    monkeypatch.setattr(training_lock, "acquire", lambda name: between.append(here()) or acquire(name))
    for op in ("look", "write", "write"):
        assert not kit.go(op)["error"] and here() == []
    assert ["old.jsonl.gz"] in worked and ["new.jsonl.gz", "old.jsonl.gz"] in worked and not any(between)
    kit.more(1)
    kit.go("look")
    _break(kit, "write", 15)
    assert here() == []
    with monkeypatch.context() as m:                       # its beginning fails
        (home / "old.jsonl.gz").write_bytes(b"x")
        m.setattr(tv, "waits", lambda svc: "locked")
        assert kit.go("look")["error"] == "locked" and here() == []
    (home / "old.jsonl.gz").write_bytes(b"x")              # the router was killed: the nightly copy sees to it
    ta.run(kit.svc)
    assert here() == []


def test_the_address_of_the_share_is_in_none_of_its_errors(one, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    path = "\\\\192.0.2.9\\share\\arc\\raw"

    def lost(*a, **k):
        raise OSError(f"lost {path} of 192.0.2.9")
    said = []
    for where, what in (("check", lambda d: f"{path}: OSError"), ("check", lost), ("there", lost)):
        with monkeypatch.context() as m:
            m.setattr(ta.Smb, where, what)
            said.append(one.go("look")["error"])
    one.go("look")
    with monkeypatch.context() as m:
        m.setattr(ta.Smb, "write_file", lost)
        said.append(one.go("write")["error"])
    assert all("the archive\\raw" in s or "the archive:" in s for s in said), said
    events = " ".join(r["message"] for r in one.svc.db.query("SELECT message FROM event_log WHERE source='training'"))
    assert "it ended" in events and "lost" in caplog.text
    for text in (*said, events, caplog.text, json.dumps(one.st()), one.svc.db.kv_get(W.KV + one.aid)):
        assert "192.0.2.9" not in text, text[:600]


def test_it_says_how_long_before_the_first_press(one):
    """For a GB unpacked 6 to 9 minutes to look and 7 to 10 to write, five times what the archive holds; then as measured."""
    st = one.st()
    gb = st["bytes"] * 5 / 1e9
    assert not st["rate"] and st["seconds_look"] == pytest.approx([gb * 360, gb * 540]) and st["seconds_write"] == [0, 0]
    one.go("look")
    W._keep(one.svc.db, one.aid, rate=0)
    st = one.st()
    gb = st["found_bytes"] * 5 / 1e9
    assert st["seconds_look"] == [0, 0] and st["seconds_write"] == pytest.approx([gb * 420, gb * 600])
    W._keep(one.svc.db, one.aid, rate=10)
    assert one.st()["seconds_write"] == pytest.approx([st["found_bytes"] / 10 * 7 / 6] * 2)


def test_a_new_file_that_reads_differently_is_never_listed(kit, monkeypatch):
    kit.go("look")
    real = (ta.Folder if kit.kind == "folder" else ta.Smb).write_file

    def damaged(d, local, rel, **k):
        n = real(d, local, rel, **k)
        b = (kit.root / rel).read_bytes()
        (kit.root / rel).write_bytes(b[:-9] + b"x" + b[-8:])
        return n
    with monkeypatch.context() as m:
        m.setattr(ta.Folder if kit.kind == "folder" else ta.Smb, "write_file", damaged)
        out = kit.go("write")
    assert "the file before stays" in out["error"] and not [m for m in kit.manifest() if m.get("replaces")]
    kit.always()
    _all(kit)


def test_an_older_file_stays_when_the_new_one_went_bad(kit):
    kit.go("look")
    kit.go("write")
    new = [m for m in kit.manifest() if m.get("replaces")]
    for m in new:
        b = (kit.root / m["path"]).read_bytes()
        (kit.root / m["path"]).write_bytes(b[:-9] + b"x" + b[-8:])
    for press in ("write", "remove"):
        out = kit.go(press)
        assert "stays" in out["error"]
        assert all((kit.root / p).is_file() for p in kit.old)
    for m in new:                                          # no longer in the MANIFEST: the same
        (kit.root / m["path"]).unlink()
    assert kit.go("remove")["error"] and all((kit.root / p).is_file() for p in kit.old)


def test_an_older_file_that_is_damaged_is_left_and_named(one):
    bad = next(s["path"] for s in one.segs() if s["kind"] == "media")
    was = (one.root / bad).read_bytes()
    (one.root / bad).write_bytes(was[:-4])
    out = one.go("look")
    assert not out["error"] and out["n"] == 5 and bad in out["notes"][0]
    assert [x["path"] for x in one.st()["left"]] == [bad] and one.st()["found"] == 3
    assert one.st()["to_look"] == 0 and W.why_not(one.svc, "write") == ""      # the others do not wait for it
    for _ in range(2):
        assert not one.go("write")["error"]
    assert (one.root / bad).read_bytes() == was[:-4]
    (one.root / bad).write_bytes(was)                       # put back by the owner: the next look reads it again
    assert not one.go("look")["error"] and not one.st()["left"] and one.st()["found"] == 1


def test_a_full_disk_on_the_router_ends_it_and_blames_no_file(one, monkeypatch):
    one.go("look")

    def full(f, b):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(gzip.GzipFile, "write", full)
        out = one.go("write")
    assert "No space left" in out["error"] and not one.st()["left"]
    one.always()
    _all(one)


def test_an_archive_that_is_no_longer_there_loses_nothing(one, monkeypatch):
    one.go("look")
    marker, real = one.root / ".foundry-archive.json", tv.read_back

    def meanwhile(*a, **k):
        got = real(*a, **k)
        if marker.is_file():
            marker.rename(marker.with_name("away"))
        return got
    with monkeypatch.context() as m:
        m.setattr(tv, "read_back", meanwhile)
        out = one.go("write")
    assert "nothing was removed" in out["error"] and set(one.old) <= set(one.files())
    marker.with_name("away").rename(marker)
    marker.write_text(json.dumps({"id": "another"}))
    assert "another archive" in one.go("look")["error"]
    marker.write_text(json.dumps({"id": one.aid}))
    _all(one)


def test_a_name_that_is_taken_is_left(one):
    one.go("look")
    taken = [p.replace(".jsonl.gz", ".r2.jsonl.gz") for p in one.old]
    for p in taken:
        (one.root / p).write_bytes(b"somebody else's")
    while one.st()["found"] or one.st()["beside"]:
        out = one.go("write")
        assert not out["error"]
    for p in taken:
        assert (one.root / p).read_bytes() == b"somebody else's"
        (one.root / p).unlink()
    one.finished("r3")


def test_a_line_in_doubt_loses_known_secrets_only(one, monkeypatch):
    from foundry_router.archive_compare import Compare
    real = Compare.doubt
    monkeypatch.setattr(Compare, "doubt", lambda s, a, b: "in doubt" if "REDACTED:secret" in b else real(s, a, b))
    one.go("look")
    st = one.st()
    assert st["doubts"] == 3 and len(st["doubtful"]) == 3 and st["found"] == 3
    for _ in range(3):
        assert not one.go("write")["error"]
    st = one.st()
    assert (st["doubts"], st["found"], st["beside"], st["to_look"]) == (3, 0, 0, 0)
    text = "\n".join(ln for s in one.segs() for ln in one.read(s["path"]))
    assert KNOWN not in text and text.count(SECRET) == 3


def test_a_line_that_foundry_did_not_write_stays_as_it_is(one):
    lines = ['{"b": 1, "a": "password=%s"}' % SECRET, "not JSON", tv.line_of({"a": 1})]
    path = one.vault.write_segment("router-other", lines)["path"]
    one.go("look")
    assert {"path": path, "lines": [1, 2]} in one.st()["doubtful"]
    one.go("write")
    one.go("write")
    assert one.read(path) == lines


def test_another_list_of_secrets_ends_it_and_asks_for_a_new_look(one, monkeypatch):
    one.go("look")
    assert one.st()["to_look"] == 0
    one.secrets.add("all is well")
    st = one.st()
    assert st["to_look"] == 5 and "look through the older files first" in W.why_not(one.svc, "write")
    real, n = W.Pass.one, [0]

    def change(p, seg):
        n[0] += 1
        one.secrets.add(f"an0ther-s3cret-{n[0]}")
        monkeypatch.setattr(p.blank, "valid", lambda: False)
        return real(p, seg)
    one.go("look")
    with monkeypatch.context() as m:
        m.setattr(W.Pass, "one", change)
        out = one.go("write")
    assert "look through the older files once more" in out["error"] and len(one.files()) == 6
    one.go("look")
    assert one.st()["found"] == 5


def test_the_number_of_the_list_outlives_a_restart_and_holds_no_secret(one):
    a = W.list_number(one.svc.db, {"x1", "y2"})
    assert W.list_number(one.svc.db, {"y2", "x1"}) == a
    assert W.list_number(one.svc.db, {"y2"})["no"] == a["no"] + 1
    kept = one.svc.db.kv_get(W.LIST_KV)
    assert len(json.loads(kept)["hash"]) == 4 and "y2" not in kept


def test_what_was_written_with_todays_rules_is_not_looked_at(one, monkeypatch):
    one.st()
    v = tv.Vault(one.d, one.svc.db, tv.tmp_dir(one.svc), one.aid, redact=tv.redactor(one.svc))
    got = one.add("capture", [row(11, "new")], vault=v)
    assert got["rules"] == RULES and "rules" not in json.loads(one.segs()[0]["extra"])
    assert one.st()["to_look"] == 6                # the list is not old enough to be sure
    monkeypatch.setattr(W, "SETTLED", -1)
    assert one.st()["to_look"] == 5


def test_files_of_another_router_are_only_counted(one):
    with open(one.root / MAN, "a", encoding="utf-8") as f:
        f.write(json.dumps({"path": "raw/capture/2020/01/other.jsonl.gz", "bytes": 7, "archive_id": one.aid}) + "\n")
    one.go("look")
    assert one.st()["unknown"] == {"files": 1, "bytes": 7}


def test_who_is_due_goes_first_and_never_beside_it(one, monkeypatch):
    holders, built = [], []
    monkeypatch.setattr(ta, "due", lambda svc, now=None: True)
    monkeypatch.setattr(ta, "run", lambda svc: holders.append(training_lock.holder()))
    monkeypatch.setattr(training_prep, "plan", lambda svc, now=None: {"go": True, "build": True})
    monkeypatch.setattr(training_prep, "start", lambda svc, build: built.append(training_lock.holder()))
    real, asked = W.Pass._fetch, []

    def fetch(p, seg):
        assert training_lock.holder() == W.NAME
        if not asked:
            asked.append(1)
            W.ask_copy()
        return real(p, seg)
    monkeypatch.setattr(W.Pass, "_fetch", fetch)
    one.go("look")
    assert holders == ["", ""] and built == [""]           # once by the clock, once by hand, once the dataset


def test_it_waits_for_the_lock_and_stops_when_asked(one, monkeypatch):
    training_lock.acquire("prep")
    slept = []

    def sleep(s):
        if s == 1.0:
            slept.append(W._state["phase"])
            W._state["state"] = "running"
            W.stop() if len(slept) > 2 else None
    monkeypatch.setattr(W.time, "sleep", sleep)
    try:
        out = one.go("look")
    finally:
        training_lock.release("prep")
    assert out["ended"] == "stopped by you" and out["n"] == 0 and "a dataset is being built" in slept[0]
    assert not one.go("look")["ended"]                      # the stop is over


def test_an_update_does_not_wait_and_ends_it(one, monkeypatch):
    from foundry_router import self_update
    training_lock.acquire(W.NAME)
    svc = one.svc
    assert not [x for x in self_update.busy(svc)["other"] if "training data" in x]
    training_lock.release(W.NAME)
    training_lock.acquire("archive")
    assert [x for x in self_update.busy(svc)["other"] if "training data" in x]
    training_lock.release("archive")
    src = Path(self_update.__file__).read_text(encoding="utf-8")
    at = src.index('archive_rewrite.stop("an update of the router began")')
    assert src.index("def _start(") < src.index("if not is_gap(b) and not anyway", src.index("def _start(")) < at < src.index("box.ask(_data()")
    real = W.Pass._fetch

    def fetch(p, seg):
        W.stop("an update of the router began")
        return real(p, seg)
    monkeypatch.setattr(W.Pass, "_fetch", fetch)
    out = one.go("look")
    assert (out["n"], out["ended"]) == (1, "an update of the router began")


def test_it_does_not_begin_when_something_is_missing(one, monkeypatch):
    assert "look through" in W.why_not(one.svc, "write") and "no older file" in W.why_not(one.svc, "remove")
    with monkeypatch.context() as m:
        m.setattr(tv, "waits", lambda svc: "the secret store is locked")
        assert W.start(one.svc, "look") == {"error": "the secret store is locked"}
        assert "locked" in one.go("look")["error"]
    with monkeypatch.context() as m:
        m.setattr(W.shutil, "disk_usage", lambda p: type("U", (), {"free": 5})())
        assert "too little room on the router" in one.go("look")["error"]
    one.go("look")
    with monkeypatch.context() as m:
        m.setattr(FakeSmb, "stat_volume", lambda s, p: type("U", (), {"caller_available_size": 5})())
        assert "too little room on the archive" in one.go("write")["error"]
    one.always()
    assert set(one.files()) == set(one.old) | {f for f in one.files() if ".files/" in f}


def test_only_the_button_begins_it():
    home = Path(W.__file__).parent
    found = {}
    for p in home.rglob("*.py"):
        s = p.read_text(encoding="utf-8")
        for m in re.finditer(r"archive_rewrite\.(start|run|Pass)\b", s):
            found.setdefault(p.name, []).append(m[1])
    assert found == {"routes.py": ["start"]}


URL = "/admin/api/training/archive/rewrite"


def test_the_route(client, monkeypatch):
    svc = client.app.state.services
    assert client.post(URL, json={"op": "look"}).status_code == 409           # no archive is set
    assert client.post(URL, json={"op": "other"}).status_code == 409 and client.post(URL, json=[]).status_code == 409
    assert client.post(URL, json={"op": "stop"}).json() == {"ok": True, "stopping": False}
    asked = []
    monkeypatch.setattr(W, "start", lambda s, op: asked.append(op) or {"ok": True})
    for op in ("look", "write", "remove"):
        assert client.post(URL, json={"op": op}).json() == {"ok": True}
    assert asked == ["look", "write", "remove"]
    said = [r["message"] for r in svc.db.query("SELECT message FROM event_log WHERE source='training'")]
    assert sum("was asked for" in s for s in said) == 3
    got = client.get("/admin/api/training").json()["archive"]["rewrite"]
    assert got["run"]["state"] == "idle" and got["files"] == 0


def test_copy_now_is_made_before_the_next_file(client, monkeypatch, tmp_path):
    svc = client.app.state.services
    monkeypatch.setattr(ta, "destination", lambda s: ta.Folder(str(tmp_path)))
    started = []
    monkeypatch.setattr(ta, "start", lambda s: started.append(1) or {})
    monkeypatch.setitem(W._state, "state", "running")
    r = client.post("/admin/api/training/archive", json={})
    assert r.status_code == 200 and "before the next one" in r.json()["waits"] and not started and W._copy["asked"]
    W._copy["asked"] = False
    monkeypatch.setitem(W._state, "state", "idle")
    assert "run" in client.post("/admin/api/training/archive", json={}).json() and started


def test_a_chat_cannot_press_it_and_a_limited_key_neither():
    from foundry_router import chat_router_tools as T, client_auth
    assert any(rx.search(URL) for rx, _ in T.WRITE_DENY) and T.FULL_ADMIN_KEEP.search(URL)
    assert not any(rx.match(URL) for rx in T._ALLOWED)
    key = {"scopes": ["admin"], "projects": ["p"]}
    assert client_auth.limited_refusal(key, "POST", URL) and not client_auth.limited_refusal({"scopes": ["admin"]}, "POST", URL)


def test_it_takes_its_time(one, monkeypatch):
    """As long as it worked it rests."""
    rests = []
    monkeypatch.setattr(W.time, "sleep", lambda s: rests.append(s))
    real = W.Pass._line

    def slow(p, old):
        t = time.perf_counter()
        while time.perf_counter() - t < 0.06:
            pass
        return real(p, old)
    monkeypatch.setattr(W.Pass, "_line", slow)
    one.go("look")
    assert sum(rests) >= 0.06 * 8


def _page(tmp_path, **o):
    """The part of the Archive card for the older files, as the page writes it."""
    page = (Path(W.__file__).parent / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    code = page[page.index("function arcOlder("):page.index("async function _downloadAdmin(")]
    o = {"files": 3, "bytes": 3e9, "run": {"state": "idle"}, "looked": 3, "to_look": 0, "found": 0, "first": 10, **o}
    f = tmp_path / "t.js"
    f.write_text('const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");\n' + code
                 + f"\nconsole.log(arcOlder({json.dumps(o)}, 5e9));", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout, re.findall(r'data-arc-older="(\w+)"', r.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_what_the_page_offers_in_each_state(tmp_path):
    out, b = _page(tmp_path)
    assert b == [] and "nothing to write again" in out and "change that password" in out
    out, b = _page(tmp_path, looked=0, to_look=3, seconds_look=[5400, 8100])
    assert b == ["look"] and "3 files, 3.00 GB" in out and "3 still to look at: about 2 h, an estimate for this size. You can stop it at any time" in out
    out, b = _page(tmp_path, looked=1, to_look=3, seconds_look=[3000, 9000], rate=7)
    assert "about 50 min to 3 h. You can stop" in out
    assert "about 2 to 3 days" in _page(tmp_path, looked=1, to_look=3, seconds_look=[180000, 270000])[0]
    out, b = _page(tmp_path, found=12, found_bytes=2e9, seconds_write=[4200, 6000], kinds=[["known-secret", "arguments", 120]], needs={"archive": 1e9, "router": 1e9},
                   doubts=1, doubtful=[{"path": "raw/x", "lines": [7]}])
    assert b == ["write"] and "Write the first 10 files of 12 again?" in out and "kept beside them until you go on" in out
    assert "would be written again</b>, about 70 min to 2 h" in out and "This cannot be undone" not in out
    assert "known-secret in arguments: 120" in out and "1 line in doubt" in out and "raw/x: line 7" in out
    out, b = _page(tmp_path, found=2, beside=10, first_done=True, last={"what": "write", "ended": "the first 10 files are written"})
    assert "Write 2 files (0.00 GB) of the archive again?" in out and "The 10 older files kept so far are removed, too. This cannot be undone." in out
    assert b == ["write", "remove"] and "Go on" in out and "Remove 10 files from the archive?" in out and "10 files kept beside the new ones" in out
    out, b = _page(tmp_path, found=0, beside=10, first_done=True, last={"what": "write"})
    assert b == ["write", "remove"] and "Go on?" in out and "The 10 older files kept so far are removed. This cannot" in out and "Write 0" not in out
    out, b = _page(tmp_path, found=2, run={"state": "running", "what": "write", "n": 1, "of": 2, "phase": "writing"})
    assert b == ["stop"] and "writing: 1 of 2" in out
    out, b = _page(tmp_path, found=2, run={"state": "running", "what": "write", "stopping": "stopped by you"})
    assert b == [] and "it stops after the file in hand" in out
    out, b = _page(tmp_path, found=2, waits="the secret store is <locked>")
    assert b == [] and "&lt;locked>" in out
    out, b = _page(tmp_path, last={"error": "the file is <b>"}, left=[{"path": "raw/y", "why": "cut"}], unknown={"files": 2, "bytes": 1e9})
    assert b == ["look"] and "it ended: the file is &lt;b>" in out and "raw/y: cut" in out and "2 files on the archive that this router does not know" in out


def test_all_is_on_the_disk_before_an_older_file_goes(tmp_path, monkeypatch):
    """A power cut loses what was not sent to the disk: the new file, its name and its line in the MANIFEST are there first."""
    kit = Kit(tmp_path, monkeypatch, "folder")
    monkeypatch.setattr(W, "FIRST", 1)
    kit.go("look")
    log = []
    for name in ("write_file", "move", "sync", "append_text", "take_away"):
        real = getattr(ta.Folder, name)
        monkeypatch.setattr(ta.Folder, name, lambda d, *a, _n=name, _r=real, **k: (log.append((_n, str(a[1] if _n == "write_file" else a), k)), _r(d, *a, **k))[1])
    kit.go("write")
    kit.go("write")
    kit.finished()

    def at(what, *words, after=0):
        return next(i for i, (n, a, k) in enumerate(log) if i >= after and n == what and all(w in a for w in words))
    for m in [m for m in kit.manifest() if m.get("replaces")]:
        new = m["path"]
        part = at("write_file", new, ".part")
        assert log[part][2] == {"to_disk": True} and at("sync", new, ".part") > part
        named = at("sync", f"'{new}'", after=at("move", new, after=part))
        listed = at("sync", MAN, after=at("append_text", f'"replaces": "{m["replaces"]}"', after=named))
        assert at("take_away", m["replaces"]) > listed
