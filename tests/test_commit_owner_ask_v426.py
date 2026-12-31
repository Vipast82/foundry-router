"""v0.181.426: the question whose commit it is has no recommended option, and it reaches the owner
all the same: one message to the phone with a button for each choice, and a line in the Inbox. The
coordinator is a real one on a made-up game; ntfy is a stand-in."""
import json

from foundry_coordinator import bookkeeping as BK
from foundry_coordinator import states as S
from foundry_coordinator.decision_policy import PARK
from foundry_coordinator.telemetry import TelemetryBridge
from tests.coordinator.test_commit_owner_v368 import _asked
from tests.test_alert_buttons_v413 import control, phone  # noqa: F401
from tests.test_control_center import ingest


def test_the_owner_gets_one_message_with_the_choices(phone, tmp_path, monkeypatch):  # noqa: F811
    c, root, row = _asked(tmp_path, monkeypatch)
    P, t = c.projects["game"], c.store.task("game", "T1")
    assert t["state"] == S.BLOCKED and not row["recommended"] and row["deadline_ts"] is None
    bridge = TelemetryBridge([P], c.store.path, foundry=None, use_events=False)
    obs = json.loads(json.dumps(bridge._task_obs(P, t, [], []), default=str))
    assert "lifecycle_error" not in obs and len(obs["decisions"]) == 1
    for _ in range(3):                                           # said again on every round
        ingest(phone.c, obs)
        phone.al.tick()
    assert len(phone.sent) == 1, [m["text"][:200] for m in phone.sent]
    options = [BK.NOT_OURS, BK.OURS, PARK]
    text = phone.sent[0]["text"]
    assert "Is this T1's work?" in text and "docs/owner.md" in text
    assert all(f"{n}. {o}" in text for n, o in enumerate(options, 1))
    assert len(phone.buttons(phone.sent[0])) == 3
    waits = phone.al.cc.decisions_inbox(["game"])["decisions"]
    assert [(d["decision_id"], d["options"]) for d in waits] == [(row["decision_id"], options)]
    alerts = phone.svc.db.query("SELECT kind FROM cc_alerts WHERE kind='decision' AND status='new'")
    assert len(alerts) == 1
    # one press is the answer
    assert phone.press(phone.buttons(phone.sent[0])[0]).status_code == 200
    (a,) = phone.answers()
    p = json.loads(a["payload"])
    assert p["decision_id"] == row["decision_id"] and BK.NOT_OURS in json.dumps(p)


def test_while_the_lead_has_the_question_the_owner_gets_no_message(phone, tmp_path, monkeypatch):  # noqa: F811
    c, root, row = _asked(tmp_path, monkeypatch)
    ev = json.loads(row["evidence"])
    put = lambda **kw: c.store.x("UPDATE decisions SET evidence=? WHERE decision_id=?",            # noqa: E731
                                 (json.dumps({**ev, **kw}), row["decision_id"]))
    P = c.projects["game"]
    bridge = TelemetryBridge([P], c.store.path, foundry=None, use_events=False)

    def said():
        ingest(phone.c, json.loads(json.dumps(bridge._task_obs(P, c.store.task("game", "T1"), [], []), default=str)))
        phone.al.tick()
        return len(phone.sent), len(phone.al.cc.decisions_inbox(["game"])["decisions"])
    put(asks="lead")
    assert said() == (0, 0)
    # the Lead gave it back, and this project has no code review: now it is the owner's
    monkeypatch.setattr(c, "_lead_on", lambda P: True)
    c.store.merge_data("game", "T1", lead_handback={row["decision_id"]: 1})
    assert c._judge_in_review(P, c.store.task("game", "T1"), row["decision_id"]) is False
    assert said() == (1, 1)
