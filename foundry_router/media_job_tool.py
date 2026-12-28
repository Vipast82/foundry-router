"""check_media_job: a router-owned job check for personas on small models.

Small local models (Qwen class) invent Media_Gen job ids and call media_check_job in
loops. Round 18 of the Media_Gen chat test also had one check, in a fresh chat, a job
another chat had just started and answer as if it were its own. With the persona switch
``media_job_tool`` on:

* Media_Gen's own ``media_check_job`` and ``media_list_jobs`` are not offered;
* ``check_media_job(job_id)`` is, and its ``job_id`` is an ``enum`` of the job ids this
  conversation actually got from a Media_Gen tool (recorded per conversation key as the
  results come back). A conversation that has none gets no check tool at all, so it
  cannot check another chat's job;
* the call is checked against that list again (a model may ignore the enum), then
  Media_Gen's check tool runs once, with ``wait_seconds=10`` when it takes it, through
  the same media handling as any other result.

Off (the default) the tools are as before.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

SERVER = "foundry-media-jobs"         # pseudo MCP server, never synced
TOOL = "check_media_job"
HIDDEN = ("media_check_job", "media_list_jobs")
WAIT = 10
MAX_IDS = 20
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS mg_conv_jobs (
      conversation TEXT, job_id TEXT, server TEXT, tool TEXT, ts REAL,
      PRIMARY KEY (conversation, job_id))""",
]
def _ensure(db) -> None:
    # v0.181.312: the mark lives on the database object itself. A set of id(db) said "ready"
    # for a new database that got a collected one's id, and its table was never made.
    if getattr(db, "_mg_conv_jobs_ready", False):
        return
    for sql in SCHEMA:
        db.execute(sql)
    try:
        db._mg_conv_jobs_ready = True
    except AttributeError:                                       # a db that takes no attributes
        pass


def enabled(persona: Optional[dict]) -> bool:
    try:
        return bool(int((persona or {}).get("media_job_tool") or 0))
    except (TypeError, ValueError):
        return False


def record(svc, server: str, tool: str, rich) -> None:
    """Remember the job ids a Media_Gen tool gave this conversation. A job listing or a
    check is not a job this conversation started, so those are skipped."""
    from . import mg_jobs, request_context
    conv = request_context.conversation()
    if not conv or tool in HIDDEN or getattr(rich, "is_error", False):
        return
    ids = mg_jobs.job_ids(rich)
    if not ids:
        return
    try:
        _ensure(svc.db)
        now = time.time()
        for jid in ids:
            svc.db.execute("INSERT OR IGNORE INTO mg_conv_jobs (conversation, job_id, server, "
                           "tool, ts) VALUES (?,?,?,?,?)", (conv, jid, server, tool, now))
    except Exception:                                            # noqa: BLE001
        log.exception("recording the jobs of %s/%s failed", server, tool)


def conversation_jobs(svc, conv: Optional[str] = None) -> list[dict]:
    """[{job_id, server, tool}] this conversation got, newest first (at most 20)."""
    from . import request_context
    conv = request_context.conversation() if conv is None else conv
    if not conv:
        return []
    try:
        _ensure(svc.db)
        return svc.db.query("SELECT job_id, server, tool FROM mg_conv_jobs WHERE conversation=? "
                            "ORDER BY ts DESC LIMIT ?", (conv, MAX_IDS))
    except Exception:                                            # noqa: BLE001
        log.exception("reading the conversation's jobs failed")
        return []


def tooldef(jobs: list[dict]):
    from .tools.sync import ToolDef
    ids = [j["job_id"] for j in jobs]
    listed = "; ".join(f"{j['job_id']} ({j['tool']})" for j in jobs[:8])
    return ToolDef(
        name=TOOL, kind="mcp", server=SERVER, mcp_tool=TOOL, read_only=True, destructive=False,
        description=("Check a media job this conversation started (picture, sound, video, comic, "
                     "film, 3D model). Only these job ids exist here: " + listed + ". Call it "
                     "once when the user asks how a job is doing, then report what it says and "
                     "stop; never call it in a loop, and never call the tool that made the job "
                     "again."),
        parameters={"type": "object", "properties": {
            "job_id": {"type": "string", "enum": ids,
                       "description": "One of the job ids this conversation got."}},
            "required": ["job_id"]})


def apply(svc, persona: Optional[dict], tools: list) -> list:
    """The persona's tool list with Media_Gen's job tools swapped for check_media_job."""
    if not enabled(persona):
        return tools
    servers = {t.server for t in tools if (t.mcp_tool or t.name) in HIDDEN}
    if not servers:
        return tools
    out = [t for t in tools if not (t.server in servers and (t.mcp_tool or t.name) in HIDDEN)]
    jobs = [j for j in conversation_jobs(svc) if j.get("server") in servers]
    if jobs:
        out.append(tooldef(jobs))
    return out


async def run(svc, mcp, args: dict, *, sink: list, persona: Optional[str] = None,
              progress: Optional[Callable] = None):
    """Run check_media_job: the id must be one of this conversation's jobs."""
    from . import tool_media
    from .tools.mcp_client import ToolResult
    jid = str((args or {}).get("job_id") or "").strip().strip("`")
    jobs = conversation_jobs(svc)
    row = next((j for j in jobs if j["job_id"] == jid), None)
    if row is None:
        known = ", ".join(j["job_id"] for j in jobs) or "none"
        return ToolResult([{"type": "text", "text": (
            f"{jid or 'That'!s} is not a job from this conversation, so it was not checked. "
            f"Jobs this conversation started: {known}. Never make up a job id; if none "
            f"of these is the one the user means, tell them so.")}], is_error=False)
    check = (getattr(svc.config_store.config.media, "job_check_tool", "") or "").strip() \
        or "media_check_job"
    call = {"job_id": jid}
    if tool_media._check_waits(svc, row["server"], check):
        call["wait_seconds"] = WAIT
    return await tool_media.run_tool(svc, mcp, row["server"], check, call, sink=sink,
                                     persona=persona, progress=progress)
