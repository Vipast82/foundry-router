# design:design-system

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Audit of tokens and components for drift and hard-coded values.

## Why and how it was used

Audited the four pages' palettes, CSS variables and toast/modal/button implementations.

## What it found

- UIUX-14: undefined CSS variables `--mono` and `--border` in index.html (fixed); `--muted` in automation.html (left).
- The palette is copied into four files and there are four toast/modal implementations (deferred: consolidation is a refactor).
