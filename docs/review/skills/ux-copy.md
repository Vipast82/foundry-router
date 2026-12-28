# design:ux-copy

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Review of error, confirm and empty-state copy: say what happened and how to fix it; label buttons with the action.

## Why and how it was used

Applied to prompts, confirms, toasts and loading text in the admin UI.

## What it found

- UIUX-01: the data-clear prompt treated a blank answer as "delete everything" (fixed: strict parsing, a second confirm for 0, server refuses negatives).
- UIUX-15: toasts that contradict the action (fixed for deletes); raw config keys as labels (deferred).
- UIUX-04: loading text that never turns into an error (a global unhandled-rejection toast added).
