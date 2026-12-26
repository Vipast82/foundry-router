"""A stand-in for `docker` on a machine that runs one router (tests/test_router_update_sh_v404.py).

It keeps images and the container in $STUB_DIR/docker.json. An image is made from the tar that
`docker build` gets: its version is that of foundry_router/__init__.py, and the file BEHAVE says
how the router in it behaves. The copy of the databases and the notes between router and helper
are made by the real modules, on the folders that the command names."""
import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(os.environ["STUB_DIR"])
ROOT = os.environ["STUB_ROOT"]
FILE = HERE / "docker.json"
A = sys.argv[1:]
S = json.loads(FILE.read_text())
LINE = " ".join(A)
with open(HERE / "log", "a", encoding="utf-8") as f:
    f.write(LINE.replace("\n", " ") + "\n")


def end(code=0, out=""):
    FILE.write_text(json.dumps(S))
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    sys.exit(code)


def dies():
    """The machine goes away before this command does anything ($STUB_KILL = a part of it)."""
    mark = os.environ.get("STUB_KILL")
    when = os.environ.get("STUB_WHEN")
    if mark and mark in LINE and (not when or (S["container"] or {}).get("image") == "sha256:" + when):
        FILE.write_text(json.dumps(S))
        for p in Path("/proc").glob("[0-9]*"):       # (`timeout` has a process group of its own)
            try:
                if os.getsid(int(p.name)) == os.getsid(0) and int(p.name) != os.getpid():
                    os.kill(int(p.name), signal.SIGKILL)
            except OSError:
                pass
        os.kill(os.getpid(), signal.SIGKILL)


def fails():
    mark = os.environ.get("STUB_FAIL")
    if mark and mark in LINE:
        sys.stderr.write("the stand-in was told to fail\n")
        end(1)


def reader_gone():
    mark = os.environ.get("STUB_PIPE")
    if mark and mark in LINE:
        for p in Path("/proc").glob("[0-9]*"):
            try:
                if os.getsid(int(p.name)) == os.getsid(0) and (p / "comm").read_text().strip() == "cat":
                    os.kill(int(p.name), signal.SIGKILL)
            except OSError:
                pass


def interrupted():
    """$STUB_SIG = "INT:a part|INT:another": while such a command runs, the group in front gets the signal,
    once for each and in this order. Like Docker's own programs this one listens for it even where the caller ignores it."""
    for i, one in enumerate((os.environ.get("STUB_SIG") or "").split("|")):
        sig, _, mark = one.partition(":")
        once = HERE / f"interrupted{i}"
        if not mark or mark not in LINE or once.exists() or (i and not (HERE / f"interrupted{i - 1}").exists()):
            continue
        once.write_text("")
        n = getattr(signal, "SIG" + sig)
        signal.signal(n, signal.SIG_DFL)
        FILE.write_text(json.dumps(S))
        os.killpg(os.getsid(0), n)                  # (the helper itself is the first of its session)
        import time
        time.sleep(0.3)


dies()
interrupted()
reader_gone()
fails()
C = S["container"]


def image(ref):
    return S["images"].get(S["tags"].get(ref, ref))


def answers():
    im = image(C["image"]) if C else None
    return im["version"] if C and C["running"] and im["behave"] in ("", "marks", "stops") else ""


def module(name, args, env=None, stdin=None):
    r = subprocess.run([sys.executable, "-m", name, *args], cwd=ROOT, env={**os.environ, **(env or {})},
                       stdin=stdin, capture_output=True)
    sys.stderr.write(r.stderr.decode("utf-8", "replace"))
    end(r.returncode, r.stdout.decode("utf-8", "replace"))


def start():
    im = image(C["image"])
    if C.pop("lame", False):                 # as Docker does it: the start after one that failed on the port
        C["portless"] = True                 # goes through, without the port and without the network
    elif S.get("port_taken"):
        C["lame"] = True
        sys.stderr.write("failed to bind host port 0.0.0.0:11435/tcp: address already in use\n")
        return 1
    C["started"] = True
    C["running"] = im["behave"] != "wontstart"
    if im["behave"] == "crash":
        C["restarts"] += 3
    if im["behave"] in ("marks", "dead", "crash", "stops"):     # it changes the databases as it starts
        import sqlite3
        con = sqlite3.connect(Path(C["data"]) / "foundry.sqlite")
        con.execute("CREATE TABLE IF NOT EXISTS seen (v TEXT)")
        con.execute("INSERT INTO seen VALUES (?)", (im["version"],))
        if im["behave"] == "stops":
            pass
        con.commit()
        con.close()
        (Path(C["config"]) / "config.yaml").write_text("config_version: 5\nnote: " + im["version"] + "\n")
    return 0 if C["running"] else 1


def compose_made():
    """The container as the compose file in the folder asks for it now."""
    wd = Path(A[A.index("--project-directory") + 1])
    text = (wd / "docker-compose.yml").read_text()
    if "BROKEN" in text:
        sys.stderr.write("yaml: line 1: did not find expected key\n")
        end(15)
    # what the image and the files set; a variable that nothing names any more is gone
    named = text + "".join((wd / f).read_text() for f in ("docker-compose.override.yml",) if str(wd / f) in A)
    env = [k for k in C["env"] if not k.startswith("KEY=") and (k.startswith("PATH=") or k in named)]
    dot = wd / ".env"
    m = re.search(r"^KEY=(.*)$", dot.read_text(), re.M) if dot.exists() else None
    return {**C, "image": S["tags"][C["ref"]], "port": re.search(r"port: (\d+)", text).group(1),
            "env": env + ["KEY=" + (m.group(1) if m else "")], "restarts": 0,
            "networks": re.findall(r"network: (\w+)", text) or C.get("networks", []), "started": False}


def fmt(f):
    m = re.search(r'"com\.docker\.compose\.([a-z_.]+)"', f)
    if m:
        return C["labels"].get(m.group(1), "")
    m = re.search(r'eq \.Destination "(/\w+)"\}\}(type=)?', f)
    if m:
        src = C[m.group(1)[1:]]
        return f"type=bind,source={src}" if m.group(2) else src
    if f == "{{.Config.Image}}":
        return C["ref"]
    if f == "{{.Image}}":
        return C["image"]
    if f == "{{.State.Running}}":
        return "true" if C["running"] else "false"
    if f == "{{.RestartCount}}":
        return str(C["restarts"])
    if f == "{{.State.Status}}:{{.RestartCount}}":
        return ("running" if C["running"] else "exited") + ":" + str(C["restarts"])
    if f == "{{.Config.User}}":
        return C.get("user", "")
    if f == "{{.State.StartedAt}}":
        return "2026-01-01T00:00:00Z" if C.get("started", True) else "0001-01-01T00:00:00Z"
    if ".Config.Env" in f:
        return "\n".join(C["env"])
    if f == "{{.HostConfig.NetworkMode}}":
        return C.get("mode", "router_default")
    if "println $n" in f and "NetworkSettings.Networks" in f and "PortBindings" not in f or ".NetworkSettings.Ports" in f:
        return "" if C.get("portless") or C.get("mode") or not C["running"] else "router_default" if "Networks" in f else "11435/tcp"
    if "println $p" in f and "PortBindings" in f:
        return "11435/tcp"
    if "PortBindings" in f:
        return f"port 0.0.0.0 {C['port']} 11435/tcp\nmount {C['data']} /data\nmount {C['config']} /config" + "".join(
            "\nnetwork " + n for n in C.get("networks", []))
    if "println .Source" in f:
        return "\n".join([C["data"], C["config"], *C.get("more", [])])
    sys.stderr.write("no answer for " + f)
    end(9)


if A[0] == "inspect":
    if not C:
        end(1)
    end(0, fmt(A[2]) + "\n" if A[1] == "-f" else "[]")
if A[0] == "version":
    end(0, "27.0\n")
if A[0] == "info":
    end(0, (os.environ.get("STUB_DOCKER_DIR") or str(HERE)) + "\n")
if A[0] == "exec":
    rest = A[1:]
    if rest[0] == "-i":
        rest = rest[1:]
    if not (C and C["running"]):
        end(1)
    if rest[1:3] == ["python", "-c"]:
        if "urllib" in rest[3]:
            slow = HERE / "slow"                     # so many looks are answered too late
            if answers() and slow.exists() and int(slow.read_text() or 0) > 0:
                slow.write_text(str(int(slow.read_text()) - 1))
                end(124)
            end(0 if answers() else 1, (S.get("lie") or answers()) + "\n" if answers() else "")
        end(0 if not S.get("old") else 1)
    module(rest[3], rest[4:], {"FOUNDRY_DATA_DIR": C["data"]}, sys.stdin)
if A[0] == "build":
    tar = tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()))
    text = tar.extractfile("foundry_router/__init__.py").read().decode()
    names = tar.getnames()
    how = tar.extractfile("BEHAVE").read().decode().strip() if "BEHAVE" in names else ""
    print("Step 1/9 : FROM python")
    if how == "nobuild":
        print("ERROR: pip could not find a package")
        end(1)
    ident = "sha256:" + re.search(r'__version__ = "([\d.]+)"', text).group(1)
    S["images"][ident] = {"version": ident[7:], "behave": how, "files": sorted(names)}
    S["tags"][A[A.index("-t") + 1]] = ident
    end()
if A[0] == "run":
    if "--entrypoint" in A:
        what = A[A.index("--entrypoint") + 1]
        im = image(A[A.index("--entrypoint") + 2])
        end(0, "1000\n" if what == "id" else im["version"] + "\n")
    at = A.index("python")
    im = image(A[at - 1])
    if not im:
        end(125)
    args = A[at + 3:]
    if args == ["check"]:
        if im["behave"] == "noload":
            end(1, '{"ok": false, "error": "ModuleNotFoundError: No module named \'gone\'", "code": "failed"}\n')
        end(0, json.dumps({"ok": True, "version": im["version"]}) + "\n")
    m = dict(re.findall(r"source=([^,]+),target=(/\w+)", LINE)[i][::-1] for i in range(3))
    code = ("import sys; from foundry_router import update_copy as u; u.SPARE = %d; "
            "sys.exit(u.main(sys.argv[4:], *sys.argv[1:4]))" % int(os.environ.get("STUB_SPARE") or 1))
    r = subprocess.run([sys.executable, "-c", code, m["/data"], m["/config"], m["/keep"], *args], cwd=ROOT,
                       capture_output=True)
    sys.stderr.write(r.stderr.decode("utf-8", "replace"))
    end(r.returncode, r.stdout.decode("utf-8", "replace"))
if A[0] == "tag":
    if A[1] not in S["images"] and A[1] not in S["tags"]:
        end(1)
    S["tags"][A[2]] = S["tags"].get(A[1], A[1])
    end()
if A[:2] == ["image", "rm"]:
    end(0 if S["tags"].pop(A[2], None) else 1)
if A[:2] == ["image", "inspect"] and "Env" in A[3]:
    end(0, "PATH=/x\n")
if A[0] == "rm":
    end(1)
if A[:2] == ["image", "inspect"]:
    t = S["tags"].get(A[4])
    end(0 if t else 1, (t or "") + "\n")
if A[:2] == ["image", "ls"]:
    end(0, "".join(t + "\n" for t in S["tags"] if t.rsplit(":", 1)[0] == A[4]))
if A[0] == "logs":
    end(0, "the router's last lines\n")
if A[0] == "start":
    end(start())
if A[0] == "stop":
    C["running"] = False
    end()
if A[:2] == ["compose", "version"]:
    end(0, "2.30\n")
if A[0] == "compose":
    if "config" in A:
        compose_made()
        end()
    if "stop" in A:
        C["running"] = False
        end()
    if "up" in A:
        made = compose_made()
        if made != {**C, "restarts": 0} or "--no-start" in A or "--force-recreate" in A:
            made["running"] = False
            made.pop("lame", None), made.pop("portless", None)
            C = S["container"] = made
        if "--no-start" not in A and not C["running"]:
            end(start())
        end()
sys.stderr.write("no such command: " + LINE)
end(9)
