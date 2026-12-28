"""v0.181.372 (11/R5): a model's own earlier answer reaches it as it was written. Only
Foundry's own status formats are taken out, and never inside a code fence or tool markup."""
from foundry_router import keepalive
from foundry_router.brain import prompts
from foundry_router.facade import ollama_api

README = ("<write_to_file>\n<path>README.md</path>\n<content>\n# Setup\n"
          "✅ Python 3.11 installed\n⚠️ Do not run as root\n⚙️ Settings live in config.toml\n"
          "Status: still working on Linux support\n\n\n\nEnd.\n</content>\n</write_to_file>")
LIST = "Done so far:\n✅ login page\n✅ password reset\n⚠️ email not sent yet\n🔧 next: the API"


def _content(text: str) -> str:
    (m,) = ollama_api._canonical_messages([{"role": "assistant", "content": text}])
    return m["content"]


def test_a_check_mark_list_and_a_file_written_by_a_tool_call_pass_unchanged():
    assert _content(LIST) == LIST
    assert _content(README) == README
    fenced = "```\n✅ ok\n[foundry-router] inside a fence stays\n```"
    assert _content(fenced) == fenced


def test_foundry_status_lines_are_still_taken_out_of_an_answer():
    header = "⚙️ Qwen · qwen @ strata [Foundry 0.181.372 · req abcd1234]\n"
    text = (header + keepalive.prefill_line(8192, 40000, 0, 7)
            + keepalive.status_line("strata · qwen", 10, "sent — waiting")
            + "[router: stream failed — boom]\n[foundry-router] every fallback model failed\n"
            + "Still working — 30s\nThe answer.")
    assert _content(text) == "The answer."


def test_thinking_keeps_the_wide_rule():
    assert prompts.scrub_router_lines("⚙️ anything\n✅ narration\nThe reasoning.") == "The reasoning."
