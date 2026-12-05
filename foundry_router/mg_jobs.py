"""Media_Gen job reports, read one way everywhere.

Media_Gen 5.29 sends a tool result that names job ids with ``structuredContent`` as well
as text, when the client speaks MCP protocol 2025-06-18 or later (the router does since
the mcp 1.30 SDK):

* one job: ``{"job_id", "status", "tool", "library", "name", "queue_position"?,
  "progress"?, "eta"?, "files"?: [{"key", "url", "mime"}], "error"?, "warning"?,
  "notes"?: [...]}``;
* several jobs: ``{"jobs": [...]}``.

``job_info(result)`` returns those job dicts. An older Media_Gen (or any server that sends
no structured content) gets its text read with the same patterns as before, so the
router behaves exactly as it did with text only. A leading ``STOP: ... check again after
HH:MM`` line (5.29: a running job checked again within 30 s) is ignored.
"""

from __future__ import annotations

import re
from typing import Any, Optional

JOB_ID = re.compile(r"job_id:\s*([0-9a-f]{12})")
STATUS = re.compile(r"STATUS:\s*([a-z]+)", re.I)
_STOP = re.compile(r"\A\s*STOP:[^\n]*(?:\n|\Z)")
_PROGRESS = re.compile(r"^\s*progress:\s*(.+?)\s*$", re.I | re.M)
_QUEUE = re.compile(r"queue position:?\s*(\d+)|position in queue:\s*(\d+)", re.I)
# "mp4: http://..." - the word a tool put in front of a link
_FILE = re.compile(r"([A-Za-z0-9_]+):\s*(https?://[^\s<>\"'`\])}]+)")
_TOOL = re.compile(r"^\s*tool:\s*([A-Za-z0-9_]+)", re.I | re.M)
_LIBRARY = re.compile(r"^\s*library:\s*([A-Za-z0-9_-]+)", re.I | re.M)


def text_of(result: Any) -> str:
    """A result's text (or the string itself) without a leading STOP line."""
    text = result if isinstance(result, str) else (getattr(result, "text", "") or "")
    return _STOP.sub("", text, count=1)


def stop_line(result: Any) -> str:
    """The leading "STOP: ..." line of a check reply ("" = none)."""
    text = result if isinstance(result, str) else (getattr(result, "text", "") or "")
    m = _STOP.match(text)
    return m.group(0).strip() if m else ""


def _norm_files(files) -> list[dict]:
    out = []
    for f in files or []:
        if isinstance(f, dict) and f.get("url"):
            out.append({"key": str(f.get("key") or "").lower(), "url": str(f["url"]),
                        "mime": (str(f["mime"]).lower() if f.get("mime") else None)})
    return out


def _norm(job: dict) -> dict:
    d = dict(job)
    d["job_id"] = str(job.get("job_id") or "")
    d["status"] = str(job.get("status") or "").lower()
    d["files"] = _norm_files(job.get("files"))
    d["source"] = "structured"
    return d


def structured_jobs(result: Any) -> list[dict]:
    """The job dicts of a result's structuredContent ([] = none)."""
    s = getattr(result, "structured", None)
    if not isinstance(s, dict):
        return []
    if s.get("job_id"):
        return [_norm(s)]
    jobs = s.get("jobs")
    if isinstance(jobs, list):
        return [_norm(j) for j in jobs if isinstance(j, dict) and j.get("job_id")]
    return []


def parse_text(text: str) -> list[dict]:
    """Job dicts from a report's text: one per "job_id: <id>", each with the status,
    progress, queue position and labelled links found before the next job id."""
    text = text_of(text)
    marks = list(JOB_ID.finditer(text))
    out: list[dict] = []
    seen: set = set()
    for i, m in enumerate(marks):
        jid = m.group(1)
        seg = text[m.start(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        st = STATUS.search(seg)
        if jid in seen:
            # a later report of the same job (a wait's check result) updates it
            j = next(o for o in out if o["job_id"] == jid)
            if st:
                j["status"] = st.group(1).lower()
            j["files"] += [f for f in _seg_files(seg) if f["url"] not in
                           {x["url"] for x in j["files"]}]
            continue
        seen.add(jid)
        prog = _PROGRESS.search(seg)
        q = _QUEUE.search(seg)
        tool = _TOOL.search(seg)
        lib = _LIBRARY.search(seg)
        out.append({"job_id": jid, "status": st.group(1).lower() if st else "",
                    "progress": prog.group(1) if prog else None,
                    "queue_position": int(q.group(1) or q.group(2)) if q else None,
                    "tool": tool.group(1) if tool else None,
                    "library": lib.group(1) if lib else None,
                    "files": _seg_files(seg), "source": "text"})
    return out


def _seg_files(seg: str) -> list[dict]:
    files, urls = [], set()
    for m in _FILE.finditer(seg):
        url = m.group(2).rstrip(".,;:!?")
        if url not in urls:
            urls.add(url)
            files.append({"key": m.group(1).lower(), "url": url, "mime": None})
    return files


def job_info(result: Any) -> list[dict]:
    """The jobs a Media_Gen result names: structuredContent first, else its text."""
    return structured_jobs(result) or parse_text(text_of(result))


def job_ids(result: Any) -> list[str]:
    return list(dict.fromkeys(j["job_id"] for j in job_info(result) if j.get("job_id")))


def first_status(result: Any) -> str:
    """The first job's status, lower case ("" = none); what the text's first STATUS:
    line said before."""
    jobs = job_info(result)
    if jobs:
        return jobs[0].get("status") or ""
    st = STATUS.search(text_of(result))
    return st.group(1).lower() if st else ""


def file_mimes(result: Any) -> dict:
    """{url: mime} for the files a result's structuredContent lists with a type."""
    return {f["url"]: f["mime"] for j in structured_jobs(result) for f in j["files"]
            if f.get("mime")}


def file_jobs(result: Any) -> dict:
    """{url: job id} for every file the result lists."""
    out: dict = {}
    for j in job_info(result):
        for f in j.get("files") or []:
            out.setdefault(f["url"], j["job_id"])
    return out


def file_lines(result: Any) -> list[str]:
    """"key: url" lines for structured files whose link is not in the text already, so
    the text-based link handling sees every file the structured content lists."""
    text = text_of(result)
    return [f"{f['key'] or 'file'}: {f['url']}" for j in structured_jobs(result)
            for f in j["files"] if f["url"] not in text]


def percent(job: Optional[dict], text: str = "") -> Optional[str]:
    """A job's progress as "NN" percent ("" / None = unknown)."""
    for src in ((job or {}).get("progress"), text):
        if src is None:
            continue
        m = re.search(r"\b(\d{1,3}) ?%", str(src))
        if m:
            return m.group(1)
        if isinstance(src, (int, float)) and not isinstance(src, bool):
            v = float(src)
            return str(int(v * 100 if v <= 1 else v))
    return None


_STOP_AT = re.compile(r"(check again )(?:after|at) (\d{1,2}):(\d{2})(?: ?UTC)?", re.I)


def relative_stop(text: str, now=None) -> str:
    """Media_Gen 5.29's STOP line names a clock time in the server's time zone (UTC):
    "check again after 03:05". A chat user in another zone reads it wrong, so the time
    becomes "in about N minutes" (the soonest moment at or after that UTC time)."""
    import datetime as _dt
    if not text or "STOP:" not in text:
        return text
    now = now or _dt.datetime.now(_dt.timezone.utc)

    def fix(m: re.Match) -> str:
        h, mi = int(m.group(2)), int(m.group(3))
        if h > 23 or mi > 59:
            return m.group(0)
        at = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if at < now - _dt.timedelta(minutes=5):        # a time just past is "now", not tomorrow
            at += _dt.timedelta(days=1)
        import math
        mins = max(1, math.ceil((at - now).total_seconds() / 60))   # "after": never sooner
        if mins > 12 * 60:                       # not a near time: leave it as it was
            return m.group(0)
        return f"{m.group(1)}in about {mins} minute{'s' if mins != 1 else ''}"
    return _STOP_AT.sub(fix, text, count=1)
