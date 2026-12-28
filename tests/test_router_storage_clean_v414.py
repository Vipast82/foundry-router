"""v0.181.414, install/router-storage.sh: the old pictures of Meridian's sessions, in a made-up container.

The text that the script runs in the container runs here in a folder of the test (the stand-in for `docker` puts
that folder in the place of /tmp). `find`, `stat` and `rm` are small ones that know only what BusyBox has."""
import os
import re
import time

import pytest

from foundry_router import host_box
from tests.client.test_disk_report_v411 import link
from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import _posix, needs_bash
from tests.test_router_storage_sh_v411 import SCRIPT, Box

pytestmark = needs_bash
A = ("--container", "router-a")
SMALL = {
    "find": r'''#!/bin/bash
echo "find $* (in $PWD)" >> "$S/log"
if [ -e "$S/blind-after-rm" ] && grep -q "^rm " "$S/log" && [[ "$*" != *rm* ]]; then touch "$S/no-find"; fi
[ ! -e "$S/no-find" ] || { echo "sh: find: not found" >&2; exit 127; }
for a in "$@"; do case "$a" in -type|-mtime|-exec|f|.|+*|rm|stat|-f|-c|"file %s %Y"|echo|gone|{}|\;) ;;
    *) echo "find: unrecognized: $a" >&2; exit 1 ;; esac; done
PATH="$(cd "$S/small" && pwd -P):/usr/bin:/bin" exec /usr/bin/find "$@"
''',
    "stat": r'''#!/bin/bash
[ ! -e "$S/no-stat" ] || { echo "find: stat: No such applet" >&2; exit 127; }
[ "$1" = -c ] || { echo "stat: unrecognized option: $1" >&2; exit 1; }
exec /usr/bin/stat "$@"
''',
    "rm": r'''#!/bin/bash
echo "rm $*" >> "$S/log"
[ ! -e "$S/rm-fails" ] || { echo "rm: can't remove '$2': Operation not permitted" >&2; exit 1; }
[ "$1" = -f ] && [ $# = 2 ] || { echo "rm: unrecognized" >&2; exit 1; }
exec /usr/bin/rm "$@"
'''}


class Meridian(Box):
    def __init__(self, tmp):
        super().__init__(tmp)
        (self.s / "small").mkdir()
        for n, t in SMALL.items():
            stand_in(self.s / "small" / n, t)
        self.app = self.s / "box" / "tmp" / "claude-1000" / "-app"
        self.app.mkdir(parents=True)

    def pic(self, session, name, days, size=1000, where="images"):
        f = self.app / session / where / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"p" * size)
        t = time.time() - days * 86400 - 60
        os.utime(f, (t, t))
        return f

    def set(self, on, days=2):
        self.config.write_text(f"storage:\n  clean_meridian_images: {'true' if on else 'false'}\n  meridian_images_days: {days}\n")

    def now(self):
        r = self.run("now", *A)
        assert r.returncode == 0, r.all
        return host_box.status(self.data)


@pytest.fixture
def box(tmp_path):
    b = Meridian(tmp_path)
    b.old = [b.pic("s1", "a.png", 5, 3000), b.pic("s1", "b c.png", 2), b.pic("s2", "deep/x.png", 40, 7000)]
    b.young = [b.pic("s1", "new.png", 1), b.pic("s3", "today.png", 0)]
    b.other = [b.pic("s1", "talk.jsonl", 90, where="tool-results"), b.pic("s1", "x.png", 90, where="images-kept"),
               b.pic("..data", "k", 90, where="tasks")]
    loose = b.app.parent / "loose.png"
    loose.write_bytes(b"x")
    os.utime(loose, (1e9, 1e9))
    b.other.append(loose)
    return b


def there(files):
    return [f.exists() for f in files]


def test_off_as_delivered_it_only_lists(box):
    p = box.now()["pictures"]
    assert p["on"] is False and p["days"] == 2 and p["cleaned"] is None
    assert [(r["name"], r["files"], r["bytes"]) for r in p["rows"]] == [("s2", 1, 7000), ("s1", 2, 4000)]
    assert p["sum"] == {"sessions": 2, "files": 3, "bytes": 11000}
    assert abs(p["rows"][0]["at"] - (time.time() - 40 * 86400)) < 1000
    assert all(there(box.old + box.young + box.other)) and not re.search("(?m)^rm ", box.log())


def test_on_only_old_pictures_go(box):
    box.set(True)
    p = box.now()["pictures"]
    assert not any(there(box.old)) and all(there(box.young + box.other))
    assert p["cleaned"] == {"n": 3, "bytes": 11000} and p["rows"] == [] and p["sum"] == {"sessions": 0, "files": 0, "bytes": 0}
    assert (box.app / "s2" / "images").is_dir()                    # folders stay
    p = box.now()["pictures"]
    assert p["cleaned"] is None                                    # nothing left to do


def test_the_days_are_the_owners(box):
    box.set(True, 30)
    box.now()
    assert there(box.old) == [True, True, False]


@pytest.mark.parametrize("storage", ["", "storage: {}\n", "storage:\n  clean_meridian_images: false\n", "ui: {port: 1}\n"])
def test_a_configuration_that_does_not_say_so_is_off(box, storage):
    box.config.write_text(storage)
    assert box.now()["pictures"]["on"] is False and all(there(box.old))


@pytest.mark.parametrize("text", ["storage:\n  clean_meridian_images: true\n  meridian_images_days: 0\n", "storage: [", "storage: 5\n",
                                  "storage:\n  clean_meridian_images: true\n  meridian_images_days: 2; rm -rf /\n"])
def test_a_configuration_that_is_not_right_removes_nothing_and_says_so(box, text):
    box.config.write_text(text)
    s = box.now()
    assert all(there(box.old)) and s["pictures"] is None
    assert any("could not be read" in e["error"] and "old pictures" in e["label"] for e in s["errors"])


def test_links_are_not_followed(box, tmp_path):
    far = tmp_path / "far"
    (far / "images").mkdir(parents=True)
    kept = [far / "images" / "keep.png", far / "keep.png"]
    for f in kept:
        f.write_bytes(b"x")
        os.utime(f, (1e9, 1e9))
    link(box.app / "linked", far)
    (box.app / "s5").mkdir()
    link(box.app / "s5" / "images", far / "images")
    link(box.app / "s1" / "images" / "inner", far)
    box.set(True)
    p = box.now()["pictures"]
    assert all(there(kept)) and p["links"] == 2 and not any(there(box.old))


def test_the_folder_itself_is_a_link(box, tmp_path):
    os.replace(box.app, tmp_path / "moved")
    link(box.app, tmp_path / "moved")
    box.set(True)
    s = box.now()
    assert (tmp_path / "moved" / "s1" / "images" / "a.png").exists()
    assert any("is a link" in e["error"] for e in s["errors"])


@pytest.mark.parametrize("flag,why", [("no-find", "find: not found"), ("no-stat", "No such applet"), ("stopped-meridian", "is not running")])
def test_a_container_that_cannot_do_it_is_said_and_never_zero(box, flag, why):
    box.set(True)
    box.on(flag)
    s = box.now()
    assert all(there(box.old)) and s["pictures"]["sum"] is None and s["pictures"]["cleaned"] is None
    assert any(why in e["error"] for e in s["errors"]), s["errors"]


def test_what_could_not_be_removed_stays_on_the_list(box):
    box.set(True)
    box.on("rm-fails")
    s = box.now()
    assert all(there(box.old)) and s["pictures"]["sum"]["files"] == 3 and s["pictures"]["cleaned"] == {"n": 0, "bytes": 0}
    assert any("not permitted" in e["error"] for e in s["errors"])


def test_what_went_is_said_also_when_the_look_after_it_fails(box):
    box.set(True)
    box.on("blind-after-rm")
    s = box.now()
    assert not any(there(box.old)) and s["pictures"]["cleaned"] == {"n": 3, "bytes": 11000}
    assert s["pictures"]["sum"] is None and any("old pictures" in e["label"] for e in s["errors"])


def test_a_removal_the_router_did_not_hear_of_is_told_the_next_time(box):
    lib = box.root / "usr/local/lib/foundry-router-storage"
    lib.mkdir(parents=True)
    box.set(True)
    box.on("router-refuses")
    r = box.run("now", *A)
    assert r.returncode == 1 and not any(there(box.old)) and (lib / "removed").read_text().split() == ["3", "11000"]
    (box.s / "router-refuses").unlink()
    box.pic("s9", "more.png", 9, 500)
    assert box.now()["pictures"]["cleaned"] == {"n": 4, "bytes": 11500} and not (lib / "removed").exists()
    assert box.now()["pictures"]["cleaned"] is None                 # told once,
    assert [(x["n"], x["bytes"]) for x in host_box.removals(box.data)] == [(4, 11500)]      # and not written over


def test_no_folder_and_no_meridian(box, tmp_path):
    os.replace(box.app.parent, tmp_path / "away")
    box.set(True)
    p = box.now()["pictures"]
    assert p["sum"] == {"sessions": 0, "files": 0, "bytes": 0} and not box.says()[1]
    r = box.run("now", *A, "--no-meridian")
    assert r.returncode == 0 and host_box.status(box.data)["pictures"] is None


def test_a_strange_session_name_is_passed_over(box):
    kept = box.pic("a b", "x.png", 90)
    box.set(True)
    assert "a b" not in str(box.now()["pictures"]) and kept.exists()


def test_it_runs_as_the_containers_own_user_and_never_through_the_machines_view(box):
    box.set(True)
    box.now()
    calls = [x for x in box.log().splitlines() if x.startswith("docker exec") and " sh -c" in x]
    assert calls and all(x.startswith("docker exec meridian sh -c") for x in calls)
    text = SCRIPT.read_text(encoding="utf-8")
    assert "/proc" not in text and "--privileged" not in text and "nsenter" not in text
    # the one place that removes files that are not its own: in that text, plain files of one folder
    inner = text.split("PICTURES='", 1)[1].split("\n'\n", 1)[0]
    assert re.findall(r"\brm\b.*", inner) == ["rm -f {} \\; -exec echo gone \\; || exit 5"] and "-type f" in inner and "-L" not in re.findall(r"find .*", inner)[0]


def test_an_older_router_is_named_by_setup_and_by_now(box):
    box.on("old-router")
    r = box.run("now", *A)
    assert r.returncode == 1 and "older than v0.181.414" in r.stderr and all(there(box.old))


def test_the_place_is_the_one_in_the_text():
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count("top=/tmp/claude-1000/-app\n") == 1 and _posix


@pytest.mark.parametrize("line", ["pictures\tmaybe\t2", "pictures\ton\t0", "pictures\ton\t2\t3", "picture\tm\ts\t1\tx\t5",
                                  "cleaned\tm\t-4\t5", "picturesum\tm\t1\t2"])
def test_lines_that_make_no_sense_are_left_out(line):
    good = "version\t2\nat\t1800000000\n" + ("" if line.startswith("pictures") else "pictures\ton\t2\n")
    p = host_box.parse(good + line + "\ndone\n")["pictures"]
    assert p is None or (p["rows"], p["cleaned"], p["sum"]) == ([], None, None)
