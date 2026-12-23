"""v0.181.332: Access → Git servers (git_servers.py; Roblox game factory plan 12.3, phase 5b).

Enrolment with a one-time code (the server checked over pinned HTTPS before the code is spent,
the admin token into the router-only secret group), the report token, the status reports,
Fleet rows and the hourly alert check, settings, delete, and the installers."""

from __future__ import annotations

import http.server
import json
import pathlib
import ssl
import threading
import time

import pytest

from foundry_router import git_servers as G

ROOT = pathlib.Path(__file__).resolve().parents[1]
PASS = "correct horse battery staple"
HOST_KEY = "ssh-ed25519 " + "A" * 68 + " foundry-git"
FP = "AB" * 32
TOKEN = "f" * 40


def _svc(app):
    return app.state.services


def _unlock(client):
    assert client.post("/admin/api/secrets/init", json={"passphrase": PASS}).status_code == 200


def _body(code, **kw):
    b = {"code": code, "hostname": "foundry-git", "url": "https://192.168.0.60:3000",
         "ssh_port": 2222, "host_keys": [HOST_KEY], "tls_fingerprint": FP,
         "admin_user": "victor", "admin_token": TOKEN, "forgejo_version": "13.0.1",
         "foundry_version": "0.181.332"}
    b.update(kw)
    return b


@pytest.fixture()
def probed(monkeypatch):
    calls = []

    def fake(url, fp, token, admin):
        calls.append((url, fp, token, admin))
        return {"forgejo": "13.0.1", "admin": admin}
    monkeypatch.setattr(G, "probe", fake)
    return calls


def _add(client, name="git-lan"):
    r = client.post("/admin/api/git-servers", json={"name": name, "note": "LXC 210"})
    assert r.status_code == 200, r.text
    return r.json()


def _enrolled(client, probed):
    _unlock(client)
    code = _add(client)["code"]
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 200, r.text
    return r.json()


def _report(client, token, **backup):
    return client.post(G.STATUS_PATH, headers={"Authorization": "Bearer " + token},
                       json={"disk_pct": 40, "backup": backup} if backup else {"disk_pct": 40})


# ----------------------------------------------------------------------------- enrolment

def test_add_shows_a_code_and_install_commands_once(app, client):
    out = _add(client)
    assert out["code"].startswith("FNDR-")
    assert "create-git-lxc.sh" in out["install"]["proxmox_host"]
    assert "git-server.sh install" in out["install"]["inside_lxc"]
    listing = client.get("/admin/api/git-servers").json()
    assert out["code"] not in json.dumps(listing)
    s = listing["servers"][0]
    assert s["name"] == "git-lan" and s["state"] == "waiting for its installer"
    assert client.post("/admin/api/git-servers", json={"name": "git-lan"}).status_code == 409
    assert client.post("/admin/api/git-servers", json={"name": "Bad Name"}).status_code == 400


def test_enrol_stores_the_token_router_only_and_gives_a_report_token(app, client, probed):
    e = _enrolled(client, probed)
    assert e["server"] == "git-lan" and len(e["report_token"]) >= 40
    assert probed == [("https://192.168.0.60:3000", FP, TOKEN, "victor")]
    svc = _svc(app)
    got = svc.secret_store.bundle([G.ROUTER_GROUP], [G.token_secret_name("git-lan")])
    assert got and got[0]["value"] == TOKEN
    row = G.store_svc(svc).get("git-lan")
    assert row["code_hash"] is None and row["admin_user"] == "victor"
    assert e["report_token"] not in json.dumps(row) and TOKEN not in json.dumps(row)
    v = client.get("/admin/api/git-servers").json()["servers"][0]
    assert v["state"] in ("ok", "attention")
    assert v["host_keys"][0]["fingerprint"].startswith("SHA256:")
    assert TOKEN not in json.dumps(v)


def test_the_code_works_once(app, client, probed):
    _unlock(client)
    code = _add(client)["code"]
    assert client.post(G.ENROLL_PATH, json=_body(code)).status_code == 200
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 403 and r.json()["error"]["code"] == "bad_code"


def test_a_locked_store_keeps_the_code(app, client, probed):
    code = _add(client)["code"]
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 503 and r.json()["error"]["code"] == "secrets_locked"
    assert probed == []                       # nothing was sent anywhere
    _unlock(client)
    assert client.post(G.ENROLL_PATH, json=_body(code)).status_code == 200


def test_a_server_that_fails_its_check_keeps_the_code(app, client, monkeypatch):
    _unlock(client)
    code = _add(client)["code"]

    def bad(*a):
        raise G.GitServerError("the git server refused the admin token", "bad_token", 400)
    monkeypatch.setattr(G, "probe", bad)
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_token"
    assert G.store_svc(_svc(app)).get("git-lan")["code_hash"]
    assert not _svc(app).secret_store.bundle([G.ROUTER_GROUP])


@pytest.mark.parametrize("field,value", [
    ("url", "http://192.168.0.60:3000"), ("url", "https://x/../y"), ("tls_fingerprint", "12"),
    ("url", "https://127.0.0.1:3000"), ("url", "https://8.8.8.8:3000"),
    ("url", "https://git.example:3000"), ("url", "https://169.254.1.1:3000"),
    ("ssh_port", 0), ("host_keys", []), ("host_keys", ["-----BEGIN OPENSSH PRIVATE KEY-----"]),
    ("admin_user", "bad user"), ("admin_token", "short")])
def test_bad_fields_are_refused_before_anything(app, client, probed, field, value):
    _unlock(client)
    code = _add(client)["code"]
    r = client.post(G.ENROLL_PATH, json=_body(code, **{field: value}))
    assert r.status_code == 400, (field, r.text)
    assert probed == [] and G.store_svc(_svc(app)).get("git-lan")["code_hash"]


def test_five_failed_server_checks_burn_the_code(app, client, monkeypatch):
    _unlock(client)
    code = _add(client)["code"]

    def bad(*a):
        raise G.GitServerError("the router cannot reach it", "unreachable", 502)
    monkeypatch.setattr(G, "probe", bad)
    for _ in range(G.PROBE_FAILS_MAX - 1):
        assert client.post(G.ENROLL_PATH, json=_body(code)).status_code == 502
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 502 and "last try" in r.text
    assert G.store_svc(_svc(app)).get("git-lan")["code_hash"] is None
    assert client.post(G.ENROLL_PATH, json=_body(code)).status_code == 403
    # a new code starts counting again
    code2 = client.post("/admin/api/git-servers/git-lan/code").json()["code"]
    assert client.post(G.ENROLL_PATH, json=_body(code2)).status_code == 502
    assert G.store_svc(_svc(app)).get("git-lan")["code_hash"]


def test_a_store_failure_after_the_spend_gives_the_code_back(app, client, probed, monkeypatch):
    _unlock(client)
    code = _add(client)["code"]
    st = _svc(app).secret_store

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(st, "set_value", boom)
    assert client.post(G.ENROLL_PATH, json=_body(code)).status_code == 503
    assert G.store_svc(_svc(app)).get("git-lan")["code_hash"]
    assert not G.store_svc(_svc(app)).get("git-lan")["enrolled_ts"]


def test_wrong_codes_are_rate_limited(app, client, probed):
    for _ in range(10):
        client.post(G.ENROLL_PATH, json=_body("FNDR-AAAA-BBBB-CCCC"))
    assert client.post(G.ENROLL_PATH, json=_body("FNDR-AAAA-BBBB-CCCC")).status_code == 429


def test_https_only_when_http_is_off(app, client, probed):
    _unlock(client)
    code = _add(client)["code"]
    _svc(app).config_store.config.secrets.allow_http = False
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"


def test_no_key_can_read_the_router_group(app, client, probed):
    _enrolled(client, probed)
    from foundry_router import client_keys
    from foundry_router.new_game import RESERVED
    from foundry_router.secrets_api import readers
    assert readers(_svc(app), G.ROUTER_GROUP, G.token_secret_name("git-lan")) == []
    assert G.ROUTER_GROUP.startswith("router-") and "router" in RESERVED   # no game takes it
    key = client_keys.generate_key()

    def mutate(raw):
        raw["clients"] = (raw.get("clients") or []) + [
            {"name": "probe-key", "key_hash": client_keys.hash_key(key), "key_hint": "x",
             "scopes": ["secrets"], "projects": [G.ROUTER_GROUP], "enabled": True}]
    _svc(app).config_store.save(mutate)
    b = client.get(f"/v1/foundry/secrets/bundle?project={G.ROUTER_GROUP}",
                   headers={"Authorization": f"Bearer {key}"})
    assert b.status_code == 403 and TOKEN not in b.text
    # and the key's shared pull never carries it either
    b = client.get("/v1/foundry/secrets/bundle", headers={"Authorization": f"Bearer {key}"})
    assert TOKEN not in b.text


# ----------------------------------------------------------------------------- reports

def test_status_reports_with_the_report_token_only(app, client, probed):
    e = _enrolled(client, probed)
    h = {"Authorization": "Bearer " + e["report_token"]}
    now = time.time()
    r = client.post(G.STATUS_PATH, headers=h, json={
        "foundry": "0.181.332", "forgejo": "13.0.1", "disk_pct": 41, "disk_free_gb": 110,
        "repos": 3, "uptime_s": 900, "junk": "x" * 5000,
        "backup": {"last_ts": now - 3600, "ok": True, "dest": "/mnt/nas/git", "size_mb": 12.5,
                   "daily": 3, "weekly": 1, "detail": "forgejo dump\x07"}})
    assert r.status_code == 200, r.text
    st = json.loads(G.store_svc(_svc(app)).get("git-lan")["status"])
    assert "junk" not in st and st["repos"] == 3 and st["backup"]["ok"] is True
    assert "\x07" not in st["backup"]["detail"]
    assert client.post(G.STATUS_PATH, headers={"Authorization": "Bearer wrong"},
                       json={}).status_code == 401
    assert client.post(G.STATUS_PATH, json={}).status_code == 401
    v = client.get("/admin/api/git-servers").json()["servers"][0]
    assert v["state"] == "ok" and v["problems"] == []


def test_status_never_stores_nan_or_huge_numbers():
    out = G._clip_status({"disk_pct": float("nan"), "repos": 10 ** 15, "uptime_s": True,
                          "backup": {"last_ts": float("inf"), "ok": "yes"}})
    assert "disk_pct" not in out and "repos" not in out and "uptime_s" not in out
    assert "last_ts" not in out["backup"] and out["backup"].get("ok") is not True


def test_problems_old_failed_missing_backups_offline_and_disk(app, client, probed):
    e = _enrolled(client, probed)
    svc = _svc(app)
    g = G.store_svc(svc)
    now = time.time()
    _report(client, e["report_token"], last_ts=now - 40 * 3600, ok=True, dest="/mnt/nas")
    s, p = G.state(svc, g.get("git-lan"), now)
    assert s == "attention" and any("40 h old" in x for x in p)
    _report(client, e["report_token"], last_ts=now - 3600, ok=False, dest="/mnt/nas",
            detail="the NAS folder is not mounted")
    assert any("failed" in x for x in G.state(svc, g.get("git-lan"), now)[1])
    _report(client, e["report_token"], last_ts=now - 3600, ok=True, dest="local")
    assert any("server itself" in x for x in G.state(svc, g.get("git-lan"), now)[1])
    # no backup yet: fine for the first 36 hours, then a problem
    _report(client, e["report_token"])
    assert G.state(svc, g.get("git-lan"), now)[1] == []
    later = G.state(svc, g.get("git-lan"), now + 37 * 3600)[1]
    assert any("no backup" in x for x in later)
    # offline
    assert any("no report" in x for x in G.state(svc, g.get("git-lan"), now + 7 * 3600)[1])
    client.post(G.STATUS_PATH, headers={"Authorization": "Bearer " + e["report_token"]},
                json={"disk_pct": 91})
    assert any("91% full" in x for x in G.state(svc, g.get("git-lan"), now)[1])


def test_the_hourly_check_raises_and_clears_one_alert(app, client, probed):
    e = _enrolled(client, probed)
    svc = _svc(app)
    now = time.time()
    q = "SELECT * FROM cc_alerts WHERE dedupe_key='git_server:git-lan'"
    _report(client, e["report_token"], last_ts=now - 50 * 3600, ok=True, dest="/mnt/nas")
    assert G.check(svc, now) == 1
    rows = svc.db.query(q)
    assert rows and rows[0]["status"] == "new" and rows[0]["kind"] == "git_server"
    assert G.check(svc, now) == 1
    assert len(svc.db.query(q)) == 1
    # an hour later the age moved: the same alert, no new push
    seq = svc.db.query(q)[0]["seq"]
    assert G.check(svc, now + 3600) == 1 and svc.db.query(q)[0]["seq"] == seq
    # what is wrong changed: the alert says the new thing
    _report(client, e["report_token"], last_ts=now - 60, ok=False, dest="/mnt/nas",
            detail="the NAS folder is not mounted")
    assert G.check(svc, now) == 1
    assert "not mounted" in svc.db.query(q)[0]["detail"]
    _report(client, e["report_token"], last_ts=now - 600, ok=True, dest="/mnt/nas")
    assert G.check(svc, now) == 0
    assert svc.db.query(q)[0]["status"] == "resolved"
    # backups kept on the server itself are shown, never alerted
    _report(client, e["report_token"], last_ts=now - 600, ok=True, dest="local")
    assert G.check(svc, now) == 0 and svc.db.query(q)[0]["status"] == "resolved"
    assert G.state(svc, G.store_svc(svc).get("git-lan"), now)[1]


def test_the_alert_is_a_needs_you_to_act_push(app):
    assert _svc(app).alerts.classify({"kind": "git_server"}) == "user_action"


def test_the_retention_loop_runs_the_check():
    src = (ROOT / "foundry_router" / "main.py").read_text(encoding="utf-8")
    assert "git_servers.check, self" in src


def test_fleet_lists_servers_and_their_problems(app, client, probed):
    e = _enrolled(client, probed)
    _report(client, e["report_token"], last_ts=time.time() - 60, ok=False, dest="/mnt/nas",
            detail="disk full")
    d = client.get("/admin/api/fleet").json()
    assert d["git_servers"][0]["name"] == "git-lan" and d["git_servers"][0]["backup_ok"] is False
    assert any(w["kind"] == "git_server" and "git-lan" in w["text"] for w in d["warnings"])


# ----------------------------------------------------------------------------- admin actions

def test_new_code_reenrols_and_the_old_report_token_stops(app, client, probed):
    e = _enrolled(client, probed)
    code2 = client.post("/admin/api/git-servers/git-lan/code").json()["code"]
    e2 = client.post(G.ENROLL_PATH, json=_body(code2, admin_token="g" * 40)).json()
    assert e2["report_token"] != e["report_token"]
    assert _report(client, e["report_token"]).status_code == 401
    assert _report(client, e2["report_token"]).status_code == 200
    got = _svc(app).secret_store.bundle([G.ROUTER_GROUP])
    assert [x["value"] for x in got] == ["g" * 40]


def test_check_now_uses_the_stored_token(app, client, probed):
    _enrolled(client, probed)
    probed.clear()
    r = client.post("/admin/api/git-servers/git-lan/check").json()
    assert r["ok"] is True and probed[0][2] == TOKEN
    pulls = _svc(app).secret_store.conn.execute(
        "SELECT * FROM secret_pulls WHERE client='router'").fetchall()
    assert pulls                               # the router's own read is recorded
    assert client.post("/admin/api/git-servers/nope/check").status_code == 404


def test_check_now_with_a_locked_store_says_so(app, client, probed):
    _enrolled(client, probed)
    _svc(app).secret_store.lock()
    r = client.post("/admin/api/git-servers/git-lan/check").json()
    assert r["ok"] is False and "Access → Secrets" in r["detail"]


def test_delete_removes_the_token_and_the_row(app, client, probed):
    e = _enrolled(client, probed)
    r = client.delete("/admin/api/git-servers/git-lan")
    assert r.status_code == 200 and r.json()["warning"] == ""
    assert not _svc(app).secret_store.bundle([G.ROUTER_GROUP])
    assert _report(client, e["report_token"]).status_code == 401
    assert client.get("/admin/api/git-servers").json()["servers"] == []


def test_settings_save_and_refuse(app, client):
    r = client.post("/admin/api/config/git_servers",
                    json={"backup_alert_hours": 48, "offline_alert_hours": 2})
    assert r.status_code == 200, r.text
    cfg = _svc(app).config_store.config.git_servers
    assert cfg.backup_alert_hours == 48 and cfg.offline_alert_hours == 2
    assert _svc(app).config_store.raw["git_servers"] == {"backup_alert_hours": 48,
                                                          "offline_alert_hours": 2}
    assert client.post("/admin/api/config/git_servers",
                       json={"backup_alert_hours": 1}).status_code == 400
    assert client.post("/admin/api/config/git_servers", json={"other": 1}).status_code == 400
    client.post("/admin/api/config/git_servers",
                json={"backup_alert_hours": 36, "offline_alert_hours": 6})
    assert "git_servers" not in _svc(app).config_store.raw


def test_the_enrol_and_status_paths_need_no_client_key():
    from foundry_router import client_auth
    assert client_auth.scope_for(G.ENROLL_PATH) is None
    assert client_auth.scope_for(G.STATUS_PATH) is None
    assert client_auth.scope_for("/admin/api/git-servers") is not None


# ----------------------------------------------------------------------------- pinned HTTPS

class _Forgejo(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        ok = self.headers.get("Authorization") == "token " + TOKEN
        if self.path.startswith("/api/v1/") and not ok:
            body, st = {}, (403 if not self.headers.get("Authorization") else 401)
        elif self.path == "/api/v1/version":
            body, st = {"version": "13.0.1"}, 200
        elif self.path == "/api/v1/user":
            body, st = {"login": "victor", "is_admin": True}, 200
            if self.server.must_change:
                body, st = {"message": f"You must change your password ({TOKEN})"}, 403
        elif self.path == "/api/healthz":
            body, st = {"status": "pass"}, 200
        else:
            body, st = {}, 404
        raw = json.dumps(body).encode()
        self.send_response(st)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def forgejo(tmp_path):
    from foundry_router import tls
    cert, key, fp = tls.ensure_cert(tmp_path)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Forgejo)
    srv.must_change = False
    _Forgejo.now = srv
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"https://127.0.0.1:{srv.server_address[1]}", fp
    srv.shutdown()
    srv.server_close()


def test_probe_pins_the_certificate(forgejo):
    url, fp = forgejo
    assert G.probe(url, fp, TOKEN, "victor") == {"forgejo": "13.0.1", "admin": "victor"}
    with pytest.raises(G.GitServerError) as e:
        G.probe(url, "CD" * 32, TOKEN, "victor")
    assert e.value.code == "unreachable" and "not the one the installer sent" in str(e.value)
    assert "CD:CD" not in str(e.value) and fp[:8] not in str(e.value).replace(":", "")
    with pytest.raises(G.GitServerError) as e:
        G.probe(url, fp, "x" * 40, "victor")
    assert e.value.code == "bad_token"
    with pytest.raises(G.GitServerError) as e:
        G.probe(url, fp, TOKEN, "someone")
    assert e.value.code == "not_admin"


def test_a_refused_token_says_the_servers_own_reason(forgejo):
    """v0.181.372: the 403 of an admin that must change its password first read only "refused the
    admin token"."""
    url, fp = forgejo
    _Forgejo.now.must_change = True
    with pytest.raises(G.GitServerError) as e:
        G.probe(url, fp, TOKEN, "victor")
    assert e.value.code == "bad_token" and "You must change your password" in str(e.value)
    assert TOKEN not in str(e.value)


def test_call_refuses_plain_http():
    with pytest.raises(G.GitServerError):
        G.call("http://127.0.0.1:1", FP, "GET", "/api/v1/version")


# ----------------------------------------------------------------------------- the page

def test_the_page_has_the_tab_and_sends_exactly_the_settings():
    page = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert '"Git servers":    tabGitServers' in page
    assert '["Access",      ["Machines", "Git servers",' in page
    i = page.index('$("#gs-save", m).onclick')
    seg = page[i:i + 700]                          # v0.181.339: two more fields
    for k in G.SETTINGS:
        assert k in seg
    assert "async function tabGitServers()" in page
    assert "d.git_servers" in page                       # Fleet's card


# ----------------------------------------------------------------------------- installers

def _sh(name):
    return (ROOT / "install" / name).read_text(encoding="utf-8")


def test_the_installer_never_prints_or_passes_tokens_on_the_command_line():
    s = _sh("git-server.sh")
    # the admin token is piped to the helper on stdin, never an argument or a file
    assert "printf '%s\\n%s\\n' \"$code\" \"$token\" |" in s
    assert "--raw)" in s and 'token=""' in s
    assert "echo \"$token\"" not in s and "say \"$token" not in s
    # the report token lives in a 0600 file only
    assert "os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600" in s


def test_the_installer_checks_downloads_and_keeps_forgejo_lan_only():
    s = _sh("git-server.sh")
    assert ".sha256" in s and "not the published" in s
    assert "DISABLE_REGISTRATION = true" in s and "REQUIRE_SIGNIN_VIEW = true" in s
    assert "HTTP_ADDR = $ip" in s and "SSH_LISTEN_HOST = $ip" in s
    assert "PROTOCOL = https" in s and "[actions]\nENABLED = false" in s
    assert "--must-change-password=false" in s          # v0.181.372: else its token gets 403
    # restore needs the typed flag and keeps today's data aside
    assert "--yes-replace-everything" in s and "before-restore-" in s
    # backups: one-step copy and the 14 + 8 rule
    assert "KEEP_DAILY=14" in s and "KEEP_WEEKLY=8" in s and '"$dst.part"' in s
    # self-update only with a matching SHA256SUMS line
    assert "SHA256SUMS" in s and "kept v$VERSION" in s
    # REQUIRE_SIGNIN_VIEW covers /api/v1: the readiness wait uses /api/healthz
    assert '"$1/api/healthz"' in s and "/api/v1/version" not in s
    # an update downloads first, keeps the old binary and puts it back when the new one fails
    assert 'cp -f "$BIN" "$BIN.old"' in s and 'mv -f "$BIN.old" "$BIN"' in s
    # a short copy never replaces a good dump
    assert 'cp -f -- "$src" "$dst.part" || { rm -f -- "$dst.part"; return 1; }' in s
    # restore brings the dump's keys back and pauses the timers
    assert "for k in SECRET_KEY INTERNAL_TOKEN JWT_SECRET LFS_JWT_SECRET" in s
    assert "systemctl stop foundry-git-backup.timer foundry-git-report.timer" in s


def test_the_installer_version_matches_the_release():
    from foundry_router import __version__
    assert f'VERSION="{__version__}"' in _sh("git-server.sh")


def test_the_lxc_script_sizes_and_checks():
    s = _sh("create-git-lxc.sh")
    assert '"200")' in s and '"4096")' in s and '"2")' in s
    assert "--code-stdin" in s and "--fingerprint" in s
    assert "not the published" in s
    assert "192.168.0.112" not in s


def test_the_release_workflow_sums_both_scripts():
    w = (ROOT / ".github" / "workflows" / "client-release.yml").read_text(encoding="utf-8")
    assert "install/git-server.sh install/create-git-lxc.sh" in w


# ----------------------------------------------------------------------------- second review

def test_a_server_removed_before_the_spend_is_refused(app, client, monkeypatch):
    _unlock(client)
    code = _add(client)["code"]
    svc = _svc(app)
    g = G.store_svc(svc)

    def probe_then_remove(url, fp, token, admin):
        g.delete("git-lan")                       # the admin removes it meanwhile
        g.add("git-lan", "", "test")              # and adds it again (no code yet)
        return {"forgejo": "13.0.1", "admin": admin}
    monkeypatch.setattr(G, "probe", probe_then_remove)
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 403, r.text
    assert not svc.secret_store.bundle([G.ROUTER_GROUP])
    assert not g.get("git-lan")["enrolled_ts"]


def test_a_server_removed_after_the_spend_keeps_no_token(app, client, probed, monkeypatch):
    _unlock(client)
    code = _add(client)["code"]
    svc = _svc(app)
    g = G.store_svc(svc)
    st = svc.secret_store
    real = st.set_value

    def set_then_remove(*a, **k):
        out = real(*a, **k)
        g.delete("git-lan")
        g.add("git-lan", "", "test")              # a new row of the same name
        return out
    monkeypatch.setattr(st, "set_value", set_then_remove)
    r = client.post(G.ENROLL_PATH, json=_body(code))
    assert r.status_code == 409 and r.json()["error"]["code"] == "gone"
    assert not st.bundle([G.ROUTER_GROUP])        # the token was taken out again
    assert not g.get("git-lan")["enrolled_ts"]


def test_status_numbers_must_be_numbers():
    out = G._clip_status({"disk_pct": "91", "repos": "3", "forgejo": 13,
                          "backup": {"last_ts": "yesterday", "daily": "3", "dest": 5,
                                     "detail": "ok"}})
    assert out == {"backup": {"detail": "ok"}}


@pytest.mark.parametrize("value", ["https://192.168.0.60:99999", "https://192.168.0.60:0"])
def test_a_bad_port_is_a_400(app, client, probed, value):
    _unlock(client)
    code = _add(client)["code"]
    assert client.post(G.ENROLL_PATH, json=_body(code, url=value)).status_code == 400


def test_forgejo_reserved_names_are_refused(app, client, probed):
    _unlock(client)
    code = _add(client)["code"]
    assert client.post(G.ENROLL_PATH, json=_body(code, admin_user="admin")).status_code == 400
    s = _sh("git-server.sh")
    assert "admin|api|assets|user|org|explore|login|ghost" in s
    assert "admin|api|assets|user|org|explore|login|ghost" in _sh("create-git-lxc.sh")


def test_the_chat_cannot_mint_codes_or_remove_servers():
    from foundry_router import chat_router_tools as C
    for path in ("/admin/api/git-servers", "/admin/api/git-servers/git-lan/code",
                 "/admin/api/git-servers/git-lan"):
        assert any(rx.search(path) for rx, _ in C.WRITE_DENY), path


def test_a_workstation_never_gets_its_repo_key_from_the_router_group(app):
    from foundry_router import machines
    svc = _svc(app)
    svc.automation  # noqa: B018  (exists)
    orig = machines._ws_settings
    try:
        machines._ws_settings = lambda svc, project: {"repo_key_secret": "GIT_GIT_LAN_ADMIN_TOKEN"}
        key, why = machines._ws_repo_key(svc, G.ROUTER_GROUP, "", "x")
    finally:
        machines._ws_settings = orig
    assert key is None and "router's own" in why


def test_the_installer_backup_and_restore_are_safe():
    s = _sh("git-server.sh")
    # the dump leaves the git user's folder before root reads it, and is never a link
    assert 'mv -f -- "$out" "$stage/$name"' in s and '[ ! -L "$stage/$name" ]' in s
    # dumps carry the host's name, and pruning touches only this server's own
    assert 'name="forgejo-dump-$host-$day.zip"' in s and '-name "forgejo-dump-$host-????-??-??.zip"' in s
    # restore moves today's data aside and puts it back when anything fails
    assert 'mv "$WORK" "$aside"' in s and "trap restore_undo EXIT" in s
    assert 'rm -rf "$WORK"; mv "$RESTORE_ASIDE" "$WORK"' in s
    # an update whose old binary cannot start either says to restore today's dump
    assert "restore today's dump" in s
    # options need values
    assert 'val() { [ $# -ge 2 ] && [ -n "$2" ] || bad "$1 needs a value"; }' in s


def test_the_lxc_script_reads_the_version_pinned_and_checks_it():
    s = _sh("create-git-lxc.sh")
    i, j = s.index("certificate not confirmed"), s.index("VERSION=$(")
    assert i < j                              # read only after the certificate was checked
    assert '[[ "$VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in s
    assert "FOUNDRY_LOCAL_INSTALLER" in s and 'trap \'rm -f "$SETUP"\' EXIT' in s
