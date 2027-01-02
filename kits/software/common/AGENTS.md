# Working in this repository

- Do the sprint you were given and change only the files it lists.
- New work comes with tests. A sprint's own acceptance tests are in `tests/acceptance/<sprint id>/`:
  one test for each point under "Done when".
- Foundry runs the checks itself, on a copy of your commit. What is not committed does not count.
- Do not change the files that decide what the checks do (`conftest.py`, `pytest.ini`, `Makefile`, the
  scripts in `package.json` and the like), or acceptance tests that were there before, unless the sprint's
  entry in `foundry/tasks.json` names them under `changes_checks`. Foundry sends a sprint that does back. If
  one of them is wrong, stop and say why.
- Packages come from the usual package index, by name and version. One from a folder, an archive, git or an
  address is sent back the same way. Say in your summary which packages you added and why.
- Do not push, and do not put a key or a password in a file.
