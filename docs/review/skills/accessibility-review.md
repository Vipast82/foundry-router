# design:accessibility-review

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

A WCAG 2.1 AA audit: contrast, labels, keyboard, name/role/value, focus order.

## Why and how it was used

Run statically over the pages, then the fixes were checked in the in-app browser against a local test router.

## What it found

- UIUX-03: 291 labels not tied to their fields; groupControls now sets htmlFor for row labels (in the browser, 84 of 94 visible fields on Personas now have a label; the remaining 10 have no adjacent label and are listed as left).
- UIUX-06: toasts are role=status / role=alert with aria-live (fixed, checked in the browser).
- UIUX-08, 10, 11, 12: tooltip, light-theme contrast, mouse-only controls, tablist semantics (deferred).
