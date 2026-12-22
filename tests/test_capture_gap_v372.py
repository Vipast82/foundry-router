"""v0.181.372: the training capture's heavy part (pictures, redaction, JSON) runs on the writer
thread, and one long text no longer holds the whole process for one search."""

import json
import random
import threading

import pytest

from foundry_router import capture as C
from foundry_router.pool.protocols import ChatResult
from foundry_training import redact as R
from tests.test_training_capture_purposes import _cap


def _finish(cap, messages, **kw):
    C.reset_request()
    tok = cap.begin_call("strata", persona="")
    cap.finish_call(tok, model="m", backend="strata", messages=messages, tools=None, settings={},
                    result=ChatResult(content="a"), **kw)


def test_the_heavy_part_is_not_done_by_the_caller(tmp_path, monkeypatch):
    cap = _cap(tmp_path)
    seen = []
    real = R.Redactor.obj
    monkeypatch.setattr(R.Redactor, "obj", lambda self, *a, **k: (
        seen.append(threading.current_thread().name), real(self, *a, **k))[1])
    messages = [{"role": "user", "content": "q", "parts": [{"text": "one"}]}]
    _finish(cap, messages)
    messages.append({"role": "assistant", "content": "added later"})       # the tool loop goes on
    messages[0]["parts"].append({"text": "two"})
    messages[0]["content"] = "changed"
    row = [r for r in cap.records() if r["kind"] == "backend_call"][0]
    body = row["body"] if isinstance(row["body"], dict) else json.loads(row["body"])
    assert body["request"]["messages"] == [
        {"role": "user", "content": "q", "parts": [{"text": "one"}]}]
    assert seen and set(seen) == {"foundry-capture-writer"}


def test_a_fault_while_the_record_is_made_is_counted_and_the_next_is_written(tmp_path, monkeypatch):
    cap = _cap(tmp_path)
    real, bad = R.Redactor.obj, [True]

    def obj(self, *a, **k):
        if bad.pop() if bad else False:
            raise RuntimeError("broken")
        return real(self, *a, **k)
    monkeypatch.setattr(R.Redactor, "obj", obj)
    _finish(cap, [{"role": "user", "content": "first"}])
    _finish(cap, [{"role": "user", "content": "second"}])
    assert "second" in json.dumps(cap.records(), default=str)
    assert cap.errors == 1 and "broken" in cap.last_error


SECRETS = ["password: hunter2secret", "token:\n   abcdef123456", "api_key\n = 'abcdef123456'",
           "Authorization:\n Basic abcdefghijk", "Bearer\nabcdefghijklmnop1234",
           "sk-ant-REDACTED", "someone@example.com", "x-api-key : aaaaaaaaaaaa",
           ".ROBLOSECURITY =\n  zzzzzzzzzzzzz", "secret=\"abcdefghij\"", "plain words here"]


@pytest.mark.parametrize("seed", range(6))
def test_a_text_in_pieces_is_redacted_like_the_whole(monkeypatch, seed):
    rnd = random.Random(seed)
    text = "".join(rnd.choice(SECRETS) + rnd.choice(["\n", "\n\n", " ", "\n  ", ";\n"])
                   for _ in range(400))
    monkeypatch.setattr(R, "PIECE", 10 ** 9)
    fa, fb = R.Findings(), R.Findings()
    whole = R.Redactor().text(text, "$", fa)
    monkeypatch.setattr(R, "PIECE", 60)
    assert len(R._pieces(text)) > 20 and "".join(R._pieces(text)) == text
    assert R.Redactor().text(text, "$", fb) == whole and fa.kinds() == fb.kinds()
    assert "hunter2" not in whole and "example.com" not in whole


def test_a_private_key_longer_than_a_piece_goes_whole(monkeypatch):
    monkeypatch.setattr(R, "PIECE", 60)
    text = ("words\n" * 40 + "-----BEGIN RSA PRIVATE KEY-----\n" + "QUJD\n" * 80
            + "-----END RSA PRIVATE KEY-----\n" + "words\n" * 40)
    out = R.Redactor().text(text)
    assert "QUJD" not in out and out.count("[REDACTED:private-key]") == 1


def test_no_search_is_given_the_whole_of_a_long_text():
    """The rule behind the pause: a search holds Python for its whole length."""
    text = "local function handler(player, value) -- see docs/progress/STATE.md\n" * 15000
    parts = R._pieces(text)
    assert max(map(len, parts)) <= 2 * R.PIECE + 200 and "".join(parts) == text
