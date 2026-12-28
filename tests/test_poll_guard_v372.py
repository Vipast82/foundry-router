"""v0.181.372: the aggregator's poll guard stops a client that asks again and again how a job is
getting on, and nothing else. It counts per client and MCP session."""

import pytest

from foundry_router.facade import mcp_aggregator as A
from tests.test_mcp_aggregator import _agg, _tool

T = [_tool("studio__get_console_output", "studio", "get_console_output"),
     _tool("git__git_status", "git", "git_status"),
     _tool("media__check_job", "media", "check_job"),
     _tool("media__job_status", "media", "job_status"),
     _tool("media__render", "media", "render")]


def _answers(svc, text):
    async def call(server, tool, args, **kw):
        svc.mcp.calls.append((server, tool, args))
        return text
    svc.mcp.call_tool = call


async def _run(agg, name, args, n=6):
    return [await agg._dispatch(name, args, None) for _ in range(n)]


@pytest.mark.parametrize("name,args,answer", [
    ("studio__get_console_output", {}, "[12:01] game started\nWave 3 running"),
    ("studio__get_console_output", {}, "error: nil index"),
    ("git__git_status", {"repo_path": "C:/x"}, "M a.lua"),
    ("media__check_job", {"job_id": "1"}, "status: completed, file song.mp3"),
    ("media__check_job", {"job_id": "1"}, "job 1 failed: out of memory")])
async def test_a_call_that_is_no_poll_is_never_refused(name, args, answer):
    agg, svc = _agg(T, poll_guard_threshold=2)
    _answers(svc, answer)
    out = await _run(agg, name, args)
    assert len(svc.mcp.calls) == 6 and not any("POLL GUARD" in o for o in out)


@pytest.mark.parametrize("name,args,answer", [
    ("media__check_job", {"job_id": "1"}, "job 1: 40 %"),
    ("media__job_status", {"id": "1"}, "{\"progress\": 0.4}"),
    ("media__render", {"prompt": "x"}, "Job 7 is still rendering. Ask again later."),
    ("media__render", {"prompt": "x"}, "{\"job_status\": \"queued\", \"job_id\": 7}")])
async def test_a_poll_of_a_running_job_is_stopped(name, args, answer):
    agg, svc = _agg(T, poll_guard_threshold=3)
    _answers(svc, answer)
    out = await _run(agg, name, args)
    assert len(svc.mcp.calls) == 3 and all("POLL GUARD" in o for o in out[3:])


async def test_five_clients_with_one_call_each_all_run():
    agg, svc = _agg(T, poll_guard_threshold=2)
    _answers(svc, "job 1: 40 %")
    for i in range(5):
        tok = A._mcp_session.set(f"session-{i}")
        try:
            assert "POLL GUARD" not in await agg._dispatch("media__check_job", {"job_id": "1"}, None)
        finally:
            A._mcp_session.reset(tok)
    assert len(svc.mcp.calls) == 5
