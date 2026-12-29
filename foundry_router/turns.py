"""Who wrote a "user" turn: a person or a brief, or the client by itself (v0.181.420).

Programs put turns of their own into a conversation under the user's name: the header of a
picture a tool opened, "continue" after a compaction, the summary a compaction leaves, the
request for a title. The router writes some itself: the list of tool calls that stands for a
trimmed part, "your last turn was empty". None of them says what the conversation is about, so none of them is
searched for, kept as "what was asked", or taken for a new question.

The texts are the ones the clients send: Kilo 7.8 and OpenCode 2 (read from the installed
programs), older OpenCode, Cline (client_compaction.py), Open WebUI's task prompts, and the
router's own (context_guard.py, frontier_assist.py, brain/, the facades).
"""

from __future__ import annotations

import re

from .client_compaction import SUMMARY_PREFIX
from .media_attachments import GUIDE

MEDIA_HEAD = "attached media from tool result"
# past work the router puts in front of a question, inside its turn (precedent.py)
ADDED_START = "<past_work added_by=\"foundry-router\">\n"
ADDED_END = "\n</past_work>\n\n"

_REMINDER = ("<system-reminder>", "</system-reminder>")
# what the router writes under a turn about its attachments (media_attachments.py): the lines
# move from turn to turn as the chat goes on
_ABOUT_MEDIA = re.compile(
    r"^(?:\[Attached for media tools: [^\n]*\]|\[Media references from earlier in this chat: [^\n]*\]"
    r"|\[[^\[\]\n]{1,40} couldn't be passed to media tools: [^\n]*\]|" + re.escape(GUIDE) + r")[ \t]*$",
    re.M)
_ONLY = frozenset((                                      # the whole turn
    "what did we do so far?",
    "the following tool was executed by the user",
    "summarize the task tool output above and continue with your task."))
_TITLE = "generate a title for this conversation:"
_CUT = (                                                 # they stand where a history was cut
    "what did we do so far?",
    "the previous request exceeded the provider's size limit",
    "the previous compaction request exceeded the provider's",
    "<conversation-checkpoint>",
    SUMMARY_PREFIX.lower())
_ROUTER = (                                              # this router's own
    "[foundry context guard",
    "[foundry auditor]",
    "[foundry advisor",
    "(attached by the tool result above)",
    "(router) you replied with prose",
    "your last turn was empty: no answer and no tool call.",
    "your previous response could not be parsed",
    "the code you wrote did not pass this router's checks.",
    "you repeated a tool call you had already made.",
    "you have used every tool step for this request.",
    "tool-round limit reached: no more tools can run in this turn.",
    "tool results: [", "tool results: {",
    "earlier in this chat (summary):\n")
_CUT_CALL = re.compile(r"your call to \S+ was cut off at the output limit, so it did not run\.")
_STARTS = (
    MEDIA_HEAD, *_CUT, *_ROUTER,
    "continue if you have next steps, or stop and ask for clarification",
    "the following shell command was executed by the user:",
    _TITLE,
    "here is the conversation so far:\n\n<conversation>",
    "provide a detailed prompt for continuing our conversation above")


def text(content) -> str:
    """The words of a turn, whether it is a string or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("text"))
    return ""


def media_header(words: str) -> bool:
    """Is this the header a client puts over the picture a tool handed back?"""
    return words.strip().lower().startswith(MEDIA_HEAD)


def _by_client(words: str) -> bool:
    low = words[:300].lower()
    if low in _ONLY and len(words) <= 300 or low.startswith(_STARTS) or _CUT_CALL.match(low):
        return True
    if not low.startswith("### task:"):
        return False
    # Open WebUI's requests for a title, tags, a search query, a follow-up
    low = words.lower()
    return "<chat_history>" in low or "### chat history:" in low


def _without_reminders(words: str) -> str:
    """In one pass, however many of them are opened and never closed: every call does this."""
    begin, end = _REMINDER
    out, at = [], 0
    while (i := words.find(begin, at)) >= 0 and (j := words.find(end, i)) >= 0:
        out.append(words[at:i])
        at = j + len(end)
    return "".join(out) + words[at:] if out else words


def _plain(m: dict) -> str:
    """The words of a user turn without what programs add to it."""
    words = _ABOUT_MEDIA.sub("", _without_reminders(text(as_written(m.get("content"))))).strip()
    if words[:9].lower() == "### task:" and "</context>" in words:
        # Open WebUI's prompt for a question about documents. Only the newest turn has it, so
        # the same question reads otherwise one call later
        inner = re.search(r"<user_query>(.*?)</user_query>", words, re.S)
        words = (inner.group(1) if inner else words.rpartition("</context>")[2]).strip() or words
    return words


def asked(m: dict) -> str:
    """What a person or a brief wrote in this turn, "" when nobody did. What a client or the
    router adds to a turn (reminders, lines about attachments) is not part of it."""
    return read([m])[0].get(0, "")


def read(messages: list) -> tuple:
    """({place: what a person or a brief wrote there}, the place of the first turn that stands
    for an earlier part which was taken out, or None). Both are empty for a client's own request
    for a title, also when the question follows it as a turn of its own."""
    people, cut = {}, None
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        words = _plain(m)
        low = words[:300].lower()
        if low.startswith(_TITLE) and not people:
            return {}, None
        if low.startswith(_CUT) and cut is None:
            cut = i
        if words and not _by_client(words):
            people[i] = words
    return people, cut


def add(content, block: str):
    """A turn's content with `block` in front of it. A new value: the turn itself stays."""
    block = block.replace(ADDED_END.strip(), "</past_work >")      # it cannot end its own frame
    if isinstance(content, list):
        return [{"type": "text", "text": ADDED_START + block + ADDED_END}, *content]
    return ADDED_START + block + ADDED_END + str(content or "")


def as_written(content):
    """A turn's content as it was sent, without what `add` put in front."""
    if isinstance(content, str):
        if content.startswith(ADDED_START):
            at = content.find(ADDED_END)
            return content[at + len(ADDED_END):] if at >= 0 else content
        return content
    if isinstance(content, list) and content and isinstance(content[0], dict):
        first = str(content[0].get("text") or "")
        if first.startswith(ADDED_START):
            rest = as_written(first)
            return content[1:] if not rest else [{**content[0], "text": rest}, *content[1:]]
    return content


def all_as_written(messages):
    """The messages with every turn as it was sent; the same list when nothing was added."""
    if not isinstance(messages, list):
        return messages
    out, changed = [], False
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "user":
            was = as_written(m.get("content"))
            if was is not m.get("content"):
                m, changed = {**m, "content": was}, True
        out.append(m)
    return out if changed else messages
