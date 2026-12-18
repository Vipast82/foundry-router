"""v0.181.357 (phase 8 R1, contract C3): the callers that tell a machine what to run, and the
Client tab's release links, read the release source layer (release_source.py).

The golden tests below pin every install-command field and URL as the literal strings
v0.181.356 produced (only the release number is filled in), through the entry points: Access →
Machines (a workstation, a Linux slot and a Windows slot, plain http and https-only), Access →
Git servers, and the Client tab's /admin/api/client/install with a recording fetch. They were
run on the unchanged v0.181.356 code first and pass unchanged after the switch: with the default
config every string is the same bytes."""

from __future__ import annotations

import pytest

from foundry_automation import document as D
from foundry_router import __version__ as V
from foundry_router import client_guide as CG

PASS = "correct horse battery staple"
FP = "AB:" * 31 + "AB"
GH = f"https://raw.githubusercontent.com/Vipast82/foundry-router/v{V}"


def _svc(app):
    return app.state.services


def _deployed(app, project="animaluprising"):
    d = D.empty(project)
    d["settings"]["roles"] = {"implementer": "Foundry-Kilo-Local"}
    _svc(app).automation._append(project, d, "test", "", "test")


def _add_ws(client):
    r = client.post("/admin/api/machines", json={"kind": "workstation", "name": "ws-a",
                                                 "project": "animaluprising"})
    assert r.status_code == 200, r.text
    return r.json()


def _add_slot(client):
    r = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                 "slot": "slot-2", "ip": "192.168.0.52"})
    assert r.status_code == 200, r.text
    return r.json()


def _add_winslot(client):
    r = client.post("/admin/api/machines", json={"kind": "slot", "project": "animaluprising",
                                                 "slot": "slot-3", "ip": "192.168.0.53",
                                                 "os": "windows", "ssh_user": "slotadmin"})
    assert r.status_code == 200, r.text
    return r.json()


def _add_git(client):
    assert client.post("/admin/api/secrets/init", json={"passphrase": PASS}).status_code == 200
    r = client.post("/admin/api/git-servers", json={"name": "git-lan"})
    assert r.status_code == 200, r.text
    return r.json()


def _without_code(install: dict, code: str) -> dict:
    assert install["code"] == code
    return {k: v for k, v in install.items() if k != "code"}


# ----------------------------------------------------------------------------- golden (v0.181.356)

WS = {
    "router_url": "http://testserver:11435",
    "proxmox_host": f"curl -fsSLO {GH}/install/create-workstation-lxc.sh && "
                    "bash create-workstation-lxc.sh",
    "inside_lxc": "apt-get update -qq && apt-get install -y -qq curl && "
                  f"curl -fsSLO {GH}/install/workstation.sh && bash workstation.sh "
                  "--router http://testserver:11435",
    "windows": f"irm {GH}/install/workstation.ps1 -OutFile workstation.ps1; "
               "powershell -ExecutionPolicy Bypass -File workstation.ps1 "
               "-Router http://testserver:11435",
}
SLOT = {
    "router_url": "http://testserver:11435",
    "proxmox_host": f"curl -fsSLO {GH}/contrib/studio-slot/proxmox/create-slot-lxc.sh && "
                    "bash create-slot-lxc.sh",
    "inside_lxc": "apt-get update -qq && apt-get install -y -qq curl && "
                  f"curl -fsSLO {GH}/contrib/studio-slot/proxmox/setup-host.sh && "
                  "bash setup-host.sh --router http://testserver:11435",
    "windows": f"irm {GH}/install/slot.ps1 -OutFile slot.ps1; "
               "powershell -ExecutionPolicy Bypass -File slot.ps1 -Router http://testserver:11435",
}
GIT = {
    "router_url": "https://testserver:11436",
    "proxmox_host": f"curl -fsSLO {GH}/install/create-git-lxc.sh && bash create-git-lxc.sh",
    "inside_lxc": "apt-get update -qq && apt-get install -y -qq curl && "
                  f"curl -fsSLO {GH}/install/git-server.sh && bash git-server.sh install "
                  "--router https://testserver:11436",
    "server": "git-lan",
}


def test_golden_workstation_install_commands(app, client):
    _deployed(app)
    out = _add_ws(client)
    assert _without_code(out["install"], out["code"]) == WS
    again = client.post("/admin/api/machines/ws-a/code").json()
    assert _without_code(again["install"], again["code"]) == WS


def test_golden_linux_slot_install_commands(app, client):
    _deployed(app)
    out = _add_slot(client)
    assert _without_code(out["install"], out["code"]) == SLOT
    again = client.post("/admin/api/machines/slot-2/code").json()
    assert _without_code(again["install"], again["code"]) == SLOT


def test_golden_windows_slot_install_commands(app, client):
    _deployed(app)
    out = _add_winslot(client)
    assert _without_code(out["install"], out["code"]) == SLOT
    again = client.post("/admin/api/machines/slot-3/code").json()
    assert _without_code(again["install"], again["code"]) == SLOT


def test_golden_windows_lines_on_an_https_only_router(app, client):
    _deployed(app)
    cfg = _svc(app).config_store.config
    cfg.secrets.https_enabled, cfg.secrets.allow_http = True, False
    app.state.tls = {"fingerprint": FP}
    ws = _add_ws(client)["install"]["windows"]
    assert ws == (f"irm {GH}/install/workstation.ps1 -OutFile workstation.ps1; "
                  "powershell -ExecutionPolicy Bypass -File workstation.ps1 "
                  f"-Router https://testserver:11436 -Fingerprint {FP}")
    w = _add_winslot(client)["install"]["windows"]
    assert w == (f"irm {GH}/install/slot.ps1 -OutFile slot.ps1; "
                 "powershell -ExecutionPolicy Bypass -File slot.ps1 "
                 f"-Router https://testserver:11436 -Fingerprint {FP}")


def test_golden_git_server_install_commands(app, client):
    out = _add_git(client)
    assert _without_code(out["install"], out["code"]) == GIT
    again = client.post("/admin/api/git-servers/git-lan/code")
    assert again.status_code == 200, again.text
    assert _without_code(again.json()["install"], again.json()["code"]) == GIT


class Recorder:
    """A stand-in for the GitHub fetch: answers by URL, records every URL asked."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def __call__(self, url):
        self.calls.append(url)
        r = self.routes.get(url)
        if r is None:
            raise AssertionError(f"unexpected fetch {url}")
        if isinstance(r, Exception):
            raise r
        return r


TAG_API = f"https://api.github.com/repos/Vipast82/foundry-router/releases/tags/v{V}"
LATEST_API = "https://api.github.com/repos/Vipast82/foundry-router/releases/latest"


@pytest.fixture()
def recorder(monkeypatch):
    """Every GitHub fetch the Client tab makes goes to the recorder (the default source's own
    fetch, and the module fetch a newly made source uses)."""
    rec = Recorder({})
    monkeypatch.setattr(CG._SOURCE, "fetch", rec)
    monkeypatch.setattr(CG._SOURCE, "_cache", {})
    monkeypatch.setattr(CG, "_fetch_github", rec, raising=False)
    if hasattr(CG, "_SOURCES"):
        monkeypatch.setattr(CG, "_SOURCES", {})
    return rec


def test_golden_client_tab_untagged_asks_exactly_the_two_api_urls(client, recorder):
    recorder.routes.update({TAG_API: (404, {}), LATEST_API: (200, {
        "tag_name": "v0.181.300", "html_url": "https://github.com/x/y/releases/tag/v0.181.300",
        "assets": []})})
    d = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [TAG_API, LATEST_API]
    assert d["repo"] == "Vipast82/foundry-router"
    r = d["release"]
    assert r["state"] == "untagged" and r["tag"] == f"v{V}"
    assert r["repo"] == "Vipast82/foundry-router"
    assert r["releases_url"] == "https://github.com/Vipast82/foundry-router/releases"
    assert r["html_url"] == f"https://github.com/Vipast82/foundry-router/releases/tag/v{V}"
    assert r["latest"]["tag"] == "v0.181.300"


def test_golden_client_tab_unreachable_gives_todays_guessed_links(client, recorder):
    recorder.routes.update({TAG_API: OSError("down")})
    d = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [TAG_API]
    r = d["release"]
    assert r["state"] == "unreachable"
    assert r["releases_url"] == "https://github.com/Vipast82/foundry-router/releases"
    assert r["html_url"] == f"https://github.com/Vipast82/foundry-router/releases/tag/v{V}"
    assert [a["url"] for a in r["assets"]] == [
        f"https://github.com/Vipast82/foundry-router/releases/download/v{V}/"
        f"FoundryClientSetup-{V}.exe",
        f"https://github.com/Vipast82/foundry-router/releases/download/v{V}/"
        f"FoundryClient-{V}-x86_64.AppImage"]


def test_golden_client_tab_no_assets_asks_the_tag_then_the_latest(client, recorder):
    recorder.routes.update({TAG_API: (200, {"tag_name": f"v{V}", "assets": []}),
                            LATEST_API: (500, {})})
    d = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [TAG_API, LATEST_API]
    r = d["release"]
    assert r["state"] == "no_assets" and r["latest"] is None
    assert r["html_url"] == f"https://github.com/Vipast82/foundry-router/releases/tag/v{V}"


# ----------------------------------------------------------------------------- another GitHub repo

FORK = "someone/foundry-fork"


@pytest.fixture()
def repo_ready(monkeypatch):
    """v0.181.357 (fix round): in R1 the effective repository is always the default
    (release_source.REPO_READY is False); these tests are the later release's shape."""
    from foundry_router import release_source as RS
    monkeypatch.setattr(RS, "REPO_READY", True)


def test_without_repo_ready_another_saved_repo_is_the_default(app, client, recorder):
    """R1 as shipped: a saved repository other than the default never reaches a command or the
    Client tab (half the code from one repository, half from the other)."""
    _svc(app).config_store.save(
        lambda raw: raw.__setitem__("releases", {"release_github_repo": FORK}))
    got = _all_install_strings(app, client)
    assert got == {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}
    recorder.routes.update({TAG_API: OSError("down")})
    d = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [TAG_API] and d["repo"] == "Vipast82/foundry-router"


def _named(d: dict, repo: str) -> dict:
    """The golden strings with another repository in place of the default one."""
    return {k: v.replace("Vipast82/foundry-router", repo) for k, v in d.items()}


def _all_install_strings(app, client) -> dict:
    _deployed(app)
    out = {"ws": _add_ws(client), "slot": _add_slot(client), "winslot": _add_winslot(client),
           "git": _add_git(client)}
    return {k: _without_code(v["install"], v["code"]) for k, v in out.items()}


def test_another_repo_saved_through_the_config_store_names_it_everywhere(app, client, recorder,
                                                                         repo_ready):
    _svc(app).config_store.save(
        lambda raw: raw.__setitem__("releases", {"release_github_repo": FORK}))
    assert _svc(app).config_store.config.releases.release_github_repo == FORK
    got = _all_install_strings(app, client)
    assert got == {"ws": _named(WS, FORK), "slot": _named(SLOT, FORK),
                   "winslot": _named(SLOT, FORK), "git": _named(GIT, FORK)}
    for d in got.values():
        for k, v in d.items():
            if k not in ("router_url", "server"):
                assert f"https://raw.githubusercontent.com/{FORK}/v{V}/" in v, (k, v)
            assert "Vipast82" not in v, (k, v)
    # the Client tab: the fork's API URLs and links
    tag = f"https://api.github.com/repos/{FORK}/releases/tags/v{V}"
    recorder.routes.update({tag: OSError("down")})
    d = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [tag]
    assert d["repo"] == FORK and d["release"]["repo"] == FORK
    r = d["release"]
    assert r["releases_url"] == f"https://github.com/{FORK}/releases"
    assert r["html_url"] == f"https://github.com/{FORK}/releases/tag/v{V}"
    assert [a["url"] for a in r["assets"]] == [
        f"https://github.com/{FORK}/releases/download/v{V}/FoundryClientSetup-{V}.exe",
        f"https://github.com/{FORK}/releases/download/v{V}/FoundryClient-{V}-x86_64.AppImage"]


def test_another_repo_set_on_the_config_object_names_it(app, client, monkeypatch, repo_ready):
    monkeypatch.setattr(_svc(app).config_store.config.releases, "release_github_repo", FORK)
    got = _all_install_strings(app, client)
    assert got["ws"] == _named(WS, FORK) and got["slot"] == _named(SLOT, FORK)
    assert got["winslot"] == _named(SLOT, FORK) and got["git"] == _named(GIT, FORK)


def test_a_changed_repo_is_never_served_the_old_repos_cached_answer(app, client, recorder,
                                                                    monkeypatch, repo_ready):
    fork_tag = f"https://api.github.com/repos/{FORK}/releases/tags/v{V}"
    recorder.routes.update({TAG_API: (200, {"tag_name": f"v{V}", "assets": [
        {"name": f"FoundryClientSetup-{V}.exe", "size": 1,
         "browser_download_url": "https://github.com/dl/default"}]}),
        fork_tag: (200, {"tag_name": f"v{V}", "assets": [
            {"name": f"FoundryClientSetup-{V}.exe", "size": 1,
             "browser_download_url": "https://github.com/dl/fork"}]})})
    d = client.get("/admin/api/client/install").json()
    assert d["release"]["assets"][0]["url"] == "https://github.com/dl/default"
    assert client.get("/admin/api/client/install").json()["release"]["cached"] is True
    monkeypatch.setattr(_svc(app).config_store.config.releases, "release_github_repo", FORK)
    d = client.get("/admin/api/client/install").json()          # no refresh asked
    assert d["repo"] == FORK and d["release"]["cached"] is False
    assert d["release"]["assets"][0]["url"] == "https://github.com/dl/fork"
    assert recorder.calls == [TAG_API, fork_tag]
    # back to the default repo: its own cached answer, no new fetch
    monkeypatch.setattr(_svc(app).config_store.config.releases, "release_github_repo",
                        "Vipast82/foundry-router")
    d = client.get("/admin/api/client/install").json()
    assert d["release"]["cached"] is True and d["repo"] == "Vipast82/foundry-router"
    assert recorder.calls == [TAG_API, fork_tag]


def test_a_bad_saved_repo_reads_as_the_default(app, client, monkeypatch, repo_ready):
    """The model takes any string (a later release's config must load); the layer never puts
    a repo that fails the shape check into a command."""
    monkeypatch.setattr(_svc(app).config_store.config.releases, "release_github_repo",
                        "evil/x; rm -rf /")
    got = _all_install_strings(app, client)
    assert got == {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}


# ----------------------------------------------------------------------------- a local source (R5 shapes)

LOCAL_URL, LOCAL_REPO, LOCAL_FP = "https://git.lan:3000", "foundry/foundry-router", "ab" * 32
FJ = f"{LOCAL_URL}/{LOCAL_REPO}/raw/tag/v{V}"


@pytest.fixture()
def readers_ready(app, monkeypatch):
    from foundry_router import release_source as RS
    monkeypatch.setattr(RS, "READERS_READY", True)
    # v0.181.357 (fix round): mode() ignores a saved mode the save does not allow
    monkeypatch.setattr(RS, "SAVE_ALLOWED", ("github", "local", "both"))

    def set_mode(mode, order):
        # through the config store: an enrollment saves the config (a new config object)
        _svc(app).config_store.save(lambda raw: raw.__setitem__("releases", {
            "release_source": mode, "release_order": order, "release_local_url": LOCAL_URL,
            "release_local_repo": LOCAL_REPO, "release_local_fingerprint": LOCAL_FP}))
    return set_mode


def test_both_with_order_local_puts_the_forgejo_raw_urls_in_the_install_commands(
        app, client, readers_ready, recorder):
    from foundry_router import release_source as RS
    readers_ready("both", "local")
    got = _all_install_strings(app, client)
    assert got["ws"] == {
        "router_url": "http://testserver:11435",
        "proxmox_host": f"curl -fsSLO {FJ}/install/create-workstation-lxc.sh && "
                        "bash create-workstation-lxc.sh",
        "inside_lxc": "apt-get update -qq && apt-get install -y -qq curl && "
                      f"curl -fsSLO {FJ}/install/workstation.sh && bash workstation.sh "
                      "--router http://testserver:11435",
        "windows": f"irm {FJ}/install/workstation.ps1 -OutFile workstation.ps1; "
                   "powershell -ExecutionPolicy Bypass -File workstation.ps1 "
                   "-Router http://testserver:11435"}
    want_slot = {
        "router_url": "http://testserver:11435",
        "proxmox_host": f"curl -fsSLO {FJ}/contrib/studio-slot/proxmox/create-slot-lxc.sh && "
                        "bash create-slot-lxc.sh",
        "inside_lxc": "apt-get update -qq && apt-get install -y -qq curl && "
                      f"curl -fsSLO {FJ}/contrib/studio-slot/proxmox/setup-host.sh && "
                      "bash setup-host.sh --router http://testserver:11435",
        "windows": f"irm {FJ}/install/slot.ps1 -OutFile slot.ps1; "
                   "powershell -ExecutionPolicy Bypass -File slot.ps1 "
                   "-Router http://testserver:11435"}
    assert got["slot"] == want_slot and got["winslot"] == want_slot
    # a LAN git server never gets its own installer from itself: GitHub whatever the mode
    assert got["git"] == GIT
    d = RS.describe(_svc(app).config_store.config, V)
    assert d["mode"] == "both" and d["compare_sums"] is True
    assert [s["id"] for s in d["sources"]] == ["local", "github"]
    assert d["sources"][0]["raw_base"] == FJ + "/"
    assert d["sources"][0]["git_url"] == f"{LOCAL_URL}/{LOCAL_REPO}.git"
    assert d["sources"][0]["cert_sha256"] == LOCAL_FP
    # the Client tab asks GitHub only (no LAN request without the admin's Check sources)
    recorder.routes.update({TAG_API: OSError("down")})
    out = client.get("/admin/api/client/install?refresh=1").json()
    assert recorder.calls == [TAG_API] and out["repo"] == "Vipast82/foundry-router"


def test_both_with_order_github_keeps_todays_strings(app, client, readers_ready):
    from foundry_router import release_source as RS
    readers_ready("both", "github")
    got = _all_install_strings(app, client)
    assert got == {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}
    d = RS.describe(_svc(app).config_store.config, V)
    assert [s["id"] for s in d["sources"]] == ["github", "local"]


def test_local_only_keeps_the_git_server_on_github(app, client, readers_ready):
    readers_ready("local", "github")
    got = _all_install_strings(app, client)
    assert got["git"] == GIT
    assert got["ws"]["inside_lxc"].count(f"{FJ}/install/workstation.sh") == 1


def test_without_readers_ready_a_saved_both_is_github(app, client, monkeypatch):
    """R1 as shipped: a config a later release wrote (both, local first) still reads as GitHub."""
    rel = _svc(app).config_store.config.releases
    for k, v in (("release_source", "both"), ("release_order", "local"),
                 ("release_local_url", LOCAL_URL), ("release_local_repo", LOCAL_REPO),
                 ("release_local_fingerprint", LOCAL_FP)):
        monkeypatch.setattr(rel, k, v)
    got = _all_install_strings(app, client)
    assert got == {"ws": WS, "slot": SLOT, "winslot": SLOT, "git": GIT}


# ----------------------------------------------------------------------------- release_sources in the answers

DEFAULT_DESCRIBE = {
    "contract": "foundry.release-source.v1", "release": V, "selected": "github",
    "mode": "github", "compare_sums": False,
    "sources": [{"id": "github", "kind": "github", "repo": "Vipast82/foundry-router",
                 "git_url": "https://github.com/Vipast82/foundry-router.git",
                 "raw_base": f"https://raw.githubusercontent.com/Vipast82/foundry-router/v{V}/",
                 "sums_url": "https://github.com/Vipast82/foundry-router/releases/download/"
                             f"v{V}/SHA256SUMS",
                 "latest_api": "https://api.github.com/repos/Vipast82/foundry-router/releases/"
                               "latest",
                 "releases_page": "https://github.com/Vipast82/foundry-router/releases",
                 "cert_sha256": "", "spki_sha256": ""}]}


def _bearer(k):
    return {"Authorization": "Bearer " + k}


def _enrol(client, code):
    r = client.post("/v1/foundry/enroll", json={"code": code, "hostname": "box"})
    assert r.status_code == 200, r.text
    return r.json()


def _answers(app, client, monkeypatch) -> dict:
    """Every enrollment answer: slot (Linux, Windows) and its repair, workstation and its
    repair (workstation fetch), git server."""
    from foundry_router import git_servers as G
    _deployed(app)
    out = {}
    e = _enrol(client, _add_slot(client)["code"])
    out["slot"] = e
    r = client.get("/v1/foundry/secrets/enrollment", headers=_bearer(e["key"]))
    assert r.status_code == 200, r.text
    out["slot_repair"] = r.json()
    out["winslot"] = _enrol(client, _add_winslot(client)["code"])
    w = _enrol(client, _add_ws(client)["code"])
    out["ws"] = w
    r = client.get("/v1/foundry/control/workstation-enrollment",
                   headers=_bearer(w["keys"]["FOUNDRY_COORDINATOR_KEY"]))
    assert r.status_code == 200, r.text
    out["ws_repair"] = r.json()
    monkeypatch.setattr(G, "probe", lambda url, fp, tok, admin: {"forgejo": "13.0.1",
                                                                "admin": admin})
    code = _add_git(client)["code"]
    r = client.post(G.ENROLL_PATH, json={
        "code": code, "hostname": "foundry-git", "url": "https://192.168.0.60:3000",
        "ssh_port": 2222, "host_keys": ["ssh-ed25519 " + "A" * 68 + " foundry-git"],
        "tls_fingerprint": "AB" * 32, "admin_user": "victor", "admin_token": "f" * 40,
        "forgejo_version": "13.0.1", "foundry_version": V})
    assert r.status_code == 200, r.text
    out["git"] = r.json()
    return out


def test_release_sources_in_every_enrollment_answer_equal_describe(app, client, monkeypatch):
    from foundry_router import release_source as RS
    got = _answers(app, client, monkeypatch)
    want = RS.describe(_svc(app).config_store.config, V)
    assert want == DEFAULT_DESCRIBE
    for k, a in got.items():
        assert a["release_sources"] == want, k


def test_release_sources_follow_the_setting(app, client, monkeypatch, readers_ready):
    from foundry_router import release_source as RS
    readers_ready("both", "local")
    got = _answers(app, client, monkeypatch)
    want = RS.describe(_svc(app).config_store.config, V)
    assert [s["id"] for s in want["sources"]] == ["local", "github"]
    for k, a in got.items():
        assert a["release_sources"] == want, k
