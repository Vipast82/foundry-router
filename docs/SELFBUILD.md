# Release checks for the Foundry repository itself (`foundry_selfbuild`)

Three commands that only read. **Nothing is written, fetched, tagged or pushed**, nothing is
switched on, and nothing in how releases are made changes. They let a program check what is
otherwise checked by hand before a push, and count how often a release touches one of the files
that decide, package, sign or install.

```
python -m foundry_selfbuild guarded  <base> <head>     which guarded files differ
python -m foundry_selfbuild relcheck <base> <head>     the checks before a release is pushed
python -m foundry_selfbuild count    [--last 50]       how often past releases touched them
```

Options, before the command: `--repo <folder>` (default: the current folder) and `--json`.
`<base>` and `<head>` are tags or commits, for example `v0.181.383 v0.181.384`. The package is
not part of the installed parts yet: run it from a checkout you trust (the last release) and
point `--repo` at the version to look at. Python loads the package, and its own modules, from
the folder the command is run in, so run inside the checkout under check it is that version's
copy that does the checking.

Exit code: 0 = it ran (for `relcheck`: and every check holds), 1 = `relcheck` found a check
that does not hold, 2 = it could not run (a bad argument, no such commit, a fault of the
program).

## What it loads

The package imports the Python standard library and itself. It imports nothing of the router,
the coordinator or the client, and it never imports or runs a file of the commits it is given:
they are read with `git show` and `git ls-tree` and parsed as text. The git commands it uses
are `rev-parse`, `ls-tree`, `show`, `merge-base` and `tag --list`, never through a shell, and a
name that is not a plain commit name is refused before git sees it. Git is told to read the
real objects (no replace refs, no grafts: what a push would send), to fetch nothing that is
missing, and to use the repository it is pointed at whatever the caller's own git settings say.

## The guarded files (`protected.py`)

The list is kept in code, in five groups:

| group | what is in it |
| --- | --- |
| Decides what passes | `.github/**`, `pyproject.toml`, `requirements*.txt`, `.gitattributes`, every `conftest.py`, `pytest.ini`, `tox.ini`, `setup.cfg` and every `__init__.py` of a test folder, a root `setup.py`, `tests/ci_part.py`, `tests/release_key.py`, `tests/proc_alive.py`, `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `.gitmodules`, `packaging/gate/**`, `foundry_selfbuild/**` |
| Packages, signs or checks releases | `packaging/**`, the client's `release_git.py`, `release_source.py`, `update.py`, the router's `release_read.py`, `release_copy.py`, `release_source.py`, `releases.py`, `foundry_platform/sshsig.py` |
| Installs or limits live parts | `install/**`, `contrib/studio-slot/**`, the coordinator's `supervisor.py`, the client's `selfupdate.py`, `resources.py`, and the two `__init__.py` files that hold the version (for what changes in them beyond the version line) |
| Carries the owner's answer or holds the rules | the coordinator's `control.py`, `obligations.py`, `scope.py`, `repair.py`, `procjob.py`, `review.py`, `profile.py`, `adapters/verify_cmd.py`, `adapters/project.py`, `projects/foundry/**`; `foundry_automation`'s `role_rules.py`, `schema.py`, `owner_agent.py`; the router's `owner_door.py`, `chat_engine.py`, `chat_api.py`, `control_api.py`, `control_center.py`, `users.py`, `client_auth.py`, `owners.py`, `automation_api.py`, `automation_store.py`, `owner_settings.py`, `secret_store.py`, `secrets_api.py`; `foundry_training/redact.py` |
| Version and notes | the three version places and `docs/RELEASE_NOTES.md` |

`guarded` compares two commits by content and file mode and lists the guarded files that were
added, removed or changed. A file of the first four groups "would be the owner's to see"; the
fifth group is what every release writes. Three files hold a version line and are guarded
for another reason too (the git server's installer `install/git-server.sh`, the two `__init__.py`): when nothing but
that line differs, they count for the fifth group only. Names are compared without regard to
upper and lower case. Two folders of the list have no file yet (`packaging/gate/`,
`foundry_coordinator/projects/foundry/`); they are named so that a first one is seen.

The list only reports. A file that is not on it is not less important: the list names what is worth
a second look before a release, and it is changed like any other code.

## The release check (`relcheck.py`)

It holds two commits against each other, the release before and the new version:

- the base is an ancestor of the new version;
- the three version places agree, and the version is newer than the base's;
- the release notes have exactly one new entry, at the top, for that version, and the earlier
  entries are as they were;
- the entry has its `Tests:`, `Independent review:` and `Gate:` paragraphs, each once, each on
  a line of its own and ending with the version, none with a placeholder left in it.

Then it prints, without failing for them, the guarded files that differ and what the two guards
on tests say. A failed check is a fact about the two commits; the report does not say whether to
release.

## The guards on tests (`guards.py`)

The same two guards the coordinator's repair path has (`foundry_coordinator/repair.py`), written
again here so the package stays free of other imports; a test holds the two copies to the same
answers. For a test file that was there before: a deleted file, a file that no longer parses, a
removed or renamed test, a deleted or changed assertion, an added skip, a definition that
shadows a test, changed decorators, a test made empty by an early return or a swallowed
exception; and any change to a file under a test folder that is not Python. For pytest's configuration: any change to a `conftest.py`,
`pytest.ini`, a test package's `__init__.py`, or the pytest part of `pyproject.toml`,
`setup.cfg` or `tox.ini`. A guard says that a change may weaken what is asked; it does not say
that it does. What could not be read (an earlier version, a configuration file, bytes that are no text) and a
repository inside a test folder are named too. Ordinary work trips them: a test that follows a changed message counts.

## The count

`count` goes over the release tags (`vX.Y.Z`), newest first, each against the one before it.
Counted at v0.181.400, over the last 50 releases:

- 44 of 50 changed a guarded file outside the group "Version and notes".
- 42 of 50 tripped a guard on tests.
- 49 of 50 did one or both.

| group | releases that touched it |
| --- | --- |
| Decides what passes | 17 |
| Packages, signs or checks releases | 12 |
| Installs or limits live parts | 22 |
| Carries the owner's answer or holds the rules | 32 |
| Version and notes | 50 |

Touched most often: `foundry_automation/schema.py` (13), `foundry_coordinator/control.py` (13) and
`foundry_router/control_center.py` (12).

So with this list, nearly every one of the last 50 releases has something to look at.
