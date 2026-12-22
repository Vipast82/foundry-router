"""Every outside effect of the provisioner goes through a Runner: commands, downloads, files,
the user's PATH and the questions "am I elevated?" and "where is X?". The engine never touches
the machine itself, so tests run it against a fake runner and nothing is ever installed."""
from __future__ import annotations

import glob as _glob
import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from typing import Optional

import foundry_platform as _plat
from foundry_platform import winacl

from .manifest import current_os

NO_WINDOW = _plat.NO_WINDOW                                # CREATE_NO_WINDOW on Windows
USER_AGENT = "foundry-provision/1"


@dataclass
class Result:
    code: int
    out: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


class RunnerError(RuntimeError):
    pass


class Runner:
    """The real machine."""

    def __init__(self, os_name: str = ""):
        self.os = os_name or current_os()
        self._tmp: Optional[str] = None

    # ---------------------------------------------------------------- facts
    def is_admin(self) -> bool:
        if self.os == "windows":
            try:
                import ctypes
                return bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:                                    # noqa: BLE001
                return False
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def env(self, name: str) -> str:
        return os.environ.get(name, "")

    def home(self) -> str:
        return os.path.expanduser("~")

    def which(self, name: str) -> str:
        """A program on PATH, with the PATH Windows has NOW (an install this run just made
        added to the machine and user PATH in the registry, not to this process's)."""
        path = os.environ.get("PATH", "")
        if self.os == "windows":
            path = os.pathsep.join(x for x in (_reg_path("machine"), _reg_path("user"), path) if x)
        return shutil.which(name, path=path) or ""

    def tempdir(self) -> str:
        if not self._tmp:
            self._tmp = tempfile.mkdtemp(prefix="foundry-provision-")
        return self._tmp

    def cleanup(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    # ---------------------------------------------------------------- commands
    def run(self, argv: list, cwd: str = "", env: Optional[dict] = None,
            timeout: float = 3600) -> Result:
        exe = argv[0]
        if not os.path.isabs(exe):
            exe = self.which(exe) or exe
        full_env = dict(os.environ)
        if self.os == "windows":
            full_env["PATH"] = os.pathsep.join(
                x for x in (_reg_path("machine"), _reg_path("user"), full_env.get("PATH", "")) if x)
        full_env.update({k: v for k, v in (env or {}).items() if v is not None})
        for k in [k for k, v in (env or {}).items() if v is None]:
            full_env.pop(k, None)                 # v0.181.361: None takes the name out
        try:
            r = subprocess.run([exe, *[str(a) for a in argv[1:]]], cwd=cwd or None, env=full_env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except FileNotFoundError:
            return Result(127, f"{argv[0]}: not found")
        except subprocess.TimeoutExpired:
            return Result(124, f"{argv[0]}: did not finish within {int(timeout)} s")
        except OSError as e:
            return Result(126, f"{argv[0]}: {e}")
        return Result(r.returncode, ((r.stdout or "") + (r.stderr or "")).strip())

    # ---------------------------------------------------------------- files
    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def glob(self, pattern: str) -> list[str]:
        return sorted(_glob.glob(pattern))

    def read_text(self, path: str) -> str:
        with open(path, encoding="utf-8") as f:
            return f.read()

    def makedirs(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def others_who_write(self, path: str) -> list:
        """Windows: the accounts besides this one and administrators that may change `path`."""
        return winacl.others_who_write(path)

    def strangers_in(self, root: str) -> list:
        from foundry_platform import winacl
        return winacl.strangers(root)

    def is_link(self, path: str) -> bool:
        from foundry_platform import winacl
        return winacl.is_link(path)

    def foreign_owner(self, path: str) -> str:
        """Windows: the account that owns `path` when it is neither this one nor administrators."""
        return winacl.foreign_owner(path)

    def write_text(self, path: str, text: str) -> None:
        """Write a small file whole (the install record): a temporary file beside it, then
        replaced, so a reader never sees half of it."""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)

    def download(self, url: str, dest: str) -> None:
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
        except OSError as e:
            raise RunnerError(f"could not download {url}: {e}") from None

    def sha256(self, path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def extract(self, archive: str, dest: str, kind: str, strip: int = 0,
                members: Optional[list] = None) -> None:
        """Unpack into dest, dropping `strip` leading folders and keeping only the top-level
        `members` (after the strip) when given. Refuses a member that would land outside."""
        os.makedirs(dest, exist_ok=True)
        root = os.path.realpath(dest)

        def target(name: str) -> Optional[str]:
            parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
            parts = parts[strip:]
            if not parts or (members and parts[0] not in members):
                return None
            # v0.181.372: the last part is not followed. In an update it can be the last
            # release's link (bin/npm -> ../lib/...): followed, the new link or file went onto
            # what it points to, which left a program that is a link to itself
            if ".." in parts:
                raise RunnerError(f"{name}: would unpack outside {dest}")
            up = os.path.realpath(os.path.join(dest, *parts[:-1]))
            if up != root and not up.startswith(root + os.sep):
                raise RunnerError(f"{name}: would unpack outside {dest}")
            return os.path.join(up, parts[-1])

        def fresh(path: str) -> str:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.islink(path):
                os.remove(path)
            return path
        if kind == "zip":
            with zipfile.ZipFile(archive) as z:
                for info in z.infolist():
                    t = target(info.filename)
                    if not t:
                        continue
                    if info.is_dir():
                        os.makedirs(t, exist_ok=True)
                        continue
                    with z.open(info) as src, open(fresh(t), "wb") as out:
                        shutil.copyfileobj(src, out)
                    mode = (info.external_attr >> 16) & 0o777
                    if mode and self.os != "windows":
                        os.chmod(t, mode)
                    elif self.os != "windows" and "." not in os.path.basename(t):
                        os.chmod(t, 0o755)                   # a bare program in a zip
            return
        mode = {"tar.gz": "r:gz", "tar.xz": "r:xz"}.get(kind)
        if not mode:
            raise RunnerError(f"cannot unpack {kind}")
        with tarfile.open(archive, mode) as t:
            for m in t.getmembers():
                dst = target(m.name)
                if not dst:
                    continue
                if m.isdir():
                    os.makedirs(dst, exist_ok=True)
                elif m.issym():
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if os.path.lexists(dst):
                        os.remove(dst)
                    link = m.linkname
                    if os.path.isabs(link):
                        raise RunnerError(f"{m.name}: absolute link {link}")
                    os.symlink(link, dst)
                elif m.isfile():
                    src = t.extractfile(m)
                    with open(fresh(dst), "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.chmod(dst, m.mode & 0o777 or 0o644)

    def copy(self, src: str, dst: str) -> None:
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        shutil.copyfile(src, dst)

    def remove(self, path: str) -> bool:
        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)
            return True
        if os.path.isdir(path):
            shutil.rmtree(path)
            return True
        return False

    def symlink(self, target: str, link: str) -> None:
        os.makedirs(os.path.dirname(link) or ".", exist_ok=True)
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(target, link)

    def chmod_x(self, path: str) -> None:
        if self.os != "windows" and os.path.isfile(path):
            os.chmod(path, os.stat(path).st_mode | 0o755)

    # ---------------------------------------------------------------- the user's PATH
    def add_user_path(self, folder: str) -> bool:
        """Windows: add a folder to the user's PATH (HKCU\\Environment), once. Elsewhere: no-op
        (machine recipes link into /usr/local/bin instead)."""
        if self.os != "windows":
            return False
        cur = _reg_path("user")
        parts = [p for p in cur.split(os.pathsep) if p]
        if any(os.path.normcase(p.rstrip("\\/")) == os.path.normcase(folder.rstrip("\\/"))
               for p in parts):
            return False
        _set_reg_path(os.pathsep.join(parts + [folder]))
        return True

    def remove_user_path(self, folder: str) -> bool:
        if self.os != "windows":
            return False
        parts = [p for p in _reg_path("user").split(os.pathsep) if p]
        keep = [p for p in parts if os.path.normcase(p.rstrip("\\/"))
                != os.path.normcase(folder.rstrip("\\/"))]
        if keep == parts:
            return False
        _set_reg_path(os.pathsep.join(keep))
        return True


def _reg_path(which: str) -> str:
    if not _plat.is_windows():
        return ""
    try:
        import winreg
        if which == "machine":
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                 r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")
        else:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment")
        with key:
            val, _ = winreg.QueryValueEx(key, "Path")
        return os.path.expandvars(str(val))
    except OSError:
        return ""


def _set_reg_path(value: str) -> None:
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, value)
    try:                                         # tell running programs (Explorer) about it
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 5000, None)
    except Exception:                                            # noqa: BLE001
        pass
