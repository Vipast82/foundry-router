# security-review

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

A security review method: learn the repository's own security patterns, flag code that departs from them, trace each candidate from input to sink, and drop DoS and hardening-only items.

## Why and how it was used

Written for a pending diff; applied here to the whole repository by the security reviewer, then each finding was re-checked by hand.

## What it found

- S1 (high): any web page could read and drive the admin API through CORS (fixed: ScopedCORS + cross-site write refusal).
- S2 (high): stored XSS through X-Request-ID (fixed: request ids sanitised, esc() escapes quotes, 42 handlers use jsq()).
- S3 (medium): the operator chat gave an operator-only session admin rights (privilege paths denied; the scope check is left to the operator).
- S4, S6, S7 (low): left, with concrete fixes in SUMMARY.md.
