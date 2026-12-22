"""v0.181.305: `python -m foundry_coordinator new-game` (Roblox game factory plan 1.8, 7.1).

The seed renders kits/roblox/template into an EMPTY repo, writes .foundry/kit.lock, commits
`kit: initial v<kit>`, pushes only with --push and an OK, and writes a settings draft. It
refuses any repo that already has commits. A local bare repo stands in for GitHub / Forgejo."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import newgame as NG
from foundry_coordinator.cli import main as cli_main


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout.strip()


@pytest.fixture()
def bare(tmp_path):
    b = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(b)], check=True)
    return b


def _args(tmp_path, repo, **kw):
    d = dict(project_id="crash", name="Crashmageddon", repo=str(repo),
             dest=str(tmp_path / "Crash"), branch="main", studio_sync="mcp_push",
             rojo_fallback=False, client="opencode", assets="on", env_prefix="",
             package_name="", test_universe=0, test_place=0, live_universe=0, live_place=0,
             rojo_port=34872, push_bridge_port=34873, push_url="", push=False, yes=False,
             draft_dir=str(tmp_path / "profiles"))
    d.update(kw)
    return SimpleNamespace(**d)


def _env(monkeypatch, tmp_path):
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@x"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@x")):
        monkeypatch.setenv(k, v)


def test_seed_renders_commits_locks_and_writes_a_draft(tmp_path, bare, monkeypatch):
    _env(monkeypatch, tmp_path)
    out = NG.seed(_args(tmp_path, bare.as_uri(), test_place=55, live_place=77),
                  say=lambda s: None)
    root = Path(out["path"])
    assert out["env_prefix"] == "CRASH" and not out["pushed"]
    assert git(root, "log", "--format=%s") == f"kit: initial v{NG.kit_version()}"
    assert git(root, "status", "--porcelain") == ""
    with open(root / "game.toml", "rb") as f:
        game = tomllib.load(f)
    assert game["game"]["env_prefix"] == "CRASH" and game["game"]["studio_sync"] == "mcp_push"
    assert game["ids"]["test_place"] == 55 and game["ids"]["live_place"] == 77
    lock = json.loads((root / ".foundry" / "kit.lock").read_text(encoding="utf-8"))
    assert lock["kit"] == "roblox" and lock["version"] == NG.kit_version()
    assert lock["options"] == {"studio_sync": "mcp_push", "assets": True,
                               "rojo_fallback": False, "client": "opencode"}
    assert "game.toml" in lock["files"] and not any(
        "{{" in (root / rel).read_text(encoding="utf-8", errors="replace")
        for rel in lock["files"] if rel.endswith((".toml", ".md", ".luau", ".lua", ".py")))
    assert not (root / "tools" / "rojo_serve.ps1").exists()        # rojo-only file dropped
    assert git(bare, "branch", "--list") == ""                        # nothing pushed
    draft = tmp_path / "profiles" / "crash" / "project.draft.toml"
    from foundry_coordinator.profile import from_raw
    raw = tomllib.loads(draft.read_text(encoding="utf-8"))
    assert raw["id"] == "crash" and raw["roblox"]["env_prefix"] == "CRASH"
    assert raw["roblox"]["never_publish_place_ids"] == [77]
    assert raw["client"]["kind"] == "opencode" and raw["workspace"]["branch"] == "main"
    assert raw["workspace"]["clone_url"] == bare.as_uri()
    prof = from_raw(raw, str(draft))                                  # the draft loads
    assert prof.id == "crash"
    assert not (tmp_path / "profiles" / "crash" / "project.toml").exists()


def test_push_needs_an_ok(tmp_path, bare, monkeypatch):
    _env(monkeypatch, tmp_path)
    said = []
    out = NG.seed(_args(tmp_path, bare.as_uri(), push=True), say=said.append, ask=lambda q: "no")
    assert not out["pushed"] and git(bare, "branch", "--list") == ""
    assert any("About to push main" in s for s in said)
    out2 = NG.seed(_args(tmp_path / "b", bare.as_uri(), push=True, dest=str(tmp_path / "C2"),
                         draft_dir=str(tmp_path / "p2")), say=lambda s: None,
                   ask=lambda q: "yes")
    assert out2["pushed"] and git(bare, "rev-parse", "main") == out2["sha"]


def test_refuses_a_repo_with_commits(tmp_path, bare, monkeypatch):
    _env(monkeypatch, tmp_path)
    NG.seed(_args(tmp_path, bare.as_uri(), push=True, yes=True), say=lambda s: None)
    with pytest.raises(NG.SeedError, match="already has commits"):
        NG.seed(_args(tmp_path, bare.as_uri(), dest=str(tmp_path / "again"),
                      draft_dir=str(tmp_path / "p3")), say=lambda s: None)
    local = tmp_path / "local"
    local.mkdir()
    git(local, "init", "-q")
    (local / "x.txt").write_text("x", encoding="utf-8")
    git(local, "add", "x.txt")
    git(local, "commit", "-q", "-m", "x")
    with pytest.raises(NG.SeedError, match="already has commits"):
        NG.seed(_args(tmp_path, local, draft_dir=str(tmp_path / "p4")), say=lambda s: None)


def test_local_folder_rojo_kilo_and_no_assets(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    folder = tmp_path / "Fresh"
    out = NG.seed(_args(tmp_path, folder, studio_sync="rojo", client="kilo", assets="off",
                        env_prefix="FR"), say=lambda s: None)
    root = Path(out["path"])
    assert (root / "tools" / "rojo_serve.ps1").exists()
    assert not (root / "tools" / "blender" / "export_fbx.py").exists()
    assert "rojo" in tomllib.loads((root / "rokit.toml").read_text(encoding="utf-8"))["tools"]
    raw = tomllib.loads((tmp_path / "profiles" / "crash" / "project.draft.toml")
                        .read_text(encoding="utf-8"))
    assert raw["client"]["kind"] == "kilo" and raw["client"]["agent"] == "code"
    assert raw["roblox"]["studio_sync"] == "rojo" and raw["roblox"]["rojo_port"] == 34872
    assert raw["roblox"]["asset_pipeline"] is False


def test_rojo_fallback_keeps_the_pin(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    out = NG.seed(_args(tmp_path, tmp_path / "F", rojo_fallback=True), say=lambda s: None)
    root = Path(out["path"])
    assert "rojo" in tomllib.loads((root / "rokit.toml").read_text(encoding="utf-8"))["tools"]
    assert not (root / "tools" / "rojo_serve.ps1").exists()


def test_bad_input_is_refused_before_anything_is_written(tmp_path):
    for kw, msg in ((dict(project_id="Bad Id"), "--id"), (dict(env_prefix="AU"), "AnimalUprising"),
                    (dict(env_prefix="1x"), "--env-prefix"), (dict(rojo_port=80), "ports")):
        with pytest.raises(NG.SeedError, match=msg):
            NG.seed(_args(tmp_path, tmp_path / "never", **kw), say=lambda s: None)
    assert not (tmp_path / "never").exists()
    (tmp_path / "profiles" / "crash").mkdir(parents=True)
    (tmp_path / "profiles" / "crash" / "project.toml").write_text("x", encoding="utf-8")
    with pytest.raises(NG.SeedError, match="already exists"):
        NG.seed(_args(tmp_path, tmp_path / "never"), say=lambda s: None)


def test_cli_entry_point_needs_no_coordinator_state(tmp_path, monkeypatch, capsys):
    """The command runs before the coordinator is built: no --state, no profiles."""
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr("foundry_coordinator.cli.build",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("built")))
    rc = cli_main(["new-game", "--id", "cli-game", "--repo", str(tmp_path / "G"),
                   "--sync", "manual", "--assets", "off",
                   "--draft-dir", str(tmp_path / "profiles")])
    assert rc == 0, capsys.readouterr()
    assert (tmp_path / "profiles" / "cli-game" / "project.draft.toml").is_file()
    rc = cli_main(["new-game", "--id", "cli-game", "--repo", str(tmp_path / "G"),
                   "--sync", "manual", "--draft-dir", str(tmp_path / "p2")])
    assert rc == 2 and "already has commits" in capsys.readouterr().err


def test_env_prefix_and_repo_name_defaults():
    assert NG.default_env_prefix("crashmageddon") == "CRASHMAGEDDO"
    assert NG.default_env_prefix("au") == "AUX" and NG.default_env_prefix("9lives") == "G9LIVES"
    assert NG.repo_name_of("https://github.com/o/Crash.git", "x") == "Crash"
    assert NG.repo_name_of("git@host:o/Crash.git", "x") == "Crash"
    assert NG.repo_name_of("C:/Roblox/Fresh", "x") == "Fresh"


# ----------------------------------------------------------------------- the kit's example (1.7)

EXAMPLE = Path(NG.EXAMPLE)


def test_the_kit_example_profile_loads_and_is_a_kit_game(tmp_path):
    from foundry_coordinator.profile import from_raw
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    prof = from_raw(raw, str(EXAMPLE))
    assert prof.client["kind"] == "opencode"
    assert raw["adapter"]["module"].startswith("foundry_coordinator.projects.roblox.adapter:")
    assert raw["roblox"]["agent_prefix"] == "" and raw["roblox"]["studio_sync"] == "mcp_push"
    assert prof.fast_lane["gate_module"] == "foundry_coordinator.projects.roblox.studio_gate"
    assert "docs/MASTER_ORDER.md" in raw["closeout"]["exempt_paths"]
    # the role agents are the kit's plain names
    assert {raw["role_rules"][r]["agent"] for r in raw["role_rules"]} == {
        "review", "deep-review", "visual-review", "planner", "research", "helper"}


def test_installer_uses_the_kit_example_for_a_kit_game(tmp_path):
    from foundry_client import workstation as W
    profiles = tmp_path / "profiles"
    (profiles / "_template").mkdir(parents=True)
    (profiles / "_template" / "project.example.toml").write_text("x", encoding="utf-8")
    (profiles / "roblox").mkdir()
    (profiles / "roblox" / "project.example.toml").write_text(
        EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    game = tmp_path / "game"
    game.mkdir()
    assert W.example_for(str(profiles), "crash", str(game)).endswith(
        str(Path("_template") / "project.example.toml"))
    (game / "game.toml").write_text(
        '[game]\nname = "Crash"\nproject_id = "crash"\nenv_prefix = "CRASH"\n'
        'kit_version = "1.0.0"\nstudio_sync = "manual"\n[ports]\nrojo = 34872\n'
        'push_bridge = 34900\n[ids]\ntest_universe = 1\ntest_place = 2\nlive_universe = 3\n'
        'live_place = 4\n', encoding="utf-8")
    src = W.example_for(str(profiles), "crash", str(game))
    assert src.endswith(str(Path("roblox") / "project.example.toml"))
    L = W.layout("/srv/foundry", "crash")
    enr = {"project": "crash", "game": {"branch": "main"}, "router_http": "http://r:11435",
           "client_kind": "opencode"}
    raw = tomllib.loads(W.project_toml(EXAMPLE.read_text(encoding="utf-8"), enr, L, 4120,
                                       W.kit_game(str(game))))
    assert raw["id"] == "crash" and raw["name"] == "Crash"
    rb = raw["roblox"]
    assert rb["env_prefix"] == "CRASH" and rb["studio_sync"] == "manual"
    assert (rb["test_universe_id"], rb["test_place_id"], rb["live_universe_id"]) == (1, 2, 3)
    assert rb["never_publish_place_ids"] == [4] and rb["push_bridge_port"] == 34900
    assert raw["client"]["url"] == "http://127.0.0.1:4120"
    assert W.kit_game(str(tmp_path)) == {}


# ----------------------------------------------------------------------- Git hosting (1.8, 12.2)

def test_git_hosting_fields_are_in_the_schema_with_ui_groups():
    from foundry_automation import schema
    f = {x.key: x for x in schema.FIELDS}
    for k in ("git_hosting", "git_primary", "git_provider", "push_url", "ssh_host_key",
              "web_url", "push_chunk_mb", "mirror_url", "mirror_key_secret",
              "mirror_ssh_host_key", "mirror_web_url", "clone_url", "repo_key_secret"):
        assert f[f"workspace.{k}"].group == "git_hosting", k
    assert f["workspace.git_hosting"].enum == ["github", "lan", "both"]
    assert f["workspace.git_provider"].enum == ["github", "forgejo", "plain"]
    assert f["workspace.push_chunk_mb"].default == -1
    assert any(g["id"] == "git_hosting" for g in schema.GROUPS)


def test_push_chunk_size_comes_from_the_project_first():
    from foundry_coordinator import pushjob
    def P(ws=None, auto=None):
        raw = {"workspace": ws or {}}
        if auto is not None:
            raw["automation"] = auto
        return SimpleNamespace(profile=SimpleNamespace(raw=raw))
    fake = lambda P, k: 1500                          # noqa: E731
    assert pushjob.chunk_mb(P(), fake) == 1500                         # -1 / unset: automation
    assert pushjob.chunk_mb(P({"push_chunk_mb": -1}), fake) == 1500
    assert pushjob.chunk_mb(P({"push_chunk_mb": 0}), fake) == 0        # a LAN server: never
    assert pushjob.chunk_mb(P({"push_chunk_mb": 300}), fake) == 300
    assert pushjob.chunk_mb(P({"push_chunk_mb": "x"}), fake) == 1500
    # v0.181.371 (plan 12.2): unset, the size follows the server's kind; a set one always wins
    assert pushjob.chunk_mb(P({"git_provider": "forgejo"}), fake) == 0
    assert pushjob.chunk_mb(P({"git_provider": "forgejo", "push_chunk_mb": -1}), fake) == 0
    assert pushjob.chunk_mb(P({"git_provider": "forgejo", "push_chunk_mb": 300}), fake) == 300
    for prov in ("github", "plain", ""):
        assert pushjob.chunk_mb(P({"git_provider": prov}), fake) == 1500
    assert pushjob.chunk_mb(P(), lambda P, k: 1 / 0) == 0


def test_size_refusals_cover_a_proxy_body_limit():
    from foundry_coordinator import pushjob
    for msg in ("remote: error: pack exceeds maximum allowed size",
                "error: RPC failed; HTTP 413 curl 22 The requested URL returned error: 413",
                "client intended to send too large body (client_max_body_size)"):
        assert pushjob.size_refusal(msg), msg
    for msg in ("Permission denied (publickey).", "rejected: non-fast-forward",
                "Host key verification failed."):
        assert not pushjob.size_refusal(msg), msg


def test_installer_pins_the_host_key_and_sets_the_push_url(tmp_path):
    from foundry_client import workstation as W
    assert W.ssh_host("git@github.com:me/g.git") == "github.com"
    assert W.ssh_host("ssh://git@forgejo.lan:2222/me/g.git") == "[forgejo.lan]:2222"
    assert W.ssh_host("ssh://git@forgejo.lan/me/g.git") == "forgejo.lan"
    assert W.ssh_host("https://github.com/me/g.git") == "" and W.ssh_host("C:/x/g") == ""
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"
    enr = {"project": "crash", "game": {"clone_url": "ssh://git@forgejo.lan:2222/me/g.git",
                                        "repo_key": key, "push_url": "ssh://git@x/me/g.git",
                                        "ssh_host_key": "ssh-ed25519 AAAAC3x\n# c\n"}}
    a = W.repo_access(enr, str(tmp_path))
    kh = tmp_path / ".ssh" / "foundry-crash-known_hosts"
    # a bare `type key` line is for the clone's host and the push URL's host
    assert kh.read_text(encoding="utf-8") == ("[forgejo.lan]:2222 ssh-ed25519 AAAAC3x\n"
                                              "x ssh-ed25519 AAAAC3x\n")
    assert "StrictHostKeyChecking=yes" in a["clone_ssh"] and str(kh) in a["clone_ssh"]
    assert "StrictHostKeyChecking=yes" in a["core_ssh"] and "-i " in a["core_ssh"]
    assert a["push_url"] == "ssh://git@x/me/g.git"
    # nothing pinned, no push URL: exactly the commands the installers always ran
    plain = W.repo_access({"project": "au", "game": {"clone_url": "git@github.com:me/g.git",
                                                     "repo_key": key}}, str(tmp_path))
    p = plain["path"]
    assert plain["clone_ssh"] == f'ssh -i "{p}" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new'
    assert plain["core_ssh"] == f'ssh -i "{p}" -o IdentitiesOnly=yes'
    assert plain["push_url"] == "" and plain["known_hosts"] == ""
    https = W.repo_access({"project": "h", "game": {"clone_url": "https://github.com/me/g.git",
                                                    "ssh_host_key": "ssh-ed25519 K"}},
                          str(tmp_path))
    assert https["clone_ssh"] == "" and https["kind"] == "none"
    # a pin with no deploy key still pins the clone
    pin = W.repo_access({"project": "n", "game": {"clone_url": "git@h.lan:me/g.git",
                                                  "ssh_host_key": "h.lan ssh-rsa AAA"}},
                        str(tmp_path))
    assert pin["clone_ssh"].startswith("ssh -o UserKnownHostsFile=")


def test_setup_clone_uses_the_pin_and_push_url(tmp_path):
    from foundry_client.setup_api import SetupService
    runs = []

    class R:
        def exists(self, p):
            return False

        def run(self, argv, env=None, timeout=0):
            runs.append((list(argv), dict(env or {})))
            return SimpleNamespace(ok=True, out="")

    class J:
        def step(self, *a):
            pass

    api = SetupService.__new__(SetupService)
    api._git = lambda r: "git"
    repo = {"kind": "ssh", "path": "/k", "clone_ssh": "ssh -o StrictHostKeyChecking=yes X",
            "core_ssh": "ssh CORE", "push_url": "ssh://p/g.git"}
    enr = {"game": {"clone_url": "ssh://h/g.git", "branch": "main"}, "repo": repo}
    assert api._step_game(J(), R(), enr, {"game": str(tmp_path / "g")})
    clone = [x for x in runs if "clone" in x[0]][0]
    assert clone[1]["GIT_SSH_COMMAND"] == "ssh -o StrictHostKeyChecking=yes X"
    cfg = [x[0][-2:] for x in runs if "config" in x[0]]
    assert ["core.sshCommand", "ssh CORE"] in cfg and ["remote.origin.pushurl", "ssh://p/g.git"] in cfg


def test_router_hands_the_git_hosting_values_to_the_installer():
    from foundry_router import machines as M
    svc = SimpleNamespace(automation=SimpleNamespace(deployed=lambda p: {"doc": {"settings": {
        "workspace": {"clone_url": "u", "push_url": "pu", "ssh_host_key": "k",
                      "repo_key_secret": "s"}}}}))
    g = M._ws_game(svc, "crash")
    assert g["push_url"] == "pu" and g["ssh_host_key"] == "k" and "repo_key_secret" not in g


def test_seed_draft_writes_the_git_hosting_choice(tmp_path):
    raw = tomllib.loads(NG.project_draft(
        project_id="crash", name="C", workspace="C:/x", branch="main", url="ssh://f/g.git",
        push_url="", studio_sync="manual", client="opencode", assets=True, env_prefix="CR",
        ids={}, rojo_port=34872, push_bridge_port=34873, git_hosting="both",
        git_provider="forgejo", ssh_host_key="ssh-ed25519 K", web_url="https://f/g"))
    ws = raw["workspace"]
    assert ws["git_hosting"] == "both" and ws["git_provider"] == "forgejo"
    assert ws["git_primary"] == "lan" and ws["ssh_host_key"] == ["ssh-ed25519 K"]
    assert ws["web_url"] == "https://f/g"
    plain = tomllib.loads(NG.project_draft(
        project_id="crash", name="C", workspace="C:/x", branch="main", url="u", push_url="",
        studio_sync="manual", client="opencode", assets=True, env_prefix="CR", ids={},
        rojo_port=34872, push_bridge_port=34873))
    assert "git_hosting" not in plain["workspace"] and "git_provider" not in plain["workspace"]


# -- review fixes (v0.181.305) ---------------------------------------------------------------

def test_pin_lines_from_the_list_setting_and_run_together_keys():
    from foundry_client import workstation as W
    hosts = ["h.lan"]
    assert W.pin_entries(["h.lan ssh-rsa AAA", "h.lan ssh-ed25519 BBB"], hosts) == [
        "h.lan ssh-rsa AAA", "h.lan ssh-ed25519 BBB"]
    # several keys pasted on one line are split at each key type
    assert W.pin_entries("h.lan ssh-rsa AAA h.lan ssh-ed25519 BBB", hosts) == [
        "h.lan ssh-rsa AAA", "h.lan ssh-ed25519 BBB"]
    assert W.pin_entries("ecdsa-sha2-nistp256 CCC\n# x\n@revoked * ssh-rsa D", hosts) == [
        "h.lan ecdsa-sha2-nistp256 CCC"]
    assert W.pin_entries("ssh-ed25519 K", []) == []


def test_a_pin_on_an_https_clone_still_pins_the_ssh_push(tmp_path):
    from foundry_client import workstation as W
    a = W.repo_access({"project": "h", "game": {"clone_url": "https://f.lan/me/g.git",
                                                "push_url": "ssh://git@f.lan:2222/me/g.git",
                                                "ssh_host_key": ["ssh-ed25519 K"]}},
                      str(tmp_path))
    assert a["known_hosts"] and "StrictHostKeyChecking=yes" in a["core_ssh"]
    assert (tmp_path / ".ssh" / "foundry-h-known_hosts").read_text(encoding="utf-8") == \
        "[f.lan]:2222 ssh-ed25519 K\n"


def test_a_home_folder_with_a_space_uses_the_tilde_path():
    from foundry_client import workstation as W
    known = "C:/Users/John Smith/.ssh/foundry-x-known_hosts"
    c = W.git_commands({"kind": "ssh", "path": "C:/Users/John Smith/.ssh/foundry-x-repo"},
                       known, "")
    assert 'UserKnownHostsFile="~/.ssh/foundry-x-known_hosts"' in c["clone_ssh"]
    assert "John Smith/.ssh/foundry-x-known" not in c["clone_ssh"]
    assert c["known_hosts"] == known


def test_the_linux_installer_uses_the_summary_commands_only_with_a_pin():
    from pathlib import Path
    sh = Path("install/workstation.sh").read_text(encoding="utf-8")
    i = sh.index('KNOWN=$(sj \'d["repo"].get("known_hosts", "")\')')
    block = sh[i:i + 900]
    assert 'if [ -n "$KNOWN" ]; then' in block
    # the old commands stay for a checkout with no pin
    assert 'GIT_SSH_COMMAND="ssh -i $REPO_PATH -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"' in sh
    assert 'core.sshCommand "ssh -i $REPO_PATH -o IdentitiesOnly=yes"' in sh


def test_size_refusals_leave_out_quota_and_per_file_limits():
    from foundry_coordinator import pushjob as PJ
    assert PJ.size_refusal("413 client_max_body_size exceeded")
    assert PJ.size_refusal("error: RPC failed; HTTP 413 Request Entity Too Large")
    assert not PJ.size_refusal("remote: repository size limit exceeded")
    assert not PJ.size_refusal("remote: file x.rbxl is larger than the maximum")


def test_the_git_hosting_enums_are_checked_by_the_server():
    from foundry_automation import schema
    f = {x.key: x for x in schema.FIELDS}
    for k in ("workspace.git_hosting", "workspace.git_primary", "workspace.git_provider"):
        assert f[k].type == "enum"
        assert schema.check_value(f[k], "gitlab")
    assert schema.check_value(f["workspace.git_hosting"], "both") is None
    assert f["workspace.ssh_host_key"].type == "list"
    assert schema.check_value(f["workspace.ssh_host_key"], ["h ssh-ed25519 K"]) is None


def test_new_game_refuses_reserved_ids_and_bad_names(tmp_path):
    from foundry_coordinator import newgame as NG
    for pid in ("animaluprising", "roblox"):
        with pytest.raises(NG.SeedError, match="taken"):
            NG.seed(SimpleNamespace(project_id=pid, name="", env_prefix="", rojo_port=34872,
                                    push_bridge_port=34873), say=lambda m: None)
    with pytest.raises(NG.SeedError, match="quotes"):
        NG.seed(SimpleNamespace(project_id="crash", name='My "Best" Game', env_prefix="",
                                rojo_port=34872, push_bridge_port=34873), say=lambda m: None)


def test_a_failed_push_keeps_the_commit_and_the_draft(tmp_path, bare, monkeypatch):
    _env(monkeypatch, tmp_path)
    said = []
    out = NG.seed(_args(tmp_path, bare.as_uri(), push=True, yes=True,
                        push_url=(tmp_path / "missing.git").as_uri()),
                  say=said.append)
    assert not out["pushed"] and Path(out["draft"]).exists()
    assert any("the push failed" in s for s in said)
