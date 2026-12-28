"""The workstation installers after v0.181.300: the CLI scripts hand the tools to
`foundry-client provision`, can uninstall (only with explicit keep / delete choices) and check
their self-replaced copy against the release's SHA256SUMS (B11); the packaging opens the Setup
wizard; the client page's scripts parse."""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import subprocess

import pytest
from tests.stand_in import stand_in

from tests.release_key import unpinned
from tests.stand_in import stand_in

ROOT = pathlib.Path(__file__).resolve().parents[1]
WS = ROOT / "install" / "workstation.sh"
PS = ROOT / "install" / "workstation.ps1"


def text(p: pathlib.Path) -> str:
    # with no release key (v0.181.365 pins one: tests/test_release_key_r2b_v364.py)
    return unpinned(p.read_text(encoding="utf-8"))


def _gnu_bash() -> str:
    exe = shutil.which("bash") or ""
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return exe if r.returncode == 0 and b"GNU bash" in (r.stdout or b"") else ""


def _ws(*args, **env):
    return subprocess.run([_gnu_bash(), str(WS), *args], capture_output=True, text=True,
                          encoding="utf-8", timeout=60, env={**os.environ, **env})


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_workstation_sh_uninstall_never_runs_without_both_explicit_choices():
    for args in (["--uninstall"], ["--uninstall", "--keep-state"], ["--uninstall", "--delete-game"]):
        r = _ws(*args)
        assert r.returncode == 2 and "nothing is assumed" in r.stderr, args
    r = _ws("--keep-state")
    assert r.returncode == 2 and "with --uninstall only" in r.stderr
    t = text(WS)
    block = t[t.index('if [ "$MODE" = uninstall ]; then\n    safe_root'):t.index("exit 0\nfi\n", t.index("Uninstalling Foundry"))]
    assert 'if [ "$UN_STATE" = delete-state ]; then' in block and 'if [ "$UN_GAME" = delete-game ]' in block
    assert "provision --uninstall" in block and "curl" not in block          # no router call
    assert 'read -r -p "Type UNINSTALL to go ahead: " ANS' in block


def _sums_block() -> str:
    t = text(WS)
    helpers = "\n".join(ln for ln in t.splitlines() if ln.startswith(("ok()", "warn()", "die()")))
    return helpers + "\n" + t[t.index("# ---- SHA256SUMS"):t.index("# ---- end SHA256SUMS")]


def _run_sums(tmp_path, call: str, **env):
    return subprocess.run([_gnu_bash(), "-c", _sums_block() + "\n" + call], capture_output=True,
                          text=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep
                               + os.environ["PATH"], **env})


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_workstation_sh_checks_its_self_replaced_copy_like_setup_host(tmp_path):
    """B11, fail closed (the same rule and format as setup-host.sh, "<sha256>  <repo path>"):
    from v0.181.300 a copy whose sum cannot be read stops unless FOUNDRY_ALLOW_UNVERIFIED=1 (a
    loud warning) or FOUNDRY_SETUP_SHA256 pins it; an older release warns and runs."""
    copy = tmp_path / "workstation.sh"
    stand_in(copy, "#!/bin/bash\necho new\n")
    good = hashlib.sha256(copy.read_bytes()).hexdigest()
    (tmp_path / "bin").mkdir()
    curl = tmp_path / "bin" / "curl"
    stand_in(curl, "#!/bin/bash\nexit 22\n")                # nothing published / unreachable

    def run(rel="0.181.300", **env):
        return _run_sums(tmp_path, f'verify_copy "{copy.as_posix()}" {rel} && echo RAN', **env)
    r = run()
    assert r.returncode == 1 and "RAN" not in r.stdout and "cannot read v0.181.300's SHA256SUMS" in r.stderr
    for rel in ("0.181.301", "0.182.0", "1.0.0"):
        assert run(rel).returncode == 1, rel
    r = run(FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.returncode == 0 and "RAN" in r.stdout and "NOT VERIFIED" in r.stdout
    assert run(FOUNDRY_ALLOW_UNVERIFIED="yes").returncode == 1
    r = run("0.181.299")                                           # before SHA256SUMS existed
    assert r.returncode == 0 and "RAN" in r.stdout and "publishes no SHA-256" in r.stdout
    r = run(FOUNDRY_SETUP_SHA256=good.upper())                     # pinned by hand: verified
    assert r.returncode == 0 and "matches its published SHA-256" in r.stdout
    r = run(FOUNDRY_SETUP_SHA256="0" * 64)
    assert r.returncode == 1 and "RAN" not in r.stdout and "stopped, nothing changed" in r.stderr
    stand_in(curl, f"#!/bin/bash\necho '{'2' * 64}  contrib/studio-slot/proxmox/setup-host.sh'\n"
                     f"echo '{'1' * 64}  install/workstation.sh'\n")
    r = run()
    assert r.returncode == 1 and "1" * 64 in r.stderr
    stand_in(curl, f"#!/bin/bash\necho '{good}  install/workstation.sh'\n")
    r = run()
    assert r.returncode == 0 and "matches its published SHA-256" in r.stdout


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_workstation_sh_checks_the_pins_env_before_anything_reads_it(tmp_path):
    """An older workstation.sh sources pins.env as root: the downloaded copy is checked against
    the same SHA256SUMS first, and removed when it does not match."""
    pins = tmp_path / "pins.env"
    pins.write_bytes(b"NODE_VERSION=22.21.0\n")
    good = hashlib.sha256(pins.read_bytes()).hexdigest()
    (tmp_path / "bin").mkdir()
    curl = tmp_path / "bin" / "curl"
    call = f'verify_pins "{pins.as_posix()}" 0.181.300 && echo RAN; [ -f "{pins.as_posix()}" ] && echo KEPT; true'
    stand_in(curl, f"#!/bin/bash\necho '{'3' * 64}  install/pins.env'\n")
    r = _run_sums(tmp_path, call)
    assert r.returncode == 1 and "RAN" not in r.stdout and "install/pins.env has SHA-256" in r.stderr
    stand_in(curl, f"#!/bin/bash\necho '{good}  install/pins.env'\n")
    r = _run_sums(tmp_path, call)
    assert r.returncode == 0 and "RAN" in r.stdout and "KEPT" in r.stdout
    # no SHA256SUMS, and the installer was let through by hand: the pins are left out unread
    stand_in(curl, "#!/bin/bash\nexit 22\n")
    r = _run_sums(tmp_path, call, FOUNDRY_SETUP_SHA256="0" * 64)
    assert r.returncode == 0 and "KEPT" not in r.stdout and "left out" in r.stdout
    t = text(WS)
    main = t[t.index("# ---- end SHA256SUMS"):]
    assert main.index('verify_pins "$NEWDIR/pins.env" "$RV"') < main.index('exec bash "$NEW"')


@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash here")
def test_workstation_sh_uninstall_refuses_a_root_that_is_not_foundrys(tmp_path):
    t = text(WS)
    helpers = "\n".join(ln for ln in t.splitlines() if ln.startswith(("ok()", "warn()", "die()")))
    fn = t[t.index("safe_root() {"):t.index("\n}\n", t.index("safe_root() {")) + 3]

    def run(root):
        return subprocess.run([_gnu_bash(), "-c", helpers + "\n" + fn + f'\nsafe_root "{root}" && echo SAFE'],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
    for bad in ("", "/", "/usr", "/etc", "/home", "/srv", "/tmp"):
        r = run(bad)
        assert r.returncode == 1 and "SAFE" not in r.stdout and "nothing removed" in r.stderr, bad
    empty = tmp_path / "notfoundry"
    empty.mkdir()
    r = run(empty.as_posix())
    assert r.returncode == 1 and "does not look like a Foundry root" in r.stderr
    (empty / "config").mkdir()
    assert "SAFE" in run(empty.as_posix()).stdout
    # --root / stays "/" (it used to become "" through ${2%/}); every path is listed first
    assert '--root) ROOT="$2"; [ "$ROOT" = / ] || ROOT="${ROOT%/}"' in t
    block = t[t.index('if [ "$MODE" = uninstall ]; then\n    safe_root'):]
    assert block.index('safe_root "$ROOT"') < block.index("these folders are deleted") \
        < block.index('read -r -p "Type UNINSTALL')
    assert 'clone -q --branch "v$VERSION" -- "$REPO"' in t
    assert 'clone -q "${PART[@]}" --branch "${BRANCH:-main}" -- "$CLONE"' in t


def test_the_release_publishes_the_sha256sums_both_installers_read():
    wf = text(ROOT / ".github" / "workflows" / "client-release.yml")
    block = wf[wf.index("  sums:"):wf.index("  windows:")]
    for f in ("install/workstation.sh", "install/workstation.ps1",
              "contrib/studio-slot/proxmox/setup-host.sh"):
        assert f in block, f
    assert 'git cat-file blob "HEAD:$f" | sha256sum' in block and '"  " f' in block
    assert "files: dist/SHA256SUMS" in block
    # the PowerShell installer reads the same file and line format
    ps = text(PS)
    assert "/releases/download/v$Release/SHA256SUMS" in ps
    assert r'"^([0-9a-fA-F]{64})\s+\*?(\S*/)?$name\s*$"' in ps
    # fail closed from v0.181.300 (the shared rule), and pins.env is checked before it is read
    assert '$SumsFrom = [version]"0.181.300"' in ps and '$env:FOUNDRY_ALLOW_UNVERIFIED -eq "1"' in ps
    assert "cannot read v$Release's SHA256SUMS" in ps and "NOT VERIFIED" in ps
    main = ps[ps.index("this installer must match the router's release"):]
    assert main.index('Test-PublishedHash $new $rv "install/workstation.ps1" ([string]$env:FOUNDRY_SETUP_SHA256)') \
        < main.index('Test-PublishedPins (Join-Path $work "pins.env") $rv') < main.index("& $new @params")
    # -Uninstall refuses a drive root, a system or home folder and a folder without Foundry
    un = ps[ps.index("if ($Uninstall) {"):]
    assert un.index("$Root = Test-SafeRoot $Root") < un.index("these folders are deleted") \
        < un.index('Read-Host "Type UNINSTALL to go ahead"')
    for msg in ("(a drive root)", "(a system or home folder)", "does not look like a Foundry root"):
        assert msg in ps, msg
    assert 'clone -q --branch "v$version" -- $Repo $app' in ps
    assert "clone -q @part --branch $branch -- $clone $game" in ps
    # the bundles are smoked beyond --help: the provisioner runs from the bundle's manifest
    assert wf.count("provision --plan --dry-run --components all") == 2
    assert wf.count("provision --check-pins") == 2


def test_workstation_ps1_runs_as_the_user_and_hands_the_tools_to_the_provisioner():
    t = text(PS)
    assert "run this as an administrator" not in t           # B12: no admin requirement
    assert "this runs elevated" in t                          # a warning when it is
    for flag in ("[string]$Components", "[switch]$Uninstall", "[string]$State", "[string]$Game"):
        assert flag in t, flag
    assert '-Uninstall needs -State keep|delete AND -Game keep|delete: nothing is assumed' in t
    assert 'provision --uninstall --components $Components' in t
    t.encode("ascii")                                          # PowerShell 5.1 reads it right


def test_the_packages_open_the_setup_wizard():
    iss = text(ROOT / "packaging" / "windows" / "FoundryClient.iss")
    assert 'Parameters: "run --setup"' in iss and "postinstall" in iss
    spec = text(ROOT / "packaging" / "foundry-client.spec")
    assert '(os.path.join(REPO, "install", "components.toml"), "install")' in spec
    app = text(ROOT / "packaging" / "linux" / "build_appimage.sh")
    # B16: appimagetool pinned to a release and its published SHA-256, not "continuous"
    assert "releases/download/continuous" not in app
    assert "APPIMAGETOOL_VERSION=1.9.1" in app
    assert re.search(r"^APPIMAGETOOL_SHA256=[0-9a-f]{64}$", app, re.M)
    assert 'sha256sum -c -' in app
    src = text(ROOT / "foundry_client" / "__main__.py")
    assert "if setup or first_run:" in src


def test_the_junction_image_runs_the_provisioner_from_its_source_copy():
    df = text(ROOT / "install" / "junction" / "Dockerfile")
    assert "COPY foundry_client/provision /opt/foundry-install/src/foundry_client/provision" in df
    assert "COPY install/components.toml install/pins.env /opt/foundry-install/src/install/" in df
    ws = text(WS)
    assert "/opt/foundry-install/src" in ws and 'PYTHONPATH="$SRC" python3 -m foundry_client provision' in ws


@pytest.mark.skipif(not shutil.which("node"), reason="no node here")
def test_the_client_page_scripts_parse():
    html = text(ROOT / "foundry_client" / "static" / "client.html")
    js = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
    assert "function renderSetup" in js and "function renderComponents" in js
    out = pathlib.Path("C:/t" if os.name == "nt" else "/tmp") / "b300-client-js"
    out.mkdir(parents=True, exist_ok=True)
    f = out / "client.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run([shutil.which("node"), "--check", str(f)], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr


def test_a_second_workstation_leaves_old_files_on_the_git_server(tmp_path):
    """v0.181.379: the router says recent_only when another machine holds the whole history; the
    installers' own lines, run."""
    import shutil
    import subprocess
    import pytest
    sh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    ps = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    part = sh[sh.index("    PART=();"):sh.index('    as_user env "${GITENV[@]}" git')]
    line = ps[ps.index("        $part = @();"):ps.index("        & git @gitc clone -q @part")]
    want = {("True", 0): "--filter=blob:none", ("True", 1): "", ("", 0): "", ("False", 0): ""}
    bash = shutil.which("bash") if __import__("os").name != "nt" else None
    from tests import win_ps
    pwsh = next(iter(win_ps.SHELLS), "")
    if not bash and not pwsh:
        pytest.skip("neither shell is here")
    for (said, full), out in want.items():
        if bash:
            r = subprocess.run([bash, "-c", f'set -euo pipefail\nFULL_COPY={full}\npy() {{ echo "{said}"; }}\n{part}'
                                'printf "%s" "${PART[@]}"'], capture_output=True, text=True)
            assert (r.returncode, r.stdout) == (0, out), (said, full, r.stderr)
        if pwsh:
            v = {"True": "$true", "False": "$false", "": "$null"}[said]
            r = subprocess.run([pwsh, "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $FullCopy=" + ("$true" if full else "$false")
                                + "; $en=[pscustomobject]@{game=[pscustomobject]@{recent_only=" + v + "}}\n" + line + "\n$part -join ' '"],
                               capture_output=True, text=True)
            assert (r.returncode, r.stdout.strip()) == (0, out), (said, full, r.stderr)
