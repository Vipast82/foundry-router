"""v0.181.376: small faults of the web pages and of the routes behind them."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def page(name):
    return (STATIC / name).read_text(encoding="utf-8")


def between(s, a, b):
    i = s.index(a)
    return s[i:s.index(b, i)]


def js(tmp_path, code):
    f = tmp_path / "t.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


@node
@pytest.mark.parametrize("name", sorted(p.name for p in STATIC.glob("*.html")))
def test_every_page_script_parses(tmp_path, name):
    for i, code in enumerate(re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", page(name), re.S)):
        f = tmp_path / f"{i}.js"
        f.write_text(code, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr[:2000]


@node
def test_model_text_cannot_stop_the_transcript(tmp_path):
    out = js(tmp_path, """
const esc = s => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const highlight = s => esc(s);
""" + between(page("control.html"), "function mdInline(s)", "/*md-end*/") + """
const t = Date.now();
const deep = md(">".repeat(12000) + " end"), many = md("[".repeat(40000));
console.log(JSON.stringify({ms: Date.now() - t, end: deep.includes("end"), depth: deep.split("<blockquote>").length - 1,
  many: many.length, quote: md("> a\\n> > b"), link: md("see [the docs](https://x.y/z) now"),
  bad: md({toString() { throw new Error("x"); }} && "plain")}));
""")
    assert out["ms"] < 1000 and out["end"] and out["depth"] == 8 and out["many"] >= 40000
    assert out["quote"].count("<blockquote>") == 2
    assert '<a href="https://x.y/z"' in out["link"] and ">the docs</a>" in out["link"]


@node
def test_an_edited_text_is_a_new_submission_and_the_same_text_is_not(tmp_path):
    out = js(tmp_path, """
let n = 0; const uid = () => "k" + (++n); const S = {idem: {}};
""" + between(page("control.html"), "function idemFor(", "async function submitAction") + """
const a = idemFor("t", {kind: "x", text: "one", expected: {task_state: "A"}});
const b = idemFor("t", {kind: "x", text: "one", expected: {task_state: "B"}});
const c = idemFor("t", {kind: "x", text: "two"});
console.log(JSON.stringify([a, b, c]));
""")
    assert out[0] == out[1] != out[2]


API_JS = """
let asked = 0, answer = null, stored = "old", sent = [], ok = "good", _renderSeq = 0;
const prompt = () => { asked++; return answer; };
const localStorage = {setItem: (k, v) => { stored = v; }};
const _adminKey = () => stored, _authHeaders = () => ({Authorization: "Bearer " + stored}), _toLogin = () => {};
const fetch = async (u, o) => { sent.push(o.headers.Authorization); await null;
  const good = o.headers.Authorization === "Bearer " + ok;
  return {ok: good, status: good ? 200 : 401, statusText: "no", text: async () => "{}"}; };
""" + "%s" + """
(async () => {
  const all = () => Promise.allSettled([api("a"), api("b"), api("c")]);
  answer = "good"; const r = await all(); const first = {asked, done: r.filter(x => x.status === "fulfilled").length};
  stored = "old"; asked = 0; answer = null; _keyAskedAt = 0; await all(); const refused = asked;
  stored = "old"; asked = 0; answer = "wrong"; _keyAskedAt = 0; sent = []; await all();
  console.log(JSON.stringify({first, refused, wrong: asked, calls: sent.length}));
})();
"""


@node
def test_several_refused_requests_ask_for_the_key_once(tmp_path):
    out = js(tmp_path, API_JS % between(page("index.html"), "let _keyAskedAt", "// a number field as a number"))
    assert out == {"first": {"asked": 1, "done": 3}, "refused": 1, "wrong": 1, "calls": 6}


@node
def test_a_typo_in_a_number_stops_the_save(tmp_path):
    out = js(tmp_path, """
let el; const $ = () => el;
""" + between(page("index.html"), "function numOf(", "function toast(") + """
const f = (value, o, bad) => { el = {value, validity: {badInput: !!bad}, previousElementSibling: {tagName: "LABEL", firstChild: {textContent: "Daily"}}};
  try { return numOf("#x", o); } catch (e) { return "refused: " + e.message; } };
console.log(JSON.stringify([f("5.5"), f("", {empty: null}), f("5,00", {empty: null}), f("$5", {empty: null}), f(""), f("-1"), f("", {empty: null}, true)]));
""")
    assert out[:2] == [5.5, None]
    assert all(str(x).startswith("refused: Daily") for x in out[2:]), out


def test_the_sign_in_choice_is_a_button_and_tables_scroll_on_a_phone():
    assert re.search(r'<button type="button"[^>]*id="alt"', page("login.html"))
    acc = page("account.html")
    assert acc.count("<table") == acc.count('<div class="tscroll"><table') and "overflow-x: auto" in acc


# ------------------------------------------------------------------------------ the routes

def test_the_archive_password_is_masked_in_the_save_answer(client):
    r = client.post("/admin/api/training/capture", json={"archive_smb_password": "hunter2-canary"})
    assert r.status_code == 200, r.text
    assert "hunter2-canary" not in r.text and r.json()["training_capture"]["archive_smb_password"]


def test_a_negative_limit_does_not_read_everything(app, client):
    db = app.state.services.db
    for i in range(3):
        db.execute("INSERT INTO interventions (ts, conversation_key) VALUES (?, ?)", (f"2999-01-01T00:00:0{i}", "c"))
    assert len(client.get("/admin/api/interventions?limit=-1").json()["interventions"]) == 1
    assert client.get("/admin/api/devlog?limit=-5").status_code == 200


def test_a_renamed_backend_keeps_no_empty_key(client):
    b = {"name": "one", "type": "openai-compatible", "url": "http://127.0.0.1:9", "enabled": False, "api_key": "sk-canary-123456"}
    assert client.post("/admin/api/config/backends", json=[b]).status_code == 200
    shown = client.get("/admin/api/config").json()["backend_pool"]["internal"]["backends"]
    r = client.post("/admin/api/config/backends", json=[{**shown[0], "name": "two"}])
    assert r.status_code == 400 and "api_key is masked" in r.text
    assert client.post("/admin/api/config/backends", json=shown).status_code == 200


def test_a_cap_must_be_a_number(client):
    for bad in ("5,00", -1, True):
        r = client.post("/admin/api/config/guardrails", json={"daily_spend_cap_usd": bad})
        assert r.status_code == 400, r.text
    r = client.post("/admin/api/config/guardrails", json={"daily_spend_cap_usd": 5, "weekly_spend_cap_usd": None})
    assert r.status_code == 200 and r.json()["guardrails"]["daily_spend_cap_usd"] == 5


def test_the_claude_limits_are_checked(client):
    for bad in ({"conserve_strong_at": 75}, {"conserve_fable_at": "0.7"}, {"min_window_fraction": True},
                {"confirm_user_paid_at": None}, {"quota_poll_seconds": 2.5}, {"quota_poll_seconds": -1}):
        r = client.post("/admin/api/config/meridian", json=bad)
        assert r.status_code == 400 and list(bad)[0] in r.json()["error"], (bad, r.text)
    r = client.post("/admin/api/config/meridian", json={"conserve_strong_at": 0.8, "quota_poll_seconds": 60})
    assert r.status_code == 200 and r.json()["meridian"]["conserve_strong_at"] == 0.8
    assert client.post("/admin/api/config/guardrails", json={"max_steps_per_request": 2.5}).status_code == 400


@node
def test_a_failed_load_of_the_work_page_is_tried_again(tmp_path):
    out = js(tmp_path, """
const timers = [], window = {_workOpts: {hours: 24, project: ""}}, document = {hidden: false};
let current = "Work", calls = 0;
const setTimeout = f => { timers.push(f); return timers.length; }, clearTimeout = () => {};
const render = () => tabWork().catch(() => {});
const api = async p => { calls++; throw Object.assign(new Error("down"), {stale: calls > 4}); };
""" + between(page("index.html"), "async function tabWork(", "\n  const stCls") + """ }
(async () => { await render(); const one = timers.length; await timers.pop()(); const two = timers.length;
  calls = 9; await render(); console.log(JSON.stringify([one, two, timers.length])); })();
""")
    assert out == [1, 1, 1], "each failed load asks for the next, one that a newer page replaced does not"


@node
def test_a_route_is_changed_by_its_model_or_switch_not_by_what_serves_it(tmp_path):
    src = page("automation.html")
    out = js(tmp_path, """
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
""" + between(src, "        const own = x =>", "        if (!same(own(was)") + """
const r = (model, backend, enabled) => [{model, backend, enabled}];
console.log(JSON.stringify([same(own(r("m", "a", true)), own(r("m", "b"))), same(own(r("m", "a")), own(r("n", "a"))),
  same(own(r("m", "a")), own(r("m", "a", false))), same(own(true), own(false))]));
""")
    assert out == [True, False, False, False]


def test_the_saved_embedding_key_goes_to_the_saved_address_only(app, client, monkeypatch):
    svc, seen = app.state.services, []
    svc.semcache.cfg.embed_url, svc.semcache.cfg.embed_api_key = "http://saved:1", "canary"

    async def probe(url=None, model=None, api_key=None):
        seen.append(svc.semcache.cfg.embed_api_key if api_key is None else api_key)
        return {"ok": True}
    monkeypatch.setattr(svc.semcache, "test_embed", probe)
    for body in ({"embed_url": "http://saved:1/"}, {"embed_url": "http://other:1"},
                 {"embed_url": "http://other:1", "embed_api_key": "typed"}, {}):
        assert client.post("/admin/api/semcache/test", json=body).status_code == 200
    assert seen == ["canary", "", "typed", "canary"]


def test_a_restore_never_brings_a_revoked_key_back(app):
    """An older version of the settings has the key; who may sign in stays as it is now."""
    import asyncio
    svc = app.state.services
    store = svc.config_store
    store.save(lambda raw: raw.update(clients=[{"name": "old", "api_key": "k" * 40}],
                                      users_auth={"enabled": True}, logging={"level": "debug"}))
    vid = svc.config_history.versions()[0]["id"]
    from unittest import mock
    with mock.patch("foundry_router.usage_stop.the_owner", lambda: "victor"):    # (v0.181.403)
        store.save(lambda raw: raw.update(clients=[], users_auth={"enabled": False},
                                          logging={"level": "info"}))
    out = asyncio.run(svc.config_history.restore(vid))
    assert store.raw["clients"] == [] and store.raw["users_auth"] == {"enabled": False}
    assert store.raw["logging"] == {"level": "debug"}
    assert out["access_kept"] == ["clients", "users_auth"]
