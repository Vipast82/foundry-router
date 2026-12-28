"""v0.181.372: a long MCP call keeps its connection whatever other calls do, and a call that may
have run is never sent twice."""

import asyncio
import types
from contextlib import asynccontextmanager

import anyio
import pytest

from foundry_router.config import MCPServerConfig
from foundry_router.db import Database
from foundry_router.tools import mcp_client as MC


def _res(text):
    return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=text)],
                                 structuredContent=None, isError=False)


class Server:
    """A stand-in server: `render` waits for `go`; while it runs a ping gets no answer."""

    def __init__(self):
        self.go, self.ran, self.opened, self.closed = asyncio.Event(), [], 0, 0
        self.busy = 0
        self.refuse_new = False
        self.fail = None                                    # raised once, after the tool ran

    @asynccontextmanager
    async def session(self, name):
        if self.refuse_new:
            raise RuntimeError("no answer to the handshake")
        self.opened += 1
        srv, dead = self, asyncio.Event()

        class S:
            async def call_tool(self, tool, args, **kw):
                srv.ran.append(tool)
                if srv.fail is not None:
                    e, srv.fail = srv.fail, None
                    raise e
                if tool != "render":
                    return _res("ok")
                srv.busy += 1
                done, _ = await asyncio.wait([asyncio.ensure_future(srv.go.wait()),
                                              asyncio.ensure_future(dead.wait())],
                                             return_when=asyncio.FIRST_COMPLETED)
                srv.busy -= 1
                if dead.is_set() and not srv.go.is_set():
                    raise RuntimeError("the connection was closed")
                return _res("done")

            async def send_ping(self):
                if srv.busy:
                    await asyncio.sleep(60)
        try:
            yield S()
        finally:
            self.closed += 1
            dead.set()


@pytest.fixture()
def mgr(tmp_path, monkeypatch):
    m = MC.MCPManager([MCPServerConfig(name=n, url="http://x", timeout_seconds=20)
                       for n in ("media", "other")], Database(tmp_path / "m.sqlite"))
    monkeypatch.setattr(MC, "PING_TIMEOUT_SECONDS", 0.05)
    return m


async def start_render(mgr, srv):
    mgr._session = srv.session
    await mgr.call_tool("media", "status", {})               # the connection is in the pool
    job = asyncio.create_task(mgr.call_tool("media", "render", {}))
    while "render" not in srv.ran:
        await asyncio.sleep(0.01)
    return job


async def test_the_idle_sweep_leaves_a_connection_with_a_call_on_it(mgr, monkeypatch):
    srv = Server()
    job = await start_render(mgr, srv)
    monkeypatch.setattr(MC.MCPManager, "IDLE_CLOSE", -1.0)   # everything counts as idle
    for _ in range(3):
        await mgr.call_tool("other", "status", {})
        await asyncio.sleep(0.02)
    assert not job.done()
    srv.go.set()
    assert await job == "done" and srv.ran.count("render") == 1
    await mgr.call_tool("other", "status", {})               # now it is idle: closed
    await asyncio.sleep(0.05)
    assert mgr.session_status()["media"]["open"] is False
    await mgr.close_sessions()


@pytest.mark.parametrize("server_busy", [False, True])
async def test_a_second_call_never_cuts_the_first_off(mgr, monkeypatch, server_busy):
    """The server is busy in the first call and answers no ping. The second call gets a new
    connection, or waits on the same one when the server takes no new connection either."""
    srv = Server()
    job = await start_render(mgr, srv)
    monkeypatch.setattr(MC, "PING_IDLE_SECONDS", -1.0)
    srv.refuse_new = server_busy
    assert await mgr.call_tool("media", "status", {}) == "ok"
    assert not job.done() and srv.opened == (1 if server_busy else 2)
    srv.go.set()
    assert await job == "done" and srv.ran.count("render") == 1
    await asyncio.sleep(0.05)
    assert srv.closed == (0 if server_busy else 1)           # the old one closed after its call
    await mgr.close_sessions()
    assert srv.closed == srv.opened


async def test_saving_a_servers_settings_lets_its_running_call_end(mgr):
    srv = Server()
    job = await start_render(mgr, srv)
    mgr.set_servers([MCPServerConfig(name="media", url="http://new", timeout_seconds=20)])
    await asyncio.sleep(0.05)
    assert not job.done() and srv.closed == 0
    assert await mgr.call_tool("media", "status", {}) == "ok" and srv.opened == 2
    srv.go.set()
    assert await job == "done"
    await mgr.close_sessions()


async def test_a_call_that_may_have_run_is_not_sent_again(mgr):
    srv = Server()
    mgr._session = srv.session
    await mgr.call_tool("media", "status", {})
    srv.fail = RuntimeError("connection reset by peer")
    with pytest.raises(MC.CallOutcomeUnknown, match="may have run"):
        await mgr.call_tool("media", "make_song", {})
    assert srv.ran.count("make_song") == 1
    # the next call has a connection of its own
    assert await mgr.call_tool("media", "make_song", {}) == "ok" and srv.opened == 2
    # a tool the server calls read-only is asked again
    mgr._repeatable[("media", "get_song")] = True
    srv.fail = RuntimeError("connection reset by peer")
    assert await mgr.call_tool("media", "get_song", {}) == "ok"
    assert srv.ran.count("get_song") == 2
    await mgr.close_sessions()


class McpError(Exception):
    def __init__(self, text, code=32600):
        super().__init__(text)
        self.error = types.SimpleNamespace(code=code, message=text)


@pytest.mark.parametrize("err", [anyio.ClosedResourceError(), McpError("Session terminated"),
                                 ExceptionGroup("x", [anyio.BrokenResourceError()])])
async def test_a_call_that_never_reached_the_server_is_sent_again(mgr, err):
    srv = Server()
    mgr._session = srv.session
    await mgr.call_tool("media", "status", {})
    srv.fail = err
    assert await mgr.call_tool("media", "make_song", {}) == "ok"
    await mgr.close_sessions()


async def test_the_servers_own_word_decides_what_may_be_repeated(mgr):
    tools = [types.SimpleNamespace(name=n, description="", inputSchema=None, annotations=a)
             for n, a in (("read", types.SimpleNamespace(readOnlyHint=True, idempotentHint=None,
                                                         destructiveHint=None)),
                          ("put", types.SimpleNamespace(readOnlyHint=False, idempotentHint=True,
                                                        destructiveHint=None)),
                          ("send", types.SimpleNamespace(readOnlyHint=False, idempotentHint=False,
                                                         destructiveHint=None)), ("plain", None))]

    @asynccontextmanager
    async def session(name):
        async def list_tools():
            return types.SimpleNamespace(tools=tools)
        yield types.SimpleNamespace(list_tools=list_tools)
    mgr._session = session
    await mgr.list_tools("media")
    assert {k[1] for k, v in mgr._repeatable.items() if v} == {"read", "put"}


async def test_a_connect_that_is_given_up_ends_its_task(mgr, monkeypatch):
    left = []

    @asynccontextmanager
    async def slow(name):
        try:
            await asyncio.sleep(60)
            yield None
        finally:
            left.append(name)
    mgr._session = slow
    real = asyncio.wait_for
    monkeypatch.setattr(MC.asyncio, "wait_for",
                        lambda f, timeout=None: real(f, 0.05 if timeout == 30 else timeout))
    with pytest.raises(Exception):
        await mgr.call_tool("media", "status", {})
    await asyncio.sleep(0.05)
    assert left == ["media"] and mgr.session_status()["media"]["open"] is False
