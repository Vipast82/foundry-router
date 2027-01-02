"""Whether a line of the training archive that was cleaned again lost nothing but secrets.

archive_rewrite.py asks this before a file of the archive is written again, often the only copy of its
rows. It shares nothing with the cleaning but the list of the known secrets in their written forms, so
that a mistake of the cleaning does not pass its own check. `doubt` answers why a line is in doubt, never with
a word of the text; "" when what is gone is gone by the rules below.

JSON is compared as JSON, a text in it that is JSON as well, and only so. Names stay, in any order; one may have
become a mark. A number keeps its letters or is one mark. Of any other text the pieces beside the marks fill
the old one from its first letter to its last, and a gap stands only at a mark. What a gap may hold:

  any mark         up to 400 letters in one line, without a double quote, with 8 blanks at most
  a run            up to 8,000 letters without a blank, a line end and a double quote
  a header         behind its name (Cookie:, Authorization:) up to 8,000 letters, to the end of the line
  a known secret   one of its written forms, whatever is in it
  a private key    up to 20,000 letters, when every line in it is one of a key
"""

from __future__ import annotations

import json
import re
from typing import Iterable

MARK = re.compile(r"\[REDACTED:([a-z0-9-]{1,40})\]")
ANY, RUN, KEY = 400, 8000, 20000
BLANKS = 8
A_NAME = "the name of a field"
STEPS = 200_000                 # of work in one text; more is in doubt
TRIES = 1_000_000               # ... and in one line, to find which name became which mark
DEEP = 120                      # JSON in lists and objects
_TOO_DEEP = "nested-too-deep"
_END = re.compile(r"[\r\n]|\\+(?:[rn]|u000[aAdD])")
_HEAD = re.compile(r"(?i)(?:cookie|authorization|x-api-key|x-auth-token|api-key|x-goog-api-key|x-csrf-token)"
                   r"[\"'\\ \t]{0,8}[:=,][\"'\\ \t]{0,8}$")
_NUMBER = re.compile(r"-?\d[\d.eE+-]*")
_QUOTE_END, _QUOTE = re.compile(r"\\{0,40}\"$"), re.compile(r"\\{0,40}\"")
_KEY_MARK = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_KEY_ROW = re.compile(r"\r\n?|\n|\\+[rn]")
_KEY_SAYS = re.compile(r"(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID)[ \t]?:")
_LONG = re.compile(r"(?:[A-Za-z0-9+/]|\\+/){16,}={0,2}")
_SIGNS = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+"?|[^\s,:0-9eE+.\-trufalsn]', re.S)


class _Num(str):
    """A number of JSON, by its letters."""


class _Doubt(Exception):
    pass


class _TooMuch(_Doubt):
    """Ends the whole line, not only one try."""


class _Obj(list):
    """An object of JSON: [(name, value)], equal names kept."""


def _deep(s: str) -> bool:
    """Whether brackets stand deeper in each other than DEEP, as far as the text can be JSON. Asked before it is read: how
    deep the reader itself goes is another number on each system, and what may be written again must not depend on that."""
    n = 0
    for m in _SIGNS.finditer(s):
        c = m.group()
        if c in "[{":
            n += 1
            if n > DEEP:
                return True
        elif c in "]}":
            n -= 1
            if n <= 0:
                return False           # the JSON ends here
        elif c[0] != '"':
            return False               # no JSON: the reader stops here, too
    return False


def _read(s: str):
    if _deep(s):
        raise _Doubt("too deep")

    def no(x):
        raise ValueError(x)
    return json.loads(s, object_pairs_hook=_Obj, parse_float=_Num, parse_int=_Num, parse_constant=no)


def _json(s: str):
    """A text that is JSON as a whole (an object, a list or a text in quotes), else None."""
    if s.lstrip()[:1] not in ("{", "[", '"'):
        return None
    try:
        return _read(s)
    except ValueError:
        return None


class Compare:
    """`forms`: the written forms of the known secrets."""

    def __init__(self, forms: Iterable[str] = ()):
        self.forms = {f for f in forms if f}
        self.marks: list = []          # (the name of the field, the kind) of every mark that is new
        self.left, self.trying = TRIES, 0

    def doubt(self, old: str, new: str) -> str:
        """"" when the line `new` is `old` without secrets, else why not."""
        self.marks = []
        self.left, self.trying = TRIES, 0
        try:
            a, b = _read(old), _read(new)
        except _Doubt as e:
            return str(e)
        except ValueError:
            return "a line is not JSON"
        try:
            self._same(a, b, "", 0)
        except _Doubt as e:
            return str(e)
        except RecursionError:
            return "too deep"
        return ""

    # JSON ----------------------------------------------------------------------------------
    def _same(self, a, b, name: str, deep: int) -> None:
        self._costs(1)
        if deep > DEEP:
            raise _Doubt("too deep")
        if isinstance(a, _Obj):
            if not isinstance(b, _Obj) or len(a) != len(b):
                raise _Doubt("a field is gone")
            self._fields(a, b, deep)
        elif isinstance(a, list):
            if not isinstance(b, list) or isinstance(b, _Obj) or len(a) != len(b):
                raise _Doubt("a list is not as long as it was")
            for x, y in zip(a, b):
                self._same(x, y, name, deep + 1)
        elif isinstance(a, _Num):
            if isinstance(b, _Num) and a == b:
                return
            m = MARK.fullmatch(b) if isinstance(b, str) and not isinstance(b, _Num) else None
            if m is None or m[1] == _TOO_DEEP:
                raise _Doubt("a number is another one")
            self.marks.append((name, m[1]))
        elif isinstance(a, str):
            if not isinstance(b, str) or isinstance(b, _Num):
                raise _Doubt("a text became something else")
            self._strings(a, b, name, deep)
        elif a is not b:
            raise _Doubt("a value is another one")

    def _fields(self, a, b, deep: int) -> None:
        if [k for k, _ in a] == [k for k, _ in b] and not any(MARK.search(k) for k, _ in b):
            pairs = zip(a, b)
        else:
            pairs, rest, left = [], [], list(b)
            for x in a:
                n = next((i for i, y in enumerate(left) if y[0] == x[0]), None)
                if n is None:
                    rest.append(x)
                else:
                    pairs.append((x, left.pop(n)))
            if len(rest) > 40:
                raise _Doubt("too many names became marks")
            for x in rest:             # its name became a mark, perhaps with a number behind it
                n = next((i for i, y in enumerate(left) if MARK.search(y[0]) and self._fits(x, y, deep)), None)
                if n is None:
                    raise _Doubt("a field is gone")
                pairs.append((x, left.pop(n)))
        for (k, v), (k2, w) in pairs:
            if k == "$b64" and (k2, w) != (k, v):
                raise _Doubt("packed bytes are other ones")
            if k != k2:
                self._name(k, k2)
            self._same(v, w, k2, deep + 1)

    def _name(self, k: str, k2: str) -> None:
        self._text(k, k2 if MARK.search(k2[-60:]) is None else re.sub(r"(?<=\]) ?[(#]?\d{1,4}\)?$", "", k2), A_NAME)

    def _costs(self, n: int) -> None:
        """A try inside a try is made again for each one around it: together they may take so much and no more."""
        if self.trying:
            self.left -= n
            if self.left < 0:
                raise _TooMuch("too much work")

    def _fits(self, x, y, deep: int) -> bool:
        was = len(self.marks)
        self.trying += 1
        try:
            self._name(x[0], y[0])
            self._same(x[1], y[1], y[0], deep + 1)
            return True
        except _TooMuch:
            raise
        except _Doubt:
            return False
        finally:
            self.trying -= 1
            del self.marks[was:]

    def _strings(self, a: str, b: str, name: str, deep: int) -> None:
        if a == b:
            return
        self._costs((len(a) + len(b)) // 64)
        x, y = _json(a), _json(b)
        if x is None and y is None or b in self._whole(a):
            self._text(a, b, name)
        elif x is None or y is None:
            raise _Doubt("JSON is none any more, or became some")
        else:
            self._same(x, y, name, deep + 1)

    def _whole(self, a: str) -> tuple:
        """What a text that is JSON may be as a whole: one mark, when it is a known secret itself."""
        return ("[REDACTED:known-secret]", "[REDACTED:secret]") if a in self.forms else ()

    # any other text ------------------------------------------------------------------------
    def _text(self, old: str, new: str, name: str) -> None:
        if old == new:
            return
        work = [STEPS]
        try:
            self._gaps(old, new, name, work)
        finally:                           # a try that fails took its time as well
            self._costs(STEPS - work[0])

    def _gaps(self, old: str, new: str, name: str, work: list) -> None:
        marks = list(MARK.finditer(new))
        if not marks:
            raise _Doubt("a text is another one")
        pieces, kinds, at = [], [], 0
        for m in marks:
            pieces.append(new[at:m.start()])
            kinds.append(m[1])
            at = m.end()
        pieces.append(new[at:])
        there = {m.start(): m.end() for m in MARK.finditer(old)}
        if not old.startswith(pieces[0]):
            # the first piece may end with the quote that a number got
            if not self._quoted(pieces, 0) or not old.startswith(_QUOTE_END.sub("", pieces[0])):
                raise _Doubt("the beginning of a text is another one")
        # where the mark `n` can begin in the old text: {place: (the mark is new, the place before)}
        ways, now = [], {}
        if old.startswith(pieces[0]):
            now[len(pieces[0])] = False
        if self._quoted(pieces, 0):
            p = _QUOTE_END.sub("", pieces[0])
            if old.startswith(p):
                now.setdefault(len(p), False)
                if len(p) != len(pieces[0]):
                    now[len(p)] = True                     # only a number can stand here
        for n, kind in enumerate(kinds):
            nxt: dict = {}
            back: dict = {}
            last = n == len(kinds) - 1
            for i, number in now.items():
                for j, fresh, cut in self._ends(old, i, number, kind, pieces, n, there, last, work):
                    piece = _QUOTE.sub("", pieces[n + 1], count=1) if cut else pieces[n + 1]
                    for end, num in self._after(piece, j, pieces, n + 1, last):
                        if end not in nxt or nxt[end] and not num:
                            nxt[end] = num
                            back[end] = (i, fresh)
            if not nxt:
                raise _Doubt("more than a secret is gone")
            ways.append(back)
            now = nxt
        if len(old) not in now:
            raise _Doubt("the end of a text is another one")
        at = len(old)
        for n in range(len(kinds) - 1, -1, -1):
            at, fresh = ways[n][at]
            if fresh:
                if kinds[n] == _TOO_DEEP:
                    raise _Doubt("too deep")
                self.marks.append((name, kinds[n]))

    @staticmethod
    def _quoted(pieces: list, n: int) -> bool:
        """Whether the mark behind piece `n` stands in quotes."""
        return bool(_QUOTE_END.search(pieces[n][-60:])) and bool(_QUOTE.match(pieces[n + 1]))

    def _after(self, piece: str, j: int, pieces: list, n: int, last: bool):
        """Where the old text is when `piece` was read from `j`: [(place, only a number can follow)]"""
        yield j + len(piece), False
        if not last and self._quoted(pieces, n):
            m = _QUOTE_END.search(piece[-60:])
            if m:
                yield j + len(piece) - len(m.group()), True

    def _ends(self, old: str, i: int, number: bool, kind: str, pieces: list, n: int, there: dict, last: bool, work: list):
        """Where the gap that begins at `i` can end: [(place, the mark is new, the quote behind it is, too)]"""
        nxt = pieces[n + 1]
        if number:
            m = _NUMBER.match(old, i)
            rest = _QUOTE.sub("", nxt, count=1)
            if m and old.startswith(rest, m.end()) and (not last or m.end() + len(rest) == len(old)):
                yield m.end(), True, True
            return
        if i in there:                                     # it was there, perhaps of another kind
            if old.startswith(nxt, there[i]):
                yield there[i], False, False
            return
        stop = min([len(old), i + KEY, *(x for x in there if x > i)])
        if last:
            ends = [len(old) - len(nxt)] if old.endswith(nxt) else []
        elif nxt:
            ends, j = [], old.find(nxt, i + 1, stop + len(nxt))
            while j != -1:
                ends.append(j)
                work[0] -= 1 + len(nxt) // 64
                if work[0] < 0:
                    raise _Doubt("too much work")
                j = old.find(nxt, j + 1, stop + len(nxt))
        else:
            ends = range(i + 1, min(stop, i + ANY) + 1)
        for j in ends:
            work[0] -= 1 + (j - i) // 64
            if work[0] < 0:
                raise _Doubt("too much work")
            if i < j <= stop and self._may_go(old, i, j, kind):
                yield j, True, False

    def _may_go(self, old: str, i: int, j: int, kind: str) -> bool:
        gap = old[i:j]
        if gap in self.forms:
            return True
        if kind == "private-key" and self._key(gap):
            return True
        if len(gap) > RUN or '"' in gap or _END.search(gap):
            return False
        blanks = sum(c.isspace() for c in gap)
        if len(gap) <= ANY and blanks <= BLANKS or not blanks:
            return True
        line = max(old.rfind("\n", 0, i), i - 200) + 1
        return bool(_HEAD.search(old[max(0, line):i])) and bool(
            j == len(old) or _END.match(old, j) or old[j] in "\"'")

    @staticmethod
    def _key(gap: str) -> bool:
        """Every line of it is one of a private key. Of short ones two may be there: the last row, and a sum."""
        short = rows = 0
        for line in _KEY_ROW.split(_KEY_MARK.sub("\n", gap)):
            said = line.strip(" \t\"'`,;+\\#*|>-/()[]{}")
            said = re.sub(r"^\d{1,7}(?:[ \t]*[:|.)>\-\u2192\u2502][ \t]*|[ \t]+|\\+t)[+#*\"' \t-]{0,40}", "", said)
            if not said or _KEY_SAYS.match(said):
                continue
            long = sum(len(m.group()) for m in _LONG.finditer(said))
            rest = said
            for m in _LONG.findall(said):
                rest = rest.replace(m, " ", 1)
            if long and sum(not c.isspace() for c in rest) <= max(24, long // 2) and len(rest.split()) <= 2 + long // 32:
                rows += 1
            elif len(said.split()) == 1 and len(said) < 90:
                short += 1
            else:
                return False
        return short <= (2 if rows else 1)
