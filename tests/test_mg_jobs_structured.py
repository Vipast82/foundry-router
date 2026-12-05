"""Media_Gen 5.29 structuredContent: job state is read from it first, text otherwise, with the
same job ids, status and files either way (item 2 of the 5.29 router prompt)."""
from foundry_router import mg_jobs, tool_media
from foundry_router.tools.mcp_client import ToolResult
from tests.test_tool_media import MG, _fetching, _queued, png, run  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

JID = "0123456789ab"
DONE_TEXT = (f"job_id: {JID}\nSTATUS: done\ntool: generate_image (FLUX)\nlibrary: personal\n"
             f"Files (URLs on the remote server):\n  png: {MG}/personal/image/fox_0123.png\n"
             f"  json: {MG}/personal/image/fox_0123.json")
DONE_STRUCT = {"job_id": JID, "status": "done", "tool": "generate_image", "library": "personal",
               "name": "fox", "files": [
                   {"key": "png", "url": f"{MG}/personal/image/fox_0123.png", "mime": "image/png"},
                   {"key": "json", "url": f"{MG}/personal/image/fox_0123.json",
                    "mime": "application/json"}]}


def _r(text, structured=None):
    return ToolResult([{"type": "text", "text": text}], structured)


def test_structured_and_text_replies_give_the_same_job():
    a = mg_jobs.job_info(_r(DONE_TEXT, DONE_STRUCT))[0]
    b = mg_jobs.job_info(_r(DONE_TEXT))[0]
    assert a["source"] == "structured" and b["source"] == "text"
    for k in ("job_id", "status", "tool", "library"):
        assert a[k] == b[k], k
    assert [(f["key"], f["url"]) for f in a["files"]] == [(f["key"], f["url"]) for f in b["files"]]
    assert a["files"][0]["mime"] == "image/png" and b["files"][0]["mime"] is None


def test_several_jobs_and_a_leading_stop_line():
    s = {"jobs": [{"job_id": "aaaaaaaaaaaa", "status": "queued"},
                  {"job_id": "bbbbbbbbbbbb", "status": "running", "progress": "40%"}]}
    text = "job_id: aaaaaaaaaaaa\nSTATUS: queued\n\njob_id: bbbbbbbbbbbb\nSTATUS: running\nprogress: 40%"
    for res in (_r(text, s), _r(text)):
        assert mg_jobs.job_ids(res) == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
        assert [j["status"] for j in mg_jobs.job_info(res)] == ["queued", "running"]
        assert mg_jobs.percent(mg_jobs.job_info(res)[1]) == "40"
    stop = (f"STOP: job {JID} has not changed; check again after 14:05\n"
            f"job_id: {JID}\nSTATUS: running\nprogress: 10%")
    assert mg_jobs.stop_line(stop).startswith("STOP:")
    assert mg_jobs.text_of(stop).startswith("job_id:")
    assert mg_jobs.first_status(_r(stop)) == "running" and mg_jobs.job_ids(_r(stop)) == [JID]


def test_a_text_only_reply_is_read_exactly_as_before():
    """An older Media_Gen: no structuredContent, the old patterns decide."""
    assert mg_jobs.job_info(_r("media_status: Media_Gen 5.28.14")) == []
    assert mg_jobs.first_status(_r("STATUS: done but no job id here")) == "done"
    assert mg_jobs.file_mimes(_r(DONE_TEXT)) == {} and mg_jobs.file_lines(_r(DONE_TEXT)) == []
    assert mg_jobs.file_jobs(_r(DONE_TEXT)) == {f"{MG}/personal/image/fox_0123.png": JID,
                                                 f"{MG}/personal/image/fox_0123.json": JID}


def test_a_file_only_in_the_structured_content_is_still_handled():
    res = _r(f"job_id: {JID}\nSTATUS: done", DONE_STRUCT)
    assert mg_jobs.file_lines(res) == [f"png: {MG}/personal/image/fox_0123.png",
                                       f"json: {MG}/personal/image/fox_0123.json"]


def test_the_file_type_decides_what_is_media():
    hosts = {"192.168.0.115"}
    lua, png_noext = f"{MG}/game/vehicles/car_1.lua", f"{MG}/game/image/thumb?id=7"
    text = f"lua: {lua}\npreview_png: {png_noext}\nfake_png: {MG}/game/x/fake.png"
    mimes = {lua: "text/x-lua", png_noext: "image/png", f"{MG}/game/x/fake.png": "application/json"}
    assert tool_media.pick_urls([text], hosts) == [f"{MG}/game/x/fake.png"]          # by extension
    assert tool_media.pick_urls([text], hosts, mimes) == [png_noext]                 # by type


def test_a_structured_job_reply_is_waited_for_and_shown(svc, client, monkeypatch):
    raw = png(tag=b"fox")
    url = f"{MG}/personal/image/fox_0123.png"
    calls = []

    async def fake(server, tool, args, **kw):
        calls.append(tool)
        if tool != "media_check_job":
            return _r(f"job_id: {JID}\nSTATUS: queued", {"job_id": JID, "status": "queued"})
        if calls.count("media_check_job") == 1:
            return _r(f"STOP: check again after 14:05\njob_id: {JID}\nSTATUS: running",
                      {"job_id": JID, "status": "running", "progress": 0.5})
        # the text names no file: the structured files[] alone carry it
        return _r(f"job_id: {JID}\nSTATUS: done", DONE_STRUCT)
    restore, fetched = _fetching(svc, {url: raw})
    try:
        res, sink, said = _queued(svc, client, monkeypatch, fake)
    finally:
        restore()
    assert calls == ["generate_image", "media_check_job", "media_check_job"]
    assert any("running 50%" in s for s in said)
    # the picture is fetched and shown; the .json (application/json) is a download link
    assert sink[0].kind == "image" and fetched == [url]
    assert [(type(i).__name__, i.url) for i in sink[1:]] == [
        ("FileLink", f"{MG}/personal/image/fox_0123.json")]
    assert res.structured == {"jobs": [mg_jobs.structured_jobs(_r("", DONE_STRUCT))[0]]}


def test_the_done_note_reads_the_structured_status():
    res = _r(f"job_id: {JID}\nfinished", {"job_id": JID, "status": "done"})
    assert "never work it out or guess it" in tool_media.note_done(res).text
    still = _r(f"job_id: {JID}\nworking", {"job_id": JID, "status": "running"})
    assert "Foundry" not in tool_media.note_done(still).text


def test_the_speech_job_takes_its_file_from_the_structured_content():
    import asyncio
    from types import SimpleNamespace
    from foundry_router.facade import audio_api
    audio = SimpleNamespace(speech_tool="generate_speech", job_check_tool="media_check_job",
                            job_timeout_seconds=30, job_poll_seconds=0.2)

    async def fake(server, tool, args, **kw):
        if tool == "generate_speech":
            return _r(f"job_id: {JID}\nSTATUS: queued", {"job_id": JID, "status": "queued"})
        return _r(f"job_id: {JID}\nSTATUS: done", {"job_id": JID, "status": "done", "files": [
            {"key": "ogg", "url": f"{MG}/personal/speech/hi.ogg", "mime": "audio/ogg"},
            {"key": "mp3", "url": f"{MG}/personal/speech/hi.mp3", "mime": "audio/mpeg"}]})
    svc = SimpleNamespace(config_store=SimpleNamespace(config=SimpleNamespace(audio=audio)),
                          mcp=SimpleNamespace(call_tool_rich=fake))

    async def no_sleep(s):
        return None
    url = asyncio.run(audio_api.run_job(svc, "Media_Gen", {"text": "hi"}, "mp3", sleep=no_sleep))
    assert url == f"{MG}/personal/speech/hi.mp3"


def test_build_vehicle_files_are_download_links_and_never_fetched(svc, client):
    """Item 8: .lua, .json and .fbx results reach the user as download links, never
    fetched; the .glb is stored and gets its download link and 3D view."""
    base = f"{MG}/game/vehicles/car_7"
    files = [{"key": "glb", "url": f"{base}.glb", "mime": "model/gltf-binary"},
             {"key": "fbx", "url": f"{base}.fbx", "mime": "application/octet-stream"},
             {"key": "lua", "url": f"{base}.lua", "mime": "text/x-lua"},
             {"key": "vehicle_json", "url": f"{base}_vehicle.json", "mime": "application/json"},
             {"key": "preview_png", "url": f"{base}_preview.png", "mime": "image/png"}]
    res = _r(f"job_id: {JID}\nSTATUS: done\ntool: build_vehicle",
             {"job_id": JID, "status": "done", "tool": "build_vehicle", "files": files})
    restore, fetched = _fetching(svc, {f"{base}.glb": b"glTF" + b"\0" * 60,
                                       f"{base}_preview.png": png(tag=b"car")})
    try:
        cap = run(client, tool_media.store_result, svc, "tts", "build_vehicle", {}, res)
    finally:
        restore()
    # the GLB is the main file; its preview_png is shown beside it (v0.181.278)
    assert sorted(fetched) == sorted([f"{base}.glb", f"{base}_preview.png"])
    assert sorted(i.kind for i in cap.items) == ["image", "model"]
    assert [(l.label, l.url) for l in cap.links if isinstance(l, tool_media.FileLink)] == [
        ("build_vehicle fbx", f"{base}.fbx"), ("build_vehicle lua", f"{base}.lua"),
        ("build_vehicle vehicle_json", f"{base}_vehicle.json")]
    md = tool_media.render(svc, cap.items + cap.links)
    assert f"📎 [build_vehicle lua]({base}.lua)" in md and "🧊" in md
    note = tool_media.model_note(cap.items, cap.notes, cap.links)
    assert "3 download link(s)" in note
