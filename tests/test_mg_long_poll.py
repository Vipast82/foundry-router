"""Media_Gen 5.29 long-poll: the queued-job wait asks media_check_job to wait on the server
(wait_seconds) instead of polling every 10 s (item 3 of the 5.29 router prompt)."""
import time
from types import SimpleNamespace

from foundry_router import tool_media
from foundry_router.tools.mcp_client import ToolResult
from tests.test_tool_media import MG, _fetching, _queued, png, run  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

JID = "0123456789ab"
URL = f"{MG}/personal/image/fox_0123.png"


def _r(text):
    return ToolResult([{"type": "text", "text": text}])


class _Clock:
    """A job that ends `done_at` seconds after it was queued, on a fake clock the
    server's own wait moves forward."""

    def __init__(self, done_at):
        self.now, self.done_at, self.calls = 0.0, done_at, []

    def monotonic(self):
        return self.now

    async def __call__(self, server, tool, args, **kw):
        if tool != "media_check_job":
            return _r(f"job_id: {JID}\nSTATUS: queued\nposition 1 in the queue")
        w = float(args.get("wait_seconds") or 0)
        self.calls.append(args)
        if self.now + w >= self.done_at:
            self.now = self.done_at
            return _r(f"job_id: {JID}\nSTATUS: done\nFiles:\n  png: {URL}")
        self.now += w
        return _r(f"job_id: {JID}\nSTATUS: running\nprogress: 30%")


def test_a_job_done_after_20_s_takes_two_long_polls(svc, client, monkeypatch):
    clock = _Clock(20)
    monkeypatch.setattr(tool_media, "_check_waits", lambda s, server, t: True)
    monkeypatch.setattr(tool_media, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                           time=time.time))
    restore, fetched = _fetching(svc, {URL: png(tag=b"fox")})
    try:
        res, sink, said = _queued(svc, client, monkeypatch, clock, wait=90)
    finally:
        restore()
    assert clock.calls == [{"job_id": JID, "wait_seconds": 15}, {"job_id": JID, "wait_seconds": 15}]
    assert any("done after 20s" in s for s in said)
    assert len(sink) == 1 and sink[0].kind == "image"


def test_a_long_poll_never_outlasts_the_chat_wait_or_the_server_timeout(svc, monkeypatch):
    cfg = svc.mcp.servers.get("tts")
    old = cfg.timeout_seconds
    try:
        cfg.timeout_seconds = 300
        assert tool_media._long_poll_seconds(svc, "tts", 90) == 15
        assert tool_media._long_poll_seconds(svc, "tts", 6.5) == 6
        assert tool_media._long_poll_seconds(svc, "tts", 0.4) == 0
        cfg.timeout_seconds = 18
        assert tool_media._long_poll_seconds(svc, "tts", 90) == 8
    finally:
        cfg.timeout_seconds = old


def test_a_server_without_wait_seconds_is_polled_as_before(svc, client, monkeypatch):
    calls = []

    async def fake(server, tool, args, **kw):
        if tool != "media_check_job":
            return _r(f"job_id: {JID}\nSTATUS: queued")
        calls.append(args)
        return _r(f"job_id: {JID}\nSTATUS: done\nFiles:\n  png: {URL}")
    monkeypatch.setattr(tool_media, "_check_waits", lambda s, server, t: False)
    restore, _ = _fetching(svc, {URL: png(tag=b"fox")})
    try:
        _queued(svc, client, monkeypatch, fake)
    finally:
        restore()
    assert calls == [{"job_id": JID}]


def test_a_check_that_comes_back_at_once_is_not_repeated_in_a_tight_loop(svc, client, monkeypatch):
    """A STOP line (or a server that ignores wait_seconds) answers at once with the job
    still running: the wait falls back to the poll gap between checks."""
    calls = []

    async def fake(server, tool, args, **kw):
        if tool != "media_check_job":
            return _r(f"job_id: {JID}\nSTATUS: queued")
        calls.append(args)
        return _r(f"STOP: check again after 14:05\njob_id: {JID}\nSTATUS: running")
    monkeypatch.setattr(tool_media, "_check_waits", lambda s, server, t: True)
    t0 = time.monotonic()
    # 2 s: with 1 s, a precise clock (Linux) has 0.99 s left at the first check, which is under
    # the second a long poll needs, so no check ran (Windows' coarse clock still read 1 s)
    res, sink, said = _queued(svc, client, monkeypatch, fake, wait=2)
    assert time.monotonic() - t0 < 10
    assert 1 <= len(calls) <= 30                # the poll gap is 0.05 s in _queued
    assert all(c.get("wait_seconds", 0) >= 1 for c in calls)
    assert len(sink) == 1 and sink[0].job_id == JID          # still running when the wait ran out
