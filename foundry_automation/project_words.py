"""Foundry's own sentences for a project that is not a game.

Prompts, alerts and notes are written for games. `say(x, text)` gives the same sentence for the
project `x` (a Project, a Profile or its settings): for a game the very text that came in, for any
other project with the phrases below exchanged.

Use it on a sentence of Foundry's BEFORE anything of the project is put into it: a sprint's text, a
file or a finding may be about a game, and it stays as its author wrote it. Whole phrases are
exchanged, never the word "game" alone. `assign_game_repair` is the name of an action that the
Lead's answer has to repeat: it stays."""
from __future__ import annotations

from typing import Any

from .project_kind import is_software

# (what stands in the source, what such a project reads)
PHRASES = (
    ("tools, harness, Studio/Rojo, gate or environment trouble",
     "tools, checks or environment trouble"),
    ("commands or Studio, delegate", "commands, delegate"),
    ("no more Studio or test calls", "no more test calls"),
    ("still the only writer and Studio controller", "still the only writer"),
    ("core game goal", "core goal of the project"),
    ("<game paths within the task scope>", "<project paths within the task scope>"),
    ("or by the game (file content", "or by the project (file content"),
    ("model- or game-written", "model- or project-written"),
    ("model- and game-written", "model- and project-written"),
    ("git, Studio MCP, skills", "git, skills"),
    ("Inspect the game workspace", "Inspect the project's workspace"),
    ("game workspace", "project workspace"),
    ("(the game, the Foundry-Router checkout", "(the project, the Foundry-Router checkout"),
    ("cannot be a game assignment", "cannot be an assignment in this project"),
    ("a game assignment is refused", "an assignment in this project is refused"),
    ("what a player would call broken (unreadable or cut-off text, overlaps, things under "
     "Roblox's top bar)", "what a user would call broken (unreadable or cut-off text, overlaps)"),
    ("the game's folder", "the project's folder"),
    ("focused on regressions, Roblox security (remotes, trust of client input, data) and drift",
     "focused on regressions, security (untrusted input, secrets, data) and drift"),
    ("say which are runnable pure-Lune tests and which need Studio",
     "say which of them the project's checks would run"),
    ("one complete Luau unified diff", "one complete unified diff"),
    ("current official Roblox/Luau documentation", "current official documentation"),
    ("step needs Studio or runtime work", "step needs runtime work"),
    ("No official Roblox/Luau documentation source was cited",
     "No source that Foundry knows as official was cited"),
    ("the full copy of the game", "the full copy of the project"),
    ("as a checkout of this game", "as a checkout of this project"),
    ("Read the gate's lines file and evidence log for the failing rows, find why each one fails",
     "Run the checks that failed, find why each one fails"),
    ("pin a red baseline to make a row pass", "change what a check expects to make it pass"),
)


def say(x: Any, text: str) -> str:
    """`text` for the project `x`. A game gets the same object back, unread."""
    if not is_software(x):
        return text
    for old, new in PHRASES:
        text = text.replace(old, new)
    return text


__all__ = ["PHRASES", "say"]
