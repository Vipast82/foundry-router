"""foundry-blender (docs/plans/SLOT_BLENDER_PLAN.md B1): Blender on a Studio slot."""

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from foundry_coordinator import slot_blender as SB
from foundry_coordinator import slots


def _git(repo, *a):
    subprocess.run(["git", "-C", str(repo)] + list(a), check=True, capture_output=True)


def _repo(tmp_path):
    r = tmp_path / "wt"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("a", encoding="utf-8")
    (r / "gone.txt").write_text("g", encoding="utf-8")
    (r / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "c")
    return r


def test_local_changes_are_changed_new_and_deleted_files(tmp_path):
    r = _repo(tmp_path)
    (r / "a.txt").write_text("changed", encoding="utf-8")
    (r / "new").mkdir()
    (r / "new" / "b.py").write_text("b", encoding="utf-8")
    (r / "ignored").mkdir()
    (r / "ignored" / "x").write_text("x", encoding="utf-8")
    os.remove(r / "gone.txt")
    staged = r / "staged.txt"
    staged.write_text("s", encoding="utf-8")
    _git(r, "add", "staged.txt")
    files, deleted = SB.local_changes(str(r))
    assert sorted(files) == ["a.txt", "new/b.py", "staged.txt"]
    assert deleted == ["gone.txt"]


def test_remote_script_locks_uses_its_own_checkout_and_quotes_arguments():
    s = SB.remote_script("wt-1", 600, 0, ["-b", "--factory-startup", "-P", "tools/x.py", "--",
                                            "--name", "a b; rm -rf /"])
    assert 'flock -w 600 9' in s and f"exit {SB.BUSY_EXIT}" in s
    assert 'W="$HOME/work/blender$SFX"' in s and 'SFX=""; [ "$J" = 1 ] || SFX="-$J"' in s
    assert "refs/heads/blender/wt-1" in s
    assert "blender -t \"$T\" -b --factory-startup -P tools/x.py -- --name 'a b; rm -rf /' 1>&2" in s
    assert "-newer \"$M\"" in s and "-path ./.git" in s and "__pycache__" in s
    # threads given by the sprint are kept; a fixed --threads is used as given
    assert 'blender -t 2 ' in SB.remote_script("x", 5, 0, ["-t", "2", "-b"])
    assert "T=6\n" in SB.remote_script("x", 5, 6, ["-b"])


def _tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in entries:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    buf.seek(0)
    return buf


def test_receive_writes_only_inside_the_worktree(tmp_path):
    r = tmp_path / "wt"
    r.mkdir()
    back = SB.receive(_tar([("./assets/out.fbx", b"fbx"), ("../escape.txt", b"no"),
                            ("/abs.txt", b"no"), (".git/config", b"no"),
                            ("./sub/deep/x.png", b"png")]), str(r))
    assert back == ["assets/out.fbx", "sub/deep/x.png"]
    assert (r / "assets" / "out.fbx").read_bytes() == b"fbx"
    assert not (tmp_path / "escape.txt").exists() and not (r / ".git").exists()
    assert SB.receive(io.BytesIO(b""), str(r)) == []          # nothing back (a failed start)


def test_send_tar_carries_files_and_the_delete_list(tmp_path):
    r = _repo(tmp_path)
    (r / "a.txt").write_text("changed", encoding="utf-8")

    class Sink(io.BytesIO):
        def close(self):
            self.done = self.getvalue()
    sink = Sink()
    SB._send_tar(sink, str(r), ["a.txt"], ["gone.txt"])
    with tarfile.open(fileobj=io.BytesIO(sink.done)) as tf:
        names = tf.getnames()
        assert names == ["a.txt", SB._DELETE_LIST, SB._END_MARK]
        assert tf.extractfile(SB._DELETE_LIST).read() == b"gone.txt"


def test_cli_keeps_everything_after_the_first_dash_dash_for_blender(monkeypatch):
    seen = {}

    def fake_run(a, args):
        seen.update(host=a.host, container=a.container, args=args)
        return 0
    monkeypatch.setattr(SB, "run", fake_run)
    rc = slots.main(["blender", "--host", "studio@h", "--container", "c", "--",
                     "-b", "-P", "tools/x.py", "--", "--selftest"])
    assert rc == 0 and seen == {"host": "studio@h", "container": "c",
                                "args": ["-b", "-P", "tools/x.py", "--", "--selftest"]}


def test_no_slot_means_no_run_and_never_a_local_blender(tmp_path, capsys):
    r = _repo(tmp_path)
    a = type("A", (), {"repo": str(r), "config": "", "host": "", "container": "",
                       "au_push_url": "", "ssh": "", "id": "", "threads": 0, "wait": 5})()
    assert SB.run(a, ["-b"]) == 2
    assert "no slot to run on" in capsys.readouterr().err


# ----------------------------------------------------------------------------- B2: sprints

class _Prof:
    def __init__(self, workspace, raw, pid="animaluprising", slot=""):
        self.workspace, self.raw, self.id = str(workspace), raw, pid
        if slot:
            self.__dict__["slot"] = slot


def _raw(blender_slot="slot-1", host="studio@192.168.0.115"):
    return {"blender": {"slot": blender_slot},
            "slots": {"slot-1": {"container": "studio-slot", "host": host},
                      "slot-9": {"container": "x", "host": "studio@h9", "enabled": False}},
            "role_rules": {}}


def test_blender_slot_comes_from_the_track_then_the_project():
    assert SB.blender_slot(_Prof("w", _raw())) == "slot-1"
    assert SB.blender_slot(_Prof("w", _raw(""))) == ""
    assert SB.blender_slot(_Prof("w", _raw(""), slot="slot-2")) == "slot-2"   # a slot-bound track
    assert SB.deny_rules(_Prof("w", _raw(""))) == []
    assert {r["pattern"] for r in SB.deny_rules(_Prof("w", _raw()))} == set(SB.local_patterns())


def test_prepare_writes_a_drop_in_for_blender(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_BLENDER_DIR", str(tmp_path / "fb"))
    ws = tmp_path / "AnimalUprising"
    ws.mkdir()
    b = SB.prepare(_Prof(ws, _raw()), str(tmp_path / "state"))
    assert b["slot"] == "slot-1" and os.path.isfile(b["command"])
    cfg = json.loads(open(b["config"], encoding="utf-8").read())
    assert cfg["host"] == "studio@192.168.0.115" and cfg["container"] == "studio-slot"
    assert cfg["workspace"] == os.path.realpath(str(ws))
    text = open(b["command"], encoding="utf-8").read()
    assert "-m foundry_coordinator.slots blender --config" in text and "--repo" in text
    assert ".foundry-coordinator" not in b["command"]
    assert ("%*" in text) if os.name == "nt" else ('"$@"' in text)
    assert SB.prepare(_Prof(ws, _raw("")), str(tmp_path / "state")) is None
    assert "no enabled slot slot-9" in SB.prepare(_Prof(ws, _raw("slot-9")), str(tmp_path))["error"]
    assert "local container slot" in SB.prepare(_Prof(ws, _raw(host="")), str(tmp_path))["error"]


def test_absolute_paths_inside_the_worktree_become_relative(tmp_path):
    r = tmp_path / "wt"
    (r / "tools" / "blender").mkdir(parents=True)
    tool = r / "tools" / "blender" / "x.py"
    tool.write_text("", encoding="utf-8")
    out, why = SB.relative_args(str(r), ["-b", "-P", str(tool), "--", "--selftest"])
    assert why == "" and out == ["-b", "-P", "tools/blender/x.py", "--", "--selftest"]
    other = tmp_path / "elsewhere.blend"
    other.write_text("", encoding="utf-8")
    out, why = SB.relative_args(str(r), ["-b", str(other)])
    assert out == [] and "outside the worktree" in why


def test_kilo_rules_deny_the_local_blender_while_it_runs_on_a_slot(tmp_path, monkeypatch):
    from foundry_coordinator import kilo_config as KC
    monkeypatch.setattr(SB._plat, "is_windows", lambda: True)     # Windows' rules (Linux: below)
    rules = KC.with_extra({"implementer": {}}, SB.deny_rules(_Prof("w", _raw())))
    from foundry_automation import role_rules as RR
    for role in RR.RULE_ROLES:
        assert {"permission": "bash", "pattern": "*blender.exe*", "action": "deny"} \
            in rules[role]["extra"]
    assert KC.with_extra({"implementer": {}}, []) == {"implementer": {}}
    # what the GUI path tester says for the generated rules (it takes one role's rules)
    t = RR.test("implementer", rules["implementer"], "bash",
                '"C:/Program Files/Blender Foundation/Blender 4.5/blender.exe" -b')
    assert t["decision"] == "deny", t
    t = RR.test("implementer", rules["implementer"], "bash",
                'py -3 tools\\guard\\run.py --name blender --shell none -- '
                '"C:/Users/x/.foundry-blender/animaluprising-1.cmd" -b')
    # the drop-in itself is allowed: it lives in ~/.foundry-blender (bash rules deny every
    # command naming .foundry-coordinator, where it first lived)
    assert t["decision"] == "allow", t
    # the Blender tools themselves stay allowed
    t = RR.test("implementer", rules["implementer"], "bash", "py -3 tools/assets/selftest_all.py")
    assert t["decision"] == "allow", t


@pytest.mark.parametrize("cmd,decision", [
    ("blender -b scene.blend", "deny"),
    ("/usr/bin/blender -b scene.blend", "deny"),
    ("/opt/blender/blender -b", "deny"),
    ("/home/x/blender-4.5-linux-x64/blender --background", "deny"),
    ("blender", "deny"),
    ("cd /tmp && blender -b x.blend", "deny"),
    ("true; blender -b", "deny"),
    ("echo x | blender -b", "deny"),
    ("nice blender -b", "deny"),
    ("env blender -b", "deny"),
    ("env DISPLAY=:0 blender -b", "deny"),
    ("timeout 600 blender -b x.blend", "deny"),
    ("xvfb-run -a blender -b", "deny"),
    ("sudo -u x blender -b", "deny"),
    ("python3 tools/guard/run.py --name blender --shell none -- blender -b x.blend", "deny"),
    ("python3 tools/guard/run.py --name blender --shell none -- /usr/bin/blender -b", "deny"),
    ("/home/x/apps/blender/blender -b", "deny"),
    ("cd tools/blender && python3 x.py", "allow"),
    ("ls tools/blender", "allow"),
    ("python3 tools/blender/check.py --out tools/blender/out", "allow"),
    ("find tools/blender -name '*.py'", "allow"),
    ("grep -rn Mesh tools/blender --include=*.py", "allow"),
    ("cat tools/blender/blender_util.py", "allow"),
    ('git commit -m "fix(blender): hero mesh"', "allow"),
    ("python3 tools/guard/run.py --name blender -- /home/x/.foundry-blender/au-1.sh -b -P "
     "tools/blender/x.py -- blender_out/hero.glb", "allow"),
    ('python3 tools/guard/run.py --name blender --shell none -- "blender" -b', "deny"),
    ('python3 tools/guard/run.py --name blender --shell bash -- "blender -b x.blend"', "deny"),
    ('bash -c "blender -b x.blend"', "deny"),
    ("flatpak run org.blender.Blender -b", "deny"),
    ("snap run blender -b", "deny"),
    ("python3 tools/assets/selftest_all.py --blender blender", "deny"),
    ("./blender -b", "deny"),
    ("python3 tools/guard/run.py --timeout 600 --name blender -- /home/x/.foundry-blender/au-1.sh",
     "allow"),
    ("nohup blender -b &", "deny"),
    ("sh -c \"$(blender --version)\"", "deny"),
    ("python3 tools/guard/run.py --name blender-tree --bg -- /home/x/.foundry-blender/au-1.sh -b",
     "allow"),
    ("python3 tools/guard/run.py --name blender --shell none -- /home/x/.foundry-blender/au-1.sh -b",
     "allow"),
    ("/home/x/.foundry-blender/au-1.sh -b -P tools/blender/x.py", "allow"),
    ("python3 tools/assets/selftest_all.py", "allow")])
def test_on_linux_the_local_blender_is_denied_and_the_drop_in_is_not(monkeypatch, cmd, decision):
    from foundry_automation import role_rules as RR
    from foundry_coordinator import kilo_config as KC
    monkeypatch.setattr(SB._plat, "is_windows", lambda: False)
    rules = KC.with_extra({"implementer": {}}, SB.deny_rules(_Prof("w", _raw())))
    t = RR.test("implementer", rules["implementer"], "bash", cmd)
    assert t["decision"] == decision, (cmd, t)


def test_the_config_pull_rewrites_kilo_when_the_blender_setting_changes():
    from foundry_automation import document as D
    from foundry_coordinator.config_pull import role_rules_changed
    a = D.empty("x")
    b = D.empty("x")
    b["settings"]["blender"] = {"slot": "slot-1"}
    assert role_rules_changed(a, b)


# ----------------------------------------------------------------------------- B2b: library

def test_library_manifest_and_diff(tmp_path):
    lib = tmp_path / "AssetLibrary"
    (lib / "K1_KenneyNatureKit" / "Models").mkdir(parents=True)
    (lib / "K1_KenneyNatureKit" / "Models" / "rock.glb").write_bytes(b"rock")
    (lib / "Q4b" ).mkdir()
    (lib / "Q4b" / "Lilypad.fbx").write_bytes(b"lily")
    (lib / ".cache").mkdir()
    (lib / ".cache" / "x").write_bytes(b"skip")
    m = SB.lib_manifest(str(lib))
    assert sorted(m) == ["K1_KenneyNatureKit/Models/rock.glb", "Q4b/Lilypad.fbx"]
    assert m["Q4b/Lilypad.fbx"][0] == 4
    # nothing on the slot yet: everything goes
    assert SB.lib_diff(m, {}) == (sorted(m), [])
    # the slot has an old rock and a file deleted here
    remote = {"K1_KenneyNatureKit/Models/rock.glb": [3, 1], "Q4b/Lilypad.fbx": m["Q4b/Lilypad.fbx"],
              "old/gone.fbx": [1, 1]}
    assert SB.lib_diff(m, remote) == (["K1_KenneyNatureKit/Models/rock.glb"], ["old/gone.fbx"])
    assert SB.lib_hash(m) == SB.lib_hash(dict(reversed(list(m.items()))))   # order-free


def test_library_sync_skips_a_missing_library(tmp_path):
    ok, msg = SB.lib_sync({"container": "c", "host": "h"}, str(tmp_path / "none"))
    assert ok and "skipped" in msg


def test_run_script_points_the_tools_at_the_slots_copy():
    s = SB.remote_script("x", 5, 0, ["-b"], library=True)
    assert 'export AU_ASSET_LIBRARY="$HOME/assetlib"' in s
    assert 'ln -sfn "$HOME/assetlib" "$W/C:/Roblox/AssetLibrary"' in s
    assert 'ln -sfn "$HOME/assetlib" "$W/C:\\Roblox\\AssetLibrary"' in s
    # links are made after `git clean` and before the marker, so they are never copied back
    assert s.index("clean -q -fd") < s.index("ln -sfn") < s.index('touch "$M"')
    assert "AU_ASSET_LIBRARY" not in SB.remote_script("x", 5, 0, ["-b"])


def test_prepare_records_the_library(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_BLENDER_DIR", str(tmp_path / "fb"))
    ws = tmp_path / "w"
    ws.mkdir()
    raw = _raw()
    b = SB.prepare(_Prof(ws, raw), str(tmp_path))
    assert json.loads(open(b["config"], encoding="utf-8").read())["library"] == "C:/Roblox/AssetLibrary"
    raw["blender"]["library"] = ""
    b = SB.prepare(_Prof(ws, raw), str(tmp_path))
    assert json.loads(open(b["config"], encoding="utf-8").read())["library"] == ""


def test_remote_script_clones_shared_and_relinks_an_old_copy():
    """2026-11-11 slot-3: three plain clones of the mirror (12 GB of history each) filled the disk,
    it went read-only mid gate. A new copy borrows the mirror's objects; an old one is relinked;
    a lock left by a cut-off checkout is cleared under the job's flock."""
    s = SB.remote_script("wt-1", 600, 0, ["-b"])
    assert 'git clone -q --shared /work/AnimalUprising "$W"' in s
    assert "au_share() {" in s and 'au_share "$W" /work/AnimalUprising' in s
    assert 'rm -f "$W/.git/index.lock"' in s
    # the lock is cleared only after this job holds its copy's flock
    assert s.index("flock -w 600 9") < s.index('rm -f "$W/.git/index.lock"')
    assert s.index('rm -f "$W/.git/index.lock"') < s.index('git -C "$W" fetch')


def _share_fn(text: str) -> str:
    """The au_share function body as written in a script (from its line to the closing brace)."""
    start = text.index("au_share() {")
    end = text.index("\n}\n", start) + 3
    body = text[start:end].replace("\r\n", "\n")
    # each script reports in its own way; the logic must match
    return "\n".join(l for l in body.splitlines() if "now shares" not in l)


def test_the_slot_scripts_carry_the_same_share_function():
    root = Path(__file__).resolve().parents[1] / "contrib" / "studio-slot"
    want = _share_fn(SB.SHARE_FN)
    for name in ("slot-checkout.sh", "entrypoint.sh"):
        text = (root / name).read_text(encoding="utf-8")
        assert _share_fn(text) == want, name
    co = (root / "slot-checkout.sh").read_text(encoding="utf-8")
    assert "git clone -q --no-checkout --shared" in co and 'au_share "$CO"' in co
    assert 'find "$CO/.git/index.lock" -mmin +10 -delete' in co
    ep = (root / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'git clone -q --shared "$AU_SOURCE" "$AU_CHECKOUT"' in ep and 'au_share "$AU_CHECKOUT"' in ep


def _bash():
    import shutil
    b = shutil.which("bash")
    if not b:
        pytest.skip("no bash")
    return b


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_au_share_relinks_a_full_clone_and_keeps_head_and_work(tmp_path):
    bash = _bash()
    src = tmp_path / "mirror.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "master")
    for i in range(3):
        (seed / f"f{i}.txt").write_text("x" * 5000 + str(i))
        _git(seed, "add", "-A")
        _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"c{i}")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(src)], check=True)
    co = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", "--no-local", str(src), str(co)], check=True)
    (co / "f0.txt").write_text("dirty")                     # uncommitted work survives
    (co / ".git" / "objects" / "info").mkdir(exist_ok=True)
    head0 = _git(co, "rev-parse", "HEAD")
    script = SB.SHARE_FN + f'au_share "{co.as_posix()}" "{src.as_posix()}"\n'
    r = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    alt = (co / ".git" / "objects" / "info" / "alternates").read_text().strip()
    assert alt.endswith("mirror.git/objects")
    assert _git(co, "rev-parse", "HEAD") == head0
    assert _git(co, "status", "--porcelain") == "M f0.txt"
    assert _git(co, "fsck", "--connectivity-only", "--no-dangling") == ""
    # every object now comes from the mirror: the copy keeps no pack of its own
    assert not list((co / ".git" / "objects" / "pack").glob("*.pack"))
    # a second run leaves a linked copy alone
    r = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0 and "now shares" not in r.stderr


def test_au_share_leaves_a_copy_whose_head_the_mirror_lacks(tmp_path):
    bash = _bash()
    src = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(src)], check=True)
    co = tmp_path / "copy"
    co.mkdir()
    _git(co, "init", "-q")
    (co / "a.txt").write_text("a")
    _git(co, "add", "-A")
    _git(co, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "local only")
    script = SB.SHARE_FN + f'au_share "{co.as_posix()}" "{src.as_posix()}"\n'
    r = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert not (co / ".git" / "objects" / "info" / "alternates").exists()
