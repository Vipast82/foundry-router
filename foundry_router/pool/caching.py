"""Prompt caching is always on (v0.181.406, docs/PROMPT_CACHE.md).

A call that goes on with a conversation should pay for its new part only. What that takes
differs per server: a name for the conversation, marks in the request, or nothing at all. All of
it is in this one place, is put on last, and has no switch: no setting, persona option or field
of a client's request takes it away.

`WAYS` says for every kind of server what is sent and why that is enough. A kind without a line
here is an error (tests/test_caching_v406.py), so a new one cannot be added without the question
being answered.

`Book` names the conversations of clients that send no name of their own. It keeps fingerprints
(hashes, never text) of the last calls: a call that carries on a known one gets its name, any
other call a name of its own, so two conversations that begin with the same words never share one.
A client's own id gets a mark of how the conversation begins: a client can use one id for several
(a sub-agent, the call that finds a title). It also knows its own longer answers again, so the
watch over the cache sees a conversation whose beginning changes with every call (v0.181.407).
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Way:
    sends: str            # "affinity" | "cliproxy" | "openrouter" | "openai" | "llamacpp" | "marks" | ""
    says: str             # for the Backends page: how the cache is kept
    inner: bool = False   # it may make several calls inside one and answer with their sum


WAYS: dict[str, Way] = {
    "meridian": Way("affinity", "every call names its conversation, so Meridian goes on with the "
                                "same Claude session", inner=True),
    "anthropic": Way("marks", "the router marks what Anthropic is to keep, and names the "
                              "conversation for a proxy in between", inner=True),
    "cliproxyapi": Way("cliproxy", "every call names its conversation, so it stays with the same "
                                   "account", inner=True),
    "openrouter": Way("openrouter", "every call names its conversation, so it stays with the same "
                                    "provider; Claude models get their marks"),
    "openai": Way("openai", "OpenAI keeps prompts by itself and gets the conversation's name; "
                            "another server gets nothing it may not know"),
    "llamacpp": Way("llamacpp", "every call asks llama.cpp to keep the prompt"),
    "unsloth": Way("", "llama.cpp works underneath and keeps the last prompt by itself"),
    "vllm": Way("", "a start option of vLLM itself (prefix caching, on in its current versions)"),
    "ollama": Way("", "Ollama keeps the last prompt by itself"),
}


def way(flavor: Optional[str]) -> Way:
    return WAYS[flavor or "openai"]


# ------------------------------------------------------------------ which conversation

# the client headers that name ONE conversation (the others say who its parent is, or how it runs)
SESSION_IDS = ("x-session-affinity", "x-opencode-session", "x-session-id",
               "x-litellm-session-id")

_KEEP = 2000                  # conversations remembered
_PER_START = 64               # of them with one and the same beginning
_BUSY_S = 3600                # a call that never came back holds its name no longer than this
_TELLING = 120                # characters an answer needs to be nobody else's ("Done." is anybody's)
_LOOK_BACK = 40               # messages, from the newest, in which such an answer is looked for


def client_session() -> str:
    """The session id the client itself sent with this request, or ""."""
    from .. import request_context
    h = request_context.client_headers() or {}
    return next((str(h[k]) for k in SESSION_IDS if h.get(k)), "")


def _start(messages: Optional[list]) -> str:
    """How a conversation begins: its instructions and the first question. ("" = no question.)
    Claude Code's first line of instructions holds a number that changes with every call."""
    first = next((m for m in messages or [] if m.get("role") == "user"), None)
    if first is None:
        return ""
    system = next((_text(m.get("content")) for m in messages if m.get("role") == "system"), "")
    if system[:28].lower().startswith("x-anthropic-billing-header"):
        system = system.partition("\n")[2]
    return _h(system, _text(first.get("content"))).hex()[:12]


def _own_name(own: str, messages: Optional[list]) -> str:
    start = _start(messages)
    return f"{own}-{start}" if start else own


def _h(*parts: Any) -> bytes:
    m = hashlib.blake2b(digest_size=16)
    for p in parts:
        b = p if isinstance(p, bytes) else str(p).encode("utf-8", "replace")
        m.update(len(b).to_bytes(8, "big") + b)
    return m.digest()


def _text(content: Any) -> str:
    return content if isinstance(content, str) else \
        json.dumps(content, sort_keys=True, default=str) if content else ""


def _calls(tool_calls: Any) -> str:
    """Names and arguments: the ids are made up anew by some servers and clients."""
    from .protocols import _parse_arguments
    out = []
    for tc in tool_calls or []:
        f = (tc.get("function") or tc) if isinstance(tc, dict) else {}
        out.append([f.get("name"), _parse_arguments(f.get("arguments"))])
    return json.dumps(out, sort_keys=True, default=str) if out else ""


def _message(m: dict) -> bytes:
    return _h(m.get("role"), _text(m.get("content")), _calls(m.get("tool_calls")),
              *(str(i) for i in m.get("images") or []))


def _answer(content: Any, tool_calls: Any) -> bytes:
    return _h(_text(content).strip(), _calls(tool_calls))


def _telling(content: Any, tool_calls: Any) -> bytes:
    """An answer's fingerprint when it is long enough to be known again, else b"".

    (Who asked is part of it: two people's conversations are never taken for one.)"""
    from ..request_context import scoped
    text, calls = _text(content).strip(), _calls(tool_calls)
    return _h(scoped(""), text, calls) if len(text) + len(calls) >= _TELLING else b""


@dataclass
class _Conv:
    name: str
    n: int = 0                                    # messages of its last call
    last: bytes = b""                             # fingerprint of all of them
    most: bytes = b""                             # and of all but the newest
    talked: bool = False                          # an answer is among all but the newest
    answer: Optional[bytes] = None                # what came back
    busy: float = 0.0                             # a call runs since then (0 = none)
    seen: float = field(default_factory=time.monotonic)


class Book:
    """Names for the conversations of clients that send none."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by: OrderedDict[bytes, list[_Conv]] = OrderedDict()
        self._sizes: OrderedDict[tuple, tuple] = OrderedDict()
        self._told: OrderedDict[bytes, tuple] = OrderedDict()     # answer -> (watched name, how long)
        self._begun: OrderedDict[str, str] = OrderedDict()        # beginning -> watched name

    def begin(self, model: str, messages: list) -> Optional[_Conv]:
        """The conversation this call goes on with, or a new one; it is busy until `end`.

        In doubt it is a new one: that costs one reading of its history, while two conversations
        under one name would spoil each other's. A name is made up, never worked out from the
        words, so after a restart nobody gets the name that another one had."""
        from .protocols import _conversation_key
        plain = _conversation_key(model, messages)
        if not plain:
            return None
        start = chain = _h(plain)
        at = [chain]
        for m in messages:
            chain = _h(chain, _message(m))
            at.append(chain)
        n, now = len(messages), time.monotonic()
        with self._lock:
            known = self._by.setdefault(start, [])
            self._by.move_to_end(start)
            found, best = None, (0, 0, 0.0)
            for c in known:
                if c.busy and now - c.busy < _BUSY_S:
                    continue                      # one conversation asks one thing at a time
                how, said = 0, messages[c.n] if c.n < n else {}
                same = said.get("role") == "assistant" and c.answer is not None and \
                    _answer(said.get("content"), said.get("tool_calls")) == c.answer
                if c.n < n and at[c.n] == c.last:
                    twin = any(o is not c and o.n == c.n and o.last == c.last for o in known)
                    # (some clients change an answer's spaces or leave out a part of it: that
                    # only matters where another conversation stood at the same point)
                    how = 4 if same else 0 if twin else 3
                elif c.n == n and at[n] == c.last and c.talked and c.answer is None:
                    how = 2                       # the same call again: the last one failed
                elif 1 < c.n < n and at[c.n - 1] == c.most and same:
                    how = 1                       # its newest message was cut since, not its answer
                if how and (how, c.n, c.seen) > best:
                    found, best = c, (how, c.n, c.seen)
            if found is None:
                found = _Conv(f"foundry-{uuid.uuid4().hex}")
                known.append(found)
                if len(known) > _PER_START:
                    known.remove(min(known, key=lambda c: c.seen))
            found.n, found.last, found.most = n, at[n], at[n - 1]
            found.talked = any(m.get("role") == "assistant" for m in messages[:-1])
            found.answer, found.busy, found.seen = None, now, now
            while len(self._by) > _KEEP:
                self._by.popitem(last=False)
            return found

    def end(self, conv: Optional[_Conv], content: Any = None, tool_calls: Any = None,
            done: bool = False) -> None:
        if conv is None:
            return
        with self._lock:
            conv.busy, conv.seen = 0.0, time.monotonic()
            conv.answer = _answer(content, tool_calls) if done else None

    # -- the same conversation, for the watch, when its beginning is another one every time --

    def followed(self, begins: str, messages: list) -> str:
        """The name the watch knows this call's conversation by: `begins` (how it begins), or,
        when that is new and one of this router's own longer answers is in its history, the name
        of the conversation that answer was given to. A conversation grows: a call that is no
        longer than the last one that went on from the same answer is another one beside it
        (several reviewers of one history). Nothing that is sent depends on it."""
        with self._lock:
            name = self._begun.get(begins)
            if name is None:
                name = begins
                for m in reversed(messages[-_LOOK_BACK:]):
                    mark = _telling(m.get("content"), m.get("tool_calls")) \
                        if m.get("role") == "assistant" else None
                    known = self._told.get(mark) if mark else None
                    if known:
                        if len(messages) > known[1]:
                            name = known[0]
                            self._told[mark] = (name, len(messages))
                        break
                self._begun[begins] = name
            self._begun.move_to_end(begins)
            while len(self._begun) > 2 * _KEEP:
                self._begun.popitem(last=False)
            return name

    def told(self, name: str, content: Any, tool_calls: Any) -> None:
        mark = _telling(content, tool_calls)
        if not name or not mark:
            return
        with self._lock:
            self._told[mark] = (name, 0)
            self._told.move_to_end(mark)
            while len(self._told) > 2 * _KEEP:
                self._told.popitem(last=False)

    # -- how big a conversation was at its last call (`context_size`) --

    def size(self, name: str, model: str) -> Optional[tuple]:
        """(tokens it held, tokens it answered with, characters, pictures)"""
        with self._lock:
            return self._sizes.get((name, model))

    def note_size(self, name: str, model: str, *what: int) -> None:
        if not name or what[0] <= 0:
            return
        with self._lock:
            self._sizes[name, model] = what
            self._sizes.move_to_end((name, model))
            while len(self._sizes) > _KEEP:
                self._sizes.popitem(last=False)


# (messages, name) of the call that the pool is making right now
_naming: contextvars.ContextVar[Optional[tuple]] = contextvars.ContextVar(
    "foundry_conversation_name", default=None)


class Call:
    """One backend call: names its conversation before it, keeps the fingerprint after it."""

    def __init__(self, book: Book, model: str, messages: list):
        self.book, self.conv = book, None
        own = client_session()
        if one_time():
            # a review, a judged picture: the same question again finds its own cache, and no
            # other call waits for this one or is taken for its next turn
            # (its own steps, when it uses tools, stay together: they come after the question)
            asked = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
            self.name = f"foundry-{_h(own, *(_message(m) for m in messages[:asked + 1])).hex()}"
        elif own:
            self.name = _own_name(own, messages)
        else:
            self.conv = book.begin(model, messages)
            self.name = self.conv.name if self.conv else ""
        self.messages = messages
        self.watched = watched(model, messages)
        self.follows = bool(self.watched) and not own and not one_time()
        if self.follows:
            self.watched = book.followed(self.watched, messages)

    def use(self) -> None:
        """The protocol asks `name_of` while it builds the request."""
        _naming.set((self.messages, self.name))

    def end(self, content: Any = None, tool_calls: Any = None, done: bool = False) -> None:
        if done and self.follows:
            self.book.told(self.watched, content, tool_calls)
        if self.conv is not None:
            self.book.end(self.conv, content, tool_calls, done)
            self.conv = None


def name_of(model: str, messages: Optional[list]) -> str:
    """The name of the conversation a request belongs to ("" = it has no user message)."""
    now = _naming.get()
    if now is not None and messages is not None and now[0] is messages:
        return now[1]
    from .protocols import _conversation_key
    own = client_session()
    return _own_name(own, messages) if own else _conversation_key(model, messages or [])


ONCE = "once-"                # what the stored name of a one-time call begins with


def watched(model: str, messages: Optional[list]) -> str:
    """The conversation as it is stored for the cache watch (usage_guard.py): a hash, no text.

    Not the name that is sent. That one is new when the start of a prompt or its history changed,
    which is right for a server and would hide from the watch exactly the calls it looks for. So
    this is the client's own id alone, else how the conversation begins, whatever came of the rest
    (`Book.followed`: and when the beginning changes too, the conversation its answers belong to).
    A one-time call belongs to its question: several of them under one id, or the same words about
    another picture, are no conversation."""
    from .protocols import _conversation_key
    messages = messages or []
    own = client_session()
    name = hashlib.sha256(own.encode("utf-8", "replace")).hexdigest()[:24] if own else \
        _conversation_key(model, messages)[8:32]
    if name and one_time():
        asked = next((m for m in messages if m.get("role") == "user"), {})
        name = ONCE + _h(name, _message(asked)).hex()[:24 - len(ONCE)]
    return name


def conversation_hash(name: str) -> str:
    """The name as it goes to a server outside: a hash, no client's own id."""
    return hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:32] if name else ""


# ------------------------------------------------------------------ one-time calls

# A question asked once (a review, a judged picture): nobody goes on with it, so on a
# subscription the one-hour cache (written at twice the input price) is paid for nothing. The
# coordinator says so in a header; the call is cached for five minutes, for its repeat.
ONE_TIME_HEADER = "x-foundry-one-time"


def one_time() -> bool:
    from .. import request_context
    return request_context.one_time()


# ------------------------------------------------------------------ what goes out

def _plain(name: str) -> str:
    """A name a header takes: printable characters only."""
    return name if name.isascii() and name.isprintable() else f"foundry-{conversation_hash(name)}"


def meridian_headers(name: str, agent: Optional[str]) -> dict:
    """Its OpenCode way in reads x-session-affinity, its "passthrough" one x-litellm-session-id."""
    h = {}
    if name:
        h["x-session-affinity"] = _plain(name)
        if (agent or "").lower() == "passthrough":
            h["x-litellm-session-id"] = _plain(name)
    if one_time():
        h["x-meridian-cache-ttl"] = "5m"
    return h


def _host(url: str) -> str:
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def seal_openai(payload: dict, headers: dict, flavor: Optional[str], url: str, name: str) -> None:
    """Put on a chat request what its server needs to find the conversation again. Last of all:
    nothing that comes from a persona or a client is applied after it."""
    sends, out = way(flavor).sends, f"foundry-{conversation_hash(name)}" if name else ""
    if sends == "llamacpp":
        payload["cache_prompt"] = True
    elif sends == "cliproxy" and out:
        payload["prompt_cache_key"] = out
        headers["X-Session-ID"] = out
    elif sends == "openai" and out and (_host(url) == "openai.com"
                                        or _host(url).endswith(".openai.com")):
        payload["prompt_cache_key"] = out
    elif sends == "openrouter":
        if out:
            payload["session_id"] = out
        if _claude(payload.get("model")):
            _mark_blocks(payload.get("messages") or [])


def _claude(model: Any) -> bool:
    m = str(model or "").lower().lstrip("~")
    return m.startswith("anthropic/") or "claude" in m


def _mark_blocks(messages: list[dict]) -> None:
    """Claude at OpenRouter: the end of the instructions and the end of the conversation. A mark
    sits on a block of text, so a plain text becomes one."""
    first = next((m for m in messages if m.get("role") == "system"), None)
    last = next((m for m in reversed(messages) if m.get("role") in ("user", "tool")
                 and _last_text(m)), None)
    for m in (first, last):
        if m is None:
            continue
        if isinstance(m.get("content"), str):
            if not m["content"].strip():
                continue
            m["content"] = [{"type": "text", "text": m["content"]}]
        block = _last_text(m)
        if block:
            block["cache_control"] = {"type": "ephemeral"}


def _last_text(m: dict) -> Any:
    c = m.get("content")
    if isinstance(c, str):
        return c.strip()
    return next((b for b in reversed(c or []) if isinstance(b, dict) and b.get("type") == "text"
                 and str(b.get("text") or "").strip()), None)


# ------------------------------------------------------------------ the size of a conversation

_PICTURE = 5000               # more tokens than any picture is


def context_size(book: Optional[Book], name: str, model: str, messages: list,
                 tools: Optional[list], used: int, told: int = 0, answered: int = 0,
                 inner: bool = True) -> tuple[int, bool]:
    """(tokens in the conversation, was the server's figure set aside). `used` is what the server
    counted, `told` the size of its last inner call when it names it, `answered` the tokens of the
    answer, `inner` whether this kind of server makes calls inside one at all.

    Such a server can answer with their sum. That sum is what was used, and stays the figure for
    usage and cost; as the size of the conversation it is wrong, and a client would compact or stop
    for it. Without `told`, a figure is set aside only when the conversation cannot have grown to
    it: the turn before, its answer, and a whole token for every character that came since, and
    more than half of that again. So growth is never hidden, whatever the text is."""
    from ..context_guard import _IMAGE_TOKENS, message_chars
    from foundry_platform.tokens import JUMP, family_chars
    chars = sum(message_chars(m) for m in messages or []) + (
        len(json.dumps(tools, ensure_ascii=False, default=str)) if tools else 0)
    pictures = sum(len(m.get("images") or []) for m in messages or [])
    size, aside = used, False
    if 0 < told < used:
        size, aside = told, True
    elif used and inner and book is not None and (last := book.size(name, model)):
        before, said, had, seen = last
        more, new = max(0, chars - had), max(0, pictures - seen)
        if used > JUMP * (before + said + more + new * _PICTURE):
            size = before + int(more / family_chars(model)) + new * _IMAGE_TOKENS
            aside = True
    if book is not None:
        book.note_size(name, model, size, answered, chars, pictures)
    return size, aside
