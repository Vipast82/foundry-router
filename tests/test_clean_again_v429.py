"""While the secret store is locked, what the router keeps is cleaned with what it knows and marked;
after the unlock it is cleaned once more, before anything for training takes it. Nothing is pruned
or copied meanwhile, and nothing is lost by a restart. Every secret here is made up."""
import asyncio
import json
import sqlite3
import time
import zlib

import pytest
from fastapi.testclient import TestClient

from foundry_router import (capture as C, clean_again, interventions, training_archive as ta, training_prep,
                            training_prep_worker, training_vault, usage)
from foundry_router.config import TrainingCaptureConfig
from foundry_router.configops import secret_values
from foundry_router.control_center import CONTRACT, ControlCenter
from foundry_router.db import Database
from foundry_router.media import MediaService
from foundry_router.pool.protocols import ChatResult
from foundry_router.secret_store import SecretStore
from foundry_training.adapters import foundry as FA
from tests.test_training_data_safety_v297 import _arc, _count, _old_rows, _prune, _svc as _base

OWN = "orchard seven" + " lamp-41"         # made up, with a space: no pattern finds it
PASS = "correct horse battery"


class Router:
    """The parts of a router that keep texts, over one data folder; `again()` is a restart."""

    def __init__(self, tmp_path, **kw):
        self.tmp, self.kw, self.n = tmp_path, kw, 0
        self.arc = _arc(tmp_path)
        self.svc = None
        self.again(first=True)

    def again(self, first=False):
        if self.svc is not None:
            self.close()
        svc, cfg = _base(self.tmp, str(self.arc), init=first, **self.kw)
        conf = svc.config_store.config
        conf.training_capture = TrainingCaptureConfig(**{k: v for k, v in vars(cfg).items()
                                                         if k in TrainingCaptureConfig.model_fields})
        conf.model_dump = lambda: {}
        svc.capture.get_config = lambda: conf.training_capture
        svc.secret_store = SecretStore(self.tmp / "secrets.sqlite")
        if first:
            svc.secret_store.initialize(PASS)
            svc.secret_store.define("game", "DEPLOY", "deploy.txt")
            svc.secret_store.set_value("game", "DEPLOY", OWN)
        svc.capture.secrets_fn = lambda: secret_values(svc)
        svc.control = ControlCenter(svc.db, secrets_fn=lambda: secret_values(svc))
        svc.clean_again = clean_again.CleanAgain(svc)
        svc.media = MediaService(svc)
        usage.set_known_secrets(lambda: secret_values(svc))
        svc.db.log_event("info", "main", clean_again.Older.START)
        self.svc = svc
        return svc

    def without_the_number_of_the_rules(self):
        """The same rows, and nothing that says which were cleaned in full."""
        self.close()
        for path, tables in ((self.svc.db.path, ("clean_again",)),
                             (self.svc.capture.store.path, ("clean_again", "clean_again_blobs", "clean_rules"))):
            c = sqlite3.connect(path)
            for t in tables:
                c.execute(f"DROP TABLE IF EXISTS {t}")
            if len(tables) == 1:
                c.execute("DELETE FROM kv WHERE key=?", (clean_again.KV,))
            c.commit()
            c.close()
        self.svc = None
        return self.again()

    def close(self):
        self.svc.clean_again.stop()
        usage.written()
        self.svc.capture.store.flush()
        self.svc.capture.store.conn.close()
        self.svc.secret_store.conn.close()
        self.svc.db.close()

    def call(self, text, **more):
        C.reset_request()
        cap = self.svc.capture
        tok = cap.begin_call("strata", persona="", purpose=None)
        cap.finish_call(tok, model="m", backend="strata", messages=[{"role": "user", "content": text, **more}],
                        tools=None, settings={}, result=ChatResult(content=f"you said {text}"))
        cap.store.flush()

    def part(self, text):
        self.n += 1
        return self.svc.control.ingest({"contract": CONTRACT, "source": {"id": "bridge:t", "kind": "bridge"}, "observations": [
            {"type": "session", "id": "s1", "project_id": "game", "title": "t"},
            {"type": "part", "id": f"p{self.n}", "message_id": "m1", "session_id": "s1", "project_id": "game", "kind": "text",
             "raw_type": "text", "text": text, "ts": time.time()}]}, {})

    def tool(self, text, **kw):
        usage.RequestLogger(self.svc.db, "P", "P", "agent", "q").record_tool_call(
            "run", "box", 1, False, error=f"refused {text}", arguments={"q": text, "n": 1}, **kw)
        usage.written()

    def unlock(self):
        self.svc.secret_store.unlock(PASS)
        for x in (self.svc.capture, self.svc.control):           # a minute later
            x._secrets = (0.0 if x is self.svc.control else 1.0, x._secrets[1])
        usage._secrets_read = (0.0, usage._secrets_read[1])

    def clean(self, look=1):
        for _ in range(look):
            self.svc.clean_again.look()
            t = self.svc.clean_again._thread
            if t is not None:
                t.join(30)
        assert self.svc.clean_again.error == ""

    def stored(self):
        """Every text the two databases hold, but for a job's answer: that is the model's."""
        out = []
        answer = {r[i] for r in self.svc.db._conn.execute("SELECT error, result_text FROM media_jobs") for i in (0, 1)}
        for db in (self.svc.db._conn, self.svc.capture.store.conn):
            for t in [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE "
                                               "'CREATE VIRTUAL%'")]:
                for row in db.execute(f'SELECT * FROM "{t}"'):
                    for v in tuple(row):
                        if isinstance(v, bytes):
                            try:
                                v = zlib.decompress(v).decode("utf-8", "replace")
                            except zlib.error:
                                continue
                        if v not in answer:
                            out.append(str(v))
        return "\n".join(out)


@pytest.fixture
def router(tmp_path):
    r = Router(tmp_path, include_unbound=True, enabled=True)
    yield r
    r.close()
    usage.set_known_secrets(None)


def _fill(r):
    r.call(f"use {OWN} here")
    r.call(json.dumps({"a": json.dumps({"q": OWN})}))
    r.part(f"it is {OWN}.")
    r.tool(OWN)
    jid = r.svc.media.new_tool_row("tool", "box", "draw", {"q": OWN})
    r.svc.media.finish_tool_row(jid, status="failed", error=f"no {OWN}")
    interventions.record(r.svc.db, conversation_key="k", persona="P", kind="advisor")
    interventions.fill_next(r.svc.db, "k", f"I use {OWN}", [{"function": {"name": "f", "arguments": {"q": OWN}}}])


def test_with_every_secret_known_nothing_is_marked(router):
    _fill(router)
    router.svc.clean_again.look()
    assert OWN not in router.stored() and "orchard" not in router.stored()
    assert clean_again.waiting(router.svc)["n"] == 0 and clean_again.line(router.svc) == ""
    assert training_vault.waits(router.svc) == "" and router.svc.clean_again._thread is None
    assert not router.svc.db.query("SELECT name FROM sqlite_temp_master WHERE type='trigger'")
    assert not router.svc.db.query("SELECT name FROM sqlite_master WHERE name='clean_again'")


@pytest.mark.parametrize("restarts", [0, 1, 2])
def test_what_was_written_while_locked_is_cleaned_right_after_the_unlock(router, restarts):
    router.again()                                                 # locked, as after every restart
    router.svc.clean_again.look()
    _fill(router)
    for _ in range(restarts):
        router.again()
        router.svc.clean_again.look()
        router.call(f"and {OWN} again")
    assert OWN in router.stored()                                  # it can not be known yet
    w = clean_again.waiting(router.svc)
    assert w["calls"] == 3 + restarts and w["records"] >= 2 and w["tools"] == 3
    line = clean_again.line(router.svc)
    assert "secret store is locked" in line and f"{3 + restarts} captured calls" in line and "3 rows of the logs" in line
    assert OWN not in line
    before = router.svc.db.query_one("SELECT COUNT(*) AS n FROM tool_call_log")["n"]
    router.unlock()
    assert "cleaned once more now" in clean_again.line(router.svc)
    router.clean(2)
    s = router.stored()
    assert OWN not in s and "lamp-41" not in s and "[REDACTED:known-secret]" in s
    assert clean_again.waiting(router.svc)["n"] == 0 and clean_again.line(router.svc) == ""
    rows = router.svc.capture.records()
    assert len(rows) == 3 + restarts and rows[0]["body"]["request"]["messages"][0]["content"] == "use [REDACTED:known-secret] here"
    assert json.loads(json.loads(rows[1]["body"]["request"]["messages"][0]["content"])["a"]) == {"q": "[REDACTED:known-secret]"}
    row = router.svc.db.query_one("SELECT * FROM tool_call_log")
    assert json.loads(row["arguments"]) == {"q": "[REDACTED:known-secret]", "n": 1} and before == 1
    assert row["error"] == "refused [REDACTED:known-secret]"
    act = json.loads(router.svc.db.query_one("SELECT next_action FROM interventions")["next_action"])
    assert act["text"] == "I use [REDACTED:known-secret]"


def test_a_list_that_was_whole_stays_whole_when_the_store_is_locked_again(router):
    _fill(router)
    router.svc.secret_store.lock()
    for x in (router.svc.capture, router.svc.control):
        x._secrets = (1.0, x._secrets[1])
    usage._secrets_read = (1e-9, usage._secrets_read[1])
    _fill(router)
    assert OWN not in router.stored() and "lamp-41" not in router.stored()
    assert clean_again.waiting(router.svc)["calls"] == 3           # a value set since is not known: marked


def test_nothing_known_at_all_still_says_what_is_missing():
    from foundry_training.redact import Known, known_from
    got = Known()
    got.missing = "the secret store is locked"
    assert known_from(lambda: got).missing == got.missing and known_from(None).missing == ""


def test_a_stop_in_the_middle_loses_nothing(router, monkeypatch):
    router.again()
    router.svc.clean_again.look()
    for i in range(6):
        router.call(f"{i} {OWN}")
        router.part(f"{i} {OWN}")
    router.unlock()
    store = router.svc.capture.store
    from foundry_training.redact import Blank
    blank = Blank({OWN})
    assert store.clean_step(blank, 0) == 1 and clean_again._row_step(router.svc.db, blank, 0) == 1
    with monkeypatch.context() as m:                               # the disk fails while one is written
        m.setattr(store.blobs, "_cache", {}, raising=False)
        real = store._tx

        class Broken:
            def __enter__(self):
                self.t = real()
                self.c = self.t.__enter__()
                return self

            def execute(self, sql, *a):
                if sql.startswith("DELETE"):
                    raise sqlite3.OperationalError("disk I/O error")
                return self.c.execute(sql, *a)

            def executemany(self, *a):
                return self.c.executemany(*a)

            def __exit__(self, *e):
                return self.t.__exit__(*e)
        m.setattr(store, "_tx", Broken)
        with pytest.raises(sqlite3.OperationalError):
            store.clean_step(blank, 0)
    assert store.again_waiting() == (5, 0)
    router.again()
    assert clean_again.waiting(router.svc)["calls"] == 5 and len(router.svc.capture.records()) == 1
    router.unlock()
    router.clean(2)
    rows = router.svc.capture.records()
    assert [r["body"]["request"]["messages"][0]["content"] for r in rows] == [f"{i} [REDACTED:known-secret]" for i in range(6)]
    assert OWN not in router.stored()
    assert router.svc.db.query_one("SELECT COUNT(*) AS n FROM cc_parts")["n"] == 6


def test_a_version_without_marks_leaves_them_alone(router):
    """It knows neither the tables nor the triggers: it writes as ever, and its rows stay readable."""
    router.again()
    router.svc.clean_again.look()
    long = f"use {OWN} " + "and go on " * 200                      # kept once, apart from the record
    router.call(long)
    store = router.svc.capture.store
    body = store.conn.execute("SELECT body FROM capture_records").fetchone()[0]
    old = sqlite3.connect(store.path)                              # a record that points at the same text
    old.execute("INSERT INTO capture_records (record_uid, ts, kind, body, redaction) VALUES ('old', ?, 'backend_call', ?, '{}')",
                (time.time(), body))
    old.commit()
    old.close()
    db = sqlite3.connect(router.svc.db.path)
    db.execute("INSERT INTO tool_call_log (ts, tool, server, ok, arguments) VALUES ('2026-01-01 00:00:00', 't', 's', 1, '{}')")
    db.commit()
    db.close()
    router.again()                                                 # it was back, and this one is again
    router.unlock()
    router.clean(2)
    rows = router.svc.capture.records()
    store = router.svc.capture.store
    assert [r["record_uid"] == "old" for r in rows] == [False, True]
    assert rows[1]["body"]["request"]["messages"][0]["content"] == long.replace(OWN, "[REDACTED:known-secret]")
    texts = [zlib.decompress(r[0]).decode() for r in store.conn.execute("SELECT z FROM blobs")]
    assert texts and not [t for t in texts if "lamp-41" in t]      # the text both point at


# ---- no mark does not say that a row is clean

def _marks(r):
    return [len(r.svc.db.query("SELECT 1 FROM sqlite_master WHERE name='clean_again'")) and r.svc.db.query(
        "SELECT * FROM clean_again"), r.svc.capture.store.ro_query("SELECT * FROM clean_again")]


def test_rows_without_the_number_of_the_rules_are_cleaned_before_anything_takes_them(router):
    """Rows without a mark and without the number of the rules. The marks alone would say all is well."""
    router.again()
    _fill(router)
    long = f"use {OWN} " + "and go on " * 200
    router.call(long)
    svc = router.without_the_number_of_the_rules()
    store = svc.capture.store
    assert _marks(router) == [0, []] and OWN in router.stored()
    w = clean_again.waiting(svc)
    assert w["calls"] >= 4 and w["tables"]["tool_call_log"] and w["tables"]["cc_parts"] and w["tables"]["interventions"]
    assert svc.capture.records() == [] and list(FA.from_db(str(store.path))) == [] == list(_rows(str(store.path)))
    router.unlock()
    assert "cleaned once more" in training_vault.waits(svc) and training_vault.gate(svc).mode == "hold"
    assert ta.run(svc)["capture"]["waits"] and not list(router.arc.rglob("capture.sqlite*"))
    router.clean(3)
    s = router.stored()
    assert OWN not in s and "lamp-41" not in s and clean_again.waiting(svc)["n"] == 0 and clean_again.line(svc) == ""
    assert training_vault.waits(svc) == "" and len(svc.capture.records()) >= 4
    texts = [r["body"]["request"]["messages"][0]["content"] for r in svc.capture.records()
             if "messages" in r["body"].get("request", {})]
    assert texts[0] == "use [REDACTED:known-secret] here" and texts[-1] == long.replace(OWN, "[REDACTED:known-secret]")
    # it is done once: the next start finds the number of the rules
    router.again()
    assert clean_again.waiting(router.svc)["n"] == 0


def test_rows_written_while_another_router_ran_wait_too(router):
    router.call("first")
    router.part("first")
    router.tool("first")
    router.again()
    assert clean_again.waiting(router.svc)["n"] == 0
    router.close()
    svc, router.svc = router.svc, None
    db, c = sqlite3.connect(svc.db.path), sqlite3.connect(svc.capture.store.path)
    db.execute("INSERT INTO event_log (ts, level, source, message) VALUES ('t', 'info', 'main', 'foundry-router started')")
    db.execute("UPDATE cc_parts SET text=?", (f"again {OWN}",))    # in the place of a row that was clean
    c.execute("INSERT INTO capture_records (record_uid, ts, kind, body, redaction) VALUES ('x', 2e9, 'backend_call', ?, '{}')",
              (json.dumps({"request": {"messages": [{"role": "user", "content": OWN}]}}),))
    c.execute("INSERT INTO blobs (sha, z, n) VALUES ('ff', ?, 9)", (zlib.compress(json.dumps(OWN).encode()),))
    for x in (db, c):
        x.commit()
        x.close()
    router.again()
    w = clean_again.waiting(router.svc)
    assert w["calls"] == 1 and w["tables"]["cc_parts"] and w["texts"]
    assert len(router.svc.capture.records()) == 1                  # the one that was clean before can be read
    router.unlock()
    router.clean(3)
    assert OWN not in router.stored() and clean_again.waiting(router.svc)["n"] == 0


def test_a_raised_number_of_the_rules_makes_everything_wait_once_more(router, monkeypatch):
    from foundry_training import redact
    _fill(router)
    router.again()
    assert clean_again.waiting(router.svc)["n"] == 0
    router.close()
    router.svc = None
    monkeypatch.setattr(redact, "RULES", redact.RULES + 1)
    monkeypatch.setattr(clean_again, "RULES", redact.RULES)
    router.again()
    assert clean_again.waiting(router.svc)["calls"] == 3 and clean_again.waiting(router.svc)["tables"]["cc_parts"]
    router.unlock()
    router.clean(3)
    router.again()
    assert clean_again.waiting(router.svc)["n"] == 0


def test_the_start_reads_no_table_whatever_its_size_and_the_rest_is_shown(router, monkeypatch):
    router.again()
    for i in range(60):
        router.part(f"{i} {OWN}")
    for i in range(30):
        router.call(f"{i} {OWN} " + f"text {i} " * 100)
    svc = router.without_the_number_of_the_rules()
    router.close()
    steps = []
    real, tx = sqlite3.connect, clean_again.Older.__init__

    def connect(*a, **k):
        con = real(*a, **k)
        con.set_progress_handler(lambda: steps.append(1) and None, 1000)
        return con
    router.svc = None
    with monkeypatch.context() as m:
        m.setattr(clean_again.Older, "__init__", lambda self, db: (db._conn.set_progress_handler(
            lambda: steps.append(1) and None, 100), tx(self, db), db._conn.set_progress_handler(None, 0))[1])
        svc = router.again()
    assert len(steps) < 60                                         # some hundred steps of SQLite, not one per row
    router.unlock()
    from foundry_training.redact import Blank
    blank, seen = Blank({OWN}), []
    while svc.clean_again.older.step(blank, 0) or svc.capture.store.older_step(blank, 0):
        seen.append(clean_again.waiting(svc)["n"])
        if len(seen) == 20:                                        # a break in the middle: it goes on there
            svc = router.again()
            assert clean_again.waiting(svc)["n"] == seen[-1]
            router.unlock()
    assert len(seen) > 100 and seen[-1] < seen[60] < seen[25] and OWN not in router.stored()


# ---- what a model reads stays as it is

def test_a_jobs_error_reaches_the_model_as_the_tool_gave_it(router):
    from foundry_router import tool_media
    said = "password: must be between 8 and 64 letters; unknown voice " + "tok" + f"en: whisper-v3_large2 ({OWN})"
    svc = router.svc
    router.again()
    svc = router.svc
    svc.clean_again.look()
    jid = svc.media.new_tool_row("tool_job", "box", "draw", {"q": OWN})
    svc.media.finish_tool_row(jid, status="failed", error=said)
    assert said in tool_media._job_text(svc.media.get(jid), None)
    router.unlock()
    router.clean(3)
    assert svc.media.get(jid)["error"] == said and said in tool_media._job_text(svc.media.get(jid), None)
    assert OWN not in svc.media.get(jid)["params"]
    line = training_vault.redactor(svc)({"table": "media_jobs", "row": svc.media.get(jid)})
    assert OWN not in json.dumps(line)                             # its copy for the archive
    job = [r for r in svc.capture.store.query("SELECT body FROM capture_records")]
    assert OWN not in json.dumps(job)


def test_an_order_to_a_session_and_its_draft_are_sent_as_they_were_typed(router):
    router.again()
    svc = router.svc
    svc.clean_again.look()
    now = time.time()
    svc.db.execute("INSERT INTO cc_actions (action_id, idem_key, kind, payload, status, created_ts) VALUES "
                   "('a', 'i', 'message', ?, 'accepted', ?)", (json.dumps({"text": f"use {OWN}"}), now))
    svc.db.execute("INSERT INTO cc_drafts (actor, target, text, updated_ts) VALUES ('me', 't', ?, ?)", (f"use {OWN}", now))
    svc.db.execute("UPDATE cc_actions SET status='claimed'")
    svc = router.without_the_number_of_the_rules()
    router.unlock()
    router.clean(3)
    assert clean_again.waiting(svc)["n"] == 0
    assert json.loads(svc.db.query_one("SELECT payload FROM cc_actions")["payload"])["text"] == f"use {OWN}"
    assert svc.db.query_one("SELECT text FROM cc_drafts")["text"] == f"use {OWN}"


def test_every_table_the_second_cleaning_changes_is_named_here(router):
    """A table that holds what goes back into a request must not get on this list."""
    assert set(clean_again.tables(router.svc.db)) == {
        "cc_action_log", "cc_alert_log", "cc_alerts", "cc_artifacts", "cc_build_runs", "cc_coord_events", "cc_lane_state",
        "cc_lane_units", "cc_messages", "cc_parts", "cc_pending", "cc_project_status", "cc_sessions", "cc_snapshots",
        "cc_sources", "cc_tasks", "cc_transitions", "interventions", "media_jobs", "request_log", "tool_call_log"}
    assert clean_again.tables(router.svc.db)["media_jobs"][1] == ["params"]


# ---- the list of known secrets says what it does not hold

NEW = "violet nine" + " stone-72"


def test_a_value_that_was_just_set_is_known_at_once(router):
    _fill(router)                                                  # every list was read just now
    st = router.svc.secret_store
    st.define("game", "TWO", "two.txt")
    st.set_value("game", "TWO", NEW)
    router.call(f"use {NEW}")
    router.part(f"use {NEW}")
    router.tool(NEW)
    assert NEW not in router.stored() and "stone-72" not in router.stored()
    # ... and one that is gone is still taken out of what runs now
    st.delete("game", "TWO")
    router.call(f"late {NEW}")
    router.part(f"late {NEW}")
    router.tool(f"late {NEW}")
    assert NEW not in router.stored()


def test_every_change_of_a_secret_says_so(tmp_path):
    from foundry_router import gateway_admin, meridian_auth, mg_hooks
    from foundry_router.config import ConfigStore
    from foundry_router.tools.mcp_client import MCPManager
    from foundry_training import redact
    db = Database(tmp_path / "a.sqlite")
    st = SecretStore(tmp_path / "s.sqlite")
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    conf = ConfigStore(tmp_path / "config.yaml")
    conf.load()
    st.initialize(PASS)
    mcp = MCPManager.__new__(MCPManager)
    mcp.db = db
    pw = "abcd-efgh-" + "ijkl-mnop"
    for n, what in enumerate((lambda: st.lock(), lambda: st.unlock(PASS),
                 lambda: (st.define("g", "A", "a.txt"), st.set_value("g", "A", NEW)), lambda: st.clear("g", "A"), lambda: st.delete("g", "A"),
                 lambda: st.stage_studio_password("m", "ab12cd34", pw, "", "s1"), lambda: st.drop_studio_password("m"),
                 lambda: st.hold_slot_key("m", "ab12cd34", "k" * 24, "h"), lambda: st.drop_slot_key("m"),
                 lambda: st.change_passphrase(PASS, PASS + " two"),
                 lambda: conf.save(lambda raw: raw.update(server={})), conf.load, conf.reexpand,
                 lambda: mcp.set_secret("box", NEW), lambda: mcp.set_secret("box", ""),
                 lambda: gateway_admin.set_inspect_settings(db, "http://192.0.2.1", NEW),
                 lambda: meridian_auth.set_auth_settings(db, "http://192.0.2.1", NEW), lambda: mg_hooks.set_secret(db, NEW))):
        was = redact.rev()
        what()
        assert redact.rev() > was, n
    db.close()


def test_a_value_that_cannot_be_opened_is_named_and_everything_waits(router):
    st = router.svc.secret_store
    st.stage_studio_password("slot-1", "ab12cd34", "abcd-efgh-" + "ijkl-mnop", "", "s1")
    st.hold_slot_key("slot-2", "ab12cd34", "k1" * 12, "h")
    st.set_value("game", "OTHER", NEW)
    assert st.known_values() >= {OWN, NEW} and st.known_values().missing == ""
    st.conn.execute("UPDATE studio_passwords SET ciphertext=x'00'")
    st.conn.execute("UPDATE slot_key_deliveries SET ciphertext=x'00'")
    st.conn.execute("UPDATE secrets SET ciphertext=x'00' WHERE name='OTHER'")
    st._changed()
    why = st.known_values().missing
    assert "secret game/OTHER" in why and "Studio password of slot-1" in why and "slot key of slot-2" in why
    assert OWN in st.known_values() and NEW not in why
    router.call(f"use {NEW}")
    router.part(f"use {NEW}")
    w, line = clean_again.waiting(router.svc), clean_again.line(router.svc)
    assert w["calls"] == 1 and w["tables"]["cc_parts"] and "game/OTHER" in line and "slot-1" in line
    router.clean(2)
    assert clean_again.waiting(router.svc)["n"] == w["n"]          # no mark goes with a list that is short
    st.set_value("game", "OTHER", NEW)
    st.drop_studio_password("slot-1")
    st.drop_slot_key("slot-2")
    router.clean(2)
    assert clean_again.waiting(router.svc)["n"] == 0 and NEW not in router.stored()


def test_tokens_in_the_routers_own_table_are_known(router):
    db = router.svc.db
    db.kv_set("mcp_secret:box", json.dumps({"header": "Authorization", "token": NEW}))
    db.kv_set("gateway_inspect_token", "lily two" + " fern-3")
    db.kv_set("meridian_auth_token", "pine six" + " moss-8")
    db.kv_set("tokens_of_today", json.dumps({"n": "12345678901"}))
    vals = secret_values(router.svc)
    assert {NEW, "lily two" + " fern-3", "pine six" + " moss-8"} <= vals and vals.missing == "" and "12345678901" not in vals
    db.execute("ALTER TABLE kv RENAME TO kv_gone")
    assert "tokens in the router's database cannot be read" in secret_values(router.svc).missing
    db.execute("ALTER TABLE kv_gone RENAME TO kv")


def test_a_key_file_that_cannot_be_read_takes_nothing_away(tmp_path, monkeypatch):
    from foundry_router import config, provider_keys
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    store = config.ConfigStore(tmp_path / "config.yaml")
    with monkeypatch.context() as m:
        m.setattr(config, "_FILE_ENV", {"EXAMPLE_KEY": NEW})

        def no(_):
            raise PermissionError("no")
        m.setattr(provider_keys, "read", no)
        with pytest.raises(PermissionError):
            store._refresh_file_env()
        assert config._FILE_ENV == {"EXAMPLE_KEY": NEW}


# ---- the store is locked again, or a secret is set, while the cleaning runs

def test_no_mark_goes_with_a_list_that_is_no_longer_the_newest(router, monkeypatch):
    router.again()
    svc = router.svc
    svc.clean_again.look()
    router.call(f"use {OWN} and {NEW}")
    router.part(f"use {OWN} and {NEW}")
    router.tool(f"{OWN} and {NEW}")
    router.unlock()
    n, store, hit = clean_again.waiting(svc)["n"], svc.capture.store, []
    real = clean_again.Blank.__call__

    def slow(self, s):
        out = real(self, s)
        if not hit:                                                # while the first text is being cleaned
            hit.append(1)
            svc.secret_store.set_value("game", "TWO", NEW)
            svc.secret_store.lock()
        return out
    with monkeypatch.context() as m:
        m.setattr(clean_again.Blank, "__call__", slow)
        router.clean(1)
        assert hit and clean_again.waiting(svc)["n"] == n          # locked again: nothing was called clean
    for step in (lambda b: clean_again._row_step(svc.db, b, 1), lambda b: store.clean_step(b, 1)):
        from foundry_training.redact import Blank, Known, ListChanged, rev
        old = Known({OWN})
        old.rev = rev() - 1
        with pytest.raises(ListChanged):
            step(Blank(old))
    router.unlock()
    router.clean(2)
    assert clean_again.waiting(svc)["n"] == 0 and NEW not in router.stored() and OWN not in router.stored()


def test_a_short_field_keeps_no_half_of_a_secret(router):
    router.again()
    router.svc.clean_again.look()
    key = "zeta" + "-orchard-7781" * 6
    router.svc.control.ingest({"contract": CONTRACT, "source": {"id": "bridge:t", "kind": "bridge"}, "observations": [
        {"type": "session", "id": "s1", "project_id": "game", "title": "t", "agent": f"{key}-{key}"},
        {"type": "part", "id": "p1", "message_id": "m1", "session_id": "s1", "project_id": "game", "kind": "tool", "raw_type": "tool",
         "tool": {"name": "x", "mcp_server": f"see {key}-{key}", "input": "", "output": ""}, "ts": time.time()}]}, {})
    router.unlock()
    router.svc.secret_store.set_value("game", "TWO", key)
    router.clean(2)
    s = router.stored()
    assert all(key[:n] not in s for n in range(10, len(key)))
    assert router.svc.db.query_one("SELECT COUNT(*) AS n FROM cc_sessions")["n"] == 1


# ---- a record stays what it was: JSON that can be read

def test_numbers_and_everyday_words_are_no_secrets_whatever_the_setting_is_called(router, monkeypatch):
    for k, v in (("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "128000"), ("EXAMPLE_KEY_REQUIRED", "disabled"), ("EXAMPLE_API_KEY", "changeme"),
                 ("EXAMPLE_TOKEN_TTL", "30 minutes"), ("EXAMPLE_SECRET", "true  "), ("EXAMPLE_TOKEN", NEW)):
        monkeypatch.setenv(k, v)
    router.svc.db.kv_set("token_budget", json.dumps({"api_key": "1_000_000"}))
    vals = secret_values(router.svc)
    assert NEW in vals and not {"128000", "disabled", "changeme", "30 minutes", "true  ", "1_000_000"} & vals
    from foundry_training.redact import known_here
    assert NEW in known_here() and not {"128000", "disabled", "changeme"} & known_here()


def test_the_cleaning_leaves_every_stored_json_readable(router, monkeypatch):
    """A list with a number in it, as a secret that is only digits would be: numbers in JSON stay numbers."""
    from foundry_training.redact import Blank, Known, changed
    monkeypatch.setenv("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "128000")
    router.again()
    svc = router.svc
    router.call(f"use {OWN} with 128000", tools=None)
    store = svc.capture.store
    body = {"request": {"max_tokens": 128000, "x": 1.50, "messages": [{"role": "user", "content": f"{OWN} 128000"}],
                        "arguments": json.dumps({"limit": 128000, "q": OWN}), OWN: {"128000": 128000}}}
    store.conn.execute("INSERT INTO capture_records (record_uid, ts, kind, body, redaction) VALUES ('x', 2, 'backend_call', ?, '{}')",
                       (json.dumps(body, indent=1),))
    svc.db.execute("INSERT INTO interventions (ts, kind, next_action) VALUES ('t', 'x', ?)", (json.dumps(body),))
    svc = router.without_the_number_of_the_rules()
    st = svc.secret_store
    router.unlock()
    st.set_value("game", "PIN", "128000")
    changed()
    router.clean(3)
    assert clean_again.waiting(svc)["n"] == 0
    for text in (svc.capture.store.ro_query("SELECT body FROM capture_records WHERE record_uid='x'")[0]["body"],
                 svc.db.query_one("SELECT next_action FROM interventions")["next_action"]):
        got = json.loads(text)["request"]
        assert got["max_tokens"] == 128000 and OWN not in text and '"x": 1.5' in text
        assert json.loads(got["arguments"]) == {"limit": 128000, "q": "[REDACTED:known-secret]"}
        assert got["messages"][0]["content"] == "[REDACTED:known-secret] [REDACTED:known-secret]"
        assert got["[REDACTED:known-secret]"] in ({"[REDACTED:known-secret]": 128000}, {"[REDACTED:known-secret] 2": 128000})
    assert all(json.loads(r["body"]) for r in svc.capture.store.ro_query("SELECT body FROM capture_records"))
    # only the texts are written again, and two names never become one
    b = Blank(Known({OWN, "other lamp-77"}))
    s = '{ "n" : 1.0e5,"a": [ "%s",\t"\\u00e9 %s"], "%s": 1, "other lamp-77": 2, "%s": 3}' % (OWN, OWN, OWN, OWN)
    out, n = b(s)
    assert out.startswith('{ "n" : 1.0e5,"a": [ "[REDACTED:known-secret]",\t"\\u00e9 [REDACTED:known-secret]"]') and n == 5
    assert json.loads(out) == {"n": 1.0e5, "a": ["[REDACTED:known-secret]", "\xe9 [REDACTED:known-secret]"],
                               "[REDACTED:known-secret]": 3, "[REDACTED:known-secret] 2": 2}


def test_two_names_of_fields_never_become_one_in_a_later_cleaning_either():
    from foundry_training.redact import Blank, Known, Redactor
    a, b, c = (f"{w} lamp-41" for w in ("first", "second", "third"))
    s = json.dumps({a: 1, b: 2, c: 3, "in": json.dumps({a: 1, b: 2})})
    for known in ({a}, {a, b}, {a, b, c}):
        s, _ = Blank(Known(known))(s)
    got = json.loads(s)
    assert sorted(v for k, v in got.items() if k != "in") == [1, 2, 3] and sorted(json.loads(got["in"]).values()) == [1, 2]
    assert "lamp-41" not in s and Blank(Known({a, b, c}))(s) == (s, 0)
    for o in ({a: 1, b: 2, "[REDACTED:known-secret]": 3}, {"password": {a: "x1", b: "x2"}}):
        out = Redactor([a, b], redact_emails=False).obj(o)[0]
        assert len(out.get("password", out)) == len(o.get("password", o)) and "lamp-41" not in json.dumps(out)


def test_a_number_that_is_a_secret_becomes_the_mark_in_quotes(router):
    """In JSON, and in JSON inside a text, once or twice: it stays JSON, and nothing has to wait for it."""
    from foundry_training.redact import Blank, Known
    digits, mark = "4711" * 5, "[REDACTED:known-secret]"
    b = Blank(Known({digits, OWN, "471100"}))
    inner = '{"id": %s, "n": [128000, -1.5e3, 471100, true], "q": "%s"}'
    want = inner % (f'"{mark}"', mark)
    s, w = inner % (digits, OWN), want
    for _ in range(4):
        assert b(s) == (w, 2) and b(w) == (w, 0) and json.loads(w)
        s, w = json.dumps({"a": s, "k": 7}), json.dumps({"a": w, "k": 7})
    assert b(f"[-{digits}.5,1]")[0] == f'["{mark}",1]' and b(f"call {digits}")[0] == f"call {mark}"
    deep = "[" * 3000 + digits + "]" * 3000
    assert b(deep)[0] == "[" * 3000 + f'"{mark}"' + "]" * 3000
    # through the router: two kinds of rows, written while the store was locked
    router.svc.secret_store.define("game", "PIN", "pin.txt")
    router.svc.secret_store.set_value("game", "PIN", digits)
    router.again()
    svc = router.svc
    svc.clean_again.look()
    text = json.dumps({"a": json.dumps({"id": int(digits), "n": 5})})
    router.call(text)
    router.part(text)
    router.unlock()
    router.clean(3)
    assert clean_again.waiting(svc)["n"] == 0 and training_vault.waits(svc) == "" and clean_again.line(svc) == ""
    got = svc.capture.records()[0]["body"]["request"]["messages"][0]["content"]
    for t in (got, svc.db.query_one("SELECT text FROM cc_parts")["text"]):
        assert json.loads(json.loads(t)["a"]) == {"id": mark, "n": 5}
    assert digits not in router.stored()


@pytest.mark.parametrize("secret", ['ab"cd lamp', "ab\\cd lamp", "ab\ncd lamp", "ab\xe9cd lamp", "4711" * 5])
@pytest.mark.parametrize("ascii", [True, False])
def test_a_secret_is_found_four_levels_of_json_deep(secret, ascii):
    from foundry_training.redact import Blank, Known
    b = Blank(Known({secret}))
    for levels in range(1, 5):
        s = f"it is {secret}."
        for _ in range(levels):
            s = json.dumps({"a": s, "n": 12}, ensure_ascii=ascii)
        s, n = b(s)
        assert n == 1, levels
        for _ in range(levels):
            s = json.loads(s)["a"]
        assert s == "it is [REDACTED:known-secret]."


def test_short_numbers_are_not_asked_about_one_by_one(monkeypatch):
    """A record of millions of them took half a minute in one step."""
    from foundry_training import redact
    asked = []
    real = redact.everyday
    monkeypatch.setattr(redact, "everyday", lambda v: asked.append(v) or real(v))
    digits = "4711" * 5
    b = redact.Blank(redact.Known({digits, OWN}))
    n = len(asked)
    s = json.dumps({"n": list(range(5000)), "x": [int("9" + digits), -int(digits)], "q": OWN})
    out = json.loads(b(s)[0])
    assert len(asked) == n and out["n"] == list(range(5000)) and out["x"] == ["[REDACTED:known-secret]"] * 2
    assert redact.Blank(redact.Known({"-" + digits}))(f"[-{digits}, {digits}]")[0] == f'["[REDACTED:known-secret]", {digits}]'


def test_the_reason_on_the_page_never_quotes_what_was_cleaned():
    """The words of an error can hold a piece of the text it stopped at."""
    from foundry_training.redact import NotCleaned, reason
    assert reason(KeyError(OWN)) == "KeyError" and reason(ValueError("at " + OWN)) == "ValueError"
    assert reason(NotCleaned("it would no longer be JSON")) == "it would no longer be JSON"
    assert reason(sqlite3.OperationalError("database or disk is full")) == "OperationalError: database or disk is full"


def test_what_cannot_be_cleaned_stays_as_it_is_with_its_mark_and_is_named(router, monkeypatch):
    from foundry_training import redact
    router.again()
    svc = router.svc
    svc.clean_again.look()
    for i in range(3):
        router.call(f"{i} {OWN}", tools=None)
        router.part(f"{i} {OWN}")
    svc = router.without_the_number_of_the_rules()
    before = {r["id"]: r["body"] for r in svc.capture.store.ro_query("SELECT id, body FROM capture_records")}
    parts = [r["text"] for r in svc.db.query("SELECT text FROM cc_parts ORDER BY part_id")]
    real = redact.Blank.__call__

    def breaks(self, s):                                           # as a mistake in the cleaning would
        if "1 " + OWN in s:
            raise redact.NotCleaned("it would no longer be JSON")
        return real(self, s)
    with monkeypatch.context() as m:
        m.setattr(redact.Blank, "__call__", breaks)
        router.unlock()
        router.clean(3)
        svc.clean_again.look()
        w = clean_again.waiting(svc)
        assert w["tables"]["cc_parts"] == 1 and w["n"] >= 2
        assert parts[1] in [r["text"] for r in svc.db.query("SELECT text FROM cc_parts")]
        after = {r["id"]: r["body"] for r in svc.capture.store.ro_query("SELECT id, body FROM capture_records")}
        assert set(after) == set(before) and all(json.loads(b) for b in after.values())
        line = clean_again.line(svc)
        assert "could not be cleaned and stay as they are" in line and "cc_parts" in line and "no longer be JSON" in line
        assert "does not get on since 20" in line and training_vault.gate(svc).mode == "hold" and training_vault.waits(svc)
    svc.clean_again._tried -= clean_again.AGAIN + 1                # an hour later it has another try
    router.clean(3)
    svc.clean_again.look()
    assert clean_again.waiting(svc)["n"] == 0 and OWN not in router.stored() and clean_again.line(svc) == ""


@pytest.mark.parametrize("value", ["{", "[]", "7", '{"rules": "x"}', '{"rules": 1, "top": 1, "left": {"cc_parts": 3}}', "\x00"])
def test_a_damaged_sign_counts_as_not_cleaned_and_the_router_starts(router, value):
    router.again()
    router.part("one")
    router.call("one")
    router.close()
    svc, router.svc = router.svc, None
    for path, sql, args in ((svc.db.path, "UPDATE kv SET value=? WHERE key='clean_rules'", (value,)),
                            (svc.capture.store.path, "UPDATE clean_rules SET v=? WHERE k='seen'", ("damaged",))):
        c = sqlite3.connect(path)
        assert c.execute(sql, args).rowcount == 1
        c.commit()
        c.close()
    router.again()
    w = clean_again.waiting(router.svc)
    assert w["tables"]["cc_parts"] and w["calls"] >= 1
    router.unlock()
    router.clean(3)
    assert clean_again.waiting(router.svc)["n"] == 0


def test_the_order_of_a_picture_is_left_alone(router):
    """A picture's job reads its words from the row when its turn comes."""
    router.again()
    db = router.svc.db
    for op in ("image", "tool"):
        db.execute("INSERT INTO media_jobs (id, created_ts, op, params, status) VALUES (?,1,?,?,'queued')", (op, op, json.dumps({"prompt": OWN})))
    svc = router.without_the_number_of_the_rules()
    router.unlock()
    router.clean(3)
    got = {r["id"]: json.loads(r["params"])["prompt"] for r in svc.db.query("SELECT id, params FROM media_jobs")}
    assert got == {"image": OWN, "tool": "[REDACTED:known-secret]"} and clean_again.waiting(svc)["n"] == 0


# ---- since when it waits, and the one alert

def _alerts(svc):
    return svc.db.query("SELECT title, detail, status FROM cc_alerts")


def _day_later(svc):
    svc.clean_again.since["ts"] -= 86_500
    svc.db.kv_set(clean_again.SINCE, json.dumps(svc.clean_again.since))


def test_a_locked_store_says_what_waits_and_since_when_and_tells_it_once_after_a_day(router):
    router.again()
    svc = router.svc
    svc.clean_again.look()
    router.call(f"use {OWN}")
    assert "sending of Claude Code sessions" not in clean_again.line(svc)      # no PC sends them
    svc.db.kv_set("training_mirror:a-pc:claude_code", "1")
    line = clean_again.line(svc)
    for what in ("archive's copies", "next dataset", "downloads", "own clean-ups", "sending of Claude Code sessions",
                 "wait since 20", "1 captured call is waiting"):
        assert what in line, what
    svc.clean_again.look()
    training_vault.gate(svc).finish()
    assert _alerts(svc) == []                                      # not before a day is over
    _day_later(svc)
    since = svc.clean_again.since["ts"]
    svc = router.again()                                           # a restart does not begin the day again
    svc.clean_again.look()
    assert svc.clean_again.since["ts"] == since
    for _ in range(3):
        svc.clean_again.look()
        training_vault.gate(svc).finish()
    a, = _alerts(svc)
    assert "more than a day" in a["title"] and "secret store is locked" in a["detail"] and a["status"] == "new"
    assert "Unlock the secret store under Access" in a["detail"] and "disk fills" in a["detail"]
    assert "sending of Claude Code sessions" in a["detail"]
    router.unlock()
    router.clean(4)                                                # (taking the alert away is a row with a mark, too)
    a, = _alerts(svc)
    assert a["status"] == "resolved" and svc.clean_again.since == {} and clean_again.line(svc) == ""


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database or disk is full"), KeyError("x"), RecursionError("deep")])
def test_a_cleaning_that_fails_again_and_again_is_shown_with_its_reason(router, monkeypatch, error):
    router.again()
    svc = router.svc
    svc.clean_again.look()
    router.part(f"use {OWN}")
    router.unlock()

    def no(*a, **k):
        raise error
    with monkeypatch.context() as m:
        m.setattr(clean_again, "_row_step", no)
        for _ in range(3):
            svc.clean_again.look()
            svc.clean_again._thread.join(20)
        svc.clean_again.look()
        svc.clean_again._thread.join(20)
        line = clean_again.line(svc)
        assert "Claude Code" not in line                           # they wait for the store only
        assert f"it stopped with: {type(error).__name__}" in line and "does not get on since 20" in line and "cleaned once more now" in line
        _day_later(svc)
        svc.clean_again.look()
        svc.clean_again._thread.join(20)
        a, = _alerts(svc)
        assert type(error).__name__ in a["detail"]
    router.clean(4)
    assert clean_again.line(svc) == "" and _alerts(svc)[0]["status"] == "resolved"


# ---- nothing is pruned, copied or built meanwhile

@pytest.mark.parametrize("unsafe", [False, True])
@pytest.mark.parametrize("archive", [True, False])
def test_nothing_is_pruned_while_it_waits(tmp_path, unsafe, archive):
    r = Router(tmp_path, include_unbound=True, unsafe=unsafe)
    try:
        r.again()
        svc = r.svc
        svc.clean_again.look()
        if not archive:
            svc.config_store.config.training_capture.archive_dir = ""
        _old_rows(svc.db)
        r.call("old")
        svc.capture.store.conn.execute("UPDATE capture_records SET ts=1")
        r.part("old")
        svc.db.execute("UPDATE cc_parts SET ts=1, updated_ts=1" if any(
            c["name"] == "updated_ts" for c in svc.db.query("PRAGMA table_info(cc_parts)")) else "UPDATE cc_parts SET ts=1")

        def prune():
            g = training_vault.gate(svc)
            _prune(svc, g)
            g.capture(svc.capture.store, 30)
            svc.control.prune(gate=g)
            g.finish()
            return g
        g = prune()
        assert g.mode == "hold" and "secret store is locked" in g.reason and g.summary()["waits"]
        assert _count(svc.db) == 5 and svc.capture.store.again_waiting() == (1, 0)
        assert svc.db.query_one("SELECT COUNT(*) AS n FROM cc_parts")["n"] == 1
        assert svc.db.query("SELECT title FROM cc_alerts") == []   # one alert, when it has waited a day (below)
        r.unlock()                                                 # known now, but not cleaned yet
        g = prune()
        assert g.mode == "hold" and "cleaned once more first" in g.reason and _count(svc.db) == 5
        r.clean(2)
        if archive:
            assert prune().mode == "archive" and _count(svc.db) == 0
    finally:
        r.close()
        usage.set_known_secrets(None)


def test_the_archive_copies_no_captured_calls_before_they_are_clean(router, monkeypatch):
    router.again()
    svc = router.svc
    svc.clean_again.look()
    router.call(f"use {OWN}")
    out = ta.run(svc)
    assert "secret store is locked" in out["capture"]["waits"] and not list(router.arc.rglob("capture.sqlite*"))
    assert ta.due(svc) is False                                     # it waits, it does not try all the time
    router.unlock()
    assert ta.due(svc) is False
    router.clean(2)
    assert ta.due(svc) is False                                     # no copy of its own for the cleaning: at its hour, as ever
    assert ta.due(svc, now=time.time() + 25 * 3600) is True
    out = ta.run(svc)
    assert out["ok"] and out["capture"]["bytes"] > 0 and not out["capture"].get("waits")
    copy = next(router.arc.rglob("capture.sqlite"))
    assert b"lamp-41" not in copy.read_bytes()
    assert [r["n"] for r in svc.capture.store.ro_query("SELECT COUNT(*) AS n FROM capture_records")] == [
        sqlite3.connect(copy).execute("SELECT COUNT(*) FROM capture_records").fetchone()[0]]
    # locked while the copy is made: it is not kept
    real = ta._backup_to
    router.svc.capture._secrets = (1.0, type(router.svc.capture._secrets[1])())
    svc.secret_store.lock()

    def meanwhile(store, part, progress):
        router.call(f"late {OWN}")
        return real(store, part, progress)
    monkeypatch.setattr(ta, "_backup_to", meanwhile)
    with monkeypatch.context() as m:
        m.setattr(training_vault, "waits", lambda svc: "")
        out = ta.run(svc)
    assert out["capture"]["waits"] and not list(router.arc.rglob("*.part"))
    assert b"lamp-41" not in next(router.arc.rglob("capture.sqlite")).read_bytes()


def _files(folder):
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}


def _prune_all(svc):
    g = training_vault.gate(svc)
    _prune(svc, g)
    n = g.capture(svc.capture.store, 30)
    return g.finish(), n


def test_the_cleaning_changes_nothing_on_the_archive_and_rows_that_differ_from_it_go_as_ever(router, monkeypatch):
    """What was copied before the cleaning keeps its words there. Its rows here are cleaned, are not
    copied a second time, and no check takes the difference for a bad copy."""
    svc = router.svc
    long = "a long text of it " * 200
    for i in range(3):
        router.call(f"{i} {long}")
    store = svc.capture.store
    store.conn.execute("UPDATE capture_records SET ts=1")
    assert ta.run(svc)["ok"]
    with monkeypatch.context() as m:                               # copied, and then the router stopped
        m.setattr(store, "delete_records", lambda *a: 0)
        _prune_all(svc)
    assert len(training_vault.index_rows(svc.db, "capture")) == 1
    before = _files(router.arc)
    assert sum("raw/capture/" in p for p in before) == 1 and "capture/capture.sqlite" in before
    svc.secret_store.unlock(PASS)                                  # a secret that is known only now
    svc.secret_store.define("game", "LATER", "later.txt")
    svc.secret_store.set_value("game", "LATER", "a long text of it")
    svc = router.without_the_number_of_the_rules()
    router.unlock()
    router.clean(3)
    store = svc.capture.store
    assert "a long text of it" not in router.stored() and clean_again.waiting(svc)["n"] == 0
    assert _files(router.arc) == before and ta.due(svc) is False     # nor is a copy made because of it
    s, n = _prune_all(svc)
    assert n == 3 and s["mode"] == "archive" and not s["failed"] and not s["held"]
    assert store.sweep_blobs(only_archived=True, archive_orphans=training_vault.gate(svc).archive_blobs)["state"] == "done"
    assert store.ro_query("SELECT COUNT(*) AS n FROM blobs")[0]["n"] == 0
    assert _files(router.arc) == before and len(training_vault.index_rows(svc.db)) == 1
    assert [a for a in _alerts(svc) if a["status"] != "resolved"] == []


@pytest.mark.parametrize("other", [False, True])
def test_a_row_that_only_lost_its_secrets_since_its_copy_is_not_copied_again(router, monkeypatch, other):
    svc = router.svc
    svc.db.execute("DELETE FROM tool_call_log")
    svc.db.execute("INSERT INTO tool_call_log (ts, tool, server, ok, arguments, error) VALUES "
                   "('2020-01-01 00:00:00', 't', 's', 1, '{}', ?)", (f"refused {OWN}",))
    real = training_vault.Vault.write_segment

    def then(self, kind, *a, **k):
        out = real(self, kind, *a, **k)
        svc.db.execute("UPDATE tool_call_log SET error=?", ("another" if other else "refused [REDACTED:known-secret]",))
        return out
    with monkeypatch.context() as m:
        m.setattr(training_vault.Vault, "write_segment", then)
        g = training_vault.gate(svc)
        n = g.table(svc.db, "tool_call_log", "ts < ?", ("2021-01-01",))
    assert g.finish()["failed"] == {} and n == (0 if other else 1)   # a row with other words stays and is copied again
    assert svc.db.query_one("SELECT COUNT(*) AS n FROM tool_call_log")["n"] == (1 if other else 0)
    assert len(training_vault.index_rows(svc.db, "router-tool_call_log")) == 1


def _rows(path):
    return training_prep_worker.capture_rows(path, 0, 0, lambda: False)


def test_a_dataset_and_every_reader_end_before_what_is_not_clean(router, monkeypatch):
    router.call("first")
    router.again()
    router.svc.clean_again.look()
    router.call(f"use {OWN}")
    svc = router.svc
    path = str(svc.capture.store.path)
    assert len(svc.capture.records()) == 1
    assert len(list(_rows(path))) == 1 and len(list(FA.from_db(path))) == 1
    monkeypatch.setattr(training_prep.subprocess, "Popen", lambda *a, **k: pytest.fail("a build was started"))
    router.unlock()
    from foundry_training.redact import SecretsUnknown
    with pytest.raises(SecretsUnknown, match="1 captured call is cleaned once more first"):
        training_prep._secrets(svc)
    router.clean(2)
    assert training_prep._secrets(svc) and len(svc.capture.records()) == 2
    assert len(list(_rows(path))) == 2 and len(list(FA.from_db(path))) == 2
    old = sqlite3.connect(path)                                    # a store this version never opened
    old.execute("DROP TABLE clean_again")
    old.execute("DROP TABLE clean_rules")
    old.commit()
    old.close()
    assert len(list(FA.from_db(path))) == 2


def test_it_gives_way_to_live_calls_and_to_a_shrink(router, monkeypatch):
    router.again()
    router.svc.clean_again.look()
    router.call(OWN)
    router.unlock()
    waits = []
    me = router.svc.clean_again
    monkeypatch.setattr(me._stop, "wait", lambda s: waits.append(s))
    me._pause(0.05)
    router.svc.ledger = type("L", (), {"_active": {1: 2}})()
    me._pause(0.05)
    assert waits[0] < 0.1 and waits[1] >= 0.25
    store = router.svc.capture.store
    from foundry_training.redact import Blank
    with store._maint:
        assert store.clean_step(Blank({OWN})) == -1 and store.older_step(Blank({OWN})) == -1 and store.again_waiting() == (1, 0)


def test_half_a_secret_at_a_cut_is_not_left(router):
    router.again()
    router.svc.clean_again.look()
    key = "zeta" + "-orchard-7781"
    router.unlock()
    router.svc.secret_store.define("game", "TWO", "two.txt")
    router.svc.secret_store.set_value("game", "TWO", key)
    router.again()
    router.svc.clean_again.look()
    for pad in range(296, 306):
        router.tool("y" * (pad - 20) + " " + key, executes_code=False)
    router.tool("a " * 992 + key + " b" * 3000)
    router.unlock()
    router.clean(2)
    s = router.stored()
    assert all(key[:n] not in s for n in range(8, len(key)))


# ---- a record is cleaned once more before it is used, and the calls themselves

def test_a_record_is_cleaned_once_more_and_stays_in_the_dataset():
    from types import SimpleNamespace
    from foundry_training import curate
    v = "Ab3xQ9zK7mP2" + "vT5w"
    ep = {"kind": "trajectory", "flags": {}, "outcome": {"verification": {"status": "PASS"}},
          "messages": [{"role": "user", "content": json.dumps({"element": "Password", "text": v})}],
          "diff": {"patch": f"+ db_pass={v}\n"}}
    cfg = SimpleNamespace(policy={}, require=lambda kind: [], frontier_targets=lambda: True)
    assert curate.requirements(ep, cfg, [OWN]) == []
    assert v not in json.dumps(ep) and ep["diff"]["patch"] == "+ db_pass=[REDACTED:secret]\n"
    assert json.loads(ep["messages"][0]["content"]) == {"element": "Password", "text": "[REDACTED:secret]"}


def test_a_transcript_is_cleaned_by_name_before_it_becomes_a_text():
    from foundry_coordinator import telemetry
    v = "Ab3xQ9zK7mP2" + "vT5w"
    out = json.dumps({"credentials": {"x": v}, "rows": ["a b"] * 9000})
    p = telemetry.norm_part({"type": "tool", "tool": "bash", "state": {
        "input": {"element": "Password", "text": v, "n": 1}, "output": out}}, {"session_id": "s", "project_id": "g"}, [])
    assert json.loads(p["tool"]["input"]) == {"element": "Password", "text": "[REDACTED:secret]", "n": 1}
    assert v not in p["tool"]["output"] and len(p["tool"]["output"]) == telemetry.MAX_TOOL + 1


def test_the_call_itself_is_never_changed(router):
    """What is cleaned is a copy for the log: the model and the tool get every byte as before."""
    v = "Ab3xQ9zK7mP2" + "vT5w"
    args = {"password": v, "deep": [{"token": OWN}, "x" * 30_000]}
    calls = [{"function": {"name": "f", "arguments": json.dumps(args)}}, {"function": {"name": "g", "arguments": args}}]
    messages = [{"role": "user", "content": f"use {OWN}", "tool_calls": calls}]
    before = json.dumps([args, calls, messages])
    router.tool(OWN)
    usage.RequestLogger(router.svc.db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, True, arguments=args)
    router.svc.media.new_tool_row("tool", "box", "draw", args)
    interventions.describe_action("x", calls, router.svc.db)
    router.call("hello", tool_calls=calls)
    usage.written()
    assert json.dumps([args, calls, messages]) == before


# ---- through the app

def test_the_page_the_downloads_and_a_long_call(tmp_path, monkeypatch):
    from foundry_router.main import create_app
    with TestClient(create_app(tmp_path / "config.yaml", tmp_path / "foundry.sqlite")) as client:
        svc = client.app.state.services
        st = svc.secret_store
        st.initialize(PASS)
        st.define("game", "DEPLOY", "deploy.txt")
        st.set_value("game", "DEPLOY", OWN)
        assert client.get("/admin/api/training").json()["clean_again"] == ""
        st.lock()
        usage._secrets_read = (0.0, None)
        log = usage.RequestLogger(svc.db, "P", "P", "agent", "q")
        log.record_tool_call("run", "box", 1, True, arguments={"q": OWN})
        d = client.get("/admin/api/training").json()["clean_again"]
        assert "secret store is locked" in d and "1 row of the log is waiting" in d
        assert "clean_again" in client.get("/ui").text
        for url in ("/admin/api/data/export?table=tool_call_log&format=jsonl", "/admin/api/data/export-all?tables=tool_call_log"):
            r = client.get(url)
            assert r.status_code == 503 and "tool_call_log (1)" in r.json()["error"] and OWN not in r.text
        assert client.get("/admin/api/data/export?table=interventions&format=jsonl").status_code == 200
        st.unlock(PASS)
        svc.clean_again.look()
        svc.clean_again._thread.join(30)
        r = client.get("/admin/api/data/export?table=tool_call_log&format=jsonl")
        assert r.status_code == 200 and "REDACTED:known-secret" in r.text and OWN not in r.text

        # a long one is cleaned on a thread of its own, and what the caller changes later does not matter
        usage._secrets_read = (0.0, None)
        threads, real = [], usage.clean_arguments

        def seen(*a):
            import threading
            threads.append(threading.current_thread().name)
            return real(*a)
        monkeypatch.setattr(usage, "clean_arguments", seen)
        args = {"code": "y = 1\n" * 40_000, "end": OWN}

        async def go():
            log.record_tool_call("run", "box", 1, True, arguments=args, executes_code=True)
            args["code"] = "changed"
        asyncio.run(go())
        usage.written()
        row = svc.db.query_one("SELECT arguments FROM tool_call_log ORDER BY id DESC LIMIT 1")["arguments"]
        assert threads[0].startswith("foundry-tool-log") and row.startswith('{"code": "y = 1') and OWN not in row


def test_clear_by_hand_asks_while_something_waits_and_stays_possible(tmp_path):
    from foundry_router.main import create_app
    with TestClient(create_app(tmp_path / "config.yaml", tmp_path / "foundry.sqlite")) as client:
        svc = client.app.state.services
        svc.secret_store.initialize(PASS)
        svc.secret_store.set_value("game", "DEPLOY", OWN)
        svc.secret_store.lock()
        usage.RequestLogger(svc.db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, True, arguments={"q": OWN})
        ask = {"table": "tool_call_log", "older_than_days": 0}
        r = client.post("/admin/api/data/clear", json=ask)
        assert r.status_code == 409 and r.json()["code"] == "clean_ups_wait" and "no copy" in r.json()["error"]
        assert "1 of them still wait" in r.json()["error"] and "secret store is locked" in r.json()["error"]
        assert svc.db.query_one("SELECT COUNT(*) AS n FROM tool_call_log")["n"] == 1
        assert client.post("/admin/api/data/clear", json={"table": "personas"}).status_code == 400
        r = client.post("/admin/api/data/clear", json={**ask, "anyway": True})
        assert r.status_code == 200 and r.json()["deleted"] == 1
        svc.secret_store.unlock(PASS)
        svc.clean_again.look()
        if svc.clean_again._thread is not None:
            svc.clean_again._thread.join(30)
        assert client.post("/admin/api/data/clear", json=ask).status_code == 200
        assert "clean_ups_wait" in client.get("/ui").text


@pytest.mark.parametrize("deep", [600, 3000])
def test_arguments_nested_too_deep_are_kept_and_never_break_the_call(router, monkeypatch, deep):
    args = {"password": {"x": ["a b c d"]}, "why": f"as agreed, {OWN}", "n": 5}
    for _ in range(deep):
        args = {"a": args}
    router.svc.clean_again.look()
    monkeypatch.setattr(usage.RequestLogger, "_CODE_ARG_CAP", 60_000)

    def row():
        usage.RequestLogger(router.svc.db, "P", "P", "agent", "q").record_tool_call(
            "run", "box", 1, True, arguments=args, executes_code=True)
        return router.svc.db.query_one("SELECT arguments FROM tool_call_log ORDER BY id DESC LIMIT 1")["arguments"]
    with monkeypatch.context() as m:
        m.setattr(usage, "_in_turn", lambda fn: None)              # before the thread had its turn
        first = row()
    assert "as agreed" in first and OWN not in first and clean_again.waiting(router.svc)["tables"] == {"tool_call_log": 1}
    row()
    usage.written()
    kept = router.svc.db.query_one("SELECT arguments FROM tool_call_log ORDER BY id DESC LIMIT 1")["arguments"]
    assert "as agreed" in kept and '"n": 5' in kept and "a b c d" not in kept and OWN not in kept and "left_out" not in kept
    from foundry_training.redact import Redactor
    assert deep < 3000 or Redactor().obj(args)[0] == "[REDACTED:nested-too-deep]"


def test_long_arguments_are_in_the_table_at_once_and_a_crash_loses_nothing(router, monkeypatch):
    v = "Ab3xQ9zK7mP2" + "vT5w"
    args = {"password": v, "q": OWN, "code": "y = 1\n" * 40_000}
    with monkeypatch.context() as m:
        m.setattr(usage, "_in_turn", lambda fn: None)              # it stops before the thread had its turn
        usage.RequestLogger(router.svc.db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, True, arguments=args)
    row = router.svc.db.query_one("SELECT arguments FROM tool_call_log")["arguments"]
    assert "y = 1" in row and OWN not in row and clean_again.waiting(router.svc)["tables"] == {"tool_call_log": 1}
    router.again()
    assert clean_again.waiting(router.svc)["tables"] == {"tool_call_log": 1}
    router.unlock()
    router.clean(2)
    row = router.svc.db.query_one("SELECT arguments FROM tool_call_log")["arguments"]
    assert v not in row and "y = 1" in row and clean_again.waiting(router.svc)["n"] == 0
    usage.RequestLogger(router.svc.db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, True, arguments=args)
    usage.written()
    assert clean_again.waiting(router.svc)["n"] == 0 and v not in router.stored()


def test_the_data_of_a_question_stays_json():
    from foundry_coordinator import telemetry
    many = {f"a{i}_password": "s3cr" + f"et{i:04d}" for i in range(150)}
    assert len(json.dumps(many)) < 4800
    for n in (4000, 3000, 9000):
        got = telemetry._whole(many, n)
        assert got == {"truncated": True} or set(got) == set(many) and "s3cret" not in json.dumps(got)
    assert telemetry._whole({"file": "a.py"}, 4000) == {"file": "a.py"}
    deep = {}
    for _ in range(3000):
        deep = {"a": deep}
    assert len(json.dumps(telemetry._whole(deep, 4000))) < 100


def test_a_gate_that_cannot_be_built_holds_every_table(router, monkeypatch):
    def no(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(training_vault, "Gate", type("G", (training_vault.Gate,), {"__init__": no}))
    g = training_vault.gate(router.svc)
    assert g.mode == "hold" and g.waits


def test_the_stop_of_the_router_writes_what_is_in_hand(tmp_path):
    db = Database(tmp_path / "a.sqlite")
    usage.RequestLogger(db, "P", "P", "agent", "q").record_tool_call("run", "box", 1, True, arguments={"q": "z " * 60_000})
    usage.written()
    assert db.query_one("SELECT COUNT(*) AS n FROM tool_call_log")["n"] == 1
