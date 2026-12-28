"""v0.181.372: a tool call that was cut off (token limit, broken stream) is never handed on as a
call: half a file would be written, or half a command run."""

import json

import httpx
import pytest

from foundry_router import toolcall_text as TT
from foundry_router.pool.protocols import ChatResult, make_protocol

T = [{"type": "function", "function": {"name": "write", "parameters": {"properties": {
    "path": {"type": "string"}, "content": {"type": "string"}}}}},
     {"type": "function", "function": {"name": "stop", "parameters": {"properties": {}}}}]
OPEN = ("<tool_call>\n<function=write>\n<parameter=path>\na.lua\n</parameter>\n"
        "<parameter=content>\nlocal x = 1\nlocal function sa")
WHOLE = "<tool_call>\n<function=write>\n<parameter=path>\na.lua\n</tool_call>"


def sse(objs, done=True):
    return "".join("data: " + json.dumps(o) + "\n\n" for o in objs) + (
        "data: [DONE]\n\n" if done else "")


def client(text=None, body=None):
    return httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text=text) if text is not None
        else httpx.Response(200, json=body)))


async def stream(proto, text):
    out = []
    async for ch in make_protocol(*proto, client(text), **PROTO_KW[proto[0]]).chat_stream(
            "m", [{"role": "user", "content": "x"}], tools=T):
        out.append(ch)
    return out[-1], "".join(c.get("content") or "" for c in out)


PROTO_KW = {"openai-compatible": {"flavor": "llamacpp"}, "anthropic-compatible": {}}
OAI = ("openai-compatible", "http://x", "")
ANT = ("anthropic-compatible", "http://x", "")


def text_frames(content, finish):
    f = [{"choices": [{"delta": {"content": content}}]}]
    return f + ([{"choices": [{"delta": {}, "finish_reason": finish}]}] if finish else [])


def call_frames(args, finish, name="write"):
    f = [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {
        "name": name, "arguments": args}}]}}]}]
    return f + ([{"choices": [{"delta": {}, "finish_reason": finish}]}] if finish else [])


@pytest.mark.parametrize("finish,done", [("length", True), ("", False)])
async def test_half_a_call_written_as_text_is_not_a_call(finish, done):
    last, text = await stream(OAI, sse(text_frames(OPEN, finish), done))
    assert last["done"] and not last["tool_calls"] and last["finish_reason"] == "length"
    assert last["cut_call"] == "write" and "local function sa" in text


async def test_half_a_call_written_as_text_plain():
    p = make_protocol(*OAI, client(body={"choices": [{
        "message": {"content": OPEN}, "finish_reason": "length"}]}), flavor="llamacpp")
    r = await p.chat("m", [{"role": "user", "content": "x"}], tools=T)
    assert not r.tool_calls and r.finish_reason == "length" and r.cut_call == "write"


async def test_a_whole_call_before_the_cut_one_still_counts():
    last, text = await stream(OAI, sse(text_frames(WHOLE + "\n" + OPEN, "length")))
    assert [c["arguments"] for c in last["tool_calls"]] == [{"path": "a.lua"}]
    assert last["finish_reason"] == "length" and "local function sa" not in text


@pytest.mark.parametrize("finish", ["stop", "tool_calls"])
async def test_a_reply_that_ended_by_itself_needs_no_closing_tags(finish):
    """What v0.181.129 reads: the local model leaves closing tags out."""
    last, _ = await stream(OAI, sse(text_frames(OPEN, finish)))
    assert last["tool_calls"][0]["name"] == "write" and last["finish_reason"] == "tool_calls"
    assert not last["cut_call"]
    # a server that names no reason but ends the stream properly
    last, _ = await stream(OAI, sse(text_frames(OPEN, "")))
    assert last["tool_calls"]


@pytest.mark.parametrize("finish,done", [("length", True), ("", False)])
@pytest.mark.parametrize("args", ['{"path": "a.lua", "content": "local x', ""])
async def test_half_a_structured_call_is_not_a_call(finish, done, args):
    last, _ = await stream(OAI, sse(call_frames(args, finish), done))
    assert not last["tool_calls"] and last["finish_reason"] == "length"
    assert last["cut_call"] == "write"
    res = ChatResult.from_done_frame(last)
    assert res.cut_call == "write" and res.done_frame()["cut_call"] == "write"


async def test_a_whole_structured_call_at_the_limit_still_counts():
    last, _ = await stream(OAI, sse(call_frames('{"path": "a"}', "length")))
    assert last["tool_calls"][0]["arguments"] == {"path": "a"} and not last["cut_call"]
    # and a call with no arguments, when the reply was not cut
    last, _ = await stream(OAI, sse(call_frames("", "tool_calls", "stop")))
    assert last["tool_calls"][0]["name"] == "stop"


async def test_half_a_structured_call_plain():
    for args in ('{"path": "a.l', ""):
        p = make_protocol(*OAI, client(body={"choices": [{"message": {"tool_calls": [
            {"id": "1", "function": {"name": "write", "arguments": args}}]},
            "finish_reason": "length"}]}), flavor="llamacpp")
        r = await p.chat("m", [{"role": "user", "content": "x"}], tools=T)
        assert not r.tool_calls and r.cut_call == "write" and r.finish_reason == "length"


def ant_frames(part, stop, closed):
    f = [{"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
         {"type": "content_block_start", "index": 0,
          "content_block": {"type": "tool_use", "id": "t1", "name": "write", "input": {}}}]
    if part:
        f.append({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": part}})
    if closed:
        f.append({"type": "content_block_stop", "index": 0})
    if stop:
        f += [{"type": "message_delta", "delta": {"stop_reason": stop},
               "usage": {"output_tokens": 5}}, {"type": "message_stop"}]
    return f


@pytest.mark.parametrize("part,stop,closed,ok", [
    ('{"path": "a', "max_tokens", True, False), ('{"path": "a', "", False, False),
    ("", "max_tokens", False, False), ('{"path": "a"}', "tool_use", True, True),
    ("", "tool_use", True, True)])
async def test_the_anthropic_stream(part, stop, closed, ok):
    last, _ = await stream(ANT, sse(ant_frames(part, stop, closed), done=False))
    assert bool(last["tool_calls"]) is ok
    assert (last["finish_reason"] == "length") is (not ok) and bool(last["cut_call"]) is (not ok)


async def test_the_anthropic_reply():
    for stop, n in (("max_tokens", 0), ("tool_use", 1)):
        p = make_protocol(*ANT, client(body={"content": [
            {"type": "text", "text": "I write it."},
            {"type": "tool_use", "id": "t1", "name": "write", "input": {"path": "a"}}],
            "stop_reason": stop, "usage": {}}))
        r = await p.chat("m", [{"role": "user", "content": "x"}], tools=T)
        assert len(r.tool_calls) == n and bool(r.cut_call) is (n == 0)


def test_which_blocks_count_as_whole():
    js = '<tool_call>{"name": "write", "arguments": {"path": "a"}}'
    assert TT.extract(js, T, cut=True)[0]                        # its JSON is closed
    assert not TT.extract(js[:-3], T, cut=True)[0]
    assert TT.cut_name(js[:-3], T) == "write"
    bare = "<function=write>\n<parameter=path>\na.lua"
    assert TT.extract(bare, T)[0] and not TT.extract(bare, T, cut=True)[0]
    assert TT.extract(bare + "\n</function>", T, cut=True)[0]
    assert TT.cut_name("no call here", T) == "" == TT.cut_name(WHOLE, T)


def test_the_openai_answer_says_length():
    from foundry_router.facade.openai_api import _finish_from
    assert _finish_from({"done_reason": "length"}, False) == "length"
