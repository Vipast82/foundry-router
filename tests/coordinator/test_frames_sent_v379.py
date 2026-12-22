"""v0.181.379, after its review: a WebP frame is unpacked when it is sent, not at every look; what cannot
become a PNG is not sent, and a picture with 16 bits a colour stays the PNG it is."""
import hashlib
import struct
import threading
import time
import zlib
from types import SimpleNamespace

import pytest

pytest.importorskip("PIL.Image")

from foundry_coordinator import evidence_images as E, model_calls, visual_approval as VA
from foundry_coordinator.projects.roblox import studio_gate as RG
from tests.coordinator import test_visual_full_list as V
from tests.coordinator.test_evidence_webp_v379 import picture


def png16(size=(8, 8)) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    w, h = size
    row = b"\0" + b"".join(struct.pack(">HHH", 1000 + x, 2000 + x, 3000 + x) for x in range(w))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 16, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b""))


def test_a_colour_picture_with_16_bits_stays_a_png():
    with pytest.raises(ValueError, match="without a loss"):
        E.to_webp(png16())


def test_only_the_batch_that_is_sent_is_unpacked_and_once(tmp_path, monkeypatch):
    made, real = [], E.for_model
    monkeypatch.setattr(E, "for_model", lambda blob: made.append(1) or real(blob))
    rels = {f"docs/evidence/UI-1/f{i}.webp": E.to_webp(picture(size=(40 + i, 30))) for i in range(30)}
    for rel, blob in rels.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(blob)
    P = SimpleNamespace(profile=SimpleNamespace(workspace=str(tmp_path), in_workspace=lambda p: True, raw={}))
    spec, rule = SimpleNamespace(task_id="UI-1", scope=sorted(rels)), SimpleNamespace(artifacts=["docs/evidence/{task}/*.webp"])
    frames, problem = VA._required(P, spec, rule, {r: hashlib.sha256(b).hexdigest() for r, b in rels.items()})
    assert len(frames) == 30 and not problem and made == []
    first, partial = VA._batch(P, frames)
    assert partial and VA._batch(P, frames)[0] == first and made == []
    sent = E.as_sent(first)
    assert len(made) == len(first) < 30 and {k for _, k, _ in sent} == {"image/png"}


def review(tmp_path, monkeypatch, damage=""):
    """A set of WebP frames whose review the model answers after three looks."""
    e = V.env(tmp_path, 0, set())
    arts = {}
    for i, rel in enumerate(e.rels):
        blob = E.to_webp(picture(size=(40 + i, 30)))
        if damage == str(i):
            blob = blob[:40] + bytes(len(blob) - 40)
        (tmp_path / rel).unlink()
        rel = rel[:-4] + ".webp"
        (tmp_path / rel).write_bytes(blob)
        arts[rel] = hashlib.sha256(blob).hexdigest()
    e.P.adapter.approval_artifacts = lambda *_: dict(arts)
    e.spec.scope, e.rule.artifacts = list(arts), ["docs/evidence/{task}/*.webp"]
    out, gate = [], threading.Event()

    def chat(persona, messages, **kw):
        out.append([x["image_url"]["url"][:22] for x in messages[-1]["content"] if x["type"] == "image_url"])
        assert gate.wait(30)
        return "{}", {"served_model": "vm"}
    e.P.foundry.chat = chat
    monkeypatch.setattr(model_calls, "WAIT_S", 0.05)
    made, real = [], E.for_model
    monkeypatch.setattr(E, "for_model", lambda blob: made.append(1) or real(blob))
    return e, out, gate, made


def look(e):
    try:
        VA.step(e.c, e.P, e.task, e.spec, e.rule, "rev")
    except model_calls.Pending:
        pass


def test_a_waiting_review_unpacks_nothing_again(tmp_path, monkeypatch):
    e, out, gate, made = review(tmp_path, monkeypatch)
    for _ in range(4):
        look(e)
    assert len(made) == 2                                          # the two frames of the batch, once
    gate.set()
    for _ in range(100):
        look(e)
        if any(o["status"] == "done" for o in e.store.ops.values()):
            break
        time.sleep(0.05)
    assert out[0] == ["data:image/png;base64,"] * 2


def test_a_review_that_broke_off_before_its_call_goes_on(tmp_path, monkeypatch):
    e, out, gate, made = review(tmp_path, monkeypatch)
    real = VA.evidence_images.as_sent
    monkeypatch.setattr(VA.evidence_images, "as_sent", lambda f: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):                         # the coordinator ends while it unpacks
        look(e)
    assert [o["status"] for o in e.store.ops.values()] == ["started"] and not out
    monkeypatch.setattr(VA.evidence_images, "as_sent", real)
    gate.set()
    for _ in range(100):
        look(e)
        if any(o["status"] == "done" for o in e.store.ops.values()):
            break
        time.sleep(0.05)
    assert out[0] == ["data:image/png;base64,"] * 2


def test_a_review_with_a_frame_that_cannot_be_unpacked_waits_and_says_so(tmp_path, monkeypatch):
    e, out, gate, made = review(tmp_path, monkeypatch, damage="1")
    look(e)
    assert out == [] and "f1.webp is not a readable" in e.store.note
    assert [o["status"] for o in e.store.ops.values()] == ["deferred"]


def test_a_helper_is_not_sent_a_webp_file_that_cannot_be_read():
    from foundry_coordinator import visual
    webp = E.to_webp(picture())
    a = {"artifact_id": "a1", "sha256": "0" * 64, "mime": "image/webp", "rel_path": "x.webp", "generation": 1, "width": 64,
         "height": 40, "revision": "r" * 40, "source": "s"}
    for blob, sent in ((webp, True), (webp[:40] + bytes(len(webp) - 40), False)):
        lane = SimpleNamespace(artifacts=SimpleNamespace(get=lambda i: a, read_bytes=lambda a: blob),
                               _skill_texts=lambda *x: ([], [], []))
        cls = next(c for c in vars(visual).values() if isinstance(c, type) and hasattr(c, "build_visual_messages"))
        msgs, said, *_ = cls.build_visual_messages(lane, None, SimpleNamespace(task_id="T", title="t", spec="s"),
                                                   {"unit_id": "u"}, {"artifact": "a1", "references": ["a1"]}, {"lanes": {"visual": {}}})
        urls = [x["image_url"]["url"][:15] for x in msgs[1]["content"] if x["type"] == "image_url"]
        assert urls == (["data:image/png;"] * 2 if sent else [])
        assert ("NOT attached" in str(msgs)) is not sent and ("not_sent" in said[0]) is not sent


def test_a_frame_that_cannot_be_sent_is_named():
    webp = E.to_webp(picture())
    broken = webp[:40] + bytes(len(webp) - 40)                    # its size is right, its picture is not
    assert E.readable(webp) == "image/webp" and E.readable(webp[:60]) == ""
    with pytest.raises(E.Unreadable, match="a.webp"):
        E.as_sent([("a.webp", "image/webp", broken)])
    assert E.as_sent([("a.png", "image/png", picture())])[0][1] == "image/png"


def test_a_plan_that_names_png_frames_also_takes_webp():
    plan = "## Files this sprint may change\n- `docs/evidence/VIS-1a/*.png`\n- `docs/evidence/VIS-1b/one.png`\n"
    assert RG.plan_files(plan)
    g = "docs/evidence/VIS-1a/*.png"
    assert RG.plan_capture_glob(plan, "docs/evidence/VIS-1a/hud.webp") == g
    assert RG.plan_capture_glob(plan, "docs/evidence/VIS-1a/hud.png") == g
    for no in ("docs/evidence/VIS-1b/one.webp", "docs/evidence/VIS-1a/hud.jpg", "docs/evidence/VIS-1a/x/hud.webp",
               "docs/evidence/VIS-2/hud.webp", "docs/evidence/VIS-1a/../VIS-1a/hud.webp"):
        assert RG.plan_capture_glob(plan, no) is None, no
