"""v0.181.278: the client and Media_Gen compatibility sweep of 2026-12-04 (Open WebUI 0.13.5,
AnythingLLM 1.20.0, OpenCode 2.4.5 / 1.19.6, Kilo CLI 7.8.40, Cline 4.1.28, Media_Gen 5.29.0)."""
import asyncio
import base64
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from foundry_router import mg_hooks, mg_jobs, request_context, tool_media
from foundry_router.tools.mcp_client import ToolResult
from tests.test_tool_media import MG, _fetching, _queued, png, run  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

JID = "0123456789ab"


def _r(text, structured=None):
    return ToolResult([{"type": "text", "text": text}], structured)


# -- Media_Gen result files ------------------------------------------------------------------

def test_svg_stl_subtitles_and_transcripts_are_download_links(svc, client):
    """image_to_svg, convert_3d_model's stl, a film's srt/vtt/script and a podcast's markdown
    were neither shown nor linked, while the model was told the files were shown."""
    b = f"{MG}/personal"
    files = [{"key": "svg", "url": f"{b}/image/fox.svg", "mime": "image/svg+xml"},
             {"key": "preview_png", "url": f"{b}/image/fox_preview.png", "mime": "image/png"},
             {"key": "stl", "url": f"{b}/3d/fox.stl", "mime": "model/stl"},
             {"key": "srt", "url": f"{b}/video/f.srt", "mime": "application/x-subrip"},
             {"key": "transcript_md", "url": f"{b}/audio/p.md", "mime": "text/markdown"},
             {"key": "contact_sheet", "url": f"{b}/video/f_contact.jpg", "mime": "image/jpeg"},
             {"key": "mp4", "url": f"{b}/video/f.mp4", "mime": "video/mp4"}]
    res = _r(f"job_id: {JID}\nSTATUS: done", {"job_id": JID, "status": "done", "files": files})
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\0" * 64
    restore, fetched = _fetching(svc, {f"{b}/image/fox_preview.png": png(tag=b"p"),
                                       f"{b}/video/f.mp4": mp4})
    try:
        cap = run(client, tool_media.store_result, svc, "tts", "x", {}, res)
    finally:
        restore()
    links = {l.label.split(" ", 1)[1]: l.url for l in cap.links if isinstance(l, tool_media.FileLink)}
    assert set(links) == {"svg", "stl", "srt", "transcript_md"}
    assert sorted(i.kind for i in cap.items) == ["image", "video"]   # preview shown, mp4 shown
    # the contact sheet (a side picture) is not shown, and the model is told so
    assert any("NOT shown under your reply" in n and "contact_sheet" in n for n in cap.notes)


def test_a_rig_keeps_its_rigged_glb_beside_the_shown_preview():
    hosts = {"192.168.0.115"}
    text = (f"rigged_glb: {MG}/game/3d/king_rig.glb\nrigged_fbx: {MG}/game/3d/king_rig.fbx\n"
            f"preview_png: {MG}/game/3d/king_rig_preview.png")
    assert set(tool_media.pick_urls([text], hosts)) == {f"{MG}/game/3d/king_rig.glb",
                                                       f"{MG}/game/3d/king_rig_preview.png"}
    views = (f"glb: {MG}/game/3d/gus.glb\nglb_detail: {MG}/game/3d/gus_detail.glb\n"
             f"views_png: {MG}/game/3d/gus_views.png\nside_png: {MG}/game/3d/gus_side.png")
    assert tool_media.pick_urls([views], hosts) == [f"{MG}/game/3d/gus.glb",
                                                    f"{MG}/game/3d/gus_views.png"]


def test_a_job_queued_behind_others_is_not_waited_for(svc, client, monkeypatch):
    calls = []

    async def fake(server, tool, args, **kw):
        calls.append(tool)
        if tool != "media_check_job":
            return _r(f"job_id: {JID}  (queue position 3)\nSTATUS: queued\nusually takes 40 s")
        return _r(f"job_id: {JID}\nSTATUS: done")
    res, sink, said = _queued(svc, client, monkeypatch, fake)
    assert calls == ["generate_image"]                      # not waited for
    assert "number 3 in the media server's queue" in res.text
    assert isinstance(sink[0], tool_media.PendingJob)
    m = svc.config_store.config.media
    m.job_wait_max_queue = 0                                # 0 = the place is ignored
    try:
        calls.clear()
        _queued(svc, client, monkeypatch, fake)
    finally:
        m.job_wait_max_queue = 1
    assert calls[:2] == ["generate_image", "media_check_job"]


def test_the_stop_line_gets_a_relative_time():
    now = dt.datetime(2026, 12, 4, 3, 0, 30, tzinfo=dt.timezone.utc)
    t = mg_jobs.relative_stop(f"STOP: job {JID} has not changed; check again after 03:05\nSTATUS: running", now)
    assert "check again in about 5 minutes" in t and "03:05" not in t
    assert mg_jobs.relative_stop("STOP: check again after 02:59", now).endswith("in about 1 minute")
    assert mg_jobs.relative_stop("no stop here 03:05", now) == "no stop here 03:05"


def test_the_speech_job_long_polls(monkeypatch):
    from foundry_router.facade import audio_api
    calls = []
    audio = SimpleNamespace(speech_tool="generate_speech", job_check_tool="media_check_job",
                            job_timeout_seconds=60, job_poll_seconds=0.2)

    async def fake(server, tool, args, **kw):
        calls.append(dict(args))
        if tool == "generate_speech":
            return _r(f"job_id: {JID}\nSTATUS: queued")
        if len(calls) < 3:
            return _r(f"job_id: {JID}\nSTATUS: running")
        return _r(f"job_id: {JID}\nSTATUS: done\nFiles:\n  mp3: {MG}/personal/speech/hi.mp3")
    clock = [0.0]

    async def sleep(s):
        clock[0] += s
    svc = SimpleNamespace(config_store=SimpleNamespace(config=SimpleNamespace(audio=audio)),
                          mcp=SimpleNamespace(call_tool_rich=fake))
    monkeypatch.setattr(tool_media, "_check_waits", lambda s, server, t: True)

    async def go():
        return await audio_api.run_job(svc, "Media_Gen", {"text": "hi"}, "mp3",
                                       clock=lambda: clock[0], sleep=sleep)
    assert asyncio.run(go()) == f"{MG}/personal/speech/hi.mp3"
    assert [c.get("wait_seconds") for c in calls[1:]] == [15, 15]


def test_the_webhook_notice_links_downloads_not_side_copies():
    files = [{"key": "mp4", "url": f"{MG}/v/m.mp4", "mime": "video/mp4"},
             {"key": "shot01_mp4", "url": f"{MG}/v/m_s1.mp4", "mime": "video/mp4"},
             {"key": "contact_sheet", "url": f"{MG}/v/m_c.jpg", "mime": "image/jpeg"},
             {"key": "srt", "url": f"{MG}/v/m.srt", "mime": "application/x-subrip"},
             {"key": "glb_detail", "url": f"{MG}/3d/g_detail.glb", "mime": "model/gltf-binary"}]
    got = mg_hooks._leftover_links(files, {f"{MG}/v/m.mp4"})
    assert got == [["srt", f"{MG}/v/m.srt"], ["glb_detail", f"{MG}/3d/g_detail.glb"]]


def test_an_sse_server_without_its_endpoint_says_to_switch(tmp_path, monkeypatch):
    import contextlib
    import httpx
    from foundry_router.config import MCPServerConfig
    from foundry_router.db import Database
    from foundry_router.tools.mcp_client import MCPManager, MCPUnavailable
    import mcp.client.sse as sse_mod

    @contextlib.asynccontextmanager
    async def gone(url, **kw):
        req = httpx.Request("GET", url)
        raise httpx.HTTPStatusError("404 Not Found", request=req,
                                    response=httpx.Response(404, request=req))
        yield  # pragma: no cover
    monkeypatch.setattr(sse_mod, "sse_client", gone)
    m = MCPManager([MCPServerConfig(name="Media_Gen", url="http://192.168.0.206:8190/sse",
                                    transport="sse")], Database(tmp_path / "s.sqlite"))

    async def go():
        async with m._session("Media_Gen"):
            pass
    with pytest.raises(MCPUnavailable) as e:
        asyncio.run(go())
    assert "streamable-http" in str(e.value) and "/mcp" in str(e.value)


# -- the router's own MCP endpoint -----------------------------------------------------------

def _asgi_call(app, headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)
    asyncio.run(app({"type": "http", "headers": headers}, receive, send))
    return sent


def test_the_mcp_endpoint_takes_a_bearer_token():
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    handled = []

    class Mgr:
        async def handle_request(self, scope, receive, send):
            handled.append(True)
            await send({"type": "http.response.start", "status": 200, "headers": []})
    cfg = SimpleNamespace(token="s3cret-token", token_header="X-API-KEY")
    # v0.181.338: the guard reads the token and the client keys live from the config
    live = SimpleNamespace(mcp_aggregator=cfg, users_auth=SimpleNamespace(enabled=False),
                           clients=[])
    agg = MCPAggregator(SimpleNamespace(config_store=SimpleNamespace(config=live)))
    app = agg._guarded(Mgr(), cfg)
    assert _asgi_call(app, [(b"x-api-key", b"s3cret-token")])[0]["status"] == 200
    assert _asgi_call(app, [(b"authorization", b"Bearer s3cret-token")])[0]["status"] == 200
    bad = _asgi_call(app, [(b"authorization", b"Bearer nope")])
    assert bad[0]["status"] == 401 and len(handled) == 2
    hdrs = dict(bad[0]["headers"])
    assert hdrs[b"www-authenticate"].startswith(b"Bearer")
    assert "Authorization: Bearer" in json.loads(bad[1]["body"])["message"]


def test_mcp_results_keep_structured_content_and_links():
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    res = ToolResult([{"type": "text", "text": "done"},
                      {"type": "resource_link", "uri": f"{MG}/x.glb", "name": "x.glb",
                       "mimeType": "model/gltf-binary"}],
                     {"job_id": JID, "status": "done"})
    content, structured = MCPAggregator._reply(res)
    assert structured == {"job_id": JID, "status": "done"}
    assert [c.type for c in content] == ["text", "resource_link"]
    plain = MCPAggregator._reply(ToolResult([{"type": "text", "text": "x"}]))
    assert isinstance(plain, list)


# -- OpenAI Responses / chat completions -----------------------------------------------------

def test_item_references_are_filled_in_and_unknown_ones_refused():
    from foundry_router.facade import openai_api as oa
    oa._remember_items([{"type": "message", "id": "msg_abc", "role": "assistant",
                         "content": [{"type": "output_text", "text": "Earlier answer"}]},
                        {"type": "function_call", "id": "fc_1", "call_id": "call_1",
                         "name": "search", "arguments": "{}"}])
    chat = oa._responses_to_chat({"input": [
        {"role": "user", "content": "q1"}, {"type": "item_reference", "id": "msg_abc"},
        {"type": "item_reference", "id": "fc_1"},
        {"type": "function_call_output", "call_id": "call_1", "output": [
            {"type": "input_text", "text": "result text"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "see file"},
                                     {"type": "input_file", "filename": "a.txt",
                                      "file_data": "data:text/plain;base64,aGk="}]}],
        "tools": [{"type": "function", "name": "search"}, {"type": "custom", "name": "patch"},
                  {"type": "web_search"}]})
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["user", "assistant", "assistant", "tool", "user", "user"]
    assert chat["messages"][1]["content"][0]["text"] == "Earlier answer"
    assert chat["messages"][3]["content"] == "result text"
    assert chat["messages"][4]["content"][1]["type"] == "image_url"
    assert chat["messages"][5]["content"][1]["type"] == "file"
    assert [t["function"]["name"] for t in chat["tools"]] == ["search"]
    with pytest.raises(oa.UnknownItem):
        oa._responses_to_chat({"input": [{"type": "item_reference", "id": "msg_gone"}]})


def test_text_files_reach_the_model_and_custom_tools_are_dropped():
    from foundry_router.facade import openai_api as oa
    data = "data:text/markdown;base64," + base64.b64encode(b"# Notes\nhello").decode()
    body = oa._to_ollama_body({"model": "x", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "summarise"},
        {"type": "file", "file": {"filename": "notes.md", "file_data": data}},
        {"type": "file", "file": {"filename": "pic.bin",
                                  "file_data": "data:application/octet-stream;base64,AAEC"}}]}],
        "tools": [{"type": "function", "function": {"name": "a"}}, {"type": "custom", "name": "b"}]})
    content = body["messages"][0]["content"]
    assert "[file notes.md]\n# Notes\nhello" in content and "summarise" in content
    assert "pic.bin" not in content
    assert [t["function"]["name"] for t in body["tools"]] == ["a"]


def test_session_headers_and_prompt_cache_key():
    assert "x-parent-session-id" in request_context.SESSION_HEADERS
    request_context.capture({})
    request_context.session_fallback("pck-123")
    assert request_context.client_headers()["x-session-id"] == "pck-123"
    request_context.capture({"x-session-affinity": "s1"})
    request_context.session_fallback("pck-123")
    assert "x-session-id" not in request_context.client_headers()


def test_thinking_levels_for_api_show():
    from foundry_router.facade import translate as tr
    assert tr.thinking_block(["off", "low", "medium", "high"]) == {
        "values": [False, "low", "medium", "high"], "default": "medium"}
    assert tr.thinking_block(["off", "on"]) == {"values": [False, True], "default": True}
    assert tr.thinking_block([]) is None
    show = tr.show_response({"virtual_name": "P"}, 8192, ["completion", "thinking"],
                            thinking=tr.thinking_block(["off", "on"]))
    assert show["thinking"]["values"] == [False, True]


def test_models_list_has_name_and_supported_parameters(client):
    data = client.get("/v1/models").json()["data"]
    entry = next(m for m in data if m.get("owned_by") == "foundry-router")
    assert entry["name"] and "max_tokens" in entry["supported_parameters"]


def test_n_above_one_is_refused(client):
    r = client.post("/v1/chat/completions", json={"model": "Foundry-Chat", "n": 2,
                                                  "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400 and r.json()["error"]["param"] == "n"


# -- buffered replies kept alive ---------------------------------------------------------------

def test_a_slow_buffered_reply_gets_spaces_then_its_json():
    from fastapi.responses import JSONResponse, StreamingResponse
    from foundry_router.facade import buffered

    async def slow():
        await asyncio.sleep(0.35)
        return JSONResponse({"ok": True})

    async def fast():
        return JSONResponse({"error": "bad"}, status_code=400)

    async def go():
        quick = await buffered.hold_open(fast, 0.2)
        held = await buffered.hold_open(slow, 0.1)
        body = b""
        async for chunk in held.body_iterator:
            body += chunk
        return quick, held, body
    quick, held, body = asyncio.run(go())
    assert quick.status_code == 400                      # a quick reply keeps its own status
    assert isinstance(held, StreamingResponse) and held.status_code == 200
    assert body.startswith(b" ") and json.loads(body) == {"ok": True}
