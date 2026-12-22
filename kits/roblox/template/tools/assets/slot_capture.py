#!/usr/bin/env python
"""slot_capture.py - save a Studio screenshot from this worktree's Studio slot to a PNG file.

Why: in a track bound to a Studio slot, the session's
`robloxstudio-mcp_capture_screenshot` hands the image to the model only (nothing lands on
disk), and tools/capture-window.ps1 captures the workstation's own Studio, never the slot's.
This tool starts the same robloxstudio-mcp server the session uses (the command in this
worktree's kilo.jsonc, already pointed at the slot over ssh by Foundry), calls
`capture_screenshot` over stdio and writes the PNG.

Usage (from the worktree root; frame the camera first with execute_luau / selection view):
  python tools/assets/slot_capture.py docs/evidence/<ID>/studio_front.png
  python tools/assets/slot_capture.py --selftest

Exit 0 = PNG written (prints `PNG <bytes> <path>`), 1 = no image (prints why).
Read only on Studio: it never edits the place. Never use it on the workstation's TEST place:
in a worktree with no slot the kilo.jsonc command is the workstation's MCP, so it refuses
unless the command runs over ssh or `docker exec` (a slot).
"""
import argparse
import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

MCP = "robloxstudio-mcp"


def strip_jsonc(text):
    """kilo.jsonc -> JSON: drop // and /* */ comments outside strings and trailing commas."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def mcp_command(kilo_path):
    """The robloxstudio-mcp command from kilo.jsonc, or raise ValueError with the reason."""
    with open(kilo_path, encoding="utf-8-sig") as fh:
        cfg = json.loads(strip_jsonc(fh.read()))
    block = (cfg.get("mcp") or {}).get(MCP) or {}
    cmd = block.get("command")
    if not block.get("enabled") or not isinstance(cmd, list) or not cmd:
        raise ValueError("%s is not enabled in %s (is this a slot track?)" % (MCP, kilo_path))
    joined = " ".join(str(c) for c in cmd)
    if "ssh" not in os.path.basename(str(cmd[0])).lower() and "docker" not in joined:
        raise ValueError("%s runs on this PC, not on a Studio slot: refusing (the workstation's "
                         "Studio is never captured by this tool)" % MCP)
    return [str(c) for c in cmd]


def png_from_result(res):
    """(bytes, note) from an MCP tools/call result."""
    for part in (res or {}).get("content") or []:
        if part.get("type") == "image" and part.get("data"):
            return base64.b64decode(part["data"]), part.get("mimeType") or ""
    texts = [str(p.get("text"))[:300] for p in (res or {}).get("content") or [] if p.get("text")]
    return None, "; ".join(texts) or "no image in the result"


def capture(cmd, timeout=90):
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    err, lines = [], queue.Queue()
    threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()

    def read():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)                                  # the server closed its output

    threading.Thread(target=read, daemon=True).start()

    def send(obj):
        proc.stdin.write((json.dumps(obj) + "\n").encode())
        proc.stdin.flush()

    def recv(want, wait):
        end = time.monotonic() + wait
        while True:
            try:
                line = lines.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                return None
            if line is None:
                return None
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == want:
                return msg

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "slot_capture", "version": "1"}}})
        if not recv(1, min(60, timeout)):
            return None, "the MCP server did not answer initialize: %s" % (
                b"".join(err)[-400:].decode("utf-8", "replace"))
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "capture_screenshot", "arguments": {"format": "png"}}})
        msg = recv(2, timeout)
        if not msg:
            return None, "no capture_screenshot result within %ss" % timeout
        if msg.get("error"):
            return None, "MCP error: %s" % json.dumps(msg["error"])[:300]
        return png_from_result(msg.get("result"))
    finally:
        proc.kill()


def selftest():
    ok = True
    text = '{\n // c\n "mcp": {"robloxstudio-mcp": {"enabled": true, /* x */ "command": ' \
           '["ssh", "-i", "k", "studio@h", "docker exec -i c robloxstudio-mcp"],},},\n}'
    import tempfile
    d = tempfile.mkdtemp()
    p = os.path.join(d, "kilo.jsonc")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)
    ok &= mcp_command(p)[0] == "ssh"
    with open(p, "w", encoding="utf-8") as fh:
        fh.write('{"mcp": {"robloxstudio-mcp": {"enabled": true, "command": ["npx", "robloxstudio-mcp"]}}}')
    try:
        mcp_command(p)
        ok = False                                   # the workstation's MCP must be refused
    except ValueError:
        pass
    png = b"\x89PNG\r\n\x1a\nabc"
    data, _ = png_from_result({"content": [{"type": "image", "data": base64.b64encode(png).decode()}]})
    ok &= data == png
    data, why = png_from_result({"content": [{"type": "text", "text": "fast path unavailable"}]})
    ok &= data is None and "fast path" in why
    print("SLOT_CAPTURE SELFTEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", nargs="?", help="PNG path to write")
    ap.add_argument("--kilo", default="kilo.jsonc", help="kilo.jsonc of this worktree")
    ap.add_argument("--timeout", type=float, default=90)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.out:
        ap.error("give the PNG path to write")
    try:
        cmd = mcp_command(a.kilo)
    except (OSError, ValueError) as e:
        print("NO CAPTURE: %s" % e)
        return 1
    data, note = capture(cmd, a.timeout)
    if not data:
        print("NO CAPTURE: %s" % note)
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "wb") as fh:
        fh.write(data)
    print("PNG %d %s" % (len(data), a.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
