"""v0.181.406: one odd reading stops no session, a review packet is counted in its reviewer's own
tokens, and a single question says that nobody goes on with it."""
from foundry_coordinator import context_window as CW
from foundry_coordinator import packet_tokens as PT
from foundry_coordinator import review as R
from foundry_coordinator.adapters.foundry import FoundryClient

OPUS, GPT = "claude-opus-5-6", "gpt-5.6"


def turns(*sizes, note=""):
    out = [{"info": {"role": "assistant", "tokens": {"input": 10, "cache": {"read": n - 10}}}}
           for n in sizes]
    return out + ([{"parts": [{"text": note}]}] if note else [])


def test_one_turn_far_above_the_one_before_waits_for_the_next():
    assert CW.sudden(turns(178_000, 355_000))
    assert not CW.sudden(turns(178_000, 355_000, 180_000))
    assert not CW.sudden(turns(178_000, 355_000, 357_000))       # it really is that big
    assert not CW.sudden(turns(178_000, 200_000)) and not CW.sudden(turns(355_000))
    assert CW.sudden(turns(355_000), lambda: turns(178_000, 355_000))
    assert not CW.sudden(turns(100_000, 160_000,
                               note="context guard: ~203k tokens would overflow the window"))


class Store:
    def __init__(self):
        self.kv = {}

    def meta(self, k):
        return self.kv.get(k)

    def set_meta(self, k, v):
        self.kv[k] = v


def test_the_low_end_of_the_reviewers_own_reviews():
    s = Store()
    assert PT.chars_per_token(s, "Rev", OPUS)[0] == 2.0
    assert PT.chars_per_token(s, "Rev", GPT)[0] == 3.0
    assert PT.chars_per_token(s, "Rev")[0] == 2.5
    PT.note(s, "Rev", OPUS, 600_000, 290_000)
    PT.note(s, "Rev", OPUS, 600_000, 310_000)
    assert PT.note(s, "Rev", OPUS, 600_000, 620_000) is None     # two calls added up
    assert PT.note(s, "Rev", OPUS, 3_000, 2_000) is None         # mostly the schema
    per, why = PT.chars_per_token(s, "Rev", OPUS)
    assert per == 1.935 and "last 2 review(s)" in why
    assert PT.chars_per_token(s, "Rev")[0] == 1.935              # its newest model
    assert PT.chars_per_token(s, "Rev", GPT)[0] == 3.0           # another model: its own figure
    for _ in range(PT.KEEP):
        PT.note(s, "Rev", OPUS, 600_000, 280_000)
    assert PT.chars_per_token(s, "Rev", OPUS)[0] == 2.143


def test_the_packet_holds_what_fits_the_window():
    b = R.packet_budget({}, {"context": 200_000, "output": 8_000, "chars_per_token": 2.0,
                             "chars_from": "measured"}, "Rev")
    assert b["packet_chars"] == int(196_000 * 2.0 * 0.9) - len(R.SYSTEM) - 2000
    assert R.est_tokens(b["packet_chars"], b["chars_per_token"]) < 196_000
    assert "at 2.00 characters a token (measured)" in b["source"]


def test_a_single_question_says_so(monkeypatch):
    sent = []

    def req(self, method, path, body=None, headers=None, timeout=None, query=None):
        sent.append(headers)
        return {"choices": [{"message": {"content": "ok"}}]}, {}
    monkeypatch.setattr(FoundryClient, "_req", req)
    f = FoundryClient.__new__(FoundryClient)
    f.chat("Rev", [], session_id="s1")
    f.chat("Rev", [], session_id="s1", one_time=False)
    assert sent == [{"x-session-id": "s1", "x-foundry-one-time": "1"}, {"x-session-id": "s1"}]
