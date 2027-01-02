"""A share for the tests of the nightly backups: smbclient's calls on a local folder, with the ways a real
one fails. Like Samba on a POSIX dataset it refuses to put a file over an existing one."""
import io
import os
from types import SimpleNamespace


class Gone(OSError):
    """The connection is lost: neither "it is there" nor "it is not"."""


class Share:
    def __init__(self, root, free=50 << 30):
        self.root, self.free = root, free
        self.cut = {}                       # call name -> how many of them still work (0: the next one fails)
        self.cut_bytes = {}                 # "write" | "read" -> bytes until the connection drops
        self.down = False
        self.pause = lambda what: None      # called before each call: a slow or a hanging server
        self.sessions, self.calls, self.closed = [], [], 0
        root.mkdir(parents=True, exist_ok=True)

    # -- the faults
    def _call(self, what, kw):
        assert kw.get("connection_cache") is not None, f"{what}: on the process's own connections"
        self.calls.append(what)
        self.pause(what)
        if what in self.cut:
            if self.cut[what] <= 0:
                del self.cut[what]
                self.down = True
            else:
                self.cut[what] -= 1
        if self.down:
            raise Gone(5, "STATUS_CONNECTION_DISCONNECTED")

    def at(self, p):
        return self.root.joinpath(*[x for x in p.strip("\\").split("\\") if x][1:])

    # -- what smbclient offers
    def register_session(self, server, username=None, password=None, **kw):
        self._call("register_session", kw)
        kw["connection_cache"][server] = self
        self.sessions.append((server, username, password))

    def reset_connection_cache(self, fail_on_error=True, connection_cache=None):
        assert connection_cache is not None
        connection_cache.clear()
        self.closed += 1

    def makedirs(self, p, exist_ok=False, **kw):
        self._call("makedirs", kw)
        self.at(p).mkdir(parents=True, exist_ok=exist_ok)

    def listdir(self, p, **kw):
        self._call("listdir", kw)
        return [x.name for x in self.at(p).iterdir()]

    def stat(self, p, **kw):
        self._call("stat", kw)
        return self.at(p).stat()

    def stat_volume(self, p, **kw):
        self._call("stat_volume", kw)
        return SimpleNamespace(caller_available_size=self.free, total_size=self.free * 2)

    def open_file(self, p, mode="rb", **kw):
        self._call("open_file", kw)
        return _File(self, self.at(p), mode)

    def rename(self, a, b, **kw):
        self._call("rename", kw)
        if self.at(b).exists():
            raise FileExistsError("STATUS_OBJECT_NAME_COLLISION")
        os.rename(self.at(a), self.at(b))

    def replace(self, a, b, **kw):
        self._call("replace", kw)
        if self.at(b).exists():
            raise OSError("[NtStatus 0xc0000022] STATUS_ACCESS_DENIED")
        os.replace(self.at(a), self.at(b))

    def remove(self, p, **kw):
        self._call("remove", kw)
        self.at(p).unlink()


class _File(io.RawIOBase):
    def __init__(self, share, path, mode):
        super().__init__()
        self.share, self.mode, self.f = share, mode, open(path, mode)

    def readable(self):
        return "r" in self.mode

    def writable(self):
        return "w" in self.mode

    def seekable(self):
        return True

    def _count(self, what, n):
        self.share.pause(what)
        if self.share.down:
            raise Gone(5, "STATUS_CONNECTION_DISCONNECTED")
        left = self.share.cut_bytes.get(what)
        if left is not None:
            if left < n:
                del self.share.cut_bytes[what]
                self.share.down = True
                raise Gone(5, "STATUS_CONNECTION_DISCONNECTED")
            self.share.cut_bytes[what] = left - n

    def write(self, b):
        b = bytes(b)
        if len(b) > self.share.free:
            self.f.write(b[:self.share.free])
            self.share.free = 0
            raise OSError(28, "STATUS_DISK_FULL")
        try:
            self._count("write", len(b))
        except Gone:
            self.f.write(b[:len(b) // 2])
            self.f.flush()
            raise
        self.share.free -= len(b)
        return self.f.write(b)

    def readinto(self, buf):
        b = self.f.read(len(buf))
        self._count("read", len(b))
        buf[:len(b)] = b
        return len(b)

    def seek(self, *a):
        return self.f.seek(*a)

    def tell(self):
        return self.f.tell()

    def close(self):
        if not self.closed:
            self.f.close()
        super().close()
