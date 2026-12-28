"""v0.181.356: the root cause of the pid-file race (test_flakes_v335's race test failed in
v0.181.355's gate): on Windows a plain open() shares no delete and os.replace fails while any
reader holds the target, so a reader polling in a tight loop kept the coordinator's write out past
its 2-second retry. Readers now open with delete sharing (foundry_platform.read_shared) and the
writers rename with POSIX semantics (foundry_platform.replace_file): a write lands while a reader
reads, with no retry at all. Through write_pid_file / replace_retry and read_pid_file, the
supervisor's heartbeat read and the coordinator's stop-file read."""
import ctypes
import json
import os
import threading
import time

import pytest

import foundry_platform as FP
from foundry_coordinator import supervisor as SV

win = pytest.mark.skipif(not FP.is_windows(), reason="the Windows sharing rules")


def _hold(path):
    """A reader's open handle, as read_shared opens it (delete shared)."""
    if FP.is_windows():
        return ("h", FP._open_handle(str(path), FP._GENERIC_READ))
    return ("f", open(path, "rb"))


def _release(held):
    kind, h = held
    if kind == "h":
        FP._kernel32().CloseHandle(h)
    else:
        h.close()


def test_a_pid_file_write_lands_while_a_reader_holds_it_with_no_retry(tmp_path):
    p = tmp_path / "coordinator.pid"
    SV.write_pid_file(str(p))
    held = _hold(p)
    try:
        tmp = tmp_path / "next.tmp"
        tmp.write_text(json.dumps({"pid": 4242}), encoding="utf-8")
        t0 = time.monotonic()
        SV.replace_retry(str(tmp), str(p), wait_s=0)            # no retry allowed
        assert time.monotonic() - t0 < 1.0
        assert SV.read_pid_file(str(p))["pid"] == 4242
        assert not tmp.exists()
    finally:
        _release(held)


def test_the_race_without_any_retry(tmp_path):
    """test_flakes_v335's race, with the retry taken away: every write must land at once."""
    p = tmp_path / "coordinator.pid"
    SV.write_pid_file(str(p))
    stop, errors = threading.Event(), []

    def reader():
        while not stop.is_set():
            SV.read_pid_file(str(p))
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for i in range(300):
            tmp = tmp_path / f"w{i}.tmp"
            tmp.write_text(json.dumps({"pid": 1000 + i}), encoding="utf-8")
            try:
                SV.replace_retry(str(tmp), str(p), wait_s=0)
            except OSError as e:                                # noqa: PERF203
                errors.append(repr(e))
    finally:
        stop.set()
        t.join(5)
    assert errors == []
    assert SV.read_pid_file(str(p))["pid"] == 1299
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


@win
def test_a_reader_that_shares_no_delete_still_needs_the_retry(tmp_path):
    """replace_file is not magic: a plain open() (no delete sharing) still refuses it, which is
    why replace_retry keeps its retry for readers outside this code."""
    p = tmp_path / "x"
    p.write_text("old", encoding="utf-8")
    tmp = tmp_path / "x.tmp"
    tmp.write_text("new", encoding="utf-8")
    with open(p, "rb"):
        with pytest.raises(PermissionError):
            SV.replace_retry(str(tmp), str(p), wait_s=0)
    assert p.read_text(encoding="utf-8") == "old" and not tmp.exists()


@win
@pytest.mark.parametrize("code", [1, 17, 50, 87, 120, 124])
def test_replace_file_falls_back_where_posix_renames_are_not_supported(tmp_path, monkeypatch, code):
    """Any error but not found, access denied or a sharing violation falls back (pass-1 F5:
    a volume, filter or SMB server without FileRenameInfoEx answers with codes of its own)."""
    real = FP._kernel32()

    class K:
        CreateFileW = real.CreateFileW
        CloseHandle = real.CloseHandle

        @staticmethod
        def SetFileInformationByHandle(*a):
            ctypes.set_last_error(code)              # 87: FAT or older Windows; 124 invalid level
            return 0
    monkeypatch.setattr(FP, "_K32", [K])
    seen = []
    real_replace = os.replace
    monkeypatch.setattr(FP.os, "replace", lambda a, b: (seen.append((a, b)), real_replace(a, b)))
    p, tmp = tmp_path / "x", tmp_path / "x.tmp"
    p.write_text("old", encoding="utf-8")
    tmp.write_text("new", encoding="utf-8")
    FP.replace_file(str(tmp), str(p))
    assert p.read_text(encoding="utf-8") == "new" and seen == [(str(tmp), str(p))]


@win
@pytest.mark.parametrize("code,exc", [(5, PermissionError), (32, PermissionError),
                                      (2, FileNotFoundError), (3, FileNotFoundError)])
def test_replace_file_raises_other_errors_with_both_names(tmp_path, monkeypatch, code, exc):
    real = FP._kernel32()

    class K:
        CreateFileW = real.CreateFileW
        CloseHandle = real.CloseHandle

        @staticmethod
        def SetFileInformationByHandle(*a):
            ctypes.set_last_error(code)              # access denied, sharing, not found
            return 0
    monkeypatch.setattr(FP, "_K32", [K])
    seen = []
    monkeypatch.setattr(FP.os, "replace", lambda a, b: seen.append((a, b)))
    p, tmp = tmp_path / "x", tmp_path / "x.tmp"
    tmp.write_text("new", encoding="utf-8")
    with pytest.raises(exc) as e:
        FP.replace_file(str(tmp), str(p))
    assert e.value.filename == str(tmp) and e.value.filename2 == str(p) and not seen


@win
def test_read_shared_closes_its_handle_when_the_encoding_is_unknown(tmp_path):
    """pass-1 F8: open() refusing the encoding closes the descriptor and its handle itself:
    the file can be removed at once."""
    p = tmp_path / "t.txt"
    p.write_text("x", encoding="utf-8")
    with pytest.raises(LookupError):
        FP.read_shared(str(p), encoding="no-such-encoding-356")
    os.remove(p)
    assert not p.exists()


@win
def test_the_clients_heartbeat_readers_share_delete(tmp_path):
    """pass-1 F4: the Client's readers of coordinator.heartbeat (components, selfupdate,
    move) read with delete sharing, so the coordinator's write lands while one reads."""
    import inspect
    from foundry_client import components as CO, move as MV, selfupdate as SU
    for fn in (CO.heartbeat_age, CO._heartbeat_busy, CO._heartbeat_raw_pid,
               MV.coordinator_running, SU.Ops.heartbeat):
        src = inspect.getsource(fn)
        assert "_plat.read_shared(" in src and "read_text(" not in src, fn.__qualname__
    hb = tmp_path / "coordinator.heartbeat"
    hb.write_text(json.dumps({"ts": time.time(), "pid": 4321, "busy": "verify x",
                              "busy_s": 120}), encoding="utf-8")
    fd = FP._open_handle(str(hb), FP._GENERIC_READ)
    try:
        tmp = tmp_path / "hb.tmp"
        tmp.write_text(json.dumps({"ts": time.time(), "pid": 4322}), encoding="utf-8")
        FP.replace_file(str(tmp), str(hb))       # lands while a reader holds the old file
    finally:
        FP._kernel32().CloseHandle(fd)
    assert CO._heartbeat_raw_pid(str(tmp_path)) == 4322
    assert CO.heartbeat_age(str(tmp_path)) < 60
    assert MV.coordinator_running(str(tmp_path))


def test_read_shared_reads_like_open(tmp_path):
    p = tmp_path / "t.json"
    p.write_bytes("{\"a\": \"\u00e9\"}\r\nmore".encode("utf-8"))
    assert FP.read_shared(str(p)) == "{\"a\": \"\u00e9\"}\nmore"
    assert FP.read_shared(str(p), limit=4) == "{\"a\""
    with pytest.raises(FileNotFoundError):
        FP.read_shared(str(tmp_path / "missing"))
    with pytest.raises(OSError):
        FP.read_shared(str(tmp_path))                       # a folder


def test_the_supervisors_heartbeat_read_and_the_stop_file_read_share(tmp_path):
    """The supervisor's heartbeat read and the coordinator's stop-file read go through
    read_shared too: a write lands while each is held."""
    from foundry_coordinator import cli
    hb = tmp_path / SV.HEARTBEAT_FILE
    hb.write_text(json.dumps({"pid": 1}), encoding="utf-8")
    sup = SV.Supervisor.__new__(SV.Supervisor)
    sup.hb_path = str(hb)
    held = _hold(hb)
    try:
        pf = cli._ProcessFiles.__new__(cli._ProcessFiles)
        pf.SV = SV
        pf._write(str(hb), json.dumps({"pid": 2}))
        assert sup._hb() == {"pid": 2}
    finally:
        _release(held)
    src = open(cli.__file__, encoding="utf-8").read()
    assert src.count("_plat.read_shared(self.stop_path, limit=4096)") == 2
    sup_src = open(SV.__file__, encoding="utf-8").read()
    assert "hb = json.loads(_plat.read_shared(self.hb_path))" in sup_src
