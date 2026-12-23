#!/usr/bin/env python3
"""Keep a Studio slot host's ssh trust in step with the Foundry router (v0.162.0).

Runs as root on the slot host: once from setup-host.sh, then every 5 minutes from the
foundry-slot-keys systemd timer. With the slot's own key (secrets scope) it
  * reports this host's ssh HOST public keys (POST /v1/foundry/secrets/host-keys), so the
    coordinator checks this slot strictly and a reinstall or a reused IP is picked up by itself;
  * reports the host's GPU (v0.162.4: present, used by the container, its name), shown on
    Access → Machines;
  * keeps the container's CPU limit at the slot's setting (v0.162.1: `docker update --cpus`,
    live; slot.env for the next start, where the software renderer's threads follow it);
  * fetches the workstation keys to allow (GET /v1/foundry/secrets/authorized-keys: every main PC
    that registered itself, plus the extra keys on Access → Machines) and writes them into a
    Foundry-managed block of /home/studio/.ssh/authorized_keys. Lines outside the block are left
    alone, so a key you added by hand stays;
  * v0.181.375 (D73): writes the keys of the slot's user into the same block, each with
    slot-access.py as its forced command, and into /var/lib/foundry-slot/<slot>.json, which that
    command reads. A key that goes away is taken out of both, its connections and what it still runs
    for this slot are ended and the container starts again. When its workstation has no key for the
    slot any more, the slot is signed out too (`foundry-slot reseed --signout`): a program that key
    left in the container's home would start again with it. Only then the router is told (POST
    /v1/foundry/secrets/limited-keys).
    The router gives and takes these keys only from the host itself: /var/lib/foundry-slot/
    <slot>.host, root's own, came with the enrolment code; the container never sees it.

Settings: /srv/studio-slot/slot.env (FOUNDRY_URL, FOUNDRY_TLS_FINGERPRINT) and the key file
/srv/studio-slot/slot-key/slot-key.txt; --router / --fingerprint / --key-file override them.
Router unreachable: nothing changes (exit 0). The key never goes on a command line or in a log.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import hashlib
import http.client
import json
import os
import re
import shlex
import signal
import ssl
import sys
import time
import urllib.parse

ROOT = "/srv/studio-slot"
ACCESS = "/var/lib/foundry-slot"                                 # slot-access.py reads it too
GATE = "/usr/local/lib/foundry-slot/slot-access.py"              # setup-host.sh installs it
START, END = "# >>> foundry-managed keys (slot-keys.py) >>>", "# <<< foundry-managed keys <<<"
PUBKEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|"
                       r"sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]{40,}( [^\r\n]{0,200})?$")


def log(msg: str) -> None:
    print(f"slot-keys: {msg}", file=sys.stderr, flush=True)


def env_file(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a self-signed router: no CA check, the certificate's SHA-256 must match. On every
    connect: http.client connects again by itself after an answer with "Connection: close"."""

    def __init__(self, host, port, fingerprint: str, timeout: float):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host, port, timeout=timeout, context=ctx)
        self.want = fingerprint.replace(":", "").strip().lower()

    def connect(self):
        super().connect()
        der = self.sock.getpeercert(binary_form=True) or b""
        if hashlib.sha256(der).hexdigest() != self.want:
            self.close()
            raise OSError("the router's certificate does not match FOUNDRY_TLS_FINGERPRINT")


def connect(router: str, fp: str):
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=20)
    if fp:
        c = PinnedHTTPS(u.hostname, u.port or 443, fp, 20)
    else:                                    # the normal check (chain, name, dates)
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20,
                                        context=ssl.create_default_context())
    c.connect()
    return c


def call(c, method: str, path: str, key: str, body=None):
    h = {"Authorization": "Bearer " + key, "User-Agent": "foundry-slot-keys/1",
         "Accept": "application/json"}
    host = host_key(ROOT)
    if host:
        h["X-Foundry-Host-Key"] = host
    if body is not None:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        return r.status, json.loads(raw or b"{}")
    except ValueError:
        return r.status, {}


def host_keys() -> list:
    out = []
    for p in sorted(glob.glob("/etc/ssh/ssh_host_*_key.pub")):
        try:
            with open(p, encoding="utf-8") as f:
                parts = f.read().split()
        except OSError:
            continue
        if len(parts) >= 2:
            out.append(f"{parts[0]} {parts[1]}")
    return out


def gpu_report(container: str) -> dict:
    """{device, in_use, name}: does this host have a GPU render node, does the slot's container
    have it (docker-compose.gpu.yml), and the GPU's name as Vulkan sees it inside (v0.162.4)."""
    import subprocess
    out = {"device": os.path.exists("/dev/dri/renderD128"), "in_use": False, "name": ""}
    if not out["device"] or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", container):
        return out
    try:
        r = subprocess.run(["docker", "inspect", "-f", "{{json .HostConfig.Devices}}", container],
                           capture_output=True, text=True, timeout=30)
        out["in_use"] = r.returncode == 0 and "/dev/dri" in r.stdout
        if out["in_use"]:            # what the container answers is not trusted: a little of it only
            r = subprocess.run(["sh", "-c", 'timeout -k 5 30 docker exec "$1" vulkaninfo --summary | head -c 65536',
                                "sh", container], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=60)
            names = re.findall(r"deviceName\s*=\s*([ -~]+)", r.stdout.decode("utf-8", "replace"))
            out["name"] = next((n.strip() for n in names if "llvmpipe" not in n), "")[:80]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return out


def merge_block(text: str, keys: list) -> str:
    """authorized_keys with the Foundry block replaced by `keys` (lines outside it kept)."""
    out, inside = [], False
    for line in text.splitlines():
        if line.strip() == START:
            inside = True
            continue
        if line.strip() == END:
            inside = False
            continue
        if not inside:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    block = [START] + keys + [END]
    return "\n".join(out + ([""] if out else []) + block) + "\n"


def fingerprint(key: str) -> str:
    """"" for a line whose data is no key of the type it names."""
    import base64
    kind, data = key.split()[:2]
    try:
        blob = base64.b64decode(data, validate=True)
    except ValueError:
        return ""
    if not blob.startswith(len(kind).to_bytes(4, "big") + kind.encode()):
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def access_path(root: str) -> str:
    return f"{ACCESS}/{root.strip('/').replace('/', '_')}.json"


def host_key(root: str) -> str:
    """The host's own credential for this slot ("" = enrolled before v0.181.375)."""
    try:
        with open(access_path(root)[:-5] + ".host", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def read_access(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("keys"), list) else {}
    except (OSError, ValueError):
        return {}


CONTAINER_USER = "studio"            # the image's own user: what a user's key runs as in there


def write_access(root: str, limited: dict, container: str = "studio-slot") -> set:
    """What the forced command may do for this slot, from the router's `limited`; the fingerprints
    that are gone since the last time. Without the forced command's program, or without a key,
    the slot has no file, so no user's key works on it."""
    path = access_path(root)
    old = [k for k in read_access(path).get("keys") or [] if isinstance(k, dict)]
    had = {str(k.get("fp")) for k in old}
    names = [str(x) for x in limited.get("names") or []] + [""] * len(limited.get("keys") or [])
    keys = [{"fp": fingerprint(k), "key": " ".join(k.split()[:2]), "who": n[:80]}
            for k, n in zip((str(x).strip() for x in limited.get("keys") or []), names)
            if PUBKEY_RE.match(k) and fingerprint(k)] if os.path.isfile(GATE) else []
    gone = had - {k["fp"] for k in keys}
    if gone:                       # restart() and sign_out() read these, also after a stop in between
        with open(path + ".left", "a", encoding="utf-8") as f:
            f.writelines(line(k.get("who")) + "\n" for k in old if str(k.get("fp")) in gone)
        with open(path + ".restart", "w", encoding="utf-8"):
            pass
    if not keys:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return gone
    os.makedirs(ACCESS, mode=0o755, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"root": root, "keys": keys, "container": container, "user": CONTAINER_USER,
                   "games": [str(x) for x in limited.get("games") or []],
                   "projects": [str(x) for x in limited.get("projects") or []]}, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    # stays: the slot's next change of users also puts the host's Foundry checkout back (foundry-slot)
    fd = os.open(path[:-5] + ".had", os.O_WRONLY | os.O_CREAT, 0o644)
    os.close(fd)
    return gone


def line(v) -> str:
    return re.sub(r"[^ -~]", " ", str(v or "?"))


def limited_lines() -> list:
    """The authorized_keys lines of every slot's users on this host (one file, several slots)."""
    out = []
    for p in sorted(glob.glob(ACCESS + "/*.json")):
        for k in read_access(p).get("keys") or []:
            line = (f'restrict,command="/usr/bin/python3 -I {GATE} --key {k["fp"]}" {k["key"]} '
                    "foundry-user")
            if line not in out:
                out.append(line)
    return out


def restart(root: str, container: str) -> bool:
    """After a user's key went away: what it left running in the container ends with it, whatever name
    or parent it gave itself, so the container starts again. True = nothing to do, or done."""
    import subprocess
    flag = access_path(root) + ".restart"
    if not os.path.exists(flag):
        return True
    marks = [os.path.basename(p) for p in glob.glob(root + "/slot-busy.*")]
    if marks:
        log(f"container {container}: this stops what {', '.join(sorted(marks))[:300]} marks as running")
    try:
        r = subprocess.run(["docker", "restart", "-t", "20", container], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
        said = r.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as e:
        r, said = None, str(e)
    if r is None or (r.returncode and "No such container" not in said):
        log(f"container {container} not restarted after a user's key went away: {said.strip()[-200:]}")
        return False
    os.remove(flag)
    log(f"container {container} restarted: a user's key is gone")
    return True


def sign_out(root: str, conf: dict, names: set) -> str:
    """After a workstation lost its key for good (none of `names`, those that have one now): the
    slot's home volume goes, with whatever that key left there to start again, and the Studio sign-in
    with it. "" = nothing to do, "done", or why not yet (it is tried again)."""
    import subprocess
    flag = access_path(root) + ".left"
    try:
        with open(flag, encoding="utf-8") as f:
            left = {x.strip() for x in f if x.strip()}
    except FileNotFoundError:
        return ""
    if not left - {line(n) for n in names if n}:         # the same workstation with a new key
        os.remove(flag)
        return ""
    argv = ["foundry-slot", "reseed", "--root", root, "--signout",
            "--project", conf.get("FOUNDRY_PROJECT") or "animaluprising"]
    try:
        r = subprocess.run(argv + (["--game", conf["SLOT_GAME"]] if conf.get("SLOT_GAME") else []),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=1800)
        said = r.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as e:
        r, said = None, str(e)
    if r is None or r.returncode:
        return "the slot is not signed out yet: " + line(" ".join(said.split())[-200:])
    os.remove(flag)
    return "done"


def end_idle(user: str) -> None:
    """End the ssh connections of `user` that run nothing: a connection a key opened stays open after
    its last command, or without one. Another key's idle connection is opened again by its owner."""
    import pwd
    uid = pwd.getpwnam(user).pw_uid
    mine, parents = [], set()
    for d in glob.glob("/proc/[0-9]*"):
        try:
            with open(d + "/status", encoding="utf-8", errors="replace") as f:
                st = dict(x.split(":", 1) for x in f if ":" in x)
            parents.add(int(st["PPid"]))
            if st["Name"].strip().startswith("sshd") and int(st["Uid"].split()[0]) == uid \
                    and os.readlink(d + "/ns/pid") == os.readlink("/proc/self/ns/pid"):
                mine.append(int(d[6:]))
        except (OSError, ValueError, KeyError, IndexError):
            continue
    for pid in set(mine) - parents:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


@contextlib.contextmanager
def alone():
    """One refresh at a time on this host: the slots' timers share authorized_keys."""
    try:
        import fcntl
    except ImportError:                          # the tests on Windows; a slot host is Linux
        yield
        return
    os.makedirs(ACCESS, mode=0o755, exist_ok=True)
    with open(ACCESS + "/.lock", "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def end_runs(gone: set, root: str, container: str) -> list:
    """End what the keys in `gone` still run for this slot; the fingerprints that would not end."""
    def space(d):                                # a container's own processes prove nothing
        return os.readlink(d + "/ns/pid")
    for wait in (0.5, 2, 5, 0):
        left = {}
        for d in glob.glob("/proc/[0-9]*"):
            try:
                with open(d + "/cmdline", "rb") as f:
                    argv = f.read().decode("utf-8", "replace").split("\0")
                if GATE not in argv or "--key" not in argv[:-1] or space(d) != space("/proc/self"):
                    continue
                fp = argv[argv.index("--key") + 1]
                if fp not in gone:
                    continue
                with open(d + "/environ", "rb") as f:
                    env = dict(x.split("=", 1) for x in f.read().decode("utf-8", "replace").split("\0")
                               if "=" in x)
                if other_slot(env.get("SSH_ORIGINAL_COMMAND", ""), root):
                    continue
                left[int(d[6:])] = fp
            except (OSError, ValueError, IndexError):
                continue
        if not left or not wait:
            return sorted(set(left.values()))
        for pid in left:
            try:                                 # sshd gives each command its own process group
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError:
                pass
        time.sleep(wait)
    return []


def other_slot(cmd: str, root: str) -> bool:
    """The command is for another slot of this host (the key may still have that one), read as
    slot-access.py reads it: the container's place, the pushed folder, --root or --slot."""
    try:
        w = shlex.split(cmd)
    except ValueError:
        return False
    field, name = "", ""
    if w[:2] == ["docker", "exec"]:
        field, name = "container", (w[2:] + ["", ""])[1 if w[2:3] == ["-i"] else 0]
    elif w[:1] == ["git-receive-pack"] and len(w) == 2:
        field, name = "root", os.path.dirname(w[1])
    else:
        for i, x in enumerate(w):
            k, eq, v = x.partition("=")
            if k == "--root" or (k == "--slot" and field != "root"):
                field, name = {"--root": "root", "--slot": "id"}[k], v if eq else "".join(w[i + 1:i + 2])
    for p in glob.glob(ACCESS + "/*.json"):
        r = str(read_access(p).get("root") or "")
        env = env_file(r + "/slot.env")
        if r and r != root and name and name == {
                "root": r, "id": env.get("FOUNDRY_SLOT", ""),
                "container": env.get("SLOT_CONTAINER") or "studio-slot"}.get(field):
            return True
    return False


def write_authorized(keys: list, user: str) -> bool:
    """Write the managed block; True when the file changed."""
    import pwd                                   # the slot host is Linux
    pw = pwd.getpwnam(user)
    d = os.path.join(pw.pw_dir, ".ssh")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chown(d, pw.pw_uid, pw.pw_gid)
    path = os.path.join(d, "authorized_keys")
    try:
        with open(path, encoding="utf-8") as f:
            old = f.read()
    except OSError:
        old = ""
    new = merge_block(old, keys)
    if new == old:
        return False
    tmp = path + ".foundry-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new)
    os.chown(tmp, pw.pw_uid, pw.pw_gid)
    os.replace(tmp, path)
    return True


def managed_plain(user: str) -> list:
    """The admins' keys in the managed block as it is now."""
    import pwd
    try:
        with open(os.path.join(pwd.getpwnam(user).pw_dir, ".ssh", "authorized_keys"),
                  encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    block = text.partition(START)[2].partition(END)[0]
    return [x for x in block.splitlines() if PUBKEY_RE.match(x)]


def effective_cpus(limit: int, nproc: int, gpu: bool = False) -> int:
    """The slot's CPU limit: its setting, or 0 = automatic; never more than the host has
    (setup-host.sh uses the same rule).
      * automatic, no GPU: a third of the cores (at least 4). Studio redraws in software on
        every core it gets, so it must not have them all (v0.162.1);
      * automatic, with the GPU in use: all cores but 2 (at least 4). Studio needs ~1.5 cores
        then, and Blender gets the rest (SLOT_BLENDER_PLAN B3, D-B3)."""
    n = int(limit or 0)
    if n <= 0:
        n = max(4, nproc - 2) if gpu else max(4, nproc // 3)
    return max(1, min(n, nproc))


def set_env_line(text: str, key: str, value: str) -> str:
    """slot.env with KEY=value set (added when missing)."""
    lines, done = text.splitlines(), False
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i], done = f"{key}={value}", True
    if not done:
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def apply_cpu_limit(host: dict, gpu: bool = False) -> str:
    """Keep the running container's CPU limit (docker update, live) and slot.env (for the
    next container start: SLOT_CPUS, and the renderer's SLOT_RENDER_THREADS) at the router's
    setting; `gpu` = the container draws on the host's GPU (B3: a higher automatic limit).
    Returns what changed ('' = nothing)."""
    import subprocess
    want = effective_cpus(int(host.get("cpu_limit") or 0), os.cpu_count() or 4, gpu)
    name = str(host.get("container") or "studio-slot")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        return ""
    out = []
    r = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NanoCpus}}", name],
                       capture_output=True, text=True, timeout=30)
    if r.returncode == 0 and r.stdout.strip().isdigit() and \
            int(r.stdout.strip()) != want * 1_000_000_000:
        u = subprocess.run(["docker", "update", "--cpus", str(want), name],
                           capture_output=True, text=True, timeout=60)
        out.append(f"container CPU limit {want}" if u.returncode == 0
                   else f"docker update failed: {(u.stderr or u.stdout).strip()[-150:]}")
    p = f"{ROOT}/slot.env"
    try:
        with open(p, encoding="utf-8") as f:
            old = f.read()
    except OSError:
        return "; ".join(out)
    new = set_env_line(set_env_line(old, "SLOT_CPUS", str(want)), "SLOT_RENDER_THREADS", str(want))
    if new != old:
        st = os.stat(p)
        tmp = p + ".foundry-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new)
        os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, p)
        out.append(f"slot.env SLOT_CPUS/SLOT_RENDER_THREADS={want} (renderer threads at the next "
                   "container start)")
    return "; ".join(out)


def main(argv=None) -> int:
    global ROOT
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--router", default="")
    ap.add_argument("--fingerprint", default=None)       # "" = none, whatever slot.env holds
    ap.add_argument("--key-file", default="")
    ap.add_argument("--user", default="studio")
    # several slots on one host: each has its own folder (/srv/studio-slot/<slot>, setup-host.sh)
    # and its own timer running this with --root; a host with one slot keeps /srv/studio-slot
    ap.add_argument("--root", default=ROOT)
    a = ap.parse_args(argv)
    ROOT = a.root.rstrip("/") or ROOT
    a.key_file = a.key_file or f"{ROOT}/slot-key/slot-key.txt"
    conf = env_file(f"{ROOT}/slot.env")
    router = a.router or conf.get("FOUNDRY_URL", "")
    fp = conf.get("FOUNDRY_TLS_FINGERPRINT", "") if a.fingerprint is None else a.fingerprint
    if not router:
        log(f"no router address (FOUNDRY_URL in {ROOT}/slot.env): nothing to do")
        return 2
    with alone():
        return refresh(a, conf, router, fp)


def refresh(a, conf: dict, router: str, fp: str) -> int:
    try:
        with open(a.key_file, encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        log(f"no slot key at {a.key_file}: nothing to do")
        return 2
    try:
        c = connect(router, fp)
        hk = host_keys()
        gpu = gpu_report(conf.get("SLOT_CONTAINER") or "studio-slot")
        if hk:
            st, data = call(c, "POST", "/v1/foundry/secrets/host-keys", key,
                            {"keys": hk, "gpu": gpu, "limited": os.path.isfile(GATE) and bool(host_key(ROOT))})
            if st != 200:
                log(f"host keys not taken: HTTP {st} {json.dumps(data)[:200]}")
        st, data = call(c, "GET", "/v1/foundry/secrets/authorized-keys", key)
        c.close()
    except (OSError, http.client.HTTPException) as e:
        log(f"router not reachable ({e}); nothing changed")
        return 0
    if st not in (200, 401, 403):
        log(f"authorized keys: HTTP {st}; nothing changed")
        return 0
    # a router that does not know this slot any more gives its user nothing either
    limited = data.get("limited") if st == 200 else None
    limited = limited if isinstance(limited, dict) else {}
    container = conf.get("SLOT_CONTAINER") or "studio-slot"
    gone = write_access(ROOT, limited, container)
    if st != 200:
        if gone:
            write_authorized(managed_plain(a.user) + limited_lines(), a.user)
            end_runs(gone, ROOT, container)
            end_idle(a.user)
        restart(ROOT, container)
        log(f"authorized keys: HTTP {st}; " + (f"{len(gone)} user key(s) removed" if gone else "nothing changed"))
        return 0
    keys = [str(k).strip() for k in data.get("keys") or [] if PUBKEY_RE.match(str(k).strip())]
    changed = write_authorized(keys + limited_lines(), a.user)
    log(f"{len(hk)} host key(s) reported; {len(keys)} workstation key(s) allowed"
        + (" (updated)" if changed else ""))
    kept = [k["fp"] for k in read_access(access_path(ROOT)).get("keys") or []]
    out = (set(limited.get("known") or []) | gone) - set(kept)
    running = end_runs(out, ROOT, container) if out else []
    if out:
        end_idle(a.user)
    why = "" if restart(ROOT, container) else "the container did not start again"
    done = "" if why else sign_out(ROOT, conf, {k.get("who") for k in read_access(access_path(ROOT)).get("keys") or []})
    if done == "done":
        log("signed out: a workstation lost its key; sign in to Roblox again on the slot's desktop")
    elif why or done:
        log(why or done)
        running = sorted(set(running) | out)
    if running:
        log(f"{len(running)} removed key(s) still run something; tried again next time")
    if limited:
        try:
            c = connect(router, fp)
            st, _ = call(c, "POST", "/v1/foundry/secrets/limited-keys", key,
                         {"serial": limited.get("serial"), "present": sorted(set(kept + running)),
                          "signed_out": done == "done"})
            c.close()
            log(f"{len(kept)} user key(s) allowed" + ("" if st == 200 else f"; not reported: HTTP {st}"))
        except (OSError, http.client.HTTPException) as e:
            log(f"{len(kept)} user key(s) allowed; not reported ({e})")
    del key
    if isinstance(data.get("host"), dict):            # v0.162.1: the slot's CPU limit, live
        try:
            done = apply_cpu_limit(data["host"], bool(gpu.get("in_use")))
        except (OSError, ValueError) as e:
            done = f"CPU limit not applied: {e}"
        if done:
            log(done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
