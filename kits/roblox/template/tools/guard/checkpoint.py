#!/usr/bin/env python3
"""checkpoint.py - self-audit of the RUNNING session (AGENT_RULES §34, PB9).

A session transcript folder (--sessions, or env <ENV_PREFIX>_SESSIONS / GAME_SESSIONS) holds
<id>/<id>.messages.json per session. This tool reads that file (read-only) and tells the agent, in a few lines, whether it is
looping, re-reading, failing edits, fighting the terminal, or running out of context, and
what to do next. It never changes anything.

Coordinator-run sessions. When the coordinator started this session it wrote the session's
id and context zones to .plan/tmp/context_window.json (or left .plan/tmp/kilo_checkpoint.txt).
Then this tool audits THAT session only: a transcript folder with that id, else the
coordinator's own audit of it in .plan/tmp/kilo_checkpoint.txt (at most 10 minutes old).
If neither is readable it skips the transcript audit with a note and VERDICT UNKNOWN; it never
falls back to another (stale) transcript.
Without a coordinator file (a manual run) it audits the newest transcript for this repo only if
that session is running or was written in the last 15 minutes.

Usage (repo root):
  py -3 tools\\guard\\checkpoint.py                 # audit the running session for this repo
  py -3 tools\\guard\\checkpoint.py --window 60     # look at the last 60 tool calls (default 40)
  py -3 tools\\guard\\checkpoint.py --sessions <dir> --session <id>
  py -3 tools\\guard\\checkpoint.py --selftest

Output ends with one line:  VERDICT CONTINUE | VERDICT CAUTION | VERDICT STOP-AND-REPLAN
Exit code: 0 CONTINUE, 1 CAUTION, 2 STOP-AND-REPLAN, 3 no session found / audit skipped (VERDICT UNKNOWN).
"""
import argparse
import collections
import json
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

# Thresholds (tokens are what the model receives per request). Measured on earlier sessions:
# the tool-error rate climbs from ~15/100 calls below 140k to ~25 above 220k, and immediate
# repeats triple above 220k.
# The zones are shares of the session model's USABLE window (context minus the output
# reserve): Amber 75%, Red 90%. The coordinator writes the session's window to
# .plan/tmp/context_window.json at each session start. Without that file (a manual run) the
# fixed numbers below apply.
CTX_AMBER = 140_000
CTX_RED = 190_000
CTX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".plan", "tmp",
                        "context_window.json")
# The coordinator's own audit of its Kilo session (adapter LIVE_CHECKPOINT, refreshed ~2 min).
LIVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".plan", "tmp",
                         "kilo_checkpoint.txt")
LIVE_MAX_AGE = 600        # seconds: older = "KILO-CHECKPOINT pending"
RECENT_MANUAL = 900       # seconds: a manual session this fresh counts as the running one


def context_zones(path=None):
    """(amber, red, usable or None) for this session's model."""
    try:
        with open(path or CTX_FILE, encoding="utf-8") as f:
            doc = json.load(f)
        amber, red = int(doc["amber"]), int(doc["red"])
        if 0 < amber < red:
            return amber, red, int(doc.get("usable") or 0) or None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return CTX_AMBER, CTX_RED, None


def coordinator_session(ctx_path=None, live_path=None):
    """(session_id, source) of the coordinator-run session, or ("", None) for a manual run.
    The id comes from context_window.json; a kilo_checkpoint.txt alone still marks a Kilo
    session (id from its header, else "?")."""
    ctx_path = ctx_path or CTX_FILE
    live_path = live_path or LIVE_FILE
    try:
        with open(ctx_path, encoding="utf-8") as f:
            sid = str(json.load(f).get("session_id") or "").strip()
        if sid:
            return sid, "context_window.json"
    except (OSError, ValueError, AttributeError):
        pass
    if os.path.isfile(live_path):
        m = re.search(r"for session kilo:(\S+)", _read(live_path)[:400])
        return (m.group(1) if m else "?"), "kilo_checkpoint.txt"
    return "", None


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def live_audit(sid, live_path=None, now=None):
    """(text, level, why_not): the coordinator's audit of session `sid` when it is fresh."""
    live_path = live_path or LIVE_FILE
    if not os.path.isfile(live_path):
        return None, None, "no .plan/tmp/kilo_checkpoint.txt yet"
    text = _read(live_path)
    m = re.search(r"for session kilo:(\S+)", text[:400])
    if sid != "?" and (not m or m.group(1) != sid):
        return None, None, "kilo_checkpoint.txt is for session %s, not %s" % (m.group(1) if m else "?", sid)
    age = (now or time.time()) - os.path.getmtime(live_path)
    if age > LIVE_MAX_AGE:
        return None, None, "kilo_checkpoint.txt is %d min old (> %d)" % (age // 60, LIVE_MAX_AGE // 60)
    v = re.findall(r"^VERDICT (CONTINUE|CAUTION|STOP-AND-REPLAN)\s*$", text, re.M)
    if not v:
        return None, None, "kilo_checkpoint.txt has no VERDICT line"
    return text.rstrip(), {"CONTINUE": 0, "CAUTION": 1, "STOP-AND-REPLAN": 2}[v[-1]], ""


def zones_line():
    amber, red, usable = context_zones()
    if not usable:
        return "ZONES (no .plan/tmp/context_window.json) fixed Amber %dk / Red %dk" % (amber // 1000, red // 1000)
    try:
        with open(CTX_FILE, encoding="utf-8") as f:
            handoff = int(json.load(f).get("handoff") or 0)
    except (OSError, ValueError, TypeError):
        handoff = 0
    return "ZONES of %dk usable: Amber %dk (75%%), Red %dk (90%%)%s" % (
        usable // 1000, amber // 1000, red // 1000, (", coordinator handoff %dk" % (handoff // 1000)) if handoff else "")


BIG_FILE_LINES = 300
BIG_FILE_BYTES = 30000  # a 200-line file of 6 KB lines is a big read too
PLAY_TOOLS = ("start_stop_play", "solo_playtest", "multiplayer_playtest")
CHECK_EOL = True  # off in --selftest (it reads the real working tree)


def ts_seconds(ts):
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return ts / 1000.0 if ts > 1e11 else float(ts)
    return None


def audit(calls, msgs, window):
    findings = []  # (level, text, advice)   level: 1 caution, 2 stop
    recent = calls[-window:]

    # --- context size
    last_tok = None
    for m in reversed(msgs):
        if m.get("role") == "assistant":
            last_tok = (m.get("metrics") or {}).get("inputTokens")
            if last_tok:
                break
    amber, red, usable = context_zones()
    of = (" of %dk usable" % (usable // 1000)) if usable else ""
    if last_tok:
        if last_tok >= red:
            findings.append((1, "CONTEXT %dk tokens (RED >= %dk%s): late in the window the error rate "
                             "rises (~1.5x)" % (last_tok // 1000, red // 1000, of),
                             "Finish the current step only: tick it in the plan with its evidence pointer, commit, "
                             "write NEXT: in the plan, then end the turn NOT DONE with `next` (the coordinator "
                             "hands off to a fresh session at 95%). No new whole-file reads, no new captures."))
        elif last_tok >= amber:
            findings.append((0, "CONTEXT %dk tokens (AMBER >= %dk%s)" % (last_tok // 1000, amber // 1000, of),
                             "Prefer outline/--range reads; keep the plan checklist current."))

    # --- identical calls (anywhere in the window) and consecutive repeats
    # A playtest start/stop opens a new VM: the same probe (e.g. a boot check) repeated in different
    # VMs is legitimate, so repeats are only counted within one VM segment. Excess cycling has its own rule.
    groups = collections.defaultdict(list)
    seg = 0
    for c in recent:
        if c["name"].endswith(PLAY_TOOLS):
            seg += 1
            continue
        groups[G.call_key(c)].append((seg, c))
    rep = sorted(((k, v) for k, v in groups.items() if len(v) >= 3), key=lambda kv: -len(kv[1]))
    for k, pairs in rep[:3]:
        v = [c for _, c in pairs]
        n = len(v)
        per_seg = collections.Counter(s for s, _ in pairs)
        same_result = len(set(c["result"][:3000] for c in v)) == 1 and max(per_seg.values()) >= 3
        if same_result:
            findings.append((2, "LOOP: identical call AND identical result x%d in the last %d calls: %s"
                             % (n, len(recent), G.short_call(v[0])),
                             "It told you nothing new %d times. Do not make this call again. Write a STUCK note in "
                             "the plan (tried / saw / next idea) and change approach." % (n - 1)))
        elif n >= 4:
            findings.append((1, "REPEAT: same call x%d in the last %d calls (results differ): %s"
                             % (n, len(recent), G.short_call(v[0])),
                             "If each run is a new VM/state on purpose, fine; otherwise write down what you expect "
                             "to change before the next run."))

    # --- start/stop-play cycling (one session once cycled play 111 times)
    plays = [c for c in recent if c["name"].endswith(PLAY_TOOLS)]
    if len(plays) >= 8:
        findings.append((2, "PLAYTEST CYCLING: %d start/stop/playtest calls in the last %d calls" % (len(plays), len(recent)),
                         "Stop cycling the playtest. Read the console output you already have and fix the "
                         "cause; one fresh VM per hypothesis."))

    # --- error streak at the tail
    tail = calls[-8:]
    nerr = sum(1 for c in tail if c["is_error"])
    streak = 0
    for c in reversed(calls):
        if c["is_error"]:
            streak += 1
        else:
            break
    if streak >= 5 or nerr >= 6:
        findings.append((2, "ERRORS: %d of the last %d calls failed (streak %d)" % (nerr, len(tail), streak),
                         "Stop. Re-read the last error text once, state the cause in one line in the plan, "
                         "then try ONE different approach. Same STOP twice -> BLOCKED (§10)."))
    elif streak >= 2 or nerr >= 3:
        findings.append((1, "ERRORS: %d of the last %d calls failed (streak %d)" % (nerr, len(tail), streak),
                         "Read the error text before the next call; don't retry the same input."))

    # --- failed edits per file
    edit_fail = collections.Counter()
    for c in recent:
        if c["name"] in ("editor", "replace_in_file") and c["is_error"] and c["input"].get("path"):
            edit_fail[G.rel(c["input"].get("path", "?"))] += 1
    for path, n in edit_fail.items():
        lvl = 2 if n >= 3 else 1 if n >= 2 else 0
        if lvl:
            findings.append((lvl, "EDIT FAILS: %d failed edits on %s" % (n, path),
                             "Read just the target range fresh (%s tools/guard/outline.py %s --grep \"<anchor>\"), "
                             "copy old_text from that output exactly, edit one hunk <= 60 lines. Never retype "
                             "old_text from memory. CRLF files: anchor on a single line." % (G.PY, path)))

    # --- oversized edits/writes
    big = [c for c in recent if c["name"] in ("editor", "write_to_file")
           and len(c["input"].get("new_text") or c["input"].get("content") or "") > 6000]
    if big:
        findings.append((1, "BIG EDITS: %d edits/writes over 6000 chars (e.g. %s)" % (len(big), G.rel(big[-1]["input"].get("path", "?"))),
                         "Split into hunks <= 60 lines; new files > 300 lines are written in parts."))

    # --- unobserved terminal completions + re-run of the same command
    unobs = [c for c in recent if c["name"] == "run_commands" and G.UNOBSERVED_RE.search(c["result"])]
    if unobs:
        findings.append((1 if len(unobs) < 3 else 2,
                         "TERMINAL: %d commands whose completion was not observed" % len(unobs),
                         "Never re-run them blind. Run through the logger: %s tools/guard/run.py --name <n> -- <command>, "
                         "then read the log it prints (tmp/guard/cmd/...). EXIT= in the log is the truth." % G.PY))

    # --- re-reads of unchanged files
    reads = collections.defaultdict(list)  # path -> [(ts, ranged)]
    for c in calls:
        if c["name"] != "read_files":
            continue
        for f in c["input"].get("files") or []:
            if isinstance(f, str):  # some transcripts carry bare path strings
                p, ranged = f, False
            elif isinstance(f, dict):
                p, ranged = f.get("path"), ("start_line" in f or "end_line" in f)
            else:
                continue
            if p:
                reads[p].append((ts_seconds(c["ts"]), ranged))
    rereads = []
    for p, lst in reads.items():
        full = [t for t, ranged in lst if not ranged]
        if len(full) < 2:
            continue
        unchanged = None
        try:
            local = p if os.path.isabs(p) else os.path.join(G.ROOT, p)
            if os.path.isfile(local) and full[0] is not None:
                unchanged = os.path.getmtime(local) < full[0]
        except Exception:
            pass
        rereads.append((len(full), G.rel(p), unchanged))
    rereads.sort(reverse=True)
    for n, p, unchanged in rereads[:4]:
        # unchanged=True: pure waste. False: the file was rewritten (lint/log output) - only flag heavy use.
        if unchanged or (unchanged is None and n >= 4) or n >= 8:
            findings.append((1, "RE-READ: %s read whole %dx%s" % (p, n, " (UNCHANGED since the first read)" if unchanged else ""),
                             "Don't read it whole again. Use the plan notes, or outline.py %s --range a:b / --grep." % p))

    # --- whole reads of big files
    bigreads = []
    for c in recent:
        if c["name"] != "read_files":
            continue
        for f in c["input"].get("files") or []:
            if isinstance(f, str):
                f = {"path": f}
            if not isinstance(f, dict) or "start_line" in f or "end_line" in f:
                continue
            p = f.get("path") or ""
            local = p if os.path.isabs(p) else os.path.join(G.ROOT, p)
            try:
                with open(local, "rb") as fh:
                    data = fh.read()
            except Exception:
                continue
            n = data.count(b"\n")
            if n > BIG_FILE_LINES or len(data) > BIG_FILE_BYTES:
                bigreads.append((len(data), n, G.rel(p)))
    if bigreads:
        bigreads.sort(reverse=True)
        findings.append((1, "BIG READS: %d whole reads of files > %d lines or > %d KB (%d KB in all; largest %s, "
                         "%d lines, %d KB)" % (len(bigreads), BIG_FILE_LINES, BIG_FILE_BYTES // 1000,
                                               sum(b[0] for b in bigreads) // 1000, bigreads[0][2], bigreads[0][1],
                                               bigreads[0][0] // 1000),
                         "Outline first: %s tools/guard/outline.py <file>, then --range a:b." % G.PY))

    # --- whole-file line-ending flips in the working tree (hook blocks these at commit)
    try:
        if not CHECK_EOL:
            raise RuntimeError("off")
        import eol as E
        fl = E.flips()
        if fl:
            findings.append((1, "EOL FLIP: %d file(s) changed line endings wholesale vs HEAD (%s)"
                             % (len(fl), ", ".join("%s %s->%s" % (p, h, w) for p, h, w in fl[:3])),
                             "Your write path converted the whole file. Run %s tools/guard/eol.py --fix-all "
                             "now (keeps your edits), and use the editor tool, not Set-Content/Out-File, for these files." % G.PY))
    except Exception:
        pass

    # --- thinking without action (last 6 assistant turns)
    think_only = 0
    seen = 0
    for m in reversed(msgs):
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        seen += 1
        has_tool = any(isinstance(x, dict) and x.get("type") == "tool_use" for x in m["content"])
        if not has_tool:
            think_only += 1
        if seen >= 6:
            break
    if think_only >= 3:
        findings.append((1, "NO-ACTION TURNS: %d of the last 6 turns made no tool call" % think_only,
                         "Decide and act: the next turn is one tool call from the plan's next step."))

    return last_tok, findings


def render(meta, calls, last_tok, findings, window):
    out = []
    out.append("CHECKPOINT session=%s calls=%d window=%d context=%s" % (
        meta.get("session_id", "?"), len(calls), min(window, len(calls)),
        ("%dk" % (last_tok // 1000)) if last_tok else "?"))
    level = max([f[0] for f in findings] + [0])
    if not findings:
        out.append("OK: no loops, re-reads, error streaks or terminal problems in the window.")
    for i, (lvl, text, advice) in enumerate(sorted(findings, key=lambda f: -f[0]), 1):
        tag = {0: "NOTE", 1: "WARN", 2: "STOP"}[lvl]
        out.append("%d. %s %s" % (i, tag, text))
        out.append("   -> %s" % advice)
    verdict = {0: "CONTINUE", 1: "CAUTION", 2: "STOP-AND-REPLAN"}[level]
    if level == 2:
        out.append("STOP-AND-REPLAN means: (1) no more calls on the current approach; (2) append to the plan:")
        out.append("   ### STUCK <n>  tried: ... | saw: <the error line> | cause (best guess): ... | next: <one different approach>")
        out.append("   (3) do that one approach. The same STOP finding twice -> status BLOCKED (§10): commit safe work, report, stop.")
    out.append("VERDICT %s" % verdict)
    return "\n".join(out), level


def main(argv=None):
    G.force_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sessions")
    ap.add_argument("--session")
    ap.add_argument("--window", type=int, default=40)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    sdir = G.sessions_dir(a.sessions)
    sid, source = ("", None) if a.session else coordinator_session()
    if sid:
        # A coordinator-run session: audit exactly that one, never another (stale) transcript.
        if sdir and sid != "?" and os.path.isdir(os.path.join(sdir, sid)):
            return _audit_dir(os.path.join(sdir, sid), a.window)
        text, level, why = live_audit(sid)
        if text is not None:
            print(text)
            return level
        print("CHECKPOINT session=kilo:%s (from %s): transcript audit SKIPPED - %s. checkpoint.py never "
              "falls back to another transcript for a coordinator-run session." % (sid, source, why))
        print(zones_line())
        print("-> Note 'KILO-CHECKPOINT pending (coordinator audit)' in the plan and continue; the coordinator "
              "audits this session into .plan/tmp/kilo_checkpoint.txt about every two minutes.")
        print("VERDICT UNKNOWN")
        return 3
    if not sdir:
        print("CHECKPOINT no session transcript folder found (set <ENV_PREFIX>_SESSIONS / GAME_SESSIONS or pass --sessions)")
        print("VERDICT UNKNOWN")
        return 3
    d = G.find_session(sdir, a.session)
    if not d:
        print("CHECKPOINT no session for this repo under %s" % sdir)
        print("VERDICT UNKNOWN")
        return 3
    if not a.session:
        meta, _ = G.load_session(d)
        age = time.time() - os.path.getmtime(os.path.join(d, os.path.basename(d) + ".messages.json"))
        if meta.get("status") != "running" and age > RECENT_MANUAL:
            print("CHECKPOINT newest session %s is not running (status %s, last written %d min ago): "
                  "not audited. Pass --session <id> to audit it on purpose." % (
                      os.path.basename(d), meta.get("status"), age // 60))
            print("VERDICT UNKNOWN")
            return 3
    return _audit_dir(d, a.window)


def _audit_dir(d, window):
    meta, msgs = G.load_session(d)
    calls = G.iter_calls(msgs)
    last_tok, findings = audit(calls, msgs, window)
    text, level = render(meta, calls, last_tok, findings, window)
    print(text)
    return level


# ------------------------------------------------------------------ self-test
def _mk_session(tmp, sid, msgs, status="running"):
    d = os.path.join(tmp, sid)
    os.makedirs(d)
    with open(os.path.join(d, sid + ".json"), "w") as f:
        json.dump({"session_id": sid, "status": status, "cwd": G.ROOT}, f)
    with open(os.path.join(d, sid + ".messages.json"), "w") as f:
        json.dump({"messages": msgs}, f)
    return d


def _run_main(argv):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(argv)
    return code, buf.getvalue()


def _call(i, name, inp, result, tokens=50_000, ts=1791693309859):
    return [
        {"role": "assistant", "ts": ts + i, "metrics": {"inputTokens": tokens},
         "content": [{"type": "tool_use", "id": "t%d" % i, "name": name, "input": inp}]},
        {"role": "user", "ts": ts + i, "content": [{"type": "tool_result", "tool_use_id": "t%d" % i, "name": name,
                                                   "content": result}]},
    ]


def selftest():
    global CHECK_EOL
    CHECK_EOL = False
    tmp = tempfile.mkdtemp(prefix="guard_ck_")
    ok = True
    try:
        # clean session
        msgs = []
        for i in range(10):
            msgs += _call(i, "run_commands", {"commands": ["echo %d" % i]}, "ok %d" % i)
        _mk_session(tmp, "s_clean", msgs)
        # looping + failing session
        bad = []
        for i in range(6):
            bad += _call(i, "run_commands", {"commands": ["git status"]},
                         "[Command completion could not be observed; ...]", tokens=200_000)
        for i in range(6, 9):
            bad += _call(i, "editor", {"path": "c:\\x\\STATE.md", "old_text": "a", "new_text": "b"},
                         '{"error":"No replacement performed: text not found","success":false}', tokens=200_000)
        _mk_session(tmp, "s_bad", bad)
        for sid, want in (("s_clean", 0), ("s_bad", 2)):
            meta, m = G.load_session(os.path.join(tmp, sid))
            calls = G.iter_calls(m)
            tok, f = audit(calls, m, 40)
            text, lvl = render(meta, calls, tok, f, 40)
            good = (lvl == want)
            print("SELFTEST %s %s (verdict level %d, want %d)" % ("PASS" if good else "FAIL", sid, lvl, want))
            if not good:
                print(text)
            ok = ok and good
        meta, m = G.load_session(os.path.join(tmp, "s_bad"))
        _, f = audit(G.iter_calls(m), m, 40)
        joined = " ".join(x[1] for x in f)
        for needle in ("LOOP", "TERMINAL", "EDIT FAILS", "CONTEXT"):
            good = needle in joined
            print("SELFTEST %s finding %s detected" % ("PASS" if good else "FAIL", needle))
            ok = ok and good
        ok = _selftest_kilo(tmp) and ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("SELFTEST checkpoint %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def _selftest_kilo(tmp):
    """Coordinator-run sessions: never a stale transcript; the named session or a skip."""
    global CTX_FILE, LIVE_FILE
    old = (CTX_FILE, LIVE_FILE)
    ok = True
    sdir = os.path.join(tmp, "sessions")
    os.makedirs(sdir)
    stale = _mk_session(sdir, "manual_stale", [], status="failed")
    msgs = os.path.join(stale, "manual_stale.messages.json")
    os.utime(msgs, (time.time() - 7200, time.time() - 7200))

    def expect(label, want_code, needles, absent=()):
        code, out = _run_main(["--sessions", sdir])
        good = code == want_code and all(n in out for n in needles) and not any(n in out for n in absent)
        print("SELFTEST %s %s (exit %d, want %d)" % ("PASS" if good else "FAIL", label, code, want_code))
        if not good:
            print(out)
        return good

    try:
        CTX_FILE = os.path.join(tmp, "context_window.json")
        LIVE_FILE = os.path.join(tmp, "kilo_checkpoint.txt")
        # manual run, only a stale non-running session: not audited
        ok = expect("manual run: stale session not audited", 3, ["not running", "VERDICT UNKNOWN"],
                    ["CHECKPOINT session=manual_stale"]) and ok
        # Kilo: context file names the session, no live audit yet -> skip with zones, never the stale one
        with open(CTX_FILE, "w", encoding="utf-8") as f:
            json.dump({"session_id": "ses_abc", "usable": 229376, "amber": 172032, "red": 206438,
                       "handoff": 217907}, f)
        ok = expect("kilo: no live audit -> skipped, zones kept", 3,
                    ["SKIPPED", "kilo:ses_abc", "Red 206k", "handoff 217k", "VERDICT UNKNOWN"],
                    ["manual_stale"]) and ok
        # Kilo: the coordinator's audit of ANOTHER session is not used
        with open(LIVE_FILE, "w", encoding="utf-8") as f:
            f.write("# KILO-CHECKPOINT written by the coordinator for session kilo:ses_other\n\n"
                    "CHECKPOINT session=ses_other\nVERDICT CONTINUE\n")
        ok = expect("kilo: audit of another session ignored", 3, ["not ses_abc", "VERDICT UNKNOWN"]) and ok
        # Kilo: the coordinator's fresh audit of THIS session is the verdict
        with open(LIVE_FILE, "w", encoding="utf-8") as f:
            f.write("# KILO-CHECKPOINT written by the coordinator for session kilo:ses_abc\n\n"
                    "CHECKPOINT session=ses_abc\n1. WARN ERRORS: 3 of the last 8 calls failed\nVERDICT CAUTION\n")
        ok = expect("kilo: fresh coordinator audit of this session used", 1, ["WARN ERRORS", "VERDICT CAUTION"]) and ok
        os.utime(LIVE_FILE, (time.time() - 1200, time.time() - 1200))
        ok = expect("kilo: stale coordinator audit -> pending", 3, ["min old", "KILO-CHECKPOINT pending"]) and ok
        # Kilo session that is ALSO a readable session folder with that id: audited directly
        _mk_session(sdir, "ses_abc", _call(1, "run_commands", {"commands": ["echo"]}, "ok"))
        ok = expect("kilo: session folder with that id audited", 0, ["CHECKPOINT session=ses_abc", "VERDICT CONTINUE"]) and ok
    finally:
        CTX_FILE, LIVE_FILE = old
    return ok


if __name__ == "__main__":
    sys.exit(main())
