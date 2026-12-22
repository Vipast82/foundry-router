"""The pictures a review did not accept after its last round: who answers, what the coordinator
gets, the tab."""
import base64
import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from foundry_router.config import ClientConfig
from tests.test_control_board import PAGE, PRELUDE
from tests.test_control_center import BRIDGE_A_KEY, COORD, INF_KEY, cc, login  # noqa: F401
from tests.test_owner_settings_v318 import _son, env  # noqa: F401

P = "/control/api/pictures/"
W = "/v1/foundry/control/pictures"
PNG = b"\x89PNG\r\n\x1a\n a picture"


def item(i="a1", rel="docs/evidence/A-1/menu.png", blob=PNG, **kw):
    return {"id": i, "task": "A-1", "title": "The menu", "rel": rel, "sha": "ab", "revision": "r1",
            "finding": "a button is missing", "image": base64.b64encode(blob).decode(), **kw}


def _ask(client, *items, project="proj", key=COORD):
    r = client.post(W + "/ask", headers=key, json={"project": project, "items": list(items)})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_owner_answers_and_the_coordinator_takes_it(env):  # noqa: F811
    son, sh = _son(env)
    c, k = env["c"], {"Authorization": "Bearer c-key"}
    env["svc"].config_store.config.clients.append(
        ClientConfig(name="coordinator-2", key="c-key", scopes=["orchestration"]))
    assert _ask(c, item(), item("b2", "docs/evidence/A-1/shop.png"), project="sonsgame", key=k)["new"] == 2
    assert _ask(c, item(), project="sonsgame", key=k)["new"] == 0                       # sent again: once
    d = son.get(P + "sonsgame").json()
    assert [(x["id"], x["picture"]) for x in d["open"]] == [("a1", 1), ("b2", 1)] and not d["answered"]
    r = son.get(P + "sonsgame/a1/image")
    assert r.content == PNG and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    # no CSRF header, no session, another project, no yes or no
    assert son.post(P + "sonsgame/a1", json={"yes": True}).status_code == 403
    peer = TestClient(env["peer"], base_url="https://testserver")
    assert peer.get(P + "sonsgame").status_code == 401 and peer.get(P + "sonsgame/a1/image").status_code == 401
    assert son.get(P + "animaluprising").status_code == 404
    assert son.post(P + "sonsgame/a1", headers=sh, json={"yes": "no"}).status_code == 400
    assert son.post(P + "sonsgame/a1", headers=sh, json={"yes": False, "note": "five, please"}).status_code == 200
    got = c.get(W + "?project=sonsgame", headers=k).json()
    [a] = got["answers"]
    assert (a["yes"], a["note"], a["task"], got["open_tasks"]) == (False, "five, please", "A-1", ["A-1"])
    # changed before it was taken: the old answer is not taken, the new one comes
    assert son.post(P + "sonsgame/a1", headers=sh, json={"yes": True}).status_code == 200
    take = {"project": "sonsgame", "answers": [["a1", a["at"]]]}
    assert c.post(W + "/taken", headers=k, json=take).status_code == 200
    [a] = c.get(W + "?project=sonsgame", headers=k).json()["answers"]
    assert a["yes"] is True
    c.post(W + "/taken", headers=k, json={**take, "answers": [["a1", a["at"]]]})
    assert c.get(W + "?project=sonsgame", headers=k).json()["answers"] == []
    assert son.post(P + "sonsgame/a1", headers=sh, json={"yes": False}).status_code == 404
    d = son.get(P + "sonsgame").json()
    assert (d["answered"][0]["state"], d["answered"][0]["yes"], d["answered"][0]["picture"]) == ("done", 1, 0)
    assert son.get(P + "sonsgame/a1/image").status_code == 404                   # the picture is gone


def test_no_key_and_no_session_of_the_machine_answers(client, cc):  # noqa: F811
    _ask(client, item())
    h = login(client)                             # an operator key that belongs to no user
    assert client.get(P + "proj").status_code == 403
    assert client.post(P + "proj/a1", headers=h, json={"yes": True}).status_code == 403
    client.cookies.clear()
    for key in (INF_KEY, BRIDGE_A_KEY):
        k = {"Authorization": f"Bearer {key}"}
        assert client.get(W + "?project=proj", headers=k).status_code in (401, 403)
        assert client.post(W + "/ask", headers=k, json={"project": "proj", "items": [item("x")]}
                           ).status_code in (401, 403)
    assert client.post(P + "proj/a1", headers=COORD, json={"yes": True}).status_code in (401, 403)


def test_a_newer_picture_takes_the_older_ones_place(client, cc):  # noqa: F811
    _ask(client, item("old"))
    _ask(client, item("new"), item("page", "docs/x.png", b"<html>hello"))
    rows = client.app.state.services.db.query("SELECT id, mime FROM picture_asks ORDER BY id")
    assert rows == [{"id": "new", "mime": "image/png"}, {"id": "page", "mime": ""}]     # no picture: not kept
    for bad in ({"image": "not base64!"}, {"id": ""}, {"task": "x" * 81}):
        r = client.post(W + "/ask", headers=COORD, json={"project": "proj", "items": [item("z", **bad)
                                                                                      if "id" not in bad else
                                                                                      {**item(), **bad}]})
        assert r.status_code == 400, bad


def test_a_question_is_withdrawn_unless_it_was_answered(client, cc):  # noqa: F811
    h = login(client)
    _ask(client, item("a1"), item("b1", rel="docs/evidence/A-1/shop.png"))
    q = client.get(W + "?project=proj", headers=COORD).json()["questions"]
    assert [(x["id"], x["task"]) for x in q] == [("a1", "A-1"), ("b1", "A-1")] and q[0]["sha"]
    svc = client.app.state.services
    svc.db.execute("UPDATE picture_asks SET state='answered', answered_ts=1 WHERE id='b1'")
    r = client.post(W + "/withdraw", headers=COORD, json={"project": "proj", "ids": ["a1", "b1", "zz"]})
    assert r.json() == {"ok": True, "gone": 1}
    got = client.get(W + "?project=proj", headers=COORD).json()
    assert got["questions"] == [] and [x["id"] for x in got["answers"]] == ["b1"]
    assert client.post(W + "/withdraw", headers=h, json={"project": "proj", "ids": ["b1"]}).status_code in (401, 403)


def _js() -> str:
    script = re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", PAGE.read_text(encoding="utf-8"),
                        re.S)[0]
    i = script.index("S.pi = {data: null")
    return script[i:script.index("/* =====", i)]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab_draws_escaped_and_sends_the_answer_with_the_note(tmp_path):
    row = {"id": "a1", "task": "A-1", "title": "<b>Menu</b>", "rel": "docs/menu.png", "finding": "<i>gone</i>",
           "picture": 1, "state": "open", "yes": 0, "note": ""}
    d = {"open": [row, {**row, "id": "b2", "picture": 0}],
         "answered": [{**row, "id": "c3", "state": "answered", "yes": 0, "note": "<u>five</u>", "answered_ts": 5},
                      {**row, "id": "d4", "state": "done", "yes": 1, "answered_ts": 4}]}
    f = tmp_path / "t.js"
    f.write_text(PRELUDE.replace("async function api() { return reply; }", "") + r"""
const calls = []; let refuse = "";
async function api(p, o) { if (o) { calls.push([p, o.body]); if (refuse) throw new Error(refuse); } return reply; }
const toast = () => {}; const vals = {};
""" + _js() + "\nreply = " + json.dumps(d) + r""";
(async () => {
  await renderPictures(); const first = el.innerHTML;
  S.pi.notes.a1 = "five, please"; await pictureClick("pi-no", {dataset: {id: "a1"}});
  refuse = "<gone>"; await pictureClick("pi-yes", {dataset: {id: "b2"}});
  console.log(JSON.stringify({first, last: el.innerHTML, calls}));
})().catch(e => { console.error(e); process.exit(1); });
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    assert "Check the picture reviewer" not in r.stdout                  # nothing to label: no section
    o = json.loads(r.stdout.strip().splitlines()[-1])
    h = o["first"]
    for x in ("<b>Menu", "<i>gone", "<u>five"):
        assert x not in h and x.replace("<", "&lt;").replace(">", "&gt;") in h, x
    assert "pictures/proj/a1/image" in h and "pictures/proj/b2/image" not in h
    assert "(2)" in h and h.count("Change to") == 1                      # a taken answer stays
    assert o["calls"] == [["pictures/proj/a1", {"yes": False, "note": "five, please"}],
                          ["pictures/proj/b2", {"yes": True, "note": ""}]]
    assert "&lt;gone&gt;" in o["last"]


def test_the_page_has_the_tab_wired():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="tab-pictures"' in html and 'id="v-pictures"' in html
    assert 'if (S.view === "pictures") return renderPictures();' in html
    assert 'else if (a.startsWith("pi-")) pictureClick(a, b);' in html


# ------------------------------------------------------------------ v0.181.374: is the reviewer right?

def test_the_owner_labels_past_pictures_and_is_not_told_what_was_said(env):  # noqa: F811
    son, sh = _son(env)
    c, k = env["c"], {"Authorization": "Bearer c-key"}
    env["svc"].config_store.config.clients.append(
        ClientConfig(name="coordinator-2", key="c-key", scopes=["orchestration"]))
    it = {"id": "l1", "task": "A-1", "rel": "docs/evidence/A-1/menu.png", "image": base64.b64encode(PNG).decode(),
          "fault": True, "finding": "the button is cut off"}
    send = lambda *x: c.post(W + "/labels", headers=k, json={"project": "sonsgame", "items": list(x)})   # noqa: E731
    assert send(it, {**it, "id": "l2"}).json()["new"] == 2 and send(it).json()["new"] == 0
    assert send({**it, "id": "l3", "image": base64.b64encode(b"text").decode()}).status_code == 400
    d = son.get(P + "sonsgame").json()
    assert d["labels"] == {"open": 2, "answered": 0, "rows": [
        {"id": "l1", "task": "A-1", "rel": it["rel"]}, {"id": "l2", "task": "A-1", "rel": it["rel"]}]}
    assert not d["open"] and "cut off" not in json.dumps(d)
    assert son.get(P + "sonsgame/l1/image").content == PNG
    # a label is no answer to a question: it waits for nobody and opens nothing
    assert son.post(P + "sonsgame/l1", json={"yes": True}).status_code == 403
    assert son.post(P + "sonsgame/l1", headers=sh, json={"yes": False}).status_code == 200
    got = c.get(W + "?project=sonsgame", headers=k).json()
    assert got["answers"] == [] and got["open_tasks"] == []
    [a] = c.get(W + "/labels?project=sonsgame", headers=k).json()["answers"]
    assert (a["id"], a["good"]) == ("l1", False)
    for body in ([["l1", a["at"] - 1]], [["l1", a["at"]]]):                      # changed meanwhile: comes again
        assert c.post(W + "/labels/taken", headers=k, json={"project": "sonsgame", "answers": body}).status_code == 200
        left = c.get(W + "/labels?project=sonsgame", headers=k).json()["answers"]
        assert len(left) == (body[0][1] != a["at"])
    assert son.get(P + "sonsgame/l1/image").status_code == 404
    assert son.post(P + "sonsgame/l1", headers=sh, json={"yes": True}).status_code == 404
    assert son.get(P + "sonsgame").json()["labels"]["answered"] == 1
    for key in (INF_KEY, BRIDGE_A_KEY):
        bad = {"Authorization": f"Bearer {key}"}
        assert c.get(W + "/labels?project=sonsgame", headers=bad).status_code in (401, 403)
        assert c.post(W + "/labels", headers=bad, json={"project": "sonsgame", "items": [it]}).status_code in (401, 403)
        assert c.post(W + "/labels/taken", headers=bad, json={"project": "sonsgame", "answers": []}).status_code in (401, 403)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab_shows_the_pictures_to_label(tmp_path):
    f = tmp_path / "t.js"
    d = {"open": [], "answered": [], "labels": {"open": 40, "answered": 60, "rows": [
        {"id": "l<1>", "task": "A-1", "rel": "docs/<b>.png"}]}}
    f.write_text(PRELUDE + _js() + "\nreply = " + json.dumps(d) + """;
renderPictures().then(() => console.log(JSON.stringify(el.innerHTML))).catch(e => { console.error(e); process.exit(1); });
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    h = json.loads(r.stdout.strip().splitlines()[-1])
    assert "Check the picture reviewer (40 left)" in h and "60 labelled so far" in h
    assert "docs/&lt;b&gt;.png" in h and "l<1>" not in h and "Looks right" in h and "Has a fault" in h
    assert "pictures/proj/l%3C1%3E/image" in h
