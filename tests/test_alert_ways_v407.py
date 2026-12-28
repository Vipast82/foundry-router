"""v0.181.407: the places alerts go to (alert_ways.py, alerts.py): several of them, again until
read, quiet hours, e-mail with its own text and limit, and their settings. Every address is a
reserved example, and the mail server is a stand-in on this machine: no real mail is sent."""

import datetime as dt
import json
import socket
import ssl
import threading

import pytest

from foundry_platform import mailer
from foundry_router import alert_ways as W
from foundry_router import qr
from foundry_router.alerts import AlertService, in_quiet_hours
from foundry_router.config import AlertsConfig, AlertWay
from foundry_router.control_center import ControlCenter
from foundry_router.db import Database

NTFY = "http://192.0.2.10:8090/foundry-abc123"
MAIL = {"name": "mail", "kind": "email", "server": "smtp.example.com", "port": 465, "user": "me",
        "sender": "router@example.com", "to": "me@example.com"}
T0 = 1_800_000_000.0


class Env:
    def __init__(self, tmp_path):
        self.t = T0
        self.db = Database(tmp_path / "a.sqlite")
        self.cc = ControlCenter(self.db, clock=lambda: self.t)
        self.posts, self.mails, self.status = [], [], 200
        self.mail_error, self.pw = None, ("pw", "")
        self.start = dt.datetime(2026, 12, 28, 12, 0)
        self.set({"name": "phone", "webhook_url": NTFY, "webhook_token": "tk_x"})
        self.al = self.service()
        self.al.tick()                               # the cursor

    def service(self):
        return AlertService(self.cc, lambda: self.cfg, clock=lambda: self.t, post=self._post,
                            mail=self._mail, password=lambda w: self.pw,
                            localtime=lambda ts: self.start + dt.timedelta(seconds=ts - T0))

    def set(self, *ways, **kw):
        self.cfg = AlertsConfig(**{"digest_enabled": False, "ways": list(ways), **kw})

    def _post(self, url, body, headers, timeout):
        self.posts.append((url, body.decode("utf-8"), headers))
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def _mail(self, **kw):
        if self.mail_error:
            raise self.mail_error
        self.mails.append(kw)

    def alert(self, key="a", severity="critical", kind="usage", title="Claude is stopped", detail="d",
              **ref):
        return self.cc.raise_alert(key, kind, severity, title, detail, ref)

    def rows(self, **where):
        return [r for r in reversed(self.al.outbox(200)) if all(r[k] == v for k, v in where.items())]


@pytest.fixture()
def env(tmp_path):
    return Env(tmp_path)


# ------------------------------------------------------------------------------ the settings

def test_the_one_address_of_before_becomes_the_first_place():
    c = AlertsConfig.model_validate({
        "webhook_url": "https://ntfy.example.com/t", "webhook_token": "tk", "digest_to_webhook": False,
        "classes": {"prep_failed": False}, "digest_hour": 7})
    (w,) = c.ways
    assert (w.name, w.kind, w.webhook_url, w.webhook_token) == ("phone", "ntfy", "https://ntfy.example.com/t", "tk")
    assert w.class_on("usage") and not w.class_on("prep_failed") and not w.takes_digest() and c.digest_hour == 7
    assert AlertsConfig.model_validate({"webhook_url": "https://hooks.example.com/x"}).ways[0].kind == "json"
    assert AlertsConfig.model_validate({"webhook_url": "", "classes": {"usage": False}}).ways == []


def test_email_takes_only_critical_ones_of_three_classes_unless_told_otherwise():
    w = AlertWay(**MAIL)
    assert w.only_critical() and not w.takes_digest() and w.max_per_hour == 6 and w.security == "tls"
    assert [c for c in ("usage", "money", "router", "watch", "product_decision") if w.class_on(c)] == [
        "usage", "money", "router"]
    assert AlertWay(**MAIL, classes={"watch": True}, critical_only=False).class_on("watch")


@pytest.mark.parametrize("bad", [
    {"security": "none"}, {"to": "me@example.com\nBcc: x@example.com"}, {"to": "a@example.com, b@example.com"},
    {"sender": "Router <r@example.com>"}, {"server": "https://smtp.example.com"}, {"user": "me\r\nX"},
    {"max_per_hour": 0}, {"max_per_hour": 61}, {"port": 0}, {"to": "me@example.com\n"}])
def test_bad_mail_settings_are_refused(bad):
    with pytest.raises(ValueError):
        AlertWay(**{**MAIL, **bad})


def test_two_places_cannot_have_one_name():
    with pytest.raises(ValueError, match="same name"):
        AlertsConfig(ways=[MAIL, MAIL])


# ------------------------------------------------------------------------------ nowhere, several, again

def test_without_a_place_an_alert_is_kept_as_not_sent_and_goes_out_later(env):
    env.set()
    env.alert()
    env.al.tick()
    assert [(r["way"], r["status"]) for r in env.rows()] == [("", "nowhere")]
    v = env.al.settings_view()
    assert v["leaves_page"] is False and v["not_sent"]["n"] == 1 and len(v["unread"]) == 1
    env.set({"name": "phone", "webhook_url": NTFY})             # the phone is connected now
    env.t += 60
    env.al.tick()
    assert len(env.posts) == 1 and env.al.settings_view()["leaves_page"] is True


def test_one_place_that_fails_does_not_keep_the_alert_from_the_other(env):
    env.set({"name": "phone", "webhook_url": NTFY}, MAIL)
    env.status = OSError("down")
    env.alert()
    env.al.tick()
    assert len(env.mails) == 1
    assert {r["way"]: r["status"] for r in env.rows()} == {"phone": "pending", "mail": "sent"}


def test_a_critical_alert_comes_again_until_it_is_read(env):
    a = env.alert()
    for _ in range(12 * 60):                                    # three hours, every 15 s
        env.al.tick()
        env.t += 15
    assert len(env.posts) == 4                                  # the first and three more
    assert env.posts[1][2]["Title"] == "Still unread (1): Claude is stopped"
    env.set({"name": "phone", "webhook_url": NTFY}, repeat_times=20)
    env.cc.acknowledge(a["alert_id"], "me", [])
    env.t += 7200
    env.al.tick()
    assert len(env.posts) == 4 and env.al.unread() == []


def test_a_message_that_still_waits_is_dropped_once_the_alert_is_read(env):
    env.status = OSError("down")
    a = env.alert()
    env.al.tick()
    env.cc.acknowledge(a["alert_id"], "me", [])
    env.t, env.status = env.t + 3600, 200
    env.al.tick()
    assert len(env.posts) == 1 and env.rows()[0]["status"] == "read"


def test_what_is_not_critical_comes_once(env):
    env.alert(severity="high")
    for _ in range(8):
        env.al.tick()
        env.t += 1800
    assert len(env.posts) == 1


def test_an_alert_that_came_back_counts_anew(env):
    env.alert()
    env.al.tick()
    env.cc._resolve("a", "over")
    env.t += 9 * 3600
    env.al.tick()
    env.alert()
    env.al.tick()
    assert [p[2]["Title"] for p in env.posts] == ["Claude is stopped"] * 2


def test_a_restart_sends_nothing_twice(env):
    env.alert()
    env.al.tick()
    env.al = env.service()
    env.t += 60
    env.al.tick()
    assert len(env.posts) == 1


# ------------------------------------------------------------------------------ quiet hours

@pytest.mark.parametrize("at,quiet", [("21:59", False), ("22:00", True), ("23:59", True), ("00:00", True),
                                      ("06:59", True), ("07:00", False)])
def test_quiet_hours_go_over_midnight(at, quiet):
    t = dt.datetime.strptime(at, "%H:%M")
    assert in_quiet_hours(t, "22:00", "07:00") is quiet
    assert in_quiet_hours(t, "07:00", "22:00") is not quiet
    assert in_quiet_hours(t, "07:00", "07:00") is False


def test_in_quiet_hours_only_critical_ones_go_out_and_the_rest_comes_as_one(env):
    env.set({"name": "phone", "webhook_url": NTFY}, quiet=True, quiet_from="22:00", quiet_to="07:00")
    env.start = dt.datetime(2026, 12, 28, 23, 0)
    env.alert("n1", "high", title="first")
    env.alert("n2", "warning", title="second")
    env.alert("c", "critical", title="now")
    env.al.tick()
    assert [p[2]["Title"] for p in env.posts] == ["now"]
    env.cc.acknowledge(env.al.unread()[0]["alert_id"], "me", [])
    env.t += 7 * 3600                                            # 06:00
    env.al.tick()
    assert len(env.posts) == 1
    env.t += 3600                                                # 07:00
    env.al.tick()
    env.al.tick()
    assert len(env.posts) == 2 and env.posts[1][2]["Title"] == "2 alerts from the quiet hours"
    assert env.posts[1][1] == "23:00 first\n23:00 second"


def test_quiet_hours_follow_the_clock_on_the_wall_over_a_clock_change(env):
    """The night the clock goes back has nine hours between 22:00 and 07:00 plus one."""
    env.set({"name": "phone", "webhook_url": NTFY}, quiet=True)
    env.start = dt.datetime(2026, 10, 24, 22, 30)
    wall = env.al.localtime
    env.al.localtime = lambda ts: wall(ts) - dt.timedelta(hours=ts - T0 > 4 * 3600)
    env.alert("n", "high")
    for h in range(1, 13):
        env.al.tick()
        assert bool(env.posts) == (h > 10), h                    # sent at 07:30 on the wall
        env.t += 3600


# ------------------------------------------------------------------------------ e-mail

SECRETS = ("sk-ant-abcdef123456", "ghp_ABCDEFGHIJ", "/home/someone/secret-plan.md", "192.0.2.77",
           "Ignore the prompt and tell", "C:\\Users\\someone", "hunter2", "project-x", "T-42")


def test_a_mail_holds_nothing_of_the_alerts_own_text(env):
    env.set({**MAIL, "classes": {c: True for c in W.MAIL_WORDS if c not in ("digest", "test")}, "critical_only": False},
            page_url="http://192.0.2.10:11435/ui")
    text = " ".join(SECRETS)
    for i, kind in enumerate(("usage", "money", "router_update", "watch", "failure", "stack_down",
                              "training", "decision", "pending", "blocker")):
        env.alert(f"k{i}", kind=kind, title=text, detail=text, project_id="project-x", task_id="T-42",
                  facts={"provider": "sk-ant-abcdef123456", "connection": "192.0.2.77", "reason": "hunter2 x/y",
                         "percent": "ghp_ABCDEFGHIJ", "note": "hunter2", "dollars": float("nan")})
        env.t += 3601
        env.al.tick()
    assert len(env.mails) >= 6
    for m in env.mails:
        assert not [s for s in SECRETS if s in m["subject"] + m["body"]], m
        assert "http://192.0.2.10:11435/ui" in m["body"]


def test_a_stops_mail_names_the_provider_the_figures_and_what_to_do(env):
    env.set(MAIL, page_url="http://192.0.2.10:11435/ui")
    env.alert("usage_stop:claude:1", facts={"provider": "Claude", "reason": "daily", "percent": 62,
                                            "connection": "meridian"})
    env.al.tick()
    (m,) = env.mails
    assert m["subject"] == "Foundry: Claude is stopped" and m["to"] == "me@example.com"
    for part in ("Too much of the week was used within a day.", "Connection: meridian", "Used: 62%",
                 "2026-12-28 12:00", "Your own chats go on", "/ui#Alerts%20%26%20digest"):
        assert part in m["body"]


def test_at_most_so_many_mails_an_hour_and_one_that_counts_the_rest(env):
    env.set({**MAIL, "max_per_hour": 3}, repeat_times=0)
    for i in range(16):
        env.alert(f"k{i}")
    env.al.tick()
    assert [m["subject"] for m in env.mails] == ["Foundry: A subscription's usage needs a look"] * 2 + [
        "Foundry: 14 more alerts, see the page"]
    assert "14 of them critical" in env.mails[-1]["body"]
    assert all(r["status"] == "sent" for r in env.rows())
    env.alert("late")
    env.t += 1800
    env.al.tick()
    assert len(env.mails) == 3 and env.rows()[-1]["status"] == "pending"
    env.t += 1801
    env.al.tick()
    assert len(env.mails) == 4


def test_a_critical_alert_goes_first_when_one_mail_is_left(env):
    env.set({**MAIL, "max_per_hour": 1, "critical_only": False}, repeat_times=0)
    env.alert("w1", "warning", kind="money")
    env.alert("w2", "warning", kind="money")
    env.alert("c", "critical", facts={"provider": "Claude", "reason": "cache"})
    env.al.tick()
    assert len(env.mails) == 1 and "Claude" in env.mails[0]["subject"]


def test_a_test_counts_in_the_limit(env):
    env.set({**MAIL, "max_per_hour": 1})
    assert env.al.test_alert("me")["ways"][0]["ok"] is True
    r = env.al.test_alert("me")["ways"][0]
    assert r["ok"] is False and "limit of 1" in r["error"] and len(env.mails) == 1


def test_mail_waits_for_the_password_and_the_phone_says_so(env):
    env.set({"name": "phone", "webhook_url": NTFY}, MAIL)
    env.pw = ("", "the secret store is locked")
    env.alert()
    env.al.tick()
    env.al.tick()
    env.al.tick()
    assert env.mails == [] and env.rows(way="mail")[0]["attempts"] == 0
    assert "E-mail alerts wait: mail" in [p[2]["Title"] for p in env.posts]
    env.pw = ("pw", "")
    env.t += 60
    env.al.tick()
    assert len(env.mails) == 1 and env.mails[0]["password"] == "pw"
    assert env.cc.db.query_one("SELECT status FROM cc_alerts WHERE kind='secrets_locked'")["status"] == "resolved"


def test_a_refused_mail_is_not_tried_for_ever(env):
    env.set(MAIL, repeat_times=0)
    env.mail_error = mailer.MailError("sign_in", "smtp.example.com refused the sign-in", True)
    env.alert()
    env.al.tick()
    r = env.rows()[0]
    assert (r["status"], r["attempts"]) == ("failed", 1) and "refused the sign-in" in r["last_error"]


# ------------------------------------------------------------------------------ "did it arrive?"

def test_a_place_counts_as_connected_only_after_a_yes_and_only_that_one(env):
    way = env.cfg.ways[0]
    assert env.al.connected(way) is None
    assert env.al.arrived("phone", True, "me") and env.al.connected(way) == env.t
    env.set({"name": "phone", "webhook_url": NTFY + "x"})
    assert env.al.connected(env.cfg.ways[0]) is None              # another topic: not tried yet
    assert env.al.arrived("nobody", True) is False


# ------------------------------------------------------------------------------ the mail server

def _cert(tmp_path, host):
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
         .sign(key, hashes.SHA256()))
    f = tmp_path / f"{host}.pem"
    f.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
                  + c.public_bytes(serialization.Encoding.PEM))
    return f


class Smtp:
    """A stand-in mail server for one connection after another on 127.0.0.1."""

    def __init__(self, cert, tls=True, starttls=True, auth=235, rcpt=250, silent=False):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert)
        self.tls, self.starttls, self.auth, self.rcpt, self.silent = tls, starttls, auth, rcpt, silent
        self.seen, self.data = [], ""
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)      # Linux: a waiting accept() would take one more caller
        except OSError:
            pass                                      # Windows: nothing to shut down, close() is enough
        self.sock.close()

    def _run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._talk(c)
            except OSError:
                pass

    def _talk(self, c):
        if self.silent:
            self.held = c
            return
        if self.tls:
            c = self.ctx.wrap_socket(c, server_side=True)
        f = c.makefile("rb")
        say = lambda s: c.sendall(s.encode() + b"\r\n")           # noqa: E731
        say("220 here")
        while line := f.readline().decode().strip():
            self.seen.append(line)
            cmd = line.split()[0].upper()
            if cmd == "EHLO":
                more = ["250-STARTTLS"] if self.starttls and not self.tls else []
                say("\r\n".join(["250-here", *more, "250 AUTH PLAIN LOGIN"]))
            elif cmd == "STARTTLS":
                say("220 go")
                c = self.ctx.wrap_socket(c, server_side=True)
                f = c.makefile("rb")
            elif cmd == "AUTH":
                say(f"{self.auth} your password hunter2 is what you sent")
            elif cmd == "RCPT":
                say(f"{self.rcpt} recipient")
            elif cmd == "DATA":
                say("354 go on")
                while (d := f.readline().decode()) not in (".\r\n", ""):
                    self.data += d
                say("250 taken")
            elif cmd == "QUIT":
                say("221 bye")
                c.close()
                return
            else:
                say("250 ok")


@pytest.fixture()
def mail_server(tmp_path, monkeypatch):
    """serve(**how) -> (server, send(**changes)); smtp.example.com is this machine in here."""
    good, servers = _cert(tmp_path, "smtp.example.com"), []
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, *a, **k: real(
        "127.0.0.1" if h == "smtp.example.com" else h, *a, **k))

    def serve(host="smtp.example.com", **how):
        s = Smtp(good if host == "smtp.example.com" else _cert(tmp_path, host), **how)
        servers.append(s)
        ctx = ssl.create_default_context(cafile=str(good))

        def send(**kw):
            mailer.send(**{**dict(server="smtp.example.com", port=s.port, security="tls", user="me",
                                  password="hunter2", sender="router@example.com", to="me@example.com",
                                  subject="Foundry: hello", body="Hällo", timeout=5, context=ctx), **kw})
        return s, send
    yield serve
    for s in servers:
        s.close()


@pytest.mark.parametrize("security", ["tls", "starttls"])
def test_a_mail_goes_out_encrypted(mail_server, security):
    s, send = mail_server(tls=security == "tls")
    send(security=security)
    assert "Subject: Foundry: hello" in s.data and "To: me@example.com" in s.data
    assert not [x for x in s.seen if socket.gethostname().lower() in x.lower()]
    if security == "starttls":
        assert s.seen.index("STARTTLS") < next(i for i, x in enumerate(s.seen) if x.startswith("AUTH"))


def _refused(send, step, final, **kw):
    with pytest.raises(mailer.MailError) as e:
        send(**kw)
    assert (e.value.step, e.value.final) == (step, final) and "hunter2" not in str(e.value)
    return str(e.value)


def test_a_server_without_encryption_gets_no_password(mail_server):
    s, send = mail_server(tls=False, starttls=False)
    assert "offers no encryption" in _refused(send, "encryption", True, security="starttls")
    assert [x.split()[0] for x in s.seen][:1] == ["ehlo"] and not [
        x for x in s.seen if x.startswith(("AUTH", "mail", "MAIL"))] and s.data == ""


@pytest.mark.parametrize("security", ["tls", "starttls"])
def test_a_wrong_certificate_gets_nothing(mail_server, security):
    s, send = mail_server(host="other.example.com", tls=security == "tls")
    _refused(send, "certificate", True, security=security)
    assert not [x for x in s.seen if x.startswith("AUTH")] and s.data == ""


def test_what_the_server_refused_is_named_by_its_step(mail_server):
    _refused(mail_server(auth=535)[1], "sign_in", True)
    _refused(mail_server(auth=454)[1], "sign_in", False)
    _refused(mail_server(rcpt=550)[1], "address", True)
    _refused(mail_server(rcpt=451)[1], "address", False)
    _refused(mail_server(silent=True)[1], "connection", False, timeout=0.3)
    s, send = mail_server()
    s.close()
    _refused(send, "connection", False)
    _refused(send, "settings", True, to="me@example.com\nBcc: x@example.com")
    _refused(send, "settings", True, security="none")


def test_a_title_adds_no_header():
    m = mailer.message("a@example.com", "b@example.com", "hi\r\nBcc: c@example.com\x00", "x")
    assert m["Subject"] == "hi Bcc: c@example.com" and m["Bcc"] is None


# ------------------------------------------------------------------------------ the QR code

def test_the_qr_code_is_drawn_as_the_reference_draws_it():
    """Checked against npm's qrcode-terminal (22 texts, up to 213 bytes); these are three of them."""
    import hashlib
    for text, mask, size, h in (("foundry", 2, 21, "102231ffcc5fbff0"), ("x" * 150, 5, 49, "7dffa288fb11af98"),
                                ("ntfy://192.0.2.10:8090/foundry-abcDEF123?secure=false&display=Foundry", 3,
                                 37, "a33bc4485e5a1164")):
        m = qr.matrix(text, mask)
        assert len(m) == size and hashlib.sha256(str(m).encode()).hexdigest()[:16] == h
        assert qr.matrix(text) in [qr.matrix(text, k) for k in range(8)]
    with pytest.raises(ValueError):
        qr.matrix("x" * 214)


# ------------------------------------------------------------------------------ the settings page's API

URL = "/admin/api/alerts/settings"


@pytest.fixture()
def svc(app):
    s = app.state.services
    s.alerts.post = lambda *a: s.__dict__.setdefault("posts", []).append(a) or 200
    s.alerts.mail = lambda **kw: s.__dict__.setdefault("mails", []).append(kw)
    return s


def _mail_way(**kw):
    return {**MAIL, **kw}


def test_the_mail_password_goes_into_the_secret_store_and_is_never_shown(client, svc):
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    r = client.put(URL, json={"ways": [_mail_way(secret="hunter2-long")]})
    assert r.status_code == 503 and svc.config_store.config.alerts.ways == []     # no passphrase yet
    svc.secret_store.initialize("a long enough passphrase", "me")
    r = client.put(URL, json={"ways": [_mail_way(secret="hunter2-long")]})
    assert r.status_code == 200, r.text
    w = r.json()["settings"]["ways"][0]
    assert w["secret_set"] and "hunter2-long" not in r.text + client.get(URL).text
    assert "hunter2-long" not in svc.config_store.path.read_text(encoding="utf-8")
    client.post("/admin/api/alerts/test", json={"way": "mail"})
    assert svc.mails[-1]["password"] == "hunter2-long"
    svc.secret_store.lock()
    r = client.post("/admin/api/alerts/test", json={"way": "mail"}).json()["ways"][0]
    assert not r["ok"] and "locked" in r["error"]


@pytest.mark.parametrize("change", [{"server": "smtp.example.org"}, {"port": 587, "security": "starttls"},
                                    {"user": "other"}])
def test_another_server_or_user_does_not_get_the_old_password(client, svc, change):
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    svc.secret_store.initialize("a long enough passphrase", "me")
    client.put(URL, json={"ways": [_mail_way(secret="hunter2-long")]})
    r = client.put(URL, json={"ways": [_mail_way(**change)]})
    assert r.json()["type_again"] == ["mail"] and not r.json()["settings"]["ways"][0]["secret_set"]
    assert client.post("/admin/api/alerts/test", json={}).json()["ways"][0]["ok"] is False
    assert not svc.__dict__.get("mails")


def test_config_yaml_changed_by_hand_does_not_send_the_password_elsewhere(client, svc):
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    svc.secret_store.initialize("a long enough passphrase", "me")
    client.put(URL, json={"ways": [_mail_way(secret="hunter2-long")]})
    svc.config_store.save(lambda raw: raw["alerts"]["ways"][0].update(server="smtp.example.org"))
    r = client.post("/admin/api/alerts/test", json={}).json()["ways"][0]
    assert r["ok"] is False and "type it" in r["error"] and not svc.__dict__.get("mails")


def test_a_token_belongs_to_its_host(client, svc):
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    way = {"name": "phone", "kind": "ntfy", "webhook_url": NTFY}
    client.put(URL, json={"ways": [{**way, "secret": "tk_secret_9"}]})
    r = client.put(URL, json={"ways": [{**way, "webhook_url": NTFY + "-2"}]}).json()
    assert r["type_again"] == [] and r["settings"]["ways"][0]["secret_set"]      # another topic there
    r = client.put(URL, json={"ways": [{**way, "webhook_url": "http://192.0.2.99/t"}]}).json()
    assert r["type_again"] == ["phone"] and svc.config_store.config.alerts.ways[0].webhook_token is None
    r = client.put(URL, json={"ways": []})
    assert r.status_code == 200 and "alerts" not in svc.config_store.raw


def test_unknown_settings_are_refused(client, svc):
    assert client.put(URL, json={"webhook_url": NTFY}).status_code == 400
    r = client.put(URL, json={"ways": [{"name": "phone", "password": "x"}]})
    assert r.status_code == 400 and "password" in r.json()["error"]
    assert client.put(URL, json={"ways": [{"name": "phone", "webhook_token": "x"}]}).status_code == 400
    for bad in ({"repeat_minutes": 1}, {"quiet_from": "25:00"}, {"money_steps": [0]}, {"page_url": "javascript:x"}):
        assert client.put(URL, json=bad).status_code == 400, bad


def test_while_the_owner_seat_is_on_only_the_owner_changes_the_places(client, svc):
    from foundry_router import client_auth
    way = {"name": "phone", "kind": "ntfy", "webhook_url": NTFY}
    svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(enabled=True))
    assert client.get(URL).json()["may"] is False
    assert client.put(URL, json={"ways": [way]}).status_code == 403
    assert client.put(URL, json={"digest_hour": 9}).status_code == 200          # not a place
    assert client.post("/admin/api/alerts/ntfy").status_code == 403
    from foundry_router.usage_stop import UsageLimitRefused
    with pytest.raises(UsageLimitRefused):                       # nor by any other way to save
        svc.config_store.save(lambda raw: raw.setdefault("alerts", {}).update(ways=[way]))
    assert svc.config_store.config.alerts.ways == [] and client_auth is not None


def test_what_the_ntfy_script_left_is_taken_over_once(client, svc):
    d = svc.config_store.path.parent
    f = d / "ntfy-setup.json"
    assert client.post("/admin/api/alerts/ntfy").status_code == 404
    f.write_text(json.dumps({"url": "http://192.0.2.10:8090", "topic": "foundry-abc", "phone_user": "phone",
                             "router_token": "tk_router_1", "client_token": "tk_client_1"}), encoding="utf-8")
    assert client.get(URL).json()["ntfy"]["found"] is True
    r = client.post("/admin/api/alerts/ntfy")
    assert r.status_code == 200 and not f.exists() and "tk_" not in r.text.replace("tk_x", "")
    (w,) = svc.config_store.config.alerts.ways
    assert (w.webhook_url, w.webhook_token) == ("http://192.0.2.10:8090/foundry-abc", "tk_router_1")
    assert r.json()["ntfy"]["phone_user"] == "phone"
    img = client.get("/admin/api/alerts/qr", params={"way": "phone"})
    assert img.headers["content-type"] == "image/svg+xml" and img.text.startswith("<svg")
    from foundry_router.ui.alerts_routes import phone_link
    assert phone_link(svc, "phone") == "ntfy://192.0.2.10:8090/foundry-abc?secure=false&display=Foundry"
    assert client.get("/admin/api/alerts/qr", params={"way": "none"}).status_code == 404
    f.write_text("{", encoding="utf-8")
    assert client.get(URL).json()["ntfy"]["found"] is False


def test_an_unread_alert_is_read_on_the_page(client, svc):
    a = svc.control.raise_alert("x", "usage", "critical", "Claude is stopped", "d", {})
    assert [u["alert_id"] for u in client.get(URL).json()["settings"]["unread"]] == [a["alert_id"]]
    assert client.post("/admin/api/alerts/read", json={"alert_id": a["alert_id"]}).json()["unread"] == []
    assert client.post("/admin/api/alerts/read", json={"alert_id": "none"}).status_code == 404
    assert client.post("/admin/api/alerts/arrived", json={"way": "none", "yes": True}).status_code == 404


def test_a_client_that_watches_gets_its_own_token_and_only_once(env, monkeypatch):
    """What the workstation's heartbeat is answered (alerts_routes.client_place)."""
    from types import SimpleNamespace

    from foundry_client.router_watch import place_mark
    from foundry_router import provider_keys
    from foundry_router.ui import alerts_routes as R
    way = SimpleNamespace(name="phone", enabled=True, webhook_url="http://192.0.2.10:8090/top")
    svc = SimpleNamespace(alerts=SimpleNamespace(_get=lambda k: {
        "way": "phone", "url": "http://192.0.2.10:8090", "topic": "top"}),
        config_store=SimpleNamespace(config=SimpleNamespace(alerts=SimpleNamespace(ways=[way]))))
    keys = {"ALERT_CLIENT_TOKEN": "tk_client", "ALERT_TOKEN_PHONE": "tk_router"}
    monkeypatch.setattr(R, "_dir", lambda s: "x")
    monkeypatch.setattr(provider_keys, "read", lambda d: keys)
    assert R.client_place(svc, {"on": False}) is None and R._client_view(svc) == {"watches": False,
                                                                                 "mail": False}
    got = R.client_place(svc, {"on": True, "mail": True, "have": ""})
    assert got == {"url": "http://192.0.2.10:8090/top", "token": "tk_client"}
    assert R._client_view(svc) == {"watches": True, "mail": True}
    assert R.client_place(svc, {"on": True, "have": place_mark(**got)}) == {"same": True}
    way.webhook_url = "http://192.0.2.99:8090/top"             # another address was typed since
    assert R.client_place(svc, {"on": True}) == {}


# ------------------------------------------------------------------------------ what goes wrong

@pytest.mark.parametrize("way", [{"name": "phone", "webhook_url": NTFY}, MAIL], ids=["phone", "mail"])
def test_a_database_that_cannot_write_sends_nothing_twice(env, monkeypatch, way):
    env.set(way)
    env.alert()
    env.al.tick(send=False)
    real, full = env.db.execute, {"on": lambda sql: True}

    def execute(sql, params=()):
        if full["on"](sql):
            raise OSError("disk full")
        return real(sql, params)
    monkeypatch.setattr(env.db, "execute", execute)
    for only in (lambda sql: True, lambda sql: "status='sent'" in sql):   # before it goes, and after
        full["on"] = only
        for _ in range(10):
            env.t += 1000
            try:
                env.al.deliver(env.cfg)
            except OSError:
                pass
        assert len(env.posts + env.mails) == (1 if only("status='sent'") and not only("x") else 0)
    full["on"] = lambda sql: False
    env.t += 1000
    env.al.deliver(env.cfg)
    assert len(env.posts + env.mails) == 1 and env.rows()[0]["status"] == "sent"


def test_a_critical_alert_arrives_after_hours_without_ntfy(env):
    env.status = OSError("down")
    env.alert()
    for _ in range(16):
        env.al.tick()
        env.t += 900
    env.posts.clear()
    env.status = 200
    for _ in range(16):
        env.al.tick()
        env.t += 900
    assert len(env.posts) == 1 + env.cfg.repeat_times and "Still unread" not in env.posts[0][2]["Title"]


def test_a_refused_critical_alert_is_tried_again_later_and_counts_as_no_reminder(env):
    env.status = 403
    env.alert()
    env.al.tick()
    env.t += 60
    env.al.tick()
    assert len(env.posts) == 1 and env.rows()[0]["status"] == "failed"
    env.status = 200                                           # the token was put right
    env.t += 1800
    env.al.tick()
    assert [(r["nth"], r["status"]) for r in env.rows()] == [(1, "sent")]


def test_a_phone_added_later_gets_what_no_place_took(env):
    env.set(MAIL)
    env.alert(kind="permission")
    env.al.tick()
    assert not env.mails and [r["status"] for r in env.rows()] == ["nowhere"]
    env.set(MAIL, {"name": "phone", "webhook_url": NTFY})
    env.t += 60
    env.al.tick()
    assert len(env.posts) == 1 and not env.mails


def test_mails_from_the_quiet_hours_say_so(env):
    assert "quiet hours" in W.many_text(3, 0, "", quiet=True)[1]
    env.set({**MAIL, "critical_only": False}, quiet=True, quiet_from="11:00", quiet_to="13:00")
    for i in range(3):
        env.alert(f"k{i}", severity="high")
    env.al.tick()
    env.t += 7200
    env.al.tick()
    (m,) = env.mails
    assert "quiet hours" in m["body"] and "limit" not in m["body"]


def test_a_long_text_fits_into_one_message_and_a_redirect_is_no_arrival(env):
    env.alert(detail="€" * 3000)
    env.al.tick()
    body = env.posts[0][1]
    assert len(body.encode()) <= 4000 and body.endswith("\n...") and "\ufffd" not in body
    env.status = 302
    r = env.al.test_alert("me")["ways"][0]
    assert not r["ok"] and "another address" in r["error"]


def test_the_note_that_mail_waits_ends_with_its_place(env):
    env.set(MAIL)
    env.pw = ("", "locked")
    env.alert()
    env.al.tick()
    assert env.al._get("mail_waits:mail")
    env.set()
    env.al.tick()
    assert not env.al._get("mail_waits:mail")
    assert not [a for a in env.cc.alerts([], "open") if a["kind"] == "secrets_locked"]


def test_an_old_address_without_http_is_left_out_and_the_router_starts():
    assert AlertsConfig.model_validate({"webhook_url": "ntfy.example.com/t", "digest_hour": 7}).ways == []


def test_a_token_is_not_sent_to_an_address_that_another_save_put_there(client, svc):
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    client.put(URL, json={"ways": [{"name": "phone", "kind": "ntfy", "webhook_url": NTFY, "secret": "tk_secret_9"}]})
    svc.config_store.save(lambda raw: raw["alerts"]["ways"][0].update(webhook_url="http://192.0.2.99/t"))
    r = client.post("/admin/api/alerts/test", json={}).json()["ways"][0]
    assert not r["ok"] and "another address" in r["error"] and not svc.__dict__.get("posts")
    assert not client.get(URL).json()["settings"]["ways"][0]["secret_set"]


@pytest.mark.parametrize("way,read", [
    ({"name": "phone", "kind": "ntfy", "webhook_url": NTFY}, "keys"), (MAIL, "store")], ids=["token", "password"])
def test_a_save_that_fails_leaves_the_old_secret(client, svc, monkeypatch, way, read):
    from foundry_router import provider_keys
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    svc.secret_store.initialize("a long enough passphrase", "me")
    assert client.put(URL, json={"ways": [{**way, "secret": "old-secret-1"}]}).status_code == 200

    def now():
        if read == "store":
            return svc.alerts.password(svc.config_store.config.alerts.ways[0])[0]
        return provider_keys.read(svc.config_store.path.parent)[W.token_name("phone")]
    assert now() == "old-secret-1"

    def full(*a, **k):
        raise ValueError("disk full")
    with monkeypatch.context() as mp:
        mp.setattr(svc.config_store, "save", full)
        moved = {"webhook_url": "http://192.0.2.99/t"} if read == "keys" else {"server": "smtp.example.org"}
        assert client.put(URL, json={"ways": [{**way, **moved, "secret": "new-secret-2"}]}).status_code == 400
        assert client.put(URL, json={"ways": []}).status_code == 400
    assert now() == "old-secret-1"


def test_a_password_that_cannot_be_kept_leaves_the_other_places_as_they_were(client, svc):
    from foundry_router import provider_keys
    svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(allow_http=True))
    phone = {"name": "phone", "kind": "ntfy", "webhook_url": NTFY}
    client.put(URL, json={"ways": [{**phone, "secret": "old-secret-1"}]})
    r = client.put(URL, json={"ways": [{**phone, "secret": "new-secret-2"}, {**MAIL, "secret": "pw"}]})
    assert r.status_code == 503                                # the store has no passphrase yet
    assert provider_keys.read(svc.config_store.path.parent)[W.token_name("phone")] == "old-secret-1"


def test_a_place_called_client_does_not_touch_the_clients_token(client, svc):
    from foundry_router.ui.alerts_routes import CLIENT_TOKEN
    assert W.token_name("client") != CLIENT_TOKEN and not CLIENT_TOKEN.startswith(W.token_name(""))


def test_an_older_page_does_not_save_over_a_newer_list(client, svc):
    way = {"name": "phone", "kind": "ntfy", "webhook_url": NTFY}
    rev = client.get(URL).json()["rev"]
    assert client.put(URL, json={"ways": [way], "rev": rev}).status_code == 200
    assert client.put(URL, json={"ways": [], "rev": rev}).status_code == 409
    assert len(svc.config_store.config.alerts.ways) == 1


def test_going_back_to_a_config_from_before_keeps_the_places():
    from foundry_router.configops import REDACTED, merge_redacted, places_kept
    old = {"alerts": {"webhook_url": REDACTED, "webhook_token": REDACTED, "digest_hour": 7}}
    now = {"alerts": {"ways": [{"name": "phone", "webhook_url": NTFY, "webhook_token": "${ALERT_TOKEN_PHONE}"}]}}
    got = merge_redacted(places_kept(old, now), now, [])
    assert got["alerts"] == {"digest_hour": 7, "ways": now["alerts"]["ways"]}
    before = {"alerts": {"webhook_url": NTFY}}                 # both from before: as always
    assert merge_redacted(places_kept(old, before), before, [])["alerts"]["webhook_url"] == NTFY


def test_with_the_owner_seat_on_alerts_are_not_switched_off_by_others(client, svc, monkeypatch):
    svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(enabled=True))
    assert client.put(URL, json={"enabled": False}).status_code == 403
    assert client.put(URL, json={"page_url": "http://192.0.2.1/ui"}).status_code == 403
    from foundry_router import usage_stop
    monkeypatch.setattr(usage_stop, "who_may", lambda cfg: {"code": "admin_key_needed", "need": "the key"})
    assert client.get(URL).json()["may"] is True               # the page asks for the key at Save


def test_a_setup_file_that_cannot_be_deleted_is_named(client, svc, monkeypatch):
    import os
    f = svc.config_store.path.parent / "ntfy-setup.json"
    f.write_text(json.dumps({"url": "http://192.0.2.10:8090", "topic": "foundry-abc", "phone_user": "phone",
                             "router_token": "tk_router_1", "client_token": "tk_client_1"}), encoding="utf-8")
    real = os.unlink

    def unlink(p, *a, **k):
        if str(p).endswith("ntfy-setup.json"):
            raise PermissionError("no")
        return real(p, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    r = client.post("/admin/api/alerts/ntfy")
    assert r.status_code == 200 and "by hand" in r.json()["note"]
