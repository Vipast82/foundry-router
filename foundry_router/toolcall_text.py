"""Tool calls a local model wrote as TEXT (v0.181.129).

A model served by llama.cpp asks for a tool by writing a block in its chat template's
format; the server turns that block into a structured `tool_calls` entry. When the
block is not exactly what the server's parser expects, the server leaves it in the
answer text, the router sees "no tool calls", and the text goes to the user as the
final answer: on 2026-11-11 every Foundry-Chat turn in AnythingLLM ended as

    <tool_call> <function=find_tools> <parameter=query> web search </tool_call>

and nothing ran (qwen3.8-flash-next on Strata; the model drops the closing
</parameter> and </function> tags).

`extract()` reads those blocks, in the two formats local models use:

    <tool_call>                                  <tool_call>
    <function=NAME>                              {"name": "NAME", "arguments": {...}}
    <parameter=KEY>                              </tool_call>
    value
    </parameter>          (closing tags optional)
    </function>
    </tool_call>

The model also misspells the opening tags now and then (v0.181.261): on 2026-11-26 the
Media_Gen chat test got `<function(foundry_call_tool>` and the call went to the user as
text. `<function(NAME>`, `<function(NAME)>`, `<function: NAME>` and `<function NAME>`
(and the same for `<parameter`) are read as `<function=NAME>`; the space form only
inside a <tool_call> block, since on its own it is too close to ordinary prose. Outside a
block (Media_Gen 5.29 router prompt, item 7) a bare `<function NAME>` is read only when NAME
is exactly one of the offered tools and a `<parameter` tag follows it.

It is strict about what counts: tools must have been offered in the request, every
block must parse, and every name must be one of the offered tools. Otherwise the
text is returned untouched (a model explaining the syntax to a user is not calling).

`Gate` is the streaming half: it lets text through until a block starts, then holds
it so a call is never shown to the user as text.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

MARKERS = ("<tool_call>", "<function=", "<function(", "<function ")
_BLOCK = re.compile(r"<tool_call>(.*?)(?:</tool_call>|(?=<tool_call>)|\Z)", re.S)
_BARE = re.compile(r"<function=[^>\s]+\s*>.*?(?:</function>|(?=<function=)|\Z)", re.S)
_FUNC = re.compile(r"<function=([^>\s]+)\s*>", re.S)
_PARAM = re.compile(r"<parameter=([^>\s]+)\s*>(.*?)(?=</parameter>|<parameter=|</function>|\Z)", re.S)
_JUNK = re.compile(r"</?(?:parameter|function|tool_call)[^>]*>")
# misspelt opening tags (v0.181.261): "(" or ":" instead of "=", or a space
_TAG_PAREN = re.compile(r"<(function|parameter)\s*(?:\(|:)\s*([A-Za-z0-9_.\-]+)\s*\)?\s*>")
_TAG_SPACE = re.compile(r"<(function|parameter)\s+([A-Za-z0-9_.\-]+)\s*>")
# a bare space-form function tag outside a <tool_call> block, with a parameter tag after it
_BARE_SPACE = re.compile(r"<function\s+([A-Za-z0-9_.\-]+)\s*>(?=\s*<parameter[\s=(:])")
_PARAM_SPACE = re.compile(r"<parameter\s+([A-Za-z0-9_.\-]+)\s*>")


def _bare_space(text: str, names) -> str:
    """`<function NAME>` outside <tool_call> as `<function=NAME>`, only for an exact
    offered name with a parameter tag after it; that text's `<parameter KEY>` tags too."""
    if not names or "<function " not in text or "<tool_call>" in text:
        return text
    hit = []

    def fix(m: re.Match) -> str:
        if m.group(1) in names:
            hit.append(m.group(1))
            return f"<function={m.group(1)}>"
        return m.group(0)
    text = _BARE_SPACE.sub(fix, text)
    return _PARAM_SPACE.sub(r"<parameter=\1>", text) if hit else text


def _norm(text: str, names=None) -> str:
    """The text with misspelt opening tags written the standard way, `<function=NAME>`
    and `<parameter=KEY>`. "(" and ":" forms everywhere; the space form inside
    <tool_call> blocks, and outside them only for an offered tool's exact name
    (`names`) followed by a parameter tag."""
    if not text or ("<function" not in text and "<parameter" not in text):
        return text
    text = _TAG_PAREN.sub(r"<\1=\2>", text)
    text = _bare_space(text, names)
    if "<tool_call>" in text:
        def _inner(m: re.Match) -> str:
            a, b = m.start(1) - m.start(0), m.end(1) - m.start(0)
            whole = m.group(0)
            return whole[:a] + _TAG_SPACE.sub(r"<\1=\2>", m.group(1)) + whole[b:]
        text = _BLOCK.sub(_inner, text)
    return text


def has_marker(text: str) -> bool:
    return bool(text) and any(m in text for m in MARKERS)


def _schemas(tools: Optional[list]) -> dict:
    """{tool name: {parameter name: JSON-schema type}} for the tools offered."""
    out: dict = {}
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name")
        if not name:
            continue
        params = fn.get("parameters") or fn.get("input_schema") or {}
        props = params.get("properties") if isinstance(params, dict) else None
        out[str(name)] = {k: (v.get("type") if isinstance(v, dict) else None)
                          for k, v in (props or {}).items()}
    return out


def _resolve(name: str, schemas: dict) -> Optional[str]:
    """The offered tool a written name means. Exact first; otherwise the ONE offered
    tool whose name ends with it after a prefix ("find_tools" for "foundry_find_tools",
    "web_search" for "searxng__web_search") or differs only in letter case."""
    if name in schemas:
        return name
    low = name.lower()
    near = [n for n in schemas
            if n.lower() == low or n.lower().endswith("_" + low) or n.lower().endswith("." + low)]
    return near[0] if len(near) == 1 else None


def _value(raw: str, kind: Any) -> Any:
    """A parameter's text as the type its schema asks for. A string stays a string;
    anything else is read as JSON when it is JSON."""
    s = raw.strip()
    if kind == "string":
        return s
    if isinstance(kind, list) and "string" in kind and not s[:1] in "{[":
        return s
    if kind is None and s[:1] not in "{[":
        return s
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return s


def _one(body: str, schemas: dict) -> Optional[dict]:
    body = body.strip()
    if body.startswith("{"):                              # {"name": ..., "arguments": {...}}
        try:
            obj = json.loads(body)
        except (ValueError, TypeError):
            return None
        if not isinstance(obj, dict):
            return None
        name, args = obj.get("name"), obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except (ValueError, TypeError):
                return None
        if not isinstance(name, str) or not name.strip() or not isinstance(args, dict):
            return None
        return _named(name.strip(), args, schemas)
    m = _FUNC.match(body)
    if not m:
        return None
    rest = body[m.end():]
    types = schemas.get(_resolve(m.group(1), schemas) or "", {})
    args = {k: _value(v, types.get(k)) for k, v in _PARAM.findall(rest)}
    # text between the tags that is not a parameter means this was not a call
    if _JUNK.sub("", _PARAM.sub("", rest)).strip():
        return None
    return _named(m.group(1), args, schemas)


VIA_FINDER = "foundry_call_tool"         # tool_finder.CALL_TOOL


def _named(written: str, args: dict, schemas: dict) -> Optional[dict]:
    """The call under the name of an offered tool. With find-on-demand the model is
    offered only the two finder tools, looks a tool up, and then calls what it found
    by its own name ("searxng_web_search"): that call goes through foundry_call_tool,
    which checks the grant and answers an unknown name with the closest tools."""
    name = _resolve(written, schemas)
    if name is not None:
        return {"name": name, "arguments": args}
    if VIA_FINDER in schemas:
        return {"name": VIA_FINDER, "arguments": {"name": written, "arguments": args}}
    return None


def why_unread(content: str, tools: Optional[list]) -> str:
    """Why `extract` read no calls out of text that looks like calls.

    For the log, when a model's whole answer is tool-call markup the router could
    not use. Three answers of campaign 2 ended that way and nothing recorded
    which of these it was, so the fault could not be diagnosed afterwards
    (v0.181.194)."""
    if not content:
        return "empty"
    if not tools:
        return ("no tools were offered on this turn, so nothing could be "
                "resolved - the model called a tool it was not given")
    if not has_marker(content):
        return "no <tool_call> or <function= marker"
    schemas = _schemas(tools)
    content = _norm(content, set(schemas))
    if not schemas:
        return f"{len(tools)} tool(s) offered but none had a usable name"
    wrapped = "<tool_call>" in content
    bodies = _BLOCK.findall(content) if wrapped else _BARE.findall(content)
    if not bodies:
        return "a marker, but no block the reader could delimit"
    bad = []
    for i, b in enumerate(bodies):
        if _one(b, schemas) is None:
            head = b.strip()[:80].replace("\n", " ")
            if head.startswith("{"):
                try:
                    json.loads(b.strip())
                    reason = "no name, or arguments that are not an object"
                except (ValueError, TypeError) as e:
                    reason = f"the JSON does not parse ({e})"
            elif _FUNC.match(head):
                reason = "text between the tags that is not a parameter"
            else:
                reason = "the block starts with neither { nor <function="
            bad.append(f"block {i + 1}: {reason} | {head!r}")
    if not bad:
        return "every block read, so something after this rejected them"
    return f"{len(bad)} of {len(bodies)} block(s) rejected - " + "; ".join(bad[:3])


UNRUN_NOTE = "(My reply here was a request to use a tool. It did not run, so it gave no result.)"


def only_calls(text: str) -> bool:
    """True when a message is nothing but tool-call text (no tools needed to tell):
    a past reply the user saw as raw markup, kept in the chat history by the client."""
    if "<tool_call>" not in (text or ""):
        return False
    text = _norm(text)
    bodies = _BLOCK.findall(text)
    return (bool(bodies) and not _BLOCK.sub("", text).strip()
            and all(b.strip().startswith(("<function=", "{")) for b in bodies))


def _whole(body: str, block: str) -> bool:
    """The last block of a reply that was cut off: is this call complete? Its closing tag was
    written, or its JSON object is closed."""
    if block.rstrip().endswith(("</tool_call>", "</function>")) or "</function>" in body:
        return True
    try:
        return isinstance(json.loads(body.strip()), dict)
    except (ValueError, TypeError):
        return False


def extract(content: str, tools: Optional[list], cut: bool = False) -> tuple[list, str]:
    """(calls, remaining text). `calls` is [{"name", "arguments": dict}], in the order
    written; ([], content) when the text holds no well-formed call to an offered tool.
    `cut`: the reply ended at its token limit or its stream broke off. Then a call without its
    closing tag is not one: half a file would be written, or half a command run (v0.181.372)."""
    if not tools or not has_marker(content or ""):
        return [], content
    schemas = _schemas(tools)
    if not schemas:
        return [], content
    text = _norm(content, set(schemas))
    wrapped = "<tool_call>" in text
    bodies = _BLOCK.findall(text) if wrapped else _BARE.findall(text)
    if cut and bodies:
        last = list((_BLOCK if wrapped else _BARE).finditer(text))[-1].group(0)
        if not _whole(bodies[-1], last):
            bodies = bodies[:-1]
    calls = [_one(b, schemas) for b in bodies]
    if not calls or any(c is None for c in calls):
        return [], content
    rest = (_BLOCK if wrapped else _BARE).sub("", text).strip()
    return calls, rest


def cut_name(content: str, tools: Optional[list]) -> str:
    """The tool whose call a cut-off reply ended in ("" when it ended in none)."""
    if not tools or not has_marker(content or ""):
        return ""
    text = _norm(content, set(_schemas(tools)))
    wrapped = "<tool_call>" in text
    found = list((_BLOCK if wrapped else _BARE).finditer(text))
    if not found:
        return ""
    body = found[-1].group(1) if wrapped else found[-1].group(0)
    if _whole(body, found[-1].group(0)):
        return ""
    m = _FUNC.search(body) or re.search(r'"name"\s*:\s*"([^"]+)"', body)
    return m.group(1) if m else "a tool"


class Gate:
    """Streaming: text passes through until a call block starts; from there it is held.
    `finish(tools)` gives (calls, text still owed to the client)."""

    def __init__(self, active: bool = True):
        self.active = bool(active)
        self._held = ""                    # everything from the first marker on
        self._tail = ""                    # the end of the passed text that may start a marker
        self.cut_name = ""                 # the call a cut reply ended in (finish(cut=True))

    @property
    def holding(self) -> bool:
        return bool(self._held)

    @property
    def held_chars(self) -> int:
        return len(self._held)

    def feed(self, text: str) -> str:
        if not self.active or not text:
            return text
        if self._held:
            self._held += text
            return ""
        text = self._tail + text
        self._tail = ""
        cut = min((i for i in (text.find(m) for m in MARKERS) if i >= 0), default=-1)
        if cut >= 0:
            self._held = text[cut:]
            return text[:cut]
        # keep back an ending that could be the start of a marker ("<tool_c")
        keep = 0
        for m in MARKERS:
            for n in range(min(len(m) - 1, len(text)), 0, -1):
                if text.endswith(m[:n]):
                    keep = max(keep, n)
                    break
        if keep:
            self._tail = text[-keep:]
            return text[:-keep]
        return text

    def finish(self, tools: Optional[list], cut: bool = False) -> tuple[list, str]:
        held, self._held, self._tail = self._held or self._tail, "", ""
        if not held:
            return [], ""
        calls, rest = extract(held, tools, cut)
        self.cut_name = cut_name(held, tools) if cut else ""
        return calls, (rest if calls else held)
