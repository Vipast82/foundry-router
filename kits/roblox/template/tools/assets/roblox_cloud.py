#!/usr/bin/env python3
"""roblox_cloud.py - Roblox Open Cloud helper for this game (stdlib only).

This tool is the ONLY thing in the repo that uses the Open Cloud API key.

Ids come from game.toml ([ids]: test_universe, test_place, live_universe, live_place; 0 = not
known yet). Commands that need an id refuse with a clear error while it is 0.

Key handling (hard rules):
  * The key is never in the repo or in a file the tool reads. Foundry reads it from its secret
    store (game.toml [secrets] open_cloud_key names the entry) and passes the value in the env
    var ROBLOX_OPEN_CLOUD_KEY for the run. No env var = a clean error, nothing is sent.
  * It is sent ONLY as the `x-api-key` header to https://apis.roblox.com.
  * It is never printed, logged or put on a command line. Every string this tool
    prints or raises is masked. The log (tmp/roblox_cloud.log) holds only
    "time METHOD path -> status".
  * Agents must not print, echo or copy the env var themselves.

Commands:
  selftest                                         no network, fake key
  upload   --file F --name N --type audio|decal|model|animation [--user-id U | --group-id G]
           [--description D]                      create asset, poll, print assetId + moderation
  upload-batch --manifest M.json --user-id U [--out ids.json]
           manifest = [{"file":..., "name":..., "type":"audio", "description":""}, ...]
  status   --operation OPERATION_ID               poll an upload operation once
  asset    --id ASSET_ID                          asset info (state, moderation)
  publish  --universe U --place P --file X.rbxl [--published] [--yes-owner-approved]
           default = Saved (not live). --published = goes live; needs the owner flag.
           Any publish outside the TEST universe (game.toml) needs the owner flag, Saved or
           not (the never-publish guard).
  publish-test [--file X.rbxl] [--no-build] [--release]
           TEST experience only: build the place, then publish it as the TEST place's live
           version (game.toml ids.test_universe / ids.test_place). Prints PUBLISHED_TEST version=N.
           Use this instead of asking the owner to publish TEST from Studio.
           Rojo game: `rojo build default.project.json` into tmp/test_place.rbxl.
           --release builds release.project.json instead (no tests/ mounts, no Dev code;
           tmp/release_place.rbxl), runs `lune run tools/release/check_build.luau` on it and
           publishes only if that passes.
           Game without Rojo (studio_sync mcp_push or manual): no build; save the place from
           Studio (File > Save to File) and pass --file. --release --file X runs the build
           check on that file first.
  luau-test (--code LUA | --code-file F) [--version N] [--timeout S]
           TEST experience only: run Luau on a server of the published TEST place
           (Open Cloud Luau execution) and print its logs and return values. Use it to
           read a published server's state, e.g. the [Environment] boot line.
  live-config get|set --env test|studio|live [--file F | --off A,B --maintenance on|off --banner T]
           [--dry-run] [--yes-owner-approved]
           Live switches: one DataStore key (Switches) in the config store named by
           Config/Environment.ConfigStores.LiveConfig (with the _test / _studio suffix on the
           TEST universe; the exact name on LIVE, which needs --yes-owner-approved). `set`
           replaces the whole value and reads it back. Runbook: docs/runbooks/LIVE_SWITCHES.md.
  erase-user / ban / unban / bans --env test|live [...] [--yes-owner-approved]
           Player data requests and bans. LIVE needs the owner flag. Every action is audited
           under docs/evidence/ops/ (no player data, never the key). erase-user reads each
           store's key format and type from Config/Environment (StoreKeys, StoreKinds) and
           lists the stores that had no entry (notFound) apart from the erased ones. The result
           is "deleted-and-verified" (every store had the entry and it is gone), "partly-found"
           or "nothing-found": then compare the keys in StoreKeys with the save code.
           Before: the player is offline and banned (a running server saves again). After: run
           it once more later. Roblox keeps old versions of a deleted entry for up to 30 days.
  raw      --method GET|POST|PATCH|PUT --path /... [--json-file F | --json '{...}']
           [--yes-owner-approved]
           Always refuses: DELETE, secrets, inventory. Data stores, ordered data,
           memory stores and luau execution are allowed ONLY on the TEST universe
           (every universe id in the path must be TEST; a path with
           no universe id is refused). Every write (not GET) that is not on the TEST universe
           needs --yes-owner-approved, and so do paths touching game passes, developer
           products, creator store or prices (the owner OKs the exact list first).

Cannot do (Roblox has no key-based API; the owner does these by hand): creating
BADGES, uploading game icon/thumbnails, game settings/privacy/age questionnaire,
Studio playtests, account/ID-verification/2FA.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import game_config  # noqa: E402

HOST = "https://apis.roblox.com"
KEY_ENV = "ROBLOX_OPEN_CLOUD_KEY"
PLACEHOLDER = "PASTE_KEY_HERE"
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
LOG = os.path.join(ROOT, "tmp", "roblox_cloud.log")
DENY = re.compile(r"(secret|data-?store|ordered-data|memory-?store|luau-execution|inventory)", re.I)
# Data stores, memory stores and Luau execution are allowed ONLY on the TEST experience (so test runs
# and test saves can be inspected). Secrets and inventory stay blocked everywhere, and every live
# universe stays blocked for all five.
TEST_BUILD = os.path.join(ROOT, "tmp", "test_place.rbxl")
RELEASE_BUILD = os.path.join(ROOT, "tmp", "release_place.rbxl")
ALWAYS_DENY = re.compile(r"(secret|inventory)", re.I)
# /cloud/v2/universes/<id>, /universes/v1/<id>/places/<id>, /universes/<id>:restartServers, ?universeId=<id>
UNIVERSE_IN_PATH = re.compile(r"universes/(?:v\d+/)?(\d+)", re.I)
PLACE_IN_PATH = re.compile(r"places/(?:v\d+/)?(\d+)", re.I)
# an id in the query can make a request off-limits, never make it a TEST one: the server goes by the route
UNIVERSE_IN_QUERY = re.compile(r"universe_?ids?=([^&]*)", re.I)
PLACE_IN_QUERY = re.compile(r"place_?ids?=([^&]*)", re.I)


def game_ids():
    """{test_universe, test_place, live_universe, live_place} as strings ("" while game.toml has 0)."""
    ids = {k: (str(v) if v else "") for k, v in game_config.ids(ROOT).items()}
    for what in ("universe", "place"):
        if ids["test_" + what] and ids["test_" + what] == ids["live_" + what]:
            raise CloudError("game.toml has one %s as TEST and as LIVE: fix ids.test_%s or ids.live_%s first"
                             % (what, what, what))
    return ids


def test_universes():
    u = game_ids()["test_universe"]
    return {u} if u else set()


def test_places():
    ids = game_ids()
    return {ids["test_universe"]: ids["test_place"]} if ids["test_universe"] and ids["test_place"] else {}


def ops_universes():
    ids = game_ids()
    return {"test": ids["test_universe"], "live": ids["live_universe"]}


def game_name():
    return str(game_config.game(ROOT).get("name") or "this game")


def plain_path(path):
    """The path as the server reads it: percent-encoding undone. A path that hides something
    (encoded twice, "..", an empty segment, a backslash) is refused."""
    plain = urllib.parse.unquote(path)
    route = plain.split("?")[0]
    if (urllib.parse.unquote(plain) != plain or "\\" in route or "//" in route or "#" in plain
            or any(seg in (".", "..") for seg in route.split("/"))
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in plain)):
        raise CloudError("this path is not written plainly: use it without .., // or double encoding")
    return plain


def _ids(rx, plain):
    return rx.findall(plain.split("?")[0])


def _asked_ids(rx, plain):
    """The ids of the query, as written ("" and "1,2" too: neither is the TEST id)."""
    return rx.findall(plain.partition("?")[2])


def route_ids(plain):
    """(universes, places) of the route. A universes/ or places/ segment followed by something
    that is not an id is refused: it cannot be told whose it is."""
    route = plain.split("?")[0]
    for word, rx in (("universes", UNIVERSE_IN_PATH), ("places", PLACE_IN_PATH)):
        for rest in re.findall(r"(?:^|/)%s/(?!v\d+/)([^/]+)" % word, route, re.I):
            if not re.fullmatch(r"\d+(?::[A-Za-z]+)?", rest):
                raise CloudError("%s/%s is not an id" % (word, rest))
    return _ids(UNIVERSE_IN_PATH, plain), _ids(PLACE_IN_PATH, plain)


def denied_path(path):
    """True when raw must refuse this path."""
    plain = plain_path(path)
    if ALWAYS_DENY.search(plain):
        return True
    if not DENY.search(plain):
        return False
    ids = route_ids(plain)[0]
    return not ids or any(u not in test_universes() for u in ids + _asked_ids(UNIVERSE_IN_QUERY, plain))


def off_test(path):
    """True when the path names a universe or a place that is not the TEST one (game.toml)."""
    plain, ids = plain_path(path), game_ids()
    universes, places = route_ids(plain)
    return bool(any(u not in test_universes() for u in universes + _asked_ids(UNIVERSE_IN_QUERY, plain))
                or any(p == ids["live_place"] or (not universes and p != ids["test_place"]) for p in places)
                or any(p != ids["test_place"] for p in _asked_ids(PLACE_IN_QUERY, plain)))


def needs_owner(path):
    """True when a write to this path needs the owner: it is not plainly on the TEST experience."""
    return off_test(path) or not any(route_ids(plain_path(path)))


MONEY = re.compile(r"(game-?pass|developer-?product|creator-store|price)", re.I)
TYPES = {"audio": "Audio", "decal": "Decal", "model": "Model", "animation": "Animation"}
# Animation clips upload as a KeyframeSequence saved from Studio (.rbxm/.rbxmx).
KIND_EXTS = {"animation": (".rbxm", ".rbxmx")}
CTYPES = {
    ".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".bmp": "image/bmp",
    ".tga": "image/tga", ".fbx": "model/fbx",
    ".rbxm": "model/x-rbxm", ".rbxmx": "model/x-rbxmx",
}

_URLOPEN = urllib.request.urlopen  # replaced in selftest
_KEY = None  # cached only so mask() can scrub it


class CloudError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def read_key_env():
    """The raw key value from the environment (None when unset)."""
    return os.environ.get(KEY_ENV)


def load_key():
    global _KEY
    text = read_key_env()
    if text is None:
        raise CloudError("no Open Cloud key: %s is not set (Foundry sets it from the secret store "
                         "entry named in game.toml [secrets] open_cloud_key)" % KEY_ENV)
    text = text.strip()
    if not text or text == PLACEHOLDER:
        raise CloudError("Open Cloud key not filled in (%s is empty)" % KEY_ENV)
    if re.search(r"\s", text):
        raise CloudError("%s must hold exactly the key and nothing else" % KEY_ENV)
    _KEY = text
    return text


def mask(value):
    if _KEY and isinstance(value, str):
        value = value.replace(_KEY, "***")
    return value


def log(method, path, status):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write("%s %s %s -> %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), method, path, status))
    except OSError:
        pass


def request(method, path, body=None, headers=None, return_status=False, approved=False):
    if not path.startswith("/"):
        raise CloudError("path must start with /")
    # every command's writes pass here: one that forgets its own check still stops
    if method != "GET" and not approved and off_test(path):
        raise CloudError("this writes outside the TEST experience of game.toml: needs --yes-owner-approved")
    base = path.split("?")[0]
    hdrs = {"x-api-key": load_key(), "User-Agent": "%s-roblox_cloud/1" % game_config.project_id(ROOT)}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(HOST + path, data=body, method=method, headers=hdrs)
    try:
        with _URLOPEN(req, timeout=120) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as err:
        log(method, base, err.code)
        text = mask(err.read().decode("utf-8", "replace"))[:600]
        hint = " (key lacks this permission or IP is not allowed)" if err.code in (401, 403) else ""
        raise CloudError("HTTP %s %s %s%s: %s" % (err.code, method, base, hint, text), status=err.code)
    except urllib.error.URLError as err:
        raise CloudError("network error: " + mask(str(err.reason)))
    log(method, base, status)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return (status, payload) if return_status else payload


def multipart(parts):
    """parts = [(name, filename|None, content_type|None, bytes)] -> (body, content_type)."""
    boundary = "----kit" + uuid.uuid4().hex
    out = io.BytesIO()
    for name, filename, ctype, data in parts:
        out.write(("--%s\r\n" % boundary).encode())
        disp = 'Content-Disposition: form-data; name="%s"' % name
        if filename:
            disp += '; filename="%s"' % filename
        out.write((disp + "\r\n").encode())
        if ctype:
            out.write(("Content-Type: %s\r\n" % ctype).encode())
        out.write(b"\r\n" + data + b"\r\n")
    out.write(("--%s--\r\n" % boundary).encode())
    return out.getvalue(), "multipart/form-data; boundary=" + boundary


def summarize(resp):
    asset_id = str(resp.get("assetId") or resp.get("path", "").split("/")[-1])
    return {
        "assetId": asset_id,
        "displayName": resp.get("displayName", ""),
        "assetType": resp.get("assetType", ""),
        "moderation": (resp.get("moderationResult") or {}).get("moderationState", "unknown"),
        "state": resp.get("state", ""),
    }


def op_id(op):
    return str(op.get("operationId") or op.get("path", "").split("/")[-1])


def poll(operation_id, timeout=180, interval=3):
    deadline = time.time() + timeout
    while True:
        op = request("GET", "/assets/v1/operations/" + operation_id)
        if op.get("done"):
            if op.get("error"):
                raise CloudError("operation failed: " + mask(json.dumps(op["error"]))[:400])
            return summarize(op.get("response") or {})
        if time.time() > deadline:
            raise CloudError("operation %s still running after %ss (check `status`)" % (operation_id, timeout))
        time.sleep(interval)


def upload(file, name, kind, user_id=None, group_id=None, description="", interval=3):
    if kind not in TYPES:
        raise CloudError("type must be one of " + ", ".join(TYPES))
    if not os.path.isfile(file):
        raise CloudError("file not found: " + file)
    if bool(user_id) == bool(group_id):
        raise CloudError("give exactly one of --user-id / --group-id")
    ext = os.path.splitext(file)[1].lower()
    if ext not in CTYPES:
        raise CloudError("unsupported file type " + ext)
    if kind in KIND_EXTS and ext not in KIND_EXTS[kind]:
        raise CloudError("unsupported file type %s for %s (use %s)" % (ext, kind, "/".join(KIND_EXTS[kind])))
    creator = {"userId": str(user_id)} if user_id else {"groupId": str(group_id)}
    meta = {
        "assetType": TYPES[kind],
        "displayName": name,
        "description": description,
        "creationContext": {"creator": creator},
    }
    with open(file, "rb") as fh:
        data = fh.read()
    body, ctype = multipart([
        ("request", None, "application/json", json.dumps(meta).encode("utf-8")),
        ("fileContent", os.path.basename(file), CTYPES[ext], data),
    ])
    op = request("POST", "/assets/v1/assets", body, {"Content-Type": ctype})
    return poll(op_id(op), interval=interval)


def live_target(universe, place):
    """True when (universe, place) is the game's LIVE experience or LIVE place (game.toml)."""
    ids = game_ids()
    return bool((ids["live_universe"] and str(universe) == ids["live_universe"])
                or (ids["live_place"] and str(place) == ids["live_place"]))


def publish(universe, place, file, published=False, approved=False):
    """Publish a place file. --published (goes live) and any publish to the LIVE universe or LIVE
    place need the owner's approval flag."""
    if published and not approved:
        raise CloudError("--published makes the build LIVE: needs --yes-owner-approved")
    if live_target(universe, place) and not approved:
        raise CloudError("universe %s / place %s is the LIVE experience in game.toml: publishing there "
                         "needs --yes-owner-approved" % (universe, place))
    if str(universe) not in test_universes() and not approved:
        raise CloudError("universe %s is not the TEST experience in game.toml: publishing there needs "
                         "--yes-owner-approved" % universe)
    if not os.path.isfile(file):
        raise CloudError("file not found: " + file)
    ext = os.path.splitext(file)[1].lower()
    ctype = "application/xml" if ext == ".rbxlx" else "application/octet-stream"
    with open(file, "rb") as fh:
        data = fh.read()
    vt = "Published" if published else "Saved"
    return request("POST", "/universes/v1/%s/places/%s/versions?versionType=%s" % (universe, place, vt),
                   data, {"Content-Type": ctype}, approved=approved)


def _test_place(universe):
    universe = str(universe or game_ids()["test_universe"])
    if not test_universes():
        raise CloudError("game.toml has no TEST universe id yet (ids.test_universe = 0)")
    if universe not in test_universes() or universe not in test_places():
        raise CloudError("only the TEST experience (%s) is allowed here; game.toml ids.test_place must be set"
                         % ", ".join(sorted(test_universes())))
    if live_target(universe, test_places()[universe]):
        raise CloudError("game.toml lists the TEST place as LIVE too: fix the ids first")
    return universe, test_places()[universe]


def build_place(out=None, run=None, release=False):
    """rojo build default.project.json (or release.project.json with release=True) -> out
    (from the repo root, where rokit finds rojo). A release build is checked right after
    (tools/release/check_build.luau); a failed check is an error and nothing gets published."""
    import subprocess
    project = "release.project.json" if release else "default.project.json"
    out = out or (RELEASE_BUILD if release else TEST_BUILD)
    if game_config.studio_sync(ROOT) != "rojo" and run is None:
        raise CloudError("this game does not sync with Rojo (game.toml studio_sync = %s): save the place "
                         "from Studio (File > Save to File) and pass --file" % game_config.studio_sync(ROOT))
    if not os.path.isdir(os.path.join(ROOT, "Packages")):
        raise CloudError("Packages/ is missing (Wally packages are not in git): run `wally install` "
                         "in %s first" % ROOT)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    run = run or subprocess.run
    _rojo_build(project, out, run)
    if release:
        check_build(out, run)
    return out


def _rojo_build(project, out, run):
    try:
        r = run(["rojo", "build", project, "-o", out], cwd=ROOT,
                capture_output=True, text=True, timeout=900)
    except (OSError, ValueError) as e:
        raise CloudError("rojo build could not run: %s" % e)
    if r.returncode != 0 or not os.path.isfile(out):
        raise CloudError("rojo build failed: " + ((r.stdout or "") + (r.stderr or ""))[-600:])


def check_build(place_file, run=None):
    """lune run tools/release/check_build.luau <place>; a failed check is an error."""
    import subprocess
    run = run or subprocess.run
    try:
        c = run(["lune", "run", "tools/release/check_build.luau", place_file], cwd=ROOT,
                capture_output=True, text=True, timeout=600)
    except (OSError, ValueError) as e:
        raise CloudError("release build check could not run: %s" % e)
    if c.returncode != 0:
        raise CloudError("release build check failed: " + ((c.stdout or "") + (c.stderr or ""))[-900:])


def publish_test(file=None, build=True, universe=None, run=None, retries=4, retry_wait=60,
                 release=False):
    """Publish a build as the TEST place's live version. Never any other universe.
    release=True builds release.project.json (no test or dev code), checks it, then publishes.
    A game without Rojo passes file= (a place saved from Studio); with release=True that file is
    checked first."""
    universe, place = _test_place(universe)
    if release and file:
        if game_config.studio_sync(ROOT) == "rojo":
            raise CloudError("--release builds its own place in a Rojo game: do not combine it with --file")
        check_build(file, run)
    if not file:
        if not build:
            raise CloudError("give --file or let it build")
        file = build_place(run=run, release=release)
    # Roblox answers 409 "Server is busy ... try again in a couple minutes" right after another
    # publish or a Luau execution session; wait and retry a few times
    for attempt in range(retries + 1):
        try:
            r = publish(universe, place, file, published=True, approved=True)  # TEST only: _test_place checked it
            break
        except CloudError as e:
            if "HTTP 409" not in str(e):
                raise
            if attempt == retries:
                raise CloudError(str(e) + " -- still busy after %d tries. Roblox refuses API "
                                 "publishes while the place is open with Team Create; publish "
                                 "from Studio (File > Publish) instead" % (retries + 1))
            time.sleep(retry_wait)
    return {"universe": universe, "place": place, "versionNumber": r.get("versionNumber"),
            "file": os.path.relpath(file, ROOT) if os.path.isabs(file) else file}


LUAU_DONE = ("COMPLETE", "FAILED", "CANCELLED")


def luau_test(script, version=None, universe=None, timeout=300, interval=3):
    """Run `script` on a server of the published TEST place; returns state, return values,
    error and log lines."""
    universe, place = _test_place(universe)
    if not (script or "").strip():
        raise CloudError("empty Luau script")
    base = "/cloud/v2/universes/%s/places/%s" % (universe, place)
    if version:
        base += "/versions/%s" % int(version)
    task = request("POST", base + "/luau-execution-session-tasks",
                   json.dumps({"script": script}).encode("utf-8"),
                   {"Content-Type": "application/json"})
    tpath = "/cloud/v2/" + str(task.get("path") or "").lstrip("/")
    if tpath == "/cloud/v2/" or "universes/%s/" % universe not in tpath:
        raise CloudError("unexpected task path from Luau execution: %s" % task.get("path"))
    end = time.time() + timeout
    while str(task.get("state") or "") not in LUAU_DONE:
        if time.time() > end:
            raise CloudError("Luau execution still %s after %ss" % (task.get("state"), timeout))
        time.sleep(interval)
        task = request("GET", tpath)
    lines = []
    try:
        logs = request("GET", tpath + "/logs")
        for chunk in logs.get("luauExecutionSessionTaskLogs") or []:
            lines += [mask(str(m)) for m in chunk.get("messages") or []]
    except CloudError as e:
        lines.append("(logs unavailable: %s)" % e)
    out = task.get("output") or {}
    return {"state": task.get("state"), "results": out.get("results"),
            "error": task.get("error"), "logs": lines}


def raw(method, path, body_text, approved):
    method = method.upper()
    if method not in ("GET", "POST", "PATCH", "PUT"):
        raise CloudError("raw allows GET/POST/PATCH/PUT only (never DELETE)")
    if denied_path(path):
        raise CloudError("raw refuses secrets / inventory everywhere, and data stores / memory stores / "
                         "luau execution outside the TEST experience (%s)" % ", ".join(sorted(test_universes())))
    if MONEY.search(plain_path(path)) and not approved:
        raise CloudError("this path touches passes/products/prices: needs --yes-owner-approved")
    if method != "GET" and not approved:
        ids = game_ids()
        live = [ids["live_universe"], ids["live_place"]]
        if needs_owner(path) or any(i and re.search(r"(?<!\d)%s(?!\d)" % i, plain_path(path) + " " + (body_text or ""))
                                    for i in live):
            raise CloudError("this write is not on the TEST experience of game.toml: needs --yes-owner-approved")
    body = body_text.encode("utf-8") if body_text else None
    hdrs = {"Content-Type": "application/json"} if body else None
    return request(method, path, body, hdrs, approved=approved)


# ---- store items: developer products + game passes -------------------------------------------------------
# Same Open Cloud calls Roblox documents for these APIs (and robloxstudio-mcp's manage_monetization uses).
# Every write needs --yes-owner-approved; store-batch creates items OFF-SALE unless the manifest row sets
# "forSale": true (there is no --for-sale flag; store-update takes --on-sale / --off-sale).
MONET = {
    "product": ("/developer-products/v2/universes/%s/developer-products", "developerProducts", "productId"),
    "pass": ("/game-passes/v1/universes/%s/game-passes", "gamePasses", "gamePassId"),
}


def _monet_row(kind, row):
    _, _, idf = MONET[kind]
    price = (row.get("priceInformation") or {}).get("defaultPriceInRobux")
    return {"kind": kind, "id": row.get(idf), "name": row.get("name", ""), "price": price,
            "forSale": row.get("isForSale") is True}


def monet_list(kind, universe):
    if kind not in MONET:
        raise CloudError("kind must be product or pass")
    path, field, _ = MONET[kind]
    rows, token = [], None
    for _ in range(50):
        q = "?pageToken=" + urllib.parse.quote(token) if token else ""
        resp = request("GET", (path % universe) + "/creator" + q)
        if not isinstance(resp.get(field), list):
            raise CloudError("list response has no %s" % field)
        rows += [_monet_row(kind, r) for r in resp[field]]
        token = resp.get("nextPageToken")
        if not token:
            break
    return rows


ICON_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".bmp": "image/bmp"}


def _monet_form(name=None, description=None, price=None, for_sale=None, icon=None):
    parts = []
    if name is not None:
        parts.append(("name", None, None, name.encode("utf-8")))
    if description is not None:
        parts.append(("description", None, None, description.encode("utf-8")))
    if price is not None:
        if int(price) < 1:
            raise CloudError("price must be >= 1 Robux")
        parts.append(("price", None, None, str(int(price)).encode()))
    if for_sale is not None:
        parts.append(("isForSale", None, None, b"true" if for_sale else b"false"))
    if icon:
        ext = os.path.splitext(icon)[1].lower()
        if ext not in ICON_TYPES or not os.path.isfile(icon):
            raise CloudError("icon must be an existing .png/.jpg/.bmp file")
        with open(icon, "rb") as fh:
            parts.append(("imageFile", os.path.basename(icon), ICON_TYPES[ext], fh.read()))
    if not parts:
        raise CloudError("nothing to change")
    return multipart(parts)


def monet_get(kind, universe, item_id):
    if kind not in MONET:
        raise CloudError("kind must be product or pass")
    return _monet_row(kind, request("GET", (MONET[kind][0] % universe) + "/%s/creator" % int(item_id)))


def monet_create(kind, universe, name, description, price, for_sale=False, approved=False, icon=None):
    if not approved:
        raise CloudError("creating a store item needs --yes-owner-approved")
    if kind not in MONET:
        raise CloudError("kind must be product or pass")
    if not name or price is None:
        raise CloudError("name and a price >= 1 are required")
    body, ctype = _monet_form(name, description or "", price, bool(for_sale), icon)
    resp = request("POST", MONET[kind][0] % universe, body, {"Content-Type": ctype}, approved=approved)
    return _monet_row(kind, resp)


def monet_update(kind, universe, item_id, approved=False, **changes):
    """changes: name / description / price / for_sale / icon. Only given fields change (Roblox answers 204)."""
    if not approved:
        raise CloudError("changing a store item needs --yes-owner-approved")
    if kind not in MONET:
        raise CloudError("kind must be product or pass")
    body, ctype = _monet_form(**changes)
    request("PATCH", (MONET[kind][0] % universe) + "/%s" % int(item_id), body, {"Content-Type": ctype},
            approved=approved)
    return monet_get(kind, universe, item_id)


def monet_batch(items, universe, approved=False):
    """items = [{key, kind, name, description, price}] -> {key: row}. Skips names that already exist (idempotent)."""
    if not approved:
        raise CloudError("creating store items needs --yes-owner-approved")
    existing = {k: {r["name"]: r for r in monet_list(k, universe)} for k in MONET}
    done = {}
    for it in items:
        have = existing[it["kind"]].get(it["name"])
        row = have or monet_create(it["kind"], universe, it["name"], it.get("description", ""), it["price"],
                                   it.get("forSale", False), approved, it.get("icon"))
        row["existed"] = have is not None
        done[it["key"]] = row
        print("STORE %s key=%s id=%s name=%s price=%s forSale=%s%s" % (
            row["kind"], it["key"], row["id"], row["name"], row["price"], row["forSale"],
            " (already existed)" if have else ""))
    return done


OPS_ENVS = ("live", "test")
ERASURE_LOG = os.path.join(ROOT, "docs", "evidence", "ops", "erasure_log.jsonl")


def ops_target(env, approved=False):
    if env not in OPS_ENVS:
        raise CloudError("environment must be test or live")
    if env == "live" and not approved:
        raise CloudError("live operations need --yes-owner-approved")
    universe = ops_universes()[env]
    if not universe:
        raise CloudError("game.toml has no %s universe id yet (ids.%s_universe = 0)" % (env.upper(), env))
    return universe


def ops_user(user_id):
    value = str(user_id)
    if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > 9007199254740991:
        raise CloudError("user-id must be a positive safe integer")
    return value


def environment_source():
    """src/shared/Config/Environment.lua: its Stores, ConfigStores and Suffixes tables name every store."""
    with open(os.path.join(ROOT, "src", "shared", "Config", "Environment.lua"), encoding="utf-8") as fh:
        return fh.read()


ERASURE_KINDS = ("standard", "ordered", "memory")
STORE_KEY = re.compile(r"[A-Za-z0-9_./:-]*\{UserId\}[A-Za-z0-9_./:-]*")


def erasure_plan(env):
    """[(store name, key format, kind)] of every store that holds player data. A store whose
    key format or type is not written down stops the erasure: a wrong key finds nothing, and
    nothing found looks like nothing left."""
    source = re.sub(r"--\[(=*)\[.*?\]\1\]", "", environment_source(), flags=re.S)
    source = re.sub(r"--[^\n]*", "", source)
    tables = {}
    for name in ("Stores", "Suffixes", "StoreKeys", "StoreKinds"):
        found = len(re.findall(r"\b" + name + r"\s*=\s*\{", source))
        if not found and name in ("StoreKeys", "StoreKinds"):
            raise CloudError("Environment.%s is not in src/shared/Config/Environment.lua. Add a row for every "
                             "store in Stores: StoreKeys has the key your save code uses, with {UserId} in it "
                             "(player_{UserId}); StoreKinds has standard, ordered or memory. Check each key "
                             "against the save code: a wrong one finds nothing" % name)
        if found > 1:
            raise CloudError("Environment.%s is there %d times; refusing partial erasure" % (name, found))
        match = re.search(r"\b" + name + r'\s*=\s*\{((?:[^{}"]|"[^"\n]*")*)\}', source)
        if not match:
            raise CloudError("cannot parse Environment." + name)
        body = match.group(1)
        row = r'([A-Za-z_][A-Za-z_0-9]*)\s*=\s*"(%s)"\s*,?' % (r'[^"\n]+' if name == "StoreKeys" else "[A-Za-z_0-9]+")
        rows = re.findall(row, body)
        if re.sub(row, "", body).strip() or not rows or len(dict(rows)) != len(rows):
            raise CloudError("unsupported Environment." + name + " syntax; refusing partial erasure")
        tables[name] = dict(rows)
    suffix = "" if env == "live" else tables["Suffixes"].get(env)
    if suffix is None:
        raise CloudError("missing environment suffix")
    plan = []
    for store, name in sorted(tables["Stores"].items(), key=lambda kv: kv[1]):
        kind, key = tables["StoreKinds"].get(store, ""), tables["StoreKeys"].get(store, "")
        if kind not in ERASURE_KINDS:
            raise CloudError("Environment.StoreKinds has no type for %s (standard, ordered or memory); "
                             "refusing partial erasure" % store)
        if not STORE_KEY.fullmatch(key):
            raise CloudError("Environment.StoreKeys has no key format with {UserId} for %s; refusing partial "
                             "erasure" % store)
        if len(name + suffix) > 50:
            raise CloudError("store name exceeds 50 characters")
        plan.append((name + suffix, key, kind))
    return plan


def erasure_stores(env):
    return [name for name, _, _ in erasure_plan(env)]


def erasure_entry_path(universe, store, key, kind="standard"):
    if kind == "ordered":
        return "/cloud/v2/universes/%s/ordered-data-stores/%s/scopes/global/entries/%s" % (
            universe, store, urllib.parse.quote(key, safe=""))
    query = urllib.parse.urlencode({"datastoreName": store, "scope": "global", "entryKey": key})
    return "/datastores/v1/universes/%s/standard-datastores/datastore/entries/entry?%s" % (universe, query)


def _entry_there(path):
    """False when the store has no entry under this key (404, or 204: erased before)."""
    try:
        status, _ = request("GET", path, return_status=True)
    except CloudError as err:
        if err.status == 404:
            return False
        raise
    return status != 204


def erase_user(user_id, request_id, env, dry_run=False, approved=False):
    universe = ops_target(env, approved)
    user_id = ops_user(user_id)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", request_id or ""):
        raise CloudError("request-id must be 1-128 letters, digits, dots, colons, underscores or hyphens")
    plan = erasure_plan(env)
    result = {"requestId": request_id, "userId": user_id, "environment": env,
              "universe": universe, "stores": [name for name, _, _ in plan], "result": "dry-run",
              "erased": [], "notFound": [],
              # a memory store has no erasure here: Roblox drops its items by themselves (45 days at most)
              "expires": [name for name, _, kind in plan if kind == "memory"]}
    if dry_run:
        return result
    os.makedirs(os.path.dirname(ERASURE_LOG), exist_ok=True)
    with open(ERASURE_LOG, "a", encoding="utf-8") as audit:
        result["result"] = "failed"
        try:
            for store, key, kind in plan:
                if kind == "memory":
                    continue
                path = erasure_entry_path(universe, store, key.replace("{UserId}", user_id), kind)
                if not _entry_there(path):
                    result["notFound"].append(store)
                    continue
                request("DELETE", path, approved=approved)
                if _entry_there(path):
                    raise CloudError("erasure read-back still returned an entry for " + store)
                result["erased"].append(store)
            # a store without an entry is not an erasure: the player never used it, or its key
            # format in StoreKeys is wrong. Only a full set says "deleted-and-verified".
            result["result"] = ("nothing-found" if not result["erased"] else
                                "partly-found" if result["notFound"] else "deleted-and-verified")
        except CloudError as err:
            if err.status is not None:
                raise CloudError("erasure HTTP %s; verify DataStore entry read/delete scopes and network access"
                                 % err.status, status=err.status) from None
            raise
        finally:
            result["time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            audit.write(json.dumps(result, sort_keys=True) + "\n")
            audit.flush()
            os.fsync(audit.fileno())
    return result


# ---- live switches (docs/runbooks/LIVE_SWITCHES.md). One DataStore key in the config store
# Config/Environment.ConfigStores.LiveConfig (exact name on LIVE, with the _test / _studio suffix on the TEST
# universe). The game's live-config service validates the same value; erase-user never sees this store.
LIVE_CONFIG_KEY = "Switches"
LIVE_CONFIG_VERSION = 1
LIVE_CONFIG_BANNER_MAX = 120
LIVE_CONFIG_ENVS = ("test", "studio", "live")
LIVE_CONFIG_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?::[A-Za-z][A-Za-z0-9_]*)?")


def live_config_target(env, approved=False):
    if env not in LIVE_CONFIG_ENVS:
        raise CloudError("environment must be test, studio or live")
    return ops_target("live" if env == "live" else "test", approved)


def config_store_name(env, logical="LiveConfig", source=None):
    if source is None:
        source = environment_source()
    source = re.sub(r"--[^\n]*", "", source)
    tables = {}
    for name in ("ConfigStores", "Suffixes"):
        match = re.search(r"\b" + name + r"\s*=\s*\{([^{}]*)\}", source)
        if not match:
            raise CloudError("cannot parse Environment." + name)
        body = match.group(1)
        rows = re.findall(r'([A-Za-z_][A-Za-z_0-9]*)\s*=\s*"([A-Za-z_0-9]+)"\s*,?', body)
        tables[name] = dict(rows)
    exact = tables["ConfigStores"].get(logical)
    if exact is None:
        raise CloudError("Environment.ConfigStores has no " + logical)
    suffix = "" if env == "live" else tables["Suffixes"].get(env)
    if suffix is None:
        raise CloudError("missing environment suffix")
    name = exact + suffix
    if len(name) > 50:
        raise CloudError("store name exceeds 50 characters")
    return name


def live_config_value(off=None, maintenance=False, banner=""):
    names = []
    for name in off or []:
        if not isinstance(name, str) or not LIVE_CONFIG_NAME.fullmatch(name):
            raise CloudError("switch name must look like Store, Hard or Item:<key> / Mutator:<key>: %r" % (name,))
        if name not in names:
            names.append(name)
    if not isinstance(maintenance, bool):
        raise CloudError("maintenance must be true or false")
    if not isinstance(banner, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in banner):
        raise CloudError("banner must be one line of printable text")
    banner = " ".join(banner.split())
    if len(banner) > LIVE_CONFIG_BANNER_MAX:
        raise CloudError("banner is longer than %d characters" % LIVE_CONFIG_BANNER_MAX)
    return {"version": LIVE_CONFIG_VERSION, "off": names, "maintenance": maintenance, "banner": banner}


def live_config_from_file(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or set(data) - {"version", "off", "maintenance", "banner"}:
        raise CloudError("live config file must be an object with version, off, maintenance, banner only")
    if data.get("version", LIVE_CONFIG_VERSION) != LIVE_CONFIG_VERSION:
        raise CloudError("live config version must be %d" % LIVE_CONFIG_VERSION)
    return live_config_value(data.get("off"), data.get("maintenance", False), data.get("banner", ""))


def live_config_path(env, approved=False, store=None):
    universe = live_config_target(env, approved)
    query = urllib.parse.urlencode({"datastoreName": store or config_store_name(env),
                                    "scope": "global", "entryKey": LIVE_CONFIG_KEY})
    return "/datastores/v1/universes/%s/standard-datastores/datastore/entries/entry?%s" % (universe, query)


def live_config_get(env, approved=False):
    path = live_config_path(env, approved)
    try:
        return {"environment": env, "store": config_store_name(env), "key": LIVE_CONFIG_KEY,
                "value": request("GET", path)}
    except CloudError as err:
        if err.status == 404:
            return {"environment": env, "store": config_store_name(env), "key": LIVE_CONFIG_KEY, "value": None}
        raise


def live_config_set(env, value, approved=False, dry_run=False):
    path = live_config_path(env, approved)
    body = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    result = {"environment": env, "store": config_store_name(env), "key": LIVE_CONFIG_KEY,
              "value": value, "result": "dry-run"}
    if dry_run:
        return result
    md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
    request("POST", path, body, {"Content-Type": "application/json", "content-md5": md5}, approved=approved)
    back = request("GET", path)
    if back != value:
        raise CloudError("live-config read-back differs from what was written")
    result["result"] = "written-and-verified"
    return result


# ---- bans: Open Cloud user restrictions. The player sees only this fixed line; the private reason goes to
# the audit log, never to the player.
BAN_DISPLAY_REASON_TEMPLATE = ("Your access to %s has been restricted by the moderation team. "
                               "If you think this is a mistake, please contact Roblox support.")


def ban_display_reason():
    return BAN_DISPLAY_REASON_TEMPLATE % game_name()


BAN_LOG = os.path.join(ROOT, "docs", "evidence", "ops", "ban_log.jsonl")
BAN_AUDIT_KEYS = ("action", "userId", "environment", "universe", "active", "durationSeconds",
                  "excludeAlts", "privateReason", "result", "time")


def restriction_path(universe, user_id=None, query=""):
    base = "/cloud/v2/universes/%s/user-restrictions" % universe
    return base + ("/" + user_id if user_id else "") + query


def _restriction_row(resp):
    gjr = resp.get("gameJoinRestriction") or {}
    return {"userId": str(resp.get("user", resp.get("path", ""))).split("/")[-1],
            "active": gjr.get("active") is True, "duration": gjr.get("duration"),
            "excludeAlts": gjr.get("excludeAltAccounts") is True}


def _ban_audit(row):
    row["time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.makedirs(os.path.dirname(BAN_LOG), exist_ok=True)
    with open(BAN_LOG, "a", encoding="utf-8") as audit:
        audit.write(json.dumps({k: row.get(k) for k in BAN_AUDIT_KEYS}, sort_keys=True) + "\n")
        audit.flush()
        os.fsync(audit.fileno())


def _set_restriction(action, user_id, env, approved, active, reason="", duration_days=None, exclude_alts=False):
    universe = ops_target(env, approved)
    user_id = ops_user(user_id)
    gjr = {"active": active}
    seconds = None
    if active:
        if not reason or not reason.strip() or len(reason) > 1000 or "\n" in reason or "\r" in reason:
            raise CloudError("a one-line private reason (1-1000 characters) is required")
        if duration_days is not None:
            if int(duration_days) < 1 or int(duration_days) > 3652:
                raise CloudError("duration-days must be 1-3652 (omit it for a permanent ban)")
            seconds = int(duration_days) * 86400
            gjr["duration"] = "%ds" % seconds
        gjr.update({"privateReason": reason.strip(), "displayReason": ban_display_reason(),
                    "excludeAltAccounts": bool(exclude_alts)})
    row = {"action": action, "userId": user_id, "environment": env, "universe": universe, "active": active,
           "durationSeconds": seconds, "excludeAlts": bool(exclude_alts) if active else None,
           "privateReason": reason.strip() if active else None, "result": "failed"}
    body = json.dumps({"gameJoinRestriction": gjr}).encode("utf-8")
    try:
        resp = request("PATCH", restriction_path(universe, user_id, "?updateMask=gameJoinRestriction"), body,
                       {"Content-Type": "application/json"}, approved=approved)
        if _restriction_row(resp)["active"] != active:
            raise CloudError("%s read-back disagrees: restriction active is not %s" % (action, active))
        row["result"] = "applied-and-verified"
    except CloudError as err:
        if err.status is not None:
            raise CloudError("%s HTTP %s; verify the user-restrictions read/write scope" % (action, err.status),
                             status=err.status) from None
        raise
    finally:
        _ban_audit(row)
    return row


def ban_user(user_id, reason, env, approved=False, duration_days=None, exclude_alts=False):
    return _set_restriction("ban", user_id, env, approved, True, reason, duration_days, exclude_alts)


def unban_user(user_id, env, approved=False):
    return _set_restriction("unban", user_id, env, approved, False)


def list_bans(env, approved=False, active_only=True):
    universe = ops_target(env, approved)
    rows, token = [], None
    for _ in range(50):
        q = "?maxPageSize=100" + ("&pageToken=" + urllib.parse.quote(token) if token else "")
        resp = request("GET", restriction_path(universe, None, q))
        rows += [_restriction_row(r) for r in resp.get("userRestrictions") or []]
        token = resp.get("nextPageToken")
        if not token:
            break
    return [r for r in rows if r["active"]] if active_only else rows


def out_json(obj):
    print(mask(json.dumps(obj, indent=2))[:4000])


def selftest():
    global _URLOPEN, _KEY
    results = []

    def check(label, cond):
        results.append(bool(cond))
        print(("PASS: " if cond else "FAIL: ") + label)

    class FakeResp:
        def __init__(self, status, payload):
            self.status, self._p = status, payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self._p).encode()

    tmp = tempfile.mkdtemp(prefix="roblox_cloud_selftest_")
    key_box = {"v": None}
    real_read_key_env = read_key_env
    globals()["read_key_env"] = lambda: key_box["v"]
    # fixed fake ids, so the selftest never depends on what game.toml holds
    real_game_ids, real_sync = game_ids, game_config.studio_sync
    fake_ids = {"test_universe": "2000000001", "test_place": "2000000002",
                "live_universe": "1000000001", "live_place": "1000000002"}
    globals()["game_ids"] = lambda: dict(fake_ids)
    game_config.studio_sync = lambda root=None: "rojo"
    real_pid, real_game_name = game_config.project_id, game_name
    game_config.project_id = lambda root=None: "selftest"
    globals()["game_name"] = lambda: "Selftest Game"
    fake = "FAKEKEY+/abc123=="
    real_log = LOG
    globals()["LOG"] = os.path.join(tmp, "cloud.log")
    # the fake builds land in the temp dir, never in the repo's tmp/
    real_builds = (TEST_BUILD, RELEASE_BUILD)
    globals()["TEST_BUILD"] = os.path.join(tmp, "test_place.rbxl")
    globals()["RELEASE_BUILD"] = os.path.join(tmp, "release_place.rbxl")

    def expect_err(fn, needle):
        try:
            fn()
        except CloudError as e:
            return needle in str(e)
        return False

    check("no key env var -> clean error naming the env var", expect_err(load_key, KEY_ENV + " is not set"))
    key_box["v"] = "PASTE_KEY_HERE"
    check("placeholder -> 'not filled in'", expect_err(load_key, "not filled in"))
    key_box["v"] = "\n"
    check("empty -> 'not filled in'", expect_err(load_key, "not filled in"))
    key_box["v"] = "two words"
    check("multi-token -> rejected", expect_err(load_key, "exactly the key"))
    key_box["v"] = fake + "\n"
    check("valid key loads", load_key() == fake)
    check("mask scrubs the key", mask("x " + fake + " y") == "x *** y")

    sent = []
    seq = [
        {"path": "operations/op1", "done": False},
        {"path": "operations/op1", "done": True, "response": {
            "path": "assets/777", "assetId": "777", "displayName": "T", "assetType": "Audio",
            "moderationResult": {"moderationState": "Reviewing"}, "state": "Active"}},
    ]

    def fake_open(req, timeout=0):
        sent.append(req)
        return FakeResp(200, seq.pop(0))

    _URLOPEN = fake_open
    ogg = os.path.join(tmp, "a.ogg")
    open(ogg, "wb").write(b"OggS-fake-bytes")
    res = upload(ogg, "T", "audio", user_id="123", interval=0)
    check("upload returns asset id + moderation", res["assetId"] == "777" and res["moderation"] == "Reviewing")
    first = sent[0]
    body = first.data
    check("POST /assets/v1/assets", first.get_method() == "POST" and first.full_url.endswith("/assets/v1/assets"))
    check("multipart has request + fileContent + file bytes",
          b'name="request"' in body and b'name="fileContent"' in body and b"OggS-fake-bytes" in body
          and b'"assetType": "Audio"' in body and b'"userId": "123"' in body)
    check("key sent only as x-api-key header", first.get_header("X-api-key") == fake and fake.encode() not in body)
    check("poll hits operations/op1", sent[1].full_url.endswith("/assets/v1/operations/op1"))

    def err_open(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(("denied " + fake).encode()))

    _URLOPEN = err_open
    try:
        request("GET", "/assets/v1/assets/1")
        msg = ""
    except CloudError as e:
        msg = str(e)
    check("HTTP error masked + permission hint", "403" in msg and fake not in msg and "permission" in msg)

    seq[:] = [{"path": "operations/op2", "done": True, "error": {"code": 3, "message": "bad " + fake}}]
    _URLOPEN = fake_open
    check("failed operation raises, masked", expect_err(lambda: poll("op2", interval=0), "operation failed")
          and fake not in json.dumps(seq))

    check("raw refuses DELETE", expect_err(lambda: raw("DELETE", "/x", None, False), "never DELETE"))
    check("raw refuses data stores", expect_err(lambda: raw("GET", "/cloud/v2/universes/1/data-stores", None, False), "refuses"))
    check("raw refuses secrets", expect_err(lambda: raw("GET", "/cloud/v2/universes/1/secrets", None, False), "refuses"))
    check("raw refuses live data stores", expect_err(lambda: raw("GET", "/cloud/v2/universes/1000000001/data-stores", None, False), "refuses"))
    check("raw refuses secrets even on TEST", expect_err(lambda: raw("GET", "/cloud/v2/universes/2000000001/secrets", None, False), "refuses"))
    check("raw refuses inventory", expect_err(lambda: raw("GET", "/cloud/v2/users/1/inventory-items", None, False), "refuses"))
    check("raw refuses a data-store path with no universe", expect_err(lambda: raw("GET", "/ordered-data-stores/v1/x", None, False), "refuses"))
    check("TEST universe: data stores, memory stores, luau execution allowed",
          not denied_path("/cloud/v2/universes/2000000001/data-stores")
          and not denied_path("/cloud/v2/universes/2000000001/memory-store/sorted-maps/m/items")
          and not denied_path("/cloud/v2/universes/2000000001/places/1/luau-execution-session-tasks"))
    refused = [("POST", "/universes/v1/1000000001/places/1000000002/versions?versionType=Published"),
               ("PATCH", "/cloud/v2/universes/1000000001?updateMask=visibility"),
               ("POST", "/cloud/v2/universes/1000000001:restartServers"),
               ("PATCH", "/cloud/v2/universes/1000000001/user-restrictions/5"),
               ("PATCH", "/cloud/v2/universes/%31000000001?updateMask=visibility"),
               ("POST", "/cloud/v2/universes/3000000001:restartServers"),
               ("POST", "/assets/v1/assets"), ("PATCH", "/x/v1/places/1000000002"),
               ("POST", "/cloud/v2/universes/2000000001/x?target=1000000001")]
    sent[:] = []
    for method, path in refused:
        check("raw: a write off TEST needs the owner: " + path,
              expect_err(lambda: raw(method, path, "{}", False), "needs --yes-owner-approved") and not sent)
    check("raw: LIVE named in the body needs the owner",
          expect_err(lambda: raw("POST", "/cloud/v2/universes/2000000001/x", '{"to": 1000000001}', False),
                     "needs --yes-owner-approved") and not sent)
    for path in ("/%64atastores/v1/universes/1000000001/standard-%64atastores",
                 "/cloud/v2/universes/2000000001/%73ecrets",
                 "/cloud/v2/universes/1000000001:x/data-stores",
                 "/universes/v1/1000000001/data-stores"):
        check("raw: an encoded or odd path is still refused: " + path,
              expect_err(lambda: raw("GET", path, None, True), "refuses") and not sent)
    for path in ("/cloud/v2/universes/2000000001/../1000000001", "/a//b", "/%2564atastores/x"):
        check("raw: a path that hides something is refused: " + path,
              expect_err(lambda: raw("GET", path, None, True), "not written plainly") and not sent)
    check("no command can write to LIVE without the owner",
          expect_err(lambda: request("PATCH", "/cloud/v2/universes/1000000001", b"{}"), "needs --yes-owner-approved")
          and not sent)
    seq[:] = [{}, {}]
    raw("POST", "/cloud/v2/universes/2000000001:restartServers", "{}", False)
    raw("PATCH", "/cloud/v2/universes/1000000001", "{}", True)
    check("raw: a write on TEST, and an approved one, are sent", len(sent) == 2)
    sent[:] = []
    check("raw gates passes without approval", expect_err(lambda: raw("POST", "/game-passes/v1/universes/1/game-passes", "{}", False), "needs --yes-owner-approved"))
    check("upload needs exactly one creator", expect_err(lambda: upload(ogg, "T", "audio"), "exactly one"))
    txt = os.path.join(tmp, "k.txt")
    open(txt, "w").write("x")
    check("unsupported ext rejected", expect_err(lambda: upload(txt, "T", "audio", user_id="1"), "unsupported"))
    check("animation refuses non-rbxm", expect_err(lambda: upload(ogg, "T", "animation", user_id="1"), "unsupported file type .ogg for animation"))
    rbxm = os.path.join(tmp, "clip.rbxm")
    open(rbxm, "wb").write(b"<roblox!fake-keyframes")
    sent[:] = []
    seq[:] = [{"path": "operations/op3", "done": False}, {"path": "operations/op3", "done": True, "response": {
        "path": "assets/888", "assetId": "888", "displayName": "Walk", "assetType": "Animation",
        "moderationResult": {"moderationState": "Approved"}, "state": "Active"}}]
    res = upload(rbxm, "Walk", "animation", user_id="123", interval=0)
    check("animation upload: assetType Animation + rbxm content type",
          res["assetId"] == "888" and b'"assetType": "Animation"' in sent[0].data and b"model/x-rbxm" in sent[0].data)

    # store items
    check("store create refuses without approval",
          expect_err(lambda: monet_create("product", 1, "X", "", 49), "needs --yes-owner-approved"))
    sent[:] = []
    seq[:] = [{"productId": 555, "name": "Tonic", "priceInformation": {"defaultPriceInRobux": 49}, "isForSale": False}]
    row = monet_create("product", 42, "Tonic", "desc", 49, approved=True)
    req0 = sent[0]
    check("product create: POST v2 path, off-sale by default, price in form",
          row["id"] == 555 and req0.get_method() == "POST"
          and req0.full_url.endswith("/developer-products/v2/universes/42/developer-products")
          and b'name="isForSale"\r\n\r\nfalse' in req0.data and b'name="price"\r\n\r\n49' in req0.data
          and fake.encode() not in req0.data)
    sent[:] = []
    seq[:] = [{"gamePasses": [{"gamePassId": 9, "name": "Title: A", "isForSale": False}], "nextPageToken": "t2"},
              {"gamePasses": [{"gamePassId": 10, "name": "Title: B", "isForSale": False}]}]
    rows = monet_list("pass", 42)
    check("pass list follows pageToken", [r["id"] for r in rows] == [9, 10]
          and sent[0].full_url.endswith("/game-passes/v1/universes/42/game-passes/creator")
          and "pageToken=t2" in sent[1].full_url)
    sent[:] = []
    seq[:] = [{"developerProducts": [{"productId": 7, "name": "Tonic"}]}, {"gamePasses": []},
              {"gamePassId": 11, "name": "Title: C", "priceInformation": {"defaultPriceInRobux": 99}}]
    out = monet_batch([{"key": "Boost_T", "kind": "product", "name": "Tonic", "price": 49},
                       {"key": "Title_C", "kind": "pass", "name": "Title: C", "price": 99}], 42, approved=True)
    check("batch skips an existing name, creates the rest",
          out["Boost_T"]["existed"] and out["Boost_T"]["id"] == 7 and out["Title_C"]["id"] == 11
          and not out["Title_C"]["existed"] and len(sent) == 3)
    sent[:] = []
    seq[:] = [{}, {"gamePassId": 11, "name": "Title: C", "isForSale": True}]
    check("store update refuses without approval",
          expect_err(lambda: monet_update("pass", 42, 11, for_sale=True), "needs --yes-owner-approved"))
    row = monet_update("pass", 42, 11, approved=True, for_sale=True)
    check("store update: PATCH only the given field, then re-read",
          sent[0].get_method() == "PATCH" and sent[0].full_url.endswith("/game-passes/v1/universes/42/game-passes/11")
          and b'name="isForSale"\r\n\r\ntrue' in sent[0].data and b'name="price"' not in sent[0].data
          and sent[1].full_url.endswith("/game-passes/11/creator") and row["forSale"])
    check("store update with nothing to change is refused",
          expect_err(lambda: monet_update("pass", 42, 11, approved=True), "nothing to change"))

    # TEST publish + Luau execution
    check("publish-test refuses a live universe",
          expect_err(lambda: publish_test(file=ogg, universe="1000000001"), "only the TEST experience"))
    check("luau-test refuses a live universe",
          expect_err(lambda: luau_test("print(1)", universe="1000000001"), "only the TEST experience"))
    place_file = os.path.join(tmp, "p.rbxl")
    open(place_file, "wb").write(b"<roblox!fake-place")
    sent[:] = []
    seq[:] = [{"versionNumber": 12}]
    r = publish_test(file=place_file)
    check("publish-test: Published version of the TEST place",
          r["versionNumber"] == 12 and sent[0].get_method() == "POST"
          and sent[0].full_url.endswith("/universes/v1/2000000001/places/2000000002/versions?versionType=Published")
          and sent[0].data == b"<roblox!fake-place")

    class Done:
        returncode = 1
        stdout = "error: bad project"
        stderr = ""
    from unittest.mock import patch
    with patch("os.path.isdir", return_value=True):
        check("publish-test: a failed rojo build is a clean error",
              expect_err(lambda: publish_test(run=lambda *a, **k: Done()), "rojo build failed"))

    calls = []

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_build(cmd, **kw):
        calls.append(list(cmd))
        if cmd[0] == "rojo":
            open(cmd[cmd.index("-o") + 1], "wb").write(b"<roblox!fake-built")
        return Ok()

    with patch("os.path.isdir", return_value=True):
        sent[:] = []
        seq[:] = [{"versionNumber": 13}]
        calls[:] = []
        r = publish_test(run=fake_build)
        check("publish-test (no flag): builds default.project.json into tmp/test_place.rbxl, no release check",
              calls == [["rojo", "build", "default.project.json", "-o", TEST_BUILD]]
              and r["versionNumber"] == 13 and os.path.basename(r["file"]) == "test_place.rbxl")
        sent[:] = []
        seq[:] = [{"versionNumber": 14}]
        calls[:] = []
        r = publish_test(run=fake_build, release=True)
        check("publish-test --release: builds release.project.json into tmp/release_place.rbxl, "
              "runs check_build on it, then publishes that file",
              calls == [["rojo", "build", "release.project.json", "-o", RELEASE_BUILD],
                        ["lune", "run", "tools/release/check_build.luau", RELEASE_BUILD]]
              and r["versionNumber"] == 14 and os.path.basename(r["file"]) == "release_place.rbxl"
              and sent[0].data == b"<roblox!fake-built")

        class BadCheck:
            returncode = 1
            stdout = "FAIL: stripped modules present"
            stderr = ""

        def fake_bad_check(cmd, **kw):
            if cmd[0] == "lune":
                return BadCheck()
            return fake_build(cmd, **kw)
        sent[:] = []
        check("publish-test --release: a failed build check publishes nothing",
              expect_err(lambda: publish_test(run=fake_bad_check, release=True), "release build check failed")
              and not sent)
    check("publish-test --release refuses --file",
          expect_err(lambda: publish_test(file=place_file, release=True), "do not combine"))
    tp = "universes/2000000001/places/2000000002/versions/12/luau-execution-sessions/s1/tasks/t1"
    sent[:] = []
    seq[:] = [{"path": tp, "state": "QUEUED"}, {"path": tp, "state": "PROCESSING"},
              {"path": tp, "state": "COMPLETE", "output": {"results": ["test", "PlayerProfile_test"]}},
              {"luauExecutionSessionTaskLogs": [{"messages": ["[Environment] test (test_game)"]}]}]
    r = luau_test("return 1", version=12, interval=0)
    check("luau-test: POST the task on the TEST place version, poll, read results + logs",
          r["state"] == "COMPLETE" and r["results"] == ["test", "PlayerProfile_test"]
          and r["logs"] == ["[Environment] test (test_game)"]
          and sent[0].full_url.endswith("/cloud/v2/universes/2000000001/places/2000000002/versions/12/"
                                        "luau-execution-session-tasks")
          and json.loads(sent[0].data) == {"script": "return 1"}
          and sent[1].full_url.endswith("/cloud/v2/" + tp) and sent[3].full_url.endswith(tp + "/logs"))

    real_erasure_log = ERASURE_LOG
    real_ban_log = BAN_LOG
    globals()["ERASURE_LOG"] = os.path.join(tmp, "erasure.jsonl")
    globals()["BAN_LOG"] = os.path.join(tmp, "bans.jsonl")
    sent[:] = []
    check("erase refuses LIVE without approval before HTTP",
          expect_err(lambda: erase_user("123", "r1", "live"), "--yes-owner-approved") and not sent)
    check("erase refuses unknown environment", expect_err(lambda: ops_target("other", True), "test or live"))
    check("erase refuses invalid user and request ids",
          expect_err(lambda: erase_user("../1", "r1", "test"), "positive safe integer")
          and expect_err(lambda: erase_user("123", "bad\nrequest", "test"), "request-id"))
    real_env_source = environment_source
    env_box = {"v": 'Stores = { PlayerProfile = "PlayerProfile", }, ConfigStores = { LiveConfig = "LiveConfig" }, '
                    'Suffixes = { test = "_test", studio = "_studio" }, '
                    'StoreKeys = { PlayerProfile = "player_{UserId}" }, StoreKinds = { PlayerProfile = "standard" }'}
    globals()["environment_source"] = lambda: env_box["v"]
    plan = erase_user("123", "dry1", "test", dry_run=True)
    check("erase dry-run reads config stores, makes no HTTP or audit writes",
          plan["stores"] == ["PlayerProfile_test"] and plan["result"] == "dry-run"
          and not sent and not os.path.exists(ERASURE_LOG))

    held = {}                                    # the entries a stand-in server holds, by path

    def erased_open(req, timeout=0):
        sent.append(req)
        path = req.full_url[len(HOST):]
        if path not in held:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        if req.get_method() == "DELETE":
            del held[path]
            return FakeResp(204, {})
        return FakeResp(200, {"Data": {"private": "never-log-this"}})
    profile = erasure_entry_path("2000000001", "PlayerProfile_test", "player_123")
    held[profile] = True
    check("a path that names TEST in the query only is not TEST",
          needs_owner("/x/v1/things?universeId=" + fake_ids["test_universe"])
          and denied_path("/cloud/v2/data-stores?universeId=" + fake_ids["test_universe"])
          and off_test("/cloud/v2/universes/2000000001/x?universeId=5")
          and expect_err(lambda: off_test("/cloud/v2/universes/me/x"), "not an id")
          and not off_test("/universes/v1/2000000001/places/2000000002/versions?versionType=Saved")
          and not off_test("/cloud/v2/universes/2000000001:restartServers"))

    _URLOPEN = erased_open
    erased = erase_user("123", "r1", "test")
    with open(ERASURE_LOG, encoding="utf-8") as fh:
        audit_rows = [json.loads(line) for line in fh]
    check("erase finds the player's own key, deletes it and reads it back absent",
          [r.get_method() for r in sent] == ["GET", "DELETE", "GET"] and not held
          and "datastoreName=PlayerProfile_test&scope=global&entryKey=player_123" in sent[1].full_url
          and erased["result"] == "deleted-and-verified" and erased["erased"] == ["PlayerProfile_test"])
    check("erase audit whitelist contains no profile data",
          len(audit_rows) == 1 and set(audit_rows[0]) == {
              "requestId", "userId", "environment", "universe", "stores", "result", "time",
              "erased", "notFound", "expires"})
    again = erase_user("123", "r1b", "test")
    check("erase that finds nothing says so, and never says deleted",
          again["result"] == "nothing-found" and again["notFound"] == ["PlayerProfile_test"]
          and not again["erased"])
    _URLOPEN = fake_open
    seq[:] = [{"Data": {}}, {}, {"Data": {"private": "never-log-this"}}]
    check("erase fails when read-back still exists",
          expect_err(lambda: erase_user("123", "r2", "test"), "still returned an entry"))
    _URLOPEN = err_open
    check("erase propagates permission failure", expect_err(lambda: erase_user("123", "r3", "test"), "HTTP 403"))
    with open(ERASURE_LOG, encoding="utf-8") as fh:
        audit_text = fh.read()
    check("failed erasures are audited without response bodies or key",
          audit_text.count('"result": "failed"') == 2 and "never-log-this" not in audit_text and fake not in audit_text)
    keys = 'StoreKeys = { One = "player_{UserId}", Two = "u/{UserId}" }, '
    kinds = 'StoreKinds = { One = "standard", Two = "ordered" }, '
    config = keys + kinds + 'Stores = { One = "One", Two = "Two", }, Suffixes = { test = "_test", studio = "_studio" }'
    env_box["v"] = config
    _URLOPEN = erased_open
    held.clear()
    held["/cloud/v2/universes/2000000001/ordered-data-stores/Two_test/scopes/global/entries/u%2F123"] = True
    sent[:] = []
    two = erase_user("123", "r4", "test")
    check("erase uses each store's own key format and type",
          two["erased"] == ["Two_test"] and two["notFound"] == ["One_test"] and not held
          and [r.get_method() for r in sent] == ["GET", "GET", "DELETE", "GET"])
    check("erase says deleted only when every store had the entry", two["result"] == "partly-found")
    env_box["v"] = "--[[ StoreKeys = { One = \"x\" } ]]\n" + config
    check("erase reads past a block comment", erasure_stores("test") == ["One_test", "Two_test"])
    env_box["v"] = config + "\n" + keys
    check("erase refuses a table that is there twice", expect_err(lambda: erasure_stores("test"), "2 times"))
    env_box["v"] = config.replace('Two = "ordered"', 'Two = "memory"')
    check("erase names the memory stores it leaves to expire",
          erase_user("123", "r5", "test")["expires"] == ["Two_test"])
    sent[:] = []
    for label, bad in (("no key format", config.replace(', Two = "u/{UserId}"', "")),
                       ("a key without {UserId}", config.replace("u/{UserId}", "u")),
                       ("no type", config.replace(', Two = "ordered"', "")),
                       ("an unknown type", config.replace('"ordered"', '"other"')),
                       ("no StoreKeys table", config.replace(keys, ""))):
        env_box["v"] = bad
        check("erase refuses " + label + " before HTTP",
              expect_err(lambda: erase_user("123", "r6", "test"), "Environment.StoreK") and not sent)
    _URLOPEN = fake_open
    env_box["v"] = config
    check("erase discovers every configured store and live has no suffix",
          erasure_stores("test") == ["One_test", "Two_test"]
          and erasure_stores("live") == ["One", "Two"])
    env_box["v"] = config.replace('Two = "Two"', 'Two = makeStore()')
    check("erase refuses unsupported config instead of skipping a store",
          expect_err(lambda: erasure_stores("test"), "refusing partial erasure"))

    # live switches: a config store is never erased; store names follow ConfigStores and the suffixes
    both = config + ', ConfigStores = { LiveConfig = "LiveConfig" }'
    env_box["v"] = both
    check("erase plan ignores a ConfigStores row",
          erasure_stores("test") == ["One_test", "Two_test"] and erasure_stores("live") == ["One", "Two"])
    check("live-config store names follow ConfigStores and the suffixes",
          config_store_name("test") == "LiveConfig_test" and config_store_name("studio") == "LiveConfig_studio"
          and config_store_name("live") == "LiveConfig"
          and config_store_name("test", source=both) == "LiveConfig_test"
          and expect_err(lambda: config_store_name("test", "Nope"), "has no Nope"))
    sent[:] = []
    check("live-config refuses LIVE without approval before HTTP",
          expect_err(lambda: live_config_get("live"), "--yes-owner-approved")
          and expect_err(lambda: live_config_set("live", live_config_value()), "--yes-owner-approved")
          and not sent)
    check("live-config refuses an unknown environment", expect_err(lambda: live_config_get("other"), "test, studio or live"))
    check("live-config refuses a bad switch name, maintenance, banner",
          expect_err(lambda: live_config_value(["../x"]), "switch name")
          and expect_err(lambda: live_config_value([], "yes"), "maintenance")
          and expect_err(lambda: live_config_value([], False, "a\nb"), "printable")
          and expect_err(lambda: live_config_value([], False, "x" * 121), "longer than"))
    store_box = {}

    def store_open(req, timeout=0):
        sent.append(req)
        if req.get_method() == "POST":
            store_box["v"] = req.data
            return FakeResp(200, {"version": "1", "deleted": False})
        if "v" not in store_box:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        return FakeResp(200, json.loads(store_box["v"]))

    _URLOPEN = store_open
    sample = {"version": 1, "off": ["Store", "Hard", "Item:SampleItem"], "maintenance": True,
              "banner": "Short maintenance at 18:00 UTC."}
    sample_path = os.path.join(tmp, "live_config_sample.json")
    with open(sample_path, "w", encoding="utf-8") as fh:
        json.dump(sample, fh)
    sent[:] = []
    check("live-config get on an empty store reports null", live_config_get("test")["value"] is None)
    sent[:] = []
    done = live_config_set("studio", live_config_from_file(sample_path))
    check("live-config set POSTs exactly the sample value to the studio config store, then reads it back",
          [r.get_method() for r in sent] == ["POST", "GET"] and json.loads(sent[0].data) == sample
          and "datastoreName=LiveConfig_studio&scope=global&entryKey=Switches" in sent[0].full_url
          and "/universes/2000000001/" in sent[0].full_url
          and sent[0].get_header("Content-md5") == base64.b64encode(hashlib.md5(sent[0].data).digest()).decode("ascii")
          and done["result"] == "written-and-verified")
    sent[:] = []
    live_config_set("live", live_config_value(["Store"]), approved=True)
    check("live-config set --env live (approved) targets the LIVE universe and the exact store name",
          "/universes/1000000001/" in sent[0].full_url and "datastoreName=LiveConfig&" in sent[0].full_url)
    sent[:] = []
    dry = live_config_set("test", live_config_value(["Hard"], True, "Back soon"), dry_run=True)
    check("live-config set --dry-run sends nothing",
          not sent and dry["result"] == "dry-run" and dry["store"] == "LiveConfig_test")
    check("live-config get returns the stored value",
          live_config_get("test")["value"] == live_config_value(["Store"]))

    def drift_open(req, timeout=0):
        if req.get_method() == "POST":
            return FakeResp(200, {})
        return FakeResp(200, {"version": 1, "off": [], "maintenance": False, "banner": ""})

    _URLOPEN = drift_open
    check("live-config set fails when the read-back differs",
          expect_err(lambda: live_config_set("test", live_config_value(["Store"])), "read-back differs"))
    _URLOPEN = err_open
    check("live-config propagates permission failure", expect_err(lambda: live_config_get("test"), "HTTP 403"))
    _URLOPEN = fake_open

    # bans: user-restrictions PATCH, mocked HTTP only
    sent[:] = []
    check("ban refuses LIVE without approval before HTTP",
          expect_err(lambda: ban_user("5", "spam", "live"), "--yes-owner-approved") and not sent
          and expect_err(lambda: unban_user("5", "live"), "--yes-owner-approved")
          and expect_err(lambda: list_bans("live"), "--yes-owner-approved"))
    check("ban needs a one-line private reason and a sane duration",
          expect_err(lambda: ban_user("5", "", "test"), "private reason")
          and expect_err(lambda: ban_user("5", "a\nb", "test"), "private reason")
          and expect_err(lambda: ban_user("5", "x", "test", duration_days=0), "duration-days")
          and not sent and not os.path.exists(BAN_LOG))

    def echo_open(req, timeout=0):
        sent.append(req)
        data = json.loads(req.data) if req.data else {}
        return FakeResp(200, {"path": "universes/2000000001/user-restrictions/5",
                              "gameJoinRestriction": data.get("gameJoinRestriction", {})})

    _URLOPEN = echo_open
    row = ban_user("5", "private: exploit report #7", "test", duration_days=2, exclude_alts=True)
    sent_body = json.loads(sent[0].data)["gameJoinRestriction"]
    check("ban: PATCH user-restrictions with duration seconds, fixed player-facing reason, read-back verified",
          sent[0].get_method() == "PATCH"
          and "/cloud/v2/universes/2000000001/user-restrictions/5?updateMask=gameJoinRestriction" in sent[0].full_url
          and sent_body["active"] is True and sent_body["duration"] == "172800s"
          and sent_body["displayReason"] == ban_display_reason() and "exploit" not in sent_body["displayReason"]
          and sent_body["privateReason"] == "private: exploit report #7" and sent_body["excludeAltAccounts"] is True
          and row["result"] == "applied-and-verified")
    sent[:] = []
    ban_user("6", "permanent", "test")
    check("ban without duration is permanent (no duration field)",
          "duration" not in json.loads(sent[0].data)["gameJoinRestriction"])
    sent[:] = []
    unban_user("5", "test")
    check("unban: PATCH active false",
          json.loads(sent[0].data) == {"gameJoinRestriction": {"active": False}} and sent[0].get_method() == "PATCH")
    seq[:] = [{"userRestrictions": [
        {"path": "universes/1/user-restrictions/5", "user": "users/5", "gameJoinRestriction": {"active": True}},
        {"path": "universes/1/user-restrictions/6", "user": "users/6", "gameJoinRestriction": {"active": False}}],
        "nextPageToken": "n"},
        {"userRestrictions": [{"path": "universes/1/user-restrictions/7", "gameJoinRestriction": {"active": True}}]}]
    _URLOPEN = fake_open
    sent[:] = []
    listed = list_bans("test")
    check("bans lists active restrictions across pages",
          [r["userId"] for r in listed] == ["5", "7"] and "pageToken=n" in sent[1].full_url)
    seq[:] = [{"gameJoinRestriction": {"active": False}}]
    check("ban fails when read-back is not active", expect_err(lambda: ban_user("5", "x", "test"), "read-back"))
    _URLOPEN = err_open
    check("ban propagates permission failure", expect_err(lambda: ban_user("5", "x", "test"), "HTTP 403"))
    with open(BAN_LOG, encoding="utf-8") as fh:
        ban_rows = [json.loads(line) for line in fh]
    check("ban audit rows hold only whitelisted keys, include private reason, and mark failures",
          all(set(r) == set(BAN_AUDIT_KEYS) for r in ban_rows)
          and ban_rows[0]["privateReason"] == "private: exploit report #7"
          and [r["result"] for r in ban_rows][-2:] == ["failed", "failed"]
          and fake not in json.dumps(ban_rows))
    check("never-publish guard: the LIVE universe or LIVE place needs the owner flag, Saved or not",
          expect_err(lambda: publish(fake_ids["live_universe"], "5", place_file), "--yes-owner-approved")
          and expect_err(lambda: publish("5", fake_ids["live_place"], place_file), "--yes-owner-approved")
          and expect_err(lambda: publish("5", "6", place_file), "not the TEST experience")
          and expect_err(lambda: publish("5", "6", place_file, published=True), "--yes-owner-approved"))
    _URLOPEN = fake_open
    sent[:] = []
    seq[:] = [{"versionNumber": 3}]
    publish(fake_ids["test_universe"], "6", place_file)
    check("a Saved publish on TEST needs no flag",
          sent[0].full_url.endswith("/universes/v1/2000000001/places/6/versions?versionType=Saved"))
    globals()["game_ids"] = lambda: {"test_universe": "", "test_place": "", "live_universe": "", "live_place": ""}
    check("ids still 0 in game.toml -> clean errors",
          expect_err(lambda: publish_test(file=place_file), "no TEST universe id yet")
          and expect_err(lambda: ops_target("live", True), "no LIVE universe id yet"))
    globals()["game_ids"] = lambda: dict(fake_ids)
    game_config.studio_sync = lambda root=None: "mcp_push"
    check("a game without Rojo is told to pass --file", expect_err(lambda: publish_test(), "pass --file"))
    globals()["BAN_LOG"] = real_ban_log
    globals()["ERASURE_LOG"] = real_erasure_log
    globals()["environment_source"] = real_env_source
    globals()["game_ids"] = real_game_ids
    game_config.studio_sync = real_sync
    game_config.project_id = real_pid
    globals()["game_name"] = real_game_name
    _URLOPEN = urllib.request.urlopen
    _KEY = None
    globals()["LOG"] = real_log
    globals()["TEST_BUILD"], globals()["RELEASE_BUILD"] = real_builds
    globals()["read_key_env"] = real_read_key_env
    ok = all(results)
    print("ROBLOX_CLOUD SELFTEST " + ("PASS" if ok else "FAIL") + " (%d/%d)" % (sum(results), len(results)))
    return 0 if ok else 1


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    p = sub.add_parser("upload")
    p.add_argument("--file", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--type", required=True, choices=sorted(TYPES))
    p.add_argument("--user-id")
    p.add_argument("--group-id")
    p.add_argument("--description", default="")
    p = sub.add_parser("upload-batch")
    p.add_argument("--manifest", required=True)
    p.add_argument("--user-id")
    p.add_argument("--group-id")
    p.add_argument("--out")
    p = sub.add_parser("status")
    p.add_argument("--operation", required=True)
    p = sub.add_parser("asset")
    p.add_argument("--id", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--universe", required=True)
    p.add_argument("--place", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--published", action="store_true")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("store-list")
    p.add_argument("--universe", required=True)
    p = sub.add_parser("store-get")
    p.add_argument("--universe", required=True)
    p.add_argument("--kind", required=True, choices=sorted(MONET))
    p.add_argument("--id", required=True)
    p = sub.add_parser("store-update")
    p.add_argument("--universe", required=True)
    p.add_argument("--kind", required=True, choices=sorted(MONET))
    p.add_argument("--id", required=True)
    p.add_argument("--name")
    p.add_argument("--description")
    p.add_argument("--price", type=int)
    p.add_argument("--on-sale", dest="for_sale", action="store_true", default=None)
    p.add_argument("--off-sale", dest="for_sale", action="store_false")
    p.add_argument("--icon")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("store-batch")
    p.add_argument("--universe", required=True)
    p.add_argument("--manifest", required=True)
    p.add_argument("--out")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("publish-test")
    p.add_argument("--file")
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--release", action="store_true",
                   help="build release.project.json (no test or dev code), run tools/release/check_build.luau, "
                        "then publish")
    p = sub.add_parser("luau-test")
    p.add_argument("--code")
    p.add_argument("--code-file")
    p.add_argument("--version", type=int)
    p.add_argument("--timeout", type=int, default=300)
    p = sub.add_parser("erase-user")
    p.add_argument("--user-id", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--env", required=True, choices=sorted(OPS_ENVS))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("ban")
    p.add_argument("--user-id", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--duration-days", type=int)
    p.add_argument("--exclude-alts", choices=("true", "false"), default="false")
    p.add_argument("--env", required=True, choices=sorted(OPS_ENVS))
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("unban")
    p.add_argument("--user-id", required=True)
    p.add_argument("--env", required=True, choices=sorted(OPS_ENVS))
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("bans")
    p.add_argument("--env", required=True, choices=sorted(OPS_ENVS))
    p.add_argument("--all", action="store_true")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("live-config")
    p.add_argument("action", choices=("get", "set"))
    p.add_argument("--env", required=True, choices=LIVE_CONFIG_ENVS)
    p.add_argument("--file")
    p.add_argument("--off", default="")
    p.add_argument("--maintenance", choices=("on", "off"), default="off")
    p.add_argument("--banner", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes-owner-approved", action="store_true")
    p = sub.add_parser("raw")
    p.add_argument("--method", required=True)
    p.add_argument("--path", required=True)
    p.add_argument("--json")
    p.add_argument("--json-file")
    p.add_argument("--yes-owner-approved", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "selftest":
            return selftest()
        if a.cmd == "upload":
            r = upload(a.file, a.name, a.type, a.user_id, a.group_id, a.description)
            print("ASSET name=%s id=%s moderation=%s state=%s" % (r["displayName"], r["assetId"], r["moderation"], r["state"]))
        elif a.cmd == "upload-batch":
            with open(a.manifest, "r", encoding="utf-8") as fh:
                items = json.load(fh)
            done = {}
            for it in items:
                r = upload(it["file"], it["name"], it["type"], a.user_id, a.group_id, it.get("description", ""))
                done[it["name"]] = r
                print("ASSET name=%s id=%s moderation=%s state=%s" % (it["name"], r["assetId"], r["moderation"], r["state"]))
            if a.out:
                prev = {}
                if os.path.isfile(a.out):
                    with open(a.out, "r", encoding="utf-8") as fh:
                        prev = json.load(fh)
                prev.update(done)
                with open(a.out, "w", encoding="utf-8") as fh:
                    json.dump(prev, fh, indent=2)
        elif a.cmd == "status":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", a.operation):
                raise CloudError("--operation is the id the upload printed (letters, digits, - and _)")
            op = request("GET", "/assets/v1/operations/" + a.operation)
            out_json(summarize(op.get("response") or {}) if op.get("done") else {"done": False})
        elif a.cmd == "asset":
            if not re.fullmatch(r"[0-9]{1,20}", a.id):
                raise CloudError("--id is a number")
            out_json(request("GET", "/assets/v1/assets/%s?readMask=displayName,assetType,state,moderationResult" % a.id))
        elif a.cmd == "publish":
            out_json(publish(a.universe, a.place, a.file, a.published, a.yes_owner_approved))
        elif a.cmd == "publish-test":
            r = publish_test(a.file, build=not a.no_build, release=a.release)
            print("PUBLISHED_TEST universe=%s place=%s version=%s file=%s"
                  % (r["universe"], r["place"], r["versionNumber"], r["file"]))
        elif a.cmd == "luau-test":
            code = a.code
            if a.code_file:
                with open(a.code_file, "r", encoding="utf-8") as fh:
                    code = fh.read()
            r = luau_test(code or "", a.version, timeout=a.timeout)
            for ln in r["logs"]:
                print("LOG " + ln)
            print("LUAU_TEST state=%s results=%s%s" % (
                r["state"], json.dumps(r["results"]),
                (" error=" + mask(json.dumps(r["error"]))) if r["error"] else ""))
            if r["state"] != "COMPLETE":
                return 1
        elif a.cmd == "store-list":
            for k in MONET:
                for r in monet_list(k, a.universe):
                    print("STORE %s id=%s name=%s price=%s forSale=%s" % (k, r["id"], r["name"], r["price"], r["forSale"]))
        elif a.cmd == "store-get":
            out_json(monet_get(a.kind, a.universe, a.id))
        elif a.cmd == "store-update":
            out_json(monet_update(a.kind, a.universe, a.id, a.yes_owner_approved, name=a.name,
                                  description=a.description, price=a.price, for_sale=a.for_sale, icon=a.icon))
        elif a.cmd == "store-batch":
            with open(a.manifest, "r", encoding="utf-8") as fh:
                items = json.load(fh)
            done = monet_batch(items, a.universe, a.yes_owner_approved)
            if a.out:
                with open(a.out, "w", encoding="utf-8") as fh:
                    json.dump(done, fh, indent=2)
        elif a.cmd == "erase-user":
            out_json(erase_user(a.user_id, a.request_id, a.env, a.dry_run, a.yes_owner_approved))
        elif a.cmd == "ban":
            out_json(ban_user(a.user_id, a.reason, a.env, a.yes_owner_approved, a.duration_days,
                              a.exclude_alts == "true"))
        elif a.cmd == "unban":
            out_json(unban_user(a.user_id, a.env, a.yes_owner_approved))
        elif a.cmd == "bans":
            out_json(list_bans(a.env, a.yes_owner_approved, not a.all))
        elif a.cmd == "live-config":
            if a.action == "get":
                out_json(live_config_get(a.env, a.yes_owner_approved))
            else:
                if a.file:
                    value = live_config_from_file(a.file)
                else:
                    names = [n.strip() for n in a.off.split(",") if n.strip()]
                    value = live_config_value(names, a.maintenance == "on", a.banner)
                out_json(live_config_set(a.env, value, a.yes_owner_approved, a.dry_run))
        elif a.cmd == "raw":
            body = a.json
            if a.json_file:
                with open(a.json_file, "r", encoding="utf-8") as fh:
                    body = fh.read()
            out_json(raw(a.method, a.path, body, a.yes_owner_approved))
        return 0
    except CloudError as err:
        print("ERROR: " + mask(str(err)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
