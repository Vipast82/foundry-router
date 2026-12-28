# engineering:debug

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

A reproduce, isolate, diagnose, fix loop for a defect whose cause is not obvious.

## Why and how it was used

Every candidate finding had to name the concrete input or state that breaks it, the caller path, and the missing guard before it was marked CONFIRMED. Fixes were checked the same way: a new test had to fail without the fix.

## What it found

- CR-1 reproduced directly: the restart helper raised NameError `_plat` in a child Python (fixed, test runs the real helper).
- CR-2, RC-8 and TG-01 tests were run against the unfixed code and failed, then passed with the fix.
- Dropped several false candidates (bench divisions are guarded, the config allow-lists match the UI, the docs reviewer's claim that `cline` was 811 commits behind was a stale local ref).
