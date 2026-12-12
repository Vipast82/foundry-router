# engineering:deploy-checklist

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Pre-deploy, deploy, post-deploy checks and rollback triggers.

## Why and how it was used

A release was walked through gate, tag, router upgrade, client Update now, post-deploy checks and rollback, and each step checked against the docs. It also shaped this release's own process (bump and notes before the gate, gate in parts, tag, no push without the owner's OK).

## What it found

- D2: nothing said which to upgrade first (fixed: router first; workstation never newer).
- D3: every upgrade locks the secret store and the upgrade steps did not say so (fixed).
