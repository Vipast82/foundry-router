"""The Foundry Client tells the owner when the router does not answer (router_watch.py)."""
import copy
import json

import pytest

from foundry_client import config, router_watch as RW, secrets
from foundry_platform.mailer import MailError

MAIL = {"mail": True, "server": "smtp.example.com", "user": "me", "sender": "router@example.com",
        "to": "me@example.com"}
URL, TOKEN = "http://192.0.2.10:8090/topic-one", "tk_madeup"


class Link:
    def __init__(self):
        self.up, self.asked = True, 0

    def poll(self):
        self.asked += 1
        return {"reachable": self.up}

    def snapshot(self):
        return {"reachable": self.up}


class World:
    """A clock, a router that is up or down, and places that take a message or not."""

    def __init__(self, tmp, monkeypatch):
        self.now, self.link, self.tmp = 1_000_000.0, Link(), tmp
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.store, self.kind = {}, "keyring"
        monkeypatch.setattr(secrets, "get", lambda n: self.store.get(n))
        monkeypatch.setattr(secrets, "set_secret", lambda n, v: self.store.update({n: v}))
        monkeypatch.setattr(secrets, "store_in_use", lambda: self.kind)
        self.sent, self.broken, self.alerts = [], set(), {}
        self.start()

    def start(self):
        def put(way, title, body, **more):
            if way in self.broken:
                raise MailError("connection", "no") if way == "mail" else OSError("no")
            self.sent.append((way, title, body, more))
        self.w = RW.RouterWatch(
            lambda: self.cfg, self.link, lambda: str(self.tmp), lambda: self.now,
            alert=lambda k, t, l="": self.alerts.update({k: t}),
            clear_alert=lambda k: self.alerts.pop(k, None),
            notify=lambda title, text: put("pc", title, text) is None,
            post=lambda url, title, body, token, tag: put("ntfy", title, body, url=url, token=token),
            mail=lambda **k: put("mail", k["subject"], k["body"], mail=k))

    def go(self, minutes, up=None):
        if up is not None:
            self.link.up = up
        for _ in range(int(minutes * 2)):
            self.now += 30
            self.w.tick()

    def mail(self, **more):
        self.cfg["router_down"].update(MAIL, **more)
        self.w.set_password("made-up-pw")

    def ways(self):
        return [(s[0], "back" in s[1]) for s in self.sent]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_ntfy_hears_it_after_ten_minutes_once_and_that_it_is_back(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.go(5)
    world.go(9, up=False)
    assert world.sent == []
    asked = world.link.asked
    world.go(120)
    assert world.ways() == [("ntfy", False)] and world.link.asked == asked + 1
    assert world.sent[0][3] == {"url": URL, "token": TOKEN} and "router_down" in world.alerts
    world.go(30, up=True)
    assert world.ways() == [("ntfy", False), ("ntfy", True)] and world.alerts == {}
    world.go(12, up=False)                                    # the next time counts anew
    assert world.ways()[-1] == ("ntfy", False) and len(world.sent) == 3


def test_a_short_silence_is_told_to_nobody(world):
    world.w.take({"url": URL, "token": TOKEN})
    for _ in range(5):
        world.go(8, up=False)
        world.go(1, up=True)
    assert world.sent == []


def test_an_answer_to_the_second_question_ends_it(world, monkeypatch):
    world.w.take({"url": URL, "token": TOKEN})
    monkeypatch.setattr(world.link, "poll", lambda: {"reachable": True})
    world.go(30, up=False)
    assert world.sent == []


def test_order_is_ntfy_then_mail_then_this_pc(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.mail()
    world.broken = {"ntfy"}
    world.go(11, up=False)
    assert world.ways() == [("mail", False)]
    world.go(60)
    assert len(world.sent) == 1
    world.broken = set()                                      # ntfy is back with the router
    world.go(2, up=True)
    assert sorted(world.ways()[1:]) == [("mail", True), ("ntfy", True)]


def test_a_notification_here_does_not_end_the_tries_outside(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.mail()
    world.broken = {"ntfy", "mail"}
    world.go(30, up=False)
    assert world.ways() == [("pc", False)]
    world.broken = {"ntfy"}
    world.go(60)
    assert world.ways() == [("pc", False), ("mail", False)]


def test_without_any_place_only_this_pc_says_it_once(world):
    world.go(200, up=False)
    assert world.ways() == [("pc", False)]
    world.go(100, up=True)
    assert world.ways() == [("pc", False), ("pc", True)]


def test_a_pc_that_slept_counts_from_its_waking(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.go(2, up=False)
    world.now += 8 * 3600
    world.go(9)
    assert world.sent == []
    world.go(2)
    assert world.ways() == [("ntfy", False)]


def test_a_restarted_client_tells_nothing_twice(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.go(11, up=False)
    world.start()
    world.go(60)
    assert world.ways() == [("ntfy", False)]
    world.start()                                             # it was off while the router came back
    world.go(1, up=True)
    assert world.ways() == [("ntfy", False), ("ntfy", True)]
    world.start()
    world.go(5)
    assert len(world.sent) == 2


def test_a_mail_says_only_that_and_never_more_than_allowed(world):
    world.mail(max_per_hour=2, minutes=2)
    for _ in range(6):
        world.go(3, up=False)
        world.go(1, up=True)
    mails = [s for s in world.sent if s[0] == "mail"]
    assert len(mails) == 2
    m = mails[0][3]["mail"]
    assert (m["server"], m["port"], m["security"], m["password"]) == ("smtp.example.com", 465, "tls",
                                                                      "made-up-pw")
    text = m["subject"] + m["body"]
    assert "192.0.2" not in text and "11435" not in text and "http" not in text and "made-up" not in text


def test_no_mail_where_secrets_are_kept_in_a_file(world):
    world.mail()
    world.kind = "file"
    assert world.w.mail_ready() == RW.NO_STORE and world.w.view()["mail_offered"] is False
    with pytest.raises(ValueError):
        world.w.set_password("x")
    world.go(11, up=False)
    assert world.ways() == [("pc", False)]


def test_the_password_goes_to_no_other_server(world):
    world.mail()
    assert world.w.mail_ready() == ""
    world.cfg["router_down"]["server"] = "smtp.example.net"
    assert "again" in world.w.mail_ready()
    assert [r["ok"] for r in world.w.test() if r["way"] == "mail"] == [False]
    world.w.set_password("another")
    assert world.w.mail_ready() == ""


def test_a_slot_and_a_client_that_is_switched_off_tell_nothing(world):
    world.w.take({"url": URL, "token": TOKEN})
    world.cfg["lane"]["enabled"] = True
    world.go(60, up=False)
    world.cfg["lane"]["enabled"], world.cfg["router_down"]["enabled"] = False, False
    world.go(60)
    assert world.sent == [] and world.w.beat()["on"] is False


def test_the_place_the_router_hands_over(world):
    w = world.w
    assert w.beat()["have"] == ""
    w.take({"url": "http://192.0.2.10/a?b=c", "token": TOKEN})            # not an ntfy topic
    w.take({"url": URL, "token": "two\nlines"})
    assert not w.view()["ntfy"]
    w.take({"url": URL, "token": TOKEN})
    assert w.beat()["have"] == RW.place_mark(URL, TOKEN) and w.view()["ntfy"]
    kept = (world.tmp / "router-watch.json").read_text()
    assert TOKEN not in kept and json.loads(kept)["ntfy"] == URL
    w.take(None)                                                          # an older router
    w.take({"same": True})
    assert w.view()["ntfy"]
    w.take({})
    assert not w.view()["ntfy"] and not world.store[RW.TOKEN]


@pytest.mark.parametrize("bad", [{"minutes": 1}, {"port": 0}, {"security": "none"}, {"mail": True},
                                 {**MAIL, "to": "a@example.com, b@example.com"},
                                 {**MAIL, "server": "https://smtp.example.com"}, {"user": "a\nb"}])
def test_bad_settings_are_named(bad):
    assert RW.validate({**config.DEFAULTS["router_down"], **bad})
    assert not RW.validate(config.DEFAULTS["router_down"]) and not RW.validate(
        {**config.DEFAULTS["router_down"], **MAIL})


def test_ntfy_follows_no_redirect_and_its_error_holds_no_token():
    import http.server
    import threading
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.headers["Authorization"], self.headers["Title"],
                        self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200 if self.path == "/ok" else 307)
            self.send_header("Location", "/ok")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        RW.post(base + "/ok", "T", "B", TOKEN, "bell")
        assert got == [("/ok", f"Bearer {TOKEN}", "T", b"B")]
        with pytest.raises(OSError) as e:
            RW.post(base + "/away", "T", "B", TOKEN, "bell")
        assert len(got) == 2 and "307" in str(e.value) and TOKEN not in str(e.value)
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_page_can_test_it_and_type_the_password(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from foundry_client import api
    from foundry_client.manager import Manager
    store = {}
    monkeypatch.setattr(secrets, "get", lambda n: store.get(n))
    monkeypatch.setattr(secrets, "set_secret", lambda n, v: store.update({n: v}))
    monkeypatch.setattr(secrets, "store_in_use", lambda: "file")
    c = copy.deepcopy(config.DEFAULTS)
    c["client"]["state_dir"] = str(tmp_path / "state")
    m = Manager(c, popen=lambda *a, **k: None)
    tc = TestClient(api.create_app(m, "t" * 40, cfg_path=tmp_path / "client.toml"),
                    base_url="http://127.0.0.1", headers={"X-Client-Token": "t" * 40})
    assert RW.PASSWORD not in tc.get("/api/secrets").json()["secrets"]
    r = tc.put(f"/api/secrets/{RW.PASSWORD}", json={"value": "made-up-pw"})
    assert r.status_code == 400 and "credential store" in r.text and store == {}
    monkeypatch.setattr(secrets, "store_in_use", lambda: "keyring")
    assert RW.PASSWORD in tc.get("/api/secrets").json()["secrets"]
    assert tc.put(f"/api/secrets/{RW.PASSWORD}", json={"value": "made-up-pw"}).status_code == 200
    seen = []
    m.notify = lambda title, text: seen.append(title) or True
    ways = {w["way"]: w for w in tc.post("/api/router-down/test").json()["ways"]}
    assert ways["pc"]["ok"] and not ways["ntfy"]["ok"] and "mail" not in ways and len(seen) == 1
    v = tc.get("/api/router-down").json()
    assert v["on"] and v["password_set"] and "made-up-pw" not in json.dumps(v)


def test_who_took_it_is_back_does_not_hear_it_again(world):
    """The mail server took "down" and refuses "back": the phone hears "back" once."""
    world.w.take({"url": URL, "token": TOKEN})
    world.mail()
    world.broken = {"ntfy"}
    world.go(15, up=False)
    assert world.ways() == [("mail", False)]
    world.broken = {"mail"}
    world.go(300, up=True)
    assert world.ways() == [("mail", False), ("ntfy", True)] and "down_since" not in world.w.state


def test_a_store_that_refuses_the_token_does_not_stop_the_relay():
    from types import SimpleNamespace

    from foundry_client.relay import Relay

    def refuse(*a):
        raise OSError("no")
    r = Relay.__new__(Relay)
    r.mgr = SimpleNamespace(router_watch=SimpleNamespace(take=refuse, beat=refuse))
    r.log, r.clock, said = (lambda s: said.append(s)), (lambda: 1.0), []
    r.beat_payload, r._post = (lambda: r._router_watch()), (lambda path, body: {"compat": "ok", "alert_place": {}})
    assert r.heartbeat()["compat"] == "ok" and len(said) == 2
