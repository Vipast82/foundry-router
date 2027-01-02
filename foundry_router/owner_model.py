"""The chat with a project's watching Owner as a model (v0.181.434): `Foundry-Owner-<project>`.

It is the project's one conversation (owner_chat.py), joined from another program: the same rows, models,
usage stop and limits, and the same view for somebody who may not see the figures. Nothing here changes
anything else, and no tool is offered or taken.

Only a key of owner_keys.py comes in here, for the projects it names (none named = every project its user may
see), and only for a project whose Owner is on with "Other programs" ticked. For every other key, and for every
other project, the name is one that does not exist.

Programs send their whole transcript with every question. Only the last turn is taken from it. What a program
asks for itself (a title, tags, a summary) is answered here, without a model and without a row, but only where
its form is certain (`_programs_own`): a person's words are never taken for it, so a program nobody knows here
puts such a request into the chat.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections import deque
from typing import Any, Optional

from fastapi.responses import JSONResponse, StreamingResponse

from . import client_auth, owner_keys, owner_pics, request_context, turns
from . import owner_chat as OC
from . import owner_watch as OW
from .chat_engine import ChatError, _uj

PREFIX = "Foundry-Owner-"
SAME_S = 30             # the same request so soon after its answer, and nothing since: the program's second try
AGAIN_S = 3600          # the same for one that had no answer: then it is asked again in its place
POLL_S, KEEP_ALIVE_S = 1.0, 10.0
_ENV = ("<environment_details>", "</environment_details>")       # Kilo writes it under a person's words
# a request with one of these systems, or with a last turn of one of these forms, is the program's own. Each is
# a fixed text: Kilo's and OpenCode's for a title, Cline's for a summary, Open WebUI's tasks, and the
# three turns Kilo and OpenCode write when they shorten a talk
BODY = 64 * owner_pics.MB              # one request: a program sends the old pictures again with every message
_TITLER = "you are a title generator"
_SHORTENS = ("provide a detailed prompt for continuing our conversation above",
             "here is the conversation so far:\n\n<conversation>",
             "continue if you have next steps, or stop and ask for clarification if you are unsure")
# what Open WebUI wants back, by the name its request gives the field
_FORMS = {"title": None, "tags": [], "follow_ups": [], "queries": [], "text": ""}


def mine() -> bool:
    """Does this call carry a key that opens the chat with the Owner, and only that?"""
    return client_auth.OWNER_CHAT in (client_auth.current().get("scopes") or [])


# ------------------------------------------------------------------------------- who, and which project

def limited() -> bool:
    """The page's rule (owner_watch_api._limited): a user's key, or one limited to projects, gets no figure
    of the shared subscriptions."""
    cur = client_auth.current()
    return bool(cur.get("owner_user") or cur.get("projects"))


def names(svc) -> dict:
    """{model name: project} of what this key may talk about."""
    only = client_auth.current().get("projects") or []       # (cut to its user's own by owner_keys.find)
    return {PREFIX + pid: pid for pid, c in sorted(OW.settings(svc).items())
            if c.enabled and c.outside and (not only or pid in only)}


def _entry(svc, name: str, pid: str) -> dict:
    from .facade.openai_api import _now
    return {"id": name, "object": "model", "created": _now(), "owned_by": "foundry-router",
            "name": f"Owner of {pid}", "capabilities": {"tools": False, "vision": bool(OW.setting(svc, pid).pictures),
                                                        "reasoning": False},
            "foundry": {"kind": "owner"}}


def models(svc) -> dict:
    return {"object": "list", "data": [_entry(svc, n, p) for n, p in names(svc).items()]}


def one(svc, name: str):
    from .facade.openai_api import _not_found
    pid = names(svc).get(name)
    return _not_found(name) if pid is None else _entry(svc, name, pid)


def how(pid: str, address: str, pictures: bool = True) -> dict:
    """For the page: what another program needs, and what goes into Kilo's or OpenCode's own config."""
    from foundry_automation import owner_agent as OA
    try:
        paste = json.dumps(OA.chat_entries(address, pid, pictures), indent=2, ensure_ascii=False)
    except OA.OwnerAgentError:                     # an address that does not belong in a config file
        paste = ""
    return {"model": PREFIX + pid, "address": address + "/v1", "key_env": OA.CHAT_KEY_ENV, "paste": paste}


# ------------------------------------------------------------------------------- what the person wrote

def _without(words: str, begin: str, end: str) -> str:
    out, at = [], 0
    while (i := words.find(begin, at)) >= 0 and (j := words.find(end, i)) >= 0:
        out.append(words[at:i])
        at = j + len(end)
    return "".join(out) + words[at:]


def _programs_own(ms: list, words: str) -> bool:
    """Did the program itself write this request, and no person? Only what is certain."""
    from .facade.ollama_api import _is_client_summary_request
    low = words.strip().lower()
    return _is_client_summary_request(ms) or any(
        m.get("role") in ("system", "developer") and turns.text(m.get("content")).strip().lower()
        .startswith(_TITLER) for m in ms) \
        or low.startswith("### task:") and "<chat_history>" in low and "</chat_history>" in low \
        or len(ms) > 1 and low.startswith(_SHORTENS)


def _picture(part: dict) -> Any:
    """What stands for a picture in this part of a message, None when it is none."""
    if part.get("type") not in ("image_url", "input_image"):
        return None
    v = part.get("image_url")
    return str((v.get("url") if isinstance(v, dict) else v) or "")


def wrote(messages: Any) -> Optional[tuple[str, list, list]]:
    """(what the person wrote last, every user turn of this transcript, each without what programs add to it,
    and the pictures of the last one). Older pictures are not read: the chat has them, or never got them.
    None: the program's own request. Raises ChatError for a last turn that is no message."""
    ms = [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
    if not ms or ms[-1].get("role") != "user":
        raise ChatError("the last message must be yours", "no_message")
    last = ms[-1].get("content")
    if _programs_own(ms, turns.text(last)):
        return None
    parts = [p for p in last if isinstance(p, dict) and p.get("type") not in ("text", "input_text")] \
        if isinstance(last, list) else []
    pics = [x for p in parts if (x := _picture(p)) is not None]
    if len(pics) < len(parts):
        raise ChatError("the Owner reads text and pictures only: send this without the file", "no_file")
    said = [turns._plain({"content": _without(turns.text(m.get("content")), *_ENV)}) for m in ms
            if m.get("role") == "user"]
    if not said[-1] and not pics:
        raise ChatError("say something")
    return said[-1], said, pics


def own_request(messages: list, pid: str) -> str:
    """The answer to what the program asked for itself, in the form its request names."""
    title = f"Owner of {pid}"
    words = turns.text(messages[-1].get("content"))
    if words.lstrip().lower().startswith("### task:"):
        ask = _without(words, "<chat_history>", "</chat_history>")
        found = {k: ask.find(f'"{k}"') for k in _FORMS}
        k = min((k for k in found if found[k] >= 0), key=found.get, default="")
        if k:
            return json.dumps({k: title if k == "title" else _FORMS[k]})
    return title


# ------------------------------------------------------------------------------- one request

_GIVEN: deque = deque(maxlen=500)      # answers whose last line went out to a program (in this process)


def _mark(svc, key: str, pid: str, said: list, pics: list) -> str:
    """What a request is known by again. Too many pictures are refused before their bytes are looked at."""
    owner_pics.count(pics, OW.setting(svc, pid))
    which = [key, pid, said] + [hashlib.sha256(p.encode("utf-8", "replace")).hexdigest() for p in pics]
    return hashlib.sha256(json.dumps(which).encode("utf-8", "replace")).hexdigest()


def _found(db, pid: str, asked: str) -> tuple:
    """(the row of this request's message, the row of its answer), the newest; None where there is none."""
    p = db.query_one("SELECT id, ts FROM owner_chat_msgs WHERE project=? AND asked=? ORDER BY id DESC LIMIT 1",
                     (pid, asked))
    return p, p and db.query_one("SELECT * FROM owner_chat_msgs WHERE project=? AND answers=? ORDER BY id DESC "
                                 "LIMIT 1", (pid, p["id"]))


def _lost(pid: str, a: dict, now: float) -> bool:
    return OC.TALKING.get(pid) != a["id"] and float(a["beat"] or a["ts"]) < now - OW.GONE_S


def _known(svc, pid: str, asked: str, plain: bool, past: bool) -> tuple[int, Optional[int]]:
    """(the answer this request already has or waits for, else 0; the message to ask again, else None). A
    finished one counts only while nothing came after it: the same words later are a new question. A program
    that sends no history (`past`: this one does) has the same request for every "yes", so there it counts
    only when it was never given to the program."""
    OC._need_on(svc, pid)
    now = svc.control.clock()
    p, a = _found(svc.db, pid, asked)
    if not p:
        return 0, None
    if a and a["state"] == "running" and not _lost(pid, a, now):
        if plain and not a["open"]:                 # (it was begun with the figures, and this key lost them since)
            raise ChatError("it is answering already: wait for that answer", "running", 409)
        return a["id"], None
    if a and a["state"] == "done":
        top = svc.db.query_one("SELECT MAX(id) AS i FROM owner_chat_msgs WHERE project=?", (pid,))["i"]
        again = top == a["id"] and float(a["beat"] or a["ts"]) >= now - SAME_S and (a["open"] or not plain) \
            and (past or a["id"] not in _GIVEN)
        return (a["id"] if again else 0), None
    last = svc.db.query_one("SELECT MAX(id) AS i FROM owner_chat_msgs WHERE project=? AND role='person'", (pid,))
    return 0, p["id"] if last["i"] == p["id"] and float(p["ts"]) >= now - AGAIN_S else None


async def _begin(svc, pid: str, by: str, plain: bool, text: str, asked: str, key: str, pics: list,
                 past: bool) -> tuple:
    """(the id of the answer, the task that makes it, when it began here)."""
    for last in (False, True):
        have, again = await asyncio.to_thread(_known, svc, pid, asked, plain, past)
        if have:
            return have, None
        what = {"again": again} if again else {"text": text, "asked": asked, "pictures": pics}
        try:
            task = await OC.say(svc, pid, by, plain, key=key, **what)
        except ChatError as e:
            # the same request may have come twice at once: then the other one has its place by now
            if last or e.code not in ("running", "answered"):
                raise
            continue
        _p, a = await asyncio.to_thread(_found, svc.db, pid, asked)
        if a:
            return a["id"], task
        raise ChatError("the answer is not there any more", "no_answer", 422)
    raise AssertionError("unreachable")


async def _answer(svc, pid: str, aid: int, task: Optional[asyncio.Task]):
    """Its row, about every second while it is being made, and at last as it ended (None: it is gone)."""
    while True:
        r = await asyncio.to_thread(svc.db.query_one, "SELECT * FROM owner_chat_msgs WHERE project=? AND id=?",
                                    (pid, aid))
        if r and r["state"] == "running" and _lost(pid, r, svc.control.clock()):
            r = {**r, "state": "cut_off", "note": OC.CUT_OFF}
        ended = not r or r["state"] != "running"
        if ended:                 # the place is free a moment after the row says so: then the next question may come
            for _ in range(100):
                if OC.TALKING.get(pid) != aid:
                    break
                await asyncio.sleep(.05)
        yield r
        if ended:
            return
        if task is None or task.done():
            await asyncio.sleep(POLL_S)
        else:
            await asyncio.wait({task}, timeout=POLL_S)


def _answered(r: Optional[dict]) -> bool:
    """Is there something to answer with? That the key's own limit is reached is an answer too: a program
    shows an error's words seldom, and asks again after many of them."""
    return bool(r) and (r["state"] == "done" or r["state"] == "failed" and owner_keys.LIMIT in (r["note"] or ""))


def _text(svc, pid: str, r: dict, plain: bool) -> str:
    """The answer as the page shows it: what it said, then what it would do."""
    if r["state"] != "done":
        return f"{r['note'].rstrip('. ')}. Your message is kept in the project's chat."
    ids = OW.known(svc, pid) if plain else None
    would = []
    for w in _uj(r["would"], []) or []:
        at = OW._at(w, ids)
        parts = [OW.DO.get(w["do"], w["do"]) + (f": {at}" if at else ""), w.get("detail") or "",
                 f"Why: {w['why']}" if w.get("why") else ""]
        would.append("- " + " ".join(p.rstrip(". ") + "." for p in parts if p))
    note = f"({r['note'].rstrip('. ')}.)" if r["note"] else ""            # (who was passed over for a picture)
    return "\n\n".join(x for x in (r["text"] or "", "\n".join(["I would:", *would]) if would else "", note) if x)


def _why(r: Optional[dict]) -> dict:
    note = (r or {}).get("note") or "the answer is not there any more"
    return {"message": f"The Owner did not answer: {note.rstrip('. ')}. Your message is kept in the project's chat.",
            "type": "invalid_request_error", "code": "no_answer"}


def _err(message: str, code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "rate_limit_error" if status == 429
                                   else "invalid_request_error", "code": code}}, status_code=status)


async def chat(svc, request):
    """POST /v1/chat/completions of a key of owner_keys.py."""
    from .facade import buffered
    from .facade.openai_api import _chunk, _completion, _not_found, _now, _sse
    try:
        body = await owner_pics.body(request, svc, BODY)
    except ChatError as e:
        return _err(str(e), e.code, e.status)
    if body is None:
        return _err("the body must be a JSON object", "invalid_json", 400)
    name = str(body.get("model") or "")
    pid = (await asyncio.to_thread(names, svc)).get(name)
    if pid is None:
        return _not_found(name)
    if body.get("n") not in (None, 1):
        return _err("n > 1 is not supported: there is one answer", "unsupported_parameter", 400)
    cid, created, stream = "chatcmpl-" + uuid.uuid4().hex, _now(), bool(body.get("stream"))
    usage_apart = bool((body.get("stream_options") or {}).get("include_usage")) \
        if isinstance(body.get("stream_options"), dict) else False

    def end(text: str, t_in: int = 0, t_out: int = 0) -> list:
        """The last lines of a stream."""
        whole = _completion(cid, created, name, text, t_in, t_out)
        fin = _chunk(cid, created, name, finish="stop")
        out = [_chunk(cid, created, name, delta={"content": text}), fin]
        if usage_apart:
            out.append({**fin, "choices": [], "usage": whole["usage"]})
        else:
            fin["usage"] = whole["usage"]
        return [*map(_sse, out), "data: [DONE]\n\n"]

    first = _sse(_chunk(cid, created, name, delta={"role": "assistant"}))
    try:
        words = await asyncio.to_thread(wrote, body.get("messages"))
        if words is None:
            side = own_request(body["messages"], pid)
            return StreamingResponse(iter([first, *end(side)]), media_type="text/event-stream") if stream \
                else JSONResponse(_completion(cid, created, name, side))
        text, all_of_it, pics = words
        cur = client_auth.current()
        key = str(cur.get("client_id") or "").removeprefix(owner_keys.AS)
        if not svc.control.rate_ok(owner_keys.AS + key):
            return _err("too many messages; wait a minute", "rate_limited", 429)
        plain = limited()
        # as on the page: the person's own call, with nothing of the program's headers but a request's id
        client_auth._client.set({**cur, "personas": []})
        request_context.capture({"x-request-id": request.headers.get("x-request-id") or ""})
        past = any(isinstance(m, dict) and m.get("role") == "assistant" for m in body["messages"])
        asked = await asyncio.to_thread(_mark, svc, key, pid, all_of_it, pics)
        # a key that belongs to somebody writes in their name, an admin's too: it goes when they are deleted
        by = f"user:{cur['key_owner']}" if cur.get("key_owner") else key
        aid, task = await _begin(svc, pid, by, plain, text, asked, key, pics, past)
    except ChatError as e:
        return _not_found(name) if e.code == "off" else _err(str(e), e.code, e.status)

    async def gen():
        yield first
        said, quiet = "", 0.0
        async for r in _answer(svc, pid, aid, task):
            if r and r["state"] == "running":
                quiet += POLL_S
                if r["note"] and r["note"] != said:
                    said, quiet = r["note"], 0.0
                    yield _sse(_chunk(cid, created, name, delta={"reasoning_content": said + "\n"}))
                elif quiet >= KEEP_ALIVE_S:
                    quiet = 0.0
                    yield ": keep-alive\n\n"
            elif _answered(r):
                for line in end(await asyncio.to_thread(_text, svc, pid, r, plain), r["tokens_in"] or 0,
                                r["tokens_out"] or 0):
                    yield line
                _GIVEN.append(aid)                # (not reached when the program hung up)
            else:
                yield _sse({"error": _why(r)})
                yield "data: [DONE]\n\n"

    async def whole():
        r = None
        async for r in _answer(svc, pid, aid, task):
            pass
        if not _answered(r):
            return JSONResponse({"error": _why(r)}, status_code=422)
        if not await request.is_disconnected():
            _GIVEN.append(aid)
        return JSONResponse(_completion(cid, created, name, await asyncio.to_thread(_text, svc, pid, r, plain),
                                        r["tokens_in"] or 0, r["tokens_out"] or 0))
    if stream:
        return StreamingResponse(gen(), media_type="text/event-stream")
    return await buffered.hold_open(whole, buffered.seconds(svc))
