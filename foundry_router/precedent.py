"""The two prompt additions that come out of work this router has already done:
the rules an operator approved from repeated mistakes (lessons.py) and the
earlier work retrieved for this request (recall.py).

Both were written inside the brain's worker tool loop, which is the one place
they could not reach the requests this router actually serves. A strict persona
never involves the brain, and in passthrough routing mode nothing does, so every
real Kilo request is answered by the facade's direct dispatch - which assembles
its own prompt and never ran that code. The feature could be switched on, rules
could be approved, a persona's toggle could be set, and the prompt never changed.
Nothing failed, because there was nothing to fail.

So the code lives here instead of in either caller, and both call it: the agent
for the brain-mediated paths, the facade for direct dispatch. A prompt addition
belongs to the prompt, not to one of the ways of building one (v0.181.184).

v0.181.420: both blocks are chosen once for a conversation and stay as they are, in the same
place, so a model server goes on with what it has read. What is searched for is the question a
person or a brief wrote (turns.py), and the choice is kept (prompt_kept.py). Past work is only
chosen before the first answer: what goes in front of a conversation that is under way makes
the server read all of it again. A client that
brings its own tools works on one task: its first question is the only one searched for. In a
chat a later question is a new one: what is found for it goes in front of that question, inside
its own turn, and stays there. The turn itself is not changed for anybody but the model.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from . import prompt_kept, turns

log = logging.getLogger(__name__)

__all__ = ["inject", "insert_system"]

MOST_LATER = 3             # so many later questions of a chat can bring past work into the prompt


def insert_system(messages: list, body: str) -> None:
    """Put `body` in as a system turn behind the system turns the prompt begins with, so it
    sits with the persona's own instructions rather than ahead of them, and ahead of the
    conversation rather than in it. A system turn further down does not move it."""
    at = 0
    while at < len(messages) and messages[at].get("role") == "system":
        at += 1
    messages.insert(at, {"role": "system", "content": body})


def _said(reply: Optional[dict]) -> str:
    """An answer in words that are the same on every later call."""
    from .mixed_rounds import _args, _fn
    if reply is None:
        return ""
    calls = [_fn(tc) for tc in reply.get("tool_calls") or [] if isinstance(tc, dict)]
    return "\n".join([turns.text(reply.get("content")).strip(),
                      *(f"{name} {_args(args)}" for name, args in calls)])


class _Talk:
    """The conversation a request belongs to, and what was put into its prompt so far."""

    def __init__(self, svc, persona: dict, messages: list, own_tools: bool, part: str):
        self.svc, self.own_tools = svc, own_tools
        said, cut = turns.read(messages)
        self.people = list(said.items())                    # what people and briefs wrote
        self.first = self.people[0][1] if self.people else ""
        at = next((i for i, m in enumerate(messages) if m.get("role") == "assistant"), None)
        reply = None if at is None else messages[at]
        # what was cut from a history had answers, too
        under_way = min((i for i in (at, cut) if i is not None), default=None)
        self.answered = under_way is not None
        # does the conversation begin with its first question? Not when that comes after a
        # picture without words, or after the summary of what was cut
        self.opens = bool(self.people) and (under_way is None or self.people[0][0] < under_way)
        self.size = len(messages)              # blocks go in front of all these turns
        self.conv, base, self.named = prompt_kept.conversation(
            persona, self.first, part, _said(reply) if self.answered else None)
        self.turn = prompt_kept.question(self.first)
        self.rows = prompt_kept.rows(svc.db, self.conv)
        if base and not self.rows:
            self.rows = prompt_kept.take_over(
                svc.db, self.conv, base, {self.turn, *(t for _, t, _ in self.later())}, own_tools)
        self.seen: set = set()                 # the rows this call's prompt was made from

    def base(self, kind: str) -> Optional[dict]:
        """What was chosen for this conversation. When the client cut its history (after a
        compaction the first question is another one, or none) it is what was chosen before."""
        self.seen.add((kind, self.turn))
        row = self.rows.get((kind, self.turn))
        if row is None and self.named and self.answered and ("open", self.turn) not in self.rows:
            old = [r for (k, _), r in self.rows.items() if k == kind]
            if old:
                last = max(old, key=lambda r: (r["used"] or 0, r["ts"] or ""))
                row = self.keep(kind, last["items"], last["room"])
        return row

    def anew(self, row: Optional[dict]) -> bool:
        """Is the choice for the first question to be made now?"""
        return bool(self.first) and not self.answered and (row is None or prompt_kept.old(row))

    def keep(self, kind: str, items: list, room: int, turn: str = "",
             instead_of: Optional[dict] = None) -> dict:
        if not self.conv:
            return {"items": items, "room": room}
        turn = turn or self.turn
        row = prompt_kept.keep(self.svc.db, self.conv, kind, turn, items, room, self.own_tools,
                               instead_of)
        self.rows[(kind, turn)] = row
        return row

    def later(self) -> list:
        """[(place, name, words)] of the questions after the one the conversation begins with. A
        name stands for the words and for every question before them: an edited question, or the
        same words in another branch of the chat, is another one; asked again for a new answer
        it is the same."""
        out, name = [], self.turn if self.opens else ""
        for i, words in self.people[1 if self.opens else 0:]:
            name = prompt_kept.question(words, name)
            out.append((i, name, words))
        return out


def _rules(talk: _Talk, lcfg: Any, messages: list) -> list:
    from . import lessons
    db, room = talk.svc.db, int(getattr(lcfg, "max_chars", 1500) or 1500)
    ids, dropped, held = lessons.choose(db, room, lessons.request_text(messages))
    # nobody asked anything here (a client's request for a title): nothing to keep it for
    row, now = talk.base("rules"), [[i] for i in ids]
    if row is None and not talk.first:
        row = {"items": now, "room": room}
    elif row is None or talk.anew(row):
        row = talk.keep("rules", now, room, instead_of=row)
    kept = [int(x[0]) for x in row["items"]]
    text = lessons.wording(db, kept, row["room"])
    if not text:
        return [f"lessons: {len(held)} rule(s) are scoped to other work"] if held and not ids else []
    insert_system(messages, text)
    note = f"lessons: {text.count(chr(10))} approved rule(s) in the prompt"     # one line each
    if held:
        note += f", {len(held)} scoped to other work"
    if dropped:
        note += (f", {len(dropped)} did not fit (raise lessons.max_chars): "
                 + ", ".join(str(i) for i in dropped[:8]))
    later = [i for i in ids if i not in kept]
    if later:
        note += f", {len(later)} newer from the next conversation on"
    return [note]


def _block(talk: _Talk, kind: str, turn: str, row: dict) -> tuple:
    """(the text of a kept choice of past work, a note for each piece in it). What is no longer
    in the index, or not for this caller, is out, also for good."""
    from . import recall
    names = [x[0] for x in row["items"]]
    hits = recall.still(talk.svc, names)
    gone = set(names) - {h["case_id"] for h in hits}
    if gone and talk.conv and not recall.running():       # a build renames entries on its way
        prompt_kept.drop(talk.svc.db, talk.conv, kind, turn, sorted(gone))
    sure = {x[0]: x[1] for x in row["items"]}
    was = {x[0]: x[2] for x in row["items"] if len(x) > 2}
    for h in hits:
        # checked since then: the words stay. No longer checked: they must not say it was
        if h["tier"] == "verified":
            h["tier"] = was.get(h["case_id"], h["tier"])
    text, inside = recall.fit(hits, row["room"])
    return text, [f"{h['case_id']} ({sure[h['case_id']]:.0%}"
                  f"{'' if h['tier'] == 'verified' else ', not checked'})" for h in inside]


def _items(hits: list) -> list:
    return [[h["case_id"], h["similarity"], h["tier"]] for h in hits]


async def _past(talk: _Talk, rcfg: Any, messages: list) -> list:
    from . import recall
    room = int(getattr(rcfg, "max_chars", 2000) or 2000)
    row = talk.base("past")
    if talk.anew(row):
        hits = await recall.find(talk.svc, talk.first)
        if hits is not None:
            row = talk.keep("past", _items(recall.fit(hits, room)[1]), room, instead_of=row)
        elif row is None:
            talk.keep("open", [], room)
    elif row is None and talk.answered:
        row = talk.keep("past", [], room)         # not in the middle of a conversation
    if row is None or not row["items"]:
        return []
    text, inside = _block(talk, "past", talk.turn, row)
    if text:
        insert_system(messages, text)
    return inside


async def _past_later(talk: _Talk, rcfg: Any, messages: list) -> list:
    """Past work for the later questions of a chat, each inside its own turn. The newest one is
    searched for once, before it has an answer; only work that is not in the prompt yet counts."""
    from . import recall
    asked = talk.later() if talk.conv else []
    kept = [t for _, t, _ in asked if ("turn", t) in talk.rows]
    if asked and not talk.own_tools and not any(r["task"] for r in talk.rows.values()):
        at, turn, words = asked[-1]
        shift = len(messages) - talk.size
        answered = any(m.get("role") == "assistant" for m in messages[at + shift:])
        if not answered and turn not in kept and len(kept) < MOST_LATER \
                and recall.looks_like_work(words):
            shown = {x[0] for (k, t), r in talk.rows.items() for x in r["items"]
                     if (k, t) == ("past", talk.turn) or (k == "turn" and t in kept)}
            room = int(getattr(rcfg, "max_chars", 2000) or 2000)
            most = int(getattr(rcfg, "top_k", 3) or 3)
            hits = await recall.find(talk.svc, words, top_k=most + len(shown)) or []
            inside = recall.fit([h for h in hits if h["case_id"] not in shown][:most], room)[1]
            if inside:
                talk.keep("turn", _items(inside), room, turn)
    put, notes = {}, []
    for at, turn, _ in asked:
        row = talk.rows.get(("turn", turn))
        if row:
            talk.seen.add(("turn", turn))
        if row and row["items"]:
            text, inside = _block(talk, "turn", turn, row)
            if text:
                put[at + len(messages) - talk.size] = text
                notes += inside
    for at, text in put.items():                # a new turn each: the caller's own stays as it is
        messages[at] = {**messages[at], "content": turns.add(messages[at].get("content"), text)}
    return notes


async def inject(svc: Any, persona: Optional[dict], messages: list,
                 cfg_for: Callable[[str], Any],
                 logger: Any = None, own_tools: bool = False, part: str = "") -> list[str]:
    """Add the approved rules and this conversation's precedent to `messages`, which
    is edited in place. `cfg_for` returns one section of the router's config by
    name, because the agent reaches its config through the guardrail engine and
    the facade holds it directly. `own_tools`: the client brought its tools and works
    on one task. `part`: a helper's own conversation inside this one.

    Returns one plain-language note per block added, for whoever shows route
    notes; nothing is added for a persona that has not opted in, and a lookup
    only happens when recall is on for it, so a persona with both off pays two
    attribute reads. A block that cannot be made or checked stays out: the request goes on.
    """
    notes: list[str] = []
    from . import client_auth
    if svc is None or not persona or client_auth.private():
        return notes
    from . import lessons, recall
    lcfg, rcfg = cfg_for("lessons"), cfg_for("recall")
    rules, past = lessons.on_for(lcfg, persona), recall.on_for(rcfg, persona)
    if past:
        # the coordinator put a worked example into this session's first prompt (work_cards.py):
        # that is its precedent, and past work stays out
        from .orchestration import has_work_card
        past = not has_work_card()
    if not (rules or past):
        return notes
    try:
        talk = _Talk(svc, persona, messages, own_tools, part)
        if rules:
            try:
                notes += _rules(talk, lcfg, messages)
            except Exception as e:                                # noqa: BLE001
                log.warning("approved rules left out of this call (%s)", e)
        if past:
            used = []
            for part_of in (_past, _past_later):
                try:
                    used += await part_of(talk, rcfg, messages)
                except Exception as e:                            # noqa: BLE001
                    log.warning("past work left out of this call (%s)", e)
            if used:
                notes.append("recall: " + ", ".join(used))
        prompt_kept.in_use(svc.db, talk.conv, talk.rows, talk.seen, own_tools)
    except Exception as e:                                        # noqa: BLE001
        log.warning("rules and past work: %s", e)

    if logger is not None:
        for n in notes:
            try:
                logger.record_guardrail(n)
            except Exception:                                     # noqa: BLE001
                pass                      # a note is never worth failing a request
    return notes
