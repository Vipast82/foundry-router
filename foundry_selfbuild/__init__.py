"""Read-only release checks for the Foundry repository itself (docs/SELFBUILD.md).

    python -m foundry_selfbuild guarded <base> <head>     which guarded files differ
    python -m foundry_selfbuild relcheck <base> <head>    the checks before a release is pushed
    python -m foundry_selfbuild scan <base> <head>        secrets and private names in what would be public
    python -m foundry_selfbuild count [--last 50]         how often past releases touched them

Every command only reads a git repository (`--repo`, default: the current folder). Nothing is
written, fetched, tagged or pushed, and nothing here changes how releases are made today.

This package imports the standard library and itself, nothing else: not the router, not the
coordinator, and never code of the version it looks at. The version under check is data, read
with `git show` and `git ls-tree`; none of its files is imported or run.
"""
