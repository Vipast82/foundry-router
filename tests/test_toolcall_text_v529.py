"""Item 7 of the Media_Gen 5.29 router prompt: a bare `<function NAME>` outside <tool_call>,
read only for an offered tool's exact name with a parameter after it; and thinking off on
turns with tools for the models agent_brain.no_think_with_tools lists."""
from types import SimpleNamespace

from foundry_router import toolcall_text as T

TOOLS = [{"type": "function", "function": {"name": "foundry_call_tool", "parameters": {
    "type": "object", "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}}}}},
         {"type": "function", "function": {"name": "foundry_find_tools", "parameters": {
             "type": "object", "properties": {"query": {"type": "string"}}}}}]

# the shape qwen3.8-flash writes when it drops the <tool_call> wrapper and the "="
CHECK = ("<function foundry_call_tool>\n<parameter name>\nMedia_Gen_media_check_job\n</parameter>\n"
         "<parameter arguments>\n{\"job_id\": \"0123456789ab\"}\n</parameter>\n</function>")


def test_a_bare_space_form_call_to_an_offered_tool_is_read():
    calls, rest = T.extract(CHECK, TOOLS)
    assert calls == [{"name": "foundry_call_tool", "arguments": {
        "name": "Media_Gen_media_check_job", "arguments": {"job_id": "0123456789ab"}}}]
    assert rest == ""
    find = "Let me look.\n<function foundry_find_tools>\n<parameter query>\nshort film\n</parameter>"
    calls, rest = T.extract(find, TOOLS)
    assert calls == [{"name": "foundry_find_tools", "arguments": {"query": "short film"}}]
    assert rest == "Let me look."


def test_prose_and_unknown_names_stay_text():
    for text in ("Use <function NAME> with <parameter KEY> tags to call a tool.",
                 "<function find_tools>\n<parameter query>\nx\n</parameter>",    # not an exact name
                 "<function foundry_find_tools> is how you search",               # no parameter after
                 "<function media_check_job>\n<parameter job_id>\n1\n</parameter>"):  # not offered
        assert T.extract(text, TOOLS) == ([], text), text


def test_the_stream_gate_holds_a_bare_space_form_call():
    g = T.Gate()
    shown = g.feed("Checking now. ") + g.feed(CHECK[:20]) + g.feed(CHECK[20:])
    calls, owed = g.finish(TOOLS)
    assert shown == "Checking now. " and owed == "" and calls[0]["name"] == "foundry_call_tool"


def _runner(patterns):
    from foundry_router.brain.agent import AgentRunner
    r = AgentRunner.__new__(AgentRunner)
    r.brain = SimpleNamespace(cfg=SimpleNamespace(reasoning_effort="high",
                                                  no_think_with_tools=patterns))
    r.model_registry = SimpleNamespace(get=lambda m: {"capabilities": ["thinking", "tools"]})
    r.pool = SimpleNamespace(backend_info=lambda m: {"type": "openai-compatible"})
    return r


def test_thinking_is_off_with_tools_only_for_listed_models():
    r = _runner(["qwen3.5"])
    tools = [{"type": "function"}]
    assert r._think_with_tools("Qwen3.5-35B-A3B-UD-IQ3_XXS", tools) is False
    assert r._think_with_tools("Qwen3.5-35B-A3B-UD-IQ3_XXS", None) == r._think_for("Qwen3.5-35B-A3B-UD-IQ3_XXS")
    assert r._think_with_tools("qwen3.8-flash-next", tools) == r._think_for("qwen3.8-flash-next")
    assert _runner([])._think_with_tools("Qwen3.5-35B", tools) == r._think_for("Qwen3.5-35B")
