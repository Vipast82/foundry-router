"""How many characters a token stands for (v0.181.406), for the router's and the coordinator's
estimates before a call. Low figures on purpose: code, logs and JSON, not prose. Measured on review
packets of 500,000 characters and more (2026-12-26): Claude 5.5/5.6 2.0, GPT 3.26."""

from __future__ import annotations

import re

FAMILY_CHARS = {"claude": 2.0, "gpt": 3.0, "": 2.5}
# a reported size this many times above both other figures is a sum over several calls
JUMP = 1.6


def family(model: str) -> str:
    m = str(model or "").lower().rsplit("/", 1)[-1]
    if re.search(r"claude|fable|opus|sonnet|haiku|mythos", m):
        return "claude"
    if "gpt-oss" in m:
        return ""                        # open weights
    return "gpt" if re.search(r"(?:^|[^a-z])gpt|chatgpt|codex|^o[1-9](?:\b|-)", m) else ""


def family_chars(model: str) -> float:
    return FAMILY_CHARS[family(model)]
