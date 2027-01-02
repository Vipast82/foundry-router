"""Claude Code's own session files on this PC, sent to the router as training records.

    python -m foundry_training.claude_code --count                        names and sizes only
    python -m foundry_training.claude_code --dry-run                      read, send nothing

Sending is the Foundry Client's work: it hands over the key and the secrets of this PC, which are taken
out of every record, as JSON on the standard input (--stdin). Without them nothing is sent.

The files are `<folder>/<project>/<session>.jsonl`, and a helper's in `.../subagents/agent-<id>.jsonl`:
one JSON object per line, one line per piece of a reply. Nothing here writes to them, moves or deletes
one; what was sent is remembered in a small file of its own. The Foundry Client runs this in small
steps when `claude_sessions.enabled` is on (off as delivered).

One record (`model_call`, the form every dataset is made from) per part of a conversation. A new part
starts where the conversation was compacted, after about PART characters, and where the person went
back and typed something else. Sent again it has the same id, so nothing is stored twice.

Kept with each: every reply's model, who wrote each prompt, the commit the work started at, the tools
that were offered, how it ended, and the commits made in it. Secrets go out before anything is sent
(redact.py, as everywhere), and the router looks once more with its own. Pictures are not sent: a line
with size and hash stands in their place. Nothing here calls a model.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from .never import MARK
from .redact import Redactor, everyday, known_here
from .schema import Event

ADAPTER = "claude_code"
PART = 2_000_000                  # characters of a conversation held and sent as one record, about
LINE = 32 * 1024 * 1024           # a longer line is counted and passed over
TEXT = 4_000_000                  # a longer text of one message is shortened in the middle
FILE = 2 * 1024 ** 3              # a larger file is reported, not read
BATCH = 4_000_000                 # characters sent at once, about
BATCH_RECORDS = 200
RECORD = 30 * 1024 * 1024         # a larger record is counted, not sent (training_mirror.MAX_BYTES)
DEFAULT_FOLDER = "~/.claude/projects"
SENDER = "claude-code"
NOTES = 40                        # of the texts the program put beside a conversation: most kept
NOTE = 20_000
AGAIN_S = 7 * 86400               # a file that could not be sent is tried again after this long
_WORKTREE = re.compile(r"/\.claude/worktrees/[^/]+.*$", re.I)
_WORKTREE_AT = re.compile(r"^.*?/\.claude/worktrees/[^/]+", re.I)
_COMMIT = re.compile(r"^\[[^\]\n]{1,200} ([0-9a-f]{7,40})\] ", re.M)
_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./+-]*$")
_HALF = re.compile("[\ud800-\udfff]")      # half a sign: a text cut in the middle of an emoji
_STOPPED = "[Request interrupted by user"
# how a part ended -> what the datasets call its outcome ("" = not known)
OUTCOME = {"answered": "ok", "went on": "ok", "error": "error"}


# ---- the files --------------------------------------------------------------------------------------

def files(folder: str) -> list:
    """[(path, size, mtime_ns)] of the session files, the oldest first."""
    out, todo = [], [os.path.expanduser(folder)]
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            todo.append(e.path)
                        elif e.name.endswith(".jsonl") and e.name != "journal.jsonl":
                            st = os.stat(e.path)
                            out.append((e.path, st.st_size, st.st_mtime_ns))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(out, key=lambda x: (x[2], x[0]))


def lines(f, counts: dict) -> Iterator[dict]:
    """The objects of a file, one line in memory at a time. The last line without an end is one
    that is still being written."""
    while True:
        raw = f.readline(LINE + 1)
        if not raw:
            return
        if not raw.endswith(b"\n"):
            if len(raw) <= LINE:
                return
            counts["too_long"] = counts.get("too_long", 0) + 1
            while raw and not raw.endswith(b"\n"):
                raw = f.readline(LINE)
            continue
        try:
            d = json.loads(raw)
        except (ValueError, RecursionError):
            counts["unreadable"] = counts.get("unreadable", 0) + 1
            continue
        if isinstance(d, dict):
            yield d


def project_of(cwd: str) -> str:
    """The name these sessions are filed under: claude-code-<folder>, a worktree under its own
    repository. Never a project of Foundry's, so they can be told apart."""
    p = _WORKTREE.sub("", str(cwd or "").replace("\\", "/").rstrip("/"))
    name = re.sub(r"[^a-z0-9]+", "-", p.rsplit("/", 1)[-1].lower()).strip("-")[:60]
    return f"claude-code-{name}" if name else "claude-code"


def _when(v) -> float:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _git(cwd: str, *args) -> tuple:
    import foundry_platform as _plat
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15, stdin=subprocess.DEVNULL, env=env,
                           creationflags=_plat.no_window_flags())
    except (OSError, subprocess.SubprocessError):
        return "", ""
    return (r.stdout.strip() if r.returncode == 0 else ""), r.stderr


def _left_behind(path: str) -> bool:
    """A worktree's folder that is no longer one: git finds the repository above it there, and that
    one's HEAD says nothing about this work."""
    m = _WORKTREE_AT.match(path)
    if not m:
        return False
    top, _ = _git(path, "rev-parse", "--show-toplevel")
    here, top = (os.path.normcase(os.path.realpath(p)) for p in (m.group(0), top or "/"))
    return not (top == here or top.startswith(here + os.sep))


def start_commit(cwd: str, branch: str, ts: float) -> dict:
    """{commit, from}: where that folder stood when the session began. git keeps the moves of a
    folder's HEAD for a while ("reflog"); else the last commit before that time, which is a guess
    when history was rewritten ("date"). {} when it cannot be told."""
    path = str(cwd or "").replace("\\", "/")
    if not ts or not path or path.startswith("//"):
        return {}
    if os.path.isdir(path) and not _left_behind(path):
        day = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")
        sha, said = _git(path, "rev-parse", "--verify", "--quiet", f"HEAD@{{{day}}}")
        if re.fullmatch(r"[0-9a-f]{40,64}", sha) and "only goes back" not in said:
            return {"commit": sha, "from": "reflog"}
        names = ["HEAD"]
    else:                                     # a worktree that is gone: its repository
        path, names = _WORKTREE.sub("", path), []
        if not os.path.isdir(path):
            return {}
    if _BRANCH.match(str(branch or "")) and branch != "HEAD":
        names.insert(0, f"refs/heads/{branch}")
    for name in names:
        sha, _ = _git(path, "rev-list", "-1", "--first-parent", f"--before=@{int(ts)}", name, "--")
        if re.fullmatch(r"[0-9a-f]{40,64}", sha):
            return {"commit": sha, "from": "date"}
    return {}


# ---- one session --------------------------------------------------------------------------------------

def _picture(b: dict) -> str:
    src = b.get("source") if isinstance(b.get("source"), dict) else {}
    data = src.get("data") if isinstance(src.get("data"), str) else ""
    if not data:
        return "[a picture, not kept here]"
    return (f"[a picture, not kept here: {src.get('media_type') or 'image'}, {len(data) * 3 // 4:,} bytes, "
            f"sha256 of its text {hashlib.sha256(data.encode(errors='replace')).hexdigest()[:16]}]")


def _text(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            if b.get("type") == "text":
                out.append(str(b.get("text") or ""))
            elif b.get("type") in ("image", "document"):
                out.append(_picture(b))
            elif b.get("type") == "tool_reference":
                out.append(f"[tool: {b.get('tool_name') or b.get('name') or '?'}]")
    return "\n".join(x for x in out if x)


def _dicts(x) -> list:
    return [v for v in x if isinstance(v, dict)] if isinstance(x, list) else []


class Session:
    """Reads the rows of one file in their order; `add` gives back the records that are complete."""

    def __init__(self, path: str, start: Callable[[str, str, float], dict] = start_commit,
                 part: int = PART, clean: Callable[[str], str] = lambda s: s):
        name = os.path.basename(path)[:-len(".jsonl")]
        self.helper = name.startswith("agent-")
        self.sid = name
        self.parent = ""
        self.start_fn, self.part_size = start, part
        self.clean = clean                # secrets go out of a text before it is cut
        self.start: Optional[dict] = None
        self.cwd = self.branch = self.version = self.system = ""
        self.tools: dict = {}             # name -> definition
        self.names: dict = {}             # name -> True (kept in order)
        self.notes: list = []
        self.n = 0                        # parts given out
        self.shortened = 0
        self.gone: set = set()            # rows of earlier parts
        self.row = ""
        self.asked: list = []             # typed while it worked: waits for the results of open calls
        self.next_system = ""             # the newest; a part keeps the one it began with
        self.sides: dict = {}             # row -> the helper it belongs to (older files: all in one)
        self._new()

    def _new(self, messages: Optional[list] = None) -> None:
        self.msgs: list = messages or []
        self.size = sum(self._len(m) for m in self.msgs)
        self.pos: dict = {}               # row -> how many messages there were after it
        self.open: set = set()            # calls without their result
        self.commits: list = []
        self.commit_calls: set = set()
        self.failed = 0
        self.fresh = False                # a reply that no record holds yet
        self.ended = ""
        self.last = ("", 0.0)             # of the last reply: its row, its time

    @staticmethod
    def _len(m: dict) -> int:
        return len(m.get("content") or "") + len(m.get("reasoning") or "") + sum(
            len(json.dumps(t["arguments"], default=str)) for t in m.get("tool_calls") or ())

    def _cut(self, text: str) -> str:
        if len(text) <= TEXT:
            return text
        self.shortened += 1
        text = self.clean(text)
        if len(text) <= TEXT:
            return text
        half = TEXT // 2
        return text[:half] + f"\n[{len(text) - 2 * half:,} characters left out here]\n" + text[-half:]

    def _put(self, m: dict) -> None:
        m["content"] = self._cut(m.get("content") or "")
        self.msgs.append(m)
        self.size += self._len(m)

    # -- the rows --------------------------------------------------------------------------------

    def add(self, d: dict) -> list:
        kind, out = d.get("type"), []
        if d.get("isSidechain") and not self.helper:
            return self._side(d)
        if kind in ("user", "assistant") or (kind == "system" and d.get("subtype")):
            if d.get("cwd") and not self.cwd:
                self.cwd, self.branch = str(d["cwd"]), str(d.get("gitBranch") or "")
                self.version = str(d.get("version") or "")
            if self.helper and d.get("sessionId"):
                self.parent = str(d["sessionId"])
            if self.start is None and self.cwd and d.get("timestamp"):
                self.start = self.start_fn(self.cwd, self.branch, _when(d["timestamp"])) or {}
        if kind == "user" and isinstance(d.get("message"), dict):
            out = self._user(d)
        elif kind == "assistant" and isinstance(d.get("message"), dict):
            out = self._reply(d)
        elif kind == "system" and d.get("subtype") == "compact_boundary":
            out = self.end("went on")
            self._over()
        elif kind == "attachment" and isinstance(d.get("attachment"), dict):
            self._beside(d["attachment"], d)
        if d.get("uuid"):
            self.pos[str(d["uuid"])] = len(self.msgs)
            self.row = str(d["uuid"])
        return out

    def _side(self, d: dict) -> list:
        """A helper's row inside the main file (older versions): a conversation of its own."""
        side = self.sides.get(d.get("parentUuid"))
        if side is None:
            side = Session(f"{self.sid}-helper{len(set(map(id, self.sides.values()))) + 1}.jsonl",
                           self.start_fn, self.part_size, self.clean)
            side.helper, side.parent = True, self.sid
        if d.get("uuid"):
            self.sides[d["uuid"]] = side
        return side.add(d)

    def finish(self) -> list:
        """What is left at the end of the file."""
        out = self.end()
        for side in {id(s): s for s in self.sides.values()}.values():
            out += side.end()
            self.shortened += side.shortened
        return out

    def _over(self, messages: Optional[list] = None) -> None:
        """The next part begins."""
        self.gone.update(self.pos)
        self._new(messages)
        self.system = self.next_system or self.system

    def _room(self, out: list) -> None:
        """Before a new turn: a part that is long enough ends here, never between a call and its
        result, unless that never comes."""
        if self.size > self.part_size and (not self.open or self.size > 2 * self.part_size):
            out += self.end("went on")
            # the last call and its results once more: the next reply answers them
            at = max((i for i, m in enumerate(self.msgs) if m["role"] == "assistant"), default=len(self.msgs))
            tail = [{k: v for k, v in m.items() if k != "_id"} for m in self.msgs[at:]]
            if len(tail) < 2 or not tail[0].get("tool_calls") or sum(map(self._len, tail)) > self.part_size // 2:
                tail = []
            if tail:                               # it was sent with the part before: no reply to count or learn twice
                tail[0]["author"] = {**tail[0]["author"], "repeated": True}
            self._over([self._omitted(), *tail])

    @staticmethod
    def _omitted() -> dict:
        from .sessions import OMITTED
        return {"role": "user", "content": OMITTED, "author": {"kind": "program", "model": None}}

    def _user(self, d: dict) -> list:
        out: list = []
        content = d["message"].get("content")
        results = [b for b in _dicts(content) if b.get("type") == "tool_result"]
        for b in results:
            cid = str(b.get("tool_use_id") or "")
            text = _text(b.get("content"))
            m = {"role": "tool", "content": text, "tool_call_id": cid}
            if b.get("is_error"):
                m["is_error"] = True
                self.failed += 1
            elif cid in self.commit_calls:
                self.commits += [x for x in _COMMIT.findall(text) if x not in self.commits][:50]
            self.open.discard(cid)
            self._put(m)
        text = _text([b for b in content if not (isinstance(b, dict) and b.get("type") == "tool_result")]
                     if isinstance(content, list) else content)
        if not text:
            return out
        if d.get("isCompactSummary"):
            out += self.end("went on")
            self._over()
        elif not results:
            out += self._back(str(d.get("parentUuid") or ""))
            self._room(out)
        if text.startswith(_STOPPED):
            self.ended = "interrupted"
        # the same text as its own row: what was typed while it worked was given to it again
        self.asked = [m for m in self.asked if m["content"] != text]
        if not self.open:
            self._asks()
        while self.msgs and self.msgs[-1].get("_typed") and self.msgs[-1]["content"] == self._cut(text):
            self.size -= self._len(self.msgs.pop())
        self._put({"role": "user", "content": text, "author": self._author(d, text)})
        return out

    def _author(self, d: dict, text: str) -> dict:
        origin = d.get("origin") if isinstance(d.get("origin"), dict) else {}
        if d.get("isCompactSummary") or self.helper or d.get("isSidechain"):
            return {"kind": "model", "model": None}        # a summary, or the orders of a helper
        if d.get("isMeta") or d.get("hostSaysNotTyped") is True or text.startswith(_STOPPED) \
                or str(origin.get("kind") or "human") not in ("human", "user"):
            return {"kind": "program", "model": None}
        return {"kind": "person", "model": None}

    def _back(self, parent: str) -> list:
        """The person went back to an earlier place: what came after it is a conversation of its own."""
        if not parent or parent == self.row:
            return []
        at = self.pos.get(parent)
        if at is None and parent not in self.gone:
            return []
        if not any(m["role"] == "assistant" for m in self.msgs[at or 0:]):
            return []
        out = self.end("taken back")
        if at is None:
            self._over([self._omitted()])
            return out
        keep = {u: n for u, n in self.pos.items() if n <= at}
        self._new(self.msgs[:at])
        self.pos = keep
        return out

    def _reply(self, d: dict) -> list:
        msg, out = d["message"], []
        if d.get("isApiErrorMessage"):
            self.ended = "error"
            return out
        model = str(msg.get("model") or "")
        if not model or model.startswith("<"):            # the program's own line, no model wrote it
            return out
        mid = str(msg.get("id") or "")
        m = next((x for x in reversed(self.msgs[-60:]) if x["role"] == "assistant" and mid
                  and x.get("_id") == mid), None)
        if m is None:                              # another piece of the same reply: what was typed waits
            if not self.open:
                self._asks()
            self._room(out)
            m = {"role": "assistant", "content": "", "_id": mid, "author": {"kind": "model", "model": model}}
            self.msgs.append(m)
        before = self._len(m)
        content = msg.get("content")
        for b in _dicts(content) if isinstance(content, list) else [{"type": "text", "text": _text(content)}]:
            kind, text = b.get("type"), b.get("text") or b.get("thinking") or ""
            if kind in ("text", "thinking") and isinstance(text, str) and text:
                key = "content" if kind == "text" else "reasoning"
                have = m.get(key) or ""
                m[key] = self._cut(f"{have}\n{text}" if have else text)
            elif kind == "tool_use" and b.get("name"):
                calls, cid = m.setdefault("tool_calls", []), str(b.get("id") or "")
                if not any(c["id"] == cid for c in calls):
                    args = b.get("input") if isinstance(b.get("input"), dict) else {}
                    calls.append({"id": cid, "name": str(b["name"]), "arguments": args})
                    self.open.add(cid)
                    self.names.setdefault(str(b["name"]), True)
                    if "commit" in str(args.get("command") or ""):
                        self.commit_calls.add(cid)
        self.size += self._len(m) - before
        # older files never say why a reply ended: one that calls nothing was the answer
        stop = msg.get("stop_reason") or ("end_turn" if m["content"] and not m.get("tool_calls") else "")
        self.ended = "answered" if stop in ("end_turn", "stop_sequence") else ""
        self.fresh = True
        self.last = (str(d.get("uuid") or mid), _when(d.get("timestamp")))
        return out

    def _asks(self) -> None:
        for m in self.asked:
            self._put(m)
        self.asked = []

    def _beside(self, a: dict, d: dict) -> None:
        """What the program put beside the conversation: its instructions, the tools, its lists, and
        what the person typed while the model was at work."""
        if a.get("type") == "queued_command":
            said = _text(a.get("prompt"))
            if said:
                typed = str(a.get("commandMode") or "prompt") == "prompt" and not self.helper
                self.asked.append({"role": "user", "content": said, "_typed": True, "author": {
                    "kind": "person" if typed else "program", "model": None}})
                # it waits for the next reply, the next prompt or the end: the last reply may go on,
                # with calls whose results come after this
            return
        for t in [*_dicts(a.get("tools")), *_dicts(a.get("entries"))]:
            if not t.get("name"):
                continue
            s = t["schema"] if isinstance(t.get("schema"), dict) else t
            p = s.get("input_schema")
            self.tools[str(t["name"])] = {
                "name": str(t["name"]), "description": str(s.get("description") or t.get("description") or ""),
                "parameters": p if isinstance(p, dict) else {"type": "object", "properties": {}}}
        for n in a.get("addedNames") if a.get("type") == "deferred_tools_delta" and isinstance(
                a.get("addedNames"), list) else []:
            self.names.setdefault(str(n), True)
        if isinstance(a.get("systemPrompt"), list):
            self.next_system = self._cut("\n\n".join(str(x) for x in a["systemPrompt"] if x))
            if not any(m["role"] == "assistant" for m in self.msgs) or not self.system:
                self.system = self.next_system
        if len(self.notes) < NOTES:
            said = _text([x.get("content") for x in _dicts(d.get("rendered")) if isinstance(x.get("content"), str)])
            if said:
                self.notes.append({"kind": str(a.get("type") or "")[:60], "after": len(self.msgs),
                                   "text": said if len(said) <= NOTE else self.clean(said)[:NOTE]})

    # -- a record --------------------------------------------------------------------------------

    def end(self, how: str = "") -> list:
        """The part as it stands, as a record; [] when it holds no reply that is not sent yet.
        `how`: why it ends here, when the conversation itself did not."""
        self._asks()
        if not self.fresh:
            return []
        at = max(i for i, m in enumerate(self.msgs) if m["role"] == "assistant")
        last, after = self.msgs[at], self.msgs[at + 1:]
        clean = lambda m: {k: v for k, v in m.items() if k[0] != "_"}         # noqa: E731
        head = [{"role": "system", "content": self.system}] if self.system else []
        ended = self.ended if self.ended in ("error", "interrupted") and how != "taken back" else \
            how or self.ended or "open"
        defs = [*self.tools.values()]
        names = [n for n in self.names if n not in self.tools]
        start = self.start or {}
        self.n += 1
        self.fresh = False
        return [Event(
            ADAPTER, f"{self.sid}:{self.last[0]}", "model_call", project_of(self.cwd), self.last[1] or 0.0,
            session_id=self.sid, parent_session_id=self.parent or None, seq=self.n,
            actor_role="assistant", actor_model=last["author"]["model"], actual_backend="claude-code",
            actual_model=last["author"]["model"], source_revision=start.get("commit") or None,
            facts={"status": "ok", "purpose": "claude_code", "role": "helper" if self.helper else None,
                   "authors_known": True, "messages": head + [clean(m) for m in self.msgs[:at]],
                   "content": last.get("content") or "", "tool_calls": last.get("tool_calls") or [],
                   "reasoning": last.get("reasoning") or "",
                   "tools": defs + [{"name": n} for n in names],
                   "tools_from": "the file" if defs else "names only",
                   "start": start, "result": {"ended": ended, "commits": self.commits[:50],
                                              "failed_calls": self.failed},
                   "quality": {"outcome": OUTCOME.get(ended, "")}, "after": [clean(m) for m in after],
                   "notes": self.notes, "version": self.version[:40]})]


def records(path: str, counts: dict, start=start_commit, part: int = PART,
            clean: Callable[[str], str] = lambda s: s) -> Iterator[Event]:
    """One file's records, in their order; none of a session in the folder of a fixed test task."""
    s = Session(path, start, part, clean)
    with open(path, "rb") as f:
        for d in lines(f, counts):
            if MARK in str(d.get("cwd") or ""):
                counts["test_task"] = counts.get("test_task", 0) + 1
                return
            yield from s.add(d)
    yield from s.finish()
    if s.shortened:
        counts["shortened"] = counts.get("shortened", 0) + s.shortened


# ---- the way to the router ---------------------------------------------------------------------------

class Refused(RuntimeError):
    """The router took something not; the text says why. `code`: its answer, 0 for none."""

    def __init__(self, text: str, code: int = 0):
        super().__init__(text)
        self.code = code


class Router:
    def __init__(self, url: str, key: str, timeout: float = 120):
        self.url, self.key, self.timeout = url.rstrip("/"), key, timeout

    def _ask(self, path: str, body: Optional[dict] = None) -> dict:
        from foundry_platform.router_http import open_router
        req = urllib.request.Request(self.url + path, method="GET" if body is None else "POST",
                                     data=None if body is None else json.dumps(body, default=str).encode())
        req.add_header("content-type", "application/json")
        if self.key:
            req.add_header("authorization", f"Bearer {self.key}")
        try:
            with open_router(req, self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            said = (e.read() or b"")[:2000].decode("utf-8", "replace")
            try:
                said = str(json.loads(said)["error"])
            except (ValueError, KeyError, TypeError):
                pass                            # not one of its own answers
            raise Refused(f"the router said {e.code}: {said[:300]}", e.code) from None
        except (OSError, ValueError) as e:
            raise Refused(f"the router did not answer: {type(e).__name__}: {e}"[:300]) from None

    def held(self) -> str:
        got = self._ask(f"/v1/foundry/training/events/cursor?source={ADAPTER}&sender={SENDER}")
        if "held" not in got:
            return "the router is older than this reader: update it first"
        return str(got["held"] or "")

    def send(self, events: list, cursor: str) -> None:
        self._ask("/v1/foundry/training/events",
                  {"source": ADAPTER, "sender": SENDER, "cursor": cursor, "events": events})


def whole(o):
    """The same object with U+FFFD in place of each half sign: such a text cannot be written as UTF-8."""
    if isinstance(o, str):
        return o.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if _HALF.search(o) else o
    if isinstance(o, dict):
        return {whole(k): whole(v) for k, v in o.items()}
    return [whole(v) for v in o] if isinstance(o, (list, tuple)) else o


def _row(e: Event, redactor: Redactor) -> dict:
    d = {k: v for k, v in vars(e).items() if k != "schema_version" and v is not None}
    d["facts"], found = redactor.obj(d["facts"])
    if found.count:
        d["redaction_status"] = "redacted"
    return whole(d)


def _state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        ok = isinstance(d, dict) and isinstance(d.get("files"), dict)
        return {**d, "passed": d.get("passed") if isinstance(d.get("passed"), dict) else {}} if ok \
            else {"files": {}, "passed": {}}
    except (OSError, ValueError):
        return {"files": {}, "passed": {}}    # lost: everything is read again, and the router knows it


def _save(path: str, st: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def _passed(was, size: int, mtime: int, now: float) -> bool:
    """Whether a file that could not be sent is left alone: for a week, until it changes or until the
    program is another one."""
    from foundry_router import __version__
    return isinstance(was, list) and len(was) == 4 and was[:2] == [size, mtime] and \
        was[3] == __version__ and 0 <= now - was[2] < AGAIN_S


def run(folder: str, state: str, router: Optional[Router], minutes: float = 10, mb: float = 300,
        quiet_hours: float = 24, secrets=(), log=lambda s: None, clock=time.time, start=start_commit,
        nap=time.sleep) -> dict:
    """One step: settled files that are new or changed, oldest first, until `minutes` or `mb` are
    used up. `router` None: read and count, send and remember nothing."""
    t0, now = time.monotonic(), clock()
    st = _state(state) if state else {"files": {}, "passed": {}}
    root = os.path.expanduser(folder)
    red = Redactor(secrets)
    clean = lambda s: red.obj({"x": s})[0]["x"]                            # noqa: E731
    counts: dict = {}
    out = {"files": 0, "records": 0, "read_mb": 0.0, "sent_mb": 0.0, "left": 0, "left_mb": 0.0,
           "waiting_to_settle": 0, "too_large": 0, "changed_meanwhile": 0, "held": "", "counts": counts, "errors": []}
    todo = []
    for path, size, mtime in files(root):
        rel = os.path.relpath(path, root).replace("\\", "/")
        if st["files"].get(rel) == [size, mtime] or not size:
            continue
        if now - mtime / 1e9 < quiet_hours * 3600:
            out["waiting_to_settle"] += 1
        elif size > FILE:
            out["too_large"] += 1
        elif _passed(st["passed"].get(rel), size, mtime, now):
            out["passed"] = out.get("passed", 0) + 1
        else:
            todo.append((rel, path, size, mtime))
    batch: list = []
    big, looked, saved = [0], [0.0], [time.monotonic()]

    def send(cursor: str) -> None:
        if batch:
            if router is not None:
                t = time.monotonic()
                router.send(batch, cursor)
                # the router looks through it once more: it gets as long for everything else
                nap(min(30.0, time.monotonic() - t))
            out["records"] += len(batch)
            out["sent_mb"] += big[0] / 1e6
        batch.clear()
        big[0] = 0

    def over(rel: str, size: int, mtime: int, why: str) -> None:
        """A file is passed over, and remembered, so that it does not hold up the rest."""
        from foundry_router import __version__
        counts[why] = counts.get(why, 0) + 1
        batch.clear()
        big[0] = 0
        out["read_mb"] += size / 1e6
        if router is not None and state:
            st["passed"][rel] = [size, mtime, now, __version__]

    def keep(often: float = 2.0) -> None:
        """What was done is written down as it goes: a step can be ended from outside at any time."""
        if router is not None and state and done and time.monotonic() - saved[0] >= often:
            _save(state, st)
            saved[0] = time.monotonic()
    done = 0
    try:
        for rel, path, size, mtime in todo:
            if time.monotonic() - t0 >= minutes * 60 or (out["read_mb"] and out["read_mb"] + size / 1e6 > mb):
                break
            if router is not None and (not looked[0] or time.monotonic() - looked[0] > 5):
                looked[0] = time.monotonic()
                if why := router.held():
                    out["held"] = why
                    break
            cursor = datetime.fromtimestamp(mtime / 1e9, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                unclean = 0
                for e in records(path, counts, start, clean=clean):
                    try:
                        row = _row(e, red)
                    except Exception as x:                        # noqa: BLE001
                        unclean += 1                              # it stays here, and the page says so
                        counts["not_cleaned"] = counts.get("not_cleaned", 0) + 1
                        out["errors"] = sorted({*out["errors"], type(x).__name__})
                        continue
                    n = len(json.dumps(row, default=str))
                    if n > RECORD:
                        counts["too_large_record"] = counts.get("too_large_record", 0) + 1
                        continue
                    if batch and (big[0] + n > BATCH or len(batch) >= BATCH_RECORDS):
                        send(cursor)
                    batch.append(row)
                    big[0] += n
                send(cursor)
                now_st = os.stat(path)
            except OSError as e:
                log(f"a session file could not be read: {type(e).__name__}")
                counts["not_read"] = counts.get("not_read", 0) + 1
                batch.clear()
                big[0] = 0
                done += 1
                keep()
                continue
            except Refused as e:
                # no room and no answer end the step; a file the router will not have is passed over,
                # so that it does not hold up the rest
                if e.code not in (400, 413) or router.held():
                    raise
                log(f"a session file was not taken: {e}")
                over(rel, size, mtime, "refused")
                done += 1
                keep()
                continue
            except Exception as e:                                # noqa: BLE001
                log(f"a session file could not be read: {type(e).__name__}")
                out["errors"] = sorted({*out["errors"], type(e).__name__})
                over(rel, size, mtime, "failed")
                done += 1
                keep()
                continue
            out["files"] += 1
            out["read_mb"] += size / 1e6
            done += 1
            if [now_st.st_size, now_st.st_mtime_ns] != [size, mtime]:
                out["changed_meanwhile"] += 1        # what was sent is good; it is read again
            elif router is not None and state:
                if unclean:
                    from foundry_router import __version__
                    st["passed"][rel] = [size, mtime, now, __version__]
                else:
                    st["files"][rel] = [size, mtime]
                    st["passed"].pop(rel, None)
            keep()
    except Refused as e:
        out["held"] = str(e)
    finally:
        keep(0)
    left = todo[done:]
    out["left"], out["left_mb"] = len(left), round(sum(x[2] for x in left) / 1e6, 1)
    out["read_mb"], out["sent_mb"] = round(out["read_mb"], 1), round(out["sent_mb"], 1)
    out["seconds"] = round(time.monotonic() - t0, 1)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="foundry_training.claude_code", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--folder", default=DEFAULT_FOLDER)
    ap.add_argument("--url", default="")
    ap.add_argument("--state", default="~/.foundry-coordinator/claude-sessions.json",
                    help="the small file that remembers what was sent")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--mb", type=float, default=300, help="session files read in one run, about")
    ap.add_argument("--quiet-hours", type=float, default=24, help="only files not written to for this long")
    ap.add_argument("--count", action="store_true", help="names and sizes only: how much is there")
    ap.add_argument("--dry-run", action="store_true", help="read and count, send nothing")
    ap.add_argument("--stdin", action="store_true",
                    help="read {key, secrets} as JSON from standard input (the Foundry Client does)")
    a = ap.parse_args(argv)
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    if a.count:
        every = files(a.folder)
        print(json.dumps({"files": len(every), "mb": round(sum(x[1] for x in every) / 1e6, 1)}))
        return 0
    given: dict = {}
    if a.stdin:
        try:
            given = json.loads(sys.stdin.buffer.read())
        except ValueError:
            given = {}
    if not a.dry_run and not (isinstance(given, dict) and isinstance(given.get("secrets"), list)):
        # not one record without them: what it does not know it could not take out
        print(json.dumps({"held": "this PC's secrets were not handed over, so they could not be taken out: "
                                  "the Foundry Client sends the sessions (Settings, Claude Code sessions)"}))
        return 2
    given = given if isinstance(given, dict) else {}
    key = str(given.get("key") or os.environ.get("FOUNDRY_TRAINING_KEY") or "")
    if not a.dry_run and not (a.url and key):
        print(json.dumps({"held": "no router address or no key"}))
        return 2
    secrets = {str(x) for x in given.get("secrets") or [] if not everyday(str(x))} | known_here() | {key}
    state = "" if a.dry_run else os.path.expanduser(a.state)
    if state:
        Path(state).parent.mkdir(parents=True, exist_ok=True)
    out = run(a.folder, state, None if a.dry_run else Router(a.url, key), a.minutes, a.mb, a.quiet_hours,
              secrets, log=lambda s: print(s, file=sys.stderr, flush=True))
    print(json.dumps(out))
    return 1 if out["held"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
