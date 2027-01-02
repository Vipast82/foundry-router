# Projects that are not games

Foundry builds games. A project can also be something else: a command-line tool, a service, a
library, any git repository with code and tests. A sprint of such a project is done when the
project's own checks pass and the review approves.

A project is a **game** unless its settings have a `[software]` table. Nothing changes for games: the
same prompts, checks, settings and pages. The kind of a project is set when it is made and stays; the
settings page refuses a change that would turn a game into something else, or back.

| Kind | What it is |
| --- | --- |
| game | As always (the Roblox kit, or a project on the generic adapter) |
| python | The coordinator keeps a Python environment for the checks |
| blank | You name the commands |

## Start one

```
python -m foundry_coordinator new-project --id my-tool --name "My tool" --repo C:/work/my-tool --kit python
python -m foundry_coordinator new-project --id my-site --name "My site" --repo C:/work/my-site --kit blank \
    --check "test=npm test" --check "lint=npm run lint" --allow package.json --allow package-lock.json
```

`--repo` is an empty folder, or the address of an empty repository (then `--dest` says where it goes).
The command writes the starter files and the first commit, pushes only with `--push` and your OK, and
writes `project.draft.toml` into the first `--profiles` folder (or `--draft-dir`). Check its `[client]`,
`[roles]` and `[foundry]` lines, rename it `project.toml` and restart the coordinator.

- **python**: `src/<package>`, `tests`, `pytest.ini`, `requirements.txt`. The one check is pytest. For more,
  add `--check` (`{python}` is the environment's Python) and the tool to `requirements.txt`.
- **blank**: folders and the task file. You name at least one `--check`; each has to succeed. A command has
  no shell around it: no `&&`, no `>`. Packages the checks need are installed by `setup_command`
  (for example `["npm", "ci"]`), which runs in every copy.
  With `npm test` the real command is in `package.json`, so its `scripts` are locked. Write and commit that
  file yourself before the first sprint, or let that sprint's entry name it under `changes_checks` (below)
  before you approve it.

A sprint is an entry in `foundry/tasks.json` with its spec in `docs/sprints/`; the new project's README
shows one. Approve it on the Queue page as for a game.

**A repository you already have:** copy `foundry_coordinator/projects/software/project.example.toml` to
`projects/<id>/project.toml`, change the marked lines, and commit an empty `foundry/tasks.json` (`[]`).

## Take one out

```
python -m foundry_coordinator --state <state folder> --profiles <projects folder> remove-project my-tool
```

With the coordinator stopped and no sprint open. Both are read in the state folder, so `--state` is needed: the
command refuses when that folder is not the one of a coordinator that had this project. The settings file moves
to `removed/` in the state folder (move it back to undo) and the Python environments of its checks are deleted. The project's own folder
and its history are never touched, and Foundry's records of its sprints stay. A game is refused.

## How the checks run

The commands are the `[[verify.checks]]` rows of the project's settings, one word per entry. What such a
command runs can be written in the repository, as with `npm test` or `make check`; "What a sprint may not
change" says how that is kept. Settings that only an admin can change are on Automation → Settings, in the
card "Project that is not a game" (drawn for these projects only).

- **Where.** On this PC, on a copy of exactly the commit in the coordinator's own folder, deleted
  afterwards. A file that is ignored, not committed or left over in the working folder cannot change a
  result. A git command in it finds no repository. `fresh_copy = false` runs them in the
  working folder instead (needed for a check that reads the git history; submodules and Git LFS files are not in the copy either).
- **What a check is given.** The few variables every program needs, and those you list in `check_env`; a
  home and a temp folder of its own. No key and no variable of Foundry's or of an agent server. A tool that keeps
  what it needs in your home folder (rustup, Maven) does not find it: name its variable in `check_env`, or
  let `setup_command` prepare it, before the first sprint. Such a check fails, and the sprint would get the blame.
- **Limits.** No input and the row's time limit. When a check ends, the processes it started are ended too;
  one that was written to get away may stay. Of a very long output the first and last part are kept
  (`output_max_kb`).
- **A script of the project** is named by its path: `scripts/check.cmd`, or `sh scripts/check.sh`.
- **Python.** With `env = "python"` each run gets an environment of its own, in the coordinator's folder. The
  first one is kept before a check has seen it, and later runs get a copy of it, so what a check writes into
  its environment is gone with the run. A new one is made when a file the setup reads changes (`setup_files`, the
  files its command names, and what a requirements file includes), or when the kept one is no longer as it was
  made. When the setup installs the project itself (`pip install .`), nothing is kept: every run installs the
  commit it judges, which takes longer. A `.venv` in the working folder is never used.
- **A setup that fails** because the sprint changed one of these files goes back to the sprint; any other failure
  stops the sprint and is yours to look at (no network, for example).

## It is not a locked box

A check runs code a model has just written, on this PC, as the same user as the coordinator and with
the network. The list above narrows what it is given and keeps accidents apart. It does not wall it in: what your
account can open and change, such code can too, Foundry's own folder included, and tests share a process with
the code they test. The review is the other half of the judgement. A container would be the next step; there is
none yet.

## What a sprint may not change

These files decide whether a sprint is done. A sprint that changes, removes or adds one is sent back
(`software.locked_files`):

- the files in `locked_files`. By default the settings files of the usual test, build and lint programs, in
  any folder (`conftest.py`, `pytest.ini`, `tox.ini`, `jest.config.*`, `Makefile` and so on). Of `package.json`,
  `pyproject.toml`, `composer.json` and `Cargo.toml` only the parts that can change a check count: an ordinary
  dependency is free, a script is not;
- a program that a check's command starts (`python tools/check.py`) or a settings file it names, and the same in a
  script of `package.json` that the command starts. Source code the command only works on (`esbuild src/index.js`,
  `pytest tests/test_a.py`) is free; the review is told;
- a package that does not come from the usual package index (next part);
- acceptance tests (`tests/acceptance/<sprint id>/`) that were there when the sprint started. It may add
  more.

**A refused change is never installed or run.** These files are looked at first, before every run: the checks of a
round, the closing checks, the checks that are written first, and a merge. When one was changed without leave, or what
changed cannot be read, nothing is installed and no check is run, and the result says so. That also holds for the next
sprint when the refused change is still in the history, for example after a cancelled sprint: take it back, or name the
file under `changes_checks` in a sprint that may keep it. With `fresh_copy = false` such a file must not lie changed and
uncommitted in the working folder either.

### What gets installed

Package lists, lock files, the files they include: a sprint may change them. A new package, a raised version and
new hashes are ordinary work. Two rules hold:

- **The review is always told** which of these files changed and what is new in them, and of every package that is in
  the repository itself (`.whl`, `.tgz`, `node_modules/` and the like) and was added or changed.
- **A package from somewhere else needs `changes_checks`**: one from a folder, from an archive in the repository, from
  git or from an address, an option that changes where packages come from, or one package under the name of another.
  In a list (`-e .`, `./x`, `name @ file:...`, `-r https://...`) and in a lock file alike. A registry of your own counts
  as usual once the lock file uses it. A name that says itself which package it stands for
  (`string-width-cjs` for `string-width`) is ordinary in a lock file: packages of the index do that among themselves. When the setup installs the project itself, the name in its `pyproject.toml`
  counts too.

**Left to the reviewer:** whether a package from the index is the right one and can be trusted (a name that looks like
another, a package that puts itself before the test runner). Lock files have many forms; Foundry reads those of npm and
Composer entry by entry and looks through the others line by line for folders and addresses, so a changed lock file
(above all a Python one, whose addresses do not hold the package's name) deserves a look also when nothing was held against it. A setup that copies files of the project into the environment in
its own way is not noticed: name those files in `setup_files`.

### When a file has to change

Foundry does not follow every step from one file to the next. When a check starts a script that reads another
file, put that file, or its folder, into `locked_files` yourself.

A sprint that has to change one of these says so in its entry, before you approve it:

```json
{"id": "S-4", "scope": ["package.json", "src/a.js"], "changes_checks": ["package.json"], ...}
```

It may then change it, and the review is told what changed there. Only the committed entry as it was when you
approved the sprint counts. A line added later does not, whoever wrote it and whatever files the sprint was granted
since. To let it count, cancel the sprint and put it back on the queue.
A sprint whose `scope` names such a file without `changes_checks` is stopped before any work, with the line to add.
Change such a file yourself between two sprints, not during one.

Other older tests can be changed: some work needs that. The review is told which ones were
(`software.for_the_review`), together with the files that say what gets installed and git hooks.

`acceptance`: `report` tells the review when a sprint has no acceptance tests, `require` sends it
back, `off` says nothing. With [checks first](COORDINATOR.md) switched on, they are written and read
before the build.

Git hooks of the repository run on the coordinator's own commits, as for games. A hook is code a
sprint can write, and it runs with the coordinator's access; `git_hooks = "off"` stops that.

Roblox Studio's tools are denied to every session of such a project.

## What is not there yet

The checks run on the workstation only, not on a slot. The Owner's texts still say "game". A project is
made on the command line, not on a page. The router goes on listing one that was taken out.

A release before v0.181.432 cannot run such a project. The way back to one says so and changes nothing until
the project is taken out ("Take one out").
