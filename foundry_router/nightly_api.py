"""The nightly backups on Logs -> Data, and the door a PC's coordinator sends its database through (nightly.py).

What sets something, removes something or brings old settings back needs the owner, like a restore does
(backup.restore_backup): an admin who signed in, or the admin key typed again. Chats and tools are refused."""
from __future__ import annotations

import asyncio
import re
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from . import backup as B
from . import nightly as N
from . import project_limits as PL
from .secret_store import SecretStoreError

router = APIRouter()
A = "/admin/api/backup/nightly"
SETTABLE = ("enabled", "target_type", "target_dir", "smb_server", "smb_share", "smb_path", "smb_user", "at_hour", "keep_days",
            "keep_weeks", "keep_months", "coordinator", "check_days", "alert_days")


def _svc(request: Request):
    return request.app.state.services


def _no(text: str, code: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": {"message": text, "code": code}}, status_code=status, headers={"Cache-Control": "no-store"})


def _owner_only(svc):
    from .usage_stop import the_owner, who_may
    who = who_may(svc.config_store.config)
    if who["code"] != "protect_first" and not the_owner():
        return JSONResponse({"error": f"the router's backups: {who['need']}", "code": who["code"]}, status_code=403)
    return None


def _who() -> str:
    from . import client_auth
    from .usage_stop import the_owner
    return the_owner() or str(client_auth.current().get("client_id") or "anonymous")


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        b = None
    return b if isinstance(b, dict) else {}


ASIDE_S, ASIDE = 60, 4


async def _aside(svc, fn, *a, **k):
    """fn, which looks at the target, on a thread of its own and for a minute at the most: a share that hangs must not
    use up the threads the whole router works with."""
    alive = N._box(svc).setdefault("aside", [])
    alive[:] = [t for t in alive if t.is_alive()]
    if len(alive) >= ASIDE:
        raise N.Waits("away", "the target does not answer: earlier looks at it still wait. Try again in some minutes")
    loop, done = asyncio.get_running_loop(), asyncio.Event()
    got: dict = {}

    def go():
        try:
            got["out"] = fn(*a, **k)
        except BaseException as e:                               # noqa: BLE001 (raised below)
            got["error"] = e
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:
            pass                                     # (the router stopped meanwhile)
    t = threading.Thread(target=go, name="foundry-backup-look", daemon=True)
    alive.append(t)
    t.start()
    try:
        await asyncio.wait_for(done.wait(), ASIDE_S)
    except asyncio.TimeoutError:
        raise N.Waits("away", f"the target did not answer within {ASIDE_S} seconds") from None
    if "error" in got:
        raise got["error"]
    return got["out"]


async def _try(svc, fn, *a, aside: bool = False, **k):
    """fn on a thread; what it says when it cannot, without a password in it."""
    try:
        out = await (_aside(svc, fn, *a, **k) if aside else asyncio.to_thread(fn, *a, **k))
    except N.Waits as e:
        return _no(N.text_of(svc, e), e.code, 409)
    except (B.BackupError, SecretStoreError) as e:
        return _no(N.text_of(svc, e), e.code, e.status)
    except OSError as e:
        return _no(N.text_of(svc, e), "target", 502)
    return {"ok": True, **(out if isinstance(out, dict) else {})}


@router.get(A)
async def nightly_view(request: Request):
    return await asyncio.to_thread(N.view, _svc(request))


@router.post(A + "/settings")
async def nightly_settings(request: Request):
    """Any of the `backups` settings."""
    from .config import BackupsConfig
    from .errors import describe_exception
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    body = await _body(request)
    if not body or any(k not in SETTABLE for k in body):
        return _no("only these can be set: " + ", ".join(SETTABLE), "unknown")

    def go():
        old = svc.config_store.config.backups
        new = BackupsConfig.model_validate({**old.model_dump(), **body})
        if new.enabled and not old.enabled and not N.has_secret(svc, N.PASSWORD):
            raise N.Waits("no_password", "set the backup password first")
        svc.config_store.save(lambda raw: raw.__setitem__("backups", new.model_dump()))

        def note(s):
            s["agreed"] = {k: getattr(new, k) for k in ("keep_days", "keep_weeks", "keep_months")}
            if s.get("share_for") and s["share_for"] != new.smb_server:
                s.pop("share_for")
                return True
        if N.change(svc, note) and N.has_secret(svc, N.SHARE_PASSWORD):
            svc.secret_store.delete(N.ROUTER_GROUP, N.SHARE_PASSWORD)      # it was for the other server
        changed = [k for k in SETTABLE if getattr(new, k) != getattr(old, k)]
        if changed:
            svc.db.log_event("info", "backup", f"{_who()} changed the nightly backup's settings: {', '.join(changed)}")
        N._box(svc)["again"] = 0.0
        return {"settings": new.model_dump()}
    try:
        return await _try(svc, go)
    except ValueError as e:
        return _no(describe_exception(e), "invalid")


@router.post(A + "/password")
async def nightly_password(request: Request):
    """{password, again} or {share_password}: into the secret store, never shown again."""
    from .secrets_api import _need_transport
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    try:
        _need_transport(request)
    except SecretStoreError as e:
        return _no(str(e), e.code, e.status)
    body = await _body(request)
    if svc.secret_store.state() != "unlocked":
        return _no("the secret store is not open: set it up or unlock it on Access → Secrets first", "locked", 409)
    if "share_password" in body:
        pw, server = body["share_password"], svc.config_store.config.backups.smb_server
        if not isinstance(pw, str) or not pw:
            return _no("type the share's password", "empty")
        if not server:
            return _no("save the server's address first", "no_target")

        def share():
            svc.secret_store.define(N.ROUTER_GROUP, N.SHARE_PASSWORD, "", "The sign-in of the share for the nightly backups")
            svc.secret_store.set_value(N.ROUTER_GROUP, N.SHARE_PASSWORD, pw, _who())
            N.change(svc, lambda s: s.update(share_for=server))
            N._box(svc)["again"] = 0.0
        return await _try(svc, share)
    pw = body.get("password")
    if not isinstance(pw, str) or len(pw) < B.MIN_PASSPHRASE or pw != pw.strip():
        return _no(f"at least {B.MIN_PASSPHRASE} characters, no blank at either end", "weak_passphrase")
    if body.get("again") != pw:
        return _no("the two are not the same: type it twice, from the paper", "not_twice")

    def put():
        out = N.set_password(svc, pw, _who())
        svc.db.log_event("info", "backup", f"{_who()} set the password of the nightly backups")
        return out
    return await _try(svc, put)


async def password_of_the_store(request: Request, value):
    """The password set on Access -> Secrets: the same as on the card, with the same people who may."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    pw = value.rstrip("\r\n") if isinstance(value, str) else ""
    if len(pw) < B.MIN_PASSPHRASE or pw != pw.strip():
        return _no(f"at least {B.MIN_PASSPHRASE} characters, no blank at either end", "weak_passphrase")

    def put():
        out = N.set_password(svc, pw, _who())
        if out["same"]:
            return {"note": "It is the password the backups have already."}
        svc.db.log_event("info", "backup", f"{_who()} set the password of the nightly backups on Access → Secrets")
        return {"note": "Saved. The earlier password is kept for the files it opens. Write the new one on paper, and after the next "
                        "backup press Check my paper on Logs → Data."}
    return await _try(svc, put)


@router.post(A + "/paper")
async def nightly_paper(request: Request):
    """{password}: does it open the newest file on the target? Used for this look and kept nowhere."""
    from .secrets_api import _need_transport
    svc = _svc(request)
    try:
        _need_transport(request)
    except SecretStoreError as e:
        return _no(str(e), e.code, e.status)
    pw = (await _body(request)).get("password")
    if not isinstance(pw, str) or not pw:
        return _no("type the password from the paper", "empty")
    try:
        return {"ok": True, **await _aside(svc, N.check_paper, svc, pw)}
    except (N.Waits, B.BackupError, OSError) as e:
        code = getattr(e, "code", "target")
        text = "that does not open the newest backup: what you typed is not its password" if code == "wrong_passphrase" \
            else N.text_of(svc, e, {"typed": pw})
        return _no(text, code, 400 if code == "wrong_passphrase" else 409)


@router.post(A + "/target")
async def nightly_target(request: Request):
    """{do: "try"} writes a small file there and removes it; {do: "use", beside?} makes this router's folder."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    b = await _body(request)
    if b.get("do") == "use":
        return await _try(svc, N.use_target, svc, beside=b.get("beside") is True, aside=True)
    return await _try(svc, N.try_target, svc, aside=True)


@router.post(A + "/run")
async def nightly_run(request: Request):
    """{job: "night" | "check"}: now, in the background. The page asks how it goes."""
    svc = _svc(request)
    job = (await _body(request)).get("job") or "night"
    if job not in ("night", "check"):
        return _no("job: night or check", "unknown")
    why = await asyncio.to_thread(N.blocked, svc)
    if why and not (job == "check" and why.code == "off"):
        return _no(str(why), why.code, 409)
    return N.start(svc, job, **({"force": True} if job == "night" else {}))


@router.get(A + "/files")
async def nightly_files(request: Request):
    """Every router's backups on the target, for a restore."""
    svc = _svc(request)

    def go():
        return {"files": N.on_target(svc)}
    return await _try(svc, go, aside=True)


@router.post(A + "/fetch")
async def nightly_fetch(request: Request):
    """{path}: brings it here as if it had been uploaded; POST /admin/api/backup/restore goes on from there."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    path = (await _body(request)).get("path")
    if not isinstance(path, str) or not N.fetchable(path):
        return _no("no such backup", "no_file", 404)
    return N.start(svc, "fetch", path=path)


@router.post(A + "/go-on")
async def nightly_go_on(request: Request):
    """After a restore. {own_folder: true}: the router this one was copied from still runs."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    own = (await _body(request)).get("own_folder") is True
    return await _try(svc, N.go_on, svc, own, aside=True)


@router.post(A + "/right")
async def nightly_right(request: Request):
    """{group, seq}: the file that holds much less than the ones before is as it should be. Until then nothing old is
    removed."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    b = await _body(request)
    group, seq = b.get("group"), b.get("seq")
    if not isinstance(group, str) or not isinstance(seq, int) or isinstance(seq, bool):
        return _no("group and seq, as the card shows them", "unknown")

    def go():
        out = N.is_right(svc, group, seq)
        svc.db.log_event("info", "backup", f"{_who()} said that the smaller backup {seq} of {N.pc_name(svc, group)} is right")
        N.watch(svc)
        return out
    return await _try(svc, go)


@router.post(A + "/forget")
async def nightly_forget(request: Request):
    """{id}: no more alerts about a PC that is gone."""
    svc = _svc(request)
    refused = _owner_only(svc)
    if refused:
        return refused
    pc = str((await _body(request)).get("id") or "")
    gone = await asyncio.to_thread(N.forget, svc, pc)
    return {"ok": True} if gone else _no("no such PC", "no_file", 404)


# -- a PC's coordinator ------------------------------------------------------------------------------

_MACHINE = re.compile(r"[0-9a-f]{12}\Z")
# the PC tells it with its next question, so the card and the alert say it
HTTPS_ONLY = ("this router is set to take a PC's database over HTTPS only. What to do: on Access → Secrets tick HTTPS listener, save, and restart "
              "the router. On the PC set the url under [foundry] in the project's file to that https address, set "
              "FOUNDRY_TLS_FINGERPRINT to the fingerprint shown there, and restart its coordinator. Or tick "
              "\"allow plain HTTP for secrets\" on the same page.")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _not_a_coordinator(svc):
    if PL.held_admin():
        return PL.forbidden("the backup holds all of a coordinator's projects: it needs a coordinator's key, or an admin key "
                            "that is not limited to projects", "limited_to_projects")
    return PL.refuse_users_key(svc, "the backup of a coordinator")


def _key() -> str:
    """The name of the key that asks. It says which PC this is; what is sent does not."""
    from . import client_auth
    return re.sub(r"[^\w .:@-]", "", str(client_auth.current().get("client_id") or "anonymous"))[:60] or "anonymous"


PIECE_S = 120                            # so long may one piece of an upload take to come
SLOWEST = 50_000                         # and the whole of it at this many bytes a second, with ten minutes on top


async def _pieces(request: Request, size: int):
    """The body, until it stalls: a PC that went to sleep while it sent ends here and can send again."""
    end, stream = time.monotonic() + 600 + size / SLOWEST, request.stream().__aiter__()
    while True:
        try:
            piece = await asyncio.wait_for(stream.__anext__(), min(PIECE_S, max(0.01, end - time.monotonic())))
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise N.Waits("stalled", "the sending stopped half way and was given up: it is asked for again") from None
        yield piece


@router.post("/v1/foundry/backup/want")
async def backup_want(request: Request):
    """{machine, said?} -> {due}: whether this PC's coordinator database is to be sent now."""
    svc = _svc(request)
    refused = _not_a_coordinator(svc)
    if refused is not None:
        return refused
    b = await _body(request)
    machine = str(b.get("machine") or "")
    if not _MACHINE.match(machine):
        return _no("machine: 12 hex characters", "machine")
    said = b.get("said")
    return await asyncio.to_thread(N.want, svc, _key(), machine, said if isinstance(said, str) else "")


@router.post("/v1/foundry/backup/upload")
async def backup_upload(request: Request):
    """The packed database as the body, its length, sha256 and unpacked size in the headers. Encrypted as it
    comes in; nothing of it is readable on this disk."""
    from .secrets_api import _need_transport
    svc = _svc(request)
    refused = _not_a_coordinator(svc)
    if refused is not None:
        return refused
    try:
        _need_transport(request)
    except SecretStoreError as e:
        return _no(HTTPS_ONLY, e.code, e.status)
    h = request.headers
    machine, sha = h.get("x-foundry-machine", ""), h.get("x-foundry-sha256", "")
    try:
        size, unpacked = int(h.get("content-length") or 0), int(h.get("x-foundry-unpacked") or 0)
    except ValueError:
        size = unpacked = 0
    used = h.get("x-foundry-used", "")
    used = int(used) if re.fullmatch(r"\d{1,18}", used) and 0 < int(used) <= unpacked else unpacked
    damaged = re.sub(r"[^ -~]", "?", h.get("x-foundry-damaged", ""))[:300].strip()
    if not _MACHINE.match(machine) or not _SHA.match(sha) or size <= 0 or not 0 < unpacked <= size * 1100:
        return _no("the machine, the length, the unpacked length or the checksum is missing or cannot be", "headers")
    key = _key()
    # only what was asked for: a key that sends without end does not fill the disk
    asked = await asyncio.to_thread(N.want, svc, key, machine)
    if not asked["due"]:
        return _no(asked.get("text") or "it is not wanted now: " + (asked["why"] or "there is one of this night"), "not_due", 409)
    busy = N._box(svc).setdefault("coming", set())
    if key in busy:
        return _no("it is being sent already", "busy", 409)
    busy.add(key)
    inc = None
    try:
        inc = await asyncio.to_thread(N.Incoming, svc, key, size, unpacked, used, damaged)
        buf, n = [], 0
        async for piece in _pieces(request, size):
            buf.append(piece)
            n += len(piece)
            if n >= 1 << 20:
                await asyncio.to_thread(inc.write, b"".join(buf))
                buf, n = [], 0
        if buf:
            await asyncio.to_thread(inc.write, b"".join(buf))
        return {"ok": True, **await asyncio.to_thread(inc.done, sha)}
    except N.Waits as e:
        return _no(N.text_of(svc, e), e.code, 409)
    except ClientDisconnect:
        return _no("the line was closed half way", "length", 400)
    except (B.BackupError, OSError) as e:
        return _no(N.text_of(svc, e), "failed", 507 if getattr(e, "errno", None) == 28 else 500)
    finally:
        busy.discard(key)
        if inc is not None:
            await asyncio.to_thread(inc.close)
