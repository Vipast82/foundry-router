"""The cleaning of training data: by the name of a field as well as by the form of its
value, before a text is cut, and only with the list of known secrets at hand. Every secret here is
made up."""
import io
import json
import logging
import subprocess
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foundry_router import training_prep, training_prep_worker, training_vault, usage
from foundry_router.control_center import ControlCenter, ControlError
from foundry_router.db import Database
from foundry_router.pool import protocols
from foundry_router.secret_store import SecretStore
from foundry_training.redact import Redactor, SecretsUnknown, cut, known_from, scan

V = "Ab3xQ9zK7mP2vT5w"               # made up
OWN = 'kn own"secret/77'             # made up: one the process knows


@pytest.mark.parametrize("o", [
    {"password": V}, {"env": {"DB_PASSWORD": V}}, {"a": [{"clientSecret": V}]}, {"credentials": {"x": V}},
    {"password": ["first-one", V]}, {"input": json.dumps({"api_key": V})},
    json.dumps(json.dumps({"api_key": V})), f"password: '{V} {V}'", '{"password": "' + V + " " + V,
    f"https://joe:{V}@example.com/x", f"https://{V}@example.com", f"https://example.com/?key={V}",
    f"tool --password {V} -x", ["--token", V], f"curl -u joe:{V} https://example.com",
    {"name": "DB_PASSWORD", "value": V}, {"user": "joe", "pass": V}, {"element": "Password", "text": V},
    f"setx GAME_TOKEN {V}", f"export GAME_SECRET={V}", f'$env:GAME_PASSWORD = "{V}"', f"DEPLOY_KEY={V}{V}",
    f"Authorization: Basic {V}", '{"headers": {"Authorization": "token ' + V + '"}}',
    "fnd_" + V * 3, {"pin": {"password": 48151623}},
], ids=str)
def test_a_secret_is_taken_out_whatever_stands_around_it(o):
    clean, found = Redactor().obj({"x": o})
    s = json.dumps(clean)
    assert V not in s and "48151623" not in s and "REDACTED" in s and found.count
    assert scan(clean).items == []                          # a second pass finds nothing more


@pytest.mark.parametrize("o", [
    {"tokens": {"input": 5}, "max_tokens": 32768}, {"key": "Enter"}, {"token": "hello world", "logprob": -1.2},
    {"properties": {"password": {"type": "string", "description": "the password of the user"}}},
    {"password": "${DB_PASSWORD}"}, {"token_env": "GAME_TOKEN"}, {"name": "token_count", "value": "123456789"},
    "KEY=arrowdown MAP_KEY: forward_button", "see https://example.com:8080/a@b", "COMPASS = direction_finder",
    "the password is kept by the platform", "if token != expected_value:", "npm test -- --token-limit 200000",
], ids=str)
def test_what_is_no_secret_stays(o):
    clean, found = Redactor().obj({"x": o})
    assert clean == {"x": o} and found.items == []


def test_a_known_secret_is_found_in_json_and_in_an_address():
    for s in (OWN, json.dumps({"a": OWN}), json.dumps(json.dumps(OWN)), "kn%20own%22secret%2F77"):
        out = Redactor([OWN, json.dumps(OWN)[1:-1]]).text(f"a {s} b")
        assert "secret/77" not in out and "secret%2F77" not in out and out.startswith("a ")


def test_a_text_is_cut_without_leaving_half_a_word():
    s = "word " * 10 + "fnd_" + V * 3 + " end"
    for most in range(50, len(s)):
        c = cut(s, most)
        assert len(c) == most and ("fnd_" not in c or "fnd_" + V * 3 in c)
    assert cut(s, 500) == s and cut("", 5) == "" and len(cut("x" * 90, 30)) == 30


def test_every_place_that_cuts_cuts_whole_words(tmp_path):
    from foundry_coordinator import lead, telemetry
    from foundry_training.adapters import git as G
    key = "fnd_" + V * 3
    s = "a " * 99 + key + " b" * 200
    assert key[:12] not in telemetry._cap(s, 220) and len(telemetry._cap(s, 220)) == 220
    assert key[:12] not in lead._cut(s, 240)

    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=a", "-c", "user.email=a@example.com",
                               *a], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (tmp_path / "a.txt").write_text("one\n")
    git("add", "-A"), git("commit", "-qm", "one")
    (tmp_path / "a.txt").write_text("one\n" + key + "\n")
    git("add", "-A"), git("commit", "-qm", "two")
    whole = G.diff(str(tmp_path), "HEAD~1", "HEAD")[0]
    d, was_cut = G.diff(str(tmp_path), "HEAD~1", "HEAD", whole.index(key) + 20)
    assert was_cut and "fnd_" not in d


def test_what_the_lead_writes_down_is_cleaned_by_name_too():
    from foundry_coordinator.lead import LeadManager
    me = LeadManager.__new__(LeadManager)
    me._redactor_for = lambda pid: Redactor()
    assert me._red("game", {"n": 1, "env": {"DB_PASSWORD": V}, "t": ("a", "b")}) == {
        "n": 1, "env": {"DB_PASSWORD": "[REDACTED:secret]"}, "t": ["a", "b"]}
    me._redactor_for = lambda pid: 1 / 0
    assert V not in json.dumps(me._red("game", {"why": V}))


def test_a_worked_example_is_cleaned_with_what_the_process_knows(monkeypatch):
    from foundry_coordinator import work_cards
    monkeypatch.setenv("GAME_TOKEN", "horse-staple-77")
    assert work_cards._secret(["local a = 1", "-- horse-staple-77", "return a"]) == [False, True, False]


# ---- without the list of known secrets

def _svc(tmp_path, fn=lambda: {OWN}, **more):
    return SimpleNamespace(
        capture=SimpleNamespace(secrets_fn=fn, data_dir=tmp_path), db=Database(tmp_path / "m.sqlite"),
        config_store=SimpleNamespace(config=SimpleNamespace(training_capture=SimpleNamespace(
            allowed_email_domains=[]))), **more)


def test_a_locked_store_that_holds_something_is_a_list_that_cannot_be_read(tmp_path):
    st = SecretStore(tmp_path / "secrets.sqlite")
    svc = _svc(tmp_path, secret_store=st)
    assert training_vault.known_secrets(svc) == {OWN}             # nothing in it: nothing is missing
    st.initialize("correct horse battery")
    st.conn.execute("INSERT INTO secrets (grp, name, file, ciphertext, created_at) VALUES ('g','n','f',x'00',1)")
    assert training_vault.known_secrets(svc) == {OWN}             # unlocked
    st._key = None
    with pytest.raises(SecretsUnknown, match="locked"):
        training_vault.known_secrets(svc)
    with pytest.raises(SecretsUnknown) as e:
        known_from(lambda: {}[OWN])
    assert OWN not in str(e.value) and e.value.__cause__ is None
    assert e.value.__suppress_context__


def test_the_archive_copy_waits_for_the_list(tmp_path, monkeypatch):
    class Dest:
        def check(self):
            return ""
    monkeypatch.setattr(training_vault, "current_id", lambda *a: ("id1", ""))
    for fn, mode in ((lambda: {OWN}, "archive"), (lambda: 1 / 0, "hold")):
        g = training_vault.Gate(_svc(tmp_path, fn), dest=Dest(), owner=False)
        assert g.mode == mode and (mode == "archive" or "secrets cannot be read" in g.reason)


def test_the_dataset_waits_for_the_list_and_the_page_says_so(tmp_path, monkeypatch):
    from tests.test_training_prep import _args, _capture, _svc as prep_svc
    st = _capture(tmp_path)
    svc = prep_svc(tmp_path, st)
    svc.capture.secrets_fn = lambda: 1 / 0
    monkeypatch.setattr(training_prep, "leave_out", lambda svc: {"users": [], "projects": [], "clients": []})
    monkeypatch.setattr(training_prep.subprocess, "Popen", lambda *a, **k: pytest.fail("a build was started"))
    out = training_prep.start(svc)
    assert "waits" in out["refused"] and "secrets cannot be read" in out["refused"]
    assert "waits" in training_prep.status(svc)["run"]["error"]
    # and the worker builds nothing when the list does not arrive
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"")))
    training_prep_worker.main(_args(tmp_path, st) + ["--secrets-stdin"])
    run = json.loads((tmp_path / "training" / "prep-status.json").read_text(encoding="utf-8"))
    assert run["state"] == "error" and "did not arrive" in run["error"]
    assert not list(tmp_path.rglob("train.jsonl"))


def test_the_control_center_keeps_the_last_list_and_takes_nothing_in_without_one(tmp_path):
    now, lists = [1000.0], [{OWN}, None, {OWN, "horse-staple-77"}]
    cc = ControlCenter(Database(tmp_path / "a.sqlite"), secrets_fn=lambda: set(lists[0]), clock=lambda: now[0])
    assert OWN not in cc.redact({"a": OWN})["a"]
    lists.pop(0)
    now[0] += 61
    assert OWN not in cc.redact({"a": OWN})["a"]                  # the list cannot be read: the last one
    lists.pop(0)
    now[0] += 61
    assert "horse" not in cc.redact({"a": "horse-staple-77"})["a"]
    cc = ControlCenter(Database(tmp_path / "b.sqlite"), secrets_fn=lambda: 1 / 0, clock=lambda: now[0])
    with pytest.raises(ControlError) as e:
        cc.redact({"a": "b"})
    assert e.value.status == 503


# ---- the tool call log

def _logged(tmp_path, args, **kw):
    db = Database(tmp_path / "t.sqlite")
    usage.RequestLogger(db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, ok=True, arguments=args, **kw)
    usage.written()
    return db.query_one("SELECT arguments FROM tool_call_log ORDER BY id DESC LIMIT 1")["arguments"]


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(usage, "arguments_left_out", {"n": 0, "why": "", "ts": ""})
    yield usage.set_known_secrets
    usage.set_known_secrets(None)


def test_arguments_are_cleaned_before_they_are_logged(tmp_path, known):
    known(lambda: {OWN})
    code = f'print("hi")\nx = 1  # {OWN}'
    a = json.loads(_logged(tmp_path, {"code": code, "env": {"DB_PASSWORD": V}, "n": 1}, executes_code=True))
    assert a["env"] == {"DB_PASSWORD": "[REDACTED:secret]"} and a["n"] == 1
    assert a["code"] == 'print("hi")\nx = 1  # [REDACTED:known-secret]'
    big = _logged(tmp_path, {"code": "y = 1\n" * 40000, "password": V}, executes_code=True)
    assert "truncated" in big and V not in big and len(big) < 20100
    half = _logged(tmp_path, {"q": "a " * 980 + "fnd_" + V * 3 + " b" * 9000})
    assert "fnd_" not in half and "truncated" in half


def test_only_what_breaks_the_cleaning_is_left_out_counted_and_named(tmp_path, known, monkeypatch):
    known(lambda: 1 / 0)                     # kept with a mark, and cleaned once more (test_clean_again_v429.py)
    assert json.loads(_logged(tmp_path, {"q": "a b", "password": V})) == {"q": "a b", "password": "[REDACTED:secret]"}
    assert usage.arguments_left_out["n"] == 0
    known(lambda: set())
    monkeypatch.setattr(Redactor, "obj", lambda *a, **k: 1 / 0)
    assert json.loads(_logged(tmp_path, {"q": V})) == {"left_out": "cleaning failed (ZeroDivisionError)"}
    assert usage.arguments_left_out["n"] == 1


def test_the_page_gets_the_count_and_the_router_hands_over_its_list(known, tmp_path, monkeypatch):
    from foundry_router.main import create_app
    with TestClient(create_app(tmp_path / "config.yaml", tmp_path / "foundry.sqlite")) as client:
        svc = client.app.state.services
        monkeypatch.setenv("FOUNDRY_TEST_TOKEN", OWN)           # the router's own list has it
        usage._secrets_read = (0.0, None)
        log = usage.RequestLogger(svc.db, "P", "P", "agent", "q")
        log.record_tool_call("run", "box", 1, False, error=f"refused {OWN}", arguments={"q": OWN})
        with monkeypatch.context() as m:
            m.setattr(Redactor, "obj", lambda *a, **k: 1 / 0)
            log.record_tool_call("run", "box", 1, True, arguments={"q": OWN})
        d = client.get("/admin/api/tool_calls").json()
        assert d["arguments_left_out"]["n"] == 1 and "secret/77" not in json.dumps(d)
        assert d["tool_calls"][1]["error"] == "refused [REDACTED:known-secret]"
        assert log.tool_calls[0]["error"] == "refused [REDACTED:known-secret]"
        page = client.get("/ui").text
        assert "arguments_left_out" in page


def test_broken_arguments_are_logged_by_their_length_only(caplog):
    with caplog.at_level(logging.WARNING):
        assert protocols._parse_arguments('{"password": "' + V) == {}
    assert V not in caplog.text and "characters" in caplog.text
    assert protocols._parse_arguments('{"a": 1}') == {"a": 1}


def test_cleaning_a_long_text_stays_quick():
    s = '{"path": "src/a.lua", "key": "value", "n": 12} local value = items[index] -- tokens: 5\n' * 12000
    t = time.perf_counter()
    assert Redactor().text(s) == s
    assert time.perf_counter() - t < 10
