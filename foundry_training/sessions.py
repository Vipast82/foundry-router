"""Keep-everything datasets: one example per conversation, labelled, not filtered
(v0.181.145).

The curated kinds (sft, correction) select by policy and, on a live store, kept 2
of 1,169 episodes. The `calls` kind writes one example per model call, each
repeating the conversation before it. This module writes what a fine-tune of the
whole body of work needs:

* **One example per conversation.** A session's model calls are grouped into
  conversations: a call whose messages are a prefix of a later call's is part of
  that later conversation, so only the last call of each conversation is written
  (the end of the session, and the call before each compaction). Every assistant
  turn in it is a training target.
* **Nothing is dropped for who wrote it or how it was judged.** Each example
  carries its labels in `meta`: the models that wrote it, the persona and role,
  the task, a quality `tier` (`TIERS`) with the labels
  behind it, and skill `tags` (luau, roblox_ui, roblox_studio, blender, tool_use).
  A trainer filters on those; the dataset does not.
  Not written: a call that never completed (there is no reply to learn from).
  Text that still looks like a secret is blanked in place and the example kept.
* **A long conversation becomes several examples** of at most `max_tokens`, cut
  between turns, each starting with the system prompt; a later piece opens with a
  line saying earlier turns are omitted.
* **Only the tools an example uses are listed in it** (`--tools used`, the
  default). A coding session carries 60 to 180 tool definitions, about 40,000
  tokens before the first word: measured on the live store, that alone was over a
  32,768-token example for 131 of 220 conversations, and the first run left 5,540
  conversations out. `--tools all` keeps every definition (use a larger
  `--max-tokens` with it).
* **A turn larger than a whole example is shortened in the middle** (its longest
  text, a message or what a tool call was given), with a line saying how many
  characters were left out, instead of being dropped. One that cannot be made to
  fit, and calls that name no session, are counted in the manifest's `skipped`.
* **Two files per split**, the same examples:
    chat   `{"messages": [...], "tools": [...], "meta": {...}}`  OpenAI-style
           messages with tool calls (TRL, Unsloth, Axolotl)
    text   `{"text": "...", "meta": {...}}`  the conversation rendered in Qwen
           ChatML with `<tool_call>` blocks, for any trainer that takes plain text
  With `nested="json"` (v0.181.297; the router's dataset and the CLI default)
  `tools` and `meta` are JSON strings, so the HF datasets loader reads every line
  with one schema; manifest.json lists each file's sha256.

Output folder: `<store>/datasets/<name>/` with train.jsonl, validation.jsonl,
train.text.jsonl, validation.text.jsonl, README.md and manifest.json.

Provider terms: the manifest and README repeat that outputs of hosted models are
governed by their providers' terms. Including them is the operator's decision.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from typing import Iterator, Optional

from .export import RESTRICTIONS, _render_chatml, _tokens, to_chatml
from .labels import NEGATIVE_LABELS, POSITIVE_LABELS
from .messages import neutral, neutral_tools
from . import never as _never
from . import shown as _shown

OMITTED = "(The conversation continues from earlier turns that are not shown here.)"
ELIDED = "\n… [{n:,} characters left out of this message to fit the example] …\n"
TIERS = ("verified", "accepted", "repaired", "ok", "unknown", "failed")
TIER_WORDS = {
    "verified": "one of its calls passed a gate or a review, and none was turned down",
    "accepted": "its sprint was approved and its commits are in the result; no step of it was "
                "checked by itself",
    "repaired": "it was sent back, and the work is in the result after a repair: a first try, "
                "not an example of how to do it",
    "ok": "it ended without an error, and nobody checked it",
    "unknown": "how it ended is not known",
    "failed": "it was turned down or thrown away, or ended in an error"}
_TAGS = (
    ("blender", re.compile(r"blender|\bbpy\b|\.blend\b|\.fbx\b|\.glb\b", re.I)),
    ("roblox_studio", re.compile(r"execute_luau|playtest|roblox[_ ]?studio|rojo|\.rbxl|\.rbxm", re.I)),
    ("roblox_ui", re.compile(r"ScreenGui|UIListLayout|UICorner|UIStroke|TextLabel|ImageLabel|"
                             r"Fusion\.|Roact|/ui/|\\ui\\|StarterGui", re.I)),
    ("luau", re.compile(r"\.luau?\b|--!strict|\blocal function\b|game:GetService", re.I)),
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tier_of(outcomes: list, labels: list, rated_down: bool = False, grade: str = "") -> str:
    """verified: a positive label and no negative one; failed: a negative label,
    a thumbs-down (v0.181.416), or the conversation's last call did not end ok;
    ok: the router saw it end ok, and nobody checked it; unknown: the router has
    no record of how it ended.

    `grade` (v0.181.421): what became of the whole session once its sprint was finished. It never
    changes what is `verified`. accepted: its work is in an approved sprint. repaired: it was sent
    back, and the work is in the result. dropped work is `failed`."""
    names = {l for l in labels if l}
    if rated_down:
        return "failed"
    if any(n in NEGATIVE_LABELS for n in names):
        return "repaired" if grade in ("accepted", "repaired") else "failed"
    if any(n in POSITIVE_LABELS for n in names):
        return "verified"
    if grade in ("accepted", "repaired"):
        return grade
    if grade == "dropped":
        return "failed"
    last = outcomes[-1] if outcomes else None
    if last == "ok":
        return "ok"
    return "unknown" if last in (None, "") else "failed"


def tags_of(messages: list, tools: list, task_id: Optional[str], role: Optional[str]) -> list:
    blob_parts = []
    used = False
    for m in messages:
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                used = True
                blob_parts.append(tc["name"] + " " + json.dumps(tc.get("arguments"), default=str)[:20000])
            blob_parts.append((m.get("content") or "")[:20000])
    blob = "\n".join(blob_parts)
    out = [name for name, rx in _TAGS if rx.search(blob)]
    if used:
        out.append("tool_use")
    if task_id and re.match(r"(?i)^ui[-_]", task_id) and "roblox_ui" not in out:
        out.append("roblox_ui")
    if role:
        out.append("role:" + str(role))
    return out


# v0.181.435: read from this PC for the datasets only. Past work shown in prompts and the bench suites,
# which walk the same store, do not take them
DATASETS_ONLY = ("claude_code",)


def _calls(store, pid: str, every: bool = False) -> Iterator[tuple]:
    """(session_id, [call rows]) with facts still packed (references, not text); `every`: also
    those of DATASETS_ONLY."""
    sessions = store.norm.q(
        "SELECT session_id, MIN(timestamp) AS t FROM events WHERE project_id=? AND deleted=0 "
        "AND event_type='model_call' AND session_id IS NOT NULL GROUP BY session_id ORDER BY t",
        (pid,))
    for s in sessions:
        rows = store.norm.q(
            "SELECT event_id, task_id, session_id, request_id, timestamp, actual_model, source_adapter, "
            "actual_backend, requested_persona, capture_status, facts FROM events WHERE "
            "project_id=? AND session_id=? AND deleted=0 AND event_type='model_call' "
            "ORDER BY timestamp, seq", (pid, s["session_id"]))
        if not every:
            rows = [r for r in rows if r["source_adapter"] not in DATASETS_ONLY]
            if not rows:
                continue
        for r in rows:
            r["facts"] = json.loads(r["facts"] or "{}")
        yield s["session_id"], rows


def conversations(store, calls: list) -> list:
    """The calls that END a conversation, each with the calls it contains.
    [(last_call, [(position of its reply, call)...])]"""
    usable = []
    for c in calls:
        f = c["facts"]
        if f.get("status") != "ok" or c["capture_status"] != "complete" or not f.get("messages"):
            continue
        if not (f.get("content") or f.get("tool_calls")):
            continue
        usable.append((c, store.blobs.keys(f["messages"])))
    out = []
    for i, (c, k) in enumerate(usable):
        covered = any(len(k2) > len(k) and k2[:len(k)] == k for _, k2 in usable[i + 1:])
        if covered:
            continue
        inside = [(len(k1), c1) for c1, k1 in usable[:i] if len(k1) < len(k) and k[:len(k1)] == k1]
        out.append((c, inside))
    return out


def _quality(call: dict, known) -> dict:
    """How a call ended and was rated: what was stored with it, and what the router's
    records say now. A call is stored once, so a rating given later is only in the second."""
    q = dict(call["facts"].get("quality") or {})
    rid = call.get("request_id")
    if known is not None and rid:
        if not q.get("outcome"):
            q["outcome"] = known.outcome(rid)
        rating = known.rating(rid)
        if rating is not None:
            q["feedback"] = rating
    return q


def build_example(store, last: dict, inside: list, outcome_labels: dict,
                  known=None, grades: Optional[dict] = None, mark_assumed: bool = False) -> Optional[dict]:
    """One conversation as neutral messages with authors, reasoning and labels.
    `known` (v0.181.416): the router's own records, asked per request id
    (foundry_router.training_quality.Known). `grades` ({session: grade}): what became of the
    sessions, where there is no `known` to ask. `mark_assumed`: a reply nobody recorded says so
    (a dataset asks for it; a bench case stays the one it was)."""
    f = store.unpack(last["facts"])
    raw = [m for m in (f.get("messages") or []) if isinstance(m, dict)]
    if len(raw) != len(f.get("messages") or []):
        inside = []                                   # positions would not line up
    msgs = [neutral(m) for m in raw]
    models = Counter()
    known_authors = bool(f.get("authors_known"))       # the record itself names each reply's writer
    if known_authors:
        for m, r in zip(msgs, raw):
            if isinstance(r.get("author"), dict):
                m["author"] = dict(r["author"])
            if m["role"] == "assistant" and not (m["author"] or {}).get("repeated"):
                models[(m["author"] or {}).get("model") or "?"] += 1
                if r.get("reasoning"):
                    m["reasoning"] = r["reasoning"]
    for pos, c in inside if not known_authors else []:
        if pos < len(msgs) and msgs[pos]["role"] == "assistant":
            msgs[pos]["author"] = {"kind": "model", "model": c["actual_model"]}
            r = c["facts"].get("reasoning")
            if isinstance(r, dict):
                r = store.unpack(r)
            if r:
                msgs[pos]["reasoning"] = r
            models[c["actual_model"] or "?"] += 1
    for m in msgs:
        if m["role"] == "assistant" and (m.get("author") or {}).get("kind") != "model":
            # no record of this reply: whoever wrote the last one, unless it was another
            m["author"] = {"kind": "model", "model": last["actual_model"]}
            if mark_assumed:
                m["author"]["assumed"] = True
    final = neutral({"role": "assistant", "content": f.get("content") or "",
                     "tool_calls": f.get("tool_calls")},
                    {"kind": "model", "model": last["actual_model"]})
    if f.get("reasoning"):
        final["reasoning"] = f["reasoning"]
    msgs.append(final)
    models[last["actual_model"] or "?"] += 1
    if not any(m["role"] == "user" for m in msgs):
        return None
    every = [c for _, c in inside] + [last]
    labels, outcomes, rated_down = [], [], False
    for c in every:
        q = _quality(c, known)
        outcomes.append(q.get("outcome"))
        rated_down = rated_down or (q.get("feedback") or 0) < 0
        labels += [l.get("label") for l in (q.get("labels") or [])]
        labels += outcome_labels.get(c.get("request_id") or "", [])
    tools = neutral_tools(f.get("tools"))
    sid = last["session_id"] or ""
    grade = known.grade(sid) if known is not None else (grades or {}).get(sid) or ""
    start = f.get("start") if isinstance(f.get("start"), dict) else {}
    if not start and hasattr(known, "start"):
        start = known.start(sid)
    return {"messages": msgs, "tools": tools,
            "meta": {"project_id": None, "task_id": last["task_id"],
                     "session_id": last["session_id"], "conversation_id": last["event_id"],
                     "role": f.get("role"), "persona": last["requested_persona"],
                     "models": dict(models), "backend": last["actual_backend"],
                     "calls": len(every), "first_ts": every[0]["timestamp"],
                     "last_ts": last["timestamp"],
                     "tier": tier_of(outcomes, labels, rated_down, grade), "grade": grade,
                     "rated_down": rated_down,
                     "labels": sorted({l for l in labels if l}),
                     "open_tool_calls": bool(final.get("tool_calls")),
                     # what cannot be added later (v0.181.435)
                     "source": last.get("source_adapter") or "foundry",
                     "start_commit": start.get("commit") or "", "start_commit_from": start.get("from") or "",
                     "tools_offered": _tool_set(tools), "tools_from": f.get("tools_from") or "the request",
                     "result": f.get("result") or {"ended": next((o for o in reversed(outcomes) if o), "")},
                     "prompts_by": dict(Counter((m.get("author") or {}).get("kind") or "?" for m in msgs
                                                if m["role"] == "user")) if known_authors else {},
                     "tags": tags_of(msgs, tools, last["task_id"], f.get("role"))}}


def _tool_set(tools: list) -> str:
    """The name of a list of offered tools, the same for the same definitions; "" for none."""
    return _sha(json.dumps(tools, sort_keys=True, ensure_ascii=False))[:12] if tools else ""


def writers_out(patterns) -> Optional[re.Pattern]:
    """One expression for the names of writers whose work stays out (* = anything), or None."""
    import fnmatch
    names = [str(p).strip() for p in patterns or () if str(p).strip()]
    return re.compile("|".join(fnmatch.translate(n.lower()) for n in names)) if names else None


def _not_wanted(ms: list, out: re.Pattern) -> str:
    """Why an example stays out of a dataset without some writers, or "": a reply of one of them is
    in it, or a reply nobody recorded, which anybody may have written."""
    for m in ms:
        if m["role"] == "assistant":
            a = m.get("author") or {}
            if out.match(str(a.get("model") or "").lower()):
                return "writer_left_out"
            if not a.get("model") or (a.get("assumed")):
                return "writer_not_known"
    return ""


def used_tools(messages: list, tools: list) -> list:
    """The definitions of the tools these messages call, in their original order."""
    names = {tc["name"] for m in messages for tc in (m.get("tool_calls") or [])}
    return [t for t in tools if t.get("name") in names]


def _texts(x, at=()) -> Iterator[tuple]:
    """(where, text) of every string inside a tool call's arguments."""
    if isinstance(x, str):
        yield at, x
    elif isinstance(x, (dict, list)):
        for k, v in x.items() if isinstance(x, dict) else enumerate(x):
            yield from _texts(v, (*at, k))


def _put(x, at: tuple, text: str):
    """`x` with the string at `at` replaced; nothing in `x` itself is changed."""
    if not at:
        return text
    out = dict(x) if isinstance(x, dict) else list(x)
    out[at[0]] = _put(out[at[0]], at[1:], text)
    return out


def _shorten(unit: list, over_tokens: int) -> list:
    """The unit with its longest texts cut in the middle by about `over_tokens`: a message, or
    what a tool call was given (a large file written). A cut text keeps 200 characters."""
    found = [((i, "content"), m.get("content") or "") for i, m in enumerate(unit)]
    for i, m in enumerate(unit):
        for j, tc in enumerate(m.get("tool_calls") or []):
            found += _texts(tc.get("arguments"), (i, "tool_calls", j, "arguments"))
    left = over_tokens * 3.2                    # as written in the example, where \n is two
    for at, text in sorted(found, key=lambda x: -len(x[1])):
        if len(text) < 300 or left <= 0:        # the mark would be as long as what it replaces
            break
        wide = (len(json.dumps(text, ensure_ascii=False)) - 2) / len(text) if len(at) > 2 else 1.0
        cut = min(len(text) - 200, int(left / wide) + 400)
        left -= (cut - 100) * wide
        keep = len(text) - cut
        head, tail = text[:keep * 2 // 3], text[len(text) - keep // 3:]
        unit = _put(unit, at, head + ELIDED.format(n=len(text) - len(head) - len(tail)) + tail)
    return unit


def _shortened(m: dict) -> bool:
    mark = ELIDED.split("{n:,}")[1].strip()
    return mark in (m.get("content") or "") or any(
        mark in t for tc in m.get("tool_calls") or [] for _, t in _texts(tc.get("arguments")))


def pieces(messages: list, tools: list, max_tokens: int, tok=None,
           lost: Optional[list] = None) -> list:
    """The conversation as it is when it fits; otherwise consecutive pieces of at
    most max_tokens, cut before a user turn or an assistant turn (never between a
    tool call and its result). A turn too large for a piece of its own is
    shortened in the middle (`_shorten`); nothing is left out for its size unless
    the system prompt and tools alone fill the example. Such a turn goes to `lost`."""
    def size(ms):
        return _tokens(_render_chatml(to_chatml(ms, tools)["messages"], tools), tok)[0]

    if size(messages) <= max_tokens:
        return [messages]
    head = [m for m in messages[:1] if m["role"] == "system"]
    body = messages[len(head):]
    # units: [user], or [assistant + the tool results that answer it]
    units, cur = [], []
    for m in body:
        if m["role"] in ("user", "assistant") and cur:
            units.append(cur)
            cur = []
        cur.append(m)
    if cur:
        units.append(cur)
    out, piece = [], []

    def opener():
        return head + ([] if not out else [{"role": "user", "content": OMITTED,
                                            "author": {"kind": "router", "model": None}}])
    for u in units:
        trial = opener() + piece + u
        if size(trial) <= max_tokens:
            piece += u
            continue
        if piece and any(m["role"] == "assistant" for m in piece):
            out.append(opener() + piece)
        piece = u
        for _ in range(60):                    # too large even alone: shorten it
            over = size(opener() + piece) - max_tokens
            if over <= 0:
                break
            piece, was = _shorten(piece, over), piece
            if piece is was:
                break                          # nothing left in it to cut
        if size(opener() + piece) > max_tokens:
            piece = []                         # the system prompt and tools fill the example
            if lost is not None:
                lost.append(u)
    if piece and any(m["role"] == "assistant" for m in piece):
        out.append(opener() + piece)
    return out


def _file_sha(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(4 * 1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def chat_line(chat: dict, meta: dict, nested: str = "object") -> dict:
    """One chat-format line. nested="json": `tools` (always present, "[]" when the
    example calls none) and `meta` are JSON strings, so every line has the same keys
    with the same types (v0.181.297)."""
    if nested != "json":
        return {**chat, "meta": meta}
    msgs = []
    for m in chat["messages"]:
        m = dict(m)
        for k in ("content", "reasoning_content"):     # strings in every line, never a list here
            if k in m and not isinstance(m[k], str):
                m[k] = json.dumps(m[k], ensure_ascii=False) if m[k] is not None else ""
        msgs.append(m)
    return {"messages": msgs,
            "tools": json.dumps(chat.get("tools") or [], ensure_ascii=False),
            "meta": json.dumps(meta, ensure_ascii=False)}


def _split(group: str, seed: str, fraction: float) -> str:
    h = int(_sha(f"{seed}:{group}")[:8], 16)
    return "validation" if (h / 0xFFFFFFFF) < fraction else "train"


def _find_moved(store, leave_out_clients, leave_out_call) -> None:
    """v0.181.340 (gap audit, D43): every session a left-out call began under a key, from the
    training store itself (it keeps what the capture store's retention pruned), handed to
    the test's add_moved, so that key's later calls of the session in other projects are
    left out too. A test without add_moved: nothing."""
    add = getattr(leave_out_call, "add_moved", None)
    if add is None:
        return
    rows = store.norm.q(
        "SELECT project_id, session_id, timestamp, cid FROM (SELECT project_id, session_id, "
        "timestamp, json_extract(facts, '$.client_id') AS cid FROM events WHERE deleted=0 AND "
        "event_type='model_call' AND session_id IS NOT NULL AND session_id != '') "
        "WHERE cid IS NOT NULL AND cid != ''")
    for r in rows:
        cid = str(r["cid"])
        if cid in leave_out_clients or leave_out_call(r["project_id"], cid,
                                                      r["timestamp"]) is True:
            add(cid, r["session_id"], r["timestamp"])


def export(store, projects: list, name: str = "", max_tokens: int = 32768,
           validation_fraction: float = 0.05, seed: str = "sessions-v1",
           include_reasoning: bool = True, tools: str = "used", tags: Optional[list] = None,
           tiers: Optional[list] = None, tokenizer_path: Optional[str] = None,
           known_secrets=(), out_root: Optional[str] = None, log=print,
           out_dir: Optional[str] = None, nested: str = "object",
           leave_out_clients=(), leave_out_call=None, hide_projects=(),
           bench: Optional[dict] = None, tick=None, known=None, worked_examples: bool = True,
           leave_out_writers=()) -> dict:
    """Write the keep-everything dataset for `projects`. `tags` / `tiers` narrow
    it only when given (the default is everything).

    `out_dir` writes into that folder instead of <out_root or store/datasets>/<name>.
    `nested="json"` (v0.181.297; what the router's dataset uses) writes each chat
    line's `tools` and `meta` as JSON strings, so every line has the same columns of
    the same types: the Hugging Face datasets loader (what Unsloth Studio reads JSONL
    with) infers one schema from the lines, and tool parameter schemas and the
    per-model `meta.models` counts differ from line to line.

    `leave_out_clients` (v0.181.326, D15): calls made with these keys are left out (the
    router's dataset leaves out users not ticked "include in training exports"); they stay
    in the store, tagged. `leave_out_call` (v0.181.331, D43): a test (project_id, client_id,
    timestamp) -> True for a call made in a left-out user's time.

    v0.181.372 (05/T2): a conversation of a group held out for evaluation in the same store, or
    one a bench case was cut from (`bench`: {"conversations": [...], "tasks": [...]}, the
    router's suites), goes into the validation split, never into train, with `heldout` /
    `in_bench` in its meta. Nothing is left out; the manifest lists their ids.

    `tick` (v0.181.397) is called after each session; what it raises ends the export.
    `known`: see build_example. `worked_examples`: False leaves out the text of the worked example
    a first prompt may hold (v0.181.422); its meta says in both cases which sprint it shows.

    `leave_out_writers` (v0.181.435): model names, * = anything. An example with a reply one of
    them wrote is not written. Everything stays in the store."""
    from pathlib import Path as _P

    from .export import load_tokenizer
    from . import fixed_sprints
    from .redact import Redactor
    from .worked_examples import find as worked_example
    if nested not in ("object", "json"):
        raise ValueError("nested must be 'object' or 'json'")
    redactor = Redactor(known_secrets)
    tok = load_tokenizer(tokenizer_path)
    name = name or f"all-sessions-{time.strftime('%Y%m%d-%H%M%S')}"
    out_dir = _P(out_dir) if out_dir else (store.root / "datasets" if not out_root else _P(out_root)) / name
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {(sp, kind): open(out_dir / f"{sp}{'.text' if kind == 'text' else ''}.jsonl", "w",
                              encoding="utf-8")
             for sp in ("train", "validation") for kind in ("chat", "text")}
    stats = {"sessions": 0, "conversations": 0, "examples": Counter(), "tokens": Counter(),
             "tiers": Counter(), "tags": Counter(), "models": Counter(), "skipped": Counter(),
             "pieces_of_long": 0, "redacted_again": 0, "shortened": 0}
    seen: set = set()
    from .adapters.foundry import grades_of
    from .export import _eval_groups
    held = _eval_groups(store)
    b_conv = {str(x) for x in (bench or {}).get("conversations") or []}
    b_task = {str(x) for x in (bench or {}).get("tasks") or []}
    marked = {"heldout": set(), "in_bench": set()}
    no_writer = writers_out(leave_out_writers)
    tests_out = _never.Test(store)       # the fixed test tasks, in any conversation
    families: dict = {}                  # a Claude Code session that stays out: why
    unrecorded: set = set()      # conversations left out for a reply whose model is not recorded
    tool_sets: dict = {}         # the name of an offered list -> its tools' names
    hidden: set = set()          # projects whose every call was left out (never named)
    kept_any: set = set()
    try:
        _find_moved(store, leave_out_clients, leave_out_call)
        families = tests_out.families(store, tick)
        for pid in projects:
            # calls that name no session cannot be put into conversations: they stay in the
            # store, and the manifest says how many they are
            n = store.norm.q("SELECT COUNT(*) AS n FROM events WHERE project_id=? AND deleted=0 "
                             "AND event_type='model_call' AND session_id IS NULL", (pid,))[0]["n"]
            if n:
                stats["skipped"]["calls_without_a_session"] += n
            outcome_labels: dict = defaultdict(list)
            for e in store.events(pid, "event_type='router_outcome'"):
                if e.get("request_id"):
                    outcome_labels[e["request_id"]].append(e["facts"].get("label"))
            grades = grades_of(store, pid) if known is None else None
            tests = fixed_sprints.of(store, pid)         # a test task's answer is no training
            for sid, calls in _calls(store, pid, every=True):
                if tests and any(str(c["task_id"] or "") in tests for c in calls):
                    stats["skipped"]["test_sprint"] += 1
                    continue
                if leave_out_clients or leave_out_call is not None:
                    kept, why = [], None
                    for c in calls:              # in time order: the first left out ends it
                        if str(c["facts"].get("client_id") or "") in leave_out_clients:
                            why = True
                        elif leave_out_call is not None:
                            if getattr(leave_out_call, "wants_session", False):
                                why = leave_out_call(pid, c["facts"].get("client_id"),
                                                     c.get("timestamp"), session=sid)
                            else:
                                why = leave_out_call(pid, c["facts"].get("client_id"),
                                                     c.get("timestamp"))
                        if why:
                            break
                        kept.append(c)
                    if len(kept) < len(calls):
                        late = why == "late"     # after the snapshot: the next build has it
                        stats["skipped"]["after_snapshot" if late else "left_out_user"] += \
                            len(calls) - len(kept)
                        if not late:
                            hidden.add(pid)
                    if not kept:
                        continue
                    kept_any.add(pid)
                    calls = kept
                stats["sessions"] += 1
                whole = families.get(sid, "") if calls[0]["source_adapter"] == "claude_code" else ""
                for last, inside in conversations(store, calls):
                    ex = build_example(store, last, inside, outcome_labels, known, grades, mark_assumed=True)
                    if ex is None:
                        stats["skipped"]["no_user_turn"] += 1
                        continue
                    meta = ex["meta"]
                    meta["project_id"] = pid
                    ex["messages"], meta["worked_example"] = worked_example(ex["messages"], not worked_examples or tests)
                    if tags and not set(tags) <= set(meta["tags"]):
                        stats["skipped"]["tag_filter"] += 1
                        continue
                    if tiers and meta["tier"] not in tiers:
                        stats["skipped"]["tier_filter"] += 1
                        continue
                    if why := whole or tests_out.why(ex["messages"], meta["source"]):
                        stats["skipped"][why] += 1
                        continue
                    meta["shown"] = _shown.find(ex["messages"], meta["worked_example"], meta["source"])
                    stats["conversations"] += 1
                    group = f"{pid}:{meta['task_id'] or ('session:' + (sid or ''))}"
                    sp = _split(group, seed, validation_fraction)
                    meta["heldout"] = group in held
                    meta["in_bench"] = str(meta.get("conversation_id") or "") in b_conv or \
                        bool(meta.get("task_id")) and str(meta["task_id"]) in b_task
                    if meta["heldout"]:
                        marked["heldout"].add(group)
                    if meta["in_bench"]:
                        marked["in_bench"].add(str(meta.get("conversation_id") or ""))
                    if meta["heldout"] or meta["in_bench"]:
                        sp = "validation"
                    # cut with no tool list (each piece gets only the tools it uses),
                    # or with all of them
                    cut_tools = ex["tools"] if tools == "all" else []
                    reserve = 0 if tools == "all" else min(max_tokens // 4, 6000)
                    lost: list = []
                    parts = pieces(ex["messages"], cut_tools, max_tokens - reserve, tok, lost)
                    if not parts:
                        stats["skipped"]["system_prompt_fills_the_example"] += 1
                        continue
                    if meta["tools_offered"]:
                        tool_sets.setdefault(meta["tools_offered"], [t["name"] for t in ex["tools"]])
                    if lost:
                        stats["skipped"]["turn_too_large"] += len(lost)
                    if len(parts) > 1:
                        stats["pieces_of_long"] += len(parts)
                    full_tools = ex["tools"]
                    for i, ms in enumerate(parts):
                        if no_writer is not None and (why := _not_wanted(ms, no_writer)):
                            stats["skipped"][why] += 1
                            if why == "writer_not_known":
                                unrecorded.add((pid, sid, meta.get("conversation_id") or last["event_id"]))
                            continue
                        ex["tools"] = full_tools if tools == "all" else used_tools(ms, full_tools)
                        if any(_shortened(x) for x in ms):
                            stats["shortened"] += 1
                        # anything that still looks like a secret is blanked in place and
                        # the example is kept. Done on the messages BEFORE tool-call
                        # arguments become a JSON string: blanking inside that string
                        # broke the JSON (found on the live store).
                        ms, found = redactor.obj(ms)
                        if found.count:
                            stats["redacted_again"] += 1
                        chat = to_chatml(ms, ex["tools"], None, reasoning=include_reasoning)
                        text = _render_chatml(chat["messages"], ex["tools"])
                        key = _sha(text)
                        if key in seen:
                            stats["skipped"]["duplicate"] += 1
                            continue
                        seen.add(key)
                        n = _tokens(text, tok)[0]
                        by = [x.get("author") or {} for x in ms if x["role"] == "assistant"]
                        again, by = len(by), [a for a in by if not a.get("repeated")]
                        again -= len(by)           # (it stands at the end of the part before)
                        wrote = Counter("?" if a.get("assumed") else str(a.get("model") or "?") for a in by)
                        m = {**meta, "writers": dict(wrote), "writers_assumed": sum(
                                 1 for x in ms if (x.get("author") or {}).get("assumed")),
                             **({"replies_repeated": again} if again else {}),
                             "piece": i + 1, "pieces": len(parts), "tokens": n,
                             "tokens_estimated": tok is None}
                        files[(sp, "chat")].write(json.dumps(chat_line(chat, m, nested),
                                                             ensure_ascii=False) + "\n")
                        files[(sp, "text")].write(json.dumps(
                            {"text": text, "meta": json.dumps(m, ensure_ascii=False)
                             if nested == "json" else m}, ensure_ascii=False) + "\n")
                        stats["examples"][sp] += 1
                        stats["tokens"][sp] += n
                        stats["tiers"][meta["tier"]] += 1
                        for t in meta["tags"]:
                            stats["tags"][t] += 1
                        stats["models"].update(str(a.get("model") or "?") for a in by)     # each reply once
                    if tick is not None:
                        tick()
                if tick is not None:
                    tick()
                if stats["sessions"] % 200 == 0:
                    log(f"  {stats['sessions']:,} sessions, {sum(stats['examples'].values()):,} examples")
    finally:
        for f in files.values():
            f.close()
    data_files = [f"{sp}{'.text' if kind == 'text' else ''}.jsonl"
                  for sp in ("train", "validation") for kind in ("chat", "text")]
    manifest = {
        "dataset": name, "kind": "sessions", "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "projects": [p for p in projects
                     if (p not in hidden and p not in hide_projects) or p in kept_any],
        "max_tokens": max_tokens,
        "token_count": "tokenizer" if tok is not None else "estimate (chars/3.2)",
        "tokens_are_estimates": tok is None,
        "nested_fields": ("json_strings" if nested == "json" else "objects"),
        # v0.181.297: what a trainer (or the archive) checks the files against
        "sha256": {f: _file_sha(out_dir / f) for f in data_files},
        "validation_fraction": validation_fraction, "seed": seed,
        "reasoning_included": include_reasoning, "worked_examples_kept": worked_examples,
        "filters": {"tags": tags or [], "tiers": tiers or [],
                    "writers_left_out": [str(x) for x in leave_out_writers or ()]},
        "tool_sets": tool_sets,
        "sessions": stats["sessions"], "conversations": stats["conversations"],
        "examples": dict(stats["examples"]), "tokens": dict(stats["tokens"]),
        "tiers": dict(stats["tiers"]), "tags": dict(stats["tags"].most_common()),
        "models": dict(stats["models"].most_common()), "skipped": dict(stats["skipped"]),
        "conversations_with_a_writer_not_known": len(unrecorded),
        "examples_from_long_conversations": stats["pieces_of_long"],
        "examples_redacted_again": stats["redacted_again"],
        "examples_with_a_shortened_turn": stats["shortened"], "tools": tools,
        "files": {f"{sp}{'.text' if kind == 'text' else ''}.jsonl":
                  os.path.getsize(out_dir / f"{sp}{'.text' if kind == 'text' else ''}.jsonl")
                  for sp in ("train", "validation") for kind in ("chat", "text")},
        "frontier_targets_allowed": True, "restrictions": RESTRICTIONS,
        # v0.181.372: in validation only, never in train
        "heldout_groups": sorted(marked["heldout"]),
        "bench_conversations": sorted(marked["in_bench"]),
    }
    with open(out_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    with open(out_dir / "README.md", "w", encoding="utf-8") as f:
        f.write(card(manifest))
    manifest["path"] = str(out_dir)
    return manifest


def _filter_note(m: dict) -> str:
    out = (m.get("filters") or {}).get("writers_left_out")
    return "nothing filtered out" if not out else \
        "without the examples that hold a reply of " + ", ".join(f"`{x}`" for x in out)


def _nested_note(m: dict) -> str:
    if m.get("nested_fields") != "json_strings":
        return ""
    return ("\n`tools` and `meta` are JSON strings (`json.loads` them), so every line has the same "
            "columns of the same types and `datasets.load_dataset(\"json\", ...)` reads the files "
            "as they are. Train on the assistant turns only (Unsloth: `train_on_responses_only` "
            "with the Qwen ChatML markers); the text files train on every token unless those "
            "markers are set. `manifest.json` has each file's sha256.\n")


def card(m: dict) -> str:
    def table(d):
        return "\n".join(f"| {k} | {v:,} |" for k, v in d.items()) or "| - | 0 |"
    return f"""# {m['dataset']}

Every captured conversation of {', '.join(m['projects'])}, one example per conversation,
{_filter_note(m)}. Built {m['created']} by `foundry_training.sessions`.

## Files

| File | Format |
|---|---|
| `train.jsonl`, `validation.jsonl` | `{{"messages": [...], "tools": [...], "meta": {{...}}}}`: OpenAI-style chat with tool calls |
| `train.text.jsonl`, `validation.text.jsonl` | `{{"text": "...", "meta": {{...}}}}`: the same examples rendered as Qwen ChatML with `<tool_call>` blocks |

In Unsloth Studio pick the chat files with format `chatml` (or `auto`). If the trainer
does not apply tool calls from `messages`, use the text files and train on the `text` column.
{_nested_note(m)}
Examples: {m['examples'].get('train', 0):,} train, {m['examples'].get('validation', 0):,} validation,
from {m['conversations']:,} conversations in {m['sessions']:,} sessions.
Longest example: {m['max_tokens']:,} tokens ({m['token_count']}{'; every token count here is an estimate from the character count, not a tokenizer' if m.get('tokens_are_estimates') else ''}); a longer conversation was cut
between turns into several examples ({m['examples_from_long_conversations']:,} examples came from such cuts).
Tool definitions per example: {'only the tools that example calls' if m.get('tools') != 'all' else 'all of them'}.
{m.get('examples_with_a_shortened_turn', 0):,} examples hold a turn that was shortened in the middle to fit.
Validation is split by task, so a task is never on both sides.

## Labels (in `meta` of every line)

`tier`: how the work was judged. Filter on it if you want only proven work.

| tier | examples |
|---|---|
{table(m['tiers'])}

{chr(10).join(f"* `{t}`: {w}." for t, w in TIER_WORDS.items())}

`tags`: what the conversation did.

| tag | examples |
|---|---|
{table(m['tags'])}

`models`: who wrote the assistant turns (turns written, not examples).

| model | turns |
|---|---|
{table(m['models'])}

Also in `meta`: `task_id`, `session_id`, `role`, `persona`, `labels`, `rated_down`, `calls`, `tokens`, `piece` / `pieces`,
and what cannot be added later: `start_commit` (and where it is known from), `tools_offered` (a name; `manifest.json`
lists its tools under `tool_sets`), `result`, `grade`, `writers` (who wrote the replies of this example), `replies_repeated`
(the first reply stands at the end of the part before, too: not one more to learn), `writers_assumed`
(replies nobody recorded: `?` in `writers`), `prompts_by`, and `shown`: what of past work the conversation was
shown (a worked example, past work, rules, notes, a search; "not looked at": a Claude Code session, whose own notes are
not searched). Leave those out if a model should not learn from its own examples.

## Left out

{table(m['skipped']) if m['skipped'] else 'Nothing.'}

## Use

- This dataset INCLUDES turns written by hosted models as training targets (see `models`
  above). That was the operator's decision; the providers' terms below still apply.
""" + "\n".join(f"- {r}" for r in m["restrictions"]) + "\n"


def main(argv=None) -> int:
    import argparse
    import sys

    from .store import TrainingStore
    ap = argparse.ArgumentParser(prog="foundry_training.sessions", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", default=os.environ.get("FOUNDRY_TRAINING_STORE", "~/.foundry-training"))
    ap.add_argument("--project", action="append", help="default: every project in the store")
    ap.add_argument("--name", default="")
    ap.add_argument("--max-tokens", type=int, default=32768)
    ap.add_argument("--validation", type=float, default=0.05)
    ap.add_argument("--tag", action="append")
    ap.add_argument("--tier", action="append", choices=TIERS)
    ap.add_argument("--no-reasoning", action="store_true")
    ap.add_argument("--no-worked-examples", action="store_true",
                    help="leave out the worked example a building session's first prompt may hold")
    ap.add_argument("--leave-out-writer", action="append",
                    help="a model whose replies stay out, * = anything (may be given more than once)")
    ap.add_argument("--tools", choices=("used", "all"), default="used",
                    help="tool definitions per example: the ones it calls (default), or all")
    ap.add_argument("--tokenizer")
    ap.add_argument("--out", help="write the dataset folder under this directory")
    ap.add_argument("--nested", choices=("json", "object"), default="json",
                    help="tools and meta as JSON strings (json, default: loads in HF datasets / "
                         "Unsloth Studio with one schema) or as objects")
    a = ap.parse_args(argv)
    store = TrainingStore(a.store, allow_in_repo=True)
    projects = a.project or store.projects()
    m = export(store, projects, name=a.name, max_tokens=a.max_tokens,
               validation_fraction=a.validation, include_reasoning=not a.no_reasoning,
               tools=a.tools, tags=a.tag, tiers=a.tier, tokenizer_path=a.tokenizer, out_root=a.out,
               nested=a.nested, worked_examples=not a.no_worked_examples,
               leave_out_writers=a.leave_out_writer or (),
               log=lambda s: print(time.strftime("%H:%M:%S"), s, flush=True))
    print(json.dumps({k: m[k] for k in ("path", "sessions", "conversations", "examples", "tokens",
                                        "tiers", "tags", "skipped", "files")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
