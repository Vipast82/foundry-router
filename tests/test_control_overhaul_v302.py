"""v0.181.302 control-center overhaul: the action inbox (what needs the owner, most
urgent first, folded so nothing is listed twice), the queue lanes (reorder only what
has not started, through queue_reorder, optimistic then confirmed or rolled back),
the live strip above a transcript (what the session is doing, files, tokens, heat)
and the phone layout (bottom bar, 44 px targets). The page's own logic runs in node
against the real inline script."""

import json
import re
import shutil

import pytest

from tests.test_control_ui import PAGE, _script
from tests.test_control_ui_behavior import between, run_js

node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
HOSTILE = "<script>alert(1)</script><img src=x onerror=alert(1)>"


def _inbox(tmp_path, src_js: str):
    s = _script()
    return run_js(tmp_path, between(s, "/*inbox-start*/", "/*inbox-end*/") + """
const src = """ + src_js + """;
const items = inboxItems(src);
console.log(JSON.stringify({items: items.map(i => ({id: i.id, kind: i.kind, urgency: i.urgency, needsYou: i.needsYou,
  folded: (i.alerts || []).map(a => a.alert_id), title: i.title})), badge: inboxBadge(items)}));
""")


@node
def test_inbox_orders_by_urgency_then_newest_and_folds_alerts_into_their_item(tmp_path):
    out = _inbox(tmp_path, """{
  now: 100000, me: "victor", hidden: new Set(),
  pending: [{request_id: "r1", kind: "permission", status: "open", created_ts: 99000, project_id: "au", task_id: "T-1",
             session_id: "s1", data: {permission: "edit", patterns: ["src/x.lua"]}},
            {request_id: "r0", kind: "question", status: "answered", created_ts: 99999, project_id: "au", task_id: "T-1"}],
  tasks: [{project_id: "au", task_id: "T-2", state: "AWAITING_HUMAN", received_ts: 98000,
           data: {approval: {kinds: ["design"], revision: "abc", ts: 98000}}},
          {project_id: "au", task_id: "T-3", state: "BLOCKED", received_ts: 99500, data: {blocker: "gate red"}},
          {project_id: "au", task_id: "T-4", state: "IMPLEMENTING", received_ts: 99600, data: {}},
          {project_id: "au", task_id: "T-5", state: "BLOCKED", received_ts: 99700,
           data: {situation: {label: "Retrying the gate", who: "coordinator"}}}],
  decisions: [{decision_id: "d1", project_id: "au", task_id: "T-6", kind: "scope_change", question: "Q?", opened_ts: 97000,
               deadline_ts: 100000 + 7200},
              {decision_id: "d2", project_id: "au", task_id: "T-7", kind: "lead_escalation", question: "Q2", opened_ts: 96000,
               deadline_ts: 100000 + 600},
              {decision_id: "d3", project_id: "au", task_id: "T-8", question: "Q3", opened_ts: 99900,
               answer_action: {status: "accepted", by: "victor"}}],
  alerts: [{alert_id: "a-perm", status: "new", severity: "critical", kind: "permission", request_id: "r1", project_id: "au", task_id: "T-1", created_ts: 99001},
           {alert_id: "a-block", status: "acknowledged", severity: "high", kind: "blocker", project_id: "au", task_id: "T-3", created_ts: 99501},
           {alert_id: "a-info", status: "new", severity: "info", kind: "completion", project_id: "au", task_id: "T-9", created_ts: 99800},
           {alert_id: "a-old", status: "dismissed", severity: "critical", kind: "x", created_ts: 99990},
           {alert_id: "a-err", status: "new", severity: "high", kind: "coordinator_error", project_id: "au", task_id: "T-4", created_ts: 99300}],
  actions: [], paused: {au: {paused: true, since: 99000}, other: {paused: false}},
}""")
    ids = [i["id"] for i in out["items"]]
    by = {i["id"]: i for i in out["items"]}
    # the permission request carries its critical alert; the blocked sprint its blocker alert
    assert by["req:r1"]["folded"] == ["a-perm"] and "al:a-perm" not in ids
    assert by["task:au/T-3"]["folded"] == ["a-block"] and "al:a-block" not in ids
    # an answered request, a dismissed alert, a running sprint and one the coordinator
    # is handling itself are not listed
    assert "req:r0" not in ids and "al:a-old" not in ids
    assert "task:au/T-4" not in ids and "task:au/T-5" not in ids
    # a coordinator error on a running sprint is its own alert row (not a fold kind)
    assert by["al:a-err"]["urgency"] == 1
    # urgency first (deadline under an hour is urgent), newest first within it
    assert [by[i]["urgency"] for i in ids] == sorted(by[i]["urgency"] for i in ids)
    u0 = [i for i in ids if by[i]["urgency"] == 0]
    assert u0 == ["req:r1", "dec:d2"]
    assert by["dec:d1"]["urgency"] == 1 and by["dec:d2"]["title"] == "The Lead needs your decision"
    assert by["dec:d1"]["title"] == "Decision: scope change"
    # an answered decision waits for the coordinator: shown, not counted
    assert by["dec:d3"]["needsYou"] is False
    # a paused project is information, last and never counted; an unpaused one absent
    assert ids[-1] == "pause:au" and by["pause:au"]["needsYou"] is False and "pause:other" not in ids
    # info alerts are listed but do not ask for anything
    assert by["al:a-info"]["urgency"] == 3 and by["al:a-info"]["needsYou"] is False
    counted = {"req:r1", "ap:au/T-2", "task:au/T-3", "dec:d1", "dec:d2", "al:a-err"}
    assert {i for i in ids if by[i]["needsYou"]} == counted and out["badge"] == len(counted)


@node
def test_inbox_lists_own_refused_actions_until_retried_hidden_or_old(tmp_path):
    out = _inbox(tmp_path, """{
  now: 100000, me: "victor", hidden: new Set(["x-hidden"]),
  actions: [
    {action_id: "x-old-try", kind: "unblock", status: "rejected", actor: "victor", project_id: "au", task_id: "T-1", created_ts: 99000},
    {action_id: "x-retry", kind: "unblock", status: "applied", actor: "victor", project_id: "au", task_id: "T-1", created_ts: 99500},
    {action_id: "x-fail", kind: "queue_reorder", status: "failed", actor: "victor", project_id: "au", task_id: "T-2",
     created_ts: 99800, status_detail: "stale_state"},
    {action_id: "x-other", kind: "pause", status: "rejected", actor: "someone", project_id: "au", task_id: "T-3", created_ts: 99800},
    {action_id: "x-hidden", kind: "resume", status: "expired", actor: "victor", project_id: "au", task_id: "T-4", created_ts: 99800},
    {action_id: "x-stale", kind: "cancel", status: "failed", actor: "victor", project_id: "au", task_id: "T-5", created_ts: 100000 - 7 * 3600},
    {action_id: "x-ok", kind: "cancel", status: "delivered", actor: "victor", project_id: "au", task_id: "T-6", created_ts: 99900}],
}""")
    ids = [i["id"] for i in out["items"]]
    assert ids == ["act:x-fail"]
    assert out["items"][0]["urgency"] == 2 and out["badge"] == 1
    assert out["items"][0]["title"] == "queue reorder: failed"


@node
def test_inbox_row_markup_escapes_and_offers_the_right_one_tap_actions(tmp_path):
    s = _script()
    out = run_js(tmp_path, """
const S = {pending: new Map([["r1", {}]])};
const ownerChip = () => "";
const fullTs = t => "TS" + t; const relAge = s => Math.round(s) + "s"; const short = (s, n = 10) => String(s || "").slice(0, n);
const pauseInboxHtml = m => "PAUSE:" + Object.keys(m).join(",");
const decDeadline = d => "applies in 1h"; const decRecommended = d => d.recommendation || "";
""" + between(s, "/*inbox-start*/", "/*inbox-end*/") + between(s, "/*ibrender-start*/", "/*ibrender-end*/") + """
const H = """ + json.dumps(HOSTILE) + """;
const items = inboxItems({now: 1000, me: "victor",
  pending: [{request_id: "r1", kind: "permission", status: "open", created_ts: 900, project_id: "au", task_id: "T-1",
             session_id: "s1", data: {permission: H, patterns: []}}],
  tasks: [{project_id: "au", task_id: "T-2", state: "AWAITING_HUMAN", data: {approval: {kinds: ["design", "code"], revision: "abcdef1234567890"}}}],
  decisions: [{decision_id: "d1", project_id: "au", task_id: "T-3", question: H, options: ["allow", "refuse"],
               recommendation: "refuse", question_hash: "qh", opened_ts: 950}],
  alerts: [{alert_id: "a1", status: "new", severity: "high", kind: "coordinator_error", title: H, detail: H, project_id: "au", task_id: "T-9"}],
  paused: {au: {paused: true}}});
const html = {};
for (const it of items) html[it.kind] = ibItemHtml(it, 1000);
console.log(JSON.stringify(html));
""")
    for k, h in out.items():
        assert "<script>" not in h and "<img src=x" not in h, k
    assert 'data-ib="allow"' in out["permission"] and 'data-ib="deny"' in out["permission"]
    assert 'data-ib="session"' in out["permission"]
    ap = out["approval"]
    assert ap.count('data-ib="approve"') == 2 and 'data-kind="design"' in ap and 'data-kind="code"' in ap
    assert 'data-ib="changes"' in ap and 'data-ib="reject"' in ap and "abcdef123456" in ap
    dec = out["decision"]
    # the recommended default comes first and says so; every option is one tap
    assert dec.index('data-opt="refuse"') < dec.index('data-opt="allow"')
    assert "Accept default: refuse" in dec and 'data-ib="decide-other"' in dec
    al = out["alert"]
    assert 'data-ack="a1"' in al and 'data-dismiss="a1"' in al and 'data-ib="task"' in al
    assert out["paused"].count("PAUSE:au") == 1 and 'data-ib="resume"' in out["paused"]


def test_inbox_actions_use_the_existing_endpoints_and_guards():
    s = _script()
    click = s[s.index("async function ibClick("):s.index('$("#inbox").addEventListener("click", ibClick);')]
    assert 'kind: "reply_permission"' in click and 'reply: act === "allow" ? "once" : "reject"' in click
    assert 'kind: "approve_review"' in click and 'expected: {task_state: "AWAITING_HUMAN"}' in click
    assert 'kind: "decision_answer"' in click and "question_hash: d.question_hash" in click
    assert click.count("confirm(") >= 3                          # reject, approve, decide
    assert "alerts/${encodeURIComponent(id)}/ack" in s and "alerts/${encodeURIComponent(id)}/dismiss" in s
    # one count for the header tab and the bottom bar, and the page title
    bell = s[s.index("function renderBell() {"):s.index("function openInbox()")]
    assert '"#bell-count", "#bn-count"' in bell and "inboxBadge(items)" in bell and "document.title" in bell
    assert "Nothing needs you." in s


# ------------------------------------------------------------------ queue lanes

def _lanes(tmp_path, body: str):
    s = _script()
    return run_js(tmp_path, between(s, "/*qlanes-start*/", "/*qlanes-end*/") + body)


ROWS = [
    {"task_id": "A", "state": "IMPLEMENTING", "position": 1},
    {"task_id": "B", "state": "QUEUED", "position": 2},
    {"task_id": "C", "state": "READY", "position": 3, "track": "t1"},
    {"task_id": "D", "state": "QUEUED", "position": 4},
    {"task_id": "E", "state": "QUEUED", "position": 5},
    {"task_id": "F", "state": "COMPLETE", "position": None},
    {"task_id": "G", "state": "PAUSED", "position": 6},
    {"task_id": "H", "state": "AWAITING_HUMAN", "position": 7},
    {"task_id": "I", "state": "QUEUED", "position": 8},
]


@node
def test_only_sprints_that_have_not_started_can_move(tmp_path):
    out = _lanes(tmp_path, """
const states = ["QUEUED", "READY", "IMPLEMENTING", "VERIFYING", "REVIEWING", "CLOSING", "PAUSED", "AWAITING_HUMAN",
                "BLOCKED", "FAILED", "CHANGES_REQUIRED", "APPROVED", "COMPLETE", "CANCELLED"];
console.log(JSON.stringify({can: states.filter(st => qCanMove({state: st})),
  drag: [qDraggable({state: "QUEUED", position: 3}), qDraggable({state: "QUEUED"}), qDraggable({state: "PAUSED", position: 2})]}));
""")
    assert out["can"] == ["QUEUED", "READY"]
    assert out["drag"] == [True, False, False]


@node
def test_lanes_group_by_track_and_split_started_from_waiting(tmp_path):
    out = _lanes(tmp_path, """
const rows = """ + json.dumps(ROWS) + """;
const tracks = [{name: "t1", state: "running", sprints: [{task_id: "D"}]}, {name: "old", state: "merged", sprints: []},
                {name: "t2", state: "running", sprints: []}];
const L = qLanes(rows, tracks);
console.log(JSON.stringify(L.map(l => ({name: l.name, label: l.label, now: l.now.map(x => x.task_id), next: l.next.map(x => x.task_id), done: l.done}))));
""")
    assert [l["name"] for l in out] == ["", "t1", "t2"]               # merged track dropped
    main, t1, t2 = out
    assert main["label"] == "Main checkout"
    assert main["now"] == ["A", "G", "H"] and main["next"] == ["B", "E", "I"] and main["done"] == 1
    # a row's own track wins; else the track whose sprints list it
    assert t1["next"] == ["C", "D"] and t1["now"] == []
    assert t2 == {"name": "t2", "label": "t2", "now": [], "next": [], "done": 0}


@node
def test_drop_and_keyboard_positions_match_the_coordinators_move(tmp_path):
    out = _lanes(tmp_path, """
const rows = """ + json.dumps(ROWS) + """;
// D runs on track t1, so the main checkout's waiting cards are B, E, I
const lane = qLanes(rows, [{name: "t1", state: "running", sprints: [{task_id: "D"}]}]).find(l => l.name === "");
const r = {};
// E dropped between B and D (both main): after B -> position 3
r.dropAfterB = qDropPosition(rows, "E", "B", "D", false);
// moving up prefers "just before the card passed": before D -> 4 (C, of another lane, keeps its place above)
r.dropBeforeD = qDropPosition(rows, "E", "C", "D", true);
// to the top of a lane with nothing before it
r.top = qDropPosition(rows, "I", "", "A", true);
// to the end
r.end = qDropPosition(rows, "B", "I", "", false);
r.keyUpE = qKeyTarget(lane, "E", -1);
r.keyDownB = qKeyTarget(lane, "B", 1);
r.keyUpFirst = qKeyTarget(lane, "B", -1);
r.keyDownLast = qKeyTarget(lane, "I", 1);
r.keyUpPos = qDropPosition(rows, "E", r.keyUpE.prevId, r.keyUpE.nextId, r.keyUpE.preferNext);
r.keyDownPos = qDropPosition(rows, "B", r.keyDownB.prevId, r.keyDownB.nextId, r.keyDownB.preferNext);
const moved = qApplyMove(rows, "E", r.keyUpPos);
r.order = moved.filter(x => x.position != null).sort((a, b) => a.position - b.position).map(x => x.task_id + x.position);
r.untouched = moved.find(x => x.task_id === "F").position;
r.same = qApplyMove(rows, "ZZ", 1).map(x => x.position);
console.log(JSON.stringify(r));
""")
    assert out["dropAfterB"] == 3 and out["dropBeforeD"] == 4
    assert out["top"] == 1 and out["end"] == 8
    assert out["keyUpE"] == {"prevId": "", "nextId": "B", "preferNext": True}
    assert out["keyDownB"] == {"prevId": "E", "nextId": "I", "preferNext": False}
    assert out["keyUpFirst"] is None and out["keyDownLast"] is None
    # E up one step within main = just before B; B down = just after E
    assert out["keyUpPos"] == 2 and out["keyDownPos"] == 5
    assert out["order"] == ["A1", "E2", "B3", "C4", "D5", "G6", "H7", "I8"]
    assert out["untouched"] is None
    assert out["same"] == [r["position"] for r in ROWS]


def test_reorder_goes_through_queue_reorder_and_never_through_hold_or_pause():
    s = _script()
    q = s[s.index("/*qlanes-start*/"):s.index("/*live-start*/")]
    assert 'kind: "queue_reorder"' in q and "position: pos, expected: {task_state: fx.state}" in q
    for word in ('"hold"', '"pause"', "project_pause", "kind: \"pause"):
        assert word not in q, word
    # a started sprint is refused before anything is sent; a pending card can't move again
    commit = q[q.index("async function qCommit("):q.index("function qRollback(")]
    assert commit.index("qDraggable(x)") < commit.index('api("actions"')
    assert commit.index("qPendingFor(tid)") < commit.index('api("actions"')
    # optimistic order first, then a fresh read (M4), then the server's word: rolled back with its reason
    assert commit.index("S.qb.pending.set(pd.key, pd);") < commit.index("qFetch(proj)") < commit.index('api("actions"')
    roll = q[q.index("function qRollback("):q.index("function qOnAction(")]
    # L3: a rollback rebuilds from the latest read with the other waiting moves, not an old snapshot
    assert "qRebuild();" in roll and "snapshot" not in roll and "was not moved: ${msg}" in roll and 'role="alert"' in q
    on = q[q.index("function qOnAction("):q.index("// drag: pointer events")]
    assert '["rejected", "failed", "expired", "cancelled"].includes(a.status)' in on and "a.status_detail" in on
    assert "if (qOnAction(a)) return;" in s
    # pointer events with a touch-action:none handle and a long press, not the HTML5 drag API
    assert "pointerdown" in q and 'addEventListener("pointerup", qDragPointer)' in q and "draggable=" not in q and "dragstart" not in q
    assert 'ev.pointerType !== "touch"' in q and "{passive: false}" in q
    assert 'ev.key === "ArrowUp" ? -1 : 1' in q and 'e.key === "Escape"' in q
    html = PAGE.read_text(encoding="utf-8")
    assert re.search(r"\.q-grip \{[^}]*touch-action:none", html)
    # the board never redraws under a drag
    assert "if (QD) return;" in q


# ------------------------------------------------------------------ live strip

@node
def test_live_facts_from_parts_messages_and_session(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*live-start*/", "/*live-end*/") + """
const parts = [
  {kind: "text", ts: 100, data: {}},
  {kind: "tool", ts: 110, data: {tool: {name: "edit", status: "completed", input: {filePath: "src/a.lua"}}, time: {end: 112}}},
  {kind: "tool", ts: 120, data: {tool: {name: "write", status: "completed", input: JSON.stringify({file_path: "src/b.lua"})}}},
  {kind: "tool", ts: 125, data: {tool: {name: "read", status: "completed", input: {filePath: "src/c.lua"}}}},
  {kind: "tool", ts: 126, data: {tool: {name: "edit", status: "error", input: {filePath: "src/err.lua"}}}},
  {kind: "patch", ts: 127, data: {files: ["src/a.lua", "docs/x.md"]}},
  {kind: "tool", ts: 130, data: {tool: {name: "bash", status: "running", title: "run gate"}, time: {start: 130}}},
];
const msgs = [{role: "user", data: {}}, {role: "assistant", data: {tokens: {input: 1000, output: 50, reasoning: 7, cache_read: 4000}, cost: 0.01}},
              {role: "assistant", data: {tokens: {input: 500, output: 25}, cost: 0.02}}];
const busy = liveFacts(parts, msgs, {status: "busy", created_ts: 90}, 140);
const idle = liveFacts(parts.slice(0, 3), [], {status: "idle", created_ts: 90}, 1000);
const ended = liveFacts(parts.slice(0, 3), [], {status: "idle", created_ts: 90, ended_ts: 500}, 1000);
const thinking = liveFacts([{kind: "reasoning", ts: 10, text: "weighing   the\\noptions"}], [], {status: "busy"}, 20);
const cold = liveFacts([{kind: "text", ts: 10}], [], {status: "busy"}, 10 + 400);
console.log(JSON.stringify({busy, idle, ended, thinking, cold}));
""")
    b = out["busy"]
    assert b["busy"] is True and b["doing"]["kind"] == "tool" and b["doing"]["name"] == "bash"
    assert b["doing"]["title"] == "run gate" and b["doing"]["since"] == 130
    # edit tools name files (string or object input); a read or a failed edit does not
    assert b["files"] == ["src/a.lua", "src/b.lua", "docs/x.md"]
    assert b["tokens"] == {"input": 1500, "output": 75, "reasoning": 7, "cache_read": 4000}
    assert abs(b["cost"] - 0.03) < 1e-9 and b["costSeen"] is True
    assert b["elapsed"] == 50 and 0.35 <= b["heat"] <= 1
    i = out["idle"]
    assert i["busy"] is False and i["heat"] == 0 and i["doing"] is None and i["elapsed"] == 30   # until last activity
    assert out["ended"]["elapsed"] == 410 and out["ended"]["ended"] is True
    assert out["thinking"]["doing"] == {"kind": "thinking", "text": "weighing the options"}
    assert out["cold"]["heat"] == 0.35                                # busy but quiet: lowest heat, not none


def test_transcript_counts_new_parts_and_keeps_a_scrolled_up_reader_in_place():
    s = _script()
    rp = s[s.index("function renderPane(pane, incremental) {"):s.index("function renderMessage(pane, g) {")]
    assert "cnt - (pane.partCount ?? cnt)" in rp
    assert "else if (incremental) t.scrollTop = top0;" in rp
    assert "new ↓" in rp and "renderLivebar(pane);" in rp
    # heat only on what is running now: a running tool and streaming thinking
    assert 'const hot = st === "running" && !tm.end;' in s
    assert 'heat-glow" : ""}" data-part' in s
    assert '<div class="livebar" aria-live="off"></div>' in s


# ------------------------------------------------------------------ views and phone

def test_views_header_bottom_bar_and_phone_targets():
    html = PAGE.read_text(encoding="utf-8")
    s = _script()
    hdr = html[html.index("<header>"):html.index("</header>")]
    for v in ("live", "queue", "inbox"):
        assert f'data-view="{v}"' in hdr
    nav = html[html.index('<nav id="bottomNav"'):html.index("</nav>", html.index('<nav id="bottomNav"'))]
    assert [m for m in re.findall(r'data-view="(\w+)"', nav)] == ["inbox", "live", "queue", "more"]
    assert 'id="bn-count"' in nav and 'id="more-sheet"' in html
    assert "viewport-fit=cover" in html
    phone = html[html.index("@media (max-width: 760px) {\n  body { padding-bottom"):]
    phone = phone[:phone.index("\n}\n")]
    assert "#bottomNav { display:grid;" in phone and "min-height:44px" in phone
    assert ".q-grip { width:44px; min-height:44px; }" in phone and "min-width:44px" in phone
    # the view is a display preference in the existing prefs blob (no new storage key)
    assert 'view: "live",' in s.split("const DEFAULT_PREFS")[1].split("};")[0]
    assert "const PREF_VERSION = 4;" in s
    assert 'if (POPOUT) v = "live";' in s
    # each view has one heading the switch focuses, and the tabs say which is current
    assert 'id="queue-h"' in html and 'id="inbox-h"' in html
    assert 'b.setAttribute("aria-current", "page")' in s


# ------------------------------------------------------------------ review fixes (M1-M4, L1-L10)

@node
def test_m1_inbox_reads_back_off_after_failures_and_never_run_hidden(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*inbox-start*/", "/*inbox-end*/") + """
const due = (st, now, hidden) => inboxFetchDue(st, now, hidden);
console.log(JSON.stringify({
  waits: [0, 1, 2, 3, 4, 5, 6, 10].map(inboxRetryAfter),
  fresh: due({}, 1000, false),
  hidden: due({}, 1000, true),
  loading: due({loading: true}, 1000, false),
  okSoon: due({lastTry: 990, fails: 0}, 1000, false), okLater: due({lastTry: 979, fails: 0}, 1000, false),
  failSoon: due({lastTry: 995, fails: 1}, 1000, false), failLater: due({lastTry: 989, fails: 1}, 1000, false),
  fail3Soon: due({lastTry: 970, fails: 3}, 1000, false), fail3Later: due({lastTry: 959, fails: 3}, 1000, false),
  capped: due({lastTry: 1000 - 299, fails: 50}, 1000, false), cappedLater: due({lastTry: 1000 - 301, fails: 50}, 1000, false),
}));
""")
    assert out["waits"] == [20, 10, 20, 40, 80, 160, 300, 300]
    assert out["fresh"] is True and out["hidden"] is False and out["loading"] is False
    assert (out["okSoon"], out["okLater"]) == (False, True)
    assert (out["failSoon"], out["failLater"]) == (False, True)
    assert (out["fail3Soon"], out["fail3Later"]) == (False, True)
    assert (out["capped"], out["cappedLater"]) == (False, True)
    # the read records every try (before awaiting) and counts failures; it never redraws the
    # list itself but asks, and the list asks for a read only when one is due
    load = s[s.index("async function loadInboxData("):s.index("function renderBell() {")]
    assert load.index("st.lastTry = nowS();") < load.index('await api("inbox")')
    assert "st.fails = (st.fails || 0) + 1;" in load and "document.hidden" in load
    assert "renderInbox()" not in load and 'ibRequest("list")' in load
    ri = s[s.index("function renderInbox() {"):s.index("function ibAlertRow(")]
    assert "loadInboxData();" in ri and "loadInboxData(true)" not in ri
    assert 'renderBell(); ibRequest("list"); }' in s           # the feed asks, never draws directly


def _hold(tmp_path, body):
    s = _script()
    return run_js(tmp_path, """
const els = {"#inbox-body": {contains: n => n === "inList"}, "#inbox-hist": {contains: n => n === "inHist"}, "#ib-hint": {hidden: true}};
const $ = sel => els[sel];
const document = {hidden: false, activeElement: "elsewhere"};
const S = {view: "inbox"};
let drawn = [];
function renderInbox() { drawn.push("list"); } function renderInboxHistory() { drawn.push("hist"); }
""" + between(s, "/*ibhold-start*/", "/*ibhold-end*/") + body)


@node
def test_m2_inbox_redraws_wait_while_focus_or_pointer_is_inside(tmp_path):
    out = _hold(tmp_path, """
const r = {};
ibRequest("list"); r.free = drawn.slice(); drawn = [];
document.activeElement = "inList"; ibRequest("list"); r.focused = drawn.slice(); r.hint = els["#ib-hint"].hidden;
ibRequest("hist"); r.histWhileListFocused = drawn.slice(); drawn = [];
document.activeElement = "elsewhere"; IB_REGIONS.list.pointer = true; ibFlush(); r.pointerStill = drawn.slice();
IB_REGIONS.list.pointer = false; ibFlush(); r.afterLeave = drawn.slice(); r.hintAfter = els["#ib-hint"].hidden; drawn = [];
document.hidden = true; ibRequest("list"); r.hidden = drawn.slice(); document.hidden = false; ibFlush(); r.visible = drawn.slice(); drawn = [];
S.view = "live"; ibRequest("list"); r.otherView = drawn.slice();
console.log(JSON.stringify(r));
""")
    assert out["free"] == ["list"]
    assert out["focused"] == [] and out["hint"] is False             # waits; the hint shows
    assert out["histWhileListFocused"] == ["hist"]                  # regions are separate
    assert out["pointerStill"] == []
    assert out["afterLeave"] == ["list"] and out["hintAfter"] is True
    assert out["hidden"] == [] and out["visible"] == ["list"]       # nothing drawn in a hidden tab
    assert out["otherView"] == []


@node
def test_m2_focus_comes_back_to_the_same_button_or_to_the_row_never_another(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*inbox-start*/", "/*inbox-end*/") + """
const B = (ib, item, extra = {}) => ({ib, item, ...extra});
const before = [B("allow", "req:r1"), B("deny", "req:r1"), B("session", "req:r1"),
                B("approve", "ap:x", {kind: "design"}), B("approve", "ap:x", {kind: "code"}),
                B("decide", "dec:d", {opt: "split"}), B("decide", "dec:d", {opt: "raise"})];
// after a redraw the permission's alert gained an Acknowledge button in front of everything
const after = [B("ack", "req:r1", {ack: "a1"}), ...before];
const pick = k => ibPickFocus(after, ibFocusKey(before[k]));
console.log(JSON.stringify({
  deny: after[pick(1)], session: after[pick(2)], code: after[pick(4)], raise: after[pick(6)],
  goneDeny: ibPickFocus([B("allow", "req:r1"), B("session", "req:r1")], ibFocusKey(before[1])),
  noKey: ibPickFocus(after, ibFocusKey({})),
}));
""")
    assert out["deny"]["ib"] == "deny" and out["session"]["ib"] == "session"
    assert out["code"] == {"ib": "approve", "item": "ap:x", "kind": "code"}
    assert out["raise"]["opt"] == "raise"
    assert out["goneDeny"] == -1 and out["noKey"] == -1             # no exact match: no button
    ri = s[s.index("function renderInbox() {"):s.index("function ibAlertRow(")]
    assert "ibPickFocus(btns.map(x => x.dataset), had.key)" in ri
    assert 'i >= 0 ? btns[i] : (had.row && body.querySelector(`[data-ibid="${CSS.escape(had.row)}"]`))' in ri
    assert '[data-ibid="${CSS.escape(keep.ibid)}"] button' not in s
    assert 'tabindex="-1" aria-labelledby="${ibTitleId(it)}"' in s   # the row can take focus


@node
def test_m3_a_move_waits_until_the_queue_shows_it_and_one_move_per_lane(tmp_path):
    out = _lanes(tmp_path, """
const P = [{key: "a", tid: "E", lane: "", project: "au", state: "applied", target: 2, appliedAt: 100, sentAt: 90},
           {key: "b", tid: "M", lane: "map", project: "au", state: "applied", target: 3, appliedAt: 100, sentAt: 90},
           {key: "c", tid: "X", lane: "t", project: "au", state: "sending", sentAt: 100},
           {key: "d", tid: "Y", lane: "u", project: "au", state: "claimed", sentAt: 0}];
const raw = [{task_id: "E", position: 2}, {task_id: "M", position: 5}];
const at = (now) => { const r = qSettle(P, raw, now); return {keep: r.keep.map(x => x.key), done: r.done.map(x => x.key), out: r.timedOut.map(x => x.key)}; };
console.log(JSON.stringify({
  soon: at(110), late: at(100 + 31),
  busyMain: qLaneBusy(P, "au", ""), busyOther: qLaneBusy(P, "au", "free"), busyOtherProject: qLaneBusy(P, "zz", ""),
}));
""")
    # E shows at its target: done. M still at the old place: kept until the 30 s settle
    # timeout, then shown as the coordinator reports it. A send with no answer for 90 s too.
    assert out["soon"] == {"keep": ["b", "c"], "done": ["a"], "out": ["d"]}
    assert out["late"] == {"keep": ["c"], "done": ["a"], "out": ["b", "d"]}
    assert out["busyMain"] is True and out["busyOther"] is False and out["busyOtherProject"] is False
    s = _script()
    q = s[s.index("/*qlanes-end*/"):s.index("/*live-start*/")]
    on = q[q.index("function qOnAction("):q.index("// drag: pointer events")]
    # applied keeps the entry (state applied, target from the result) and reads the queue again
    assert 'state: "applied", appliedAt: nowS(), target: p > 0 ? p : pd.pos' in on and "S.qb.pending.delete" not in on
    settle = q[q.index("function qSettleAll("):q.index("function qRowsLive(")]
    assert "qSettle(mine, raw, nowS())" in settle and "This is the order as the coordinator reports it now." in settle
    commit = q[q.index("async function qCommit("):q.index("function qRollback(")]
    assert commit.index("qLaneBusy(") < commit.index('api("actions"')
    assert "drag = qDraggable(x) && !pend && !L.busy" in q            # no handle while the lane waits


@node
def test_m4_send_only_if_the_lane_still_looks_as_the_operator_saw_it(tmp_path):
    out = _lanes(tmp_path, """
const seen = """ + json.dumps(ROWS) + """;
const tracks = [{name: "t1", state: "running", sprints: [{task_id: "D"}]}];
const same = seen.map(r => ({...r}));
const reordered = seen.map(r => r.task_id === "E" ? {...r, position: 3} : r.task_id === "B" ? {...r, position: 5} : {...r});
const started = seen.map(r => r.task_id === "E" ? {...r, state: "IMPLEMENTING"} : {...r});
const otherLane = seen.map(r => r.task_id === "C" ? {...r, state: "IMPLEMENTING"} : {...r});
const added = seen.concat([{task_id: "N", state: "QUEUED", position: 9}]);
// another lane's move became real: positions shift by one, this lane's order is the same
const shifted = seen.map(r => typeof r.position === "number" && r.position >= 3 ? {...r, position: r.position + 1} : {...r});
console.log(JSON.stringify({
  same: qLaneChanged(seen, same, tracks, ""), reordered: qLaneChanged(seen, reordered, tracks, ""),
  started: qLaneChanged(seen, started, tracks, ""), otherLane: qLaneChanged(seen, otherLane, tracks, ""),
  added: qLaneChanged(seen, added, tracks, ""), shifted: qLaneChanged(seen, shifted, tracks, ""),
}));
""")
    assert out == {"same": False, "reordered": True, "started": True, "otherLane": False, "added": True, "shifted": False}
    s = _script()
    q = s[s.index("/*qlanes-end*/"):s.index("/*live-start*/")]
    commit = q[q.index("async function qCommit("):q.index("function qRollback(")]
    fetch, check, post = commit.index("await qFetch(proj)"), commit.index("qLaneChanged(seen, now, S.qb.tracks, lane)"), commit.index('api("actions"')
    assert fetch < check < post
    # changed: nothing is sent, the fresh order is drawn and the lane says why
    changed = commit[check:post]
    assert "S.qb.pending.delete(pd.key)" in changed and "S.qb.laneErr[lane] = Q_CHANGED" in changed and "return;" in changed
    assert 'const Q_CHANGED = "The queue changed; check the order and move again.";' in s
    # the position sent is computed from the fresh order
    assert "const pos = qDropPosition(now, tid, prevId, nextId, preferNext);" in commit


@node
def test_l1_only_a_real_pointerup_commits_and_a_lost_up_cancels(tmp_path):
    out = _lanes(tmp_path, """
const d = {id: 7};
const k = (type, buttons, id = 7) => qDragEventKind(d, {type, buttons, pointerId: id});
console.log(JSON.stringify({
  move: k("pointermove", 1), lostUp: k("pointermove", 0), up: k("pointerup", 0), upStillDown: k("pointerup", 1),
  cancel: k("pointercancel", 0), otherPointer: k("pointerup", 0, 9), noDrag: qDragEventKind(null, {type: "pointerup", buttons: 0, pointerId: 7}),
}));
""")
    assert out == {"move": "move", "lostUp": "cancel", "up": "commit", "upStillDown": "ignore",
                   "cancel": "cancel", "otherPointer": "ignore", "noDrag": "ignore"}
    s = _script()
    q = s[s.index("/*qlanes-end*/"):s.index("/*live-start*/")]
    start = q[q.index("function qDragStart("):q.index("function qDragPlace(")]
    assert 'addEventListener("blur", qDragAbort);' in start and 'document.addEventListener("visibilitychange", qDragAbort);' in start
    fin = q[q.index("function qDragFinish("):q.index("// a drag must not scroll")]
    assert 'removeEventListener("blur", qDragAbort);' in fin and 'document.removeEventListener("visibilitychange", qDragAbort);' in fin
    assert 'if (k === "commit") return qDragFinish(true);' in q


@node
def test_l2_l4_newest_action_status_and_positions_from_the_neighbours_own_place(tmp_path):
    out = _lanes(tmp_path, """
// the router lists A (1) and B (3); the coordinator also has X at 2
const rows = [{task_id: "A", state: "QUEUED", position: 1}, {task_id: "B", state: "QUEUED", position: 3}, {task_id: "C", state: "QUEUED", position: 4}];
console.log(JSON.stringify({
  afterB: qDropPosition(rows, "A", "B", "C", false),     // store [A,X,B,C] -> [X,B,A,C]: position 3
  beforeA: qDropPosition(rows, "C", "", "A", true),       // [C,A,X,B]: position 1
  afterA: qDropPosition(rows, "C", "A", "B", false),      // [A,C,X,B]: position 2
  newer1: qNewerAction({status: "applied", updated_ts: 5}, {status: "accepted", created_ts: 9}).status,
  newer2: qNewerAction(undefined, {status: "accepted"}).status,
  newer3: qNewerAction({status: "claimed", updated_ts: 4}, {status: "claimed", updated_ts: 6}).updated_ts,
}));
""")
    assert out == {"afterB": 3, "beforeA": 1, "afterA": 2, "newer1": "applied", "newer2": "accepted", "newer3": 6}
    s = _script()
    assert "const cur = qNewerAction(S.actions.get(a.action_id), a);" in s


@node
def test_l6_template_options_are_never_one_tap(tmp_path):
    s = _script()
    out = run_js(tmp_path, """
const S = {pending: new Map()};
const ownerChip = () => "";
const fullTs = t => "TS" + t; const relAge = s => Math.round(s) + "s"; const short = (s, n = 10) => String(s || "").slice(0, n);
const pauseInboxHtml = () => ""; const decDeadline = d => ""; const decRecommended = d => d.recommendation || "";
""" + between(s, "/*inbox-start*/", "/*inbox-end*/") + between(s, "/*ibrender-start*/", "/*ibrender-end*/") + """
const it = inboxItems({now: 10, decisions: [{decision_id: "d", project_id: "au", task_id: "T", question: "q", question_hash: "h",
  options: ["retry", "answer with a different strategy {strategy: ...}"], recommendation: "retry"}]})[0];
console.log(JSON.stringify({html: ibItemHtml(it, 10), ok: ["retry", "x {y}", "", "{a}"].map(ibOneTapOption)}));
""")
    assert out["ok"] == [True, False, False, False]
    h = out["html"]
    assert 'data-opt="retry"' in h and "strategy" not in h.split('data-ib="decide-other"')[0].split("ib-acts")[1]
    assert 'data-ib="decide-other"' in h and "needs your own words is under Other answer" in h


@node
def test_l7_l8_l10_small_fixes_are_in_place(tmp_path):
    s = _script()
    # L7: each approval kind has its own submission key
    assert "`decision:${p}/${t}:approve:${k}`" in s
    # L8: history rows navigate again and history refreshes as alerts change
    row = s[s.index("function ibAlertRow("):s.index("async function renderInboxHistory(")]
    assert 'ibBtn(hit, "answer", "Answer", "primary")' in row and 'ibBtn(hit, "session", "Open session")' in row
    assert 'ibBtn(hit, "task", "Open task")' in row
    assert 'if (alertsChanged && S.view === "inbox") inboxHistorySoon();' in s
    click = s[s.index("async function ibClick("):s.index('$("#inbox").addEventListener("click", ibClick);')]
    assert 'startsWith("hist:")' in click
    # L10: no listener pile-up on long press, title as text, thinking text follows the setting,
    # a permission reply without a task goes to the selected task, Got it survives a reload
    assert "new AbortController()" in s and "{signal: ac.signal}" in s
    assert "esc(String(dg.title).slice(0, 120))" in s
    assert "dg.text && P.showThinking ?" in s
    assert "const pp = p || S.project, tt = t || S.task;" in click
    assert "ibHidden: []," in s.split("const DEFAULT_PREFS")[1].split("};")[0]
    assert "S.ibHidden = new Set(ibHiddenKeep(P.ibHidden, nowS()).map(x => x.id));" in s
    out = run_js(tmp_path, between(s, "/*inbox-start*/", "/*inbox-end*/") + """
console.log(JSON.stringify(ibHiddenKeep([{id: "a", ts: 1000}, {id: "b", ts: 1000 - 7 * 3600}, null, {ts: 999}], 1000).map(x => x.id)));
""")
    assert out == ["a"]
