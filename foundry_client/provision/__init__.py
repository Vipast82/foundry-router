"""The workstation provisioner (v0.181.300): detect, plan, install, verify and remove the tools a
Foundry workstation needs, from one component manifest (install/components.toml).

The Setup wizard and the Components tab of the Foundry Client page (client.html, routes in
foundry_client/setup_api.py), the `foundry-client provision` CLI and the CLI installers
(install/workstation.ps1, install/workstation.sh) all run this code, so they cannot drift.

  manifest.py  read and check the manifest (and install/pins.env against it)
  runner.py    every outside effect (commands, downloads, files, PATH): tests use a fake one
  engine.py    detect / plan / apply / uninstall, JSON progress events
  elevate.py   machine-wide steps: one short elevated helper (Windows runas, Linux pkexec or
               the exact sudo line); per-user steps never run elevated
  cli.py       `foundry-client provision`

Standard library only: workstation.sh runs it with the system Python before any venv exists.
"""
from .manifest import Manifest, load_manifest  # noqa: F401
