"""v0.181.411: every machine's disk on the Storage page (disks.py), the date it is full, and the alerts."""
import json
import random
import time
from types import SimpleNamespace

import pytest

from foundry_router import disks, host_box, storage

GB = 10 ** 9
NOW = time.mktime((2027, 3, 20, 12, 0, 0, 0, 0, -1))
TODAY = disks._ordinal(disks._day(NOW))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(disks, "_archive", {"at": 0.0, "free": None, "total": None, "error": "", "running": False})
    monkeypatch.setattr(disks, "_started", NOW - 10 * 86400)


@pytest.fixture
def svc(app, monkeypatch):
    s = app.state.services
    s.room = {"free": 500 * GB, "total": 1000 * GB, "used_pct": 50.0, "where": "/data"}
    s.scan = {}
    s.seen = []
    monkeypatch.setattr(storage, "disk", lambda _svc: dict(s.room))
    monkeypatch.setattr(storage, "folders", lambda _svc, *a, **k: dict(s.scan))
    monkeypatch.setattr(s.control, "sources", lambda *a, **k: list(s.seen))
    return s


def client(host="desk", free=400, total=1000, at=NOW, items=(), **detail):
    return {"kind": "client", "source_id": f"client:{host}", "host": host, "last_seen": NOW, "fresh": True,
            "detail": {"disk": disks.clean_report([{"disk": "C:", "total": total * GB, "free": free * GB, "at": at,
                                                    "items": list(items)}], NOW), **detail}}


def coordinator(host="desk", junction=None, slots=None, seen=NOW, pid="game"):
    return {"kind": "coordinator", "source_id": f"coord:{host}", "host": host, "last_seen": seen, "fresh": True,
            "detail": {"tracks": {pid: {"junction": junction or {}, "slots": slots or {}}}}}


def by_id(rows):
    return {r["id"]: r for r in rows}


def open_alerts(svc):
    return {r["dedupe_key"]: r["severity"] for r in svc.control.db.query(
        "SELECT dedupe_key, severity FROM cc_alerts WHERE kind='storage' AND status IN ('new','acknowledged')")}


def days(svc, machine, used, end=TODAY):
    """One reading a day, the last one `end`."""
    import datetime
    disks.ensure(svc.db)
    for i, u in enumerate(used):
        d = datetime.date.fromordinal(end - len(used) + 1 + i).isoformat()
        svc.db.execute("INSERT OR REPLACE INTO disk_readings VALUES (?,?,?,?,?,?,?)",
                       (machine, d, NOW, 1000 * GB, int(u * GB), int(u * GB), "{}"))


# -- the date ---------------------------------------------------------------------------

def says(used, free=60):
    """What each day of this story would have said: the days left, or None."""
    pts = [(1000 + i, int(u * GB)) for i, u in enumerate(used)]
    out = []
    for n in range(1, len(pts) + 1):
        f = disks.forecast(pts[:n], free * GB, True)
        out.append(f["days"] if f["state"] == "grows" else None)
    return out


def saw(up, keep, noise=0.1, n=60, seed=1):
    """A dataset of 6 GB a build: `up` days of building, then the old ones go down to `keep`."""
    r = random.Random(seed)
    have, out = keep, []
    for _ in range(n):
        have = have + 1 if have < keep + up else keep
        out.append(300 + 6 * have + r.uniform(0, noise))
    return out


@pytest.mark.parametrize("up", [1, 2, 3, 4, 5, 6, 7])
def test_a_dataset_that_comes_and_goes_gives_no_date(up):
    assert not [d for d in says(saw(up, 1)) if d is not None and d < 60]


def test_a_folder_that_appears_and_a_clean_up_give_no_date():
    flat = [300 + (i % 3) * 0.05 for i in range(60)]
    folder = [u + (19 if i >= 25 else 0) for i, u in enumerate(flat)]
    cleaned = [u - (80 if i >= 25 else 0) for i, u in enumerate(flat)]
    for story in (folder, cleaned):
        assert not [d for d in says(story) if d is not None and d < 365]


def test_all_three_at_once_give_no_alarm():
    story = [u + (19 if i >= 20 else 0) - (80 if i >= 33 else 0) for i, u in enumerate(saw(4, 1))]
    assert not [d for d in says(story) if d is not None and d < 14]


@pytest.mark.parametrize("a_day", [1, 3, 10])
def test_steady_growth_gives_the_right_date_even_over_a_clean_up(a_day):
    r = random.Random(3)
    story = [100 + a_day * i + r.uniform(-.1, .1) - (80 if i >= 25 else 0) for i in range(50)]
    got = says(story)
    assert got[:disks.NEED_DAYS - 1] == [None] * (disks.NEED_DAYS - 1)
    assert got[-1] == pytest.approx(60 / a_day, rel=0.15, abs=1)


def test_a_date_needs_enough_days_and_a_fresh_reading():
    pts = [(1000 + i, i * GB) for i in range(disks.NEED_DAYS - 1)]
    f = disks.forecast(pts, 5 * GB, True)
    assert (f["state"], f["have"], f["need"], f["days"]) == ("wait", 13, 14, None)
    pts = [(1000 + i, i * GB) for i in range(30)]
    assert disks.forecast(pts, 5 * GB, False)["state"] == "old"
    assert disks.forecast(pts, 5 * GB, True)["days"] == 5
    # old readings do not stand in for days that are missing
    assert disks.forecast(pts, 5 * GB, True, today=1050)["state"] == "wait"
    assert disks.forecast([], 5 * GB, True)["state"] == "wait"


def test_one_new_day_alone_makes_no_date():
    flat = [(1000 + i, 100 * GB) for i in range(20)]
    assert disks.forecast(flat + [(1020, 150 * GB)], 10 * GB, True)["state"] == "steady"


# -- the readings -------------------------------------------------------------------------

def test_the_lowest_use_of_a_day_is_kept(svc):
    for free in (500, 430, 480):
        svc.room["free"] = free * GB
        disks.record(svc, disks.machines(svc, NOW), NOW)
    assert disks.readings(svc, "router") == [(TODAY, 500 * GB)]
    days(svc, "router", [1] * 3, end=TODAY - 200)
    disks.record(svc, disks.machines(svc, NOW), NOW)
    assert len(disks.readings(svc, "router")) == 1            # (older than three months: gone)


def test_a_machine_that_stopped_reporting_gives_no_reading_no_date_and_no_alert(svc):
    svc.seen = [client(free=5, at=NOW - 3 * 86400)]
    days(svc, "pc:desk", range(960, 990))
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}
    r = by_id(disks.report(svc, NOW)["machines"])["pc:desk"]
    assert r["forecast"]["state"] == "old" and not r["fresh"]
    assert len(disks.readings(svc, "pc:desk")) == 30


def test_what_each_machine_says(svc):
    svc.scan = {"at": NOW, "top": {"foundry.sqlite": 18 * GB, "training": 30 * GB}, "training": {"prepared": 20 * GB}}
    svc.seen = [
        client(items=[{"key": "game/x", "label": "x: files", "bytes": 9 * GB, "at": NOW},
                      {"key": "docker/disk", "label": "Docker", "bytes": None, "error": "could not be read"}]),
        coordinator(junction={"disk_pct": 60, "free_gb": 100, "total_gb": 900},
                    slots={"s1": {"disk_pct": 70, "free_gb": 30.0, "total_gb": 100.0, "disk_at": NOW - 60},
                           "s2": {"disk_pct": 55, "free_gb": 40.0}, "s3": {"lanes": True}}),
        coordinator(host="old", junction={"disk_pct": 60, "free_gb": 100}, pid="other")]
    got = by_id(disks.report(svc, NOW)["machines"])
    assert set(got) == {"router", "pc:desk", "pc:old", "slot:game:s1", "slot:game:s2"}
    assert [i["label"] for i in got["router"]["items"]] == ["data/training/prepared", "data/foundry.sqlite"]
    assert got["router"]["host"]["state"] == "none"
    assert got["pc:desk"]["free"] == 400 * GB                   # the client's own figure, not the coordinator's
    assert [(i["bytes"], i.get("error")) for i in got["pc:desk"]["items"]] == [(9 * GB, None), (None, "could not be read")]
    assert got["slot:game:s1"]["used_pct"] == 70 and got["slot:game:s1"]["fresh"]
    # a coordinator or a slot of an older version: a figure to look at, no reading of it
    for k in ("slot:game:s2", "pc:old"):
        assert not got[k]["fresh"] and got[k]["used_pct"] and got[k]["total"] is None
    disks.record(svc, disks.machines(svc, NOW), NOW)
    assert {r["machine"] for r in svc.db.query("SELECT machine FROM disk_readings")} == {"router", "pc:desk", "slot:game:s1"}


def test_another_users_machine_is_not_shown(svc):
    svc.seen = [client(user_key=True)]
    assert list(by_id(disks.machines(svc, NOW))) == ["router"]


def test_a_slot_of_two_projects_is_one_disk(svc):
    s = {"disk_pct": 70, "free_gb": 30.0, "total_gb": 100.0}
    svc.seen = [{**coordinator(), "detail": {"tracks": {
        "a": {"slots": {"s1": {**s, "disk_at": NOW - 900}}}, "b": {"slots": {"s1": {**s, "disk_at": NOW - 9}}}}}}]
    r, = [r for r in disks.machines(svc, NOW) if r["kind"] == "slot"]
    assert (r["id"], r["at"], r["project"]) == ("slot:a:s1", NOW - 9, "a")      # one name, whoever read it last


def test_what_a_heartbeat_may_hold():
    bad = [{"disk": "C:", "total": 5, "free": float("nan")}, "x", {"total": True, "free": 1},
           {"disk": "D:\x00\n", "total": 10, "free": 4, "at": NOW + 999, "items": [
               {"key": "a b<c>", "label": "L" * 500, "bytes": -4}, {"key": ""}, 7, *[{"key": f"k{i}"} for i in range(200)]]}]
    got, = disks.clean_report(bad, NOW)
    assert (got["disk"], got["at"]) == ("D:", NOW)
    assert got["items"][0] == {"key": "a-b-c-", "label": "L" * 120, "bytes": None, "at": None}
    assert len(got["items"]) <= 80
    assert disks.clean_report({"a": 1}, NOW) == [] and disks.clean_report(None, NOW) == []


def test_the_heartbeat_keeps_the_block_and_old_clients_have_none(app):
    from tests.test_alerts import CONTRACT
    cc = app.state.services.control
    base = {"source": {"id": "client:desk", "kind": "client", "host": "desk"}, "contract": CONTRACT}

    def kept():
        return next(s for s in cc.sources() if s["source_id"] == "client:desk")["detail"]
    cc.heartbeat({**base, "disk": [{"disk": "C:", "total": 10, "free": 4, "at": 5, "secret": "x"}]}, {})
    assert kept()["disk"] == [{"disk": "C:", "total": 10, "free": 4, "at": 5.0, "items": []}]
    cc.heartbeat(base, {})
    assert "disk" not in kept()


# -- the script on the router's machine ----------------------------------------------------

def host(svc, at=NOW, more=(), disk=(1000, 500)):
    kb = [int(x * GB / 1024) for x in disk]
    text = "\n".join(["version\t1", f"at\t{int(at)}", f"disk\tdocker\t/var/lib/docker\t{kb[0]}\t{kb[1]}",
                      "docker\tImages\t13.5GB", "docker\tBuild Cache\t2.1GB", *more, "done"])
    assert host_box.put(storage.data_dir(svc), text.encode())


def test_dockers_part_is_shown_with_what_could_not_be_measured(svc):
    host(svc, more=["container\tmeridian\t9.8GB (virtual 11GB)", "inside\tmeridian\t/tmp\t8000000",
                    "error\tContainer meridian: /data\tPermission denied"])
    r, = disks.report(svc, NOW)["machines"]
    assert r["host"]["state"] == "ok"
    got = {i["label"]: (i["bytes"], i.get("error"), i.get("part")) for i in r["items"]}
    assert got["Docker images"] == (13_500_000_000, None, None)
    assert got["Container meridian: files written inside it"] == (9_800_000_000, None, True)
    assert got["Container meridian: /tmp"] == (8_192_000_000, None, True)
    assert got["Container meridian: /data"] == (None, "Permission denied", None)


def test_dockers_own_disk_is_a_disk_of_its_own(svc):
    host(svc, disk=(200, 30))
    got = by_id(disks.report(svc, NOW)["machines"])
    assert got["router:docker"]["free"] == pytest.approx(30 * GB, rel=1e-6)
    assert "Docker images" in [i["label"] for i in got["router:docker"]["items"]]
    assert "Docker images" not in [i["label"] for i in got["router"]["items"]]


@pytest.mark.parametrize("text", ["", "at\t1800000000\ndone", "version\t1\nat\t1800000000\ndocker\tImages\t1GB",
                                  "version\t1\nat\tx\ndone", "\x00\x01"])
def test_half_a_report_is_none(tmp_path, text):
    whole = text.startswith("at\t1800")
    assert host_box.put(tmp_path, text.encode()) is whole
    assert (host_box.status(tmp_path, NOW)["state"] == "none") is not whole


def test_a_report_is_bounded_and_strange_lines_are_left_out(tmp_path):
    lines = ["version\t1", f"at\t{int(NOW + 9999)}", "docker\tImages\tlots", "docker\tOther\t5GB", "disk\tx\t/\t0\t5",
             "folder\ta\t/b\t-4", "rm\t-rf", *[f"container\tc{i}\t1GB" for i in range(500)], "done"]
    assert host_box.put(tmp_path, "\n".join(lines).encode())
    s = host_box.status(tmp_path, NOW)
    assert s["at"] == NOW and s["disks"] == [] and len(s["items"]) + len(s["errors"]) <= 120
    assert {e["label"] for e in s["errors"]} == {"Docker images", "Container a: its folder /b"}
    assert not host_box.put(tmp_path, b"x" * (host_box.CAP + 1))
    host_box.gone(tmp_path)
    assert host_box.status(tmp_path, NOW)["state"] == "none"


def test_a_link_in_its_place_is_not_followed(tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    (away / "sizes.txt").write_text(f"at\t{int(NOW)}\ndone")
    data = tmp_path / "data"
    data.mkdir()
    try:
        (data / "host-storage").symlink_to(away, target_is_directory=True)
    except OSError:
        pytest.skip("no links here")
    assert host_box.status(data, NOW)["state"] == "none"
    assert host_box.put(data, f"at\t{int(NOW)}\ndocker\tImages\t1GB\ndone".encode())
    assert (away / "sizes.txt").read_text() == f"at\t{int(NOW)}\ndone"
    assert host_box.status(data, NOW)["state"] == "ok"


# -- alerts -----------------------------------------------------------------------------------

def test_nothing_is_said_right_after_the_update(svc):
    """No script, no client that reports, a coordinator of an older version, no readings."""
    svc.seen = [{"kind": "client", "source_id": "client:desk", "host": "desk", "last_seen": NOW, "detail": {}},
                coordinator(junction={"disk_pct": 99, "free_gb": 1}, slots={"s1": {"disk_pct": 99, "free_gb": 0.5}})]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_a_disk_under_its_limit(svc):
    svc.seen = [client(free=15)]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {"storage:low:pc:desk": "warning"}
    svc.seen = [client(free=9)]                                 # under half of it: said again, as critical
    disks.tick(svc, NOW + 3600)
    assert open_alerts(svc) == {"storage:low:pc:desk": "critical"}
    svc.seen = [client(free=9, at=NOW - 2 * 86400)]             # it says nothing new: nothing is known
    disks.tick(svc, NOW + 7200)
    assert open_alerts(svc) == {"storage:low:pc:desk": "critical"}
    svc.seen = [client(free=21)]                                # a little over the limit is not yet over
    disks.tick(svc, NOW + 7200)
    assert "storage:low:pc:desk" in open_alerts(svc)
    svc.seen = [client(free=60)]
    disks.tick(svc, NOW + 7200)
    assert open_alerts(svc) == {}


def test_a_full_disk(svc):
    svc.room.update(free=0, used_pct=100.0)
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {"storage:low:router": "critical"}
    assert by_id(disks.report(svc, NOW)["machines"])["router"]["low"]


def test_the_routers_share_in_use_does_not_flap(svc):
    svc.room.update(free=100 * GB)
    for used, there in ((90.0, True), (89.9, True), (90.0, True), (87.0, False), (89.9, False)):
        svc.room.update(free=int((100 - used) * 10 * GB))
        disks.tick(svc, NOW)
        assert ("storage:low:router" in open_alerts(svc)) is there, used


@pytest.mark.parametrize("odd", [1e300, 1e308, 10 ** 400, float("inf"), float("nan"), "9", True, -1, {}])
def test_odd_numbers_stop_nothing(svc, odd):
    svc.room.update(free=GB)
    svc.seen = [{"kind": "client", "source_id": "c", "host": "odd", "last_seen": odd, "detail": {
                    "disk": disks.clean_report([{"disk": "C:", "total": odd, "free": odd, "at": odd}], NOW)}},
                coordinator(junction={"disk_pct": odd, "free_gb": odd, "total_gb": odd}, seen=odd,
                            slots={"s1": {"disk_pct": odd, "free_gb": odd, "total_gb": odd, "disk_at": odd},
                                   "s2": {"disk_pct": 50, "free_gb": odd, "total_gb": odd, "disk_at": odd}})]
    disks.tick(svc, NOW)
    assert "storage:low:router" in open_alerts(svc)
    json.dumps(disks.report(svc, NOW), allow_nan=False)


def test_markup_from_a_machine_is_no_markup_on_the_page(svc):
    x = "<img src=x onerror=alert(1)>"
    svc.seen = [coordinator(host=x, pid=x, junction={"disk_pct": x, "free_gb": 5}, slots={x: {"disk_pct": x}, "s": {"disk_pct": 5}})]
    assert not [r for r in disks.machines(svc, NOW) if isinstance(r["used_pct"], str)]


def test_full_soon(svc):
    svc.seen = [client(free=30)]
    days(svc, "pc:desk", [900 + 3 * i for i in range(20)], end=TODAY - 1)
    svc.seen = [client(free=1000 - 960)]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {"storage:full:pc:desk": "warning"}
    svc.config_store.config.storage.forecast_alert_days = 0
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_a_jump_in_one_day_is_no_alert(svc):
    days(svc, "pc:desk", [500] * 20, end=TODAY - 1)
    svc.seen = [client(free=1000 - 580)]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_one_thing_over_its_limit(svc):
    item = {"key": "kilo/db", "label": "Kilo's sessions", "bytes": 16 * GB, "at": NOW}
    svc.config_store.config.storage.item_limits_gb = {"pc:desk|kilo/db": 10}
    svc.seen = [client(items=[item])]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {"storage:item:pc:desk:kilo/db": "warning"}
    i, = by_id(disks.report(svc, NOW)["machines"])["pc:desk"]["items"]
    assert i["over"] and i["limit_gb"] == 10
    # nothing new is known about it: not listed, not readable, an old figure
    for items in ([], [{**item, "bytes": None, "error": "x"}], [{**item, "at": NOW - 9 * 86400}]):
        svc.seen = [client(items=items)]
        disks.tick(svc, NOW)
        assert open_alerts(svc) == {"storage:item:pc:desk:kilo/db": "warning"}
    svc.seen = [client(items=[{**item, "bytes": GB}])]
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}
    svc.seen = [client(items=[item])]
    disks.tick(svc, NOW)
    svc.config_store.config.storage.item_limits_gb = {}
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}
    svc.config_store.config.storage.item_limits_gb = {"pc:desk|kilo/db": 10}
    svc.seen = [client(items=[{**item, "at": NOW - 9 * 86400}])]        # an old figure raises nothing
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_the_script_stopped(svc, monkeypatch):
    host(svc, at=NOW - 3 * 86400)
    monkeypatch.setattr(disks, "_started", NOW - 60)
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}                                # the router has only just started
    monkeypatch.setattr(disks, "_started", NOW - 9000)
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {"storage:host": "warning"}
    host_box.gone(storage.data_dir(svc))
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_a_machine_that_is_silent_keeps_its_figures_and_its_alert_for_two_weeks(svc):
    slot = {"s1": {"disk_pct": 95, "free_gb": 5.0, "total_gb": 100.0, "disk_at": NOW}}
    svc.seen = [client(free=9), coordinator(slots=slot)]
    disks.tick(svc, NOW)
    both = {"storage:low:pc:desk": "critical", "storage:low:slot:game:s1": "critical"}
    assert open_alerts(svc) == both
    svc.seen = [coordinator(slots={"s1": {"lanes": True}})]           # the slot did not answer, the client is off
    for later in (3600, 3 * 86400, 13 * 86400):
        disks.tick(svc, NOW + later)
        assert open_alerts(svc) == both
    r = by_id(disks.report(svc, NOW + 3 * 86400)["machines"])
    assert r["slot:game:s1"]["free"] == 5 * 2 ** 30 and r["slot:game:s1"]["at"] == NOW and "last figures" in r["pc:desk"]["notes"][0]
    disks.tick(svc, NOW + 15 * 86400)
    assert open_alerts(svc) == {} and list(by_id(disks.machines(svc, NOW + 15 * 86400))) == ["router"]


def test_the_switch_clears_what_is_open(svc):
    svc.seen = [client(free=9)]
    disks.tick(svc, NOW)
    assert open_alerts(svc)
    svc.config_store.config.storage.alerts = False
    disks.tick(svc, NOW)
    assert open_alerts(svc) == {}


def test_the_alert_goes_out_as_storage(app):
    from foundry_router.alert_ways import MAIL_WORDS
    from foundry_router.alerts import CLASS_LABELS
    from foundry_router.config import ALERT_CLASSES
    assert "storage" in ALERT_CLASSES and "storage" in CLASS_LABELS and "storage" in MAIL_WORDS
    a = app.state.services.alerts
    assert a.classify({"kind": "storage", "severity": "warning"}) == "storage"
    cfg = SimpleNamespace(page_url="https://router.example.com/ui")
    assert a.link(cfg, "storage").endswith("/ui#Storage")


# -- the archive ---------------------------------------------------------------------------------

def test_the_archive(svc, monkeypatch):
    from foundry_router import training_archive, training_vault
    place = SimpleNamespace(describe=lambda: "the archive", room=lambda: (700 * GB, 900 * GB))
    monkeypatch.setattr(training_archive, "destination", lambda _svc: place)
    r = by_id(disks.report(svc, NOW)["machines"])["archive"]
    assert r["free"] is None and "Not looked at" in r["notes"][0]          # the page itself asks nobody
    disks.look_at_archive(svc)
    monkeypatch.setitem(disks._archive, "at", NOW)
    assert by_id(disks.report(svc, NOW)["machines"])["archive"]["free"] == 700 * GB
    place.room = lambda: (None, None)
    disks.look_at_archive(svc)
    r = by_id(disks.report(svc, NOW)["machines"])["archive"]
    assert r["free"] == 700 * GB and "could not be reached" in r["notes"][0]


def test_an_archive_that_hangs_holds_nothing_up(svc, monkeypatch):
    import threading
    from foundry_router import training_archive
    go = threading.Event()
    monkeypatch.setattr(training_archive, "destination", lambda _svc: SimpleNamespace(
        describe=lambda: "x", room=lambda: (go.wait(20), None)))
    t = time.monotonic()
    disks.look_at_archive(svc, wait=0.1)
    disks.look_at_archive(svc, wait=0.1)
    assert time.monotonic() - t < 5
    go.set()


# -- the page and its settings ----------------------------------------------------------------------

def test_the_page_and_its_settings(app, client):
    d = client.get("/admin/api/storage/machines").json()
    assert d["machines"][0]["id"] == "router" and d["need_days"] == disks.NEED_DAYS
    assert d["settings"] == {"alerts": True, "forecast_alert_days": 14, "free_limit_default_gb": 20,
                             "free_limit_gb": {}, "item_limits_gb": {}, "clean_meridian_images": False, "meridian_images_days": 2}
    body = {"alerts": False, "forecast_alert_days": 7, "free_limit_default_gb": 5, "free_limit_gb": {"pc:desk": 50},
            "item_limits_gb": {"pc:desk|kilo/db": 10, "router|x": 0}}
    r = client.post("/admin/api/config/storage", json=body)
    assert r.status_code == 200, r.text
    want = {**body, "item_limits_gb": {"pc:desk|kilo/db": 10}, "clean_meridian_images": False, "meridian_images_days": 2}
    assert client.get("/admin/api/storage/machines").json()["settings"] == want
    assert client.post("/admin/api/config/storage", json={"alerts": True}).json()["storage"] == {**want, "alerts": True}
    for bad in ({}, {"x": 1}, {"forecast_alert_days": -1}, {"free_limit_gb": {"a": -1}}, {"free_limit_gb": {"": 1}},
                {"item_limits_gb": {"a": 1e9}}, {"free_limit_default_gb": "much"}):
        assert client.post("/admin/api/config/storage", json=bad).status_code == 400, bad
    # every setting has its control on the page, and the page sends every one that the server takes
    page = client.get("/ui").text
    sent = "".join(x[:400] for x in page.split('api("config/storage"')[1:])      # (its alerts, and its clean-ups)
    from foundry_router.ui.routes import STORAGE_KEYS
    assert all(k + ":" in sent for k in STORAGE_KEYS)
    assert '"Storage":        tabStorage' in page and "router-storage.sh setup" in page


def test_the_advice_about_the_dataset(svc):
    t = svc.config_store.config.training_capture
    assert disks.report(svc, NOW)["advice"] is None              # nothing is collected
    t.enabled = True
    assert disks.report(svc, NOW)["advice"] == {"hours": 24, "keep": 3}
    t.prep_hours, t.prep_keep_versions = 168, 1
    assert disks.report(svc, NOW)["advice"] is None


def test_what_changed_in_a_week(svc):
    item = {"key": "kilo/db", "label": "Kilo", "bytes": 5 * GB, "at": NOW - 6 * 86400}
    svc.seen = [client(items=[item], at=NOW - 6 * 86400)]
    disks.record(svc, disks.machines(svc, NOW - 6 * 86400), NOW - 6 * 86400)
    svc.seen = [client(items=[{**item, "bytes": 8 * GB, "at": NOW}])]
    i, = by_id(disks.report(svc, NOW)["machines"])["pc:desk"]["items"]
    assert i["change"] == 3 * GB


def test_nothing_here_removes_a_file():
    """The page looks and warns: what it is made of has no way to delete (host_box forgets its own note)."""
    import inspect
    import foundry_client.disk as cd
    for m in (disks, cd):
        src = inspect.getsource(m)
        assert not [w for w in ("unlink", "rmtree", "os.remove", "rmdir", "subprocess") if w in src], m.__name__
