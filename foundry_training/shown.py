"""What a conversation was shown from past work, found again by the words Foundry itself puts there.

Only said, in `meta.shown`; nothing is taken out (the worked example's own tick does that,
worked_examples.py). So a trainer can leave such conversations out, and a model is not taught that
its own earlier answer was the right one."""

from __future__ import annotations

# the first words of each block; the tests hold them against the places that write them
PAST_WORK = "Work done here before, for requests like "                       # router: recall.CHECKED, MIXED
RULES = "Rules this project learned the hard way. "                           # router: lessons.HEAD
NOTES = "## Project memory"                                                   # coordinator: memory/slices.py
SEARCHES = ("foundry-past_find", "find_similar_work")                         # session_search.NAME; the chat's tool
_BLOCKS = (("past work", PAST_WORK), ("rules", RULES), ("notes", NOTES))


NOT_LOOKED = "not looked at"           # Claude Code puts its own notes and memory files beside the conversation


def find(messages: list, worked_example: str = "", source: str = "") -> list:
    """Of "worked example", "past work", "rules", "notes", "search": those that are in it. NOT_LOOKED
    for a Claude Code session: what that program showed from its own notes is not in the example."""
    out = ["worked example"] if worked_example else []
    said = [m.get("content") for m in messages if m.get("role") in ("system", "user")]
    out += [name for name, words in _BLOCKS if any(isinstance(t, str) and words in t for t in said)]
    if any(str(c.get("name") or "").endswith(SEARCHES) for m in messages for c in m.get("tool_calls") or ()):
        out.append("search")
    if source == "claude_code":
        out.append(NOT_LOOKED)
    return out
