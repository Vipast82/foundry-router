"""Backup & restore (backup.py): one encrypted file, checked restore, applied at the next start."""

import io
import os
import sqlite3

import pytest

from foundry_router import backup as B

PW = "correct horse battery staple"


def _router_dirs(tmp_path, tag="a"):
    data, config = tmp_path / f"data-{tag}", tmp_path / f"config-{tag}"
    data.mkdir()
    config.mkdir()
    db = sqlite3.connect(str(data / "foundry.sqlite"))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES (?)", (tag,))
    db.commit()
    db.close()
    s = sqlite3.connect(str(data / "secrets.sqlite"))
    s.execute("CREATE TABLE meta (k TEXT, v TEXT)")
    s.commit()
    s.close()
    (data / "tls").mkdir()
    (data / "tls" / "cert.pem").write_text(f"cert-{tag}")
    (data / "media").mkdir()
    (data / "media" / "x.png").write_bytes(b"png-" + tag.encode())
    (data / "notes.json").write_text(f"notes-{tag}")
    (config / "config.yaml").write_text(f"tag: {tag}\n")
    (config / "provider-keys.env").write_text(f"MERIDIAN_API_KEY=test-{tag}\n")
    return data, config


def _make(data, config, **kw):
    buf = io.BytesIO()
    m = B.create(buf, PW, data, config, **kw)
    return buf.getvalue(), m


def test_backup_is_encrypted_and_roundtrips(tmp_path):
    data, config = _router_dirs(tmp_path, "a")
    raw, m = _make(data, config)
    names = {f["path"] for f in m["files"]}
    assert names == {"data/foundry.sqlite", "data/secrets.sqlite", "data/tls/cert.pem",
                     "config/config.yaml", "config/provider-keys.env"}
    # nothing readable in the file
    assert b"test-a" not in raw and b"tag: a" not in raw and b"cert-a" not in raw
    assert B.info(io.BytesIO(raw))["router_version"]
    tdata, tconfig = _router_dirs(tmp_path, "b")
    s = B.stage(io.BytesIO(raw), PW, tdata)
    assert s["files"] == 5 and s["has_secret_store"] and s["has_provider_keys"]
    assert B.staged(tdata)["host"]
    # not applied until the start
    assert (tconfig / "config.yaml").read_text() == "tag: b\n"
    B.apply_pending(tdata, tconfig)
    assert (tconfig / "config.yaml").read_text() == "tag: a\n"
    assert (tconfig / "provider-keys.env").read_text() == "MERIDIAN_API_KEY=test-a\n"
    assert (tdata / "tls" / "cert.pem").read_text() == "cert-a"
    if os.name == "posix":                       # nobody else on the host reads what was restored
        for f in (tdata / "foundry.sqlite", tdata / "tls" / "cert.pem", tconfig / "config.yaml"):
            assert f.stat().st_mode & 0o077 == 0, f
        assert (tdata / "tls").stat().st_mode & 0o077 == 0
    v = sqlite3.connect(str(tdata / "foundry.sqlite")).execute("SELECT v FROM t").fetchone()[0]
    assert v == "a"
    # media was not in the backup: the target's own stays
    assert (tdata / "media" / "x.png").read_bytes() == b"png-b"
    # the replaced files are kept once
    prev = tdata / "restore" / "previous"
    assert (prev / "config" / "config.yaml").read_text() == "tag: b\n"
    assert (prev / "data" / "foundry.sqlite").exists()
    assert B.staged(tdata) is None and B.apply_pending(tdata, tconfig) is None


def test_include_files_carries_media(tmp_path):
    data, config = _router_dirs(tmp_path, "a")
    raw, m = _make(data, config, include_files=True)
    assert "data/media/x.png" in {f["path"] for f in m["files"]}
    tdata, tconfig = _router_dirs(tmp_path, "b")
    B.stage(io.BytesIO(raw), PW, tdata)
    B.apply_pending(tdata, tconfig)
    assert (tdata / "media" / "x.png").read_bytes() == b"png-a"


def test_wrong_passphrase_short_passphrase_and_damage(tmp_path):
    data, config = _router_dirs(tmp_path, "a")
    with pytest.raises(B.BackupError) as e:
        B.create(io.BytesIO(), "short", data, config)
    assert e.value.code == "weak_passphrase"
    raw, _ = _make(data, config)
    tdata, _ = _router_dirs(tmp_path, "b")
    with pytest.raises(B.BackupError) as e:
        B.stage(io.BytesIO(raw), PW + "x", tdata)
    assert e.value.code == "wrong_passphrase"
    flipped = bytearray(raw)
    flipped[len(flipped) // 2] ^= 1
    with pytest.raises(B.BackupError) as e:
        B.stage(io.BytesIO(bytes(flipped)), PW, tdata)
    assert e.value.code == "damaged"
    with pytest.raises(B.BackupError) as e:
        B.stage(io.BytesIO(raw[:-20]), PW, tdata)
    assert e.value.code == "damaged"
    with pytest.raises(B.BackupError):
        B.stage(io.BytesIO(raw + b"junk"), PW, tdata)
    with pytest.raises(B.BackupError) as e:
        B.stage(io.BytesIO(b"PK\x03\x04 not a backup"), PW, tdata)
    assert e.value.code == "not_a_backup"
    # nothing was staged by the failures
    assert B.staged(tdata) is None and not (tdata / "restore" / "incoming").exists()


def test_newer_backup_is_refused(tmp_path, monkeypatch):
    data, config = _router_dirs(tmp_path, "a")
    monkeypatch.setattr(B, "_version", lambda: "9.0.0")
    raw, _ = _make(data, config)
    monkeypatch.setattr(B, "_version", lambda: "1.0.0")
    tdata, _ = _router_dirs(tmp_path, "b")
    with pytest.raises(B.BackupError) as e:
        B.stage(io.BytesIO(raw), PW, tdata)
    assert e.value.code == "newer_backup"


def test_unsafe_names_are_refused():
    for bad in ("/etc/passwd", "data/../../x", "config/other.yaml", "data/restore/x", "x.txt"):
        with pytest.raises(B.BackupError):
            B._safe_name(bad)
    assert B._safe_name("data/tls/cert.pem")


def test_admin_api_backup_download_once_then_restore_on_restart(app, client, tmp_path):
    svc = app.state.services
    r = client.post("/admin/api/backup", json={"passphrase": "short"})
    assert r.status_code == 400
    r = client.post("/admin/api/backup", json={"passphrase": PW, "note": "test"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert "passphrase" not in r.text.lower() or PW not in r.text
    d = client.get(out["download"])
    assert d.status_code == 200 and d.content.startswith(B.MAGIC)
    assert client.get(out["download"]).status_code == 404        # once
    # upload + restore into the same router (stages; applied at the next create_app)
    u = client.post("/admin/api/backup/restore/upload", content=d.content,
                    headers={"Content-Type": "application/octet-stream"})
    assert u.status_code == 200, u.text
    assert u.json()["backup"]["note"] == "test"
    bad = client.post("/admin/api/backup/restore", json={"passphrase": PW + "!"})
    assert bad.status_code == 403
    ok = client.post("/admin/api/backup/restore", json={"passphrase": PW})
    assert ok.status_code == 200, ok.text
    assert client.get("/admin/api/backup").json()["staged"]["note"] == "test"
    # a "restart": create_app applies it first
    from foundry_router.main import create_app
    cfg_path = svc.config_store.path
    svc.db.close()                       # the old process is gone (Windows locks open files)
    svc.secret_store.conn.close()
    app2 = create_app(config_path=cfg_path, database_path=svc.db.path)
    assert app2.state.services.restored_from["note"] == "test"
    assert not (os.path.exists(os.path.join(os.path.dirname(svc.db.path), "restore", "pending")))


def test_cancel_restore(app, client):
    r = client.post("/admin/api/backup", json={"passphrase": PW})
    d = client.get(r.json()["download"]).content
    client.post("/admin/api/backup/restore/upload", content=d)
    client.post("/admin/api/backup/restore", json={"passphrase": PW})
    assert client.get("/admin/api/backup").json()["staged"]
    assert client.delete("/admin/api/backup/restore").status_code == 200
    assert client.get("/admin/api/backup").json()["staged"] is None


def test_failed_apply_puts_everything_back(tmp_path, monkeypatch):
    data, config = _router_dirs(tmp_path, "a")
    raw, _ = _make(data, config)
    tdata, tconfig = _router_dirs(tmp_path, "b")
    B.stage(io.BytesIO(raw), PW, tdata)
    real = B.shutil.copyfile
    calls = {"n": 0}

    def flaky(src, dst, *a, **k):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(B.shutil, "copyfile", flaky)
    with pytest.raises(OSError):
        B.apply_pending(tdata, tconfig)
    monkeypatch.setattr(B.shutil, "copyfile", real)
    assert (tconfig / "config.yaml").read_text() == "tag: b\n"
    assert (tdata / "tls" / "cert.pem").read_text() == "cert-b"
    v = sqlite3.connect(str(tdata / "foundry.sqlite")).execute("SELECT v FROM t").fetchone()[0]
    assert v == "b"
    assert B.staged(tdata) is None and B.apply_pending(tdata, tconfig) is None


class _Dead(BaseException):
    """The power went: nothing of this process runs any more."""


def _cut_at(monkeypatch, n):
    """Everything that changes the disk works n - 1 times, then nothing does. Returns undo()."""
    st = {"n": 0, "dead": False}

    def wrap(real):
        def f(*a, **k):
            if not st["dead"]:
                st["n"] += 1
                st["dead"] = st["n"] == n
            if st["dead"]:
                raise _Dead()
            return real(*a, **k)
        return f
    with monkeypatch.context() as m:
        for obj, name in ((os, "replace"), (os, "unlink"), (B.shutil, "copyfile"),
                          (B.shutil, "rmtree"), (B.shutil, "copy2"), (B.Path, "unlink"),
                          (B.Path, "write_text")):
            m.setattr(obj, name, wrap(getattr(obj, name)))
        yield st


def _state(data, config):
    v = sqlite3.connect(str(data / "foundry.sqlite"))
    try:
        return {"db": v.execute("SELECT v FROM t").fetchone()[0], "secrets": (data / "secrets.sqlite").is_file(),
                "cert": (data / "tls" / "cert.pem").read_text(), "notes": (data / "notes.json").read_text(),
                "media": (data / "media" / "x.png").read_bytes(),
                "config": (config / "config.yaml").read_text(), "keys": (config / "provider-keys.env").read_text()}
    finally:
        v.close()


@pytest.mark.parametrize("other_disk", [False, True])
def test_a_power_cut_at_any_step_of_a_restore_loses_nothing(tmp_path, monkeypatch, other_disk):
    """v0.181.372: the next start deleted restore/previous, which after a cut in the middle held
    the only copy of the replaced databases."""
    data, config = _router_dirs(tmp_path, "a")
    raw, _ = _make(data, config, include_files=True)
    want = _state(data, config)
    if other_disk:                         # a file cannot be renamed from data/ to config/ or back
        real = os.replace

        def replace(a, b):
            if (os.sep + "config-") in str(a) and (os.sep + "data-") in str(b) or \
                    (os.sep + "data-") in str(a) and (os.sep + "config-") in str(b):
                raise OSError(18, "another disk")
            return real(a, b)
        monkeypatch.setattr(os, "replace", replace)
    cut = 0
    for n in range(1, 200):
        base = tmp_path / f"n{n}"
        base.mkdir()
        tdata, tconfig = _router_dirs(base, "b")
        old = _state(tdata, tconfig)
        B.stage(io.BytesIO(raw), PW, tdata)
        gen = _cut_at(monkeypatch, n)
        st = next(gen)
        try:
            B.apply_pending(tdata, tconfig)
        except _Dead:
            cut += 1
        gen.close()
        if not st["dead"]:
            break
        # a second cut, while the next start is busy with the first
        gen = _cut_at(monkeypatch, 1 + n % 7)
        next(gen)
        try:
            B.apply_pending(tdata, tconfig)
        except _Dead:
            pass
        gen.close()
        B.apply_pending(tdata, tconfig)                       # the start after that
        assert _state(tdata, tconfig) == want, n
        prev = tdata / "restore" / "previous"
        assert _state(prev / "data", prev / "config") == old, n
        assert B.staged(tdata) is None and not B._phase_file(tdata).exists(), n
        assert B.apply_pending(tdata, tconfig) is None
    assert cut > 15


def test_a_restore_cut_off_each_time_is_given_up_with_the_old_files_back(tmp_path, monkeypatch):
    data, config = _router_dirs(tmp_path, "a")
    raw, _ = _make(data, config)
    tdata, tconfig = _router_dirs(tmp_path, "b")
    old = _state(tdata, tconfig)
    B.stage(io.BytesIO(raw), PW, tdata)
    for _ in range(B.MAX_TRIES):
        with monkeypatch.context() as m:
            m.setattr(B.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(_Dead()))
            m.setattr(B, "_give_up", lambda *a: None)
            real = B._undo
            # this process's own undo does not run (the power went); the next start's does
            m.setattr(B, "_undo", lambda d, c, st: real(d, c, st) if st.get("read") else None)
            m.setattr(B.json, "loads", _marked(B.json.loads))
            with pytest.raises(_Dead):
                B.apply_pending(tdata, tconfig)
    assert B.apply_pending(tdata, tconfig) is None
    assert _state(tdata, tconfig) == old and B.staged(tdata) is None


def _marked(real):
    def loads(*a, **k):
        out = real(*a, **k)
        if isinstance(out, dict) and "phase" in out:
            out["read"] = True
        return out
    return loads


def test_a_router_whose_files_cannot_be_put_back_does_not_start(tmp_path, monkeypatch):
    """It would make new, empty databases where the old ones belong."""
    data, config = _router_dirs(tmp_path, "a")
    raw, _ = _make(data, config)
    tdata, tconfig = _router_dirs(tmp_path, "b")
    old = _state(tdata, tconfig)
    B.stage(io.BytesIO(raw), PW, tdata)
    with monkeypatch.context() as m:
        real = B._move

        def move(src, dst):
            if "previous" in str(src):
                raise PermissionError("in use")
            real(src, dst)
        m.setattr(B, "_move", move)
        m.setattr(B.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        for _ in range(2):                                    # and at each start until it works
            with pytest.raises(SystemExit, match="could not be put back"):
                B.apply_pending(tdata, tconfig)
    assert B.apply_pending(tdata, tconfig)
    prev = tdata / "restore" / "previous"
    assert (prev / "config" / "config.yaml").read_text() == old["config"]
