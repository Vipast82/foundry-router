"""v0.181.358 (phase 8 R2a, D66): packaging/sign-sums.sh and the release workflow.

sign-sums.sh runs under Git bash with FOUNDRY_RELEASE_SIGNING_KEY set to a throwaway key made in
tmp_path: it writes <file>.sig that `ssh-keygen -Y verify` and sshsig.verify accept, prints the
key's fingerprint, works with a CRLF secret, prints a notice and writes no .sig without a key,
fails without printing the key when it does not load, and removes a stale .sig first.

The workflow (.github/workflows/client-release.yml): the sums list keeps its ten paths in order
and ends with install/router.sh and contrib/studio-slot/proxmox/foundry-slot.sh, then the
`@commit` line; the secret is given only to the two Sign steps; each upload lists the .sig before
its sums file; the assets job needs the tests, windows and linux, runs only on tags and writes
ASSETS.SHA256SUMS (run here with a stand-in `gh`).
"""
import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from foundry_platform import sshsig as S
from foundry_router import release_source as RS
from tests import ci_part
from tests.test_sshsig_r2a_v358 import KG, kg_fp, kg_key, kg_verify

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "sign-sums.sh"
WF = ROOT / ".github" / "workflows" / "client-release.yml"
_GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
BASH = _GIT_BASH if os.path.exists(_GIT_BASH) else None
needs_tools = pytest.mark.skipif(not (BASH and KG), reason="Git bash or ssh-keygen not installed")
OLD_TEN = ["install/workstation.sh", "install/workstation.ps1", "install/pins.env",
           "install/components.toml", "contrib/studio-slot/proxmox/setup-host.sh",
           "install/git-server.sh", "install/create-git-lxc.sh",
           "install/slot.ps1", "install/create-workstation-lxc.sh",
           "contrib/studio-slot/proxmox/create-slot-lxc.sh"]
NEW_TWO = ["install/router.sh", "contrib/studio-slot/proxmox/foundry-slot.sh"]


def _p(path: Path) -> str:
    return str(path).replace("\\", "/")


def _tree(tmp_path: Path, *pubs) -> Path:
    """A checkout with packaging/sign-sums.sh and an sshsig.py that pins `pubs` (the shipped
    text, its list replaced)."""
    d = tmp_path / "tree"
    for sub in ("packaging", "foundry_platform"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "packaging" / "sign-sums.sh").write_bytes(SCRIPT.read_bytes())
    text = (ROOT / "foundry_platform" / "sshsig.py").read_text(encoding="utf-8")
    if pubs:
        a, b = text.index("RELEASE_SIGNERS: tuple = ("), text.index('SIGS_FROM = "')
        text = text[:a] + "RELEASE_SIGNERS: tuple = (" + "".join(f'"{p}",\n' for p in pubs) + ")\n" + text[b:]
    (d / "foundry_platform" / "sshsig.py").write_text(text, encoding="utf-8", newline="\n")
    return d / "packaging" / "sign-sums.sh"


def _pub(key: Path) -> str:
    return Path(str(key) + ".pub").read_text(encoding="ascii").strip()


def _sign(f: Path, key_text, cwd=None, script: Path = SCRIPT):
    env = {k: v for k, v in os.environ.items() if k != "FOUNDRY_RELEASE_SIGNING_KEY"}
    if key_text is not None:
        env["FOUNDRY_RELEASE_SIGNING_KEY"] = key_text
    return subprocess.run([BASH, _p(script), _p(f)], capture_output=True, text=True,
                          encoding="utf-8", env=env, cwd=str(cwd or ROOT), timeout=120,
                          stdin=subprocess.DEVNULL)


def _sums(tmp_path: Path) -> Path:
    f = tmp_path / "SHA256SUMS"
    f.write_bytes(f"{'1' * 64}  install/workstation.sh\n{'2' * 64}  install/router.sh\n"
                  f"@commit  {'b' * 40}\n".encode("ascii"))
    return f


# ------------------------------------------------------------------------- sign-sums.sh

def test_the_script_never_traces_or_prints_the_key():
    t = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in t
    assert not re.search(r"^\s*set\s+-[a-z]*x", t, re.M) and "set -o xtrace" not in t
    assert not re.search(r'echo[^\n]*\$\{?key\b', t)
    assert "umask 077" in t and "mktemp -d" in t and "trap 'rm -rf" in t
    assert "printf '%s\\n' \"$key\" > \"$dir/key\"" in t
    assert '-n "$NS"' in t and 'NS="foundry-release"' in t
    assert "::notice::" not in t and "exit 0" not in t          # R2b: never a quiet "not signed"


@needs_tools
def test_a_key_signs_and_the_signature_verifies(tmp_path):
    key = kg_key(tmp_path)
    pub = _pub(key)
    f = _sums(tmp_path)
    r = _sign(f, key.read_text(encoding="ascii"), script=_tree(tmp_path, "ssh-ed25519 AAAA old", pub))
    assert r.returncode == 0, r.stderr
    fp = kg_fp(Path(str(key) + ".pub"))
    assert r.stdout.strip() == f"signed {_p(f)} by {fp}"
    armored = (tmp_path / "SHA256SUMS.sig").read_text(encoding="ascii")
    assert kg_verify(pub, f.read_bytes(), armored, tmp_path)
    assert S.verify(f.read_bytes(), armored, signers=(pub,)) == {
        "status": "valid", "key": fp, "reason": "signed by the release key"}
    assert S.parse(armored).namespace == "foundry-release"
    assert "PRIVATE KEY" not in r.stdout + r.stderr


@needs_tools
def test_a_crlf_secret_still_signs(tmp_path):
    key = kg_key(tmp_path)
    f = _sums(tmp_path)
    text = key.read_text(encoding="ascii").replace("\n", "\r\n")
    r = _sign(f, text, script=_tree(tmp_path, _pub(key)))
    assert r.returncode == 0, r.stderr
    fp = kg_fp(Path(str(key) + ".pub"))
    assert r.stdout.strip().endswith(" by " + fp)
    armored = (tmp_path / "SHA256SUMS.sig").read_text(encoding="ascii")
    assert S.verify(f.read_bytes(), armored)["key"] == fp


@needs_tools
def test_a_key_this_release_does_not_pin_is_refused(tmp_path):
    """R2b: every installer would refuse its signature, so the release job stops instead."""
    key, f = kg_key(tmp_path), _sums(tmp_path)
    text = key.read_text(encoding="ascii")
    (tmp_path / "two").mkdir()
    other = _pub(kg_key(tmp_path / "two"))
    # the shipped list (the real release key) and a list with another key
    for script in (SCRIPT, _tree(tmp_path), _tree(tmp_path, other)):
        r = _sign(f, text, script=script)
        assert r.returncode == 1 and r.stdout == ""
        assert f"::error::the signing key ({kg_fp(Path(str(key) + '.pub'))}) is not a release key" in r.stderr
        assert not (tmp_path / "SHA256SUMS.sig").exists()
        assert "PRIVATE KEY" not in r.stderr and text.splitlines()[1] not in r.stderr
    # named only in a comment outside the list: not pinned
    s = _tree(tmp_path, other)
    sig = s.parents[1] / "foundry_platform" / "sshsig.py"
    sig.write_text(f'# "{_pub(key)}"\n' + sig.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    assert _sign(f, text, script=s).returncode == 1
    # a checkout with no list at all never signs
    sig.unlink()
    assert _sign(f, text, script=s).returncode != 0 and not (tmp_path / "SHA256SUMS.sig").exists()


@needs_tools
@pytest.mark.parametrize("key_text", [None, "", "  \r\n "])
def test_no_key_stops_the_job_and_leaves_no_sig(tmp_path, key_text):
    f = _sums(tmp_path)
    (tmp_path / "SHA256SUMS.sig").write_text("stale", encoding="ascii")
    r = _sign(f, key_text)
    assert r.returncode == 1 and r.stdout == ""
    assert r.stderr.startswith("::error::no signing key: the repository secret "
                               "FOUNDRY_RELEASE_SIGNING_KEY is not set (docs/RELEASE_SIGNING.md)")
    assert not (tmp_path / "SHA256SUMS.sig").exists()      # a stale .sig never stays


@needs_tools
def test_a_key_that_does_not_load_fails_without_printing_it(tmp_path):
    f = _sums(tmp_path)
    marker = "SECRETMARKER0123456789abcdefXYZ"
    bad = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{marker}\n-----END OPENSSH PRIVATE KEY-----\n"
    r = _sign(f, bad)
    assert r.returncode == 1
    assert "::error::the signing key does not load" in r.stderr
    assert marker not in r.stdout + r.stderr
    assert not (tmp_path / "SHA256SUMS.sig").exists()
    # a key with a passphrase does not load either (no prompt: GitHub Actions has no one to type)
    p = tmp_path / "pp"
    rr = subprocess.run([KG, "-q", "-t", "ed25519", "-N", "a passphrase", "-f", str(p)],
                        capture_output=True, timeout=60)
    assert rr.returncode == 0, rr.stderr
    text = p.read_text(encoding="ascii")
    r = _sign(f, text)
    assert r.returncode == 1 and "::error::the signing key does not load" in r.stderr
    body = text.splitlines()[1]
    assert body not in r.stdout + r.stderr


@needs_tools
def test_a_non_ed25519_key_is_refused(tmp_path):
    p = tmp_path / "ec"
    rr = subprocess.run([KG, "-q", "-t", "ecdsa", "-N", "", "-f", str(p)], capture_output=True,
                        timeout=60)
    assert rr.returncode == 0, rr.stderr
    f = _sums(tmp_path)
    r = _sign(f, p.read_text(encoding="ascii"))
    assert r.returncode == 1 and "::error::the signing key is not an ed25519 key" in r.stderr
    assert not (tmp_path / "SHA256SUMS.sig").exists()


@needs_tools
def test_a_stale_sig_is_replaced_and_a_missing_file_fails(tmp_path):
    key = kg_key(tmp_path)
    f = _sums(tmp_path)
    (tmp_path / "SHA256SUMS.sig").write_text("-----BEGIN SSH SIGNATURE-----\nold\n", encoding="ascii")
    s = _tree(tmp_path, _pub(key))
    r = _sign(f, key.read_text(encoding="ascii"), script=s)
    assert r.returncode == 0, r.stderr
    armored = (tmp_path / "SHA256SUMS.sig").read_text(encoding="ascii")
    assert S.verify(f.read_bytes(), armored)["key"] == kg_fp(Path(str(key) + ".pub"))
    # a second run over changed bytes signs the new bytes (ssh-keygen would ask before an
    # overwrite; the script removes the old .sig first)
    f.write_bytes(f.read_bytes() + b"\n")
    r = _sign(f, key.read_text(encoding="ascii"), script=s)
    assert r.returncode == 0, r.stderr
    armored = (tmp_path / "SHA256SUMS.sig").read_text(encoding="ascii")
    assert S.verify(f.read_bytes(), armored)["key"] == kg_fp(Path(str(key) + ".pub"))
    r = _sign(tmp_path / "nope", key.read_text(encoding="ascii"))
    assert r.returncode == 1 and "no such file" in r.stderr


# ------------------------------------------------------------------------- the workflow

def _wf() -> dict:
    return yaml.safe_load(WF.read_text(encoding="utf-8"))


def _files(step) -> list:
    raw = str(step["with"]["files"])
    return [p.strip() for line in raw.splitlines() for p in line.split(",") if p.strip()]


def _step_index(steps, pred) -> int:
    hits = [i for i, s in enumerate(steps) if pred(s)]
    assert len(hits) == 1, hits
    return hits[0]


def test_the_sums_list_keeps_the_ten_paths_then_the_two_new_and_the_commit_line():
    steps = _wf()["jobs"]["sums"]["steps"]
    run = steps[_step_index(steps, lambda s: s.get("name") == "SHA256SUMS")]["run"]
    m = re.search(r"for f in (.*?); do", run, re.S)
    assert m.group(1).replace("\\\n", " ").split() == OLD_TEN + NEW_TWO
    for p in OLD_TEN + NEW_TWO:
        assert (ROOT / p).is_file(), p
    lines = run.splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.startswith("done > dist/SHA256SUMS"))
    assert lines[i + 1:i + 4] == [
        "printf '@release  %s\\n' \"${GITHUB_REF_NAME#v}\" >> dist/SHA256SUMS",
        "printf '@file  %s\\n' SHA256SUMS >> dist/SHA256SUMS",
        "printf '@commit  %s\\n' \"$(git rev-parse HEAD)\" >> dist/SHA256SUMS"]
    comment = WF.read_text(encoding="utf-8")
    comment = comment[comment.index("# B11 (v0.181.300)"):comment.index("  sums:")]
    for p in NEW_TWO + ["@commit", "@release", "@file  SHA256SUMS", "FOUNDRY_RELEASE_SIGNING_KEY",
                        "ASSETS.SHA256SUMS", "preserve_order", "R2b", "When the"]:
        assert p in comment, p


@pytest.mark.skipif(not BASH, reason="Git bash not installed")
def test_the_sums_step_writes_lines_every_parser_reads_and_the_commit_last(tmp_path):
    steps = _wf()["jobs"]["sums"]["steps"]
    run = steps[_step_index(steps, lambda s: s.get("name") == "SHA256SUMS")]["run"]
    out = tmp_path / "dist"
    run = run.replace("mkdir -p dist", f'mkdir -p "{_p(out)}"').replace("dist/", _p(out) + "/")
    env = {**os.environ, "GITHUB_REF_NAME": "v0.181.358"}
    r = subprocess.run([BASH, "-c", "set -eo pipefail\n" + run], capture_output=True, text=True,
                       encoding="utf-8", cwd=str(ROOT), timeout=120, env=env)
    assert r.returncode == 0, r.stderr
    text = (out / "SHA256SUMS").read_text(encoding="utf-8")
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                          cwd=str(ROOT), check=True).stdout.strip()
    lines = text.splitlines()
    assert lines[-3:] == ["@release  0.181.358", "@file  SHA256SUMS", f"@commit  {head}"]
    assert re.fullmatch(r"[0-9a-f]{40}", head)
    assert [ln.split("  ", 1)[1] for ln in lines[:-3]] == OLD_TEN + NEW_TWO
    parsed = RS.parse_sums(text)
    assert parsed["@commit"] == head and parsed["@release"] == "0.181.358" and len(parsed) == 15
    assert RS._at_lines(text)["@file"] == ["SHA256SUMS"]
    blob = subprocess.run(["git", "cat-file", "blob", "HEAD:install/router.sh"],
                          capture_output=True, cwd=str(ROOT), check=True).stdout
    assert parsed["install/router.sh"] == hashlib.sha256(blob).hexdigest()


def _tests_wf() -> dict:
    return yaml.safe_load((WF.parent / "tests-linux.yml").read_text(encoding="utf-8"))


def _waits_for(jobs: dict, name: str) -> set:
    """The jobs `name` needs, through every step of the chain."""
    seen, todo = set(), [name]
    while todo:
        need = jobs[todo.pop()].get("needs") or []
        for n in [need] if isinstance(need, str) else need:
            if n not in seen:
                seen.add(n)
                todo.append(n)
    return seen


def test_nothing_is_signed_before_the_whole_suite_passed_on_the_tags_commit():
    """v0.181.368: a tag was signed and published with no test having run on GitHub."""
    jobs = _wf()["jobs"]
    signing = [n for n, j in jobs.items() if "sign-sums.sh" in yaml.safe_dump(j)]
    assert sorted(signing) == ["assets", "sums"]
    for name in signing:
        assert "tests" in _waits_for(jobs, name), name
        # GitHub skips a job whose need failed only when its own `if` has no status function
        cond = str(jobs[name].get("if") or "")
        assert not re.search(r"\b(always|failure|cancelled)\s*\(", cond), (name, cond)
    t = jobs["tests"]
    assert t["uses"] == "./.github/workflows/tests-linux.yml"
    # no secret reaches the tests, no write right, and no way to pass while they fail
    assert t["permissions"] == {"contents": "read"}
    assert "secrets" not in t and "if" not in t and "continue-on-error" not in t
    wf = _tests_wf()
    on = wf.get("on") or wf.get(True)                       # YAML 1.1 reads `on` as true
    assert "workflow_call" in on and "schedule" in on
    (job,) = wf["jobs"].values()
    assert "continue-on-error" not in job and "if" not in job
    run = [s for s in job["steps"] if "pytest" in str(s.get("run"))]
    # all of tests/: the parts of the matrix are every part there is, and none can be left out
    assert len(run) == 1 and run[0]["env"]["PARTS"] == "${{ strategy.job-total }}"
    assert run[0]["env"]["PART"] == "${{ matrix.part }}" and run[0]["shell"] == "bash"
    assert run[0]["run"].splitlines() == [
        'python tests/ci_part.py "$PART" "$PARTS" > "$RUNNER_TEMP/part.txt"',
        'wc -l "$RUNNER_TEMP/part.txt"',
        'xargs -a "$RUNNER_TEMP/part.txt" -x python -m pytest -q -n auto']
    assert set(job["strategy"]) == {"fail-fast", "matrix"} and list(job["strategy"]["matrix"]) == ["part"]
    n = len(job["strategy"]["matrix"]["part"])
    assert job["strategy"]["matrix"]["part"] == list(range(1, n + 1)) and n > 1
    listed = [f for k in range(1, n + 1) for f in ci_part.part(k, n)]
    there = {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("*.py")
             if p.name.startswith("test_") or p.name.endswith("_test.py")}
    assert len(listed) == len(set(listed)) and set(listed) == there and len(there) > 700
    assert "continue-on-error" not in run[0] and "if" not in run[0]
    # what it checks out is the tag's own commit: no `ref` of its own
    out = [s for s in job["steps"] if "actions/checkout" in str(s.get("uses"))]
    assert len(out) == 1 and "ref" not in (out[0].get("with") or {})


def test_the_secret_reaches_only_the_two_sign_steps():
    wf = _wf()
    assert "env" not in wf and all("env" not in j for j in wf["jobs"].values())
    signs = []
    for name, job in wf["jobs"].items():
        for step in job.get("steps") or []:
            if "secrets." in yaml.safe_dump(step):
                assert step.get("name") == "Sign", (name, step)
                # tags only (no secret on a workflow_dispatch from a branch); R2b: a failed signing
                # stops the job, so a sums file is never published without its signature
                assert step["if"] == "startsWith(github.ref, 'refs/tags/v')"
                assert "continue-on-error" not in step and "continue-on-error" not in job
                up = [s for s in job["steps"] if "action-gh-release" in s.get("uses", "")]
                assert job["steps"].index(step) < job["steps"].index(up[0]) and len(up) == 1
                assert "always()" not in up[0].get("if", "") and "failure()" not in up[0].get("if", "")
                assert step["env"] == {
                    "FOUNDRY_RELEASE_SIGNING_KEY": "${{ secrets.FOUNDRY_RELEASE_SIGNING_KEY }}"}
                signs.append((name, step["run"]))
    assert signs == [("sums", "bash packaging/sign-sums.sh dist/SHA256SUMS"),
                     ("assets", "bash packaging/sign-sums.sh dist/ASSETS.SHA256SUMS")]
    assert WF.read_text(encoding="utf-8").count("secrets.") == 2


def test_each_upload_lists_the_sig_first_after_the_sign_step():
    jobs = _wf()["jobs"]
    for job, sums in (("sums", "dist/SHA256SUMS"), ("assets", "dist/ASSETS.SHA256SUMS")):
        steps = jobs[job]["steps"]
        up = _step_index(steps, lambda s: "softprops/action-gh-release" in str(s.get("uses")))
        sign = _step_index(steps, lambda s: s.get("name") == "Sign")
        made = _step_index(steps, lambda s: str(s.get("name", "")).endswith("SHA256SUMS"))
        assert made < sign < up
        assert _files(steps[up]) == [sums + ".sig", sums]
        assert steps[up]["with"]["fail_on_unmatched_files"] is False
        assert steps[up]["with"]["preserve_order"] is True      # one after the other, .sig first
    # the sums upload runs only on tags (the assets job as a whole is tags only)
    ups = [s for s in jobs["sums"]["steps"] if "softprops" in str(s.get("uses"))]
    assert ups[0]["if"] == "startsWith(github.ref, 'refs/tags/')"


def test_the_assets_job_needs_both_builds_and_runs_on_tags():
    a = _wf()["jobs"]["assets"]
    assert a["needs"] == ["tests", "windows", "linux"]
    assert a["if"] == "startsWith(github.ref, 'refs/tags/')"
    assert a["runs-on"] == "ubuntu-latest"
    assert a["steps"][0]["uses"].startswith("actions/checkout@")
    step = a["steps"][1]
    assert step["name"] == "ASSETS.SHA256SUMS"
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}",
                           "BUILT_WINDOWS": "${{ needs.windows.outputs.sum }}",
                           "BUILT_LINUX": "${{ needs.linux.outputs.sum }}"}
    run = step["run"]
    assert "gh release download \"$GITHUB_REF_NAME\" -p 'FoundryClientSetup-*.exe'" in run
    assert "-p 'FoundryClient-*.AppImage' -D \"$in\"" in run and 'in="$(mktemp -d)"' in run


@pytest.mark.skipif(not BASH, reason="Git bash not installed")
def test_the_assets_step_writes_sorted_sums_and_the_commit_line(tmp_path):
    """The step's own script under Git bash, with a stand-in gh (a shell function, so no real gh
    and no network) that writes two files into the -D folder. v0.181.365 (R2b): signed only when
    they are the two files this run's own jobs built."""
    run = _wf()["jobs"]["assets"]["steps"][1]["run"]
    out = tmp_path / "dist"
    log = tmp_path / "gh.log"
    stub = (
        "gh() {\n"
        f'  printf "%s\\n" "$*" >> "{_p(log)}"\n'
        '  local d=""\n'
        '  while [ $# -gt 0 ]; do [ "$1" = -D ] && d="$2"; shift; done\n'
        '  [ -n "$d" ] && [ -z "$(ls -A "$d")" ] || return 9\n'
        '  printf "exe bytes" > "$d/FoundryClientSetup-0.181.358.exe"\n'
        '  printf "appimage bytes" > "$d/FoundryClient-0.181.358.AppImage"\n'
        "}\n")
    run = run.replace("mkdir -p dist", f'mkdir -p "{_p(out)}"').replace("dist/", _p(out) + "/")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GH_")}
    env["GITHUB_REF_NAME"] = "v0.181.358"
    env["GH_HOST"] = "gh.invalid"            # a real gh, if it ever ran, would reach nothing
    h = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    exe, app = (f"{h(b'exe bytes')}  FoundryClientSetup-0.181.358.exe",
                f"{h(b'appimage bytes')}  FoundryClient-0.181.358.AppImage")

    def step(**built):
        return subprocess.run([BASH, "-c", stub + run], capture_output=True, text=True,
                              encoding="utf-8", cwd=str(ROOT), env={**env, **built}, timeout=120)
    # the release page holds something else than this run built (or a job passed nothing on)
    for built in ({"BUILT_WINDOWS": exe, "BUILT_LINUX": app.replace(h(b'appimage bytes'), "0" * 64)},
                  {"BUILT_WINDOWS": exe, "BUILT_LINUX": ""}, {"BUILT_WINDOWS": exe, "BUILT_LINUX": exe}):
        r = step(**built)
        assert r.returncode == 1 and "::error::the release's files are not the ones this run built" in r.stderr
        assert "@release" not in (out / "ASSETS.SHA256SUMS").read_text(encoding="utf-8")
    r = step(BUILT_WINDOWS=exe, BUILT_LINUX=app)
    assert r.returncode == 0, r.stderr
    assert log.read_text(encoding="utf-8").split()[:3] == ["release", "download", "v0.181.358"]
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                          cwd=str(ROOT), check=True).stdout.strip()
    assert (out / "ASSETS.SHA256SUMS").read_text(encoding="utf-8") == (
        f"{h(b'appimage bytes')}  FoundryClient-0.181.358.AppImage\n"
        f"{h(b'exe bytes')}  FoundryClientSetup-0.181.358.exe\n"
        "@release  0.181.358\n@file  ASSETS.SHA256SUMS\n"
        f"@commit  {head}\n")


@pytest.mark.skipif(not BASH, reason="Git bash not installed")
@pytest.mark.parametrize("job,name", [("windows", "FoundryClientSetup-0.181.365.exe"),
                                      ("linux", "FoundryClient-0.181.365.AppImage")])
def test_the_build_jobs_pass_on_the_sha_256_of_what_they_built(tmp_path, job, name):
    """v0.181.365 (R2b): before the upload, so it is the built file's, not the release page's."""
    j = _wf()["jobs"][job]
    assert j["outputs"] == {"sum": "${{ steps.sum.outputs.line }}"}
    steps = j["steps"]
    i = _step_index(steps, lambda s: s.get("id") == "sum")
    assert i < _step_index(steps, lambda s: "action-gh-release" in str(s.get("uses")))
    assert steps[i]["shell"] == "bash" and "if" not in steps[i]

    def run():
        f = tmp_path / "out"
        f.write_text("", encoding="utf-8")
        r = subprocess.run([BASH, "-c", steps[i]["run"]], capture_output=True, text=True, encoding="utf-8",
                           cwd=str(tmp_path), env={**os.environ, "GITHUB_OUTPUT": _p(f)}, timeout=60)
        return r, f.read_text(encoding="utf-8")
    (tmp_path / "dist").mkdir()
    r, out = run()
    assert r.returncode == 1 and "::error::one built file was expected" in r.stderr and not out
    (tmp_path / "dist" / name).write_bytes(b"built")
    r, out = run()
    assert r.returncode == 0 and out == f"line={hashlib.sha256(b'built').hexdigest()}  {name}\n", r.stderr
    (tmp_path / "dist" / name.replace("365", "364")).write_bytes(b"old")
    r, out = run()
    assert r.returncode == 1 and not out


def test_every_action_is_named_by_its_commit():
    """v0.181.365 (R2b): a moved tag of someone else's action would run beside the signing key."""
    jobs = list(_wf()["jobs"].values()) + list(_tests_wf()["jobs"].values())
    uses = [s["uses"] for j in jobs for s in j.get("steps") or [] if "uses" in s]
    assert len(uses) >= 12
    for u in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u), u
