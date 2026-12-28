"""Is a newer Foundry Client release out? Looks at the GitHub releases of the configured
repository and reports; it never downloads or installs anything.

v0.181.361 (phase 8 R4): with a SourceList (release_source.py) it asks the router's release
sources in order, the next one when the first gives no release. While the list is GitHub only,
the request and the result are the same as before."""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Callable, Optional

from . import __version__
from . import release_source as RS
from .probe import get_json


def parse_version(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v).split("-")[0].split("+")[0])
    return tuple(int(n) for n in nums[:4]) or (0,)


def _usable(code: int, body) -> bool:
    return code == 200 and isinstance(body, dict) and bool(body.get("tag_name"))


class UpdateCheck:
    def __init__(self, repo_fn: Callable[[], str], clock: Callable[[], float] = time.time,
                 get: Callable = get_json, current: str = __version__,
                 sources: Optional[RS.SourceList] = None,
                 tell: Optional[Callable[[str], None]] = None):
        self.repo_fn, self.clock, self.get, self.current = repo_fn, clock, get, current
        self.sources = sources
        self.tell, self.told = tell, ""          # another certificate: an alert, once; "" ends it
        self.lock = threading.Lock()
        self.state = {"current": current, "latest": "", "available": False, "url": "",
                      "name": "", "published": "", "checked_at": 0.0, "error": "",
                      "source": "github", "note": ""}

    def poll(self) -> dict:
        srcs = self.sources.refresh() if self.sources else \
            [RS.github(self.repo_fn().strip("/"))]
        notes = [self.sources.note] if self.sources and self.sources.note else []
        tries = []
        for src in srcs:
            try:
                tries.append((src, *self._latest(src)))
            except RS.PinMismatch as e:          # never "did not answer": no fallback
                self._tell(f"The release check stopped: {e}. Put it right, then check again")
                with self.lock:
                    self.state.update(checked_at=self.clock(), error=str(e),
                                      note="; ".join(notes))
                    return dict(self.state)
            # a LAN copy listed first does not hide GitHub's newest release: it is asked too
            if _usable(*tries[-1][1:3]) and not (src.local and len(tries) == 1):
                break
        self._tell("")                           # this check was not stopped
        good = [t for t in tries if _usable(t[1], t[2])]
        bad = [t for t in tries if not _usable(t[1], t[2])]
        src, code, body, err = (good or tries)[0]
        if len(good) > 1:                        # the LAN copy, then GitHub
            lan, gh = (str(t[2]["tag_name"]) for t in good)
            if lan.lstrip("vV") != gh.lstrip("vV"):
                src, code, body, err = good[1]
                notes.append(f"GitHub's newest release is {gh}, the LAN copy's is {lan}: "
                             "GitHub's counts")
        elif good and bad:
            other, bcode, _, berr = bad[0]
            notes.append(f"{other.label[:1].upper()}{other.label[1:]} "
                         + ("has no release" if bcode == 404 else
                            f"did not answer ({berr or f'HTTP {bcode}'})")
                         + f": read from {src.label}")
        elif len(bad) > 1:                       # none: every reason but "no release there"
            why = [f"{s.label}: {e or f'HTTP {c}'}" for s, c, _, e in bad if c != 404]
            code, err = (0, "; ".join(why)) if why else (404, "")
        with self.lock:
            s = self.state
            s["checked_at"] = self.clock()
            s["note"] = "; ".join(notes)
            if _usable(code, body):
                latest = str(body["tag_name"]).lstrip("vV")
                s.update(source=src.id, latest=latest, url=str(body.get("html_url") or src.releases_page()),
                         name=str(body.get("name") or ""), published=str(body.get("published_at") or ""),
                         available=parse_version(latest) > parse_version(self.current), error="")
            elif code == 404:       # no release published yet
                s.update(error="", available=False, latest="")
            else:
                s["error"] = err or f"HTTP {code}"
            return dict(s)

    def _tell(self, text: str) -> None:
        if text != self.told:
            self.told = text
            if self.tell:
                self.tell(text)

    def _latest(self, src: RS.Source) -> tuple:
        """(http status, body, error) of the source's newest release; status 0 = no answer."""
        if not src.local:
            return self.get(src.latest_api(), {"Accept": "application/vnd.github+json"}, 10)
        try:
            code, raw = RS.read(src, src.latest_api(), "application/json")
        except RS.Unreachable as e:
            return 0, None, str(e)
        if code != 200:
            return code, None, f"HTTP {code}"
        try:
            d = json.loads(raw)
        except RS.NOT_JSON:
            d = None
        d = d if isinstance(d, dict) else {}
        tag = str(d.get("tag_name") or "")
        if not re.fullmatch(r"[vV]?\d+(\.\d+){1,3}", tag):
            return 0, None, "its answer names no release"
        # the link is built here: the server's own can name another address (its ROOT_URL)
        return code, {"tag_name": tag, "html_url": f"{src.releases_page()}/tag/{tag}",
                      "name": RS.oneline(d.get("name"), 200),
                      "published_at": RS.oneline(d.get("published_at"), 40)}, ""

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)
