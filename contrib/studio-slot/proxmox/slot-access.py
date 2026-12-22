#!/usr/bin/env python3
"""The one command a user's workstation may run on a Studio slot host (plan 17.1 D73).

setup-host.sh installs this file, owned by root, as /usr/local/lib/foundry-slot/slot-access.py.
slot-keys.py writes each user's key into /home/studio/.ssh/authorized_keys with it as the forced
command, so sshd starts nothing else for that key:

  restrict,command="/usr/bin/python3 -I <this file> --key SHA256:..." ssh-ed25519 AAAA...

`restrict` leaves no terminal, no forwarding and no agent. What the workstation asked for arrives
as text in SSH_ORIGINAL_COMMAND. It is split into words, compared with the list below, and never
given to a shell of the host. Allowed, and only for a slot this key was given:

  docker exec [-i] <that slot's container> <anything>   inside the container, as its normal user
  git-receive-pack '<root>/<game>.git' | '<root>/foundry.git'
  foundry-slot status|idle|doctor|spec-check|reseed ... (never --signout, --root, update, a source)
  foundry-slot-access <word> --root <root> ...          the words of WORDS

/var/lib/foundry-slot/<slot folder>.json, written by slot-keys.py as root, says which keys a slot
has and which games its user owns. It is read again for every command, so a key that was taken
away starts nothing more, also over a connection that is still open.
"""
import argparse
import fcntl
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

ACCESS = "/var/lib/foundry-slot"
BUSY_RC = 75
BUSY = "foundry_coordinator[.]|slot-checkout|/blender/blender|robloxstudio-mcp|studio-mcp-official"
IMAGE, LABEL = "foundry/studio-slot", "org.foundry.release"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
       "HOME": os.path.expanduser("~"), "GIT_CONFIG_COUNT": "2",
       # a push or a checkout on the host starts no program a repository names
       "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
       "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false"}
# foundry-slot's options a user's workstation may give, per command: name -> takes a value
SLOT_WORDS = {"status": {}, "idle": {}, "spec-check": {"--json": 0, "--slots": 1},
              "doctor": {"--project": 1, "--place-id": 1, "--place-ids": 1, "--roblox-user": 1,
                         "--account-only": 0, "--sync": 1, "--push": 0},
              "reseed": {"--project": 1, "--game": 1}}
# what a value may be; an option without its value is never passed on
VALUES = {"--slots": r"[0-9]{1,3}", "--place-id": r"[0-9]{1,20}", "--place-ids": r"[A-Za-z0-9_][A-Za-z0-9_.=,+-]{0,400}",
          "--roblox-user": r"[0-9]{1,20}", "--sync": r"rojo|mcp_push|manual"}


class Refused(Exception):
    pass


def slots(key: str) -> list:
    """The slots this key may use now: [{root, container, user, who, games, projects}]. The container's
    name and user come from the file only root writes (slot-keys.py), as this program's own does."""
    out, me = [], os.stat(os.path.abspath(__file__)).st_uid
    for p in sorted(glob.glob(ACCESS + "/*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                st = os.fstat(f.fileno())
                d = json.load(f)
            mine = [k for k in d["keys"] if k["fp"] == key]
            if not mine or st.st_uid != me or st.st_mode & 0o022:
                continue
            env = env_file(d["root"] + "/slot.env")
            s = {"root": d["root"], "id": env.get("FOUNDRY_SLOT", ""), "games": list(d["games"]), "projects": list(d["projects"]),
                 "container": d["container"], "user": d["user"], "who": str(mine[0].get("who") or "?"),
                 "project": env.get("FOUNDRY_PROJECT") or "animaluprising",
                 "lanes": "lanes" in env.get("COMPOSE_FILE", "")}
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if NAME.fullmatch(s["container"]) and NAME.fullmatch(s["user"]) and s["user"] != "root":
            out.append(s)
    return out


def env_file(path: str) -> dict:
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            k, eq, v = line.strip().partition("=")
            if eq and not k.startswith("#"):
                out[k] = v.strip("'\"")
    return out


def usable(s: dict) -> dict:
    """The slot, when what runs in it is this user's: slot.env and the container itself name one of
    their games, and it holds no other project's lane store."""
    rc, said = out("docker", "inspect", "-f", "{{range .Config.Env}}env {{println .}}{{end}}"
                   "{{range .Mounts}}mount {{println .Destination}}"
                   '{{if ne .Type "volume"}}bind {{.RW}} {{println .Source}}{{end}}{{end}}'
                   "{{with .HostConfig}}{{if .Privileged}}opens a privileged container{{println}}{{end}}"
                   "{{range .CapAdd}}opens the right {{println .}}{{end}}"
                   "{{range .SecurityOpt}}opens the option {{println .}}{{end}}"
                   "{{range .GroupAdd}}opens the group {{println .}}{{end}}"
                   "{{range .DeviceCgroupRules}}opens the devices {{println .}}{{end}}"
                   "{{range .Devices}}device {{println .PathOnHost}}{{end}}"
                   "space network {{println .NetworkMode}}space process {{println .PidMode}}"
                   "space memory {{println .IpcMode}}space user {{println .UsernsMode}}{{end}}",
                   s["container"])
    if rc and "No such" not in said:
        raise Refused(f"docker does not answer about {s['container']}")
    said = said.splitlines()
    runs = [x[17:] for x in said if x.startswith("env SLOT_PROJECT=")] or ["animaluprising"]
    for p in [s["project"]] + (runs[-1:] if not rc else []):
        if p not in s["projects"]:
            raise Refused(f"the slot still serves {p}: it is not ready for you yet")
    if s["lanes"] or "mount /srv/foundry-lanes" in said:
        raise Refused("agent lanes are on for this slot: a user's key does not work on it")
    # what the compose files give it, and nothing else of the host
    own = [f"bind false {s['root']}/{x}" for x in ("foundry", "slot-key", *(g + ".git" for g in s["games"]))]
    opens = [x[6:] for x in said if x.startswith("opens ")] \
        + ["the host folder " + x.split(" ", 2)[-1] for x in said if x.startswith("bind ") and x not in own] \
        + ["the device " + x[7:] for x in said if x.startswith("device ") and x[7:].strip() != "/dev/dri"] \
        + [f"another {x.split()[1]} space" for x in said if re.match(r"space \w+ (host|container:|ns:)", x)]
    if opens:
        raise Refused(f"the slot's container is not closed off from its host ({opens[0]})")
    return s


def out(*argv, timeout=120) -> tuple:
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=ENV, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: no answer after {timeout} s"
    return r.returncode, r.stdout.decode("utf-8", "replace")


def run(*argv) -> int:
    """Run it with this connection's own input and output; it ends when the connection does."""
    p = subprocess.Popen(argv, env=ENV)
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, lambda *_: p.terminate())
    return p.wait()


# ---------------------------------------------------------------- what may be asked

def of(have: list, field: str, value: str) -> dict:
    for s in have:
        if s[field] == value:
            return s
    raise Refused(f"no slot of yours here has {field} {value!r}")


def answer(cmd: str, have: list) -> int:
    try:
        a = shlex.split(cmd)
    except ValueError:
        raise Refused("the command cannot be read")
    if not a:
        raise Refused("no shell: this key runs Foundry's slot commands only")
    if a[:2] == ["docker", "exec"]:
        rest = a[2:]
        stdin = rest[:1] == ["-i"]
        rest = rest[1:] if stdin else rest
        if len(rest) < 2 or rest[0].startswith("-"):
            raise Refused("docker exec takes -i, the slot's container and a command")
        s = usable(of(have, "container", rest[0]))
        return run("docker", "exec", *(["-i"] if stdin else []), "-u", s["user"], s["container"], *rest[1:])
    if a[0] == "git-receive-pack" and len(a) == 2:
        root, _, name = a[1].rpartition("/")
        s = usable(of(have, "root", root))
        if name != "foundry.git" and name not in [g + ".git" for g in s["games"]]:
            raise Refused(f"{name} is not a copy of a game of yours")
        return run("git", "receive-pack", s["root"] + "/" + name)
    if a[0] == "foundry-slot" and len(a) > 1:
        return foundry_slot(a[1], a[2:], have)
    if a[0] == "foundry-slot-access" and len(a) > 1 and a[1] in WORDS:
        return word(a[1], a[2:], have)
    raise Refused(f"{a[0][:60]}: not one of Foundry's slot commands. Agent lanes, image updates and "
                  "changes of the host need an admin's workstation")


def foundry_slot(cmd: str, args: list, have: list) -> int:
    if cmd not in SLOT_WORDS:
        raise Refused(f"foundry-slot {cmd[:40]} is for an admin")
    opts, i = {}, 0
    while i < len(args):
        n = args[i]
        takes = 1 if n in ("--root", "--slot") else SLOT_WORDS[cmd].get(n)
        if takes is None:
            raise Refused(f"foundry-slot {cmd} {n[:40]} is for an admin")
        if takes and i + 1 >= len(args):
            raise Refused(f"{n} needs a value")
        v = args[i + 1] if takes else ""
        if takes and v and not re.fullmatch(VALUES.get(n, r"[A-Za-z0-9/][A-Za-z0-9_./-]{0,127}"), v):
            raise Refused(f"{n}: not a value it takes")
        if v or not takes:
            opts[n] = v
        i += 1 + takes
    root, sid = opts.pop("--root", ""), opts.pop("--slot", "")
    s = of(have, "root", root) if root else of(have, "id", sid)
    if cmd == "reseed":
        game = opts.get("--game") or repo_name(opts.get("--project", ""))
        if opts.get("--project") not in s["projects"] or game not in s["games"]:
            raise Refused("reseed: not a project of yours")
    elif opts.get("--project", s["project"]) not in s["projects"]:
        raise Refused(f"{cmd}: not a project of yours")
    usable(s)
    argv = ["foundry-slot", cmd, "--root", s["root"], *(["--slot", s["id"]] if NAME.fullmatch(s["id"]) else [])]
    return run(*argv, *[x for k, v in opts.items() for x in ([k, v] if v else [k])])


def repo_name(project: str) -> str:
    return "AnimalUprising" if project.lower() in ("", "animaluprising") else project


# ---------------------------------------------------------------- the words

def lock(s: dict, wait: int):
    """The slot's own lock (foundry-slot and the gates take it too); None when it is held."""
    f = open(s["root"] + "/.slot.lock", "a")
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.time() >= end:
                return None
            time.sleep(0.5)


def busy(s: dict) -> str:
    """Why the slot is in use ("" = idle), read as foundry-slot reads it. No answer = in use."""
    for p in sorted(glob.glob(s["root"] + "/slot-busy.*")):
        try:
            until = int(env_file(p).get("until") or 0)
        except (OSError, ValueError):
            until = 0
        if until > time.time():
            return os.path.basename(p)
    c = s["container"]
    rc, st = out("docker", "inspect", "-f", "{{.State.Running}}", c)
    if st.strip() == "false" or "No such" in st:
        return ""
    if st.strip() != "true":
        return f"docker does not answer about {c}"
    rc, said = out("docker", "exec", c, "pgrep", "-f", BUSY)
    if rc == 0:
        return f"a gate, Blender job or Studio MCP runs in {c}"
    return "" if rc == 1 and not said.strip() else f"cannot check the processes in {c} (docker exec rc {rc})"


def put(path: str, text: str) -> int:
    tmp = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return 0


def marker(kind: str, name: str) -> str:
    if not re.fullmatch(r"slot-busy\." + kind + r"\.[A-Za-z0-9_.-]{1,100}", name):
        raise Refused("that is no marker's name")
    return name


def line(v: str) -> str:
    return re.sub(r"[^ -~]", " ", v or "")[:120]


def w_disk(s, a):
    rc, t = out("df", "-P", "-k", s["root"])
    print(t, end="")
    return rc


def w_foundry(s, a):
    d = s["root"] + "/foundry"
    print(out("git", "-C", d, "rev-parse", "--short=12", "HEAD")[1], end="")
    p = d + "/foundry_coordinator/__init__.py"
    if os.path.isfile(p) and not os.path.islink(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            m = re.search(r'^__version__ *= *"(\d+\.\d+\.\d+)"', f.read(200000), re.M)
        print(m.group(1) if m else "")
    return 0


def w_image(s, a):
    rc, i = out("docker", "inspect", "-f", "{{.Image}}", s["container"])
    if rc:
        return 0
    i = i.strip()
    print("IMAGE_ID=" + i)
    for k, what, f in (("STARTED", [s["container"]], "{{.State.StartedAt}}"),
                       ("IMAGE_RELEASE", ["image", i], '{{index .Config.Labels "' + LABEL + '"}}'),
                       ("IMAGE_CREATED", ["image", i], "{{.Created}}")):
        argv = ["docker", "image", "inspect"] if len(what) == 2 else ["docker", "inspect"]
        rc, t = out(*argv, "-f", f, what[-1])
        print(f"{k}={t.strip() if rc == 0 else ''}")
    tag = env_file(s["root"] + "/slot.env").get("SLOT_IMAGE_TAG", "")
    if NAME.fullmatch(tag):
        rc, t = out("docker", "image", "inspect", "-f", "{{.Id}}", f"{IMAGE}:{tag}")
        if rc == 0 and t.strip() != i:
            print("IMAGE_PENDING=" + tag)
    return 0


def w_specs(s, a):
    for d in (s["root"], os.path.dirname(s["root"])):
        p = d + "/specs-result.json"
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                print(f.read(200000))
            break
    return 0


def w_busy(s, a):
    held = lock(s, 1)
    why = busy(s) if held else "the slot lock is held (a gate, a switch or an update)"
    print("BUSY: " + why if why else "SLOT-IDLE")
    return BUSY_RC if why else 0


def w_checkout(s, a):
    """The Foundry this workstation pushed becomes the one the container reads."""
    held = lock(s, 60) if a.idle else None
    why = ("the slot lock is held" if not held else busy(s)) if a.idle else ""
    if why:
        print("BUSY: " + why)
        return BUSY_RC
    d = s["root"] + "/foundry"
    # by its full name: a tag of the same name would win
    for argv in (("fetch", "-q", s["root"] + "/foundry.git", "refs/heads/deploy"),
                 ("-c", "advice.detachedHead=false", "checkout", "-q", "--force", "--detach", "FETCH_HEAD"),
                 ("rev-parse", "--short=12", "HEAD")):
        rc, t = out("git", "-C", d, *argv, timeout=280)
        if rc or argv[0] == "rev-parse":
            print(t, end="")
        if rc:
            return rc
    return 0


def w_mark(s, a):
    held = lock(s, 300) if a.wait else None
    rc = put(s["root"] + "/" + marker("gate", a.name),
               f"until={int(time.time()) + 3600}\nby={line(a.by)}\nowner={a.name}\nproject={line(a.project) or '-'}\n")
    if held:                          # kept until the marker is there
        held.close()
    return rc


def w_lease(s, a):
    return put(s["root"] + "/" + marker("lease", a.name),
               f"until={int(time.time()) + 1500}\nby={line(a.by)}\nowner={line(a.name[16:])}\n")


def w_unmark(s, a):
    try:
        os.remove(s["root"] + "/" + marker("(?:gate|lease)", a.name))
    except FileNotFoundError:
        pass
    return 0


def w_repack(s, a):
    d = f"{s['root']}/{repo_name(s['project'])}.git"
    rc, t = out("git", "-C", d, "gc", "--prune=now", "-q", timeout=4 * 3600)
    if rc == 0:
        rc, t = out("du", "-sh", d, timeout=1800)
        t = t.split("\t")[0] + "\n"
    print(t, end="")
    return rc


def w_trim(s, a):
    """The host's part of the slot clean-up (foundry_coordinator/slot_trim.py, installed beside this
    file): one question as JSON on stdin, for the one copy named here."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slot-trim.py")
    if not os.path.isfile(p):
        raise Refused("trim: not one of Foundry's slot commands on this host yet (setup-host.sh --repair)")
    return run("/usr/bin/python3", "-I", p, "--bare", f"{s['root']}/{repo_name(s['project'])}.git")


WORDS = {"disk": w_disk, "foundry": w_foundry, "image": w_image, "specs": w_specs, "busy": w_busy,
         "checkout": w_checkout, "mark": w_mark, "lease": w_lease, "unmark": w_unmark, "repack": w_repack,
         "trim": w_trim}


def word(name: str, args: list, have: list) -> int:
    p = argparse.ArgumentParser(prog="foundry-slot-access " + name, allow_abbrev=False, add_help=False)
    p.add_argument("--root", required=True)
    for o in ("--name", "--by", "--project"):
        p.add_argument(o, default="")
    for o in ("--idle", "--wait"):
        p.add_argument(o, action="store_true")
    a = p.parse_args(args)
    s = of(have, "root", a.root)
    if name not in ("disk", "specs", "unmark"):
        usable(s)
    return WORDS[name](s, a)


def what(cmd: str, have: list) -> str:
    """The command for the log: which of Foundry's words and for which slot, never the script, a value
    or a word that is none of them."""
    try:
        a = shlex.split(cmd)
    except ValueError:
        return "unreadable"
    if a[:2] == ["docker", "exec"]:
        words, x, known = a[:2], (a[2:] + ["", ""])[1 if a[2:3] == ["-i"] else 0], [s["container"] for s in have]
    elif a[:1] == ["git-receive-pack"]:
        words, x = a[:1], (a[1:] + [""])[0]
        known = [f"{s['root']}/{n}.git" for s in have for n in ("foundry", *s["games"])]
    elif a[:1] in (["foundry-slot"], ["foundry-slot-access"]):
        words, x, known = a[:1], (a[1:] + [""])[0], SLOT_WORDS if a[0] == "foundry-slot" else WORDS
    else:
        return "another command" if a else "no command"
    return line(" ".join([*words, x if x in known else "(not known)"]))


def record(who: str, key: str, cmd: str, result: str, have: list) -> None:
    """One line in the host's journal for each use. No line, no use."""
    rc, said = out("logger", "-t", "foundry-slot-access", "-p", "auth.info", "--",
                   f"{line(who)} ({key}): {what(cmd, have)}: {result}", timeout=20)
    if rc:
        raise Refused(f"the host cannot write its log: {line(said)}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--key", required=True)
    a = p.parse_args(argv)
    cmd, who, have = os.environ.get("SSH_ORIGINAL_COMMAND", ""), "?", []
    try:
        have = slots(a.key)
        who = have[0]["who"] if have else who
        record(who, a.key, cmd, "asked", have)
        if not have:
            raise Refused("this key has no slot here (any more)")
        return answer(cmd, have)
    except Refused as e:
        try:
            record(who, a.key, cmd, "refused", have)
        except Refused:
            pass
        print(f"foundry-slot-access: refused: {e}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    sys.exit(main())
