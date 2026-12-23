"""A reply cut at its output limit in the middle of a code block (seen in a chat, 2026-12-22): the
note under it named a tool call nobody had begun, came as reasoning after the answer (a stray
<think>), and stood with the route line inside the open code block."""
import json

import pytest

from foundry_router.brain import prompts
from foundry_router.brain.agent import AgentEvent
from foundry_router.facade import ollama_api
from foundry_router.facade import translate as tr
from foundry_router.pool.protocols import ChatResult
from tests.test_brain_and_clients import AnswerPool, direct  # noqa: F401 (a fixture)
from tests.test_thinking_context import CapturePool

CODE = "Here it is:\n\n```html\n<p>one</p>\n$('rRank')."
NOTE = "⚠️ reply cut at the 32,768-token output limit"
VIA = "— via qwen @ b1"


class Cut(CapturePool):
    def __init__(self, text=CODE, finish="length", cut_call="", thinking=""):
        super().__init__("openai-compatible")
        self.text, self.finish, self.cut_call, self.thinking = text, finish, cut_call, thinking

    def result(self, **kw):
        return ChatResult(prompt_tokens=50, completion_tokens=32768, finish_reason=self.finish,
                          cut_call=self.cut_call, **kw)

    async def chat(self, model, messages, **kw):
        self.sent.append(messages)
        return self.result(content=self.text, thinking=self.thinking), "b1"

    async def chat_stream(self, model, messages, **kw):
        self.sent.append(messages)
        if self.thinking:
            yield {"content": "", "thinking": self.thinking, "done": False}
        for at in range(0, len(self.text), 7):
            yield {"content": self.text[at:at + 7], "done": False}
        yield self.result().done_frame()


@pytest.fixture
def ask(app, client):
    svc = app.state.services
    real, cfg = svc.pool, svc.config_store.config.agent_brain
    was = cfg.direct_stream

    def go(pool, footer=1, live=True, path="/api/chat", **body):
        svc.pool, cfg.direct_stream = pool, live
        svc.personas.upsert("Page", execution_mode="direct", model_allowlist=["qwen"], pinned_models=[],
                            max_output_tokens=32768, route_footer=footer)
        body.setdefault("messages", [{"role": "user", "content": "write the page"}])
        return client.post(path, json={"model": "Page", **body})
    yield go
    svc.pool, cfg.direct_stream = real, was


def frames(r) -> list:
    """(kind, text) of each piece as the client gets it."""
    out = []
    for line in r.text.splitlines():
        m = json.loads(line)["message"] if line.strip() else {}
        out += [(k, m[k]) for k in ("thinking", "content") if m.get(k)]
    return out


def text(fr, kind="content") -> str:
    return "".join(t for k, t in fr if k == kind)


def test_the_note_and_the_route_line_stand_under_the_code(ask):
    fr = frames(ask(Cut()))
    body = text(fr)
    assert body.startswith(CODE + "\n```\n\n" + NOTE), body
    assert body.rstrip().splitlines()[-1].startswith(VIA) and body.count("```") == 2
    assert tr.fence_end(body) == "" and "tool call" not in body
    # nothing is sent as reasoning once the answer began
    first = next(i for i, (k, _) in enumerate(fr) if k == "content")
    assert [k for k, _ in fr[first:]] == ["content"] * (len(fr) - first)


def test_the_openai_route_says_the_same(ask):
    r = ask(Cut(), path="/v1/chat/completions", stream=True)
    deltas = [json.loads(x[6:])["choices"][0]["delta"] for x in r.text.splitlines()
              if x.startswith("data: {") and json.loads(x[6:]).get("choices")]
    body = "".join(d.get("content") or "" for d in deltas)
    assert body.startswith(CODE + "\n```\n\n" + NOTE) and VIA in body
    kinds = [k for d in deltas for k in ("reasoning_content", "content") if d.get(k)]
    assert "reasoning_content" not in kinds[kinds.index("content"):]


@pytest.mark.parametrize("how", [{"live": False}, {"stream": False}])
def test_a_reply_sent_in_one_piece_closes_the_block_too(ask, how):
    r = ask(Cut(), **how)
    fr = frames(r)
    assert text(fr).startswith(CODE + "\n```\n\n" + VIA)
    assert fr[-1][0] == "content" and "tool call" not in text(fr, "thinking")


def test_without_the_route_line_the_answer_is_left_alone(ask):
    fr = frames(ask(Cut(), footer=0))
    assert text(fr) == CODE and NOTE in text(fr, "thinking")


def test_a_whole_answer_is_as_before(ask):
    whole = "```\nx\n```\nDone."
    for live in (True, False):
        body = text(frames(ask(Cut(whole, finish="stop"), live=live)))
        assert body.startswith(whole + "\n\n" + VIA) and "⚠️" not in body


@pytest.mark.parametrize("kind", ["answer_delta", "answer", "fallback"])
def test_the_routed_path_closes_the_block_too(direct, client, monkeypatch, kind):     # noqa: F811
    """A persona with a main model or a routing brain: answer in pieces, whole, or from the fallback."""
    class Half(AnswerPool):
        def _res(self):
            return ChatResult(content=CODE, prompt_tokens=5, completion_tokens=4, finish_reason="stop")
    direct(Half())
    # one pool for the facade and the router model's runner, as in a running router
    monkeypatch.setattr(direct.svc.agent, "pool", direct.svc.pool)
    direct.svc.personas.upsert("Chat-Agent", enabled=1, route_footer=1, model_allowlist=["local-a"],
                               pinned_models=["local-a"])
    if kind != "fallback":                        # the brain cannot be reached here: that is the fallback
        async def events(svc, ctx):
            ctx.logger.models_used = [{"model": "local-a", "backend": "o1"}]
            for at in range(0, len(CODE), 9) if kind == "answer_delta" else [0]:
                yield AgentEvent(kind, CODE[at:at + 9] if kind == "answer_delta" else CODE)
        monkeypatch.setattr(ollama_api, "_run_events", events)
    fr = frames(client.post("/api/chat", json={"model": "Chat-Agent",
                                               "messages": [{"role": "user", "content": "q"}]}))
    assert text(fr).startswith(CODE + "\n```\n\n— via local-a @ o1"), text(fr)


def test_a_call_that_was_cut_is_still_named(ask):
    body = text(frames(ask(Cut("Writing it.", cut_call="write_file"))))
    assert "the call to write_file was incomplete, so it did not run" in body


def test_a_reply_that_was_all_thinking_says_so(ask):
    fr = frames(ask(Cut("", thinking="hm")))
    assert "before any answer was written" in text(fr, "thinking") and not text(fr)


def test_the_note_does_not_go_back_to_the_model(ask):
    pool = Cut()
    body = text(frames(ask(pool)))
    ask(pool, messages=[{"role": "user", "content": "write the page"},
                        {"role": "assistant", "content": body}, {"role": "user", "content": "continue"}])
    back = next(m["content"] for m in pool.sent[-1] if m["role"] == "assistant")
    assert back.startswith(CODE) and "reply cut" not in back
    said = "⚠️ reply cut at 8,192 output tokens, but Foundry allowed 32,768 — the BACKEND stopped it."
    assert prompts.scrub_router_content("Text.\n\n" + said) == "Text.\n\n"
    kept = "⚠️ The reply was cut in half by the editor."
    assert prompts.scrub_router_content(kept) == kept


@pytest.mark.parametrize("body,end", [
    ("", ""), ("plain", ""), ("```\nx\n```", ""), ("```js\nx", "\n```"), ("```js\nx\n", "```"),
    ("````md\n```\nx\n```\n", "````"), ("~~~\n```\n", "~~~"), ("```x``` inline\nmore", ""),
    ("1. step\n   ```sh\n   ls", "\n```"), ("```\na\n```\nb\n```py\nc", "\n```"),
    ("```\n```js\nx", "\n```")])
def test_what_closes_a_code_block(body, end):
    assert tr.fence_end(body) == end and tr.fence_end(body + end) == ""
    assert tr.add_below(body, "") == body and tr.add_below(body, "!") == body + end + "!"
