"""The pinned release key (phase 8 R2b, v0.181.365) in the tests.

The private half exists only outside this repository, so no test can make a signature by it. What
the installers, the client and the router do with a pinned key is tested with throwaway keys,
pinned in a copy of the script or patched into sshsig. `unpinned` gives a script's text with the
two constants emptied (the code's own behaviour with no key, kept for the older tests), and
`no_release_key` does the same for the Python side. tests/test_release_key_r2b_v364.py tests the
shipped constants themselves."""
import re

import pytest

KEY = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V "
       "foundry-release")
FINGERPRINT = "SHA256:6GTb/cn34UxK4vUR2AA9KkI7zl3iX7FFm5kNkR5V1eo"
SINCE = "0.181.365"
SH = {"ws": "install/workstation.sh", "sh": "contrib/studio-slot/proxmox/setup-host.sh",
      "fs": "contrib/studio-slot/proxmox/foundry-slot.sh", "gsrv": "install/git-server.sh",
      "cgit": "install/create-git-lxc.sh", "cws": "install/create-workstation-lxc.sh",
      "csl": "contrib/studio-slot/proxmox/create-slot-lxc.sh", "rt": "install/router.sh",
      "up": "install/router-update.sh"}
PS1 = {"slot": "install/slot.ps1", "workstation": "install/workstation.ps1"}


def unpinned(text: str) -> str:
    """A script's text with no release key in it (a text from before v0.181.365 is unchanged)."""
    for rx, new in ((r"^RELEASE_SIGNERS='[^'\n]*'$", "RELEASE_SIGNERS=''"),
                    (r"^SIGS_FROM='[^'\n]*'$", "SIGS_FROM=''"),
                    (r"^\$ReleaseSigners = @\([^)\n]*\)$", "$ReleaseSigners = @()"),
                    (r'^\$SigsFrom = "[^"\n]*"$', '$SigsFrom = ""')):
        text = re.sub(rx, lambda m: new, text, flags=re.M)
    return text


@pytest.fixture()
def no_release_key(monkeypatch):
    from foundry_platform import sshsig
    monkeypatch.setattr(sshsig, "RELEASE_SIGNERS", ())
    monkeypatch.setattr(sshsig, "SIGS_FROM", "")
