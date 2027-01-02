"""v0.181.413: buttons in an ntfy message that answer an open question (alert_buttons.py), and the
alert for a reached goal. The phone is a client with a home address that sends what the message's
own header tells it to; ntfy is a stand-in. Every address is a reserved example or a private one."""
import datetime as dt
import re
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from foundry_router import alert_buttons as B
from foundry_router import owner_goals as OG
from foundry_router.config import ALERT_CLASSES, AlertsConfig, AlertWay
from tests.test_control_center import cc as control  # noqa: F401 (the coordinator's key)
from tests.test_control_center import ingest, task_obs

URL = "/admin/api/alerts/settings"
NTFY = "http://192.0.2.10:8090/foundry-abc123"
PAGE = "http://192.0.2.10:11435/ui"
HOME, AWAY = "192.168.1.30", "203.0.113.9"


def at(app, peer):
    """A client with this address (the test client of the oldest Starlette in use has no such argument)."""
    async def here(scope, receive, send):
        await app({**scope, "client": (peer, 50000)} if "client" in scope else scope, receive, send)
    return TestClient(here)


def dec(did="d1", **kw):
    return {"decision_id": did, "kind": "scope_request", "class": "product", "status": "open",
            "question": "May T-1 change src/Shop.luau?",
            "options": ["approve: add src/Shop.luau to the file list", "reject: keep the list"], **kw}


class Phone:
    """The settings page (an admin), ntfy, and the phone."""

    def __init__(self, c, app):
        self.c, self.app, self.svc = c, app, app.state.services
        self.al, self.sent, self.status = self.svc.alerts, [], 200
        self.t = self.al.clock()
        self.al.clock = lambda: self.t
        self.al.post = self._post
        self.set()
        self.al.tick()                                         # the cursor

    def _post(self, url, body, headers, timeout, method="POST"):
        self.sent.append({"url": url, "text": body.decode("utf-8"), "headers": dict(headers), "method": method})
        got = self.status(self.sent[-1]) if callable(self.status) else self.status
        if isinstance(got, Exception):
            raise got
        return got

    def set(self, page=PAGE, secret="tk_abc", **way):
        r = self.c.put(URL, json={"digest_enabled": False, "page_url": page, "ways": [
            {"name": "phone", "kind": "ntfy", "webhook_url": NTFY, "buttons": True, "secret": secret, **way}]})
        assert r.status_code == 200, r.text
        return r.json()["settings"]["ways"][0]

    def way(self):
        return self.c.get(URL).json()["settings"]["ways"][0]

    def ask(self, *decisions, **kw):
        ingest(self.c, task_obs(decisions=list(decisions), **kw))
        self.al.tick()
        return self.sent[-1] if self.sent else None

    def buttons(self, msg):
        """[(label, url, body)] as ntfy reads its header."""
        out = []
        for a in msg["headers"].get("Actions", "").split("; "):
            if a:
                kind, label, url, *more = a.split(", ")
                more = dict(x.split("=", 1) for x in more)
                assert (kind, more["method"], more["clear"]) == ("http", "POST", "true")
                out.append((label, url, more["body"]))
        return out

    def press(self, button, peer=HOME, headers=None):
        assert button[1] == "http://192.0.2.10:11435" + B.PATH
        return at(self.app, peer).post(B.PATH, content=button[2], headers=headers or {})

    def answers(self):
        return self.svc.db.query("SELECT actor, status, payload FROM cc_actions WHERE kind='decision_answer'")


@pytest.fixture()
def phone(client, app, control):  # noqa: F811
    return Phone(client, app)


# ------------------------------------------------------------------------------ off at first

def test_it_ships_switched_off(client, app, control):  # noqa: F811
    assert AlertWay().buttons is False and AlertWay().button_hours == 24
    p = Phone(client, app)
    p.set(buttons=False)
    m = p.ask(dec())
    assert m["text"].startswith("May T-1") or "May T-1" in m["text"]
    assert "Actions" not in m["headers"] and "X-Sequence-ID" not in m["headers"]
    assert p.svc.db.query("SELECT * FROM al_buttons") == []


def test_the_settings_are_saved_and_checked(phone):
    assert phone.set(button_hours=6)["button_hours"] == 6
    for bad in (0, 73):
        r = phone.c.put(URL, json={"ways": [{"name": "phone", "button_hours": bad}]})
        assert r.status_code == 400
    assert phone.way()["button_hours"] == 6


@pytest.mark.parametrize("way,page,why", [
    ({"clear_secret": True, "secret": ""}, PAGE, "no access token"),
    ({"webhook_url": "https://ntfy.sh/foundry-abc123"}, PAGE, "public server"),
    ({}, "", "not filled in"),
    ({}, "http://a,b/ui", "not filled in"),
])
def test_the_page_says_what_is_missing_and_the_message_comes_without_buttons(phone, way, page, why):
    w = phone.set(page=page, **{"secret": "tk_abc", **way})
    assert why in w["buttons_why"]
    m = phone.ask(dec())
    assert "May T-1" in m["text"] and "Actions" not in m["headers"]


# ------------------------------------------------------------------------------ what gets buttons

def test_a_question_comes_whole_with_its_options_and_a_button_each(phone):
    m = phone.ask(dec())
    assert "May T-1 change src/Shop.luau?" in m["text"]
    assert "1. approve: add src/Shop.luau to the file list\n2. reject: keep the list" in m["text"]
    assert "home network until" in m["text"]
    assert [b[0] for b in phone.buttons(m)] == ["1 approve", "2 reject"]
    seq = m["headers"]["X-Sequence-ID"]
    assert re.fullmatch(r"[-_A-Za-z0-9]{1,64}", seq)
    # the codes are nowhere but in the message
    codes = [b[2] for b in phone.buttons(m)]
    kept = str(phone.svc.db.query("SELECT * FROM event_log")) + str(phone.svc.db.query("SELECT * FROM al_buttons")) + str(phone.svc.db.query("SELECT * FROM al_outbox"))
    assert len(set(codes)) == 2 and not any(c in kept or c in phone.c.get(URL).text for c in codes)
    assert all(v.isascii() for v in m["headers"].values())


@pytest.mark.parametrize("change", [
    {"options": ["a", "b", "c", "d"]}, {"options": []}, {"options": ["a", "a"]},
    {"options": ["go on", "answer with a different strategy {strategy: ...}"]},
    {"options": ["yes", "n" * 300]}, {"question": "Why? " * 900}, {"question": "w" * 1500},
    {"kind": "obligation_conflict", "options": ["fix the plan or scope", "operator decision"]},
    {"kind": "expectation_change", "options": ["review", "wait"], "blocks": ["checks_done:T-1"]},
    {"question": "T-1 needs 2D image assets (icons)", "options": ["I will provide the 2D assets", "Hold"]},
])
def test_everything_else_is_answered_on_the_page(phone, change):
    m = phone.ask(dec(**change))
    assert m and "Actions" not in m["headers"] and m["headers"]["Click"].startswith(PAGE)
    assert phone.svc.db.query("SELECT * FROM al_buttons") == []


def test_another_kind_of_alert_has_no_buttons(phone):
    phone.svc.control.raise_alert("x", "permission", "high", "Kilo asks", "may it run this?", {})
    phone.al.tick()
    assert "Kilo asks" in phone.sent[-1]["headers"]["Title"] and "Actions" not in phone.sent[-1]["headers"]


@pytest.mark.parametrize("option,label", [
    ("stop the task (park it BLOCKED with a summary)", "1 stop the task"),
    ("continue once (one more session), then park", "1 continue once"),
    ("ja, größer; \"so\", clear=false", "1 ja"), ("你好", "1"),
    ("access fixed and everything else is fine now", "1 access fixed and"),
])
def test_a_label_cannot_break_the_header(option, label):
    got = B._label(1, option)
    assert got == label and got.isascii() and not set(got) & set(",;\"'=\n")


def test_what_waited_through_the_quiet_hours_with_others_comes_without_buttons(phone, monkeypatch):
    # a clock that stands still: no quiet hours cover a whole day, so the real one can be outside
    monkeypatch.setattr(phone.al, "localtime", lambda t: dt.datetime(2026, 12, 28, 12, 0))
    phone.c.put(URL, json={"quiet": True, "quiet_from": "11:00", "quiet_to": "13:00"})
    phone.ask(dec("d1"), dec("d2", question="And T-2?"))
    assert phone.sent == []
    phone.c.put(URL, json={"quiet": False})
    phone.al.tick()
    assert "from the quiet hours" in phone.sent[-1]["headers"]["Title"] and "Actions" not in phone.sent[-1]["headers"]


# ------------------------------------------------------------------------------ a press

def test_one_press_is_the_answer(phone):
    m = phone.ask(dec())
    r = phone.press(phone.buttons(m)[0])
    assert (r.status_code, r.text) == (200, "taken")
    (a,) = phone.answers()
    assert a["actor"] == "phone button (phone)" and a["status"] == "accepted"
    assert '"option": "approve: add src/Shop.luau to the file list"' in a["payload"].replace('":"', '": "')
    last = phone.way()["button_last"]
    assert last["ok"] is True and "T-1" in last["what"]
    assert any("answered from the phone" in e["message"] for e in phone.svc.db.query("SELECT * FROM event_log"))


def test_a_second_press_makes_no_second_answer(phone):
    one, two = phone.buttons(phone.ask(dec()))
    assert phone.press(one).status_code == 200
    r = phone.press(one)                                    # the first reply got lost on the way
    assert (r.status_code, r.text) == (200, "taken already")
    r = phone.press(two)
    assert r.status_code == 409 and "already in progress" in r.text
    assert len(phone.answers()) == 1


def test_two_presses_at_the_same_moment_make_one_answer(phone, monkeypatch):
    """Both have passed the first look at the answers there are before either is stored."""
    two, gate, real = phone.buttons(phone.ask(dec())), threading.Barrier(2, timeout=20), phone.svc.control._summary
    monkeypatch.setattr(phone.svc.control, "_summary", lambda *a: (gate.wait(), real(*a))[1])
    got = []
    ts = [threading.Thread(target=lambda b=b: got.append(B.press(phone.svc, b[2]))) for b in two]
    [t.start() for t in ts], [t.join(30) for t in ts]
    assert sorted(g[0] for g in got) == [200, 409], got
    assert len(phone.answers()) == 1


def test_the_same_button_again_while_the_first_press_is_at_it(phone, monkeypatch):
    one, _ = phone.buttons(phone.ask(dec()))
    real, seen = phone.svc.control.create_action, []

    def slow(*a, **k):
        seen.append(B.press(phone.svc, one[2]))
        return real(*a, **k)
    monkeypatch.setattr(phone.svc.control, "create_action", slow)
    assert phone.press(one).status_code == 200
    assert seen == [(409, "this button was pressed a moment ago")]
    assert phone.way()["button_last"]["ok"] is True
    assert phone.press(one).text == "taken already"


def test_an_answer_that_nobody_carried_out_is_not_called_taken(phone):
    one, two = phone.buttons(phone.ask(dec()))
    phone.press(one)
    phone.svc.db.execute("UPDATE cc_actions SET status='expired'")
    r = phone.press(one)
    assert r.status_code == 409 and "not carried out" in r.text
    assert phone.press(two).status_code == 200              # the question is open again


def test_the_question_changed_or_is_over(phone):
    one, two = phone.buttons(phone.ask(dec()))
    ingest(phone.c, task_obs(decisions=[dec(question="May T-1 delete src/Shop.luau?")]))
    r = phone.press(one)
    assert r.status_code == 409 and "changed" in r.text
    ingest(phone.c, task_obs(decisions=[dec(status="answered")]))
    assert phone.press(two).status_code == 409
    assert phone.answers() == [] and phone.way()["button_last"]["ok"] is False


def test_a_button_ends(phone):
    phone.set(button_hours=1)
    one, two = phone.buttons(phone.ask(dec()))
    phone.t += 3599
    assert phone.press(one).status_code == 200
    phone.t += 2
    r = phone.press(two)
    assert r.status_code == 410 and "too old" in r.text


def test_it_ends_with_the_questions_own_deadline(phone):
    one, _ = phone.buttons(phone.ask(dec(deadline_ts=phone.t + 600)))
    phone.t += 601
    assert phone.press(one).status_code == 410 and phone.answers() == []


@pytest.mark.parametrize("change", [{"buttons": False}, {"enabled": False}, {"webhook_url": NTFY + "x"},
                                    {"secret": "tk_new"}])
def test_switched_off_or_another_topic_ends_every_button(phone, change):
    one, _ = phone.buttons(phone.ask(dec()))
    phone.set(**change)
    r = phone.press(one)
    assert r.status_code == 410 and phone.answers() == []


def test_alerts_switched_off_or_the_place_gone_ends_them_too(phone):
    one, two = phone.buttons(phone.ask(dec()))
    phone.c.put(URL, json={"enabled": False})
    assert phone.press(one).status_code == 410
    phone.c.put(URL, json={"enabled": True, "ways": []})
    assert phone.press(two).status_code == 410 and phone.answers() == []


@pytest.mark.parametrize("peer,headers", [
    (AWAY, {}), (HOME, {"X-Forwarded-For": "192.168.1.5"}), (HOME, {"Forwarded": "for=192.168.1.5"}),
    ("testclient", {}),
])
def test_only_the_home_network_answers(phone, peer, headers):
    one, _ = phone.buttons(phone.ask(dec()))
    r = phone.press(one, peer=peer, headers=headers)
    assert r.status_code == 403 and phone.answers() == []
    assert phone.way()["button_last"]["ok"] is False
    assert phone.press(one).status_code == 200              # the refusal used nothing up


def test_through_a_trusted_proxy_the_address_it_reports_counts(phone):
    phone.svc.config_store.save(lambda raw: raw.setdefault("secrets", {}).update(trusted_proxies=["192.168.1.20"]))
    one, two = phone.buttons(phone.ask(dec()))
    for came in ("203.0.113.9", "127.0.0.1", "192.168.1.77, 192.168.1.50", "not an address"):
        assert phone.press(one, "192.168.1.20", {"X-Forwarded-For": came}).status_code == 403, came
    # the proxy does not say for whom
    assert phone.press(one, "192.168.1.20", {"X-Forwarded-Proto": "https"}).status_code == 403
    assert phone.answers() == []
    assert phone.press(one, "192.168.1.20", {"X-Forwarded-For": "192.168.1.77"}).status_code == 200


def test_dockers_gateway_is_nobody(phone, monkeypatch):
    from foundry_router import proxy_trust
    one, _ = phone.buttons(phone.ask(dec()))
    monkeypatch.setattr(proxy_trust, "gateway_of", lambda a: "172.18.0.1" if a == "172.18.0.1" else "")
    r = phone.press(one, peer="172.18.0.1")
    assert r.status_code == 403 and "Docker" in r.text and phone.answers() == []


@pytest.mark.parametrize("body", ["", "x", "A" * 43, "A" * 5000, "\x00\xff", "' OR 1=1 --"])
def test_what_is_no_button_does_nothing(phone, body):
    phone.ask(dec())
    r = at(phone.app, HOME).post(B.PATH, content=body.encode("latin-1"))
    assert r.status_code in (404, 413) and phone.answers() == [] and phone.way()["button_last"] is None


def test_only_a_post_and_never_from_another_site(phone):
    one, _ = phone.buttons(phone.ask(dec()))
    c = at(phone.app, HOME)
    assert c.get(B.PATH).status_code in (404, 405)
    assert c.post(B.PATH, content=one[2], headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert phone.answers() == []


def test_a_fault_gives_the_button_back(phone, monkeypatch):
    one, _ = phone.buttons(phone.ask(dec()))
    real = phone.svc.control.create_action
    monkeypatch.setattr(phone.svc.control, "create_action", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        phone.press(one)
    monkeypatch.setattr(phone.svc.control, "create_action", real)
    assert phone.press(one).status_code == 200 and len(phone.answers()) == 1


# ------------------------------------------------------------------------------ sending

def test_a_server_that_refuses_the_buttons_still_gets_the_message(phone):
    phone.status = lambda m: 400 if "Actions" in m["headers"] else 200
    phone.ask(dec())
    assert len(phone.sent) == 2 and "Actions" not in phone.sent[1]["headers"] and "May T-1" in phone.sent[1]["text"]
    assert phone.al.outbox(1)[0]["status"] == "sent" and phone.svc.db.query("SELECT * FROM al_buttons") == []


def test_a_fault_with_the_buttons_never_costs_the_message(phone, monkeypatch):
    monkeypatch.setattr(B, "_button", lambda *a, **k: 1 / 0)
    m = phone.ask(dec())
    assert "May T-1" in m["text"] and "Actions" not in m["headers"] and phone.al.outbox(1)[0]["status"] == "sent"


def test_what_cannot_be_written_down_afterwards_is_not_sent_again(phone, monkeypatch):
    real = phone.al.db.execute
    monkeypatch.setattr(phone.al.db, "execute", lambda sql, p=(): 1 / 0 if "SET shown" in sql else real(sql, p))
    phone.ask(dec())
    for _ in range(3):
        phone.t += 3600
        phone.al.tick()
    assert len(phone.sent) == 1 and phone.al.outbox(1)[0]["status"] == "sent"


def test_letters_beyond_ascii_reach_ntfy():
    from email.header import decode_header, make_header
    from foundry_router import alert_ways as W
    title, seen = "Goal reached: Shop für alle ✓ " + "ä" * 90, []

    def post(url, body, headers, timeout):
        seen.append(httpx.Request("POST", url, content=body, headers=headers))      # as the router builds it
        return 200
    W.send_hook(AlertWay(webhook_url=NTFY), post, title, "größer", "goal", "info", 0.0)
    raw = seen[0].headers["Title"]
    assert raw.isascii() and "\n" not in raw and str(make_header(decode_header(raw))) == title
    assert seen[0].content.decode("utf-8") == "größer"
    W.send_hook(AlertWay(webhook_url=NTFY), post, "plain title", "x", "goal", "info", 0.0)
    assert seen[1].headers["Title"] == "plain title"
    assert W.header_text("half \ud83d").isascii()


def test_a_database_from_before_gets_the_new_column(tmp_path):
    from foundry_router.alerts import AlertService
    from foundry_router.control_center import ControlCenter
    from foundry_router.db import Database
    db = Database(tmp_path / "a.sqlite")
    cc = ControlCenter(db)
    AlertService(cc, AlertsConfig)
    db.execute("INSERT INTO al_outbox (dedupe, status) VALUES ('x', 'sent')")
    db.execute("ALTER TABLE al_outbox DROP COLUMN shown")
    AlertService(cc, AlertsConfig)
    assert db.query_one("SELECT shown FROM al_outbox")["shown"] == 0


def test_one_that_does_not_answer_is_asked_again_and_the_first_buttons_stay_good(phone):
    phone.status = TimeoutError("slow")
    first = phone.buttons(phone.ask(dec()))
    assert phone.al.outbox(1)[0]["status"] == "pending"
    phone.status, phone.t = 200, phone.t + 60
    phone.al.tick()
    second = phone.buttons(phone.sent[-1])
    assert len(second) == 2 and first[0][2] != second[0][2]
    assert phone.press(first[0]).status_code == 200         # it had arrived after all
    assert phone.press(second[1]).status_code == 409


def test_answered_elsewhere_takes_the_message_off_the_phone(phone):
    m = phone.ask(dec())
    phone.al.tick()
    assert len(phone.sent) == 1                             # still open: it stays
    ingest(phone.c, task_obs(decisions=[dec(status="answered")]))
    phone.al.tick()
    c = phone.sent[-1]
    assert (c["method"], c["url"]) == ("PUT", f"{NTFY}/{m['headers']['X-Sequence-ID']}/clear")
    assert c["headers"] == {"Authorization": "Bearer tk_abc"}
    phone.al.tick()
    assert len(phone.sent) == 2


def test_that_is_tried_three_times_and_holds_up_nothing(phone):
    phone.ask(dec())
    ingest(phone.c, task_obs(decisions=[dec(status="answered")]))
    phone.status = 404
    for _ in range(6):
        phone.al.tick()
    assert [m["method"] for m in phone.sent] == ["POST", "PUT", "PUT", "PUT"]
    phone.status = 200
    phone.ask(dec("d2", question="And now?"))
    assert "And now?" in phone.sent[-1]["text"]


def test_the_test_message_tries_the_way_back(phone):
    assert phone.c.post("/admin/api/alerts/test", json={"way": "phone"}).json()["ways"][0]["ok"]
    (b,) = phone.buttons(phone.sent[-1])
    assert b[0] == "It reached me" and not phone.way()["connected"]
    assert phone.press(b).status_code == 200
    w = phone.way()
    assert w["connected"] and w["button_last"]["ok"] and phone.answers() == []


def test_old_buttons_are_forgotten(phone):
    phone.ask(dec())
    phone.t += 24 * 3600 + B.KEEP_S + 5
    phone.al.tick()
    assert phone.svc.db.query("SELECT * FROM al_buttons") == []


def test_only_the_owner_switches_them_on_while_the_owner_seat_is_on(phone):
    phone.set(buttons=False)
    phone.svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(enabled=True))
    r = phone.c.put(URL, json={"ways": [{"name": "phone", "buttons": True}]})
    assert r.status_code == 403 and phone.way()["buttons"] is False


# ------------------------------------------------------------------------------ a reached goal

def test_a_place_that_is_added_on_the_page_starts_with_the_routers_own_ticks(client):
    first = client.get(URL).json()["first"]
    assert first["ntfy"]["goal"] is first["json"]["goal"] is first["email"]["goal"] is False
    assert first["ntfy"]["watch"] is True and [c for c, on in first["email"].items() if on] == ["usage", "money", "router"]
    page = client.get("/ui").text
    assert "classes: {...d.first[kind]}" in page


def test_the_goal_class_is_off_until_it_is_ticked():
    assert "goal" in ALERT_CLASSES and not AlertWay().class_on("goal") and AlertWay().class_on("usage")
    assert AlertWay(classes={"goal": True}).class_on("goal")
    assert AlertsConfig(webhook_url="http://192.0.2.1/x").ways[0].class_on("goal") is False


@pytest.mark.parametrize("ticked", [False, True])
def test_a_reached_goal_is_told_where_it_is_ticked(phone, ticked):
    phone.set(classes={"goal": ticked})
    phone.svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(goals=True))
    ingest(phone.c, task_obs())
    g = OG.add(phone.svc.db, "The shop is built", "sprints_complete", "proj", ["T-1"], "me", phone.t)
    OG.tick(phone.svc)
    phone.al.tick()
    assert phone.sent == []
    ingest(phone.c, task_obs(state="COMPLETE"))
    assert OG.tick(phone.svc)["reached"] == [g["id"]]
    phone.al.tick()
    assert [m["headers"]["Title"] for m in phone.sent] == (["Goal reached: The shop is built"] if ticked else [])
    a = goal_alert(phone, g)
    assert a["status"] == "new" and "all complete" in a["detail"] and not a["project_id"]
    OG.close(phone.svc.db, g["id"], "seen", "me", phone.t)
    OG.tick(phone.svc)
    assert goal_alert(phone, g)["status"] == "resolved"


def goal_alert(phone, g):
    return phone.svc.db.query_one("SELECT * FROM cc_alerts WHERE dedupe_key=?", (f"goal:{g['id']}",))


def goals(phone, is_on=True):
    phone.svc.config_store.save(lambda raw: raw.setdefault("owner_tools", {}).update(goals=is_on))
    OG.tick(phone.svc)


def test_a_goal_that_is_met_when_it_is_added_is_told_too_and_once(phone):
    goals(phone)
    ingest(phone.c, task_obs(state="COMPLETE"))
    g = OG.add(phone.svc.db, "Done already", "sprints_complete", "proj", ["T-1"], "me", phone.t)
    assert g["state"] == "done"
    OG.tick(phone.svc)
    a = goal_alert(phone, g)
    assert a["status"] == "new"
    phone.svc.control.dismiss(a["alert_id"], "me", [])
    OG.tick(phone.svc)
    assert goal_alert(phone, g)["status"] == "dismissed"               # it does not come back


def test_goals_switched_off_takes_the_alert_away_and_on_again_brings_it_back(phone):
    goals(phone)
    ingest(phone.c, task_obs(state="COMPLETE"))
    g = OG.add(phone.svc.db, "Done", "sprints_complete", "proj", ["T-1"], "me", phone.t)
    OG.tick(phone.svc)
    goals(phone, False)
    assert goal_alert(phone, g)["status"] == "resolved"
    goals(phone)
    assert goal_alert(phone, g)["status"] == "new"


def test_an_alert_that_could_not_be_raised_is_raised_at_the_next_look(phone, monkeypatch):
    goals(phone)
    ingest(phone.c, task_obs(state="COMPLETE"))
    g = OG.add(phone.svc.db, "Done", "sprints_complete", "proj", ["T-1"], "me", phone.t)
    real = phone.svc.control.raise_alert
    monkeypatch.setattr(phone.svc.control, "raise_alert", lambda *a: 1 / 0)
    OG.tick(phone.svc)
    assert goal_alert(phone, g) is None
    monkeypatch.setattr(phone.svc.control, "raise_alert", real)
    OG.tick(phone.svc)
    assert goal_alert(phone, g)["status"] == "new"


def test_the_owners_words_are_not_shown_to_who_is_limited_to_projects(phone):
    from foundry_router.control_center import ControlError
    goals(phone)
    ingest(phone.c, task_obs(state="COMPLETE"))
    g = OG.add(phone.svc.db, "A private wish", "sprints_complete", "proj", ["T-1"], "me", phone.t)
    OG.tick(phone.svc)
    cc, aid = phone.svc.control, goal_alert(phone, g)["alert_id"]
    assert "A private wish" in str(cc.alerts([]))
    for own in (True, False):
        assert "A private wish" not in str(cc.alerts(["proj"], own_only=own))
        for act in (cc.acknowledge, cc.dismiss):
            with pytest.raises(ControlError):
                act(aid, "someone", ["proj"], own_only=own)
