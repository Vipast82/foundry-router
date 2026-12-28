"""v0.181.279: what the 2026-12-04 compatibility check had left - speech-to-text, the Anthropic
Messages API, OpenAI /v1/videos, legacy SSE on Foundry-MCP, picture links for vision models,
per-client media players, logprobs, OpenCode 2.x's own config shape, the coordinator's
follow-up 3D tools."""
import asyncio
import json
from types import SimpleNamespace

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from foundry_router import media_attachments as ma
from foundry_router import tool_media
from foundry_router.tools.mcp_client import ToolResult
from tests.test_tool_media import MG, _fetching, png  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

JID = "0123456789ab"


def _r(text, structured=None):
    return ToolResult([{"type": "text", "text": text}], structured)


def _fake_jobs(svc, done_files, calls, tool_ok="transcribe_media"):
    async def fake(server, tool, args, **kw):
        calls.append((tool, dict(args)))
        if tool != "media_check_job":
            return _r(f"job_id: {JID}\nSTATUS: queued")
        return _r(f"job_id: {JID}\nSTATUS: done",
                  {"job_id": JID, "status": "done", "files": done_files})
    return fake


# -- speech-to-text --------------------------------------------------------------------------

def test_transcriptions_upload_transcribe_and_answer_in_each_format(svc, client, monkeypatch):
    a = svc.config_store.config.audio
    old = (a.stt_server, a.job_poll_seconds, svc.mcp.call_tool_rich)
    words = json.dumps({"duration": 3.2, "lines": [{"start": 0.1, "end": 1.4, "text": "Hello there."},
                                                   {"start": 1.6, "end": 3.0, "text": "Fox here."}]})
    files = [{"key": "words_json", "url": f"{MG}/personal/text/memo_words.json", "mime": "application/json"},
             {"key": "srt", "url": f"{MG}/personal/text/memo.srt", "mime": "application/x-subrip"}]
    calls = []
    uploads = []

    async def fake_upload(url, items, client_):
        uploads.append((url, items[0].name, len(items[0].data)))
        items[0].ref = "upload:abcd1234_memo.webm"
    monkeypatch.setattr(ma, "_upload", fake_upload)
    monkeypatch.setattr(ma, "cache_get", lambda sha: None)
    monkeypatch.setattr(ma, "upload_url", lambda s: "http://192.168.0.115:8934/upload")
    a.stt_server, a.job_poll_seconds = "tts", 0.2
    svc.mcp.call_tool_rich = _fake_jobs(svc, files, calls)
    restore, fetched = _fetching(svc, {f"{MG}/personal/text/memo_words.json": words.encode(),
                                       f"{MG}/personal/text/memo.srt": b"1\n00:00:00,100 --> 00:00:01,400\nHello there.\n"})
    try:
        r = client.post("/v1/audio/transcriptions", files={"file": ("memo.webm", b"\x1aE\xdf\xa3" + b"0" * 200, "audio/webm")},
                        data={"model": "whisper-1", "language": "en"})
        t = client.post("/v1/audio/transcriptions", files={"file": ("memo.webm", b"x" * 50, "audio/webm")},
                        data={"response_format": "text"})
        s = client.post("/v1/audio/transcriptions", files={"file": ("memo.webm", b"x" * 50, "audio/webm")},
                        data={"response_format": "srt"})
        v = client.post("/v1/audio/transcriptions", files={"file": ("memo.webm", b"x" * 50, "audio/webm")},
                        data={"response_format": "verbose_json"})
    finally:
        restore()
        a.stt_server, a.job_poll_seconds, svc.mcp.call_tool_rich = old
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "Hello there. Fox here."}
    assert calls[0] == ("transcribe_media", {"media": "upload:abcd1234_memo.webm",
                                             "library": "personal", "language": "en"})
    assert t.text == "Hello there. Fox here." and s.text.startswith("1\n00:00:00,100")
    assert v.json()["segments"][1] == {"id": 1, "start": 1.6, "end": 3.0, "text": "Fox here."}
    assert uploads and uploads[0][0].endswith("/upload")


def test_transcriptions_without_a_server_and_translations(client, svc):
    a = svc.config_store.config.audio
    old = a.stt_server
    a.stt_server = ""
    try:
        r = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"x", "audio/wav")})
    finally:
        a.stt_server = old
    assert r.status_code == 501
    tr = client.post("/v1/audio/translations", files={"file": ("a.wav", b"x", "audio/wav")})
    assert tr.status_code == 501 and "does not translate" in tr.json()["error"]["message"]


def test_the_speech_settings_are_on_the_admin_api(client):
    r = client.post("/admin/api/config/audio", json={"stt_server": "Media_Gen", "stt_timeout_seconds": 900,
                                                     "job_library": "", "max_audio_mb": 80})
    a = r.json()["audio"]
    assert a["stt_server"] == "Media_Gen" and a["stt_timeout_seconds"] == 900
    assert a["job_library"] == "personal" and a["max_audio_mb"] == 80
    assert client.get("/admin/api/config/audio").json()["audio"]["stt_tool"] == "transcribe_media"


# -- Anthropic Messages ----------------------------------------------------------------------

def test_an_anthropic_request_maps_to_the_chat_shape():
    from foundry_router.facade.anthropic_api import to_chat
    chat = to_chat({
        "model": "Foundry-Chat", "max_tokens": 500, "system": [{"type": "text", "text": "Be brief."}],
        "stop_sequences": ["END"], "thinking": {"type": "enabled", "budget_tokens": 2048},
        "tools": [{"name": "get_weather", "description": "w", "input_schema": {"type": "object"}},
                  {"type": "web_search_20250305", "name": "web_search"}],
        "tool_choice": {"type": "any"},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Weather?"},
                                         {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "need the tool"},
                                              {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Oslo"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "rain"},
                                         {"type": "text", "text": "thanks"}]}]})
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert chat["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert chat["messages"][2]["tool_calls"][0]["function"] == {"name": "get_weather", "arguments": '{"city": "Oslo"}'}
    assert chat["messages"][2]["reasoning_content"] == "need the tool"
    assert chat["messages"][3] == {"role": "tool", "tool_call_id": "toolu_1", "content": "rain"}
    assert [t["function"]["name"] for t in chat["tools"]] == ["get_weather"]
    assert chat["tool_choice"] == "required" and chat["stop"] == ["END"]
    assert chat["reasoning_effort"] == "low" and chat["max_tokens"] == 500


def _ollama_done(content="", thinking="", tool_calls=None):
    return {"model": "x", "message": {"role": "assistant", "content": content, "thinking": thinking,
                                      **({"tool_calls": tool_calls} if tool_calls else {})},
            "done": True, "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 7}


def test_messages_buffered_and_streamed(client, monkeypatch):
    from foundry_router.facade import ollama_api

    async def buffered(svc, body):
        return JSONResponse(_ollama_done("Hi there", "thinking it over",
                                         [{"id": "call_9", "function": {"name": "lookup", "arguments": {"q": "x"}}}]))
    monkeypatch.setattr(ollama_api, "_chat_dispatch", buffered)
    r = client.post("/v1/messages", headers={"x-api-key": "anything", "anthropic-version": "2023-06-01"},
                    json={"model": "Foundry-Chat", "max_tokens": 100,
                          "messages": [{"role": "user", "content": "hello"}]})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["type"] == "message" and m["stop_reason"] == "tool_use"
    assert [b["type"] for b in m["content"]] == ["thinking", "text", "tool_use"]
    assert m["content"][2]["input"] == {"q": "x"} and m["usage"] == {"input_tokens": 12, "output_tokens": 7}

    async def streamed(svc, body):
        async def gen():
            yield json.dumps({"message": {"content": "Hel"}, "done": False}) + "\n"
            yield json.dumps({"message": {"content": "lo"}, "done": False}) + "\n"
            yield json.dumps(_ollama_done()) + "\n"
        return StreamingResponse(gen(), media_type="application/x-ndjson")
    monkeypatch.setattr(ollama_api, "_chat_dispatch", streamed)
    s = client.post("/v1/messages", json={"model": "Foundry-Chat", "max_tokens": 100, "stream": True,
                                          "messages": [{"role": "user", "content": "hello"}]})
    events = [ln[7:] for ln in s.text.splitlines() if ln.startswith("event: ")]
    assert events == ["message_start", "content_block_start", "content_block_delta",
                      "content_block_delta", "content_block_stop", "message_delta", "message_stop"]
    assert '"stop_reason": "end_turn"' in s.text
    assert client.post("/v1/messages/count_tokens", json={"messages": [{"role": "user", "content": "x" * 400}]}
                       ).json()["input_tokens"] > 90


# -- OpenAI /v1/videos -----------------------------------------------------------------------

def test_videos_create_status_and_content(svc, client):
    m = svc.config_store.config.media
    old = (m.video_server, svc.mcp.call_tool_rich)
    calls = []
    state = {"status": "running"}

    async def fake(server, tool, args, **kw):
        calls.append((tool, dict(args)))
        if tool == "generate_video":
            return _r(f"job_id: {JID}\nSTATUS: queued")
        if state["status"] == "running":
            return _r(f"job_id: {JID}\nSTATUS: running\nprogress: 40%")
        return _r(f"job_id: {JID}\nSTATUS: done", {"job_id": JID, "status": "done", "files": [
            {"key": "mp4", "url": f"{MG}/personal/video/fox.mp4", "mime": "video/mp4"}]})
    m.video_server, svc.mcp.call_tool_rich = "tts", fake
    restore, _ = _fetching(svc, {f"{MG}/personal/video/fox.mp4": b"\x00\x00\x00\x18ftypmp42vid"})
    try:
        c = client.post("/v1/videos", json={"model": "sora-2", "prompt": "a fox runs", "seconds": "8",
                                            "size": "720x1280"})
        g = client.get(f"/v1/videos/video_{JID}")
        early = client.get(f"/v1/videos/video_{JID}/content")
        state["status"] = "done"
        done = client.get(f"/v1/videos/video_{JID}")
        content = client.get(f"/v1/videos/video_{JID}/content")
    finally:
        restore()
        m.video_server, svc.mcp.call_tool_rich = old
    assert c.json()["id"] == f"video_{JID}" and c.json()["status"] == "queued"
    assert calls[0] == ("generate_video", {"prompt": "a fox runs", "library": "personal",
                                           "duration_seconds": 8.0, "resolution": "720p_vertical"})
    assert g.json()["status"] == "in_progress" and g.json()["progress"] == 40
    assert early.status_code == 409
    assert done.json()["status"] == "completed" and content.headers["content-type"] == "video/mp4"
    assert client.get("/v1/videos/nope").status_code == 404


# -- Foundry-MCP legacy SSE ------------------------------------------------------------------

def test_legacy_sse_routes_are_mounted_before_the_endpoint():
    from foundry_router.facade.mcp_aggregator import MCPAggregator
    app = SimpleNamespace(router=SimpleNamespace(routes=[]))
    MCPAggregator.__new__(MCPAggregator)._mount_sse(
        app, server=object(), path="/mcp", cfg=SimpleNamespace(token="", token_header="X-API-KEY"))
    paths = [getattr(r, "path", "") for r in app.router.routes]
    assert paths == ["/mcp/sse", "/mcp/sse/messages"]


# -- vision: picture links -------------------------------------------------------------------

def test_picture_links_reach_a_vision_persona_and_never_local_addresses(svc, client, monkeypatch):
    async def public(host):
        return host == "pics.example.com"
    monkeypatch.setattr(ma, "_public_host", public)
    raw = png(tag=b"fox")
    restore, fetched = _fetching(svc, {"https://pics.example.com/fox.png": raw})
    persona = {"capabilities": json.dumps(["text", "image_input"])}
    msgs = [{"role": "user", "content": "what is this?",
             "_media_urls": ["https://pics.example.com/fox.png", "http://10.0.0.5/admin.png"]}]
    try:
        out = asyncio.run(ma.inline_images(svc, persona, msgs))
        none = asyncio.run(ma.inline_images(svc, {"capabilities": '["text"]'}, msgs))
    finally:
        restore()
    assert fetched == ["https://pics.example.com/fox.png"]          # the local address is never asked
    assert len(out[0]["images"]) == 1 and none is msgs


# -- per-client players, logprobs, OpenCode 2.x, coordinator 3D tools ------------------------

def test_media_players_follow_the_client(svc):
    from foundry_router import client_auth
    from foundry_router.config import ClientConfig
    cfg = svc.config_store.config
    old = (list(cfg.clients or []), cfg.media.audio_html)
    cfg.clients = [ClientConfig(name="owui", media_players=True), ClientConfig(name="allm", media_players=False)]
    cfg.media.audio_html = False
    item = tool_media.MediaItem("job1", 0, "audio/mpeg", 2048, "song")
    try:
        tok = client_auth._client.set({"client_id": "owui"})
        assert "<audio" in tool_media.render(svc, [item])
        client_auth._client.reset(tok)
        tok = client_auth._client.set({"client_id": "allm"})
        cfg.media.audio_html = True
        assert "<audio" not in tool_media.render(svc, [item])
        client_auth._client.reset(tok)
    finally:
        cfg.clients, cfg.media.audio_html = old


def test_logprobs_are_refused_plainly(client):
    r = client.post("/v1/chat/completions", json={"model": "Foundry-Chat", "logprobs": True,
                                                  "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400 and r.json()["error"]["param"] == "logprobs"


def test_opencode2_native_block():
    from foundry_router.ui.routes import agent_config_block
    block = {"provider": {"foundry": {"npm": "@ai-sdk/openai-compatible", "name": "Foundry Router",
                                      "options": {"baseURL": "http://r:11435/v1", "apiKey": "{env:FOUNDRY_KEY_KILO}"},
                                      "models": {"Foundry-Kilo-Code": {"limit": {"context": 131072}}}}},
             "enabled_providers": ["foundry"], "subagent_depth": 1}
    out = agent_config_block(block, "opencode2")
    p = out["providers"]["foundry"]
    assert p["package"] == "@opencode/ai/providers/openai-compatible"
    assert p["settings"] == {"baseURL": "http://r:11435/v1", "apiKey": "{env:FOUNDRY_KEY_OPENCODE}", "encoding": "none"}
    assert p["compatibility"]["reasoningField"] == "reasoning_content"
    assert "provider" not in out and out["experimental"]["subagent_depth"] == 1


def test_the_follow_up_3d_tools_need_media_gen_3d_all():
    from foundry_automation import service_map as SM
    allow = {r["permission"] for r in SM.media_gen_rules(False, False, "all") if r["action"] == "allow"}
    only = {r["permission"] for r in SM.media_gen_rules(False, False, True) if r["action"] == "allow"}
    assert "Media_Gen_build_vehicle" in allow and "Media_Gen_rig_3d_model" in allow
    assert "Media_Gen_build_vehicle" not in only and "Media_Gen_generate_3d_model" in only
    from foundry_automation.schema import _AUTO_ENUMS
    assert _AUTO_ENUMS["media_gen_3d"] == ("allow", "all", "deny")
