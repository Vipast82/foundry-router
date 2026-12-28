"""Media_Gen's job webhook (item 4 of the 5.29 router prompt): POST /hooks/media-gen verifies
the signature and brings a "ready" notice to the conversation that queued the job, once."""
import json
import time

from foundry_router import mg_hooks, request_context, tool_media
from foundry_router.facade.ollama_api import _media_footer
from tests.test_tool_media import MG, _fetching, png  # noqa: F401
from tests.test_tool_media import svc  # noqa: F401  (fixture)

SECRET = "s3cret-for-the-media-gen-hook"
JID = "0123456789ab"
URL = f"{MG}/personal/3d/fox_0123.png"
LUA = f"{MG}/game/vehicles/car_0123.lua"


def _payload(jid=JID, event="job.done", **job):
    return {"event": event, "title": "done", "server": "media-gen", "version": "5.29.0",
            "job": {"id": jid, "tool": "generate_3d_model", "name": "fox", "status": "done",
                    "files": [{"key": "preview_png", "url": URL, "mime": "image/png"},
                              {"key": "lua", "url": LUA, "mime": "text/x-lua"}], **job}}


def _post(client, payload, *, secret=SECRET, ts=None, v1=False, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"content-type": "application/json"}
    if secret:
        ts = int(time.time()) if ts is None else ts
        if v1:
            headers["X-MediaGen-Signature"] = mg_hooks._sig(secret, body)
        else:
            headers["X-MediaGen-Timestamp"] = str(ts)
            headers["X-MediaGen-Signature-V2"] = mg_hooks.sign_v2(secret, body, ts)
    return client.post("/hooks/media-gen", content=body, headers=headers)


def _watch(svc, conv="f-conv-a", jid=JID):
    tok = request_context.set_conversation(conv)
    try:
        mg_hooks.watch(svc, jid, "tts", "generate_3d_model", "tts/generate_3d_model")
    finally:
        request_context._conversation.reset(tok)


def _footer(svc, conv):
    tok = request_context.set_conversation(conv)
    try:
        return _media_footer(svc, [])
    finally:
        request_context._conversation.reset(tok)


def test_a_signed_delivery_shows_once_in_the_conversation_that_queued_the_job(svc, client):
    mg_hooks.set_secret(svc.db, SECRET)
    _watch(svc)
    restore, fetched = _fetching(svc, {URL: png(tag=b"fox")})
    try:
        r = _post(client, _payload())
    finally:
        restore()
    assert r.status_code == 200, r.text
    assert r.json()["verified"] == "v2 signature" and "kept for its conversation" in r.json()["result"]
    assert fetched == [URL]                       # the picture is copied, the .lua is not
    assert _footer(svc, "f-other-chat") == ""     # another conversation sees nothing
    md = _footer(svc, "f-conv-a")
    assert md.count("✅") == 1 and f"job `{JID}`" in md and "tts/generate_3d_model fox" in md
    assert "/media/a/" in md and f"📎 [lua]({LUA})" in md
    assert _footer(svc, "f-conv-a") == ""         # exactly once


def test_a_repeat_delivery_and_an_unknown_job_are_ignored(svc, client):
    mg_hooks.set_secret(svc.db, SECRET)
    _watch(svc, jid="aaaaaaaaaaaa")
    first = _post(client, _payload("aaaaaaaaaaaa", files=[]))
    again = _post(client, _payload("aaaaaaaaaaaa", files=[]))
    other = _post(client, _payload("bbbbbbbbbbbb"))
    assert "kept for its conversation" in first.json()["result"]
    assert "delivered already" in again.json()["result"]
    assert "was not queued from a chat here" in other.json()["result"]
    assert _footer(svc, "f-conv-a").count("✅") == 1


def test_bad_signatures_old_timestamps_and_unsigned_calls_are_refused(svc, client):
    mg_hooks.set_secret(svc.db, SECRET)
    _watch(svc)
    assert _post(client, _payload(), secret="the-wrong-secret-value").status_code == 401
    old = _post(client, _payload(), ts=int(time.time()) - 301)
    assert old.status_code == 401 and "away from now" in old.json()["error"]
    assert _post(client, _payload(), secret=None).status_code == 401
    # a body changed after signing
    body = json.dumps(_payload()).encode()
    ts = int(time.time())
    r = client.post("/hooks/media-gen", content=body.replace(b"fox", b"cat"), headers={
        "X-MediaGen-Timestamp": str(ts), "X-MediaGen-Signature-V2": mg_hooks.sign_v2(SECRET, body, ts)})
    assert r.status_code == 401
    ev = svc.db.query("SELECT detail FROM event_log WHERE message LIKE 'Media_Gen webhook refused%'")
    assert ev and not any(SECRET in (e.get("detail") or "") for e in ev)
    assert _footer(svc, "f-conv-a") == ""


def test_v1_only_when_switched_on(svc, client):
    mg_hooks.set_secret(svc.db, SECRET)
    _watch(svc, jid="cccccccccccc")
    m = svc.config_store.config.media
    assert _post(client, _payload("cccccccccccc", files=[]), v1=True).status_code == 401
    m.job_webhook_accept_v1 = True
    try:
        r = _post(client, _payload("cccccccccccc", files=[]), v1=True)
    finally:
        m.job_webhook_accept_v1 = False
    assert r.status_code == 200 and r.json()["verified"] == "v1 signature"


def test_without_a_secret_unsigned_calls_pass_and_a_failed_job_says_so(svc, client):
    mg_hooks.set_secret(svc.db, "")
    _watch(svc, conv="f-conv-b", jid="dddddddddddd")
    r = _post(client, _payload("dddddddddddd", event="job.failed", status="failed",
                               error="ComfyUI crashed", files=[]), secret=None)
    assert r.status_code == 200 and r.json()["verified"].startswith("unsigned")
    md = _footer(svc, "f-conv-b")
    assert "⚠️" in md and "failed" in md and "ComfyUI crashed" in md


def test_a_private_library_job_and_the_test_event(svc, client):
    mg_hooks.set_secret(svc.db, SECRET)
    _watch(svc, conv="f-conv-c", jid="eeeeeeeeeeee")
    assert _post(client, {"event": "test"}).json()["result"] == "test received"
    r = _post(client, {"event": "job.done", "job": {"id": "eeeeeeeeeeee", "status": "done",
                                                    "private": True, "seconds": 812}})
    assert r.status_code == 200
    assert "private library" in _footer(svc, "f-conv-c")


def test_the_webhook_can_be_turned_off(svc, client):
    m = svc.config_store.config.media
    m.job_webhook = False
    try:
        assert _post(client, _payload()).status_code == 404
    finally:
        m.job_webhook = True


def test_a_job_the_chat_stops_waiting_for_is_watched_with_its_conversation(svc, client, monkeypatch):
    from tests.test_tool_media import _QueueServer, _queued
    fake = _QueueServer(["running"] * 500, "unused")
    tok = request_context.set_conversation("f-conv-d")
    try:
        res, sink, said = _queued(svc, client, monkeypatch, fake, wait=0.2)
    finally:
        request_context._conversation.reset(tok)
    assert any(isinstance(i, tool_media.PendingJob) for i in sink)
    row = svc.db.query_one("SELECT conversation, status FROM mg_job_watch WHERE job_id=?",
                           ("0123456789ab",))
    assert row == {"conversation": "f-conv-d", "status": "watching"}


def test_the_secret_is_write_only_from_the_admin_api(svc, client):
    r = client.post("/admin/api/media/webhook", json={"secret": SECRET})
    assert r.status_code == 200 and r.json() == {"ok": True, "secret_set": True}
    got = client.get("/admin/api/media/webhook").json()
    assert got["secret_set"] is True and SECRET not in json.dumps(got)
    assert client.post("/admin/api/media/webhook", json={"secret": "short"}).status_code == 400
    r = client.post("/admin/api/config/media", json={"job_webhook": False, "job_webhook_accept_v1": True})
    assert r.json()["media"]["job_webhook"] is False and r.json()["media"]["job_webhook_accept_v1"] is True
    client.post("/admin/api/config/media", json={"job_webhook": True, "job_webhook_accept_v1": False})
