"""A small JSONC (JSON with comments and trailing commas) reader that records
where each value sits in the text, so one value can be replaced while every
comment and the rest of the formatting stay as they were."""

from __future__ import annotations

import json
from typing import Any, Optional


class JsoncError(ValueError):
    pass


class _P:
    def __init__(self, text: str):
        self.s = text
        self.i = 0
        self.spans: dict[tuple, tuple[int, int]] = {}
        self.keys: dict[tuple, int] = {}          # path -> where its key's opening quote is
        self.prev: dict[tuple, Optional[int]] = {}  # path -> where the member before it ends

    def ws(self) -> None:
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if c in " \t\r\n﻿":
                self.i += 1
            elif s.startswith("//", self.i):
                j = s.find("\n", self.i)
                self.i = n if j < 0 else j + 1
            elif s.startswith("/*", self.i):
                j = s.find("*/", self.i + 2)
                if j < 0:
                    raise JsoncError(f"unterminated comment at {self.i}")
                self.i = j + 2
            else:
                break

    def err(self, what: str):
        line = self.s.count("\n", 0, self.i) + 1
        raise JsoncError(f"{what} at line {line} (offset {self.i})")

    def value(self, path: tuple) -> Any:
        self.ws()
        if self.i >= len(self.s):
            self.err("unexpected end")
        start = self.i
        c = self.s[self.i]
        if c == "{":
            v = self.obj(path)
        elif c == "[":
            v = self.arr(path)
        elif c == '"':
            v = self.string()
        else:
            v = self.scalar()
        self.spans[path] = (start, self.i)
        return v

    def string(self) -> str:
        s = self.s
        j = self.i + 1
        while j < len(s):
            if s[j] == "\\":
                j += 2
                continue
            if s[j] == '"':
                break
            j += 1
        else:
            self.err("unterminated string")
        raw = s[self.i:j + 1]
        self.i = j + 1
        try:
            return json.loads(raw)
        except ValueError:
            self.err("bad string")

    def scalar(self) -> Any:
        s = self.s
        j = self.i
        while j < len(s) and s[j] not in ",}] \t\r\n/":
            j += 1
        tok = s[self.i:j]
        try:
            v = json.loads(tok)
        except ValueError:
            self.err(f"bad value {tok[:20]!r}")
        self.i = j
        return v

    def obj(self, path: tuple) -> dict:
        self.i += 1
        out: dict = {}
        last = None                               # the end of the member read before this one
        while True:
            self.ws()
            if self.i < len(self.s) and self.s[self.i] == "}":
                self.i += 1
                return out
            if self.i >= len(self.s) or self.s[self.i] != '"':
                self.err("expected a key")
            at = self.i
            k = self.string()
            self.ws()
            if self.i >= len(self.s) or self.s[self.i] != ":":
                self.err("expected ':'")
            self.i += 1
            self.keys[path + (k,)] = at
            self.prev[path + (k,)] = last
            out[k] = self.value(path + (k,))
            last = self.i
            self.ws()
            if self.i < len(self.s) and self.s[self.i] == ",":
                self.i += 1
            elif self.i < len(self.s) and self.s[self.i] == "}":
                continue
            else:
                self.err("expected ',' or '}'")

    def arr(self, path: tuple) -> list:
        self.i += 1
        out: list = []
        while True:
            self.ws()
            if self.i < len(self.s) and self.s[self.i] == "]":
                self.i += 1
                return out
            out.append(self.value(path + (len(out),)))
            self.ws()
            if self.i < len(self.s) and self.s[self.i] == ",":
                self.i += 1
            elif self.i < len(self.s) and self.s[self.i] == "]":
                continue
            else:
                self.err("expected ',' or ']'")


def parse(text: str) -> Any:
    return parse_with_spans(text)[0]


def parse_with_spans(text: str) -> tuple[Any, dict]:
    p = _P(text)
    v = p.value(())
    p.ws()
    if p.i != len(text):
        p.err("trailing content")
    return v, p.spans


def _indent_at(text: str, pos: int) -> str:
    line_start = text.rfind("\n", 0, pos) + 1
    j = line_start
    while j < len(text) and text[j] in " \t":
        j += 1
    return text[line_start:j]


def _dump(value: Any, indent: str) -> str:
    body = json.dumps(value, indent=2, ensure_ascii=False)
    return body.replace("\n", "\n" + indent)


def replace_value(text: str, path: tuple, value: Any, keep_trailing_comma: bool = False) -> str:
    """Replace the value at `path` (a tuple of keys). When the last key is
    missing from its object, it is added as the object's last member.
    keep_trailing_comma (v0.181.383): where the object's last member ended with a comma, the
    added one does too, so taking it out again (remove_key) gives the text back as it was."""
    data, spans = parse_with_spans(text)
    if path in spans:
        a, b = spans[path]
        return text[:a] + _dump(value, _indent_at(text, a)) + text[b:]
    parent = path[:-1]
    if parent not in spans:
        raise JsoncError(f"no object at {'.'.join(map(str, parent)) or '<root>'}")
    a, b = spans[parent]
    if text[a] != "{":
        raise JsoncError(f"{'.'.join(map(str, parent))} is not an object")
    close = b - 1                                   # the closing brace
    ind = _indent_at(text, a)
    member_ind = ind + "  "
    keys = list(_get(data, parent))
    trailing = False
    if keys and keep_trailing_comma:
        q = _P(text)
        q.i = spans[parent + (keys[-1],)][1]
        q.ws()
        trailing = text[q.i] == ","
    member = (f'{member_ind}{json.dumps(path[-1])}: {_dump(value, member_ind)}'
              f'{"," if trailing else ""}\n{ind}')
    # the closing brace goes on its own line; the new member sits just above it
    k = close
    while k > a + 1 and text[k - 1] in " \t":
        k -= 1
    lead = "" if text[k - 1] == "\n" else "\n"
    out = text[:k] + lead + member + text[close:]
    if keys:
        # a comma right after the last member's value (before any comment)
        _, end = spans[parent + (keys[-1],)]
        p = _P(text)
        p.i = end
        p.ws()                                      # skips comments too
        if text[p.i] != ",":
            out = out[:end] + "," + out[end:]
    return out


def _get(data: Any, path: tuple) -> Any:
    for k in path:
        data = data[k]
    return data


def get(data: Any, path: tuple, default: Optional[Any] = None) -> Any:
    try:
        return _get(data, path)
    except (KeyError, IndexError, TypeError):
        return default


def remove_key(text: str, path: tuple) -> str:
    """Take the member at `path` out of its object (v0.181.383): its key, its value, one comma,
    and its own line when nothing else stands on it (a `//` comment after it on that line goes
    with it). Everything else, comments included, stays as it was. A path that is not there
    gives the text back unchanged. Of a key that stands twice in its object the last one goes
    (the one that counts); call again for the other."""
    p = _P(text)
    data = p.value(())
    p.ws()
    if p.i != len(text):
        p.err("trailing content")
    parent = path[:-1]
    if not path or path not in p.keys or not isinstance(get(data, parent), dict) \
            or path[-1] not in get(data, parent):
        return text
    start, end = p.keys[path], p.spans[path][1]
    q = _P(text)
    q.i = end
    q.ws()                                            # a comment before its comma goes with it
    if q.i < len(text) and text[q.i] == ",":
        end = q.i + 1                                 # its own comma
    else:
        # the last member: the comma that ended the one before it goes instead
        if p.prev.get(path) is not None:
            q = _P(text)
            q.i = p.prev[path]
            q.ws()
            if q.i < start and text[q.i] == ",":
                text = text[:q.i] + text[q.i + 1:]
                start, end = start - 1, end - 1
    line = text.rfind("\n", 0, start) + 1
    if not text[line:start].strip(" \t"):
        # alone on its line(s): the line goes, with a // comment that follows it there
        j = end
        while j < len(text) and text[j] in " \t":
            j += 1
        if text.startswith("//", j):
            k = text.find("\n", j)
            j = len(text) if k < 0 else k
        if j >= len(text) or text[j] in "\r\n":
            if text.startswith("\r\n", j):
                j += 2
            elif j < len(text):
                j += 1
            return text[:line] + text[j:]
    else:
        while end < len(text) and text[end] in " \t":
            end += 1
    return text[:start] + text[end:]
