"""v0.181.371 (gap audit of .366, section B items 4 to 8): a card for every Roblox project, the
user's own workstation and the first sprint queue on the New Roblox game page, a mirror on
either side ("both"), the LAN copy synced right after a push, and a repo too big for GitHub's
first push. The git server is test_git_repos_v333's fake Forgejo."""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from foundry_router import git_repos as GR
from foundry_router.control_center import CONTRACT
from foundry_router.objkey import key_of
from tests.test_git_repos_v333 import GH_TOKEN, KEY, _draft_ws, _token, game
from tests.test_git_repos_v333 import _key as gkey
from tests.test_git_repos_v333 import _user as guser
from tests.test_git_repos_v333 import env as gitenv  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"
H = {"Authorization": "Bearer " + KEY}
KIT = ROOT / "kits" / "roblox" / "template"


def beat(env, source="coordinator:ws", **body):
    r = env["c"].post("/v1/foundry/telemetry/heartbeat", headers=H, json={
        "source": {"id": source, "kind": "coordinator", "version": "0.181.371",
                   "capabilities": {"actions": []}},
        "contract": CONTRACT, "coordinator_version": "0.181.371", "features": [],
        "sent_ts": time.time(), **body})
    assert r.status_code == 200, r.text


# ----------------------------------------------------------------------------- a card for each

def test_every_roblox_project_has_a_card(gitenv):                         # noqa: F811
    svc = gitenv["svc"]
    st = svc.automation
    for pid, settings in (("oldgame", {"roblox": {"test_place_id": 5}, "client": {"kind": "kilo"}}),
                          ("notroblox", {"client": {"kind": "kilo"}})):
        cur = st.draft(pid, "t")
        st.save_draft(pid, {**cur["doc"], "settings": settings}, cur["etag"], "t")
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame"), headers=hu).status_code == 200
    beat(gitenv, projects=["oldgame", "sonsgame", "cligame"],
         games={"oldgame": {"place_notes": [], "kit": ""}, "sonsgame": {"kit": "1.4.0"},
                "cligame": {"place_notes": []}})
    svc.machines.claim("oldgame", "ws-key", "victor-pc", "192.168.0.7")
    a, _ = gkey(gitenv)
    rows = {r["project"]: r for r in a.get("/control/api/newgame").json()["games"]}
    assert set(rows) == {"oldgame", "sonsgame", "cligame"}               # never notroblox
    old = rows["oldgame"]
    assert old["made_here"] is False and old["client"] == "kilo" and old["created_ts"] is None
    assert old["card"]["kit"] == "" and old["card"]["active_workstation"]["name"] == "victor-pc"
    assert rows["sonsgame"]["card"]["kit"] == "1.4.0" and rows["sonsgame"]["made_here"] is True
    assert "kit" not in rows["cligame"]["card"]                          # nobody has said
    # a user sees their own games only
    assert [r["project"] for r in cu.get("/control/api/newgame").json()["games"]] == ["sonsgame"]


# ----------------------------------------------------------------------------- after it is made

def test_a_user_is_told_to_add_their_own_workstation(gitenv):             # noqa: F811
    cu, hu = guser(gitenv)
    r = cu.post("/control/api/newgame", json=game("sonsgame", git_server=""), headers=hu)
    assert r.status_code == 200, r.text
    nxt = " ".join(r.json()["next"])
    assert "add your own workstation" in nxt and "an admin adds the workstation" not in nxt
    assert "admin's coordinator" in nxt
    # the call the page's form makes, with the page's own session
    assert "sonsgame" in cu.get("/auth/me/machines").json()["projects"]
    m = cu.post("/auth/me/machines", headers=hu,
                json={"name": "pc", "project": "sonsgame", "os": "windows"})
    assert m.status_code == 200, m.text
    assert m.json()["code"] and "workstation.ps1" in m.json()["install"]["windows"]
    a, ah = gkey(gitenv)
    r = a.post("/control/api/newgame", json=game("forson", owner="son", git_server=""),
               headers=ah).json()
    assert "son adds their own workstation" in " ".join(r["next"])
    r = a.post("/control/api/newgame", json=game("mine", owner="victor", git_server=""),
               headers=ah).json()
    nxt = " ".join(r["next"])
    assert "an admin adds the workstation" in nxt and "admin's coordinator" not in nxt


def _plan_new():
    spec = importlib.util.spec_from_file_location("kit_plan_new", KIT / "tools/guard/plan_new.py")
    mod = importlib.util.module_from_spec(spec)
    old = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = old
    return mod


def test_the_queue_prompt_has_the_games_values_and_the_kits_format(gitenv):   # noqa: F811
    cu, hu = guser(gitenv)
    r = cu.post("/control/api/newgame", headers=hu, json=game(
        "sonsgame", git_server="", name="Son: 1st #2", assets=False, studio_only=True)).json()
    p = r["queue_prompt"]
    assert "Son: 1st #2 (project sonsgame)" in p and "3D assets: off" in p and "mcp_push" in p
    assert "lives only in Studio" in p and "Automation -> Repo changes" in p
    # its example sprint is one the kit's own planner reads
    PN = _plan_new()
    block = p[p.index("### CORE-1"):p.index("Deliverables are single files")]
    f = PN.fields(block)
    assert {"tier", "depends on", "regression", "read first", "deliverables", "spec",
            "acceptance"} <= set(f)
    assert PN.deliverable_paths(f["deliverables"]) == [
        "src/server/Services/RoundService.lua", "tests/checks/RoundService_check.lua"]
    row = next(x for x in p.splitlines() if x.startswith("| CORE-1"))
    head = next(x for x in (KIT / "docs/MASTER_ORDER.md").read_text(encoding="utf-8").splitlines()
                if x.startswith("| ID |"))
    assert row.count("|") == head.count("|") and "NOT STARTED" in row
    words = set(re.findall(r"tools/guard/\w+\.py|docs/\w+\.md", p))
    assert all((KIT / w).is_file() for w in words), words


# ----------------------------------------------------------------------------- both

GH = "https://github.com/son/sonsgame.git"


def test_both_with_github_first_makes_a_lan_copy(gitenv):                 # noqa: F811
    fake = gitenv["fake"]
    fake.users.discard("son")
    _missing_users(fake)
    cu, hu = guser(gitenv)
    r = cu.post("/control/api/newgame", headers=hu, json=game(
        "sonsgame", git_server="", repo=GH, mirror={"kind": "pull", "server": "git-lan"}))
    assert r.status_code == 200, r.text
    assert r.json()["mirror"] == {"kind": "pull", "server": "git-lan", "remote_url": GH,
                                  "token_secret": "GITHUB_MIRROR_TOKEN"}
    assert fake.repos == {}                                # nothing is set up before the token
    path = "/control/api/newgame/sonsgame/mirror"
    body = {"kind": "pull", "server": "git-lan", "token_secret": "GITHUB_MIRROR_TOKEN"}
    r = cu.post(path, json=body, headers=hu)
    assert r.status_code == 400 and r.json()["code"] == "no_secret"
    assert "son" not in fake.users                         # and no Forgejo user is left behind
    _token(gitenv, "sonsgame")
    # an address in the body is not used: the other end is the game's own repo
    r = cu.post(path, json={**body, "remote_url": "https://github.com/evil/x.git"}, headers=hu)
    assert r.status_code == 200, r.text
    got = fake.repos[("son", "sonsgame")]["migrate"]
    assert got["clone_addr"] == GH and got["mirror"] is True and "son" in fake.users
    assert GH_TOKEN not in r.text and r.json()["mirror"]["settings_written"] is True
    ws = _draft_ws(gitenv, "sonsgame")
    assert ws["git_hosting"] == "both" and ws["git_primary"] == "github"
    assert ws["clone_url"] == GH
    assert cu.post(path, json=body, headers=hu).status_code == 409


def _missing_users(fake):
    """Teach the fake to make and drop a Forgejo user (D47)."""
    inner = type(fake).__call__

    class WithUsers(type(fake)):
        def __call__(self, url, fp, method, path, token="", body=None, timeout=15.0):
            if path == "/api/v1/admin/users" and method == "POST":
                self.users.add(body["username"])
                return 201, {}
            if path.startswith("/api/v1/admin/users/") and not path.endswith("/repos"):
                name = path.split("/")[5]
                if method == "DELETE":
                    self.users.discard(name)
                    return 204, None
                if method == "PATCH":
                    return 200, {}
            return inner(self, url, fp, method, path, token, body, timeout)
    fake.__class__ = WithUsers


def test_a_failed_lan_copy_takes_its_new_user_away_again(gitenv):         # noqa: F811
    fake = gitenv["fake"]
    fake.users.discard("son")
    _missing_users(fake)
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    fake.fail[("POST", "/repos/migrate")] = 422
    r = cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                json={"kind": "pull", "server": "git-lan"})
    assert r.status_code == 502 and "son" not in fake.users
    assert not GR.mirrors(gitenv["svc"], "sonsgame")


def test_a_locked_store_never_keeps_the_owners_lock(gitenv, monkeypatch):   # noqa: F811
    fake, svc = gitenv["fake"], gitenv["svc"]
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    p, body = "/control/api/newgame/sonsgame/mirror", {"kind": "pull", "server": "git-lan"}
    real = GR._admin_token

    def locked(svc, name):
        raise GR.GitServerError("the secret store is locked", "secrets_locked", 503)
    monkeypatch.setattr(GR, "_admin_token", locked)
    assert cu.post(p, json=body, headers=hu).status_code == 503
    monkeypatch.setattr(GR, "_admin_token", real)
    assert not GR._owner_lock("git-lan", "son").locked()
    assert cu.post(p, json=body, headers=hu).status_code == 200
    assert svc is gitenv["svc"] and ("son", "sonsgame") in fake.repos


def test_the_owners_lock_is_free_while_the_copy_runs(gitenv, monkeypatch):    # noqa: F811
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    real, seen = GR._create_mirror, []

    def copy(*a, **k):
        seen.append(GR._owner_lock("git-lan", "son").locked())
        return real(*a, **k)
    monkeypatch.setattr(GR, "_create_mirror", copy)
    assert cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                   json={"kind": "pull", "server": "git-lan"}).status_code == 200
    assert seen == [False]


def test_a_copy_that_ends_after_the_game_changed_is_not_taken(gitenv, monkeypatch):   # noqa: F811
    svc = gitenv["svc"]
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    real = GR._create_mirror

    def copy(*a, **k):
        r = real(*a, **k)
        svc.db.execute("UPDATE new_games SET created_ts=created_ts+50 WHERE project='sonsgame'")
        return r
    monkeypatch.setattr(GR, "_create_mirror", copy)
    r = cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                json={"kind": "pull", "server": "git-lan"})
    assert r.status_code == 409 and r.json()["code"] == "changed", r.text
    assert not GR.mirrors(svc, "sonsgame")


def test_a_users_copy_has_the_games_name_and_a_limited_key_stays_in_its_games(gitenv):   # noqa: F811
    from foundry_router import new_game as NGM
    fake = gitenv["fake"]
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    r = cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                json={"kind": "pull", "server": "git-lan", "repo": "another"})
    assert r.status_code == 200 and ("son", "sonsgame") in fake.repos
    assert ("son", "another") not in fake.repos
    svc = gitenv["svc"]
    me = {"role": "user", "user": "son", "actor": "user:son"}
    ok = {**me, "projects": ["sonsgame"]}
    real = NGM.creator
    NGM.creator = lambda request, s: "son"
    try:
        NGM._own_game(svc, None, ok, "user", "sonsgame", "x")
        with pytest.raises(NGM.GameError, match="only the game's owner"):
            NGM._own_game(svc, None, {**me, "projects": ["other"]}, "user", "sonsgame", "x")
    finally:
        NGM.creator = real


def test_who_may_ask_for_a_lan_copy_and_of_what(gitenv):                  # noqa: F811
    cu, hu = guser(gitenv)
    a, ah = gkey(gitenv)
    assert a.post("/control/api/newgame", json=game("vgame", owner="victor", git_server="",
                                                    repo="https://github.com/v/vgame.git"),
                  headers=ah).status_code == 200
    body = {"kind": "pull", "server": "git-lan"}
    assert cu.post("/control/api/newgame/vgame/mirror", json=body, headers=hu).status_code == 403
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    p = "/control/api/newgame/sonsgame/mirror"
    assert cu.post(p, json={**body, "git_owner": "victor"}, headers=hu).status_code == 403
    assert cu.post(p, json={**body, "server": "nope"}, headers=hu).status_code == 404
    assert cu.post(p, json={**body, "kind": "sideways"}, headers=hu).status_code == 400
    assert cu.post("/control/api/newgame", json=game("langame"), headers=hu).status_code == 200
    r = cu.post("/control/api/newgame/langame/mirror", json=body, headers=hu)
    assert r.status_code == 400 and "no https GitHub repo" in r.text     # it is on the LAN


@pytest.mark.parametrize("kw", [
    {"git_server": "", "repo": GH, "mirror": {"kind": "push", "remote_url": GH}},
    {"mirror": {"kind": "pull", "server": "git-lan"}},
    {"git_server": "", "mirror": {"kind": "pull", "server": "git-lan"}},
    {"mirror": {"kind": "push", "remote_url": "https://u:p@github.com/a/b.git"}},
    {"mirror": {"kind": "push", "remote_url": "ssh://git@github.com/a/b.git"}},
    {"git_server": "", "repo": GH, "mirror": {"kind": "pull", "server": "../x"}},
    {"mirror": "yes"}])
def test_a_mirror_that_does_not_fit_the_repo_is_refused(gitenv, kw):      # noqa: F811
    cu, hu = guser(gitenv)
    r = cu.post("/control/api/newgame", json=game("sonsgame", **kw), headers=hu)
    assert r.status_code == 400 and r.json()["code"] == "bad_mirror", r.text
    assert gitenv["fake"].repos == {}


# ----------------------------------------------------------------------------- too big

def test_a_first_push_mirror_over_2_gb_asks_first(gitenv):                # noqa: F811
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame"), headers=hu).status_code == 200
    _token(gitenv, "sonsgame")
    _sizes(gitenv["fake"], 3 * 1024 * 1024)
    body = {"remote_url": GH, "token_secret": "GITHUB_MIRROR_TOKEN"}
    r = cu.post("/control/api/newgame/sonsgame/mirror", json=body, headers=hu)
    assert r.status_code == 409 and r.json()["code"] == "big_repo" and "3.0 GB" in r.text
    assert gitenv["fake"].repos[("son", "sonsgame")]["push_mirrors"] == []
    # the admin's own page gets the same answer
    a = gitenv["c"].post("/admin/api/git-servers/git-lan/mirrors", headers=H, json={
        **body, "project": "sonsgame", "kind": "push", "owner": "son", "repo": "sonsgame"})
    assert a.status_code == 409 and a.json()["error"]["code"] == "big_repo"
    r = cu.post("/control/api/newgame/sonsgame/mirror", json={**body, "big_ok": True}, headers=hu)
    assert r.status_code == 200, r.text


def _sizes(fake, kib):
    inner = type(fake).__call__

    class Sized(type(fake)):
        def __call__(self, url, fp, method, path, token="", body=None, timeout=15.0):
            s, r = inner(self, url, fp, method, path, token, body, timeout)
            if method == "GET" and s == 200 and isinstance(r, dict) and "mirror" in r:
                r = {**r, "size": kib}
            return s, r
    fake.__class__ = Sized


@pytest.mark.parametrize("size,big", [(None, False), (True, False), ("9999999", False),
                                      (GR.BIG_PUSH_KIB - 1, False), (GR.BIG_PUSH_KIB, True)])
def test_only_a_known_size_over_the_limit_counts(size, big):
    assert bool(GR.big_push({"size": size})) is big


# ----------------------------------------------------------------------------- after a push

def test_a_push_syncs_the_lan_copy_once(gitenv, monkeypatch):             # noqa: F811
    cu, hu = guser(gitenv)
    for pid, repo in (("sonsgame", GH), ("other", "https://github.com/son/other.git")):
        assert cu.post("/control/api/newgame", json=game(pid, git_server="", repo=repo),
                       headers=hu).status_code == 200
    assert cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                   json={"kind": "pull", "server": "git-lan"}).status_code == 200
    asked = []
    monkeypatch.setattr(GR, "sync_mirror", lambda svc, m: asked.append(m["project"]) or "")
    push = {"sonsgame": {"ts": 100.5, "branch": "main"}, "other": {"ts": 1.0, "branch": "main"}}
    for _ in range(3):
        beat(gitenv, projects=["sonsgame", "other"], pushes=push)
    _wait(lambda: asked)
    assert asked == ["sonsgame"]                    # once, and only the game with a LAN copy
    beat(gitenv, projects=["sonsgame"], pushes={"sonsgame": {"ts": 200.0, "branch": "main"}})
    time.sleep(0.05)
    assert len(asked) == 1                          # too soon after the last one: a later heartbeat
    monkeypatch.setattr(GR, "PUSH_EVERY_S", 0.0)
    beat(gitenv, projects=["sonsgame"], pushes={"sonsgame": {"ts": 200.0, "branch": "main"}})
    _wait(lambda: len(asked) == 2)
    assert asked == ["sonsgame", "sonsgame"]
    for bad in ({"sonsgame": 5}, {"sonsgame": {"ts": "x"}}, {"sonsgame": {"ts": True}}, []):
        beat(gitenv, projects=["sonsgame"], pushes=bad)
    assert GR.note_pushes(gitenv["svc"], {"sonsgame": {"ts": 300.0}}, ["other"]) == 0


def _wait(cond, s=5.0):
    end = time.time() + s
    while not cond() and time.time() < end:
        time.sleep(0.01)
    time.sleep(0.05)


def test_a_sync_the_server_refuses_is_tried_again_then_left_to_the_interval(gitenv, monkeypatch):   # noqa: F811,E501
    svc = gitenv["svc"]
    cu, hu = guser(gitenv)
    assert cu.post("/control/api/newgame", json=game("sonsgame", git_server="", repo=GH),
                   headers=hu).status_code == 200
    assert cu.post("/control/api/newgame/sonsgame/mirror", headers=hu,
                   json={"kind": "pull", "server": "git-lan"}).status_code == 200
    n, waits = [], []
    monkeypatch.setattr(GR, "sync_mirror", lambda s, m: n.append(1) or "busy")
    monkeypatch.setitem(GR._PUSH_SEEN, (key_of(svc), "sonsgame"), 7.0)
    GR.after_push(svc, "sonsgame", 7.0, sleep=waits.append)
    assert len(n) == 3 and waits == [60, 300]
    assert any("at its own interval" in r["message"] for r in svc.db.query(
        "SELECT message FROM event_log WHERE source='git_mirror'"))
    # a newer push takes over: the older one stops asking
    n.clear()
    GR._PUSH_SEEN[(key_of(svc), "sonsgame")] = 8.0
    GR.after_push(svc, "sonsgame", 7.0, sleep=waits.append)
    assert n == []


# ----------------------------------------------------------------------------- the page

def test_the_page_draws_the_new_parts(tmp_path):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    s = (STATIC / "newgame.html").read_text(encoding="utf-8")
    js = s[s.index('"use strict";'):s.index("</script>", s.index('"use strict";'))]
    js, n = re.subn(r"\nload\(\)[^\n]*\n", "\n", js)
    assert n == 1
    f = tmp_path / "t.js"
    f.write_text("""
const document = {addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; }};
""" + js + """
INFO = {git_servers: [{name: "git-lan"}], may_make: true, admin: true};
const row = x => ({project: "p", owner: "son", repo: "https://github.com/a/b.git", mirrors: [], card: {}, deployed: false, made_here: true, ...x});
const lan = {git: {server: "git-lan", owner: "son", repo: "p"}};
console.log(JSON.stringify({
  au: gamesHtml([row({made_here: false, created_ts: null, deployed: true, repo: "", card: {kit: ""}})]),
  unknown: cardHtml(row({made_here: false})), kit: cardHtml(row({deployed: true, card: {kit: "<1>", active_workstation: {name: "<pc>"}}})),
  gh: repoCell(row({})), ghdone: repoCell(row({mirrors: [{id: 1, kind: "pull", remote_url: "u"}]})), lan: repoCell(row(lan)),
  push: mirrorHtml("p", {kind: "push", server: "s", remote_url: '"><b>', token_secret: "T"}),
  pull: mirrorHtml("p", {kind: "pull", server: "s", remote_url: "u", token_secret: "T"}), none: mirrorHtml("p", null)}));
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout.strip().splitlines()[-1])
    assert "not on the kit yet" in o["au"] and "kitb" not in o["au"]     # AU: no upgrade button
    assert 'class="rm"' not in o["au"] and "not on this page" in o["au"]
    assert "Kit: not known" in o["unknown"]
    assert "&lt;1&gt;" in o["kit"] and "kitb" in o["kit"] and "run by &lt;pc&gt; now" in o["kit"]
    assert "lancopy" in o["gh"] and "lancopy" not in o["ghdone"] and "Stop" in o["ghdone"]
    assert "lancopy" not in o["lan"] and "GitHub mirror" in o["lan"]
    assert "&quot;&gt;&lt;b&gt;" in o["push"] and "dm-go" in o["pull"] and o["none"] == ""
