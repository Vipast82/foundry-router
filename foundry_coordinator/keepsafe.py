"""This PC's coordinator database in the router's nightly backup (v0.181.434, foundry_router/nightly.py).

Once an hour the coordinator asks the router whether its database is wanted; with the router's nightly backup off
(as delivered) the answer is no and that is all. When it is, a thread of its own takes a copy of the live
database (one moment, the coordinator writes on), packs it and sends it. The router encrypts it as it comes and
brings it to its target; no password is ever on this PC. Two things lie here while it works, in
<state folder>/backup-tmp: the copy and the packed file. Both are removed, also after a run that was cut off.

Only the database goes: the state, the queue, the results, the orders and the memory. Beside it, and not in the backup:
the stored evidence files (evidence_blobs, the raw outputs of checks), the logs, this PC's ssh key and the settings in the project folder."""
from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Optional

EVERY_S = 3600
FIRST_S = 300
SPARE = 1 << 30                       # what stays free on this PC
MACHINE = "keepsafe.machine"


class KeepSafe:
    def __init__(self, coordinator, log: Callable[[str], None] = lambda m: None,
                 clock: Callable[[], float] = time.time, name: str = ""):
        self.c, self.log, self.clock = coordinator, log, clock
        self.name = name or socket.gethostname()
        self.next = clock() + FIRST_S
        self.said = ""                 # why the last one did not work, told to the router with the next question
        self.thread: Optional[threading.Thread] = None
        self.swept = False
        self.tmp = Path(coordinator.state_dir) / "backup-tmp"

    def _client(self):
        for pid in sorted(self.c.projects):
            f = getattr(self.c.projects[pid], "foundry", None)
            if f is not None:
                return f
        return None

    def machine(self) -> str:
        """This coordinator's own id: a renamed PC stays the same one, a copied state folder is its original."""
        m = self.c.store.meta(MACHINE)
        if not m:
            m = uuid.uuid4().hex[:12]
            self.c.store.set_meta(MACHINE, m)
        return m

    def poll(self) -> None:
        """A tick hook: starts the thread when it is time, and waits for nothing."""
        now = self.clock()
        if not self.swept:                                       # what a run left that was cut off with the coordinator
            self.swept = True
            shutil.rmtree(self.tmp, ignore_errors=True)
        if self.thread is not None and self.thread.is_alive() or now < self.next and self.next - now <= EVERY_S:
            return
        self.next = now + EVERY_S
        client = self._client()
        if client is None:
            return
        self.thread = threading.Thread(target=self._go, args=(client, self.machine()), name="foundry-keepsafe", daemon=True)
        self.thread.start()

    def _go(self, client, machine: str) -> None:
        try:
            sent = self.once(client, machine)
            if sent:
                self.log(f"backup: the coordinator's database went to the router ({sent})")
            self.said = ""
        except Exception as e:                                   # noqa: BLE001
            text = (str(e) if isinstance(e, OSError) and str(e) else f"{type(e).__name__}: {e}")[:600]
            if text != self.said:
                self.log(f"backup: the coordinator's database could not be sent to the router ({text}); "
                         "tried again in an hour")
            self.said = text

    def once(self, client, machine: str) -> str:
        """Ask, and send when it is wanted. The name of the file, or ''."""
        from .adapters.foundry import FoundryError
        try:
            d = client._req("POST", "/v1/foundry/backup/want", {"machine": machine, "name": self.name, "said": self.said},
                            timeout=30)[0]
        except FoundryError as e:
            # a router from before this release, or a user's own PC, whose key may not
            if "HTTP 404" in str(e) or "router_wide" in str(e):
                return ""
            raise
        if d.get("why") == "other_pc":
            raise OSError(str(d.get("text") or "another PC sends with this key")[:500])
        if not d.get("due"):
            return ""
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True, exist_ok=True)
        try:
            return self._send(client, machine, *self._pack())
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _room(self, n: int, what: str) -> None:
        free = shutil.disk_usage(self.tmp).free
        if free < n + SPARE:
            raise OSError(f"this PC's disk is too full: {what} needs {n / 1e9:.1f} GB and 1 GB must stay free, "
                          f"{free / 1e9:.1f} GB is free")

    def _pack(self) -> tuple:
        from foundry_router import backup as B
        from foundry_router.update_copy import compact_size
        src = Path(self.c.store.path)
        size = min(B._on_disk(src), compact_size(src))
        # the copy, without empty pages, and the packed file, which is never larger than the copy
        self._room(2 * size + size // 50, "a copy of the coordinator's database")
        snap, out = self.tmp / "coordinator.sqlite", self.tmp / "packed"
        _, fault = B.copy_live(src, snap, self._room, "the coordinator's database")
        about = {"x-foundry-unpacked": str(snap.stat().st_size), "x-foundry-used": str(min(size, snap.stat().st_size))}
        if fault:                                    # it goes all the same, and the router says it on its card and in an alert
            self.log(f"backup: the coordinator's database is damaged: {fault}")
            about["x-foundry-damaged"] = "".join(c if " " <= c <= "~" else "?" for c in fault)[:300]
        with open(out, "wb") as f:
            B.pack_plain(f, [("pc/coordinator.sqlite", snap)], {
                "kind": "pc", "host": self.name, "router_version": B._version(),
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))})
        snap.unlink()
        return out, about

    def _send(self, client, machine: str, packed: Path, about: dict) -> str:
        from foundry_platform.router_http import open_router
        from foundry_router.training_vault import sha_file
        sha, size = sha_file(packed)
        with open(packed, "rb") as f:
            req = urllib.request.Request(client.url + "/v1/foundry/backup/upload", data=f, method="POST", headers={
                "content-type": "application/octet-stream", "content-length": str(size), "x-foundry-machine": machine,
                "x-foundry-name": self.name.encode("ascii", "replace").decode(), "x-foundry-sha256": sha,
                **about})
            if client.key:
                req.add_header("authorization", f"Bearer {client.key}")
            try:
                with open_router(req, 600) as r:
                    return str(json.loads(r.read()).get("name") or "sent")
            except urllib.error.HTTPError as e:
                try:
                    msg = (json.loads(e.read()).get("error") or {}).get("message") or ""
                except (ValueError, AttributeError, OSError):
                    msg = ""
                raise OSError(f"the router answered {e.code}: {msg[:500]}") from None
