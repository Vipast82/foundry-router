"""Words while they are written (v0.181.402): how much each running call has written, and
what every model wrote in each of the last ten minutes' seconds.

The pool's streaming loop hands every chunk it passes on to a `Count`. A count is kept, never
the text, and nothing is written to disk. The unit is a token as every estimate here counts it,
four bytes of text: a cloud model says its real number only when it has finished.

Two things a stream does that a naive count gets wrong:

- **It arrives in a burst.** A server in between can hold an answer back and hand it over at
  once. Text that comes after a pause faster than a model writes was written during that
  pause, so it is spread over it. The graph then shows a speed that is too low rather than one no model has.
- **It hides part of the answer.** Hidden thinking is in the token number at the end but never
  passes here. A speed worked out from the time between first and last piece is then wrong:
  `not_a_speed` says so, and the call's estimate is not used as a speed (telemetry.py).

No lock: a benchmark calls the pool from a loop of its own in another thread, and at worst one
piece of a count is lost there. What reads the numbers copies the lists first."""

from __future__ import annotations

import time
from typing import Any, Optional

WINDOW = 600                # seconds kept per model
MAX_KEYS = 64               # models with traffic in the window
FLOW = 300.0                # tokens at once after a pause that still count as written then
PAUSE = 0.5                 # seconds without a piece that count as a pause
MAX_ESTIMATED = 1_000.0      # tokens a second: a speed worked out from a stream is not above it
MIN_SPAN = 0.5              # a stream shorter than this is too short to work a speed out from
HEAD = 0.5                  # the first pieces: this many seconds
HEAD_SHARE = 0.2            # a start that held less of the text than this changes little
SEEN_SHARE = 0.5            # less of the tokens than this passed by = a part was hidden
CALL_TOKENS = 40            # what a tool call costs beside its arguments, about
BURST = "burst"             # perf_samples.timing_src: an estimate that is not a speed
RATE_SECONDS = 5            # "now" is the mean of this many whole seconds


def weight(text: Any) -> float:
    """Tokens in a piece of text, by the same rule everywhere: four bytes each."""
    if not text:
        return 0.0
    if not isinstance(text, str):
        text = str(text)
    if text.isascii():
        return len(text) / 4
    return len(text.encode("utf-8", "replace")) / 4


class Meter:
    """Tokens per second and (model, backend), for the last WINDOW seconds."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._rows: dict = {}           # (model, backend) -> [ring, newest second]

    def _row(self, key: tuple, sec: int) -> list:
        row = self._rows.get(key)
        if row is None:
            if len(self._rows) >= MAX_KEYS:
                self._rows.pop(min(list(self._rows.items()), key=lambda x: x[1][1])[0], None)
            row = self._rows[key] = [[0.0] * WINDOW, sec]
        elif sec > row[1]:
            ring, last = row
            for s in range(max(last + 1, sec - WINDOW + 1), sec + 1):
                ring[s % WINDOW] = 0.0
            row[1] = sec
        return row

    def add(self, key: tuple, tokens: float, start: Optional[float] = None,
            end: Optional[float] = None) -> None:
        """`tokens` written between `start` and `end` (none: in this second)."""
        now = self.clock() if end is None else end
        sec = int(now)
        row = self._row(key, sec)
        first = sec if start is None else max(int(start), row[1] - WINDOW + 1)
        if first >= sec:
            if sec > row[1] - WINDOW:
                row[0][sec % WINDOW] += tokens
            return
        part = tokens / (sec - first + 1)
        for s in range(first, sec + 1):
            row[0][s % WINDOW] += part

    def rate(self, key: tuple, seconds: int = RATE_SECONDS, now: Optional[float] = None) -> float:
        """Tokens a second over the last whole seconds (the running one is not whole yet)."""
        row = self._rows.get(key)
        if row is None:
            return 0.0
        sec = int(self.clock() if now is None else now)
        return sum(row[0][s % WINDOW] for s in range(sec - seconds, sec)
                   if row[1] - WINDOW < s <= row[1]) / seconds

    def series(self, key: tuple, points: int = 60, now: Optional[float] = None) -> list:
        """The window as `points` means, oldest first."""
        row = self._rows.get(key)
        sec = int(self.clock() if now is None else now)
        step = WINDOW // points
        if row is None:
            return [0.0] * points
        out = []
        for i in range(points):
            a = sec - WINDOW + i * step
            out.append(round(sum(row[0][s % WINDOW] for s in range(a, a + step)
                                 if row[1] - WINDOW < s <= row[1]) / step, 1))
        return out

    def total(self, key: tuple) -> float:
        row = self._rows.get(key)
        return sum(row[0]) if row else 0.0

    def keys(self, now: Optional[float] = None) -> list:
        """The models that wrote something in the window; the others are dropped."""
        sec = int(self.clock() if now is None else now)
        for k in [k for k, r in list(self._rows.items()) if r[1] <= sec - WINDOW]:
            self._rows.pop(k, None)
        return list(self._rows)


class Count:
    """One streamed call, from the moment it was sent."""

    __slots__ = ("meter", "key", "t0", "last", "first", "tokens", "_held", "_empty",
                 "_seen", "_maybe", "_quiet", "_group", "_grouped", "_head", "_calls")

    def __init__(self, meter: Meter, key: tuple, now: Optional[float] = None):
        self.meter, self.key = meter, key
        self.t0 = self.last = meter.clock() if now is None else now
        self.first: Optional[float] = None
        self.tokens = 0.0
        self._seen = 0.0                    # of its thinking, as far as it passed by here
        self._held = 0.0                    # of a tool call that is being written
        self._empty = 0.0                   # pieces a server sent without their text, so far
        self._maybe = False                 # held text that may turn out to be no call
        self._quiet = self._group = self.t0   # the last pause: from, to
        self._grouped = 0.0                 # tokens since it that were taken as written then
        self._head = 0.0                    # tokens in the first HEAD seconds
        self._calls = 0

    def chunk(self, chunk: dict, now: Optional[float] = None) -> None:
        """Count one piece of the stream. It never breaks the answer it counts."""
        try:
            w = self._weigh(chunk)
            if w > 0:
                self.add(w, self.meter.clock() if now is None else now)
        except Exception:                                         # noqa: BLE001
            pass

    def _weigh(self, chunk: dict) -> float:
        w = 0.0
        p = chunk.get("progress")
        if p:
            # a tool call is delivered whole at the end; its size so far is reported
            if p.get("tool_chars"):
                size = p["tool_chars"] / 4
                self._maybe = not p.get("tool")
                if size > self._held:
                    w, self._held = size - self._held, size
            elif p.get("tokens"):           # counted over the whole stream, not per call
                w = max(0.0, float(p["tokens"]) - self._empty)
                self._empty += w
                self._held += w
        else:
            c, t = chunk.get("content"), chunk.get("thinking")
            if c:
                w = weight(c)
                if self._maybe and self._held:      # it was no call: that text comes now
                    was = min(w, self._held)
                    w, self._held, self._maybe = w - was, self._held - was, False
            if t:
                seen = weight(t)
                self._seen += seen
                w += seen
            calls = [x for x in chunk.get("tool_calls") or [] if isinstance(x, dict)]
            if calls:
                self._calls += len(calls)
                size = sum(weight(x.get("arguments")) for x in calls)
                w += max(0.0, size - self._held)
                self._held, self._maybe = 0.0, False
        return w

    def add(self, w: float, now: float) -> None:
        if self.first is None:
            self.first = now
        if now - self.last >= PAUSE or self.last == self.t0:
            self._quiet, self._group, self._grouped = self.last, now, 0.0
        self.last = now
        self.tokens += w
        if now - self.first < HEAD:
            self._head += w
        room = max(0.0, FLOW + MAX_ESTIMATED * (now - self._group) - self._grouped)
        if w > room:                        # more than a model writes: it is from the pause
            self.meter.add(self.key, w - room, self._quiet, now)
            w = room
        if w:
            self._grouped += w
            self.meter.add(self.key, w, None, now)

    def _began_before(self, end: float) -> bool:
        """The first pieces hold what was written before they came: far more arrived at the start
        than at the pace of the rest. (Text that waited later on was written after the first
        piece, so the whole still gives the speed.)"""
        rest = max(0.0, self.tokens - self._head) + CALL_TOKENS * self._calls
        after = end - self.first - HEAD
        usual = rest / after * HEAD if after > 0 else 0.0
        return self._head >= HEAD_SHARE * self.tokens and self._head > 3 * usual

    def speed(self, now: Optional[float] = None) -> Optional[float]:
        """Tokens a second since its first piece; None while that says nothing."""
        now = self.meter.clock() if now is None else now
        if self.first is None or now - self.first < 2.0 or self._began_before(now):
            return None
        return round(self.tokens / (now - self.first), 1)

    def not_a_speed(self, completion_tokens: int, reasoning_tokens: int = 0,
                    seconds: Optional[float] = None) -> str:
        """Why the time between the first and the last piece does not give this call's writing
        speed, or ''. `seconds` is the writing time the protocol measured: its first piece can
        be an earlier one than the first with text."""
        if self.first is None:
            return "nothing passed by"
        if self.last - self.first < MIN_SPAN:
            return "too short"
        if self._began_before(self.last):
            return "handed over at once"
        if (completion_tokens or 0) > MAX_ESTIMATED * (self.last - self.first):
            return "too fast to be told from a burst"
        if seconds and (completion_tokens or 0) > MAX_ESTIMATED * seconds:
            return "too fast to be told from a burst"
        if seconds and seconds < (self.last - self.first) / 2:
            return "part of it was hidden"      # it began to write long before that time
        # a call's name and its wrapping are tokens too, and never pass by
        seen = self.tokens + CALL_TOKENS * self._calls
        if self._seen < SEEN_SHARE * (reasoning_tokens or 0) or \
                seen < SEEN_SHARE * (completion_tokens or 0):
            return "part of it was hidden"
        return ""


def note_whole(meter: Meter, key: tuple, result: Any, sent: float) -> None:
    """An answer asked for in one piece, counted when it is there: over the time the server says
    it wrote, else over the whole call."""
    try:
        n = int(getattr(result, "completion_tokens", 0) or 0)
        if n > 0:
            now = meter.clock()
            ns = int(getattr(result, "eval_duration_ns", 0) or 0)
            meter.add(key, n, max(sent, now - ns / 1e9) if ns else sent, now)
    except Exception:                                             # noqa: BLE001
        pass                                # a count never breaks an answer


def meter_of(pool: Any) -> Meter:
    """The pool's own meter (made on first use: a test builds pools by hand)."""
    m = getattr(pool, "_meter", None)
    if m is None:
        m = pool._meter = Meter()
    return m
