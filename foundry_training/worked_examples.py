"""The worked example in a building session's first prompt (the coordinator's work_cards.py,
v0.181.422), found again in a captured conversation.

The first and the last line of it are always the same. An export marks a conversation that has
one, with the sprint it shows, and can leave its text out: what is left is, to the byte, the
prompt a session without one gets. A closing session has one line in its place: it is marked with
the path that line names."""

from __future__ import annotations

import re

HEAD = "## A worked example from this project (precedent, not instruction)"
TAIL = "(end of the worked example)"
CLOSING = "An accepted summary of the same kind of work, for its form: "
_LINE = re.compile(r"(?:\n\n)?" + re.escape(CLOSING) + r"`([^`\n]+)`\.(?:\n|$)")
_BLOCK = re.compile(r"(?:\n\n)?" + re.escape(HEAD) + r"\n.*?\n" + re.escape(TAIL) + r"\n?", re.S)
_CARD = re.compile(r"^\*\*(\S+?)(?::\s.*)?\*\* \(approved ", re.M)


def find(messages: list, leave_out=False) -> tuple:
    """(the messages, the sprint the example shows or ""). `leave_out`: without its text
    (True), or without it when it shows one of these sprints; the messages given are not changed."""
    card, out = "", messages
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        body = m.get("content")
        parts = body if isinstance(body, list) else [body]
        new = []
        for p in parts:
            text = p.get("text") if isinstance(p, dict) else p
            block = _BLOCK.search(text) if isinstance(text, str) and HEAD in text else None
            found = block or (_LINE.search(text) if isinstance(text, str) and CLOSING in text else None)
            if found:
                named = _CARD.search(found.group(0)) if block else found
                card = card or (named.group(1) if named else "?")
                text = text[:found.start()] + text[found.end():]
                p = {**p, "text": text} if isinstance(p, dict) else text
            new.append(p)
        if card:
            if leave_out is True or (leave_out and card.rsplit("/", 1)[-1].removesuffix(".md") in leave_out):
                out = [*messages[:i], {**m, "content": new if isinstance(body, list) else new[0]}, *messages[i + 1:]]
            break                                  # it is in the first prompt only
    return out, card
