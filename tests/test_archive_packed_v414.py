"""v0.181.414: new dataset versions go to the archive packed (archive_datasets_gzip), checked as strictly as before."""
import gzip
import json
import os
from types import SimpleNamespace

import pytest

from foundry_router import training_archive as ta
from foundry_router import training_prep, training_vault
from foundry_router.config import TrainingCaptureConfig
from tests.test_training_data_safety_v297 import _arc, _svc

LINE = b'{"messages": [{"role": "user", "content": "the same thing again"}]}\n'
BIG = LINE * 20_000


@pytest.fixture
def lab(tmp_path):
    arc = _arc(tmp_path)
    svc, cfg = _svc(tmp_path, str(arc), archive_datasets_gzip=True, archive_capture=False, archive_prepared=False,
                    prep_keep_versions=1)
    base = training_prep._dirs(svc)["out"] / training_prep.NAME
    src = base.parent.parent

    def version(name, body=BIG):
        d = base / name
        d.mkdir(parents=True)
        (d / "train.jsonl").write_bytes(body)
        (d / "validation.jsonl").write_bytes(LINE)
        (d / "manifest.json").write_text("{}")
        (base / training_prep.LATEST).write_text(name)
        return d
    there = arc / "datasets" / "router" / "all-sessions"
    return SimpleNamespace(svc=svc, cfg=cfg, arc=arc, base=base, src=src, version=version, there=there, tmp=tmp_path)


def names(d):
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def manifest(arc):
    return [json.loads(x) for x in (arc / training_vault.MANIFEST).read_text(encoding="utf-8").splitlines() if x.strip()]


def test_off_as_delivered():
    assert TrainingCaptureConfig().archive_datasets_gzip is False


def test_off_the_files_go_as_they_are(lab):
    lab.cfg.archive_datasets_gzip = False
    lab.version("2027-03-01")
    assert ta.run(lab.svc)["ok"]
    assert names(lab.there / "2027-03-01") == ["manifest.json", "train.jsonl", "validation.jsonl"]


def test_a_large_file_goes_packed_with_both_checksums(lab):
    d = lab.version("2027-03-01")
    out = ta.run(lab.svc)
    assert out["ok"], out
    assert names(lab.there / "2027-03-01") == ["manifest.json", "train.jsonl.gz", "validation.jsonl"]
    packed = lab.there / "2027-03-01" / "train.jsonl.gz"
    assert gzip.decompress(packed.read_bytes()) == BIG and packed.stat().st_size < len(BIG) / 10
    e = next(x for x in manifest(lab.arc) if x["path"].endswith(".gz"))
    assert e["sha256"] == training_vault.sha_file(packed)[0]
    assert (e["unpacked_sha256"], e["unpacked_bytes"]) == training_vault.sha_file(d / "train.jsonl")
    assert e["source"].endswith("2027-03-01/train.jsonl") and e["packed"] == "gzip"
    assert not list((lab.tmp / "data" / "training" / "archive-tmp").rglob("*.gz"))
    again = ta.run(lab.svc)                                          # it counts as archived: not again
    assert again["datasets"]["files"] == 0 and names(lab.there / "2027-03-01")[1] == "train.jsonl.gz"


def test_an_older_version_leaves_the_router_only_after_its_packed_copy_was_checked(lab, monkeypatch):
    lab.version("2027-03-01")
    lab.version("2027-03-02")
    real = training_vault.read_back
    with monkeypatch.context() as m:
        def wrong(dest, rel, gz=False, inner=None):
            got = real(dest, rel, gz=gz, inner=inner)
            if inner is not None:
                inner["sha256"] = "0" * 64
            return got
        m.setattr(training_vault, "read_back", wrong)
        out = ta.run(lab.svc)
        assert not out["ok"] and "unpacks to is not the file" in out["errors"][0]
    assert names(lab.base) == ["2027-03-01", "2027-03-02", "LATEST"]
    assert not [n for n in names(lab.there / "2027-03-01") if ".gz" in n]       # and no part of it stayed there
    assert ta.run(lab.svc)["ok"]
    assert names(lab.base) == ["2027-03-02", "LATEST"]


@pytest.mark.parametrize("harm", ["cut", "byte", "tail"])
def test_a_copy_that_was_damaged_on_the_way_does_not_count(lab, monkeypatch, harm):
    lab.version("2027-03-01")
    real = ta.Folder.write_file

    def bad(self, local, rel):
        n = real(self, local, rel)
        if ".gz" in rel:
            f = lab.arc / rel
            raw = bytearray(f.read_bytes())
            if harm == "cut":
                raw = raw[:-20]
            elif harm == "byte":
                raw[len(raw) // 2] ^= 0xFF
            else:
                raw += b"more"
            f.write_bytes(raw)
        return n
    monkeypatch.setattr(ta.Folder, "write_file", bad)
    out = ta.run(lab.svc)
    assert not out["ok"] and "differs" in out["errors"][0]
    assert names(lab.there / "2027-03-01") in ([], ["manifest.json"])


def test_what_is_there_already_stays_as_it_is(lab):
    lab.cfg.archive_datasets_gzip = False
    lab.version("2027-03-01")
    assert ta.run(lab.svc)["ok"]
    was = (lab.there / "2027-03-01" / "train.jsonl").stat().st_mtime_ns
    lab.cfg.archive_datasets_gzip = True
    lab.version("2027-03-02", BIG + LINE)
    assert ta.run(lab.svc)["ok"]
    assert names(lab.there / "2027-03-01") == ["manifest.json", "train.jsonl", "validation.jsonl"]
    assert (lab.there / "2027-03-01" / "train.jsonl").stat().st_mtime_ns == was
    assert "train.jsonl.gz" in names(lab.there / "2027-03-02")


def test_a_packed_file_of_that_name_is_never_overwritten(lab):
    d = lab.there / "2027-03-01"
    d.mkdir(parents=True)
    (d / "train.jsonl.gz").write_bytes(b"another one")
    lab.version("2027-03-01")
    assert ta.run(lab.svc)["ok"]
    assert (d / "train.jsonl.gz").read_bytes() == b"another one"
    mine = [n for n in names(d) if n.startswith("train.2")]
    assert len(mine) == 1 and gzip.decompress((d / mine[0]).read_bytes()) == BIG


def test_without_room_for_the_packed_file_it_goes_as_it_is_and_the_run_says_so(lab, monkeypatch):
    lab.version("2027-03-01")
    monkeypatch.setattr(ta.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=len(BIG) + ta.PACK_LEAVES - 1))
    out = ta.run(lab.svc)
    assert out["ok"] and "too little" in out["datasets"]["not_packed"]
    assert "train.jsonl" in names(lab.there / "2027-03-01")


def test_a_file_that_changes_while_it_is_packed(lab, monkeypatch):
    d = lab.version("2027-03-01")
    real = training_vault.pack

    def busy(local, to):
        got = real(local, to)
        os.utime(d / "train.jsonl", (1e9, 1e9))
        return got
    monkeypatch.setattr(training_vault, "pack", busy)
    out = ta.run(lab.svc)
    assert not out["ok"] and "changed while it was read" in out["errors"][0]
    assert not [n for n in names(lab.there / "2027-03-01") if "train" in n]


def test_what_a_stopped_router_left_of_its_packing_goes(lab):
    tmp = lab.tmp / "data" / "training" / "archive-tmp"
    (tmp / "pack").mkdir(parents=True)
    (tmp / "pack" / "train.jsonl-0a0a0a0a.gz").write_bytes(b"half")
    (tmp / "segment.jsonl.gz").write_bytes(b"another thread's")
    lab.version("2027-03-01")
    assert ta.run(lab.svc)["ok"]
    assert names(tmp / "pack") == [] and (tmp / "segment.jsonl.gz").exists()


def test_only_the_routers_own_versions_are_packed(lab):
    other = lab.src / "game" / "all-sessions"
    other.mkdir(parents=True)
    (other / "train.jsonl").write_bytes(BIG)
    (lab.base / "2027-03-01").mkdir(parents=True)
    (lab.base / "2027-03-01" / "notes.md").write_bytes(b"n" * 2_000_000)
    assert ta.run(lab.svc)["ok"]
    assert names(lab.arc / "datasets" / "game" / "all-sessions") == ["train.jsonl"]
    assert names(lab.there / "2027-03-01") == ["notes.md"]


def test_the_setting_reaches_the_configuration_and_the_page(app, client):
    r = client.post("/admin/api/training/capture", json={"archive_datasets_gzip": True})
    assert r.status_code == 200, r.text
    assert app.state.services.config_store.config.training_capture.archive_datasets_gzip is True
    assert ta.status(app.state.services)["datasets_gzip"] is True
    page = client.get("/ui").text
    assert 'id="arc-gz"' in page and 'archive_datasets_gzip: $("#arc-gz").checked' in page
