"""Performance advisor — plain-English diagnosis of everything Foundry measures.

Reads the per-request history (perf_samples), live engine metrics (llama.cpp /
vLLM / Meridian), the event log, backend health, MCP tool metrics and the
config, and turns anything that points at a performance problem into a finding
a non-expert can act on:

    {id, severity: critical|warning|info, title, summary, why, fix: [steps],
     evidence: {label: value}, scope}

Rules are deliberately conservative (minimum sample counts, generous
thresholds) so a finding means something. Each rule is independent; one
failing never hides the others.
"""

from __future__ import annotations

import json
import logging
import statistics
from typing import Optional

from .db import SINCE, since

log = logging.getLogger(__name__)

_SEV_ORDER = {"critical": 0, "warning": 1, "info": 2}
MIN_N = 5


def _pct(vals: list, q: float) -> Optional[float]:
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    return vals[min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))]


def _med(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def _s(ms) -> str:
    if ms is None:
        return "—"
    s = ms / 1000.0
    return f"{s:.1f}s" if s < 120 else f"{s / 60:.1f} min"


def _f(sev, fid, title, summary, why, fix, evidence=None, scope="") -> dict:
    return {"id": fid, "severity": sev, "title": title, "summary": summary, "why": why,
            "fix": fix, "evidence": evidence or {}, "scope": scope}


def backoff_ladder(waits_ms: list) -> Optional[dict]:
    """Do the waits sit on TCP's retransmission-timeout ladder?

    When a packet is lost, Linux resends it after the retransmission timeout
    (RTO: min 200ms on a LAN) and DOUBLES the timeout on every further loss —
    0.2, 0.4 … 6.6, 13.2, 26.4, 52.8s. Real work (queueing, prefill, setup)
    takes a spread of times; waits that land almost exactly on those
    doubling steps are the fingerprint of packets being lost between Foundry
    and the server (MTU mismatch, a flaky link/NIC, VPN or tunnel). Returns
    {share, steps} when >=70% of the >=1s waits are within ~5% of a step."""
    import math
    long_ = [w for w in waits_ms if w and w >= 1000]
    if len(long_) < MIN_N:
        return None
    steps: dict = {}
    hits = 0
    for w in long_:
        x = math.log2(w / 205.0)             # ~205ms = LAN RTO (200ms floor + rtt)
        k = round(x)
        if abs(x - k) <= 0.08:
            hits += 1
            steps[k] = steps.get(k, 0) + 1
    share = hits / len(long_)
    if share < 0.7:
        return None
    return {"share": round(100 * share),
            "steps": [f"{205 * 2 ** k / 1000:.1f}s" for k in sorted(steps, key=steps.get,
                                                                    reverse=True)[:4]]}


# --------------------------------------------------------------------------- #
# per-model history rules                                                     #
# --------------------------------------------------------------------------- #

def _model_rules(model: str, backend: str, rows: list[dict], ctx_len: Optional[int],
                 flavor: str) -> list[dict]:
    out: list[dict] = []
    n = len(rows)
    if n < MIN_N:
        return out
    scope = f"{model} on {backend}" if backend else model
    server = [r for r in rows if r.get("timing_src") == "server"]
    walls = [r.get("wall_ms") or 0 for r in rows]
    wall_total = sum(walls) or 1

    # 1. requests wait at the server before prompt processing
    waits = [max(0.0, r["ttft_ms"] - r["prefill_ms"]) for r in server
             if r.get("ttft_ms") is not None and r.get("prefill_ms") is not None]
    if len(waits) >= MIN_N:
        w50 = _med(waits)
        share = round(100.0 * sum(waits) / wall_total)
        # Foundry -> engine start (llama.cpp prompt_progress): how much of the
        # wait passes BEFORE the engine begins on the prompt.
        starts = [r["start_ms"] for r in server if r.get("start_ms")]
        s50 = _med(starts) if len(starts) >= MIN_N else None
        ladder = backoff_ladder(waits)
        ev = {"median wait": _s(w50), "share of time": f"{share}%", "requests": len(waits)}
        if s50 is not None:
            ev["sent → server starts work (median)"] = _s(s50)
        if ladder:
            ev["waits on the doubling steps"] = f"{ladder['share']}% ({', '.join(ladder['steps'])})"
        # Kernel TCP counters (pool/tcpinfo.py) on the SLOW requests settle
        # whether the wait was on the wire: resends = packet loss; upload
        # stalled on a full receive window = the server not reading; neither
        # = the request arrived promptly and the wait is inside the server.
        slow = [r for r in server if r.get("tcp_retrans") is not None
                and r.get("ttft_ms") is not None and r.get("prefill_ms") is not None
                and r["ttft_ms"] - r["prefill_ms"] >= 5000]
        tcp = None
        if len(slow) >= MIN_N:
            # a 26-53s backoff ladder needs 7-8 resends; 1-2 are normal noise
            lossy = sum(1 for r in slow if (r["tcp_retrans"] or 0) >= 3) / len(slow)
            rwnd50 = _med([r.get("tcp_rwnd_ms") or 0 for r in slow]) or 0
            tcp = ("loss" if lossy >= 0.5 else
                   "not_reading" if rwnd50 >= 0.5 * w50 else "clean")
            ev["slow requests with 3+ TCP resends"] = f"{round(100 * lossy)}%"
            ev["upload stalled on server's receive window (median)"] = _s(rwnd50)
        if w50 >= 10000 and tcp == "clean":
            out.append(_f(
                "critical" if share >= 30 else "warning", "server_intake",
                "llama.cpp takes a long time to pick up each request",
                f"Median {_s(w50)} per request passes before the prompt is processed "
                f"({share}% of all time). The network is clean — no resent packets and "
                f"no stalled upload — so the time is spent inside llama.cpp between "
                f"receiving the request and starting on it.",
                "Before llama.cpp logs 'get_available slot' it parses the JSON, renders "
                "the chat template over the whole conversation (--jinja), tokenizes it "
                "and queues the task. With a long Cline history, a slow custom chat "
                "template, or a busy HTTP thread this can take far longer than the "
                "actual prompt processing.",
                ["Raise llama.cpp's log level for one turn (-lv 4) and compare the "
                 "timestamp of the request's first debug line (chat format / params) "
                 "with 'get_available slot' — that shows whether template+tokenize or "
                 "the task queue is slow.",
                 "Try the model's stock chat template (drop the custom "
                 "'fixed-template' GGUF or --chat-template-file) for one run.",
                 "Try without --reasoning-preserve (keeps every past thinking block in "
                 "the template input) and without --mmproj (routes text through the "
                 "multimodal tokenizer).",
                 "Give the HTTP server more threads (--threads-http 4).",
                 "If Foundry reaches llama.cpp through a published host port (e.g. "
                 ":34200), Docker's port proxy sits in between and these TCP counters "
                 "only see the hop to it — put Foundry and llama.cpp on one Docker "
                 "network and use http://<llama container>:8080/v1 to remove that hop.",
                 "Set a run label before each change so the Performance tab compares them."],
                ev, scope))
        elif w50 >= 10000 and tcp == "not_reading":
            out.append(_f(
                "critical" if share >= 30 else "warning", "server_not_reading",
                "llama.cpp is not reading the request while Foundry sends it",
                f"Median {_s(w50)} per request passes before the prompt is processed; "
                f"most of it the upload is stalled because llama.cpp's receive buffer "
                f"is full — the server isn't reading its socket.",
                "The request (the whole conversation) can't be delivered until the "
                "server reads it. TCP then probes with a doubling timer (0.2s, 0.4s, …), "
                "which is why the waits come in doubling steps.",
                ["Give llama.cpp's HTTP server more threads (--threads-http 4).",
                 "Check the llama.cpp container isn't CPU-starved (docker stats, CPU "
                 "limits/pinning) — the HTTP thread needs a core while the GPUs work.",
                 "Make sure no other client holds llama.cpp's HTTP threads with open "
                 "streams.",
                 "Set a run label before each change so the Performance tab compares them."],
                ev, scope))
        elif w50 >= 10000 and (tcp == "loss" or (tcp is None and ladder)):
            seen = (f"{ladder['share']}% of those waits are almost exactly "
                    f"{', '.join(ladder['steps'])} — each step double the last." if ladder else
                    f"{ev['slow requests with 3+ TCP resends']} of the slow ones had packets "
                    "resent three times or more.")
            out.append(_f(
                "critical" if share >= 30 else "warning", "network_retransmit",
                "Requests are delayed on the network before the server gets them",
                f"Median {_s(w50)} per request passes before the prompt is processed "
                f"({share}% of all time), and " + seen,
                "Real work takes a spread of times. Waits that only ever come in "
                "doubling steps (0.2s × 2, × 2, …) are how TCP behaves when packets get "
                "lost: it resends after 0.2s, then waits twice as long after each further "
                "loss. The big request (the whole conversation, often 0.5 MB+) is stuck "
                "being re-sent before llama.cpp can start. Foundry's clock is accurate "
                "here — it matches the server's own decode timer to milliseconds.",
                ["Check for ASYMMETRIC ROUTING first (the most common cause when the "
                 "two machines are on different subnets): on the llama.cpp host run "
                 "`ip route get <Foundry host IP>`. If it answers via a directly "
                 "connected interface while Foundry reaches it through a router, the "
                 "router only sees half of each connection and stalls big uploads. "
                 "Fix: point the backend URL at the server's address on Foundry's own "
                 "subnet (or give both machines an address on one subnet).",
                 "Test the path MTU from the Foundry host to the llama.cpp host: "
                 "`ping -M do -s 1472 <llama-host>` must succeed (1500-byte MTU). If it "
                 "fails, lower the MTU on the Docker network / VPN / tunnel, or make "
                 "every hop agree (jumbo frames on one side only cause exactly this).",
                 "Watch the retransmit counter while Cline runs: "
                 "`nstat -az TcpRetransSegs TcpExtTCPTimeouts` on the Foundry host — it "
                 "should barely move.",
                 "Compare with a request sent on the llama.cpp host itself (curl to "
                 "localhost): if that starts immediately, the network between the two "
                 "hosts is the problem, not llama.cpp.",
                 "Check the link: cable, NIC offload settings (try `ethtool -K <nic> tso "
                 "off gso off`), Wi-Fi/powerline or a VPN hop between the two machines.",
                 "Set a run label before changing anything, so you can compare."],
                ev, scope))
        elif w50 >= 10000:
            where = ""
            if s50 is not None:
                where = (" Most of it passes before the server starts on the prompt."
                         if s50 >= 0.7 * w50 else
                         " The server starts on the prompt quickly, so the time is spent "
                         "inside llama.cpp before it reports prompt processing.")
            out.append(_f(
                "critical" if share >= 30 else "warning", "server_wait",
                "Requests sit idle at the server before any work starts",
                f"Median {_s(w50)} per request passes before the prompt is even processed "
                f"— {share}% of all time spent on this model." + where,
                "This time is neither reading the prompt nor writing the answer: the "
                "request is waiting on the network or the server is busy with something "
                "else first. It is invisible in tok/s numbers but can be the single "
                "biggest cost.",
                ["Send one request with curl on the llama.cpp host itself and time the "
                 "first token: if it's fast there, the delay is the network between the "
                 "hosts; if it's slow there too, it is inside llama.cpp.",
                 "Check that no other client or abandoned request is using the same slot "
                 "(-np 1 means one request at a time).",
                 "llama.cpp: test one flag at a time — without the speculative draft "
                 "(--spec-type), without --slot-save-path, with --ctx-checkpoints 0.",
                 "llama-swap: make sure the model isn't being swapped out between requests.",
                 "Set a run label on the Performance tab before changing anything, so you "
                 "can compare before/after."],
                ev, scope))

    # 1b. where each turn's time goes (client tool time vs Foundry vs server)
    turns = [r for r in server if r.get("client_gap_ms") is not None]
    if len(turns) >= MIN_N:
        gap50 = _med([r["client_gap_ms"] for r in turns])
        rt50 = _med([r.get("router_ms") for r in turns])
        wt50 = _med([max(0.0, r["ttft_ms"] - r["prefill_ms"]) for r in turns
                     if r.get("ttft_ms") is not None and r.get("prefill_ms") is not None])
        pf50 = _med([r.get("prefill_ms") for r in turns])
        dc50 = _med([r.get("decode_ms") for r in turns])
        by_tool: dict = {}
        for r in turns:
            for t in (r.get("client_tool") or "(text reply)").split(","):
                by_tool.setdefault(t, []).append(r["client_gap_ms"])
        tools_ev = ", ".join(f"{t} {_s(_med(v))}" for t, v in sorted(
            by_tool.items(), key=lambda kv: -_med(kv[1]))[:4])
        ev = {"client (tool run + approval), median": _s(gap50),
              "Foundry prep, median": _s(rt50),
              "sent → first token minus prefill, median": _s(wt50),
              "prefill, median": _s(pf50), "generation, median": _s(dc50),
              "client time by tool (median)": tools_ev, "turns": len(turns)}
        slow_client = gap50 is not None and gap50 >= 20000
        out.append(_f(
            "warning" if slow_client else "info", "turn_breakdown",
            ("The client spends a long time between turns" if slow_client
             else "Where each turn's time goes"),
            (f"Median {_s(gap50)} passes on the client side (running the tool the model "
             f"asked for) before it sends the next request." if slow_client else
             f"Client {_s(gap50)} → Foundry {_s(rt50)} → wait {_s(wt50)} → prefill "
             f"{_s(pf50)} → generation {_s(dc50)} (medians per turn)."),
            "In an agent loop (Cline) every turn is: the client runs a tool, sends the "
            "result, the server reads it and answers. The backend sits idle while the "
            "client works, so its log shows a gap that isn't the server's fault.",
            (["Look at 'client time by tool': slow commands (builds, tests, PowerShell "
              "scripts) are the client's time, not the model's.",
              "In Cline, enable auto-approve for the tools you trust — waiting for a "
              "click counts as client time.",
              "Long-running commands: have the model run them in the background or with a "
              "timeout, or split them."] if slow_client else
             ["Nothing to do — this card explains the timeline. The largest number is the "
              "one to work on."]),
            ev, scope))

    # 2. prompt cache not reused on long conversations
    big = [r for r in rows if (r.get("prompt_tokens") or 0) >= 20000
           and r.get("cache_hit_pct") is not None]
    if len(big) >= MIN_N:
        c50 = _med([r["cache_hit_pct"] for r in big])
        if c50 is not None and c50 < 50:
            out.append(_f(
                "warning", "cache_miss", "The prompt cache is not being reused",
                f"Long prompts reuse only {c50:.0f}% (median) of the previous request's "
                f"cached tokens, so most of the conversation is re-read every turn.",
                "In a multi-turn chat (Cline) each request repeats the whole history; "
                "normally 90%+ comes from the cache and only the new part is processed. "
                "Low reuse means every turn pays for a full prompt read.",
                ["llama.cpp with -np > 1: requests can land on a different slot — use -np 1 "
                 "for a single user.",
                 "Something is changing the start of the prompt each turn (a timestamp in "
                 "a system prompt, a client that rewrites history, a chat template that "
                 "drops earlier reasoning).",
                 "If the context guard is trimming (see its finding), that's expected once "
                 "per block, not every turn."],
                {"median cache reuse": f"{c50:.0f}%", "long requests": len(big)}, scope))

    # 3. slow prompt reading on cache misses
    cold = [r for r in server if (r.get("prefill_tokens") or 0) >= 4000 and r.get("prefill_tps")]
    if len(cold) >= 3:
        p50 = _med([r["prefill_tps"] for r in cold])
        if p50 is not None and p50 < 150:
            out.append(_f(
                "warning", "slow_prefill", "Reading long prompts is slow",
                f"When a large new chunk must be read, the model processes {p50:.0f} tokens/s "
                f"(median) — a 50k-token read takes ~{50000 / max(p50, 1) / 60:.0f} min.",
                "Prompt reading (prefill) is compute-bound; it gets slower as context grows "
                "because attention covers every earlier token.",
                ["llama.cpp: try a larger micro-batch (-ub 1024 or 2048 with -b 2048) if VRAM "
                 "allows; keep flash attention on (-fa on).",
                 "Make sure every layer is on the GPU (-ngl 99) and nothing spills to CPU/RAM.",
                 "Multi-GPU over narrow PCIe links: tensor-split traffic limits prefill; "
                 "compare -sm tensor vs -sm layer.",
                 "Keep conversations shorter (new task / compaction) so less must be re-read."],
                {"median prefill": f"{p50:.0f} tok/s", "cold reads": len(cold)}, scope))

    # 4. generation speed
    dec = [r["decode_tps"] for r in rows if r.get("decode_tps")]
    if len(dec) >= MIN_N:
        d50, d90 = _med(dec), _pct(dec, 0.9)
        if d50 is not None and d50 < 8:
            out.append(_f(
                "warning", "slow_decode", "Answers are generated very slowly",
                f"Median {d50:.1f} tokens/s while writing.",
                "Under ~10 tok/s usually means part of the model runs on the CPU or in "
                "system RAM, or the GPU is shared with other work.",
                ["Check the model fits entirely in VRAM (llama.cpp -ngl 99; Ollama "
                 "'ollama ps' should say 100% GPU).",
                 "Use a smaller quantization or a smaller model if it doesn't fit.",
                 "Stop other GPU workloads on the same card."],
                {"median decode": f"{d50:.1f} tok/s"}, scope))
        elif len(dec) >= 10 and d90 and d50 < 0.6 * d90:
            out.append(_f(
                "info", "decode_variance", "Generation speed varies a lot",
                f"Typical {d50:.0f} tok/s, but the best 10% reach {d90:.0f} tok/s.",
                "The same model on the same hardware normally writes at a steady speed. "
                "Big swings point to sharing (another request or app on the GPU), "
                "thermal throttling, or very long contexts slowing each token.",
                ["Check GPU temperatures and power limits under load.",
                 "Look at the Live tab while it's slow: other models generating or queued "
                 "requests mean contention.",
                 "Long contexts decode slower — compare speed against context size on the "
                 "Performance charts."],
                {"median": f"{d50:.0f} tok/s", "best 10%": f"{d90:.0f} tok/s"}, scope))

    # 5. speculative decoding acceptance
    spec = [r["spec_accept_pct"] for r in rows if r.get("spec_accept_pct") is not None
            and (r.get("draft_n") or 0) > 0]
    if len(spec) >= MIN_N:
        s50 = _med(spec)
        if s50 is not None and s50 < 40:
            out.append(_f(
                "warning", "low_spec", "Speculative decoding is mostly guessing wrong",
                f"Only {s50:.0f}% of drafted tokens are accepted (median).",
                "The draft (MTP head or draft model) proposes tokens the main model then "
                "checks. Below ~40% acceptance the drafting costs more than it saves.",
                ["Lower the draft length (llama.cpp --spec-draft-n-max 2) or turn "
                 "speculation off and compare decode tok/s.",
                 "Use a draft model from the same family/tokenizer as the main model.",
                 "High temperature lowers acceptance; coding at a lower temperature helps."],
                {"median acceptance": f"{s50:.0f}%"}, scope))

    # 6. replies cut at the output limit
    trunc = sum(1 for r in rows if (r.get("finish_reason") or "") == "length")
    if trunc >= 3 or (n >= 10 and trunc / n > 0.05):
        out.append(_f(
            "warning", "truncation", "Replies are being cut off at the output limit",
            f"{trunc} of {n} replies stopped at the output-token limit before finishing.",
            "A cut-off reply is wasted work: a coding client (Cline) then asks the model "
            "to redo it more concisely ('output-token limit reached before a tool call').",
            ["Raise the persona's 'max output tokens' (Personas editor) or Global settings "
             "→ worker_max_tokens (32768 suits coding with reasoning).",
             "If Events (source 'truncation') says the BACKEND stopped it short of that "
             "limit, remove llama.cpp's -n / --n-predict (or llama-swap cmd), or raise "
             "Ollama num_predict.",
             "Reasoning counts toward the limit — a lower reasoning effort leaves more room."],
            {"cut off": f"{trunc}/{n}"}, scope))

    # 7. reasoning dominates the output
    rz = [(r["reasoning_tokens"], r["completion_tokens"]) for r in rows
          if r.get("reasoning_tokens") and r.get("completion_tokens")]
    if len(rz) >= MIN_N:
        share = _med([a / b for a, b in rz if b])
        if share is not None and share > 0.7:
            out.append(_f(
                "info", "reasoning_heavy", "Most output tokens are reasoning",
                f"About {share * 100:.0f}% of each reply is hidden reasoning.",
                "Reasoning improves hard answers but costs time and output budget on "
                "routine steps.",
                ["For routine work (e.g. a Cline Act persona) set reasoning_effort to low or "
                 "off (with 'force'); keep it high for planning personas."],
                {"reasoning share": f"{share * 100:.0f}%"}, scope))

    # 8. conversations near the context window
    if ctx_len:
        mx = max((r.get("prompt_tokens") or 0) for r in rows)
        if mx >= 0.9 * ctx_len:
            out.append(_f(
                "warning", "context_full", "Conversations are filling the context window",
                f"The largest prompt reached {mx:,} of {ctx_len:,} tokens.",
                "Near the limit every turn re-reads a huge prompt, and the context guard "
                "has to drop older messages (the model loses that history).",
                ["Start a new task or let the client compact (Cline: context window setting "
                 "= the persona's context_window).",
                 "Avoid pasting / reading very large files in one go."],
                {"largest prompt": f"{mx:,}", "window": f"{ctx_len:,}"}, scope))

    # 9. cold model loads
    loads = [r["load_ms"] for r in rows if (r.get("load_ms") or 0) > 3000]
    if len(loads) >= 3 and len(loads) / n >= 0.2:
        out.append(_f(
            "warning", "cold_loads", "The model is reloaded often",
            f"{len(loads)} of {n} requests waited for the model to load "
            f"(median {_s(_med(loads))}).",
            "Loading a model into VRAM takes seconds to minutes each time.",
            ["Ollama: raise keep_alive (Global settings → worker_keep_alive, e.g. 30m) and "
             "OLLAMA_MAX_LOADED_MODELS if several models must stay resident.",
             "Avoid alternating between models that don't fit in VRAM together.",
             "llama-swap: set a longer ttl or group models that can co-exist."],
            {"cold loads": f"{len(loads)}/{n}", "median load": _s(_med(loads))}, scope))

    # 10. spiky time-to-first-token
    tt = [r["ttft_ms"] for r in rows if r.get("ttft_ms")]
    if len(tt) >= 10:
        t50, t95 = _med(tt), _pct(tt, 0.95)
        if t95 and t50 and t95 > 20000 and t95 > 4 * t50:
            out.append(_f(
                "info", "ttft_spikes", "Occasional very long waits for the first token",
                f"Usually {_s(t50)}, but 1 in 20 requests waits {_s(t95)} or more.",
                "Occasional long waits come from cache misses (a big prompt read from "
                "scratch), model loads, or queueing behind another request.",
                ["Check the 'wait', 'cache' and 'load' columns for the slow requests on the "
                 "Performance tab.",
                 "Queued requests show on the Live tab (engine: running / queued)."],
                {"typical": _s(t50), "p95": _s(t95)}, scope))

    # 11. estimated timings
    est = sum(1 for r in rows if r.get("timing_src") in ("estimated", "burst"))
    if est / n > 0.5 and flavor not in ("", None):
        out.append(_f(
            "info", "estimated_timing", "Speed numbers for this model are estimates",
            "The server doesn't report its own timings, so Foundry estimates them from "
            "the stream (network and queue time included).",
            "Treat prefill and TTFT numbers as approximate for this backend.",
            ["For exact numbers use a server that reports timings (llama.cpp does; vLLM "
             "exposes them via /metrics, shown on the Live tab)."],
            {"estimated": f"{est}/{n}"}, scope))
    return out


# --------------------------------------------------------------------------- #
# live engine metrics                                                         #
# --------------------------------------------------------------------------- #

def _server_rules(servers: list[dict]) -> list[dict]:
    out: list[dict] = []
    for m in servers or []:
        b, flav = m.get("backend") or "?", m.get("flavor") or ""
        if m.get("metrics_ok") is False and m.get("metrics_error"):
            out.append(_f(
                "info", "no_metrics", "Engine metrics are not available",
                f"{b} doesn't expose /metrics ({str(m['metrics_error'])[:80]}).",
                "Without engine metrics Foundry can't see queueing, KV-cache fill or "
                "preemptions on this server.",
                ["llama.cpp: start with --metrics.", "vLLM exposes /metrics by default."],
                {}, b))
        waiting = m.get("requests_waiting")
        if waiting and waiting > 0:
            out.append(_f(
                "warning", "queued", "Requests are queued behind others right now",
                f"{int(waiting)} request(s) waiting on {b} while "
                f"{int(m.get('requests_running') or 0)} run.",
                "A waiting request makes no progress; to the user it looks like a slow "
                "model.",
                ["llama.cpp -np 1 serves one request at a time: stop other clients using it, "
                 "or raise -np (the context is split between slots).",
                 "Check for abandoned requests (a client that disconnected) on the Live tab."],
                {"waiting": int(waiting), "running": int(m.get("requests_running") or 0)}, b))
        kv = m.get("kv_cache_usage_pct")
        if kv is not None and kv >= 90:
            out.append(_f(
                "warning", "kv_full", "The KV cache is almost full",
                f"{b} KV cache is {kv:.0f}% used.",
                "When it fills, the server must evict or preempt work — requests slow down "
                "or get cut.",
                ["Reduce concurrent requests or context per request.",
                 "vLLM: raise gpu_memory_utilization or lower max_num_seqs; llama.cpp: a "
                 "larger -c (if VRAM allows) or fewer slots."],
                {"KV used": f"{kv:.0f}%"}, b))
        if flav == "vllm" and (m.get("preemptions_total") or 0) > 0:
            out.append(_f(
                "warning", "preemptions", "vLLM is preempting requests",
                f"{int(m['preemptions_total'])} preemption(s) since the server started.",
                "Preempted requests are paused and recomputed later — large slowdowns.",
                ["Lower max_num_seqs or max_model_len, or raise gpu_memory_utilization."],
                {"preemptions": int(m["preemptions_total"])}, b))
        if flav == "vllm" and m.get("prefix_cache_hit_pct") is not None \
                and (m.get("prompt_tokens_total") or 0) > 100000 and m["prefix_cache_hit_pct"] < 30:
            out.append(_f(
                "info", "vllm_prefix", "vLLM prefix cache hit rate is low",
                f"{m['prefix_cache_hit_pct']:.0f}% of prompt tokens come from the prefix cache.",
                "Multi-turn chats should mostly hit the cache.",
                ["Enable --enable-prefix-caching (default on in recent vLLM).",
                 "Keep the start of prompts stable (no per-request timestamps)."],
                {"prefix hits": f"{m['prefix_cache_hit_pct']:.0f}%"}, b))
        if flav == "meridian":
            q = m.get("mean_queue_ms")
            if q and q > 2000:
                out.append(_f(
                    "warning", "meridian_queue", "Claude requests queue inside Meridian",
                    f"Mean queue wait {_s(q)} before Meridian starts a request.",
                    "Meridian limits concurrent Claude sessions; extra requests wait.",
                    ["Avoid running several Claude-heavy clients at once.",
                     "Check Meridian's concurrency settings / profiles."],
                    {"mean queue": _s(q)}, b))
            tot, bad = m.get("requests_total") or 0, m.get("requests_failed") or 0
            if tot >= 20 and bad / tot > 0.1:
                out.append(_f(
                    "warning", "meridian_errors", "Many Claude requests fail",
                    f"{int(bad)} of {int(tot)} Meridian requests returned an error.",
                    "Failed requests are retried or failed over — slow and wasteful.",
                    ["Usually rate limits (429) or an expired login: check the Meridian card "
                     "on Backends → Pool and the Claude usage window."],
                    {"failed": f"{int(bad)}/{int(tot)}"}, b))
    return out


# --------------------------------------------------------------------------- #
# events, backends, config, MCP                                               #
# --------------------------------------------------------------------------- #

def _event_rules(db, hours: float) -> list[dict]:
    out: list[dict] = []
    win = tuple(since(hours)[1])

    def count(where: str, *params) -> int:
        row = db.query_one(
            f"SELECT COUNT(*) AS n FROM event_log WHERE {SINCE} "
            f"AND {where}", (*win, *params)) or {}
        return int(row.get("n") or 0)
    unhealthy = count("source='backend_pool' AND message LIKE '%marked unhealthy%'")
    if unhealthy:
        out.append(_f(
            "critical" if unhealthy >= 3 else "warning", "backend_flap",
            "A backend keeps going offline",
            f"Backends were marked unhealthy {unhealthy} time(s) in this window.",
            "Requests to an offline backend fail over or error; a flapping server "
            "usually crashed, ran out of memory, or was too busy to answer health checks.",
            ["Check the server's logs around those times (Events tab shows when).",
             "Out-of-memory crashes: lower context (-c), batch size, or use a smaller "
             "quantization."],
            {"times": unhealthy}))
    stalls = count("source='routing' AND message LIKE '%produced no output%'")
    if stalls:
        out.append(_f(
            "warning", "stalls", "Models went silent and were abandoned",
            f"{stalls} call(s) produced no output for the stall timeout and were cut.",
            "A silent model is either stuck, queued, or reading an enormous prompt.",
            ["If it was a very long prompt read, raise the stall timeout (Global settings)."
             " Otherwise check the server — a hung request or a full queue."],
            {"stalled calls": stalls}))
    import re
    cut_rows = db.query(
        f"SELECT message FROM event_log WHERE {SINCE} "
        "AND source='truncation'", win)
    short = []
    for r in cut_rows:
        m = re.search(r"cut at (\d+) output tokens \(cap sent (\d+)\)", r["message"] or "")
        if m and int(m.group(1)) < 0.9 * int(m.group(2)):
            short.append((int(m.group(1)), int(m.group(2))))
    if short:
        got = statistics.median(a for a, _ in short)
        cap = max(b for _, b in short)
        out.append(_f(
            "critical", "backend_output_cap", "The server cuts replies shorter than Foundry allows",
            f"{len(short)} reply(ies) stopped at ~{int(got):,} tokens although Foundry allowed "
            f"{cap:,}.",
            "The backend has its own output limit, so raising Foundry's does nothing — "
            "and the cut replies (often unfinished tool calls) have to be redone.",
            ["llama.cpp: remove -n / --n-predict from the server command (or set -1), "
             "including llama-swap cmd lines.",
             "Ollama: raise num_predict in the model / Modelfile.",
             "Or the context filled up mid-reply: check the context window vs prompt size."],
            {"cut at": f"~{int(got):,}", "Foundry limit": f"{cap:,}", "replies": len(short)}))
    tiny = []
    for r in cut_rows:
        m = re.search(r"cut at (\d+) output tokens \(cap sent (\d+), client cap\)",
                      r["message"] or "")
        if m and int(m.group(2)) < 4096:
            tiny.append(int(m.group(2)))
    if tiny:
        out.append(_f(
            "warning", "client_output_cap", "The client asked for very short replies",
            f"{len(tiny)} reply(ies) were cut at a limit the CLIENT sent "
            f"(median ~{int(statistics.median(tiny)):,} tokens), not Foundry's or the server's.",
            "Cline asks for \"context window minus its prompt estimate\". When it thinks the "
            "context is nearly full it asks for only a few hundred tokens, and the reply "
            "(often a tool call) is cut. Its estimate counts screenshots by their base64 "
            "size, so one image can make a 262k window look full.",
            ["Type /compact, or send a message without an image so the screenshot can be "
             "folded into the summary.",
             "Crop screenshots to the part that matters before attaching them.",
             "Start a new Cline task per sprint; carry state in a file."],
            {"client caps": len(tiny)}))
    guard = count("source='context'")
    if guard >= 3:
        out.append(_f(
            "info", "context_guard", "Conversations are being trimmed to fit",
            f"The context guard trimmed {guard} request(s).",
            "Trimming keeps requests inside the window. Old tool rounds are collapsed into a "
            "TOOL LEDGER (one line per call with a result excerpt and sha1), and every typed "
            "prompt is kept, but the model no longer sees the full old outputs. With Cline it "
            "usually means one task has grown past what Cline's own compaction can fold: Cline "
            "never summarizes past your latest typed prompt, so a long single-prompt tool loop "
            "(or many sprints in one task) keeps growing.",
            ["Start a NEW Cline task per sprint or milestone; carry state in a file "
             "(e.g. docs/STATE.md: done / in progress / evidence), not in the chat history.",
             "Tell the model to record verification evidence in a file after each item "
             "(e.g. docs/evidence/<sprint>.md). Files survive every compaction and trim.",
             "Keep tool output small: ask for filtered commands (Select-Object -First N, "
             "Select-String, git diff --stat) instead of dumping whole files or logs.",
             "Let Cline use subagents for broad read-only research: their reads stay in the "
             "subagent's own context, not the main task's.",
             "During a long run, typing a short message (\"continue\") lets Cline's own "
             "compaction fold the earlier loop.",
             "Leave Cline's Auto Compact on (Agentic) and its context window at the real "
             "value; see docs/CLINE.md for a ready-made .clinerules."],
            {"trimmed requests": guard}))
    fo = db.query_one(
        f"SELECT COUNT(*) AS n FROM request_log WHERE {SINCE} "
        "AND guardrail_events LIKE '%failover:%'", win) or {}
    if int(fo.get("n") or 0) >= 3:
        out.append(_f(
            "warning", "failovers", "Requests keep failing over to another model",
            f"{fo['n']} request(s) had to switch models after the first one failed.",
            "Each failover costs a failed attempt first — and the answer comes from a "
            "different model than intended.",
            ["The failover line in the client says why; the Events tab lists the backend "
             "errors. Fix the failing backend (crash, OOM, auth)."],
            {"failovers": int(fo["n"])}))
    return out


def _backend_rules(svc) -> list[dict]:
    from .client_auth import held_to
    out, held = [], bool(held_to())       # client_auth.ERROR_LINES
    for b in getattr(svc.pool, "backend_status", lambda: [])() or []:
        if b.get("enabled") is False:
            continue                      # parked on purpose — not a problem
        if not b.get("healthy"):
            out.append(_f(
                "critical", "backend_down", f"Backend {b['name']} is offline",
                f"{b['name']} isn't answering health checks: "
                f"{(not held and b.get('last_error') or 'no detail')[:120]}.",
                "Its models can't serve requests; personas fall back to other models.",
                ["Check the server is running and reachable from Foundry (URL / port / "
                 "firewall).", "Look at its logs for crashes or out-of-memory errors."],
                {"url": b.get("url")}, b["name"]))
    return out


def _config_rules(svc) -> list[dict]:
    out = []
    cfg = svc.config_store.config
    bc, pool = cfg.agent_brain, cfg.backend_pool
    stall = int(getattr(bc, "direct_stream_stall_seconds", 0) or 0)
    if stall and pool.request_timeout_seconds <= stall:
        out.append(_f(
            "warning", "timeouts_order", "Backend read timeout is shorter than the stall timeout",
            f"Read timeout {pool.request_timeout_seconds}s ≤ stall timeout {stall}s.",
            "The read timeout fires first and ends the request with an error, skipping "
            "the stall watchdog's clean failover.",
            ["Set Global settings → backend read timeout above the stall timeout "
             "(e.g. 1200 vs 900)."],
            {"read timeout": f"{pool.request_timeout_seconds}s", "stall": f"{stall}s"}))
    direct = [p for p in svc.personas.list(enabled_only=True)
              if (p.get("execution_mode") or "") == "direct"]
    if direct and not bc.direct_stream:
        out.append(_f(
            "info", "no_direct_stream", "Live streaming is off for coding clients",
            "direct_stream is disabled, so Cline / OpenCode get the whole answer at once.",
            "Without streaming there's no live output, no stall detection and no "
            "tool-call progress.",
            ["Global settings → direct_stream ✓."]))
    if (bc.heartbeat_seconds or 0) <= 0 or (bc.direct_stream and not bc.direct_stream_heartbeat_seconds):
        out.append(_f(
            "warning", "no_heartbeat", "Keep-alive is off",
            "A heartbeat interval is 0.",
            "Reverse proxies (Cloudflare ~100s, NPM) drop connections that send nothing "
            "while a model reads a long prompt.",
            ["Global settings → heartbeat / ds heartbeat = 10."]))
    if (bc.worker_max_tokens or 0) < 16384:
        out.append(_f(
            "info", "small_output_cap", "The global output limit is small",
            f"worker_max_tokens = {bc.worker_max_tokens}.",
            "Reasoning models plus large file edits often need more; replies get cut.",
            ["Raise Global settings → worker_max_tokens to 32768 (or per persona)."]))
    for p in svc.personas.list(enabled_only=True):
        try:
            cw = int(p.get("context_window") or 0)
            allow = json.loads(p.get("model_allowlist") or "[]")
        except (TypeError, ValueError):
            continue
        for mid in allow if isinstance(allow, list) else []:
            ml = (svc.registry.get(mid) or {}).get("context_length")
            if cw and ml and cw > int(ml):
                out.append(_f(
                    "warning", "persona_ctx_too_big",
                    f"{p['virtual_name']} claims more context than its model has",
                    f"context_window {cw:,} but {mid} serves {int(ml):,}.",
                    "Clients size conversations from the persona; the server will reject "
                    "or truncate what doesn't fit.",
                    [f"Set {p['virtual_name']}'s context_window to {int(ml):,}, or start the "
                     "server with a larger context."],
                    {"persona": f"{cw:,}", "server": f"{int(ml):,}"}, p["virtual_name"]))
    return out


def _mcp_rules(db, hours: float) -> list[dict]:
    out = []
    try:
        from . import mcp_metrics
        s = mcp_metrics.summary(db, hours)
    except Exception:
        return out
    for t in s.get("by_tool") or []:
        if t.get("calls", 0) < MIN_N:
            continue
        if (t.get("error_pct") or 0) >= 20:
            out.append(_f(
                "warning", "mcp_errors", f"Tool {t['tool']} fails often",
                f"{t['errors']} of {t['calls']} calls failed ({t['error_pct']}%).",
                "Failed tool calls waste a model turn and often trigger retries.",
                ["See MCP Metrics → recent calls for the error; fix or disable the tool."],
                {"errors": f"{t['error_pct']}%"}, f"{t['server']}/{t['tool']}"))
        elif (t.get("p95_ms") or 0) >= 30000:
            out.append(_f(
                "info", "mcp_slow", f"Tool {t['tool']} is slow",
                f"1 in 20 calls takes {_s(t['p95_ms'])} or more.",
                "The model waits for every tool result before continuing.",
                ["Check the tool's server; raise its timeout only if the work is legitimately "
                 "long (media generation)."],
                {"p95": _s(t["p95_ms"])}, f"{t['server']}/{t['tool']}"))
    return out


# --------------------------------------------------------------------------- #

ADVISOR_KEEP_SECONDS = 45.0


def _gather(svc, hours: float) -> tuple[list, int]:
    """The findings read from history, and how many requests were looked at. Runs on a
    worker thread and reads on the second connection (v0.181.133: a day of samples on
    the event loop was a 2.7 s pause each time Live or the overview asked)."""
    db = svc.db.reader() if hasattr(svc.db, "reader") else svc.db
    findings: list[dict] = []
    rows = db.query(
        "SELECT model, backend, prompt_tokens, prefill_tokens, completion_tokens, "
        "reasoning_tokens, cached_tokens, draft_n, decode_tps, prefill_tps, prefill_ms, "
        "ttft_ms, wall_ms, load_ms, cache_hit_pct, spec_accept_pct, finish_reason, timing_src, "
        "headers_ms, start_ms, tcp_retrans, tcp_rwnd_ms, client_gap_ms, client_tool, router_ms, "
        f"decode_ms FROM perf_samples WHERE {SINCE}", since(hours)[1])
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["model"], r["backend"] or ""), []).append(r)
    flavors = {b.get("name"): (b.get("flavor") or b.get("type") or "")
               for b in (getattr(svc.pool, "backend_status", lambda: [])() or [])}
    for (model, backend), rs in groups.items():
        try:
            ctx = (svc.registry.get(model) or {}).get("context_length")
            findings += _model_rules(model, backend, rs, int(ctx) if ctx else None,
                                     flavors.get(backend, ""))
        except Exception:
            log.exception("perf advisor: model rules failed for %s", model)
    for fn in (lambda: _event_rules(db, hours), lambda: _backend_rules(svc),
               lambda: _config_rules(svc), lambda: _mcp_rules(db, hours)):
        try:
            findings += fn()
        except Exception:
            log.exception("perf advisor rule group failed")
    return findings, len(rows)


async def _wrong_kind_rules(svc) -> list[dict]:
    """A saved backend whose kind does not fit the server that answers (v0.181.403)."""
    from .usage_guard import wrong_kind
    out = []
    for name, s in (getattr(svc.pool, "backends", None) or {}).items():
        why = await wrong_kind(svc, s.config)
        if why:
            out.append(_f(
                "warning", "backend_kind", f"Backend {name} is set to the wrong kind", why,
                "The router treats it as Anthropic's own API: it reads no usage windows for it "
                "and counts its calls as paid per token.",
                ["Backends -> Edit: change the kind of server to Meridian (Claude subscription) "
                 "and switch on 'keep one Claude session per conversation'."],
                {"kind": s.config.type}, name))
    return out


async def advise(svc, hours: float = 24) -> dict:
    """Kept for 45 s per window: Live asks every few seconds."""
    import asyncio
    import time

    from .client_auth import held_to
    cache = svc.__dict__.setdefault("_advisor_cache", {})
    key = (hours, bool(held_to()))
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < ADVISOR_KEEP_SECONDS:
        return hit[1]
    findings, analysed = await asyncio.to_thread(_gather, svc, hours)
    try:
        findings += _server_rules(await svc.pool.server_metrics())
    except Exception:
        log.exception("perf advisor: server rules failed")
    try:
        findings += await _wrong_kind_rules(svc)
    except Exception:
        log.exception("perf advisor: backend kinds failed")
    findings.sort(key=lambda f: (_SEV_ORDER.get(f["severity"], 9), f["title"]))
    out = {"hours": hours, "requests_analysed": analysed, "findings": findings,
           "counts": {s: sum(1 for f in findings if f["severity"] == s)
                      for s in ("critical", "warning", "info")}}
    cache[key] = (time.monotonic(), out)
    return out
