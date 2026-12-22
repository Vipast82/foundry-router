"""Who may change a folder on Windows (v0.181.372).

A folder made directly under C:\\ inherits "Authenticated Users: Modify", so every local account
could change the code in C:\\Foundry that the owner's client and coordinator run. The workstation
installer (install/workstation.ps1, Protect-Root) and Setup close the folder to the account that
runs them, administrators and SYSTEM; the doctor names who else may change it.

Reading uses the security API and SIDs, never localized account names. On other systems every
function here answers "nothing"."""

from __future__ import annotations

import os
import re

import foundry_platform as _plat

ADMINS, SYSTEM = "S-1-5-32-544", "S-1-5-18"
# whoever may change the folder without being a stranger: administrators, SYSTEM,
# TrustedInstaller, the owner of each new item (it is one of these)
TRUSTED = (ADMINS, SYSTEM, "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
           "S-1-3-0", "S-1-3-4")
_ALIAS = {"BA": ADMINS, "SY": SYSTEM, "AU": "S-1-5-11", "BU": "S-1-5-32-545", "WD": "S-1-1-0",
          "CO": "S-1-3-0", "OW": "S-1-3-4", "IU": "S-1-5-4", "BG": "S-1-5-32-546",
          "PU": "S-1-5-32-547", "AN": "S-1-5-7", "NU": "S-1-5-2", "LS": "S-1-5-19",
          "NS": "S-1-5-20", "AC": "S-1-15-2-1"}
_NAMES = {"S-1-5-11": "every signed-in account", "S-1-1-0": "everyone",
          "S-1-5-32-545": "every user of this PC", "S-1-5-4": "every account at the keyboard",
          "S-1-5-32-546": "guests", "S-1-5-7": "anonymous access", "S-1-5-2": "network access"}
_RIGHTS = {"FA": 0x1F01FF, "FR": 0x120089, "FW": 0x120116, "FX": 0x1200A0, "GA": 0x10000000,
           "GW": 0x40000000, "GR": 0x80000000, "GX": 0x20000000, "SD": 0x10000, "RC": 0x20000,
           "WD": 0x40000, "WO": 0x80000, "CC": 0x1, "DC": 0x2, "LC": 0x4, "SW": 0x8, "RP": 0x10,
           "WP": 0x20, "DT": 0x40, "LO": 0x80, "CR": 0x100}
# add or change a file, delete, change the permissions or the owner, generic write or all
UNREAD = "its permissions cannot be read"
# the folders whose code or settings run as the owner (the game is not looked through)
CODE_DIRS = ("app", "venv", "bin", "state", "config", "profiles")
_WRITE = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000


def _mask(rights: str) -> int:
    if rights.lower().startswith("0x"):
        return int(rights, 16)
    return sum({_RIGHTS.get(rights[i:i + 2], 0) for i in range(0, len(rights), 2)})


def _sid(s: str) -> str:
    return _ALIAS.get(s, s)


def owner_of(sddl: str) -> str:
    m = re.match(r"O:(.*?)(?=G:|D:|S:|$)", sddl or "")
    return _sid(m.group(1)) if m else ""


def writers(sddl: str, me: str = "") -> list:
    """The SIDs besides `me` and TRUSTED that may change what `sddl` protects."""
    if "D:" not in (sddl or ""):
        return []
    dacl = sddl.split("D:", 1)[1].split("S:(", 1)[0]
    if dacl.startswith("NO_ACCESS_CONTROL"):
        return ["S-1-1-0"]
    out = []
    for ace in re.findall(r"\(([^()]*)\)", dacl):
        p = ace.split(";")
        if len(p) < 6 or p[0] not in ("A", "OA", "XA") or not _mask(p[2]) & _WRITE:
            continue
        s = _sid(p[5])
        # LA, DA, EA: the built-in administrator, a domain's administrators
        if s and s != me and s not in TRUSTED and s not in ("LA", "DA", "EA") and s not in out:
            out.append(s)
    return out


def _security(path: str) -> str:
    """The owner and permissions of `path` as SDDL; "" when they cannot be read."""
    import ctypes
    from ctypes import wintypes as W
    adv, k32 = ctypes.WinDLL("advapi32", use_last_error=True), ctypes.WinDLL("kernel32")
    get = adv.GetNamedSecurityInfoW
    get.argtypes = [W.LPCWSTR, ctypes.c_int, W.DWORD] + [ctypes.c_void_p] * 5
    get.restype = W.DWORD
    conv = adv.ConvertSecurityDescriptorToStringSecurityDescriptorW
    conv.argtypes = [ctypes.c_void_p, W.DWORD, W.DWORD, ctypes.POINTER(W.LPWSTR), ctypes.c_void_p]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    sd, text = ctypes.c_void_p(), W.LPWSTR()
    what = 1 | 4                                          # owner, DACL
    if get(str(path), 1, what, None, None, None, None, ctypes.byref(sd)):
        return ""
    try:
        if not conv(sd, 1, what, ctypes.byref(text), None):
            return ""
        try:
            return text.value or ""
        finally:
            k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        k32.LocalFree(sd)


def my_sid() -> str:
    """The SID of the account this process runs as ("" when it cannot be read)."""
    if not _plat.is_windows():
        return ""
    import ctypes
    from ctypes import wintypes as W
    adv, k32 = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
    k32.GetCurrentProcess.restype = W.HANDLE
    adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE)]
    adv.GetTokenInformation.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD,
                                        ctypes.POINTER(W.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(W.LPWSTR)]
    k32.LocalFree.argtypes, k32.CloseHandle.argtypes = [ctypes.c_void_p], [W.HANDLE]
    tok = W.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 8, ctypes.byref(tok)):
        return ""
    try:
        n = W.DWORD()
        adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(n))
        buf = ctypes.create_string_buffer(n.value or 1)
        if not adv.GetTokenInformation(tok, 1, buf, n, ctypes.byref(n)):
            return ""
        text = W.LPWSTR()
        if not adv.ConvertSidToStringSidW(ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0],
                                          ctypes.byref(text)):
            return ""
        try:
            return text.value or ""
        finally:
            k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        k32.CloseHandle(tok)


def others_who_write(path: str) -> list:
    """The accounts, in words or as SIDs, that may change `path` besides this one,
    administrators and SYSTEM; [] when there is none, the path is not there, or off Windows.
    A path whose permissions cannot be read counts as open (UNREAD)."""
    if not _plat.is_windows():
        return []
    sddl = _security(path)
    if not sddl:
        return [UNREAD] if os.path.lexists(path) else []
    return [_NAMES.get(s, s) for s in writers(sddl, my_sid())]


def foreign_owner(path: str) -> str:
    """The SID that owns `path` when it is not this account, administrators or SYSTEM; UNREAD
    when a path that is there does not say; "" for a path that is not there."""
    if not _plat.is_windows():
        return ""
    o = owner_of(_security(path))
    if not o:
        return UNREAD if os.path.lexists(path) else ""
    return "" if o == my_sid() or o in TRUSTED or o == "LA" else o


def strangers(root: str, limit: int = 10, owner=None) -> list:
    """What other accounts made in the folders of `root` whose code or settings run as this
    account. Links are named, never followed."""
    if not _plat.is_windows():
        return []
    owner, out = owner or foreign_owner, []
    todo = [os.path.join(root, d) for d in CODE_DIRS if os.path.lexists(os.path.join(root, d))]
    while todo and len(out) < limit:
        p = todo.pop()
        o = owner(p)
        if o:
            out.append(f"{p} ({o})")
        if os.path.isdir(p) and not is_link(p):
            try:
                todo += [e.path for e in os.scandir(p)]
            except OSError:
                out.append(f"{p} (it cannot be read)")
    return out


def is_link(path: str) -> bool:
    """A symbolic link, a junction or another reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return os.path.islink(path) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def close_command(path: str) -> list:
    """icacls: nothing inherited from the drive; this account, administrators and SYSTEM only.
    What is in the folder follows."""
    return ["icacls", str(path).replace("/", "\\"), "/inheritance:r", "/grant:r",
            f"*{my_sid()}:(OI)(CI)F", f"*{ADMINS}:(OI)(CI)F", f"*{SYSTEM}:(OI)(CI)F", "/L", "/Q"]
