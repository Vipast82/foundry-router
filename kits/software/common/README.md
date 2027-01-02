# {{NAME}}

Foundry builds this project in sprints. Each sprint is an entry in `foundry/tasks.json`:

```json
[
 {
  "id": "S-1",
  "title": "Read the settings file",
  "spec_file": "docs/sprints/S-1.md",
  "scope": ["src/settings.py", "tests/test_settings.py", "tests/acceptance/S-1/test_settings.py"],
  "deps": []
 }
]
```

- `spec_file`: what to build, in plain words, with a part "Done when" that can be tested.
- `scope`: the only files the sprint may change, one path each.
- `changes_checks`: only for a sprint that has to change how the checks run (`pytest.ini`, `Makefile`, the
  scripts in `package.json`): those files again. The same for a package
  that comes from a folder or an address. Without it such a change is sent back. What counts is the committed
  entry when you approve the sprint.
- `deps`: sprints that have to be finished first.

Commit the entry and its spec, then approve the sprint in Foundry.
