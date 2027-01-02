"""Media_Gen's job webhook: a finished job's "ready" notice reaches its chat.

Media_Gen 5.29 POSTs a JSON body to its NOTIFY_WEBHOOK_URL when a job ends:
``{"event": "job.done" | "job.failed" | "test", "title", "message", "link", "job": {id, tool,
name, library, project, status, error, warning, created, started, finished, files, seconds},
"server": "media-gen", "version"}``. With a secret set it signs the body:
``X-MediaGen-Signature: sha256=<HMAC-SHA256(secret, body)>`` (v1),
``X-MediaGen-Timestamp: <unix seconds>`` and
``X-MediaGen-Signature-V2: sha256=<HMAC-SHA256(secret, "<timestamp>." + body)>``.
A private-library job sends only ``{id, status, private: true, seconds}``.

Long jobs (3D models 10-60 min, films) end long after a chat's 90 s wait, so before this
the user only heard about them by asking. Now:

1. **Watch.** When a chat leaves a Media_Gen job running (tool_media's PendingJob), the job
   id is stored with the client conversation it came from (agents.conversation_key: the
   client's session header, else a hash of its system prompt and first user turn).
2. **Receive.** ``POST /hooks/media-gen`` (facade/media_hooks.py) checks the signature:
   v2 in constant time with the secret set on the Media page, a timestamp at most 300 s
   from now, v1 only when ``media.job_webhook_accept_v1`` is on, unsigned only while no
   secret is set. Only jobs this router watched are acted on; an id it did not queue is
   ignored, and a second delivery of the same job is ignored too.
3. **Keep.** The job's files go through the same handling as a media_check_job result
   (pictures, sound, video and GLB stored and given signed links; other files, a .lua or
   .json, stay the server's own links), and a "ready" notice is kept for the conversation.
4. **Show.** The router cannot write into a client's chat on its own, so the notice is
   shown at the top of that conversation's next reply's media footer, once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional

log = logging.getLogger(__name__)

SECRET_KV = "media_gen_webhook_secret"
MAX_SKEW = 300.0                      # seconds a signed timestamp may be away from now
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS mg_job_watch (
      job_id TEXT PRIMARY KEY, server TEXT, tool TEXT, label TEXT, conversation TEXT,
      persona TEXT, created_ts REAL, status TEXT, event TEXT, ready_ts REAL, shown_ts REAL,
      notice TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_mg_job_watch_conv ON mg_job_watch(conversation, status)",
]


def _ensure(db) -> None:
    # the mark lives on the database object itself, as in media_job_tool
    if getattr(db, "_mg_job_watch_ready", False):
        return
    for sql in SCHEMA:
        db.execute(sql)
    try:
        db._mg_job_watch_ready = True
    except AttributeError:                                       # a db that takes no attributes
        pass


# -- the shared secret (write-only from the UI, like an MCP server's token) ------------------

def set_secret(db, secret: str) -> None:
    if secret:
        db.kv_set(SECRET_KV, secret)
    else:
        db.kv_del(SECRET_KV)
    from foundry_training.redact import changed
    changed()


def has_secret(db) -> bool:
    return bool(db.kv_get(SECRET_KV))


def _secret(db) -> str:
    return db.kv_get(SECRET_KV) or ""


def _sig(secret: str, msg: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def sign_v2(secret: str, body: bytes, ts: int) -> str:
    """What Media_Gen sends as X-MediaGen-Signature-V2 (tests and the UI's test button)."""
    return _sig(secret, f"{ts}.".encode() + body)


def verify(db, mcfg, body: bytes, headers, now: Optional[float] = None) -> tuple[bool, str]:
    """(accepted, why). headers: any mapping with case-insensitive get (Starlette's)."""
    h = {k.lower(): v for k, v in dict(headers or {}).items()}
    secret = _secret(db)
    if not secret:
        return True, "unsigned: no webhook secret is set"
    now = time.time() if now is None else now
    v2, ts = h.get("x-mediagen-signature-v2"), h.get("x-mediagen-timestamp")
    if v2:
        try:
            t = int(str(ts or "").strip())
        except ValueError:
            return False, "the timestamp header is missing or not a number"
        if abs(now - t) > MAX_SKEW:
            return False, f"the timestamp is {int(abs(now - t))} s away from now (over {int(MAX_SKEW)} s)"
        if hmac.compare_digest(str(v2).strip(), sign_v2(secret, body, t)):
            return True, "v2 signature"
        return False, "the v2 signature does not match"
    v1 = h.get("x-mediagen-signature")
    if v1:
        if not getattr(mcfg, "job_webhook_accept_v1", False):
            return False, "v1 signature only, and media.job_webhook_accept_v1 is off"
        if hmac.compare_digest(str(v1).strip(), _sig(secret, body)):
            return True, "v1 signature"
        return False, "the v1 signature does not match"
    return False, "unsigned, and a webhook secret is set"


# -- watching the jobs a chat left running ---------------------------------------------------

def watch(svc, job_id: str, server: str, tool: str, label: str) -> None:
    """Remember a job a chat left running, with the conversation it came from. Without a
    conversation (a call from no chat) there is nowhere to bring the notice, so nothing."""
    from . import request_context
    conv = request_context.conversation()
    if not job_id or not conv:
        return
    try:
        _ensure(svc.db)
        persona = (request_context.route() or {}).get("persona") or ""
        svc.db.execute(
            "INSERT OR IGNORE INTO mg_job_watch (job_id, server, tool, label, conversation, "
            "persona, created_ts, status) VALUES (?,?,?,?,?,?,?,'watching')",
            (job_id, server, tool, label, conv, persona, time.time()))
    except Exception:                                            # noqa: BLE001
        log.exception("watching job %s failed", job_id)


def _files(job: dict) -> list[dict]:
    """The payload's files as [{key, url, mime}]: a list of dicts, or a {key: url} map."""
    raw = job.get("files")
    out: list[dict] = []
    if isinstance(raw, dict):
        raw = [{"key": k, "url": v} for k, v in raw.items()]
    for f in raw or []:
        if isinstance(f, dict) and f.get("url"):
            out.append({"key": str(f.get("key") or "file"), "url": str(f["url"]),
                        "mime": f.get("mime")})
        elif isinstance(f, str) and f.startswith("http"):
            out.append({"key": "file", "url": f, "mime": None})
    return out


async def receive(svc, payload: dict) -> dict:
    """Act on one verified delivery. Returns {"result": ...} for the response and the log."""
    from .tools.mcp_client import ToolResult
    from . import tool_media
    event = str(payload.get("event") or "")
    if event == "test":
        return {"result": "test received"}
    job = payload.get("job") if isinstance(payload.get("job"), dict) else {}
    jid = str(job.get("id") or job.get("job_id") or "")
    if not jid:
        return {"result": "ignored: no job id"}
    _ensure(svc.db)
    row = svc.db.query_one("SELECT * FROM mg_job_watch WHERE job_id=?", (jid,))
    if row is None:
        return {"result": f"ignored: job {jid} was not queued from a chat here"}
    # claim it: a repeat delivery (or two at once) finds it no longer 'watching'
    if svc.db.execute_count("UPDATE mg_job_watch SET status='receiving' WHERE job_id=? "
                            "AND status='watching'", (jid,)) != 1:
        return {"result": f"ignored: job {jid} was delivered already"}
    status = str(job.get("status") or ("failed" if event == "job.failed" else "done")).lower()
    files = _files(job)
    notice: dict[str, Any] = {"job_id": jid, "status": status, "tool": job.get("tool") or row["tool"],
                              "name": job.get("name") or "", "warning": job.get("warning") or "",
                              "error": job.get("error") or "", "private": bool(job.get("private")),
                              "seconds": job.get("seconds"), "label": row["label"],
                              "items": [], "links": []}
    if files and status == "done":
        # the same handling as a media_check_job result: media stored and linked, the rest
        # left as the server's own links
        lines = [f"job_id: {jid}", f"STATUS: {status}", f"tool: {notice['tool']}",
                 "Files:", *[f"  {f['key']}: {f['url']}" for f in files]]
        rich = ToolResult([{"type": "text", "text": "\n".join(lines)}],
                          structured={"job_id": jid, "status": status, "tool": notice["tool"],
                                      "files": files})
        try:
            cap = await tool_media.store_result(svc, row["server"], notice["tool"], None, rich)
            notice["items"] = [[i.job_id, i.index, i.mime, i.bytes, i.label] for i in cap.items]
            stored_urls = _stored_urls(svc, cap.items)
            notice["links"] = _leftover_links(files, stored_urls)
        except Exception:                                        # noqa: BLE001
            log.exception("storing the files of job %s failed", jid)
            notice["links"] = [[f["key"], f["url"]] for f in files][:8]
    svc.db.execute("UPDATE mg_job_watch SET status='ready', event=?, ready_ts=?, notice=? "
                   "WHERE job_id=?", (event, time.time(), json.dumps(notice), jid))
    svc.db.log_event("info", "media", f"Media_Gen job {jid} {status}: a notice waits for its chat",
                     f"{notice['tool']} {notice['name']}".strip())
    return {"result": f"job {jid} {status}: kept for its conversation"}


def _leftover_links(files: list, stored: set) -> list:
    """[[key, url]] of the files worth a link in the notice: what was not stored and is a
    download (script, data, model, document, subtitle) or a detailed mesh. Side copies of
    the result (each shot of a music video, keyframes, a contact sheet) are left out; at
    most 8."""
    from . import tool_media
    out = []
    for f in files:
        u = f["url"]
        if u in stored:
            continue
        name = u.split("?", 1)[0].rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        mime = f.get("mime")
        detail = ext == "glb" and ("detail" in (f.get("key") or "") or "_detail" in name)
        if detail or ext in tool_media.DOWNLOAD_EXT or (mime and not tool_media._shown_type(mime)):
            out.append([f["key"], u])
    return out[:8]


def _stored_urls(svc, items) -> set:
    """The source URLs of the files store_result just copied."""
    from .media import _jl
    out: set = set()
    rows = {i.job_id for i in items}
    for rid in rows:
        r = svc.db.query_one("SELECT artifacts FROM media_jobs WHERE id=?", (rid,)) or {}
        for a in _jl(r.get("artifacts"), []):
            if a.get("source_url"):
                out.add(a["source_url"])
    return out


def take_ready(svc, conversation: str) -> list:
    """The sink items for every notice waiting for this conversation, each shown once:
    a ReadyJob line, then its stored files and its other links."""
    from . import tool_media
    if not conversation:
        return []
    try:
        _ensure(svc.db)
        rows = svc.db.query("SELECT job_id, notice FROM mg_job_watch WHERE conversation=? "
                            "AND status='ready' ORDER BY ready_ts", (conversation,))
    except Exception:                                            # noqa: BLE001
        log.exception("reading the ready notices failed")
        return []
    out: list = []
    for r in rows:
        if svc.db.execute_count("UPDATE mg_job_watch SET status='shown', shown_ts=? "
                                "WHERE job_id=? AND status='ready'", (time.time(), r["job_id"])) != 1:
            continue                                             # another request showed it
        try:
            n = json.loads(r["notice"] or "{}")
        except json.JSONDecodeError:
            continue
        out.append(tool_media.ReadyJob(n.get("job_id") or r["job_id"], n.get("label") or "",
                                       n.get("status") or "", n.get("name") or "",
                                       n.get("warning") or "", n.get("error") or "",
                                       bool(n.get("private")),
                                       [tuple(x) for x in n.get("links") or []]))
        for jid, idx, mime, size, label in n.get("items") or []:
            out.append(tool_media.MediaItem(jid, int(idx), mime, int(size or 0), label))
    return out
