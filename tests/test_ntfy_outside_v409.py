"""v0.181.409: the phone's address from outside. install/ntfy.sh with --outside, what the router
takes over from it, and what the page says."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.stand_in import stand_in
from tests.test_alert_ways_v407 import URL, svc  # noqa: F401 (a fixture)
from tests.test_installer_sig_sh_r2a_v358 import needs_bash
from tests.test_ntfy_sh_v407 import CURL, Machine

OUT = "https://ntfy.example.com"
node = pytest.mark.skipif(not shutil.which("node"), reason="node is not here")

AWAY = CURL.replace('case "$*" in\n  *v1', '''case "$*" in
  *https://*) printf '%s' "${AWAY_SAYS:-}" ;;
  *v1''', 1)


@pytest.fixture()
def m(tmp_path):
    assert AWAY != CURL
    m = Machine(tmp_path)
    stand_in(m.stub / "curl", AWAY)
    return m


def yml(m):
    return (m.dir / "foundry-ntfy" / "server.yml").read_text(encoding="utf-8")


def header(m):
    return re.search(r'^proxy-forwarded-header: "(X-Foundry-[A-Za-z0-9]{24})"$', yml(m), re.M).group(1)


@needs_bash
def test_an_install_gets_the_outside_address_and_keeps_all_else(m):
    assert m.run().returncode == 0
    first = json.loads(m.setup.read_text())
    assert (first["outside"], first["proxy_header"]) == ("", "") and "proxy" not in yml(m)
    m.setup.unlink()                                                # the page has read it
    users, before = m.log("users"), m.log("docker")
    r = m.run("--outside", "HTTPS://Ntfy.Example.com/")
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(m.setup.read_text())
    assert d == {**first, "outside": OUT, "proxy_header": header(m), "router_token": "", "client_token": ""}
    new = m.log("docker")[len(before):]
    assert m.log("users") == users and "user add" not in new and "token" not in new and "as they were" in r.stdout
    assert 'behind-proxy: true' in yml(m) and f'base-url: "{OUT}"' in yml(m)
    assert 'auth-default-access: "deny-all"' in yml(m)
    run = next(ln for ln in new.splitlines() if ln.startswith("run "))
    assert "-p 192.168.7.20:8090:8090 " in run and run.count("-p ") == 1
    assert OUT not in new and header(m) not in new + m.log("curl")
    # what goes into the proxy, and that nothing answers there yet
    assert f"proxy_set_header {header(m)} $realip_remote_addr;" in r.stdout and "192.168.7.20, port 8090" in r.stdout
    assert "does not answer at" in r.stdout and "Take it over" in r.stdout


@needs_bash
def test_later_runs_keep_it_and_no_outside_forgets_it(m):
    assert m.run("--outside", OUT).returncode == 0
    h = header(m)
    m.setup.unlink()
    assert "does not answer at" in m.run(AWAY_SAYS="<html>").stdout     # somebody else's page
    r = m.run(AWAY_SAYS='{"healthy":true}')
    assert r.returncode == 0 and header(m) == h and not m.setup.exists()      # nothing to take over
    assert "your proxy reaches it" in r.stdout and "Take it over" not in r.stdout
    assert m.run("--outside", "https://alerts.example.org").returncode == 0
    assert header(m) == h                                           # the proxy's text stays right
    assert json.loads(m.setup.read_text())["outside"] == "https://alerts.example.org"
    assert m.run("--again").returncode == 0 and header(m) == h
    assert json.loads(m.setup.read_text())["router_token"]
    m.setup.unlink()
    r = m.run("--no-outside")
    assert r.returncode == 0 and "proxy" not in yml(m) and 'base-url: "http://192.168.7.20:8090"' in yml(m)
    d = json.loads(m.setup.read_text())
    assert (d["outside"], d["proxy_header"], d["router_token"]) == ("", "", "") and "location /" not in r.stdout
    assert "delete the proxy host for alerts.example.org" in r.stdout
    m.setup.unlink()
    assert m.run().returncode == 0 and not m.setup.exists()


@needs_bash
def test_a_setup_the_page_has_not_read_yet_keeps_its_tokens(m):
    assert m.run().returncode == 0
    first = json.loads(m.setup.read_text())
    assert m.run("--outside", OUT).returncode == 0
    assert json.loads(m.setup.read_text()) == {**first, "outside": OUT, "proxy_header": header(m)}


@needs_bash
def test_a_first_run_that_ends_early_does_not_lose_the_address(m):
    assert m.run("--outside", OUT, ANYBODY="200").returncode == 1
    h = header(m)
    r = m.run()
    assert r.returncode == 0 and header(m) == h and json.loads(m.setup.read_text())["outside"] == OUT
    assert f"server    {OUT}" in r.stdout


@needs_bash
@pytest.mark.parametrize("bad", ["http://ntfy.example.com", "https://192.168.7.20", "https://ntfy", "ntfy.example.com",
                                 "https://ntfy.example.com/x", "https://u:p@ntfy.example.com",
                                 'https://ntfy.example.com"'])
def test_only_an_https_name_is_taken_and_the_page_agrees(m, bad):
    r = m.run("--outside", bad)
    assert r.returncode == 1 and "https://ntfy.example.com" in r.stderr and not m.log("docker")
    from foundry_router.config import AlertWay
    with pytest.raises(ValueError):
        AlertWay(webhook_url="http://192.0.2.1/x", outside_url=bad)


@needs_bash
@pytest.mark.parametrize("env,words", [({"ANYBODY": "200"}, "sign-in read"), ({"ANYBODY_WRITES": "200"}, "sign-in write"),
                                       ({"RIGHT": "read-write access to topic x"}, "something else"),
                                       ({"RIGHT": "no topic-specific permissions"}, "something else"),
                                       ({"PORT_AT": "0.0.0.0:8090"}, "somewhere else")])
def test_what_is_more_open_than_it_should_be_does_not_get_an_outside_address(m, env, words):
    assert m.run().returncode == 0
    m.setup.unlink()
    r = m.run("--outside", OUT, **env)
    assert r.returncode == 1 and words in r.stderr and not m.setup.exists()
    assert m.log("docker").splitlines()[-1] == "rm -f foundry-ntfy" and "--remove" not in r.stderr
    # what it says brings the phone at home back, also where a user has one more right by hand
    assert "--no-outside" in r.stderr
    if "RIGHT" in env:
        assert m.run("--no-outside", **env).returncode == 0


@needs_bash
@pytest.mark.parametrize("env", [{"ANYBODY_WRITES": "200"}, {"RIGHT": "read-write access to topic x"}, {"PORT_AT": "0.0.0.0:8090"}])
def test_new_users_are_checked_as_well(m, env):
    assert m.run("--outside", OUT).returncode == 0
    m.setup.unlink()
    r = m.run("--again", **env)
    assert r.returncode == 1 and not m.setup.exists() and "closed to everybody" not in r.stdout


@needs_bash
def test_the_help_and_two_options_at_once(m):
    assert "--no-outside" in m.run("--help").stdout and "set -euo" not in m.run("--help").stdout
    assert m.run("--outside", OUT, "--no-outside").returncode == 1


# --------------------------------------------------------------------------- the router

HOME = {"url": "http://192.0.2.10:8090", "topic": "foundry-abc", "phone_user": "phone",
        "router_token": "tk_router_1", "client_token": "tk_client_1"}
AWAYS = {**HOME, "router_token": "", "client_token": "", "outside": OUT, "proxy_header": "X-Foundry-abc"}


def left(svc, d):                                                   # noqa: F811
    f = svc.config_store.path.parent / "ntfy-setup.json"
    f.write_text(json.dumps(d), encoding="utf-8")
    return f


def test_the_page_takes_the_address_over_without_new_tokens(client, svc):  # noqa: F811
    from foundry_router import provider_keys
    from foundry_router.ui.alerts_routes import CLIENT_TOKEN, _dir, client_place, phone_link
    left(svc, HOME)                                                 # (as v0.181.407 wrote it)
    assert client.post("/admin/api/alerts/ntfy").status_code == 200
    assert client.post("/admin/api/alerts/arrived", json={"way": "phone", "yes": True}).status_code == 200
    f = left(svc, AWAYS)
    n = client.get(URL).json()["ntfy"]
    assert n["found_change"] and n["found_outside"] == OUT
    r = client.post("/admin/api/alerts/ntfy")
    assert r.status_code == 200 and not f.exists()
    (w,) = svc.config_store.config.alerts.ways
    assert (w.webhook_url, w.webhook_token, w.outside_url) == ("http://192.0.2.10:8090/foundry-abc", "tk_router_1", OUT)
    assert provider_keys.read(_dir(svc))[CLIENT_TOKEN] == "tk_client_1" and svc.alerts.token_fits(w)
    assert client_place(svc, {"on": True}) == {"url": w.webhook_url, "token": "tk_client_1"}
    assert phone_link(svc, "phone") == "ntfy://ntfy.example.com/foundry-abc?display=Foundry"
    d = r.json()
    assert d["ntfy"]["proxy_header"] == "X-Foundry-abc" and not d["ntfy"]["found"]
    assert d["settings"]["ways"][0]["connected"] is None            # say again whether it arrives
    left(svc, {**AWAYS, "outside": "", "proxy_header": ""})
    assert client.post("/admin/api/alerts/ntfy").status_code == 200
    (w,) = svc.config_store.config.alerts.ways
    assert w.outside_url == "" and w.webhook_token == "tk_router_1"
    assert phone_link(svc, "phone").startswith("ntfy://192.0.2.10:8090/")


def test_an_address_for_a_place_that_is_gone_is_not_taken(client, svc):  # noqa: F811
    f = left(svc, AWAYS)
    r = client.post("/admin/api/alerts/ntfy")
    assert r.status_code == 409 and "--again" in r.json()["error"] and f.exists()
    assert svc.config_store.config.alerts.ways == []


@pytest.mark.parametrize("change", [{"outside": "http://ntfy.example.com"}, {"proxy_header": "X: y;"}, {"client_token": "x"},
                                    {"topic": ""}])
def test_a_setup_file_that_does_not_fit_is_not_offered(client, svc, change):  # noqa: F811
    left(svc, {**AWAYS, **change})
    assert client.get(URL).json()["ntfy"]["found"] is False


def test_it_is_set_on_the_page_and_the_token_stays(client, svc):    # noqa: F811
    left(svc, HOME)
    client.post("/admin/api/alerts/ntfy")
    way = {"name": "phone", "kind": "ntfy", "webhook_url": "http://192.0.2.10:8090/foundry-abc"}
    r = client.put(URL, json={"ways": [{**way, "outside_url": OUT + "/"}]})
    assert r.status_code == 200 and r.json()["type_again"] == []
    (w,) = svc.config_store.config.alerts.ways
    assert (w.outside_url, w.webhook_token) == (OUT, "tk_router_1")
    assert client.put(URL, json={"ways": [way]}).status_code == 200  # an older page does not know it
    assert svc.config_store.config.alerts.ways[0].outside_url == OUT
    assert client.put(URL, json={"ways": [{**way, "outside_url": "http://x.example.com"}]}).status_code == 400
    assert client.put(URL, json={"ways": [{**way, "outside_url": ""}]}).status_code == 200
    assert svc.config_store.config.alerts.ways[0].outside_url == ""


def test_with_the_owner_seat_on_only_the_owner_changes_it(client, svc):  # noqa: F811
    left(svc, HOME)
    client.post("/admin/api/alerts/ntfy")
    left(svc, AWAYS)
    svc.alerts._put("ntfy", {**svc.alerts._get("ntfy"), "proxy_header": "X-Foundry-abc"})
    svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(enabled=True))
    d = client.get(URL).json()
    assert d["may"] is False and "proxy_header" not in d["ntfy"]
    assert client.post("/admin/api/alerts/ntfy").status_code == 403
    way = {"name": "phone", "kind": "ntfy", "webhook_url": "http://192.0.2.10:8090/foundry-abc"}
    assert client.put(URL, json={"ways": [{**way, "outside_url": OUT}]}).status_code == 403
    from foundry_router.usage_stop import UsageLimitRefused
    with pytest.raises(UsageLimitRefused):
        svc.config_store.save(lambda raw: raw["alerts"]["ways"][0].update(outside_url=OUT))


# --------------------------------------------------------------------------- the page

def shown(tmp_path, w=None, n=None, found=None):
    t = (Path(__file__).resolve().parents[1] / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    code = t[t.index("const AL_KINDS"):t.index("function alertSettingsCard(")]
    w = {"name": "phone", "kind": "ntfy", "webhook_url": "http://192.0.2.10:8090/foundry-abc", **(w or {})}
    n = {"way": "phone", "phone_user": "phone", "proxy_header": "", "outside": "", **(n or {}), **(found or {})}
    d = {"ntfy": n, "may": True, "settings": {"ways": [w]}, "classes": [], "client": {}}
    f = tmp_path / "p.js"
    f.write_text("const esc = s => String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');\n"
                 f"let _alWays = [{json.dumps(w)}], _alAsk = new Set();\n"
                 f"{code}\nconsole.log(alertWaysCard({json.dumps(d)}));", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


@node
def test_the_page_without_an_outside_address(tmp_path):
    p = shown(tmp_path)
    assert "server <code>http://192.0.2.10:8090</code>" in p and "opened nothing to the internet." in p
    assert "WebSocket not supported" in p and "no slash at the end" in p
    assert "--outside https://ntfy.example.com" in p and "does not know" not in p and "proxy_set_header" not in p
    assert "forward to <code>192.0.2.10</code>, port <code>8090</code>" in p and "do not forward port" in p


@node
def test_the_page_with_one(tmp_path):
    p = shown(tmp_path, {"outside_url": OUT}, {"outside": OUT, "proxy_header": "X-Foundry-abc"})
    assert f"server <code>{OUT}</code>" in p and "opened nothing to the internet" not in p
    assert "proxy_set_header X-Foundry-abc $realip_remote_addr;" in p and "does not know" not in p
    p = shown(tmp_path, {"outside_url": OUT})
    assert "ntfy itself does not know this address yet" in p and f"ntfy.sh --outside {OUT}</code>" in p
    p = shown(tmp_path, {}, {"outside": OUT, "proxy_header": "X-Foundry-abc"})
    assert "still has the address" in p and "--no-outside" in p and "opened nothing" not in p
    # somebody else's ntfy: no word about a script it was not made with
    p = shown(tmp_path, {"outside_url": OUT}, {"way": "other"})
    assert "install/ntfy.sh" not in p and f"<code>{OUT}</code>" in p


@node
def test_the_page_offers_to_take_a_change_over(tmp_path):
    p = shown(tmp_path, found={"found": True, "found_change": True, "found_url": "http://x", "found_outside": OUT})
    assert "Take it over" in p and OUT in p and "Connect it" not in p and "opened nothing" not in p
    assert "no address from outside any more" in shown(tmp_path, found={"found": True, "found_change": True})
    assert "Connect it" in shown(tmp_path, found={"found": True, "found_url": "http://x"})


def test_the_script_and_the_page_show_the_same_text_for_the_proxy():
    root = Path(__file__).resolve().parents[1]
    sh = (root / "install/ntfy.sh").read_text(encoding="utf-8")
    page = (root / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")

    def block(t, name):
        return t[t.index("location / {"):].split("\n}")[0].replace("\\$", "$").replace(name, "NAME")
    assert block(sh, "$HEADER") == block(page, "${n.proxy_header}") and "NAME $realip_remote_addr;" in block(sh, "$HEADER")


@pytest.mark.parametrize("f", ["install/ntfy.sh", "install/router-update.sh", "install/router.sh", "foundry_router/self_update.py",
                               "foundry_router/ui/static/update.js", "docs/ROUTER_UPDATE.md", "docs/INSTALL_ROUTER.md",
                               "docs/CONTROL_CENTER.md"])
def test_no_command_for_the_routers_machine_needs_sudo(f):
    t = (Path(__file__).resolve().parents[1] / f).read_text(encoding="utf-8")
    assert "sudo bash" not in t and "sudo " not in t
