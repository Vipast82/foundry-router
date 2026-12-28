"""v0.181.379: evidence pictures as lossless WebP. Every pixel stays the same, every place that
looks for a frame finds it, and a model is always sent a PNG or a JPEG."""
import hashlib
import io
import json
import random
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

Image = pytest.importorskip("PIL.Image")

from foundry_coordinator import artifacts, evidence_images as E, profile
from foundry_coordinator.projects.roblox import studio_gate as RG
from tests.coordinator.test_studio_gate import G, STORY_OK, fakes, gate_file, repo, story_plan  # noqa: F401
from tests.coordinator.test_studio_gate_calls import _capture_gate

ROOT = Path(__file__).resolve().parents[2]


def picture(mode="RGB", size=(64, 40), kind="PNG", **kw) -> bytes:
    n = {"RGB": 3, "RGBA": 4, "L": 1, "LA": 2}.get(mode, 3)
    im = Image.frombytes(mode if mode != "P" else "RGB", size, random.Random(5).randbytes(size[0] * size[1] * n))
    if mode == "P":
        im = im.quantize(16)
    out = io.BytesIO()
    im.save(out, kind, **kw)
    return out.getvalue()


def pixels(blob: bytes, mode="RGBA") -> bytes:
    return Image.open(io.BytesIO(blob)).convert(mode).tobytes()


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L", "LA", "P"])
def test_every_pixel_survives_there_and_back(mode):
    png = picture(mode)
    webp = E.to_webp(png)
    assert E.mime(webp) == "image/webp" and pixels(webp) == pixels(png)
    kind, sent = E.for_model(webp)
    assert kind == "image/png" and E.mime(sent) == "image/png" and pixels(sent) == pixels(png)


def test_a_picture_that_would_lose_something_is_refused():
    im = Image.new("I;16", (8, 8), 40_000)
    out = io.BytesIO()
    im.save(out, "PNG")
    with pytest.raises(ValueError, match="without a loss"):
        E.to_webp(out.getvalue())


def test_png_and_jpeg_go_to_a_model_as_they_are_and_nothing_else_does():
    png, jpg = picture(), picture(kind="JPEG")
    assert E.for_model(png) == ("image/png", png) and E.for_model(jpg) == ("image/jpeg", jpg)
    assert E.for_model(b"GIF89a....") == ("", b"")
    assert E.for_model(E.to_webp(png)[:60]) == ("", b"")                      # cut off
    assert E.for_model(b"RIFF\x04\x00\x00\x00WEBP") == ("", b"")


def test_a_picture_too_large_as_png_goes_as_jpeg(monkeypatch):
    webp = E.to_webp(picture())
    monkeypatch.setattr(E, "SEND_MAX", 100)
    kind, sent = E.for_model(webp)
    assert kind == "image/jpeg" and sent[:3] == b"\xff\xd8\xff"


@pytest.mark.parametrize("save", [{"lossless": True}, {"quality": 70}, {"lossless": True, "exif": b"Exif\0\0x"}])
def test_the_size_of_a_webp_is_read_without_a_decoder(save):
    for mode in ("RGB", "RGBA"):
        blob = picture(mode, (333, 47), "WEBP", **save)
        got = artifacts.sniff_image(blob) if hasattr(artifacts, "sniff_image") else E.webp_info(blob)
        assert (got["width"], got["height"], got["complete"]) == (333, 47, True), got
    assert not E.webp_info(blob[:-9])["complete"]                             # half written
    assert not E.webp_info(b"RIFF\x04\x00\x00\x00WEBP")["complete"]


def test_a_suite_that_asks_for_webp_gets_it(tmp_path):
    png = picture(size=(390, 844))
    g, sized = _capture_gate(tmp_path, lambda s: png)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/lunch_390x844.webp runtime=playtest")
    f = tmp_path / "docs/evidence/CS/lunch_390x844.webp"
    assert E.mime(f.read_bytes()) == "image/webp" and pixels(f.read_bytes()) == pixels(png)
    assert sized == [(390, 844), None]                     # the size in the name counts as for a PNG
    assert any(x.startswith("PASS: CAPTURE docs/evidence/CS/lunch_390x844.webp 390x844") for x in g.capture_log)


def test_a_capture_that_cannot_become_webp_fails_and_writes_nothing(tmp_path):
    g, _ = _capture_gate(tmp_path, lambda s: b"\x89PNG\r\n\x1a\n" + b"\0" * 40)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/x.webp runtime=playtest")
    assert not (tmp_path / "docs/evidence/CS/x.webp").exists()
    assert any("FAIL: CAPTURE docs/evidence/CS/x.webp - WebP conversion failed" in x for x in g.capture_log)


@pytest.fixture
def ext():
    was = RG.PICTURE_EXT
    yield
    RG.PICTURE_EXT = was


def test_the_game_says_which_format_its_stories_use(tmp_path, ext):
    assert RG.picture_ext(str(tmp_path)) == ".png"                            # no game.toml, as AU
    for text, want in (("[gate]\n", ".png"), ('[gate]\npicture_format = "webp"\n', ".webp"),
                       ('[gate]\npicture_format = "WebP"\n', ".webp"), ("gate = 3\n", ".png"),
                       ('[gate]\npicture_format = "../x"\n', ".png")):
        (tmp_path / "game.toml").write_text(text, encoding="utf-8")
        assert RG.picture_ext(str(tmp_path)) == want
        RG.PICTURE_EXT = ".jpg"
        if "gate = 3" not in text:
            RG.configure_from(str(tmp_path))
            assert RG.PICTURE_EXT == want


def test_a_story_run_writes_webp_when_the_game_says_so(fakes, repo, ext):
    set_rules, _ = fakes
    set_rules([{"tool": "execute_luau", "match": "mountAndCheck", "text": STORY_OK},
               {"tool": "get_console_output", "text": ""}])
    (repo / "game.toml").write_text('[gate]\npicture_format = "webp"\n', encoding="utf-8")
    story_plan(repo)
    out = []
    code = G.main(["--repo", str(repo), "stories", "--sprint", "UI-T0"], out=out.append)
    v = json.load(open(gate_file(repo, "UI-T0", "latest.json")))
    assert code == 0 and v["captures"], out
    for c in v["captures"]:
        blob = (repo / c["path"]).read_bytes()
        assert c["path"].endswith(".webp")
        w, h = map(int, c["size"].split("x"))
        got = E.webp_info(blob)
        assert (got["width"], got["height"]) == (w, h) and c["capture_size"] == c["size"]


def test_a_rule_that_names_png_frames_also_takes_webp():
    got = profile._frame_globs(["docs/evidence/{task}/*.png"])
    assert "docs/evidence/{task}/*.webp" in got and got[0] == "docs/evidence/{task}/*.png"


def test_the_visual_review_signs_the_file_and_is_sent_a_png(tmp_path):
    from foundry_coordinator.visual_approval import _required
    rel, png = "docs/evidence/UI-02/hud.webp", picture()
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_bytes(E.to_webp(png))
    sha = hashlib.sha256((tmp_path / rel).read_bytes()).hexdigest()
    P = SimpleNamespace(profile=SimpleNamespace(workspace=str(tmp_path), in_workspace=lambda p: p == rel))
    spec, rule = SimpleNamespace(task_id="UI-02", scope=[rel]), SimpleNamespace(artifacts=["docs/evidence/{task}/*.webp"])
    frames, problem = _required(P, spec, rule, {rel: sha})
    assert not problem and [(r, m) for r, m, _ in frames] == [(rel, "image/webp")]
    [(r, kind, sent)] = E.as_sent(frames)
    assert (r, kind) == (rel, "image/png") and pixels(sent) == pixels(png)
    (tmp_path / rel).write_bytes(E.to_webp(picture(size=(64, 41))))
    assert "changed" in _required(P, spec, rule, {rel: sha})[1]


def test_a_lane_records_a_webp_capture(tmp_path):
    ws = tmp_path / "ws"
    f = ws / "docs/evidence/T1/a.webp"
    f.parent.mkdir(parents=True)
    f.write_bytes(E.to_webp(picture()))
    allowed = profile._frame_globs(["docs/evidence/T1/*.png"])
    from foundry_coordinator.store import Store
    st = artifacts.ArtifactStore(Store(str(tmp_path / "c.sqlite")), str(tmp_path / "state"))
    r = st.record(project_id="p", task_id="T1", run_id="r", session_id="s", workspace=str(ws),
                  path="docs/evidence/T1/a.webp", allowed=allowed)
    assert r["status"] == "recorded", r
    assert r["artifact"]["mime"] == "image/webp" and r["artifact"]["width"] == 64


def test_the_kit_starts_with_webp():
    kit = ROOT / "kits" / "roblox" / "template"
    assert re.search(r'^picture_format = "webp"', (kit / "game.toml").read_text(encoding="utf-8"), re.M)
    assert '%s__%d_%s_%s.webp' in (kit / "tests/lib/VisDiff.lua").read_text(encoding="utf-8")
    example = (ROOT / "foundry_coordinator/projects/roblox/project.example.toml").read_text(encoding="utf-8")
    assert '"docs/evidence/{task}/*.webp"' in example and '"docs/evidence/{task}/**/*.webp"' in example


def test_no_list_of_picture_kinds_forgot_webp():
    """A place that takes .png and .jpg frames takes .webp ones."""
    bad = []
    for base in ("foundry_coordinator",):
        for p in (ROOT / base).rglob("*.py"):
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"png['\"|?,)]", line) and re.search(r"jpe?\??g['\"|),]", line) and "webp" not in line.lower() \
                        and 'else "image/jpeg"' not in line:
                    bad.append(f"{p.relative_to(ROOT).as_posix()}:{n}: {line.strip()[:120]}")
    assert not bad, "\n".join(bad)
