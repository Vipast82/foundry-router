"""v0.181.273: a finished Media_Gen job report gets a note against a made-up run time and
an unasked offer to take out a film's spoken lines (round 16 of the Media_Gen chat test)."""
import asyncio
from types import SimpleNamespace

from foundry_router import request_context, tool_media
from foundry_router.tools.mcp_client import ToolResult
from tests.test_tool_media import MG, _fetching, png, run  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

FILM_DONE = ("job_id: 4a31433f65bc\nSTATUS: done\ntool: create_short_film\n"
             "Notes: 7 shots, 29 s, 3 spoken line(s); title: The Fox and the Map")
COMIC_DONE = ("job_id: fa92c05d043f\nSTATUS: done\ntool: create_comic\n"
              "Notes: 4 panel(s); panel pictures kept in the _parts folder")


def _call(text, tool="media_check_job", is_error=False):
    from foundry_router.brain.agent import call_tool_rich

    async def fake(server, t, args, **kw):
        return ToolResult([{"type": "text", "text": text}], is_error=is_error)
    mcp = SimpleNamespace(call_tool_rich=fake, foundry_svc=None)

    async def go():
        request_context._request_id.set("req-done-note")
        return await call_tool_rich(mcp, "Media_Gen", tool, {"job_id": "4a31433f65bc"})
    return asyncio.run(go()).text


def test_a_finished_comic_report_says_not_to_guess_how_long_it_took():
    out = _call(COMIC_DONE)
    assert out.startswith(COMIC_DONE)
    assert "say how long this job took only if the lines above state it" in out
    assert "never work it out or guess it" in out
    assert "spoken lines" not in out                 # a comic has none to take out
    assert out.count("[Foundry:") == 1 and out.endswith("]")


def test_a_finished_film_with_lines_also_says_not_to_offer_taking_them_out():
    out = _call(FILM_DONE)
    assert "never work it out or guess it" in out
    assert "Never suggest taking out the spoken lines, narration or music" in out
    assert "unless the user asked for that" in out
    assert out.count("[Foundry:") == 1


def test_queued_running_failed_and_errors_get_no_note():
    for text in ("job_id: 4a31433f65bc\nSTATUS: queued\nusually takes roughly 50-75 minutes",
                 "job_id: 4a31433f65bc\nSTATUS: running\nprogress: 40%",
                 "job_id: 4a31433f65bc\nSTATUS: failed\nComfyUI crashed",
                 "STATUS: done but no job id here",
                 "media_status: Media_Gen 5.28.14"):
        assert "Foundry" not in _call(text), text
    assert "Foundry" not in _call(FILM_DONE, is_error=True)


def test_the_note_is_added_once_even_through_the_tool_finder():
    """The finder's own call runs the inner call through call_tool_rich again."""
    rich = ToolResult([{"type": "text", "text": FILM_DONE}])
    tool_media.note_done(tool_media.note_done(rich))
    assert rich.text.count("[Foundry:") == 1


def test_the_chat_path_with_media_handling_gets_the_note_too(svc, client):
    """The chat paths pass a sink: run_tool stores the picture and adds its own note,
    and the finished-job note still comes after."""
    from foundry_router.brain.agent import call_tool_rich
    url = f"{MG}/personal/image/fox_fa92.png"
    text = f"{COMIC_DONE}\nFiles:\n  png: {url}"

    async def fake(server, tool, args, **kw):
        return ToolResult([{"type": "text", "text": text}])
    old = svc.mcp.call_tool_rich
    svc.mcp.call_tool_rich = fake
    restore, fetched = _fetching(svc, {url: png(tag=b"fox")})
    sink = []
    try:
        res = run(client, call_tool_rich, svc.mcp, "tts", "media_check_job",
                  {"job_id": "fa92c05d043f"}, sink=sink)
    finally:
        restore()
        svc.mcp.call_tool_rich = old
    assert len(sink) == 1 and sink[0].kind == "image"
    assert "shown to the user automatically" in res.text
    assert res.text.rstrip().endswith("never work it out or guess it.]")
