# simplify

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Reuse, simplification, efficiency and altitude checks on changed code (quality only, no bug hunting).

## Why and how it was used

Used in report-only mode across the repository by the tech-debt reviewer; nothing was applied automatically.

## What it found

- Reuse: duplicated helpers that drifted apart (pid_alive x9, the JSONC stripper, atomic writes, four version parsers).
- Simplification: dead code (TD-6).
- Efficiency: blocking calls in async handlers and large DELETEs on the event loop (F12, RC-7), deferred.
