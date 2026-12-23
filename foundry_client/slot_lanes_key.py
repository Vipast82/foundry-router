"""A Windows slot's lanes key made again with its slot key (v0.181.354, D62 part 2, Contract 1).

After a change of user the router gives the slot key a new value and disables the slot's lanes
key (`<machine>-lanes`). `foundry-slot reseed --signout` writes the new slot key to
C:/Foundry/studio-slot/slot-key.txt, and account-setup.ps1 (SetupDue, after the settings pull)
runs this, as the slot's administrator, to ask the router for a new lanes key, as the installer
does (install/slot.ps1's helper, `lanes-key`):

    python -P -m foundry_client.slot_lanes_key --out <file> [--slot-root <dir>] [--key-file <file>]

- The router and its pinned certificate fingerprint come from <slot-root>/slot.env
  (FOUNDRY_URL, FOUNDRY_TLS_FINGERPRINT, the last line of each, read as slot-secrets reads
  them), or, when slot.env names no router, from <slot-root>/slot.json (router, fingerprint).
  With a fingerprint the certificate's SHA-256 must match it. An https router without one must
  pass this machine's normal check (chain, name, dates). An http router is allowed (D63: the key
  then travels in clear on the LAN).
- The slot key is <slot-root>/slot-key.txt (--key-file in its place).
- POST /v1/foundry/secrets/lanes-key with the slot key. The answer's key is written to --out
  only when it looks like a client key (^[A-Za-z0-9_-]{20,200}$), in a new file (never over
  one that is there): account-setup.ps1 gives a file in a folder only administrators may open,
  then moves the key to lanes-key.txt with the lanes account on read.
- Neither key is ever printed. One line says what happened.

Exit codes: 0 written, 1 the router refused, did not answer or gave no client key, 2 not
configured (no router, no slot key, a fingerprint that is none, --out already there).
Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import ssl
import sys
import urllib.parse

KEY_RX = re.compile(r"[A-Za-z0-9_-]{20,200}")
UA = "foundry-slot-lanes-key-win/1"
PATH = "/v1/foundry/secrets/lanes-key"
DEFAULT_ROOT = "C:/Foundry/studio-slot"


class Refused(Exception):
    """A run that ends with exit 1 (the router's side)."""


class NotConfigured(Exception):
    """A run that ends with exit 2 (this slot's side)."""


def _oneline(s: str, n: int = 200) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or "")).strip()[:n]


def read_env(path: str) -> dict:
    """KEY=value lines of a slot.env, the last of each key, CRs and double quotes removed (as
    slot-secrets' `sed -n s/^KEY=//p | tail -1 | tr -d '\\r"'`)."""
    out: dict = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                k, sep, v = line.partition("=")
                if sep and re.fullmatch(r"[A-Z0-9_]+", k):
                    out[k] = v.replace("\r", "").replace("\n", "").replace('"', "")
    except OSError:
        pass
    return out


def router_of(slot_root: str) -> tuple[str, str]:
    """(router, fingerprint): slot.env's pair, else slot.json's; never one from each."""
    env = read_env(os.path.join(slot_root, "slot.env"))
    url = env.get("FOUNDRY_URL", "").strip()
    if url:
        return url, env.get("FOUNDRY_TLS_FINGERPRINT", "").strip()
    try:
        with open(os.path.join(slot_root, "slot.json"), encoding="utf-8-sig") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    return str(d.get("router") or "").strip(), str(d.get("fingerprint") or "").strip()


class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a self-signed server: no CA check, the certificate's SHA-256 must match (as
    contrib/studio-slot/slot-secrets.py). release_source.py reads the LAN git server with it
    (v0.181.361) and raises its own error through `mismatch`."""

    def __init__(self, host, port, fingerprint: str, timeout: float):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host, port, timeout=timeout, context=ctx)
        self.want = fingerprint.replace(":", "").strip().lower()

    def connect(self):
        super().connect()
        der = self.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest()
        if not hmac.compare_digest(got.encode(), self.want.encode()):
            self.sock.close()
            raise self.mismatch(got)

    def mismatch(self, got: str) -> Exception:
        return ssl.SSLError("the router's certificate does not match FOUNDRY_TLS_FINGERPRINT")


def _conn(url: str, fingerprint: str, timeout: float):
    u = urllib.parse.urlsplit(url.rstrip("/"))
    if u.scheme == "https":
        if not fingerprint:                      # the normal check, before the key is sent
            return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                                               context=ssl.create_default_context()), u
        if not re.fullmatch(r"[0-9A-Fa-f]{64}", fingerprint.replace(":", "")):
            raise NotConfigured("the router's fingerprint in slot.env is not a SHA-256: run "
                                "install\\slot.ps1 on this slot again")
        return PinnedHTTPS(u.hostname, u.port or 443, fingerprint, timeout), u
    if u.scheme == "http":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout), u
    raise NotConfigured("the router's address must start with http:// or https://")


def _why(status: int, d) -> str:
    e = d.get("error") if isinstance(d, dict) else None
    msg = (e.get("message") if isinstance(e, dict) else e) or f"HTTP {status}"
    return _oneline(msg)


def request_lanes_key(url: str, fingerprint: str, slot_key: str, timeout: float = 30.0) -> dict:
    """POST the lanes-key route with the slot key; the answer (its "key" checked)."""
    conn, u = _conn(url, fingerprint, timeout)
    try:
        conn.request("POST", (u.path or "").rstrip("/") + PATH, body=b"{}",
                     headers={"Authorization": "Bearer " + slot_key, "User-Agent": UA,
                              "Content-Type": "application/json", "Accept": "application/json"})
        r = conn.getresponse()
        raw = r.read(1 << 20)
        status = r.status
    except (OSError, ssl.SSLError, http.client.HTTPException, socket.timeout) as e:
        raise Refused(f"cannot reach the router at {_oneline(url, 120)} ({_oneline(e, 160)})")
    finally:
        conn.close()
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        d = {}
    if status != 200:
        raise Refused(f"the router gave no lanes key: {_why(status, d)}")
    lk = d.get("key") if isinstance(d, dict) else None
    if not isinstance(lk, str) or not KEY_RX.fullmatch(lk):
        raise Refused("the router's lanes key is not a client key: nothing written")
    return d


def write_new(path: str, text: str) -> None:
    """A new file (O_EXCL: never over a file, nor through a link, that is there)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def run(out: str, slot_root: str = DEFAULT_ROOT, key_file: str = "") -> str:
    """Ask for the lanes key and write it to `out`; the line to print (never a key)."""
    if not out:
        raise NotConfigured("--out <file> is needed")
    if os.path.lexists(out):
        raise NotConfigured(f"{out} is there already: nothing written")
    url, fp = router_of(slot_root)
    if not url:
        raise NotConfigured(f"{slot_root}/slot.env names no router (FOUNDRY_URL): run "
                            "install\\slot.ps1 on this slot again")
    kf = key_file or os.path.join(slot_root, "slot-key.txt")
    try:
        with open(kf, encoding="utf-8-sig") as f:
            key = f.read().strip()
    except OSError:
        raise NotConfigured(f"no slot key in {kf}: run install\\slot.ps1 on this slot again")
    if not KEY_RX.fullmatch(key):
        key = ""
        raise NotConfigured(f"{kf} does not hold a client key: run install\\slot.ps1 on this "
                            "slot again")
    try:
        d = request_lanes_key(url, fp, key)
    finally:
        key = ""
    try:
        write_new(out, d["key"])
    except OSError as e:
        raise NotConfigured(f"{out} could not be written ({_oneline(e.strerror or e, 120)})")
    finally:
        d["key"] = ""
    name = _oneline(d.get("name") or "", 60)
    user = _oneline(d.get("lanes_user") or "", 40)
    return ("slot_lanes_key: a new lanes key written" + (f" ({name}" if name else "")
            + (f" for {user}" if name and user else "") + (")" if name else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m foundry_client.slot_lanes_key",
                                 description="Make a Windows slot's lanes key again with its "
                                             "slot key (v0.181.354, D62).")
    ap.add_argument("--out", required=True, help="a new file for the lanes key")
    ap.add_argument("--slot-root", default=DEFAULT_ROOT,
                    help="the slot root holding slot.env, slot.json and slot-key.txt")
    ap.add_argument("--key-file", default="", help="the slot key's file (default: in the root)")
    a = ap.parse_args(argv)
    try:
        print(run(a.out, a.slot_root, a.key_file))
        return 0
    except NotConfigured as e:
        print(f"slot_lanes_key: {_oneline(e, 300)}", file=sys.stderr)
        return 2
    except Refused as e:
        print(f"slot_lanes_key: {_oneline(e, 300)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
