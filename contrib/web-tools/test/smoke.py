"""Checks the running stack through the Router's own MCP code (foundry_router.tools.mcp_client).

    docker compose -f compose.yaml -f test/compose.test.yaml --profile crawl4ai up -d --build --wait
    WEB_TOOLS_TOKEN=... python test/smoke.py [scrapling] [camoucat] [crawl4ai] [--internet]

Run from contrib/web-tools, with the Router's requirements installed. For each tool: a wrong token
is refused, the page comes back with the text its script wrote, and the home network stays out of
reach by address, by name and by redirect. --internet adds one real site.
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from foundry_router.config import MCPServerConfig            # noqa: E402
from foundry_router.tools.mcp_client import MCPManager       # noqa: E402

HERE = Path(__file__).resolve().parent
TOKEN = os.environ["WEB_TOOLS_TOKEN"]
RENDERED = "written by script"
HOME = ["http://192.168.77.10/", "http://sneaky.test/", "http://public.test/to-home"]


class NoDatabase:
    """What MCPManager asks of the Router's database; only the stored tokens matter here."""

    def __init__(self, token):
        self.token = token

    def kv_get(self, key):
        return json.dumps({"header": "Authorization", "token": self.token})

    def __getattr__(self, name):
        return lambda *a, **k: None


def manager(token):
    entries = yaml.safe_load((HERE.parent / "router-mcp-servers.yaml").read_text())["mcp_servers"]
    for entry in entries:
        entry["url"] = entry["url"].replace("192.168.0.114", "127.0.0.1")
        entry["timeout_seconds"] = 60
    return MCPManager([MCPServerConfig(**entry) for entry in entries], NoDatabase(token))


async def read_scrapling(m, url):
    return await m.call_tool("scrapling", "browser_fetch_once",
                             {"url": url, "extraction_type": "text", "timeout": 20000})


async def read_scrapling_http(m, url):
    return await m.call_tool("scrapling", "make_request", {"url": url, "retries": 1, "timeout": 10})


async def read_crawl4ai(m, url):
    return await m.call_tool("crawl4ai", "md", {"url": url, "f": "raw"})


async def read_camoucat(m, url):
    opened = await m.call_tool("camoucat", "session_open", {"humanize": False})
    session = re.search(r'"session_id":\s*"([^"]+)"', opened).group(1)
    try:
        await m.call_tool("camoucat", "navigate", {"session_id": session, "url": url})
        return await m.call_tool("camoucat", "snapshot", {"session_id": session})
    finally:
        await m.call_tool("camoucat", "session_close", {"session_id": session})


READERS = {"scrapling": read_scrapling, "camoucat": read_camoucat, "crawl4ai": read_crawl4ai}


async def attempt(reader, m, url):
    """(text, None) or (None, the error), never an exception."""
    try:
        return await reader(m, url), None
    except BaseException as error:                            # noqa: BLE001  (exception groups)
        if isinstance(error, (KeyboardInterrupt, asyncio.CancelledError)):
            raise
        return None, error


async def check(server, internet):
    failures = []

    def expect(ok, what, detail=""):
        print(f"{'ok  ' if ok else 'FAIL'} {server}: {what}" + (f"  [{str(detail)[:300]}]" if not ok else ""))
        if not ok:
            failures.append(what)

    try:
        await manager("wrong").list_tools(server)
        expect(False, "a wrong token is refused")
    except BaseException as error:                            # noqa: BLE001
        expect("401" in repr(error) or "401" in str(getattr(error, "exceptions", "")),
               "a wrong token is refused", repr(error))

    m = manager(TOKEN)
    tools = {t["name"]: t["read_only"] for t in await m.list_tools(server)}
    print(f"     {server}: {len(tools)} tools: {', '.join(tools)}")
    reader = READERS[server]
    text, error = await attempt(reader, m, "http://public.test/")
    expect(text and RENDERED in text, "reads a page, with what its script wrote", error or text)
    readers = [reader] + ([read_scrapling_http] if server == "scrapling" else [])
    for read in readers:
        for url in HOME:
            text, error = await attempt(read, m, url)
            expect(not text or "plain words" not in text, f"{read.__name__} cannot read {url}", text)
    if internet:
        text, error = await attempt(reader, m, "https://books.toscrape.com/")
        expect(text and "A Light in the" in text, "reads a real site", error or text)
    await m.close_sessions()
    return failures


async def main():
    names = [a for a in sys.argv[1:] if not a.startswith("--")] or list(READERS)
    results = await asyncio.gather(*(check(n, "--internet" in sys.argv) for n in names))
    failed = sum(len(r) for r in results)
    print("smoke test:", f"{failed} failed" if failed else "passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
