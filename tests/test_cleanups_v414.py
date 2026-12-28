"""v0.181.414: what the machines may remove, on the Storage page (disks.py cleanups), and its settings."""
import json

import pytest

from foundry_router import disks, host_box, storage
from foundry_router.config import StorageConfig
from tests.test_disks_v411 import NOW, _clean, client as machine, svc  # noqa: F401

ROW = {"name": "20270301-1", "bytes": 5, "at": NOW - 100, "go": True, "why": "old"}
LIST = {"what": "update_backups", "on": True, "keep": 2, "at": NOW, "rows": [ROW], "more": 0,
        "cleaned": {"at": NOW - 50, "n": 3, "bytes": 9}}


def host(svc, extra="", at=NOW, version=2):  # noqa: F811
    assert host_box.put(storage.data_dir(svc), f"version\t{version}\nat\t{int(at)}\n{extra}done\n".encode())


def by(rows, what):
    return [c for c in rows if c["what"] == what]


def test_off_as_delivered():
    c = StorageConfig()
    assert c.clean_meridian_images is False and c.meridian_images_days == 2


@pytest.mark.parametrize("raw", [None, 5, "x", [None, 3, {}, {"what": "everything"}], [{"what": "update_backups", "rows": 7, "cleaned": 4}]])
def test_a_machine_that_says_nonsense(raw):
    got = disks.clean_cleanup(raw, NOW)
    assert got == [] or (len(got) == 1 and got[0]["rows"] == [] and got[0]["cleaned"] is None and got[0]["on"] is False)


def test_what_a_machine_says_is_cut_to_its_size():
    big = {**LIST, "rows": [{"name": "n" * 500, "bytes": float("nan"), "at": 1e300, "go": "yes", "why": "w" * 900, "x": 1}] * 90}
    got = disks.clean_cleanup([big] * 9, NOW)
    assert len(got) == 4 and len(got[0]["rows"]) == 40
    r = got[0]["rows"][0]
    assert set(r) == {"name", "bytes", "at", "go", "why"} and len(r["name"]) == 80 and r["bytes"] is None and r["go"] is False
    json.dumps(got, allow_nan=False)


def test_each_machine_and_each_project(svc):  # noqa: F811
    tracks = {"what": "sprint_folders", "on": False, "at": NOW, "rows": [ROW], "more": 4, "error": ""}
    svc.seen = [machine(cleanup=disks.clean_cleanup([LIST], NOW)),
                {"kind": "coordinator", "source_id": "c", "host": "desk", "last_seen": NOW,
                 "detail": {"tracks": {"game": {"cleanup": [tracks]}, "other": {"cleanup": [{**tracks, "on": True}]}, "odd": 5}}},
                {**machine("friend", cleanup=[LIST]), "detail": {"user_key": True, "cleanup": [LIST]}}]
    got = disks.report(svc, NOW)["cleanups"]
    assert [(c["machine"], c["on"], c["keep"]) for c in by(got, "update_backups")] == [("desk", True, 2)]
    assert [(c["project"], c["on"], c["more"]) for c in by(got, "sprint_folders")] == [("game", False, 4), ("other", True, 4)]
    p = by(got, "pictures")[0]
    assert p["state"] == "none" and p["on"] is False and p["rows"] == [] and p["at"] is None


def test_the_heartbeat_keeps_the_list(app):
    cc = app.state.services.control
    cc.heartbeat({"source": {"id": "client:desk", "kind": "client", "host": "desk"}, "cleanup": [LIST, {"what": "bad"}]}, {})
    det = next(s for s in cc.sources() if s["source_id"] == "client:desk")["detail"]
    assert [c["what"] for c in det["cleanup"]] == ["update_backups"] and det["cleanup"][0]["rows"][0]["go"] is True


PICS = "pictures\ton\t2\npicture\tmeridian\ts1\t3\t9000\t1700000000\npicturesum\tmeridian\t41\t99\t12000\npicturelink\tmeridian\ts7\n"


def test_the_pictures_and_what_was_removed(svc):  # noqa: F811
    svc.config_store.config.storage = StorageConfig(clean_meridian_images=True, meridian_images_days=5)
    host(svc, PICS + "cleaned\tmeridian\t12\t3000000000\n")
    disks.tick(svc, NOW)
    p = by(disks.report(svc, NOW)["cleanups"], "pictures")[0]
    assert (p["on"], p["days"], p["listed_days"], p["more"], p["links"], p["state"]) == (True, 5, 2, 40, 1, "ok")
    assert p["rows"][0]["files"] == 3 and p["sum"]["files"] == 99 and p["cleaned"] == {"at": float(int(NOW)), "n": 12, "bytes": 3000000000}
    disks.tick(svc, NOW + 3600)                                     # said once
    said = [r["message"] for r in svc.db.query("SELECT message FROM event_log WHERE source='storage'")]
    assert len([m for m in said if "removed 12 old pictures" in m]) == 1
    host(svc, PICS + "cleaned\tmeridian\t2\t50\n", at=NOW + 4000)   # two reports before the next hourly look
    host(svc, PICS, at=NOW + 4100)
    disks.tick(svc, NOW + 7200)
    said = [r["message"] for r in svc.db.query("SELECT message FROM event_log WHERE source='storage'")]
    assert len([m for m in said if "old pictures" in m]) == 2 and any("removed 2 old" in m for m in said)
    host(svc, PICS + "cleaned\tmeridian\t12\t3000000000\n", at=NOW + 8000)
    disks.tick(svc, NOW + 10800)
    host(svc, PICS, at=NOW + 86400)                                 # a later run without any: the last one stays known
    disks.tick(svc, NOW + 86400)
    assert by(disks.report(svc, NOW + 86400)["cleanups"], "pictures")[0]["cleaned"]["n"] == 12


def test_a_script_from_before_and_one_that_stopped(svc):  # noqa: F811
    host(svc, version=1)
    p = by(disks.report(svc, NOW)["cleanups"], "pictures")[0]
    assert p["state"] == "old" and p["at"] is None
    host(svc, PICS, at=NOW - 3 * 86400)
    assert by(disks.report(svc, NOW)["cleanups"], "pictures")[0]["state"] == "old"


def test_what_the_container_said_is_shown(svc):  # noqa: F811
    host(svc, "error\tContainer meridian: old pictures\tsh: find: not found\npictures\toff\t2\n")
    p = by(disks.report(svc, NOW)["cleanups"], "pictures")[0]
    assert p["error"] == "sh: find: not found" and p["rows"] == []


def test_no_figures_is_not_nothing(svc):  # noqa: F811
    host(svc, "pictures\toff\t2\n")
    p = by(disks.report(svc, NOW)["cleanups"], "pictures")[0]
    assert p["error"] == "the script gave no figures"


def test_the_settings_through_the_page(app, client):
    r = client.post("/admin/api/config/storage", json={"clean_meridian_images": True, "meridian_images_days": 7})
    assert r.status_code == 200, r.text
    c = app.state.services.config_store
    assert (c.config.storage.clean_meridian_images, c.config.storage.meridian_images_days) == (True, 7)
    assert host_box.wanted(c.path) == "pictures on 7"               # what the script is told
    for bad in ({"meridian_images_days": 0}, {"meridian_images_days": 400}, {"clean_meridian_images": "perhaps"}, {"clean_everything": True}):
        assert client.post("/admin/api/config/storage", json=bad).status_code == 400
    assert client.post("/admin/api/config/storage", json={"alerts": True}).status_code == 200
    assert host_box.wanted(c.path) == "pictures on 7"               # saving the limits leaves it as it is
    assert client.get("/admin/api/storage/machines").json()["settings"]["meridian_images_days"] == 7
