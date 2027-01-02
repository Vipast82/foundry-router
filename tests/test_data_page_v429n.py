"""Logs -> Data with an admin key that is limited to projects: the buttons it may not use are grey
and say which key can. What the server refuses decides; the page only shows it."""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from tests.test_project_keys_v429l import A, H, _held, _protect, env     # noqa: F401 (env is a fixture)

HTML = (pathlib.Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
        / "index.html").read_text(encoding="utf-8")
# the button, what stands on it, and where it sends
BUTTONS = [(".dx-clear", "Clear…", "data/clear", {"table": "events", "older_than_days": 30}),
           ("#dx-prune", "Prune now", "data/prune", {}),
           ("#dx-save", "Save retention", "config/data_retention", {"days": {}}),
           ("#hf-save", "Save history settings", "config/history", {"enabled": True}),
           ("[onclick^=restoreConfigVersion]", "restore", "config/versions/1/restore", {}),
           ("[onclick^=restoreSnapshot]", "restore", "snapshots/1/restore", {}),
           ("[onclick^=takeSnapshot]", "Take a snapshot now", "snapshots", {"reason": "made up"})]
# one file about the whole router: it only reads, and is closed for that key all the same
WHOLE = "[onclick*=diagnostics]"
# what only reads stays usable: what the button does, and the address it asks
READS = [("showConfigVersion", "config/versions")]


def _function(name):
    start = HTML.index(f"async function {name}(")
    return HTML[start:HTML.index("\n}\n", start) + 3]


def test_each_of_them_is_refused_for_that_key_and_for_no_other(env):     # noqa: F811
    _protect(env)                                          # an admin page without keys asks nobody
    for _, text, address, body in BUTTONS:
        assert f">{text}</button>" in HTML and re.search(
            r"api\([\"`]" + address.replace("/1/", r"/\$\{id\}/") + r"[\"`]", HTML), address
        r = env["c"].post(A + address, json=body, headers=H("limited"))
        assert _held(r), (address, r.status_code)
        r = env["c"].post(A + address, json=body, headers=H("full"))
        assert r.status_code != 403, (address, r.text)
    for _, address in READS:
        assert env["c"].get(A + address, headers=H("limited")).status_code == 200, address
    assert _held(env["c"].get(A + "diagnostics", headers=H("limited")))
    assert env["c"].get(A + "diagnostics", headers=H("full")).status_code == 200
    # the card asks this address, and its answer is the title of the buttons
    assert _held(env["c"].get(A + "backup", headers=H("limited")))
    assert env["c"].get(A + "backup", headers=H("full")).status_code == 200


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_makes_them_grey_for_that_key_only():
    script = """
const names = %s, no = "another key can do this";
let buttons, current = "Data", status;
const api = async () => { if (status) throw Object.assign(new Error(no), {status}); return {admins: null}; };
const esc = s => s, $ = () => ({appendChild() {}});
const document = {createElement: () => ({}), querySelectorAll: q => q.split(",").map(x => buttons[x.trim()]).filter(Boolean)};
%s
(async () => {
  const out = [];
  for (status of [403, 500]) {
    buttons = Object.fromEntries(names.map(n => [n, {disabled: false, title: ""}]));
    await backupCard();
    out.push(buttons);
  }
  console.log(JSON.stringify(out));
})();""" % (json.dumps([b[0] for b in BUTTONS] + [WHOLE]), _function("backupCard"))
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    held, other = json.loads(r.stdout)
    assert all(b == {"disabled": True, "title": "another key can do this"} for b in held.values()), held
    assert all(b == {"disabled": False, "title": ""} for b in other.values()), other


def test_the_page_draws_those_buttons_as_they_are_looked_for():
    """By what they do: the start of their onclick. And none that only reads is among them."""
    grey = re.search(r'querySelectorAll\(("#dx-all.*?)\)\.forEach', _function("backupCard"), re.S).group(1)
    names = re.findall(r"\[onclick\^=(\w+)\]", grey)
    assert names == ["restoreConfigVersion", "restoreSnapshot", "takeSnapshot"]
    assert WHOLE in grey and re.findall(r'<button[^>]*onclick="[^"]*diagnostics[^"]*"[^>]*>([^<]*)<', HTML) == ["Download diagnostic bundle"]
    for name in names:
        assert f'<button class="act" onclick="{name}(' in HTML and f"window.{name} = async" in HTML
    for name, _ in READS:
        assert re.search(rf'<button class="act[^"]*" onclick="{re.escape(name)}', HTML)
        assert not any(name.startswith(x) for x in names)


def test_the_card_comes_after_the_page_is_drawn():
    assert re.search(r'"Data":\s+async \(\) => \{ await tabData\(\); await backupCard\(\);', HTML)


def test_what_all_projects_wrote_is_not_told_to_that_key(env):     # noqa: F811
    from foundry_router import training_prep
    _protect(env)
    at = training_prep._dirs(env["svc"])["status"]
    at.parent.mkdir(parents=True, exist_ok=True)
    at.write_text(json.dumps({"state": "done", "finished": 1.0, "dataset": {
        "models": {"local-a": 3}, "writer_not_known": 2, "sessions": 1}}), encoding="utf-8")
    got = {who: {k: v for k, v in env["c"].get(A + "training", headers=H(who)).json()["prep"]["run"]["dataset"].items()
                 if k in ("models", "writer_not_known", "sessions")} for who in ("full", "limited")}
    assert got == {"full": {"models": {"local-a": 3}, "writer_not_known": 2, "sessions": 1}, "limited": {"sessions": 1}}
