"""v0.181.434, owner_pics.py: pictures in the chat with the watching Owner, on its page and from another program.
Everything goes through the router's own addresses; the model is a stand-in at the pool."""
import base64
import json
import logging
import re
import struct
import time
import zlib

import pytest

from foundry_router import capture, owner_chat as OC, owner_model as OM, owner_pics as PIC, owner_watch as OW
from tests.test_owner_chat_v428b import PAGE, TALK, URL, door, garden, prompt, users, w  # noqa: F401 (fixtures)
from tests.test_owner_door_v382 import LIMITED
from tests.test_owner_watch_v418 import LOCAL, PAID, draws
from tests.test_user_access_v426 import h as key, signed_in


def png(w_=3, h=2, pad=0):
    """The bytes of a small PNG that is one, `pad` bytes larger than it needs to be."""
    def part(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", w_, h, 8, 0, 0, 0, 0))
            + part(b"IDAT", zlib.compress(b"\0" * 64)) + (part(b"teXt", b"k" * pad) if pad else b"") + part(b"IEND", b""))


def url(raw, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def b64(raw):
    return base64.b64encode(raw).decode()


ONE, TWO = png(3, 2), png(5, 4)


def send(w, text="look", *pics, answer=TALK, who=None, project="proj"):  # noqa: F811
    if answer is not None:
        w.answers = list(answer) if isinstance(answer, list) else [answer]
    r = w.post(who=who, text=text, project=project, pictures=[url(p) for p in pics])
    assert r.status_code == 200, r.text
    return w.done(project, who)["msgs"]


def images(call):
    return [m.get("images") for m in call["messages"]]


def count(w, project=None):  # noqa: F811
    return w.db.query_one("SELECT COUNT(*) AS n FROM owner_chat_pics WHERE ?='' OR project=?",
                          (project or "", project or ""))["n"]


# ------------------------------------------------------------------ one message with pictures

def test_a_picture_is_shown_and_stays_in_its_message(w):  # noqa: F811
    w.on(PAID)
    msgs = send(w, "What is this?", ONE, TWO, answer=[{**TALK, "calls": [{"tool": "get_queue", "args": "{}"}]}, TALK])
    first, again = w.asked                          # the same place in both rounds, for the cache
    assert images(first) == [None, [b64(ONE), b64(TWO)]] and images(again)[:2] == images(first)
    assert images(again)[2:] == [None, None] and first["messages"][1] == again["messages"][1]
    assert "2 pictures come with the message" in prompt(first) and prompt(first).endswith("writes:\nWhat is this?")
    me = msgs[0]
    assert [(p["w"], p["h"]) for p in me["pics"]] == [(3, 2), (5, 4)] and me["pics_gone"] == 0 and "pics" not in msgs[1]
    for s in (w.boss[0], w.sign_in(LIMITED)[0]):                 # on every screen that may see the project
        r = s.get(URL + "/picture", params={"project": "proj", "id": me["pics"][1]["id"]})
        assert r.content == TWO and r.headers["content-type"] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"]
    w.say("and now?", TALK)
    last = w.asked[-1]                              # (more of this: test_owner_past_v429f.py)
    assert last["messages"][:len(again["messages"])] == again["messages"] and images(last)[1] == [b64(ONE), b64(TWO)]
    assert "pictures come with" not in last["messages"][-1]["content"]


def test_without_a_picture_everything_is_as_it_was(w):  # noqa: F811
    w.on(PAID)
    w.say("hello", TALK)
    w.say("again", TALK)
    assert "picture" not in w.asked[-1]["messages"][1]["content"]
    assert all(set(m) == {"role", "content"} for c in w.asked for m in c["messages"])
    assert "pics" not in json.dumps(w.read()["msgs"]) and count(w) == 0


def test_a_picture_alone_is_a_message_and_goes_along_when_it_is_asked_again(w):  # noqa: F811
    w.on(PAID)
    msgs = send(w, "", ONE, answer=RuntimeError("down"))
    assert (msgs[0]["text"], msgs[1]["state"]) == ("", "failed")
    w.answers = [TALK]
    assert w.post("/again", id=msgs[0]["id"]).status_code == 200
    assert w.done()["msgs"][-1]["state"] == "done" and count(w) == 1
    assert images(w.asked[-1])[1] == [b64(ONE)] and prompt(w.asked[-1]).endswith("(only the picture)")


@pytest.mark.parametrize("pics, says", [
    ([url(ONE)] * 5, "at most 4 pictures"), (["https://example.com/a.png"], "is a link"), ("x", "a list"),
    ([1], "a list"), ([url(b"GIF89a" + b"0" * 40)], "not a PNG, JPEG or WebP"), (["data:image/png;base64,"], "not a PNG"),
    ([url(png(8001, 2))], "too large"), ([url(png(pad=3 * 1024 * 1024))], "larger than 3 MB"),
    (["<svg onload=alert(1)>"], "picture 1")])
def test_what_is_no_picture_or_too_much_is_refused_and_nothing_is_kept(w, pics, says):  # noqa: F811
    w.on(PAID)
    r = w.post(text="look", pictures=pics)
    assert r.status_code == 400 and says in r.json()["error"], r.text
    assert w.read()["msgs"] == [] and w.asked == [] and count(w) == 0


def test_the_settings_say_how_many_and_how_large(w):  # noqa: F811
    w.on(PAID, pictures=1, picture_mb=1)
    assert w.read()["limits"]["pictures"] == 1 and w.read()["limits"]["picture_mb"] == 1
    assert "at most 1 picture (2" in w.post(text="x", pictures=[url(ONE)] * 2).json()["error"]
    assert "larger than 1 MB" in w.post(text="x", pictures=[url(png(pad=1024 * 1024))]).json()["error"]
    w.on(PAID, pictures=0)
    assert "takes no pictures" in w.post(text="x", pictures=[url(ONE)]).json()["error"] and w.asked == []
    v = OW.view(w.svc, "proj", True, False)
    html = draws(f"say(W.settingsHtml({json.dumps(v)}));")
    assert re.search(r'id="ow-pictures" min="0" max="8"[^>]* value="0"', html) and 'id="ow-picture_mb"' in html


# ------------------------------------------------------------------ who gets it

def test_a_model_that_cannot_see_is_passed_over_in_words(w):  # noqa: F811
    w.on(LOCAL, PAID)
    a = send(w, "look", ONE)[-1]
    assert [c["model"] for c in w.asked] == [PAID["model"]] and a["model"] == PAID["model"]
    assert a["note"] == "qwen-local cannot see pictures, so it was not asked"
    w.say("and without one?", TALK)
    assert w.asked[-1]["model"] == "qwen-local"


@pytest.mark.parametrize("backend, model, meta, can", [
    ("plan", "claude-sonnet-5-6", None, True), ("plan", "claude-sonnet-5-6", {"capabilities": '["tools"]'}, False),
    ("box", "qwen3-30b-claude-distill", None, False), ("box", "qwen3-30b-claude-distill", {"tags": '["coding"]'}, False),
    ("box", "qwen3-vl", {"capabilities": '["vision"]'}, True), ("box", "qwen3-vl", {"tags": '["vision"]'}, True),
    ("gone", "claude-sonnet-5-6", None, False)])
def test_who_can_see(w, monkeypatch, backend, model, meta, can):  # noqa: F811
    monkeypatch.setattr(w.svc.registry, "get", lambda m: meta)
    assert PIC.sees(w.svc, backend, model) is can


def test_a_full_disk_keeps_nothing_of_the_message_and_says_so(w, monkeypatch):  # noqa: F811
    w.on(PAID)
    real = PIC.keep

    def full(db, pid, mid, pics):
        real(db, pid, mid, pics[:1])
        raise OSError("database or disk is full")
    with monkeypatch.context() as m:
        m.setattr(PIC, "keep", full)
        r = w.post(text="look", pictures=[url(ONE), url(TWO)])
    assert r.status_code == 422 and "disk is full" in r.json()["error"] and w.read()["msgs"] == [] and count(w) == 0
    assert w.read()["running"] is False and send(w, "look", ONE)[-1]["state"] == "done"


def test_a_picture_that_is_gone_is_said_to_the_model_and_to_the_person(w):  # noqa: F811
    w.on(PAID)
    first = send(w, "look", ONE, TWO, answer=RuntimeError("down"))[0]["id"]
    w.db.execute("DELETE FROM owner_chat_pics WHERE w=3")
    w.answers = [TALK]
    w.post("/again", id=first)
    a = w.done()["msgs"][-1]
    assert a["state"] == "done" and a["note"] == "1 picture of this message is not kept any more"
    assert "1 picture of this message is not kept any more, so you do not see it" in prompt(w.asked[-1])


def test_a_made_up_picture_costs_no_time():
    from foundry_router.media import image_info
    t = time.monotonic()
    for raw in (b"\xff\xd8\xff" + b"\0" * 5_000_000, b"\xff\xd8" + b"\xff" * 5_000_000, b"\xff\xd8\xff" + b"\xff\x01" * 2_000_000):
        assert image_info(raw) == ("image/jpeg", None, None)
    assert time.monotonic() - t < 1
    jpeg = (b"\xff\xd8\xff\xe0\x00\x04ab" + b"\xff\xe1\x00\x06\xff\xc0zz" + b"\xff\xff\xc0\x00\x0b\x08"
            + struct.pack(">HH", 480, 640) + b"\x01\x01\x11\x00" + b"\xff\xd9")
    assert image_info(jpeg) == ("image/jpeg", 640, 480)


def test_when_none_can_see_the_message_stays_with_the_reason(w):  # noqa: F811
    w.on(LOCAL)
    msgs = send(w, "look", ONE)
    assert w.asked == [] and msgs[-1]["state"] == "failed" and len(msgs[0]["pics"]) == 1
    assert "qwen-local cannot see pictures" in msgs[-1]["note"] and "add one that can" in msgs[-1]["note"]
    w.svc.registry.upsert_auto("qwen-local", "discovery", tags=json.dumps(["vision"]))           # its tag says it can
    w.answers = [TALK]
    w.post("/again", id=msgs[0]["id"])
    assert w.done()["msgs"][-1]["state"] == "done" and images(w.asked[-1])[1] == [b64(ONE)]


def test_a_picture_is_one_projects_own(w):  # noqa: F811
    w.on(PAID)
    w.second(PAID)
    n = send(w, "look", ONE)[0]["pics"][0]["id"]
    s = w.boss[0]
    assert s.get(URL + "/picture", params={"project": "proj", "id": n}).status_code == 200
    for q in ({"project": "secret", "id": n}, {"project": "proj", "id": n + 1}, {"project": "nope", "id": n}, {"id": n},
              {"project": "proj", "id": -1}, {"project": "proj", "id": 2 ** 70}):
        assert s.get(URL + "/picture", params=q).status_code in (400, 404), q
    other = w.sign_in(LIMITED)[0]                                # (that key is for proj alone)
    assert other.get(URL + "/picture", params={"project": "secret", "id": n}).status_code == 404
    assert w.c.get(URL + "/picture", params={"project": "proj", "id": n}).status_code in (401, 403)


def test_a_user_gets_no_picture_of_another_users_project(garden):  # noqa: F811
    svc = garden["svc"]
    r = garden["c"].post("/v1/foundry/telemetry/heartbeat", headers=key("coord"), json={       # (else nobody knows it)
        "source": {"id": "coordinator:ws", "kind": "coordinator"}, "sent_ts": time.time(), "projects": ["garden", "castle"]})
    assert r.status_code == 200, r.text
    OW.save(svc, "castle", {"enabled": True, "routes": [{"backend": "attic", "model": "big"}]}, "ada")
    OC.ensure(svc.db)
    mid = svc.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text, open, pics) VALUES "
                         "('castle', 1, 'person', 'x', 1, 1)")
    PIC.keep(svc.db, "castle", mid, [("image/png", 3, 2, ONE)])
    c, _ = signed_in(garden, "robin")
    for project in ("castle", "garden"):
        assert c.get(URL + "/picture", params={"project": project, "id": 1}).status_code == 404
    assert signed_in(garden)[0].get(URL + "/picture", params={"project": "castle", "id": 1}).content == ONE


# ------------------------------------------------------------------ how long it stays

def test_pictures_go_with_their_rows(w):  # noqa: F811
    w.on(PAID, keep_days=7)
    send(w, "old", ONE)
    w.now += 8 * OW.DAY
    w.beat()
    w.boss = w.sign_in()                            # (that of a week ago has ended)
    send(w, "new", TWO)
    assert [m["text"] for m in w.read()["msgs"] if m["role"] == "person"] == ["new"] and count(w) == 1
    w.on(PAID, pictures_keep_mb=1)
    half = png(pad=512 * 1024 - 12 - len(png()))
    send(w, "more", half)
    assert count(w) == 2
    send(w, "most", half)                           # above the room of a project the oldest goes, its message stays
    msgs = [m for m in w.read()["msgs"] if m["role"] == "person"]
    assert [(m["text"], len(m["pics"]), m["pics_gone"]) for m in msgs] == [("new", 0, 1), ("more", 1, 0),
                                                                           ("most", 1, 0)]
    assert "not kept any more" in draws(f"say(W.msgHtml({json.dumps(msgs[0])}, null, 'proj'))")


def test_pictures_go_with_the_project(w):  # noqa: F811
    w.on(PAID)
    w.second(PAID)
    send(w, "look", ONE)
    send(w, "look", TWO, project="secret")
    OC.project_gone(w.svc, "proj")
    assert count(w) == count(w, "secret") == 1


def test_a_deleted_users_pictures_go(garden):  # noqa: F811
    db = garden["svc"].db
    OC.ensure(db)
    for who in ("user:robin", "user:ada"):
        mid = db.execute("INSERT INTO owner_chat_msgs (project, role, by_who, pics) VALUES ('garden','person',?,1)",
                         (who,))
        PIC.keep(db, "garden", mid, [("image/png", 3, 2, ONE)])
    OC.user_gone(db, "robin")
    left = db.query("SELECT m.by_who FROM owner_chat_pics p JOIN owner_chat_msgs m ON m.id=p.msg")
    assert [r["by_who"] for r in left] == ["user:ada"] and len(db.query("SELECT id FROM owner_chat_msgs")) == 2


def test_an_older_table_takes_pictures_too(w):  # noqa: F811
    """What v0.181.428 made: no column for pictures and no table of them."""
    for sql in OC.SCHEMA:
        if "owner_chat_msgs" in sql and "idx_owner_chat_asked" not in sql:
            w.db.execute(sql.replace(", asked TEXT,\n      pics INTEGER DEFAULT 0", ""))
    w.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text, open) VALUES ('proj', ?, 'person', 'before', 1)",
                 (w.now,))
    w.on(PAID)
    assert [m["text"] for m in send(w, "look", ONE)] == ["before", "look", TALK["say"]]


def test_no_picture_is_in_the_training_data_or_a_log(w, caplog):  # noqa: F811
    from foundry_router import history
    w.on(PAID)
    seen, real = [], w.chat

    async def chat(*a, **kw):
        seen.append((capture.current_purpose(), capture._decision.get()))
        return await real(*a, **kw)
    w.svc.pool.chat = chat
    big = png(pad=400)
    caplog.set_level(logging.DEBUG)
    msgs = send(w, "look", big, answer=RuntimeError(f"bad request: {b64(big)}"))
    assert b64(big)[:200] not in msgs[-1]["note"] and "(picture)" in msgs[-1]["note"]
    assert b64(big)[:200] not in caplog.text
    w.say("words only", TALK)
    assert seen == [("owner_pictures", False), ("operator_chat", None)]
    assert "owner_chat" not in open(history.__file__, encoding="utf-8").read()       # it does not read these tables


# ------------------------------------------------------------------ the page

def test_the_page_sends_pictures_and_keeps_them_until_they_are_sent(w):  # noqa: F811
    w.on(PAID)
    send(w, "look", ONE)
    got = draws(PAGE % (json.dumps(w.read()), """
        global.createImageBitmap = async f => { if (f.bad) throw new Error("x"); return {width: 3136, height: 100}; };
        const sizes = []; document.createElement = () => ({getContext: () => ({fillRect() {}, drawImage() {}}),
          toDataURL(t) { sizes.push([this.width, this.height]); return "data:" + t + ";base64,AAAA"; }});
        const f = (type, more) => ({type, size: 9, ...more}), out = {};
        await open("proj"); out.html = els["#ow-msgs"].innerHTML;
        els["#ow-file"].files = [f("image/png"), f("image/heic"), f("text/plain")]; await els["#ow-file"].onchange();
        await new Promise(r => setImmediate(r));
        const stop = [];
        const paste = (n, files) => els["#ow-text"].onpaste({preventDefault: () => stop.push(n), clipboardData: {files}});
        paste(1, [f("image/jpeg", {bad: 1})]);
        paste(2, []);
        els["#ow-write"].classList = {toggle() {}};
        els["#ow-write"].ondrop({preventDefault: () => stop.push(3),
                                 dataTransfer: {types: ["Files"], files: [1, 2, 3].map(() => f("image/jpeg"))}});
        await new Promise(r => setImmediate(r));
        out.stop = stop; out.said = said.map(x => x[0]); out.sizes = sizes[0]; out.need = els["#ow-text"].required;
        await open("other"); out.other = els["#ow-new"].innerHTML;
        await open("proj"); out.kept = (els["#ow-new"].innerHTML.match(/<img/g) || []).length;
        els["#ow-new"].onclick(press("data-ow-drop", 0));
        await els["#ow-write"].onsubmit(no);
        out.sent = sent.filter(x => x[1]).map(x => x[1].body); out.after = els["#ow-new"].innerHTML; say(out);"""))
    assert "/control/api/owner-watch/chat/picture?project=proj&amp;id=1" in got["html"] and 'alt="Picture 1' in got["html"]
    assert got["sizes"] == [1568, 50] and got["need"] is False and got["other"] == "" and got["kept"] == 4
    assert got["stop"] == [1, 3]
    assert got["said"] == ["This browser cannot read that picture.", "A message takes at most 4 pictures."]
    assert got["sent"] == [{"project": "proj", "text": "", "pictures": ["data:image/jpeg;base64,AAAA"] * 3}]
    assert got["after"] == ""


def test_a_picture_counts_as_a_picture_and_not_by_its_letters():
    """A chat without one counts as before."""
    from foundry_router.budget import estimate_tokens
    m = [{"role": "user", "content": "look"}]
    one = estimate_tokens([{**m[0], "images": ["A" * 4_000_000]}])
    assert one == estimate_tokens(m) + 5000
    assert estimate_tokens(m) == len(json.dumps(m)) // 4 and estimate_tokens(["a"]) == 1 and estimate_tokens([]) == 0
    assert estimate_tokens([{"name": "t", "images": "no list"}]) == len('[{"name": "t", "images": "no list"}]') // 4


# ------------------------------------------------------------------ from another program

@pytest.fixture()
def o(w):  # noqa: F811
    from tests.test_owner_model_v429f import Out
    return Out(w)


def part(raw, kind="image_url"):
    return {"type": kind, "image_url": {"url": url(raw)} if kind == "image_url" else url(raw)}


def turn(text, *parts):
    return {"role": "user", "content": [*([{"type": "text", "text": text}] if text else []), *parts]}


def test_a_picture_from_another_program_is_in_the_one_conversation(o):
    w = o.w  # noqa: F811
    o.on(LOCAL, PAID)
    w.answers = [TALK]
    said = o.says(turn("What is this?", part(ONE), part(TWO, "input_image")))
    assert said == TALK["say"] + "\n\n(qwen-local cannot see pictures, so it was not asked.)"
    assert [c["model"] for c in w.asked] == [PAID["model"]] and images(w.asked[0])[1] == [b64(ONE), b64(TWO)]
    me = w.read()["msgs"][0]
    assert me["text"] == "What is this?" and [(p["w"], p["h"]) for p in me["pics"]] == [(3, 2), (5, 4)]
    # the program sends the old picture with every later message: it is not kept again
    o.says(turn("What is this?", part(ONE), part(TWO)), {"role": "assistant", "content": said}, turn("And now?"))
    assert not any(images(w.asked[-1])) and w.asked[-1]["model"] == "qwen-local" and count(w) == 2
    assert "You cannot see pictures" in prompt(w.asked[-1])      # (that model)


def test_the_same_words_with_another_picture_are_another_question(o):
    o.on(PAID)
    for raw, asked in ((ONE, 1), (ONE, 1), (TWO, 2)):
        o.says(turn("this?", part(raw)))
        OM._GIVEN.clear()                                        # (so the same again is the program's second try)
        assert len(o.w.asked) == asked == count(o.w)
    o.says(turn("", part(ONE)))
    assert o.rows()[-2] == ("person", "") and count(o.w) == 3


def test_what_another_program_sends_has_the_same_limits(o):
    o.on(LOCAL, pictures=1)
    for parts, says in (([part(ONE), part(TWO)], "at most 1 picture"),
                        ([{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}], "is a link"),
                        ([{"type": "image_url"}], "picture 1 is empty"),
                        ([{"type": "input_audio", "input_audio": {}}], "without the file")):
        r = o.ask(turn("look", *parts))
        assert r.status_code == 400 and says in r.json()["error"]["message"], r.text
    assert o.rows() == [] and o.w.asked == []
    r = o.ask(turn("look", part(ONE)))                           # no model of the list can see
    assert r.status_code == 422 and "cannot see pictures" in r.json()["error"]["message"]
    assert o.rows()[0] == ("person", "look") and o.w.asked == [] and count(o.w) == 1
    seen = [m["capabilities"]["vision"] for m in o.c.get("/v1/models", headers=bearer_("phone")).json()["data"]]
    o.on(LOCAL, pictures=0)
    now = [m["capabilities"]["vision"] for m in o.c.get("/v1/models", headers=bearer_("phone")).json()["data"]]
    assert (seen, now) == ([True], [False])
    how = o.w.boss[0].get("/control/api/owner-watch?project=proj").json()["outside"]
    assert '"attachment": false' in how["paste"] and '"image"' not in how["paste"]


def bearer_(name):
    from tests.test_owner_model_v429f import bearer
    return bearer(name)
