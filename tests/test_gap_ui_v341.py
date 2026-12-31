"""v0.181.341: the gap audit's UI items (release 7, item 32 without the Kit card): the game card
and owner filter on the New game page, the admin's owner chip and filter on the Control
Center, commit and branch links to workspace.web_url, the "decided by the router" hint on the
claude_* caps, the New game page's personas and secret names, and the Inbox's "no agents
assigned" item.
"""
import json
from pathlib import Path

from foundry_router import agent_leases as AL
from tests.test_new_game_v321 import _key, _user, g
from tests.as_owner import as_owner
from tests.test_new_game_v321 import env as ngenv  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"


def _leases(svc, **kw):
    with as_owner():
        svc.config_store.save(lambda raw: raw.setdefault("agent_leases", {}).update(kw))


def _persona(svc, name, enabled=1):
    svc.personas.upsert(name, enabled=enabled)


# ----------------------------------------------------------------------------- claude_* hint

def test_the_schema_says_when_the_router_decides(ngenv):                  # noqa: F811
    c, _ = _key(ngenv)
    assert c.get("/control/api/automation/schema").json()["agent_leases_enforce"] is False
    _leases(ngenv["svc"], enforce=True)
    assert c.get("/control/api/automation/schema").json()["agent_leases_enforce"] is True
    html = (STATIC / "automation.html").read_text(encoding="utf-8")
    assert "function routerDecides(f)" in html and "decided by the router" in html
    assert "/^resources\\.claude_/" in html


# ----------------------------------------------------------------------------- game card

def test_the_game_card_shows_ids_machines_and_agents(ngenv):              # noqa: F811
    svc = ngenv["svc"]
    c, h = _user(ngenv)
    r = c.post("/control/api/newgame", json=g("cardgame"), headers=h)
    assert r.status_code == 200, r.text
    _leases(svc, groups=[{"name": "local"}],
            assignments=[{"user": "son", "group": "local", "count": 2}])
    row = [x for x in c.get("/control/api/newgame").json()["games"]
           if x["project"] == "cardgame"][0]
    card = row["card"]
    n = sum(map(ord, "cardgame")) * 1000
    assert card["settings"]["roblox.test_place_id"] == n + 1
    assert card["settings"]["roblox.never_publish_place_ids"] == [n + 3]
    assert card["settings"]["roblox.studio_sync"] == "mcp_push"
    assert card["agents"] == [{"group": "local", "count": 2, "low_count": None, "row": "user",
                               "share": False}]
    assert card["leases"] == 0 and card["enforce"] is False
    assert card["gets_agents"] is True                     # the owner's row gives it agents
    assert card.get("machines", []) == []
    html = (STATIC / "newgame.html").read_text(encoding="utf-8")
    assert "function cardHtml(r)" in html and "function ownerFilterHtml(rows)" in html


def test_a_card_piece_that_cannot_be_read_is_left_out(ngenv, monkeypatch):  # noqa: F811
    from foundry_router import new_game as RNG
    svc = ngenv["svc"]

    def boom(*a, **k):
        raise RuntimeError("no machines")
    monkeypatch.setattr(svc.machines, "list", boom)
    cards = RNG._cards(svc, ["nothere"])
    assert "machines" not in cards["nothere"] and cards["nothere"]["agents"] == []


# ----------------------------------------------------------------------------- personas

def test_the_new_game_page_offers_the_personas_a_user_may_use(ngenv):     # noqa: F811
    svc = ngenv["svc"]
    for n in ("Kit-Impl", "Kit-Review", "Other-P"):
        _persona(svc, n)
    _persona(svc, "Off-P", enabled=0)
    c, h = _user(ngenv)
    info = c.get("/control/api/newgame").json()
    assert {"Kit-Impl", "Kit-Review", "Other-P"} <= set(info["personas"])
    assert "Off-P" not in info["personas"]
    assert info["roles"]["implementer"] == "Foundry-Kilo-Local"      # the kit's default
    svc.db.execute("UPDATE users SET personas=? WHERE name=?",
                   (json.dumps(["Kit-Impl", "Kit-Review"]), "son"))
    info = c.get("/control/api/newgame").json()
    assert sorted(info["personas"]) == ["Kit-Impl", "Kit-Review"]
    # a persona he may not use is refused; one he may is written into the draft
    r = c.post("/control/api/newgame", json=g("rolegame", roles={"implementer": "Other-P"}),
               headers=h)
    assert r.status_code == 403 and "Other-P" in r.text
    r = c.post("/control/api/newgame", json=g("rolegame", roles={"implementer": "Kit-Impl",
                                                                  "reviewer": ""}), headers=h)
    assert r.status_code == 200, r.text
    roles = svc.automation.draft("rolegame")["doc"]["settings"]["roles"]
    assert roles["implementer"] == "Kit-Impl"
    assert roles["reviewer"] == "Foundry-Kilo-Review"                  # left at the default
    bad = c.post("/control/api/newgame", json=g("rolegame2", roles={"boss": "Kit-Impl"}),
                 headers=h)
    assert bad.status_code == 400 and "roles" in bad.text
    # the admin may use every enabled persona
    a, ah = _key(ngenv)
    assert "Other-P" in a.get("/control/api/newgame").json()["personas"]


def test_the_next_steps_name_the_games_secrets(ngenv):                    # noqa: F811
    c, h = _user(ngenv)
    r = c.post("/control/api/newgame", json=g("secretgame"), headers=h)
    assert r.status_code == 200, r.text
    nxt = " ".join(r.json()["next"])
    assert "ROBLOX_OPEN_CLOUD_KEY" in nxt and "group secretgame" in nxt
    assert "My account -> My secrets" in nxt and "workspace.repo_key_secret" in nxt


# ----------------------------------------------------------------------------- no agents

def test_no_agents_lists_the_games_that_wait(ngenv, monkeypatch):         # noqa: F811
    svc = ngenv["svc"]
    monkeypatch.setattr(AL, "_projects", lambda svc: ["g1", "g2"])
    assert AL.no_agents(svc, []) == []                               # enforce off: nothing
    _leases(svc, enforce=True, groups=[{"name": "local"}],
            assignments=[{"project": "g2", "group": "local", "count": 1}])
    assert [x["project"] for x in AL.no_agents(svc, [])] == ["g1"]
    assert AL.no_agents(svc, ["g2"]) == []                           # only the session's
    c, _ = _key(ngenv)
    got = c.get("/control/api/inbox").json()["no_agents"]
    assert [x["project"] for x in got] == ["g1"] and "no agents assigned" in got[0]["text"]
    html = (STATIC / "control.html").read_text(encoding="utf-8")
    assert 'kind: "noagents"' in html and "noAgents:" in html


# ----------------------------------------------------------------------------- owners, links

def test_the_admin_session_carries_owners_and_a_user_session_none(ngenv):  # noqa: F811
    a, _ = _key(ngenv)
    s = a.get("/control/api/session").json()
    assert s["owners"]["first_admin"] == "victor"
    c, h = _user(ngenv)
    assert c.post("/control/api/newgame", json=g("ownedgame"), headers=h).status_code == 200
    assert "owners" not in c.get("/control/api/session").json()
    assert a.get("/control/api/session").json()["owners"]["projects"].get("ownedgame") == "son"
    html = (STATIC / "control.html").read_text(encoding="utf-8")
    assert "function ownerChip(pid)" in html and '<select data-agowner>' in html


def test_repo_links_take_only_http_pages(ngenv, monkeypatch):              # noqa: F811
    from foundry_router.control_api import repo_links
    svc = ngenv["svc"]
    st = svc.automation
    docs = {"a": "https://git.lan/u/a/", "b": "javascript:alert(1)", "c": 'https://x/"y'}
    monkeypatch.setattr(st, "projects", lambda: [{"project": p} for p in docs])
    monkeypatch.setattr(st, "_latest", lambda p: {"doc": {"settings": {"workspace": {
        "web_url": docs[p], "git_provider": "forgejo"}}}})
    assert repo_links(svc, []) == {"a": {"url": "https://git.lan/u/a", "provider": "forgejo"}}
    assert repo_links(svc, ["b"]) == {}
    html = (STATIC / "control.html").read_text(encoding="utf-8")
    assert "function shaCode(pid, sha, n)" in html and "function branchCode(pid, b)" in html
    assert "/src/branch/" in html and "/tree/" in html
    assert "function shaLink(pid, sha)" in (STATIC / "automation.html").read_text(encoding="utf-8")


def test_links_are_asked_for_with_the_sessions_own_projects(ngenv, monkeypatch):  # noqa: F811
    """A user's session list is never empty (empty would mean every project)."""
    import foundry_router.control_api as CA
    c, _ = _user(ngenv)
    seen = []
    monkeypatch.setattr(CA, "repo_links", lambda svc, projects: seen.append(list(projects)) or {})
    assert c.get("/control/api/session").json()["web"] == {}
    assert seen and seen[0]


def test_the_admins_schema_says_when_the_router_decides(ngenv):        # noqa: F811
    c = ngenv["c"]
    from tests.test_new_game_v321 import H
    assert c.get("/admin/api/automation/schema", headers=H).json()["agent_leases_enforce"] is False
    _leases(ngenv["svc"], enforce=True)
    assert c.get("/admin/api/automation/schema", headers=H).json()["agent_leases_enforce"] is True


def test_an_admin_picks_from_the_owners_personas(ngenv):                # noqa: F811
    svc = ngenv["svc"]
    for n in ("Kit-Impl", "Other-P"):
        _persona(svc, n)
    svc.db.execute("UPDATE users SET personas=? WHERE name=?", (json.dumps(["Kit-Impl"]), "son"))
    a, ah = _key(ngenv)
    r = a.post("/control/api/newgame", json=g("forson", owner="son",
                                              roles={"implementer": "Other-P"}), headers=ah)
    assert r.status_code == 403 and "Other-P" in r.text
    r = a.post("/control/api/newgame", json=g("forme", roles={"implementer": "Other-P"}),
               headers=ah)
    assert r.status_code == 200, r.text                          # the admin's own game


def test_the_card_says_when_enforcement_leaves_a_game_without_agents(ngenv, monkeypatch):  # noqa: F811
    svc = ngenv["svc"]
    c, h = _user(ngenv)
    assert c.post("/control/api/newgame", json=g("nogents"), headers=h).status_code == 200
    _leases(svc, enforce=True, groups=[{"name": "local"}], assignments=[])
    card = [x for x in c.get("/control/api/newgame").json()["games"]
            if x["project"] == "nogents"][0]["card"]
    assert card["enforce"] is True and card["gets_agents"] is False and card["agents"] == []
    monkeypatch.setattr(AL, "_projects", lambda svc: ["nogents"])
    assert [x["project"] for x in AL.no_agents(svc, ["nogents"])] == ["nogents"]   # the same


def test_the_admin_gets_each_limited_users_personas(ngenv):              # noqa: F811
    svc = ngenv["svc"]
    for n in ("Kit-Impl", "Other-P", "has space"):
        _persona(svc, n)
    _user(ngenv)
    a, _ = _key(ngenv)
    info = a.get("/control/api/newgame").json()
    assert "has space" not in info["personas"]          # a name no role can hold is not offered
    assert info["user_personas"] == {}                  # nobody limits yet
    svc.db.execute("UPDATE users SET personas=? WHERE name=?", (json.dumps(["Kit-Impl"]), "son"))
    assert a.get("/control/api/newgame").json()["user_personas"] == {"son": ["Kit-Impl"]}
    html = (STATIC / "newgame.html").read_text(encoding="utf-8")
    assert "function fillRoles(d, list)" in html and '$("#owner").onchange' in html


def test_the_link_helpers_link_only_real_shas_and_encode_branches(tmp_path):
    import shutil
    import subprocess
    import pytest
    if not shutil.which("node"):
        pytest.skip("node not installed")
    s = (STATIC / "control.html").read_text(encoding="utf-8")
    block = s[s.index("/*repo-links-start*/"):s.index("/*repo-links-end*/")]
    f = tmp_path / "t.js"
    f.write_text('''
const ESC_MAP = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ESC_MAP[c]);
const short = (s, n = 10) => s ? String(s).slice(0, n) : "";
const S = {me: {web: {fj: {url: "https://git.lan/u/fj", provider: "forgejo"},
                      gh: {url: "https://github.com/u/gh", provider: "forgejo"}}}};
''' + block + '''
console.log(JSON.stringify({
  sha: shaCode("fj", "a".repeat(40)), bad: shaCode("fj", "<b>zz</b>"), none: shaCode("x", "a".repeat(40)),
  fjb: branchCode("fj", "studio-edits/slot 1"), ghb: branchCode("gh", "import/2026-12-16"),
  nob: branchCode("x", "b")}));
''', encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout.strip().splitlines()[-1])
    assert 'href="https://git.lan/u/fj/commit/' + "a" * 40 + '"' in o["sha"]
    assert "<code>aaaaaaaaaaaa</code>" in o["sha"] and 'rel="noopener noreferrer"' in o["sha"]
    assert "<a " not in o["bad"] and "<b>" not in o["bad"]       # not a sha: no link, escaped
    assert o["none"] == "<code>aaaaaaaaaaaa</code>"               # no repo page: plain
    assert 'href="https://git.lan/u/fj/src/branch/studio-edits/slot%201"' in o["fjb"]
    assert 'href="https://github.com/u/gh/tree/import/2026-12-16"' in o["ghb"]
    assert o["nob"] == "<code>b</code>"
