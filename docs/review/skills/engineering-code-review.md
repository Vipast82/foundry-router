# engineering:code-review

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

A correctness, security and performance checklist for code changes: edge cases, error propagation, races, resource leaks, injection, secrets.

## Why and how it was used

Applied to whole files instead of a diff by four reviewers (router core, router features, coordinator, security). Each walked state transitions, lock acquire/release pairs, stream parsers, subprocess timeouts and atomic writes against the checklist.

## What it found

- RC-1: OpenAI/Ollama streams ignored in-stream error frames (fixed).
- RC-3: a cancel during the optional re-check leaked a backend slot (fixed); RC-8: a confirm card could run twice (fixed).
- F2/RC-11 config save without rollback, F3 MCP edit dropping headers, F4 ${VAR} replaced by its value, F7 unmasked secrets (all fixed).
- CR-2 track merge loop, CR-4 adapter errors that never escalate, CR-5 stale gpu note (fixed).
- The OWASP-style pass found the single-quoted onclick + JSON.stringify pattern behind S2/S5 (fixed).
