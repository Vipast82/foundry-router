"""v0.181.426: what a save tells about the connections. A setting written with the default it had
is no change, and one save is one message, however many connections it changed."""

import json

from foundry_router import connections
from tests.test_caching_v406 import Env, raw

A = {"name": "one", "type": "openai-compatible", "url": "http://192.0.2.1:8000/v1",
     "flavor": "llamacpp"}
B = {"name": "two", "type": "ollama", "url": "http://192.0.2.2:11434"}
PAID = {"name": "api", "type": "openai-compatible", "url": "https://api.openai.com/v1",
        "api_key": "sk-1"}


def open_alerts(e):
    return e.cc.alerts(None, "open", 50)


def test_a_default_that_is_now_written_is_no_change(tmp_path):
    e = Env(tmp_path / "g.sqlite")
    full = {**A, "skip_models": [], "models": [], "enabled": True, "priority": 100,
            "queue_timeout_seconds": 300, "max_concurrent": None}
    assert connections.changes(raw(A, B), raw(full, {**B, "skip_models": []})) == []
    assert connections.changes(raw(full), raw(A)) == []
    assert connections.tell(e.svc, raw(A, B), raw(full, {**B, "skip_models": []})) == 0
    assert open_alerts(e) == []
    # one that differs from the default is told, written or taken out
    assert connections.changes(raw(A), raw({**full, "skip_models": ["m"]})) == [
        ("one", "changed", ["skip_models"])]
    assert connections.changes(raw({**A, "enabled": False}), raw(A)) == [
        ("one", "changed", ["enabled"])]


def test_a_value_from_the_environment_is_compared_too():
    odd = {**A, "max_concurrent": "${SLOTS}"}
    assert connections.changes(raw(odd), raw({**odd, "skip_models": []})) == []
    assert connections.changes(raw(odd), raw({**odd, "priority": 5})) == [
        ("one", "changed", ["priority"])]
    assert connections.changes(raw(odd), raw({**odd, "max_concurrent": "${MORE}"})) == [
        ("one", "changed", ["max_concurrent"])]


def test_one_save_is_one_message_that_names_them(tmp_path):
    e = Env(tmp_path / "g.sqlite")
    assert connections.tell(e.svc, raw(A, B), raw({**A, "priority": 3}, {**B, "enabled": False}),
                            "by the owner") == 2
    [told] = open_alerts(e)
    assert told["title"] == "2 connections changed: one, two" and told["severity"] == "info"
    text = json.dumps(told, default=str)
    assert "one: Changed by the owner. Settings: priority." in text
    assert "two: Changed by the owner. Settings: enabled." in text


def test_a_paid_or_a_new_one_among_them_is_a_warning(tmp_path):
    e = Env(tmp_path / "g.sqlite")
    connections.tell(e.svc, raw(A, PAID), raw({**A, "priority": 3}, {**PAID, "api_key": "sk-2"}),
                     "by the owner")
    [told] = open_alerts(e)
    text = json.dumps(told, default=str)
    assert told["severity"] == "warning" and "sk-" not in text
    assert "api: Changed by the owner. Settings: api_key (another key). Its calls count as paid" in text
    many = [{**B, "name": f"n{i}"} for i in range(8)]
    assert connections.tell(e.svc, raw(B), raw(*many), "by the owner") == 9
    [more] = [a for a in open_alerts(e) if a["title"].startswith("9 ")]
    assert more["title"] == "9 connections changed: two, n0, n1, n2, n3, n4 ..."
    assert more["severity"] == "warning" and "n7: Added by the owner." in more["detail"]
    assert "two: Removed by the owner." in more["detail"]
