"""Every outside effect of the provisioner goes through a Runner: commands, downloads, files,
the user's PATH and the questions "am I elevated?" and "where is X?". The engine never touches
the machine itself, so tests run it against a fake runner and nothing is ever installed."""
from __future__ import annotations

import glob as _glob
import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import uuid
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

    def pid_alive(self, pid) -> bool:
        if self.os == "windows":
            from ..components import pid_alive
            return pid_alive(pid)
        try:
            pid = int(pid or 0)
            if pid > 0:
                os.kill(pid, 0)
            return pid > 0
        except PermissionError:
            return True                          # another account's process
        except (OSError, TypeError, ValueError):
            return False

    def studio_open(self) -> Optional[bool]:
        """Does Roblox Studio run here? Only the names of the processes are looked at (Linux cuts
        them short; under Vinegar it has the same name). None: it cannot be told."""
        try:
            import psutil
            return any(str(p.info.get("name") or "").startswith("RobloxStudioBet")
                       for p in psutil.process_iter(["name"]))
        except Exception:                                        # noqa: BLE001
            return None

    def port_open(self, port: int) -> bool:
        """Does a program on this PC listen there (127.0.0.1 only)?"""
        import socket
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=1.0):
                return True
        except (OSError, ValueError, OverflowError):
            return False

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

    def read_text(self, path: str, most: int = 0) -> str:
        """`most`: no more than so many characters are read, and only of a plain file."""
        if not most:
            with open(path, encoding="utf-8") as f:
                return f.read()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with open(fd, encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a plain file")
            return f.read(most)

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
                members: Optional[list] = None, clean: bool = False) -> None:
        """Unpack into dest, dropping `strip` leading folders and keeping only the top-level
        `members` (after the strip) when given. Refuses a member that would land outside.
        Everything is unpacked beside its place first, then moved there, so an archive that
        cannot be unpacked changes nothing and a program in use is replaced whole. `clean`:
        dest is this archive's alone; the old folder goes once the new one is ready."""
        if clean:
            return self._extract_clean(archive, dest, kind, strip, members)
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

        # (not mkdtemp: on Windows its folder is closed to others, and so would each file be)
        stage = os.path.join(dest, ".foundry-new-" + uuid.uuid4().hex)
        os.mkdir(stage)
        todo: list = []                      # (member, its unpacked file | None, its link | None)
        try:
            def keep(src, name: str, mode: int) -> None:
                tmp = os.path.join(stage, str(len(todo)))
                with open(tmp, "wb") as out:
                    shutil.copyfileobj(src, out)
                if mode and self.os != "windows":
                    os.chmod(tmp, mode)
                todo.append((name, tmp, None))
            if kind == "zip":
                with zipfile.ZipFile(archive) as z:
                    for info in z.infolist():
                        if not target(info.filename):
                            continue
                        if info.is_dir():
                            todo.append((info.filename, None, None))
                            continue
                        mode = (info.external_attr >> 16) & 0o777
                        if not mode and "." not in info.filename.split("/")[-1]:
                            mode = 0o755                         # a bare program in a zip
                        with z.open(info) as src:
                            keep(src, info.filename, mode)
            else:
                how = {"tar.gz": "r:gz", "tar.xz": "r:xz"}.get(kind)
                if not how:
                    raise RunnerError(f"cannot unpack {kind}")
                with tarfile.open(archive, how) as t:
                    for m in t.getmembers():
                        if not target(m.name):
                            continue
                        if m.isdir():
                            todo.append((m.name, None, None))
                        elif m.issym():
                            if os.path.isabs(m.linkname):
                                raise RunnerError(f"{m.name}: absolute link {m.linkname}")
                            todo.append((m.name, None, m.linkname))
                        elif m.isfile():
                            keep(t.extractfile(m), m.name, m.mode & 0o777 or 0o644)
            for name, tmp, link in todo:
                dst = target(name)               # again: a link of this archive is there now
                if tmp is None and link is None:
                    os.makedirs(dst, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if link is None:
                    _place(tmp, dst)
                else:
                    if os.path.lexists(dst):
                        os.remove(dst)
                    os.symlink(link, dst)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _extract_clean(self, archive: str, dest: str, kind: str, strip: int,
                       members: Optional[list]) -> None:
        dest = dest.rstrip("/\\")
        new, old = dest + ".foundry-new", dest + ".foundry-old"
        self.remove(new)                         # left by a run that ended half way
        if os.path.lexists(dest):
            self.remove(old)
        try:
            self.extract(archive, new, kind, strip, members)
            had = os.path.lexists(dest)
            try:
                if had:
                    _move(dest, old)
            except OSError as e:
                raise RunnerError(f"{dest} is in use, so it was left as it was: close the "
                                  f"program and try again ({e})") from None
            try:
                _move(new, dest)
            except OSError:
                if had:
                    _move(old, dest)
                raise
        except BaseException:
            shutil.rmtree(new, ignore_errors=True)
            raise
        try:
            self.remove(old)
        except OSError:
            pass

    def copy(self, src: str, dst: str) -> None:
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        tmp = f"{dst}.{os.getpid()}.tmp"
        try:
            shutil.copyfile(src, tmp)
            _place(tmp, dst)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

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


def _place(tmp: str, dst: str) -> None:
    """Move the file `tmp` to `dst` (same folder tree), over what is there: a link is replaced,
    not followed, and a running program keeps the file it has open."""
    try:
        os.replace(tmp, dst)
    except PermissionError:                      # Windows: a running program can only be renamed
        if not os.path.isfile(dst):
            raise
        old = dst + ".foundry-old"
        os.replace(dst, old)
        try:
            os.replace(tmp, dst)
        except OSError:
            os.replace(old, dst)
            raise
        try:
            os.remove(old)
        except OSError:
            pass                                 # still running: it goes at the next update


def _move(src: str, dst: str) -> None:
    """Rename a folder; tried for a few seconds (Windows: a virus scanner may hold a new file)."""
    for left in range(9, -1, -1):
        try:
            return os.rename(src, dst)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.4)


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
