"""v0.181.435: training data that is ready to use. Claude Code's session files become records, the
facts that cannot be added later stay with each example, what was shown from past work is marked, a
dataset can leave out a model's work, and a fixed test task is in none. Made-up files only."""

import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import session_grades, session_search
from foundry_router import lessons, recall, training_mirror, training_prep, training_prep_worker, training_quality
from foundry_training import claude_code, never, sessions, shown
from foundry_training.schema import Event
from foundry_training.store import TrainingStore
from foundry_training.worked_examples import HEAD, TAIL
from tests.test_control_ui_behavior import between, run_js
from tests.test_training_data_safety_v297 import _svc as _safe
from tests.test_training_mirror import COORD, _client, _svc
from tests.test_budgets import ledgered  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "foundry_router" / "ui" / "static" / "index.html"
ADMIN = {"x-foundry-admin": "1"}
KEY = "sk-ant-api03-" + "Ab1" * 14
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


# ---- made-up session files -----------------------------------------------------------------------

class Talk:
    """A session file in the form Claude Code writes: one line per piece of a reply."""

    def __init__(self, sid="s1", cwd="/nowhere/shop", **every):
        self.rows, self.sid, self.cwd, self.every, self.last = [], sid, cwd, every, None

    def row(self, type, parent="", **kw):
        n = len(self.rows) + 1
        uid = f"{self.sid}-{n}"
        self.rows.append({"type": type, "uuid": uid, "parentUuid": self.last if parent == "" else parent,
                          "sessionId": self.sid, "cwd": self.cwd, "gitBranch": "main", "version": "9.9",
                          "timestamp": f"2026-12-01T{10 + n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}.000Z",
                          **self.every, **kw})
        self.last = uid
        return uid

    def ask(self, text, **kw):
        return self.row("user", message={"role": "user", "content": text}, **kw)

    def say(self, *blocks, model="claude-a", stop="end_turn"):
        mid = f"m{len(self.rows)}"
        for b in blocks:
            b = {"type": "text", "text": b} if isinstance(b, str) else b
            uid = self.row("assistant", message={"role": "assistant", "id": mid, "model": model, "content": [b],
                                                 "stop_reason": stop})
        return uid

    def result(self, cid, content, error=False):
        return self.row("user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": cid, "content": content, "is_error": error}]})

    def save(self, folder, days=3, name=""):
        p = Path(folder) / "project-a" / f"{name or self.sid}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes("".join(json.dumps(r) + "\n" for r in self.rows).encode())
        t = time.time() - days * 86400
        os.utime(p, (t, t))
        return p


def use(cid, name, **args):
    return {"type": "tool_use", "id": cid, "name": name, "input": args}


def lamp(sid="s1", **kw):
    t = Talk(sid, **kw)
    t.row("attachment", attachment={"type": "prompt_snapshot", "systemPrompt": ["You help."], "tools": [
        {"name": "Bash", "schema": {"description": "runs", "input_schema": {"type": "object", "properties": {}}}}]})
    t.ask(f"make a lamp, the key is {KEY}")
    t.say({"type": "thinking", "thinking": "a lamp", "signature": "s"}, "I commit it.",
          use("c1", "Bash", command="git commit -m lamp"), stop="tool_use")
    t.result("c1", "[main abc1234] lamp\n 1 file changed")
    t.say("Done.")
    t.ask("and a shade")
    t.say("It has one.", model="claude-b")
    return t


def read(path, start=lambda *a: {}, **kw):
    return list(claude_code.records(str(path), {}, start, **kw))


# ---- the reader ------------------------------------------------------------------------------------

def test_a_session_becomes_one_record_with_its_facts(tmp_path):
    p = lamp().save(tmp_path)
    (e,) = read(p, lambda cwd, branch, ts: {"commit": "f" * 40, "from": "reflog"} if cwd and ts else {})
    f = e.facts
    assert (e.event_type, e.project_id, e.session_id, e.actual_model) == \
        ("model_call", "claude-code-shop", "s1", "claude-b")
    assert e.source_revision == "f" * 40 and f["start"]["from"] == "reflog"
    assert [m["role"] for m in f["messages"]] == ["system", "user", "assistant", "tool", "assistant", "user"]
    first = f["messages"][2]
    assert (first["content"], first["reasoning"], first["author"]) == \
        ("I commit it.", "a lamp", {"kind": "model", "model": "claude-a"})
    assert first["tool_calls"] == [{"id": "c1", "name": "Bash", "arguments": {"command": "git commit -m lamp"}}]
    assert f["messages"][1]["author"] == {"kind": "person", "model": None} and f["content"] == "It has one."
    assert f["result"] == {"ended": "answered", "commits": ["abc1234"], "failed_calls": 0}
    assert f["tools"][0]["name"] == "Bash" and f["tools"][0]["parameters"]["type"] == "object"


def test_who_wrote_a_prompt(tmp_path):
    t = Talk()
    t.ask("go")
    t.say("gone")
    t.ask("a hint of the program", isMeta=True)
    t.ask("back from a job", origin={"kind": "task-notification"})
    t.say("ok")
    (e,) = read(t.save(tmp_path))
    assert [m["author"]["kind"] for m in e.facts["messages"] if m["role"] == "user"] == \
        ["person", "program", "program"]
    h = Talk("s1", isSidechain=True, agentId="7")
    h.ask("look for it")
    h.say("found")
    (e,) = read(h.save(tmp_path, name="agent-7"))
    assert (e.session_id, e.parent_session_id) == ("agent-7", "s1")
    assert e.facts["messages"][0]["author"]["kind"] == "model" and e.facts["role"] == "helper"


def test_a_step_back_and_a_compaction_lose_nothing(tmp_path):
    t = Talk()
    t.ask("one")
    a = t.say("first")
    t.ask("two")
    t.say("wrong way")
    t.ask("other two", parent=a)
    t.say("right way")
    t.row("system", subtype="compact_boundary")
    t.ask("so far: one and two", isCompactSummary=True)
    t.ask("three")
    t.say("third")
    got = read(t.save(tmp_path))
    assert [(e.facts["content"], e.facts["result"]["ended"]) for e in got] == \
        [("wrong way", "taken back"), ("right way", "went on"), ("third", "answered")]
    assert [m["content"] for m in got[1].facts["messages"]] == ["one", "first", "other two"]
    assert [m["author"]["kind"] for m in got[2].facts["messages"]] == ["model", "person"]
    assert got[0].facts["quality"]["outcome"] == ""           # a way taken back is not called good


def test_a_long_one_is_cut_between_turns_and_every_reply_is_kept_once(tmp_path):
    t = Talk()
    for i in range(30):
        t.ask(f"question {i} " + "q" * 50)
        t.say(use(f"c{i}", "Read", path="x"), stop="tool_use")
        t.result(f"c{i}", "r" * 50)
        t.say(f"answer {i}")
    got = read(t.save(tmp_path), part=1000)
    assert len(got) > 3 and len({e.event_id for e in got}) == len(got)
    said = [m["content"] for e in got for m in [*e.facts["messages"], {**e.facts, "role": "assistant"}]
            if m["role"] == "assistant" and m["content"]]
    assert said == [f"answer {i}" for i in range(30)]
    for e in got[1:]:
        assert e.facts["messages"][0]["content"] == sessions.OMITTED
        calls = {c["id"] for m in e.facts["messages"] for c in m.get("tool_calls") or ()}
        assert all(m["tool_call_id"] in calls for m in e.facts["messages"] if m["role"] == "tool")


def test_pictures_stay_out_and_odd_lines_do_no_harm(tmp_path):
    t = Talk()
    t.ask([{"type": "text", "text": "see"}, {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "QUJD" * 3000}}])
    t.say("seen", stop=None)                                   # older files name no reason for the end
    t.say("API error", model="<synthetic>")
    p = t.save(tmp_path)
    with open(p, "ab") as f:
        f.write(b'not json\n[1]\n{"type": "user", "message": 5}\n{"type": "started"}\n{"type":"user","mess')
    counts = {}
    (e,) = claude_code.records(str(p), counts, lambda *a: {})
    assert "QUJDQUJD" not in json.dumps(e.facts) and "9,000 bytes" in e.facts["messages"][0]["content"]
    assert e.facts["content"] == "seen" and e.facts["result"]["ended"] == "answered" and counts == {"unreadable": 1}
    other = tmp_path / "project-a" / "x.jsonl"
    other.write_text('{"type": "started"}\n{"type": "result", "x": 1}\n', encoding="utf-8")
    assert read(other) == []


def test_the_next_part_begins_with_what_its_reply_answers(tmp_path):
    t = Talk()
    t.ask("go")
    for i in range(6):
        t.say("step", use(f"c{i}", "Read", path="x"), stop="tool_use")
        t.result(f"c{i}", f"found {i} " + "r" * 300)
    t.say("all read")
    got = read(t.save(tmp_path), part=1000)
    assert len(got) > 1
    for e in got[1:]:
        m = e.facts["messages"]
        assert m[0]["content"] == sessions.OMITTED and m[1]["tool_calls"] and m[2]["tool_call_id"] == m[1]["tool_calls"][0]["id"]
    assert got[-1].facts["messages"][-1]["content"].startswith("found 5")
    # it was sent with the part before, so it says so, and a dataset does not count it twice
    assert all(e.facts["messages"][1]["author"] == {"kind": "model", "model": "claude-a", "repeated": True} for e in got[1:])
    assert "repeated" not in json.dumps(got[0].facts)
    m = _export(_store(tmp_path, *got), tmp_path)
    metas = [x["meta"] for x in _lines(m)]
    assert sum(x["writers"]["claude-a"] for x in metas) == 7 == m["models"]["claude-a"]
    assert sorted(x.get("replies_repeated", 0) for x in metas) == [0, *[1] * (len(got) - 1)]
    assert sum(_export(_store(tmp_path, *got), tmp_path, "w", leave_out_writers=["claude-*"])["examples"].values()) == 0


def test_a_new_system_prompt_counts_from_the_next_part(tmp_path):
    t = lamp()
    (first,) = read(t.save(tmp_path))
    t.row("attachment", attachment={"type": "prompt_snapshot", "systemPrompt": ["You help better."]})
    t.ask("one more")
    t.say("here")
    t.row("system", subtype="compact_boundary")
    t.ask("so far", isCompactSummary=True)
    t.say("on")
    a, b = read(t.save(tmp_path))
    n = len(first.facts["messages"])
    assert a.facts["messages"][:n] == first.facts["messages"] and a.facts["messages"][0]["content"] == "You help."
    assert b.facts["messages"][0]["content"] == "You help better."


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_the_commit_it_started_at(tmp_path):
    repo = tmp_path / "shop"
    repo.mkdir()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*a, at=0):
        d = {"GIT_AUTHOR_DATE": f"@{at} +0000", "GIT_COMMITTER_DATE": f"@{at} +0000"} if at else {}
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@example.com", *a],
                              check=True, capture_output=True, text=True, env={**env, **d}).stdout.strip()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "a", at=1_790_000_000)
    a = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "b", at=1_790_010_000)
    got = claude_code.start_commit(str(repo), "main", 1_790_005_000)
    assert got["commit"] == a and got["from"] in ("reflog", "date")
    gone = str(repo) + "/.claude/worktrees/old-one"
    assert claude_code.start_commit(gone, "main", 1_790_005_000) == {"commit": a, "from": "date"}
    assert claude_code.project_of(gone) == "claude-code-shop"
    os.makedirs(gone + "/src")                                  # its folder was left behind: no worktree any more
    for at in (gone, gone + "/src"):
        assert claude_code.start_commit(at, "main", 1_790_005_000) == {"commit": a, "from": "date"}
    git("worktree", "add", "-q", ".claude/worktrees/there", "-b", "side", a)
    there = claude_code.start_commit(str(repo) + "/.claude/worktrees/there", "side", time.time() + 5)
    assert there == {"commit": a, "from": "reflog"}
    assert claude_code.start_commit(str(tmp_path / "no"), "main", 1.0) == {}
    assert claude_code.start_commit("//host/share", "main", 1.0) == {}
    assert claude_code.start_commit(str(repo), "--output=x", 1_790_005_000)["commit"] == a


# ---- from the command to the router ---------------------------------------------------------------

@pytest.fixture()
def line(ledgered, client, monkeypatch):  # noqa: F811
    """The reader's requests reach the router of this test."""
    from foundry_platform import router_http
    c = _client(ledgered, client)
    asked = []

    def open_router(req, timeout):
        path = req.full_url.split("192.0.2.9:1", 1)[1]
        r = c.request(req.get_method(), path, content=req.data, headers=dict(req.header_items()))
        asked.append((path.split("?")[0], r.status_code))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, "no", {}, io.BytesIO(r.content))
        return io.BytesIO(r.content)
    monkeypatch.setattr(router_http, "open_router", open_router)
    monkeypatch.setenv("FOUNDRY_TRAINING_KEY", "coord-key")
    return SimpleNamespace(svc=ledgered, client=c, asked=asked)


def _run(tmp_path, capsys, *more, given=b'{"secrets": []}'):
    was, sys.stdin = sys.stdin, SimpleNamespace(buffer=io.BytesIO(given))
    try:
        code = claude_code.main(["--folder", str(tmp_path / "logs"), "--url", "http://192.0.2.9:1",
                                 "--state", str(tmp_path / "state" / "s.json"), "--stdin", *more])
    finally:
        sys.stdin = was
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _spooled(svc):
    out = []
    for p in training_mirror.pending(svc):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            out += json.load(f)["events"]
    return out


def test_the_command_sends_settled_files_once_without_secrets(tmp_path, line, capsys):
    p = lamp().save(tmp_path / "logs")
    lamp("s2").save(tmp_path / "logs", days=0)                   # still in use
    before = p.read_bytes(), p.stat().st_mtime_ns
    code, got = _run(tmp_path, capsys)
    assert code == 0 and (got["files"], got["records"], got["waiting_to_settle"]) == (1, 1, 1)
    (e,) = _spooled(line.svc)
    assert KEY not in json.dumps(e) and "make a lamp" in json.dumps(e) and e["redaction_status"] == "redacted"
    assert e["source_adapter"] == "claude_code" and e["facts"]["messages"][2]["author"]["model"] == "claude-a"
    assert (p.read_bytes(), p.stat().st_mtime_ns) == before      # only read
    code, got = _run(tmp_path, capsys)
    assert code == 0 and got["files"] == 0 and len(_spooled(line.svc)) == 1
    (tmp_path / "state" / "s.json").unlink()                     # lost: sent again, with the same name
    _run(tmp_path, capsys)
    a, b = _spooled(line.svc)
    assert Event(**{k: v for k, v in a.items() if k in Event.__dataclass_fields__}).event_id == \
        Event(**{k: v for k, v in b.items() if k in Event.__dataclass_fields__}).event_id


def test_the_routers_own_secrets_go_out_there(tmp_path, line, capsys, monkeypatch):
    monkeypatch.setattr(line.svc.capture, "secrets_fn", lambda: {"only-the-router-knows-this"})
    t = Talk()
    t.ask("it is only-the-router-knows-this")
    t.say("fine")
    t.save(tmp_path / "logs")
    assert _run(tmp_path, capsys)[0] == 0
    said = json.dumps(_spooled(line.svc))
    assert "only-the-router" not in said and "fine" in said and "claude-code-shop" in said


SEC = "Ab3xQ9zK7mP2" + "vT5w"                                   # made up, in two pieces


def test_secrets_of_every_form_stay_here(tmp_path, line, capsys):
    """By the name of an argument, in nested ones, in JSON inside a text and in a command."""
    t = Talk()
    t.ask("set it up")
    t.say(use("c1", "fill_form", password=SEC, env={"MY_TOKEN": SEC}, rows=[{"api_key": SEC}],
              body=json.dumps({"x": json.dumps({"client_secret": SEC})}), text=f"see https://me:{SEC}@example.com/a"),
          stop="tool_use")
    t.result("c1", "setx FOUNDRY_MCP_TOKEN " + "fnd_" + SEC * 2 + "\nX_KEY=" + "fnd_" + SEC * 2)
    t.say("done")
    t.save(tmp_path / "logs")
    assert _run(tmp_path, capsys)[1]["records"] == 1
    (e,) = _spooled(line.svc)
    assert SEC not in json.dumps(e) and e["facts"]["messages"][1]["tool_calls"][0]["arguments"]["rows"] == [
        {"api_key": "[REDACTED:secret]"}] and "done" == e["facts"]["content"]


@pytest.mark.parametrize("given", [b"", b"{", b"[]", b'{"key": "coord-key"}', b'{"secrets": "x"}'])
def test_nothing_is_sent_when_the_secrets_were_not_handed_over(tmp_path, line, capsys, given):
    lamp().save(tmp_path / "logs")
    code, got = _run(tmp_path, capsys, given=given)
    assert code == 2 and "secrets were not handed over" in got["held"] and line.asked == []
    code = claude_code.main(["--folder", str(tmp_path / "logs"), "--url", "http://192.0.2.9:1"])
    assert code == 2 and line.asked == []                        # by hand nobody handed them over


def test_a_piece_that_cannot_be_cleaned_stays_here(tmp_path, line, capsys, monkeypatch):
    lamp("s1").save(tmp_path / "logs", days=5)
    lamp("s2").save(tmp_path / "logs", days=4)
    real = claude_code.Redactor.obj

    def obj(self, o, *a, **k):
        if isinstance(o, dict) and "messages" in o and not seen:
            seen.append(1)
            raise KeyError("x")
        return real(self, o, *a, **k)
    seen = []
    monkeypatch.setattr(claude_code.Redactor, "obj", obj)
    code, got = _run(tmp_path, capsys)
    assert code == 0 and got["counts"] == {"not_cleaned": 1} and got["errors"] == ["KeyError"]
    assert [e["session_id"] for e in _spooled(line.svc)] == ["s2"]
    assert _run(tmp_path, capsys)[1]["files"] == 0


def test_a_long_text_is_cleaned_before_it_is_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "TEXT", 200)
    monkeypatch.setattr(claude_code, "NOTE", 100)
    own = "words that" + " are a secret"
    red = claude_code.Redactor([own])
    for pad in range(80, 105, 3):
        t = Talk()
        t.row("attachment", attachment={"type": "note"}, rendered=[{"content": "n " * (pad // 2) + own + " n" * 90}])
        t.ask("a" * pad + " " + own + " " + "b " * 150)
        t.say("ok")
        (e,) = read(t.save(tmp_path), clean=lambda s: red.obj({"x": s})[0]["x"])
        said = json.dumps(claude_code._row(e, red))
        assert "words that" not in said and "a secret" not in said and "left out here" in said


def test_while_the_routers_store_is_locked_they_wait(tmp_path, line, capsys, monkeypatch):
    lamp().save(tmp_path / "logs")
    from foundry_training.redact import Known
    locked = Known()
    locked.missing = "the secret store is locked"
    monkeypatch.setattr(line.svc.capture, "secrets_fn", lambda: locked)
    code, got = _run(tmp_path, capsys)
    assert code == 1 and "secret store is locked" in got["held"] and got["files"] == 0 and got["left"] == 1
    ev = {"source_adapter": "claude_code", "source_record_id": "x", "event_type": "model_call",
          "project_id": "claude-code", "timestamp": 1.0, "facts": {}}
    for url, head in (("/v1/foundry/training/events", COORD), ("/admin/api/training/events", ADMIN)):
        r = line.client.post(url, headers=head, json={"source": "claude_code", "events": [ev]})
        assert r.status_code == 503 and "try later" in r.text, url
    assert _spooled(line.svc) == []
    # locked between the question and the batch: the same
    monkeypatch.setattr(training_mirror, "held", lambda *a: "")
    code, got = _run(tmp_path, capsys)
    assert code == 1 and "503" in got["held"] and not (tmp_path / "state" / "s.json").exists()


def test_half_an_emoji_does_no_harm(tmp_path, line, capsys):
    t = Talk()
    t.ask("a cut text \ud83d")
    t.say(use("c1", "Write", **{"k\udc00": "x \ud83d\ude00 y"}), stop="tool_use")
    t.result("c1", "\ud800")
    t.say("fine \U0001f600")
    t.save(tmp_path / "logs")
    code, got = _run(tmp_path, capsys)
    assert code == 0 and got["records"] == 1 and got["counts"] == {}
    (e,) = _spooled(line.svc)
    m = e["facts"]["messages"]
    assert m[0]["content"] == "a cut text \ufffd" and m[1]["tool_calls"][0]["arguments"] == {"k\ufffd": "x \U0001f600 y"}
    assert e["facts"]["content"] == "fine \U0001f600"
    # another sender's batch with one: taken as well
    training_mirror.accept(line.svc, "kilo", [{"facts": {"t": "\ud83d"}}], "1")
    assert not list(training_mirror.spool_dir(line.svc).glob("*.part"))


def test_a_batch_that_cannot_be_written_leaves_no_piece(tmp_path, monkeypatch):
    svc = _svc(tmp_path)

    def full(a, b):
        raise OSError("disk full")
    monkeypatch.setattr(training_mirror.os, "replace", full)
    with pytest.raises(OSError):
        training_mirror.accept(svc, "kilo", [{"a": 1}], "1")
    assert list(training_mirror.spool_dir(svc).iterdir()) == []


def test_a_step_ended_from_outside_remembers_its_files(tmp_path, line, capsys, monkeypatch):
    for i in range(3):
        lamp(f"s{i}").save(tmp_path / "logs", days=9 - i)
    clock = [0.0]
    monkeypatch.setattr(claude_code, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=lambda s: None))
    monkeypatch.setattr(claude_code, "files", lambda f, real=claude_code.files: real(f))
    state, done = tmp_path / "state" / "s.json", []
    state.parent.mkdir()

    class Slow:
        def held(self):
            return ""

        def send(self, events, cursor):
            clock[0] += 3
            done.append(len(json.loads(state.read_text())["files"]) if state.exists() else 0)
    got = claude_code.run(str(tmp_path / "logs"), str(state), Slow(), nap=lambda s: done.append(f"slept {s:.0f}"))
    assert got["files"] == 3 and done == [0, "slept 3", 1, "slept 3", 2, "slept 3"]


def test_one_odd_file_does_not_stop_the_rest(tmp_path, line, capsys, monkeypatch):
    lamp("s1").save(tmp_path / "logs", days=5)
    lamp("s2").save(tmp_path / "logs", days=4)
    real = claude_code.Session.add

    def add(self, d):
        if self.sid == "s1":
            raise RecursionError("x")
        return real(self, d)
    monkeypatch.setattr(claude_code.Session, "add", add)
    code, got = _run(tmp_path, capsys)
    assert code == 0 and got["files"] == 1 and got["counts"] == {"failed": 1} and got["errors"] == ["RecursionError"]
    assert [e["session_id"] for e in _spooled(line.svc)] == ["s2"]


def test_what_was_typed_while_it_worked_is_in_the_conversation(tmp_path):
    t = Talk()
    t.ask("go")
    t.say(use("c1", "Bash", command="x"), stop="tool_use")
    t.row("attachment", attachment={"type": "queued_command", "prompt": "make it blue", "commandMode": "prompt"})
    t.result("c1", "ok")
    t.row("attachment", attachment={"type": "queued_command", "prompt": [{"type": "text", "text": "job 1 is over"}],
                                    "commandMode": "task-notification"})
    t.say("blue it is")
    t.row("attachment", attachment={"type": "queued_command", "prompt": "and again"})
    t.ask("and again")
    t.say("again")
    (e,) = read(t.save(tmp_path))
    assert [(m["role"], m["content"], (m.get("author") or {}).get("kind")) for m in e.facts["messages"]][2:] == [
        ("tool", "ok", None), ("user", "make it blue", "person"), ("user", "job 1 is over", "program"),
        ("assistant", "blue it is", "model"), ("user", "and again", "person")]
    assert "_typed" not in json.dumps(e.facts)


@pytest.mark.parametrize("calls", [1, 2])
def test_what_was_typed_inside_a_reply_never_stands_between_a_call_and_its_result(tmp_path, calls):
    """A reply is written in pieces, one row each, and the person may type between two of them."""
    t = Talk()
    typed = lambda s: t.row("attachment", attachment={                               # noqa: E731
        "type": "queued_command", "prompt": s, "commandMode": "prompt"})
    piece = lambda b: t.row("assistant", message={                                    # noqa: E731
        "role": "assistant", "id": "m1", "model": "claude-a", "content": [b], "stop_reason": "tool_use"})
    t.ask("go")
    piece({"type": "text", "text": "I look."})
    typed("make it blue")
    for i in range(calls):
        piece(use(f"c{i}", "Read", path="x"))
        typed(f"and {i}")
    for i in range(calls):
        t.result(f"c{i}", f"found {i}")
    t.say("blue it is")
    typed("thanks")
    t.say("welcome")
    (e,) = read(t.save(tmp_path))
    got = [(m["role"], m["content"]) for m in e.facts["messages"]]
    assert got == [("user", "go"), ("assistant", "I look."), *[("tool", f"found {i}") for i in range(calls)],
                   ("user", "make it blue"), *[("user", f"and {i}") for i in range(calls)],
                   ("assistant", "blue it is"), ("user", "thanks")]
    assert len(e.facts["messages"][1]["tool_calls"]) == calls and e.facts["content"] == "welcome"


@pytest.mark.parametrize("when", ["before the result", "after the result"])
def test_a_reply_that_goes_on_after_its_first_result_keeps_its_results_together(tmp_path, when):
    """A program can run the first call before the reply is complete."""
    t = Talk()
    typed = lambda: t.row("attachment", attachment={                                  # noqa: E731
        "type": "queued_command", "prompt": "make it blue", "commandMode": "prompt"})
    piece = lambda b: t.row("assistant", message={                                    # noqa: E731
        "role": "assistant", "id": "m1", "model": "claude-a", "content": [b], "stop_reason": "tool_use"})
    t.ask("go")
    piece(use("c0", "Read", path="x"))
    if when.startswith("before"):
        typed()
    t.result("c0", "found 0")
    if when.startswith("after"):
        typed()
    piece(use("c1", "Read", path="y"))
    t.result("c1", "found 1")
    t.say("blue it is")
    (e,) = read(t.save(tmp_path))
    assert [(m["role"], m["content"]) for m in e.facts["messages"]][2:] == [
        ("tool", "found 0"), ("tool", "found 1"), ("user", "make it blue")]
    assert len(e.facts["messages"][1]["tool_calls"]) == 2 and e.facts["content"] == "blue it is"


def test_the_room_a_dataset_needs_is_left_free(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(training_prep, "needs", lambda base, last=None: 20 * 1024 ** 3)
    ev = {"source_adapter": "claude_code", "source_record_id": "x", "event_type": "model_call", "project_id": "p",
          "timestamp": 1.0, "facts": {}}
    gb = [23]
    monkeypatch.setattr(training_prep, "_free_at", lambda p: gb[0] * 1024 ** 3)
    training_mirror.accept(svc, "claude_code", [ev], "1")
    gb[0] = 21
    assert "sessions are taken with" in training_mirror.held(svc, "claude_code")
    gb[0] = 20
    store = TrainingStore(str(tmp_path / "st"), allow_in_repo=True)
    assert training_mirror.fits(svc) is False
    out = training_mirror.ingest(store, training_mirror.spool_dir(svc), build=20 * 1024 ** 3)
    assert out["later"] == 1 and out["files"] == 0
    gb[0] = 22
    assert training_mirror.fits(svc) is True
    assert training_mirror.ingest(store, training_mirror.spool_dir(svc), build=20 * 1024 ** 3)["files"] == 1
    assert "build=training_prep.needs(" in Path(training_prep_worker.__file__).read_text(encoding="utf-8")


def test_the_archives_next_copy_and_the_low_disk_limit_count_too(tmp_path, monkeypatch):
    from foundry_router import training_archive as TA
    svc = _svc(tmp_path)
    cfg = SimpleNamespace(archive_dir="", archive_type="folder")
    svc.config_store = SimpleNamespace(config=SimpleNamespace(
        training_capture=cfg, data_retention=SimpleNamespace(warn_free_gb=7)))
    gb = [8]
    monkeypatch.setattr(training_prep, "_free_at", lambda p: gb[0] * 10 ** 9)
    assert training_mirror.held(svc, "claude_code") == ""
    gb[0] = 6.5
    assert "sessions are taken with 7.0 GB" in training_mirror.held(svc, "claude_code")
    store = training_prep._dirs(svc)["store"]
    store.mkdir(parents=True)
    for name in ("blobs.sqlite", "blobs.sqlite-wal", "normalized.sqlite"):
        (store / name).write_bytes(b"x" * 100)
    assert TA.room_here(svc) == 0                                     # no archive: nothing is copied
    cfg.archive_dir = str(tmp_path / "arc")
    assert TA.room_here(svc) == 200 + TA.MARGIN
    monkeypatch.setattr(TA, "room_here", lambda s: 10 * 10 ** 9)
    gb[0] = 12
    assert "sessions are taken with 12.1 GB" in training_mirror.held(svc, "claude_code")
    gb[0] = 13
    assert training_mirror.held(svc, "claude_code") == ""
    cfg.archive_prepared = False                                      # and what is not copied does not count
    gb[0] = 0.1
    out = {"errors": []}
    TA._archive_prepared(svc, None, out)
    assert "has to be copied on the router before it goes" in out["errors"][0] and "prepared" not in out
    assert not (tmp_path / "data" / "training" / "archive-tmp").exists()       # not one file was begun


def test_a_key_that_may_not_send_is_told_which_one_can(tmp_path, line, capsys):
    (key,) = [c for c in line.svc.config_store.config.clients if c.name == "coordinator"]
    key.projects = ["p"]
    lamp().save(tmp_path / "logs")
    code, got = _run(tmp_path, capsys)
    assert code == 1 and "Claude Code's sessions belong to none of them" in got["held"] and "{" not in got["held"]
    assert line.asked == [("/v1/foundry/training/events/cursor", 403)] and _spooled(line.svc) == []


def test_a_page_speaks_of_them_only_where_a_pc_sends_them(tmp_path):
    from foundry_router import clean_again
    svc = _svc(tmp_path)
    training_mirror.set_cursor(svc, "kilo", "1")
    assert training_mirror.used(svc) is False and clean_again._sent(svc) == ""
    training_mirror.set_cursor(svc, "claude_code", "1", "a-pc")
    assert training_mirror.used(svc) is True and "sending of Claude Code sessions" in clean_again._sent(svc)


def test_waiting_for_room_is_no_fault(tmp_path, monkeypatch):
    """No alert, and no worker every hour for files that it would leave where they are."""
    svc = _svc(tmp_path)
    ev = {"source_record_id": "x", "event_type": "model_call", "project_id": "p", "timestamp": 1.0, "facts": {}}
    training_mirror.accept(svc, "claude_code", [{**ev, "source_adapter": "claude_code"}], "1")
    (f,) = training_mirror.pending(svc)
    os.utime(f, (1.0, 1.0))
    w = training_mirror.waiting(svc)
    assert (w["files"], w["careful"], w["oldest"], w["oldest_other"]) == (1, 1, 1.0, None)
    training_mirror.accept(svc, "kilo", [{**ev, "source_adapter": "kilo"}], "1")
    w = training_mirror.waiting(svc)
    assert w["files"] == 2 and w["careful"] == 1 and w["oldest_other"] > 1.0


def test_no_alert_and_no_run_every_hour_for_them(tmp_path, monkeypatch):
    from foundry_router import training_alerts
    svc, _ = _safe(tmp_path / "r")
    ev = {"source_record_id": "x", "event_type": "model_call", "project_id": "p", "timestamp": 1.0, "facts": {}}
    svc.capture.store                                                 # a store there is
    svc.db.kv_set("training_archive:last", json.dumps({"finished": time.time(), "ok": True, "errors": []}))
    d = training_prep._dirs(svc)
    d["status"].write_text(json.dumps({"state": "done", "built": time.time(), "tried": time.time()}))
    training_mirror.accept(svc, "claude_code", [{**ev, "source_adapter": "claude_code"}], "1")

    def old():
        for f in training_mirror.pending(svc):
            os.utime(f, (time.time() - 90 * 3600,) * 2)
    old()
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 2 * 1024 ** 3)
    training_alerts.check(svc)
    assert "training:spool_backlog" not in svc.control.open and training_prep.plan(svc)["go"] is False
    training_mirror.accept(svc, "kilo", [{**ev, "source_adapter": "kilo"}], "1")
    old()
    training_alerts.check(svc)
    assert svc.control.open["training:spool_backlog"]["title"].startswith("1 batch(es)")
    assert training_prep.plan(svc)["go"] is True
    training_mirror.pending(svc)[1].unlink()
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 50 * 1024 ** 3)
    assert [p.name.split("-")[1] for p in training_mirror.pending(svc)] == ["claude_code"]
    assert training_prep.plan(svc)["go"] is True                      # now they fit


def test_counting_and_a_dry_run_send_nothing(tmp_path, line, capsys):
    lamp().save(tmp_path / "logs")
    assert _run(tmp_path, capsys, "--count")[1]["files"] == 1
    assert _run(tmp_path, capsys, "--dry-run")[1]["records"] == 1
    assert line.asked == [] and not (tmp_path / "state").exists()


def test_the_limits_of_one_step(tmp_path, line, capsys):
    for i in range(4):
        t = Talk(f"s{i}")
        t.ask("x" * 600_000)
        t.say("y")
        t.save(tmp_path / "logs", days=9 - i)
    code, got = _run(tmp_path, capsys, "--mb", "1")
    assert code == 0 and got["files"] == 1 and got["left"] == 3 and got["left_mb"] > 1
    assert _run(tmp_path, capsys, "--minutes", "0")[1]["files"] == 0
    assert _run(tmp_path, capsys)[1]["files"] == 3


def test_one_file_the_router_will_not_have_does_not_hold_up_the_rest(tmp_path, line, capsys, monkeypatch):
    lamp("s1").save(tmp_path / "logs", days=5)
    lamp("s2").save(tmp_path / "logs", days=4)
    real = training_mirror.accept

    def accept(svc, source, events, *a, **kw):
        if events[0]["session_id"] == "s1":
            raise ValueError("not this one")
        return real(svc, source, events, *a, **kw)
    monkeypatch.setattr(training_mirror, "accept", accept)
    code, got = _run(tmp_path, capsys)
    assert code == 0 and got["files"] == 1 and got["counts"] == {"refused": 1} and got["left"] == 0
    assert [e["session_id"] for e in _spooled(line.svc)] == ["s2"]
    monkeypatch.setattr(training_mirror, "accept", real)
    assert _run(tmp_path, capsys)[1]["files"] == 0               # not every few hours
    st = json.loads((tmp_path / "state" / "s.json").read_text())
    (was,) = st["passed"].values()
    was[2] -= claude_code.AGAIN_S + 1
    (tmp_path / "state" / "s.json").write_text(json.dumps(st))
    assert _run(tmp_path, capsys)[1]["files"] == 1               # a week later it is
    assert json.loads((tmp_path / "state" / "s.json").read_text())["passed"] == {}


def test_a_router_without_room_takes_nothing_and_the_reader_waits(tmp_path, line, capsys, monkeypatch):
    lamp().save(tmp_path / "logs")
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 4 * 1024 ** 3)
    code, got = _run(tmp_path, capsys)
    assert code == 1 and "GB are free on the router" in got["held"] and got["files"] == 0 and got["left"] == 1
    assert _spooled(line.svc) == [] and not (tmp_path / "state" / "s.json").exists()
    ev = {"source_adapter": "claude_code", "source_record_id": "x", "event_type": "model_call",
          "project_id": "claude-code", "timestamp": 1.0, "facts": {}}
    r = line.client.post("/v1/foundry/training/events", headers=COORD,
                         json={"source": "claude_code", "cursor": "1", "events": [ev]})
    assert r.status_code == 400 and "free on the router" in r.text
    # the other sources are taken as before, and their answer is the one they had
    assert line.client.post("/v1/foundry/training/events", headers=COORD, json={
        "source": "kilo", "cursor": "1", "events": [{**ev, "source_adapter": "kilo"}]}).status_code == 200
    got = line.client.get("/v1/foundry/training/events/cursor?source=kilo", headers=COORD).json()
    assert set(got) == {"source", "sender", "cursor", "waiting"}
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 50 * 1024 ** 3)
    monkeypatch.setattr(training_mirror, "CAREFUL_WAITING", 10)
    assert _run(tmp_path, capsys)[0] == 0
    lamp("s9").save(tmp_path / "logs")
    assert "wait to be taken in" in _run(tmp_path, capsys)[1]["held"]


def test_the_take_in_leaves_them_waiting_without_room(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    ev = {"source_record_id": "x", "event_type": "model_call", "project_id": "p", "timestamp": 1.0, "facts": {}}
    for s in ("claude_code", "kilo"):
        training_mirror.accept(svc, s, [{**ev, "source_adapter": s}], "1")
    store = TrainingStore(str(tmp_path / "st"), allow_in_repo=True)
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 2 * 1024 ** 3)
    out = training_mirror.ingest(store, training_mirror.spool_dir(svc))
    assert out["sources"].keys() == {"kilo"} and out["later"] == 1 and len(training_mirror.pending(svc)) == 1
    monkeypatch.setattr(training_prep, "_free_at", lambda p: 50 * 1024 ** 3)
    assert "later" not in training_mirror.ingest(store, training_mirror.spool_dir(svc))
    assert not training_mirror.pending(svc)


# ---- the dataset -----------------------------------------------------------------------------------

def _store(tmp_path, *events):
    st = TrainingStore(str(tmp_path / "prepared"), allow_in_repo=True)
    st.put_events(events)
    return st


def _foundry(rid, messages, answer, model="local-a", sid="f1", project="p", task=None, **facts):
    return Event("foundry", rid, "model_call", project, 1_795_000_000.0 + len(messages), session_id=sid,
                 task_id=task, actual_model=model, request_id=rid, facts={
                     "status": "ok", "messages": messages, "content": answer, "quality": {"outcome": "ok"},
                     "tools": [{"name": "foundry-past_find", "description": "", "parameters": {}}], **facts})


def _claude(tmp_path, t, name=""):
    return read(t.save(tmp_path / "logs", name=name), lambda *a: {"commit": "e" * 40, "from": "reflog"})


def _lines(m):
    return [json.loads(x) for n in ("train.jsonl", "validation.jsonl")
            for x in (Path(m["path"]) / n).read_text(encoding="utf-8").splitlines()]


def _export(st, tmp_path, name="d", **kw):
    return sessions.export(st, list(st.projects()), name=name, out_root=str(tmp_path / "out"), log=lambda s: None,
                           **kw)


def test_each_example_keeps_what_cannot_be_added_later(tmp_path):
    st = _store(tmp_path, *_claude(tmp_path, lamp()))
    m = _export(st, tmp_path)
    (x,) = _lines(m)
    meta = x["meta"]
    assert (meta["source"], meta["start_commit"], meta["start_commit_from"]) == ("claude_code", "e" * 40, "reflog")
    assert meta["writers"] == {"claude-a": 2, "claude-b": 1} and meta["writers_assumed"] == 0
    assert meta["result"]["commits"] == ["abc1234"] and meta["prompts_by"] == {"person": 2}
    assert m["tool_sets"] == {meta["tools_offered"]: ["Bash"]} and meta["shown"] == [shown.NOT_LOOKED] and meta["tier"] == "ok"
    assert x["messages"][2]["reasoning_content"] == "a lamp"
    assert "start_commit" in (Path(m["path"]) / "README.md").read_text(encoding="utf-8")


def test_the_routers_own_calls_keep_them_too(tmp_path):
    u = [{"role": "user", "content": "a"}]
    st = _store(tmp_path, _foundry("r1", u, "b"), _foundry(
        "r2", [*u, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}], "d", model="claude-x"))
    svc = _svc(tmp_path)
    training_quality.add_grades(svc.db, {"project_id": "p", "task_id": "S-1", "rows": [
        {"session_id": "f1", "grade": "accepted", "start": "a" * 40}]})
    (x,) = _lines(_export(st, tmp_path, known=training_quality.Known(svc.db)))
    meta = x["meta"]
    assert (meta["start_commit"], meta["start_commit_from"], meta["grade"]) == \
        ("a" * 40, "the coordinator", "accepted")
    assert meta["writers"] == {"local-a": 1, "claude-x": 1} and meta["result"] == {"ended": "ok"}
    assert meta["tools_offered"] and meta["source"] == "foundry"


def test_the_coordinator_sends_that_commit():
    """(its own tests run the whole grading; here only that the row carries what was read)"""
    src = Path(session_grades.__file__).read_text(encoding="utf-8")
    assert '{"start": s["start"]} if s["start"]' in src


def test_what_was_shown_from_past_work_is_marked(tmp_path):
    block = f"{HEAD}\n**S-9: The shop** (approved 2026-01-02)\nreturn 1\n{TAIL}"
    assert recall.CHECKED.startswith(shown.PAST_WORK) and recall.MIXED.startswith(shown.PAST_WORK)
    assert lessons.HEAD.startswith(shown.RULES) and session_search.NAME == shown.SEARCHES[0]
    notes = (ROOT / "foundry_coordinator" / "memory" / "slices.py").read_text(encoding="utf-8")
    assert shown.NOTES in notes
    from foundry_router import chat_router_tools
    assert f'"{shown.SEARCHES[1]}"' in Path(chat_router_tools.__file__).read_text(encoding="utf-8")
    st = _store(
        tmp_path,
        _foundry("r1", [{"role": "system", "content": recall.CHECKED + "\n" + lessons.HEAD},
                        {"role": "user", "content": f"build\n\n{block}\n\n{shown.NOTES}\n- x"}], "b", sid="a"),
        _foundry("r2", [{"role": "user", "content": "q"}], "", sid="b", tool_calls=[
            {"id": "1", "function": {"name": "foundry-past_find", "arguments": "{}"}}]),
        _foundry("r3", [{"role": "user", "content": "plain"}], "c", sid="c"))
    got = {x["meta"]["session_id"]: x["meta"]["shown"] for x in _lines(_export(st, tmp_path))}
    assert got == {"a": ["worked example", "past work", "rules", "notes"], "b": ["search"], "c": []}
    # without the example's text the example is still named, and the other marks stay
    got = {x["meta"]["session_id"]: x["meta"]["shown"] for x in
           _lines(_export(st, tmp_path, "e", worked_examples=False))}
    assert got["a"][0] == "worked example"


def test_whose_work_goes_in(tmp_path):
    u = [{"role": "user", "content": "a"}]
    more = [*u, {"role": "assistant", "content": "nobody recorded this"}, {"role": "user", "content": "c"}]
    st = _store(tmp_path, *_claude(tmp_path, lamp()), _foundry("r1", u, "b", sid="a"),
                _foundry("r2", more, "d", sid="b"),                       # one writer, and not recorded here
                _foundry("r3", u, "x", sid="c", model="gpt-9"),
                _foundry("r4", [{"role": "user", "content": "z"}, *more[1:]], "y", sid="c"))   # it may be either's
    every = _export(st, tmp_path)
    assert sum(every["examples"].values()) == 5 and every["filters"]["writers_left_out"] == []
    m = _export(st, tmp_path, "without", leave_out_writers=["*CLAUDE*", "gpt-*", " "])
    assert {x["meta"]["session_id"] for x in _lines(m)} == {"a"}
    assert m["skipped"]["writer_left_out"] == 2 and m["skipped"]["writer_not_known"] == 2
    assert m["conversations_with_a_writer_not_known"] == 2 and every["conversations_with_a_writer_not_known"] == 0
    assert m["filters"]["writers_left_out"] == ["*CLAUDE*", "gpt-*", " "] and m["conversations"] == 5
    assert "`*CLAUDE*`" in (Path(m["path"]) / "README.md").read_text(encoding="utf-8")
    assert {x["meta"]["session_id"]: x["meta"]["writers"] for x in _lines(every)}["b"] == {"?": 1, "local-a": 1}
    assert sum(_export(st, tmp_path, "again")["examples"].values()) == 5       # everything is still stored


def test_a_fixed_test_task_is_in_no_dataset(tmp_path):
    try:
        from foundry_training import fixed_sprints
    except ImportError:
        pass                                                   # it comes with the test tasks themselves
    else:
        assert (fixed_sprints.KEY, fixed_sprints.MARK) == (never.KEY, never.MARK)
    told = Talk("s2")
    told.ask("show me how S-7 was built")
    told.say("so")
    near = Talk("s3")
    near.ask("show me how S-77 was built")
    near.say("so")
    tried = Talk("s4")
    tried.ask("run it")
    tried.say("in " + never.MARK + "3")
    st = _store(tmp_path, *_claude(tmp_path, told), *_claude(tmp_path, near), *_claude(tmp_path, tried),
                _foundry("r1", [{"role": "user", "content": "see S-7"}], "b", sid="a"),
                _foundry("r2", [{"role": "user", "content": f"{never.MARK}2"}], "b", sid="b"))
    st.set_checkpoint(never.KEY + "p", json.dumps(["S-7"]))
    m = _export(st, tmp_path)
    assert {x["meta"]["session_id"] for x in _lines(m)} == {"s3", "a"}
    assert m["skipped"]["test_task"] == 2 and m["skipped"]["test_sprint"] == 1
    # the answer after a compaction no longer names the sprint: the whole session stays out
    for i, said in enumerate(("show me S-7", "open sprints/s-7.md", "see docs/S-7_plan.md", "the S-7-R1 one")):
        d = tmp_path / f"long{i}"
        d.mkdir()
        st = _store(d)
        for rid, text, n in (("1", said, 1), ("2", "write its answer", 2), ("3", "and a poem", 3)):
            (e,) = [_foundry(rid, [{"role": "user", "content": text}], f"answer {n}", sid="long")]
            e.source_adapter, e.timestamp = "claude_code", 1_795_000_000.0 + n
            st.put_events([e])
        assert _lines(_export(st, d)) and not st.checkpoint(never.KEY + "p")
        st.set_checkpoint(never.KEY + "p", json.dumps(["S-7"]))
        m = _export(st, d, "e")
        assert _lines(m) == [] and m["skipped"]["test_sprint"] == 3
    # a helper says it, or the one that started it: both stay out, and another session's work stays in
    for i, (first, second) in enumerate((("do S-7", "make it"), ("go on", "the answer of S-7"), ("go on", "make it"))):
        d = tmp_path / f"family{i}"
        d.mkdir()
        st = _store(d)
        st.set_checkpoint(never.KEY + "p", json.dumps(["S-7"]))
        for rid, sid, parent, text in (("1", "main", None, first), ("2", "agent-1", "main", second),
                                       ("3", "agent-2", "agent-1", "and this"), ("4", "other", None, "a lamp")):
            e = _foundry(rid, [{"role": "user", "content": text}], f"answer {rid}", sid=sid)
            e.source_adapter, e.parent_session_id = "claude_code", parent
            st.put_events([e])
        m = _export(st, d)
        assert sorted(x["meta"]["session_id"] for x in _lines(m)) == (["other"] if i < 2 else ["agent-1", "agent-2", "main", "other"])
        assert m["skipped"].get("test_sprint", 0) == (3 if i < 2 else 0)
    # what a tool was given counts too, also after a line's end and in JSON inside a text
    test = never.Test(st)
    for given in ({"text": "a\nS-7"}, json.dumps({"text": "a\nS-7"}), {"S-7": 1}):
        assert test.why([{"role": "assistant", "tool_calls": [{"name": "x", "arguments": given}]}], "claude_code") == "test_sprint"
    assert never._names([]) is None and never._names(["Polish"]).search("polish it") is None
    st.set_checkpoint(never.KEY + "p", "[")
    with pytest.raises(ValueError, match="cannot be read, and no dataset"):
        never.Test(st)
    # a session in the folder of a try is not even read
    counts = {}
    p = lamp("s5", cwd=f"/x/{never.MARK}2").save(tmp_path / "logs")
    assert list(claude_code.records(str(p), counts, lambda *a: {})) == [] and counts == {"test_task": 1}


def test_a_bench_case_stays_the_one_it_was(tmp_path):
    more = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
    st = _store(tmp_path, _foundry("r1", more, "d"))
    (_, calls), = sessions._calls(st, "p")
    (last, inside), = sessions.conversations(st, calls)
    asked = sessions.build_example(st, last, inside, {})["messages"]
    assert asked[1]["author"] == {"kind": "model", "model": "local-a"}
    (x,) = _lines(_export(st, tmp_path))
    assert x["meta"]["writers_assumed"] == 1 and "assumed" not in json.dumps(x["messages"])


def test_past_work_and_the_bench_do_not_take_them(tmp_path):
    st = _store(tmp_path, *_claude(tmp_path, lamp()), _foundry("r1", [{"role": "user", "content": "a"}], "b"))
    assert [s for p in st.projects() for s, _ in sessions._calls(st, p)] == ["f1"]
    assert {s for p in st.projects() for s, _ in sessions._calls(st, p, every=True)} == {"f1", "s1"}


# ---- the setting, from the page to the worker --------------------------------------------------------

def test_the_setting_reaches_the_dataset(tmp_path, client, app, monkeypatch):
    svc = app.state.services
    cap = svc.config_store.config.training_capture
    assert cap.prep_leave_out_writers == []                                       # as delivered: everybody
    url = "/admin/api/training/capture"
    r = client.post(url, json={"prep_leave_out_writers": [" *claude* ", "", "gpt-*", "gpt-*"]}, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert svc.config_store.config.training_capture.prep_leave_out_writers == ["*claude*", "gpt-*"]
    assert training_prep.status(svc)["leave_out_writers"] == ["*claude*", "gpt-*"]
    for bad in ("claude", [1], ["x" * 201], ["x"] * 101):
        assert client.post(url, json={"prep_leave_out_writers": bad}, headers=ADMIN).status_code == 400


def test_the_worker_takes_the_names(tmp_path, monkeypatch):
    from tests.test_training_prep import _args, _capture
    st = _capture(tmp_path)
    assert training_prep_worker.main(_args(tmp_path, st)) == 0
    status = json.loads((tmp_path / "training" / "prep-status.json").read_text())
    assert status["dataset"]["models"] and sum(status["dataset"]["examples"].values()) == 3
    assert "writer_not_known" not in status["dataset"]             # nobody's work is left out: nothing to say
    assert training_prep_worker.main(_args(tmp_path, st) + ["--leave-out-writer=m"]) == 0
    status = json.loads((tmp_path / "training" / "prep-status.json").read_text())
    assert sum(status["dataset"]["examples"].values()) == 0 and status["dataset"]["writer_not_known"] == 0
    src = Path(training_prep.__file__).read_text(encoding="utf-8")
    assert 'cmd.append(f"--leave-out-writer={name}")' in src


def test_the_page_has_the_control_and_the_sentence():
    s = PAGE.read_text(encoding="utf-8")
    assert 'id="prep-writers"' in s and "prep_leave_out_writers: $(\"#prep-writers\")" in s
    assert "ds.writer_not_known != null" in s and "because a reply in them has no recorded model" in s
    assert "the terms of the model makers" in s and 'data-writer="${esc(m)}"' in s


@node
def test_a_click_on_a_writer_adds_it_once(tmp_path):
    s = PAGE.read_text(encoding="utf-8")
    block = between(s, '  document.querySelectorAll("[data-writer]")', '  document.querySelectorAll("[data-grade]")')
    out = run_js(tmp_path, """
const box = {value: "gpt-*"}, a = {dataset: {writer: "claude-a"}};
globalThis.$ = () => box;
globalThis.document = {querySelectorAll: () => [a]};
""" + block + """
a.onclick({preventDefault() {}}); a.onclick({preventDefault() {}});
console.log(JSON.stringify(box.value));""")
    assert out == "gpt-*, claude-a"
