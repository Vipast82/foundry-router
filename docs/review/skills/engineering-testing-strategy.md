# engineering:testing-strategy

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Coverage planning: business-critical paths, error handling, security boundaries and data integrity first; pick the cheapest test level that still catches the bug.

## Why and how it was used

The test-gaps reviewer built three inventories (444 HTTP routes, every config field against the UI and the POST allow-lists, test functions with no working assertion) and ranked gaps by production impact. Every fix in this release got a test at the cheapest level that fails without it.

## What it found

- TG-01 (high): a test that could never fail; rewritten and proved to fail when the switch check is broken.
- TG-02 (high): no global setting -> UI control -> allow-list parity test; ~40 settings lack a control (deferred, large).
- TG-03: 75 HTTP handlers never executed by a test (deferred); TG-04..11 listed in SUMMARY.md.
