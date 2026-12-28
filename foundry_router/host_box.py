"""What the script on the router's machine measured (v0.181.411, install/router-storage.sh).

The router runs in a container and sees neither Docker nor the other containers. The script runs outside, as
root, once a day; it opens no file in the router's data folder. It runs this in the container, as the router's
own user:

    python -m foundry_router.host_box put      standard input -> /data/host-storage/sizes.txt
    python -m foundry_router.host_box gone     the script was taken away: forget what it said
    python -m foundry_router.host_box wanted   may it remove Meridian's old pictures: `pictures on|off <days>`

The lines are fields with a tab between them, and the last one is `done`: a report that was cut off is not taken.

    version 1 | at <seconds>
    disk <what> <path> <total KB> <free KB>            what = root, docker
    docker <kind> <size as Docker writes it>           Images, Containers, Local Volumes, Build Cache
    container <name> <size as Docker writes it>        what a container wrote inside itself
    folder <container> <path> <KB>                     a folder of it that lies outside
    inside <container> <path> <KB>                     a folder in what it wrote: a part of `container`
    pictures <on|off> <days>                           what `wanted` answered (v0.181.414)
    picture <container> <session> <files> <bytes> <time of the oldest>    pictures older than that
    picturesum <container> <sessions> <files> <bytes>  all of them; `picture` names the 40 largest
    picturelink <container> <session>                  left alone, for it is a link
    cleaned <container> <files> <bytes>                removed in this run
    error <what> <why>                                 could not be measured; shown as that, never as 0
    done

Nothing in it is believed for more than showing it and comparing it with a limit."""
from __future__ import annotations

import os
import json
import re
import sys
import time
from pathlib import Path
from typing import Optional

from .update_box import _read, _write

HELPER = 2                     # the script this router expects
CAP = 60_000
OLD_S = 48 * 3600
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([kKMGTP]?)(i?)B")
_POW = {"": 0, "k": 1, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5}
WORDS = {"Images": ("docker/images", "Docker images"), "Build Cache": ("docker/build-cache", "Docker's build cache"),
         "Local Volumes": ("docker/volumes", "Docker volumes"),
         "Containers": ("docker/containers", "Files written inside the containers")}


def folder(data: Path) -> Path:
    f = Path(data) / "host-storage"
    if f.is_symlink():
        f.unlink()
    f.mkdir(mode=0o700, parents=True, exist_ok=True)
    return f


def size(text: str) -> Optional[int]:
    """Docker's own way of writing a size ("13.5GB", "0B", "13.5GB (virtual 14.2GB)")."""
    m = _SIZE.match(text.strip())
    if not m:
        return None
    return int(float(m[1]) * (1024 if m[3] else 1000) ** _POW[m[2]])


def _word(v: str, n: int) -> str:
    return "".join(c for c in v if c.isprintable())[:n]


def _key(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9._/-]+", "-", "/".join(p.strip("/") for p in parts))[:100]


def parse(text: str) -> Optional[dict]:
    """{at, helper, disks, items, errors}, or None when it is not a whole report."""
    lines = [x.split("\t") for x in text.splitlines() if x.strip()]
    if not lines or lines[-1] != ["done"]:
        return None
    out: dict = {"at": None, "helper": 0, "disks": [], "items": [], "errors": [], "pictures": None, "cleaned": None}
    pics: dict = {"rows": [], "links": 0, "sum": None, "cleaned": None}
    seen: set = set()

    def item(key: str, label: str, n: Optional[int], part: bool = False) -> None:
        if key in seen or len(out["items"]) + len(out["errors"]) >= 120:
            return
        seen.add(key)
        if n is None:
            out["errors"].append({"key": key, "label": label, "error": "the answer could not be read"})
        else:
            out["items"].append({"key": key, "label": label, "bytes": n, **({"part": True} if part else {})})

    def num(v: str) -> Optional[int]:
        return int(v) if re.fullmatch(r"\d{1,15}", v) else None

    def kb(v: str) -> Optional[int]:
        return int(v) * 1024 if num(v) is not None else None

    for f in lines[:-1]:
        k, a = f[0], [_word(x, 200) for x in f[1:]]
        if k == "version" and len(a) == 1 and a[0].isdigit():
            out["helper"] = int(a[0][:6])
        elif k == "at" and len(a) == 1 and re.fullmatch(r"\d{9,11}", a[0]):
            out["at"] = float(a[0])
        elif k == "disk" and len(a) == 4 and kb(a[2]) and kb(a[3]) is not None:
            out["disks"].append({"what": a[0], "path": a[1], "total": kb(a[2]), "free": kb(a[3])})
        elif k == "docker" and len(a) == 2 and a[0] in WORDS:
            item(*WORDS[a[0]], size(a[1]))
        elif k == "container" and len(a) == 2:
            item(_key("container", a[0]), f"Container {a[0]}: files written inside it", size(a[1]), True)
        elif k == "folder" and len(a) == 3:
            item(_key("folder", a[0], a[1]), f"Container {a[0]}: its folder {a[1]}", kb(a[2]))
        elif k == "inside" and len(a) == 3:
            item(_key("inside", a[0], a[1]), f"Container {a[0]}: {a[1]}", kb(a[2]), True)
        elif k == "pictures" and len(a) == 2 and a[0] in ("on", "off") and num(a[1]):
            out["pictures"] = {"on": a[0] == "on", "days": num(a[1]), **pics}
        elif k == "picture" and len(a) == 5 and None not in map(num, a[2:]) and len(pics["rows"]) < 40:
            pics["rows"].append({"name": a[1][:80], "files": num(a[2]), "bytes": num(a[3]), "at": float(a[4])})
        elif k == "picturesum" and len(a) == 4 and None not in map(num, a[1:]):
            pics["sum"] = {"sessions": num(a[1]), "files": num(a[2]), "bytes": num(a[3])}
        elif k == "picturelink" and len(a) == 2:
            pics["links"] += 1
        elif k == "cleaned" and len(a) == 3 and None not in map(num, a[1:]):
            out["cleaned"] = pics["cleaned"] = {"n": num(a[1]), "bytes": num(a[2])}
        elif k == "error" and len(a) == 2 and len(out["errors"]) < 40:
            key = _key("error", a[0])
            if key not in seen:
                seen.add(key)
                out["errors"].append({"key": key, "label": a[0][:120], "error": a[1] or "no reason given"})
    if out["pictures"]:
        out["pictures"].update(pics)
    return out if out["at"] else None


def put(data: Path, raw: bytes) -> bool:
    text = raw.decode("utf-8", "replace")
    got = parse(text) if len(raw) <= CAP else None
    if got is None:
        return False
    did = got["cleaned"]
    if did and did["n"]:                         # kept apart: the next report writes over this one
        _write(folder(data) / "removed.json", json.dumps([*removals(data), {"at": got["at"], **did}][-50:]).encode())
    _write(folder(data) / "sizes.txt", text.encode())
    return True


def removals(data: Path) -> list:
    """What the script removed, one entry for each run that did: [{at, n, bytes}]."""
    f = Path(data) / "host-storage"
    try:
        got = [] if f.is_symlink() else json.loads(_read(f / "removed.json", CAP) or b"[]")
    except ValueError:
        return []
    return [{"at": float(x["at"]), "n": int(x["n"]), "bytes": int(x["bytes"])} for x in got if isinstance(x, dict)
            and all(type(x.get(k)) in (int, float) and 0 <= x[k] < 1e16 for k in ("at", "n", "bytes"))] if isinstance(got, list) else []


def wanted(config: Path) -> str:
    """What the page is set to, read from the configuration itself. Nothing in it = off."""
    import yaml

    from .config import StorageConfig
    raw = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    s = StorageConfig.model_validate(raw.get("storage") or {})
    return f"pictures {'on' if s.clean_meridian_images else 'off'} {s.meridian_images_days}"


def gone(data: Path) -> None:
    (folder(data) / "sizes.txt").unlink(missing_ok=True)


def status(data: Path, now: Optional[float] = None) -> dict:
    """state: none (not set up, or nothing readable), ok, old."""
    now = time.time() if now is None else now
    f = Path(data) / "host-storage"
    got = None
    if not f.is_symlink():
        got = parse(_read(f / "sizes.txt", CAP).decode("utf-8", "replace"))
    if got is None:
        return {"state": "none", "at": None, "helper": 0, "old_helper": False, "disks": [], "items": [], "errors": [],
                "pictures": None, "cleaned": None}
    got["at"] = min(got["at"], now)
    for i in got["items"]:
        i["at"] = got["at"]
    got["old_helper"] = got["helper"] < HELPER
    got["state"] = "old" if now - got["at"] > OLD_S else "ok"
    return got


def main(argv: Optional[list] = None, data: Optional[str] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    d = Path(data or os.environ.get("FOUNDRY_DATA_DIR") or "/data")
    if args == ["put"]:
        return 0 if put(d, sys.stdin.buffer.read(CAP + 1)) else 1
    if args == ["gone"]:
        gone(d)
        return 0
    if args == ["wanted"]:
        from .config import config_path
        try:
            print(wanted(config_path()))
        except Exception as e:                                   # noqa: BLE001  (never its text: it may quote the file)
            print(f"the configuration could not be read: {type(e).__name__}", file=sys.stderr)
            return 1
        return 0
    if args == ["check"]:                        # is this router new enough for the script?
        print(HELPER)
        return 0
    print("usage: host_box put | gone | check | wanted", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
