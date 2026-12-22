"""v0.181.372: an update unpacked over the last release replaces its links; it never writes
through them."""

import io
import os
import tarfile
import zipfile

import pytest

from foundry_client.provision.runner import Runner, RunnerError


def _can_link(tmp_path):
    try:
        os.symlink("x", tmp_path / "probe")
        os.remove(tmp_path / "probe")
        return True
    except OSError:
        return False


@pytest.fixture()
def links(tmp_path):
    if not _can_link(tmp_path):
        pytest.skip("this account may not make symbolic links")


def _tar(path, *members):
    with tarfile.open(path, "w:gz") as t:
        for name, data, link in members:
            m = tarfile.TarInfo(name)
            if link:
                m.type, m.linkname = tarfile.SYMTYPE, link
                t.addfile(m)
            else:
                m.size, m.mode = len(data), 0o755
                t.addfile(m, io.BytesIO(data))
    return str(path)


def test_a_second_release_replaces_the_links_of_the_first(tmp_path, links):
    r, dest = Runner(), tmp_path / "node"
    for i in (1, 2):
        # the link before and after the file it names: archives have both orders
        a = _tar(tmp_path / f"{i}.tgz", ("p/lib/npm.js", b"npm %d" % i, ""), ("p/bin/npm", b"", "../lib/npm.js"),
                 ("p/bin/npx", b"", "../lib/npx.js"), ("p/lib/npx.js", b"npx %d" % i, ""))
        r.extract(a, str(dest), "tar.gz", strip=1)
    for n in ("npm", "npx"):
        assert not (dest / "lib" / f"{n}.js").is_symlink()
        assert (dest / "bin" / n).is_symlink() and (dest / "bin" / n).read_bytes() == b"%s 2" % n.encode()


def test_a_file_in_place_of_a_link_leaves_what_it_named(tmp_path, links):
    r, dest, outside = Runner(), tmp_path / "d", tmp_path / "outside"
    outside.write_text("mine")
    dest.mkdir()
    for kind in ("tar.gz", "zip"):
        if os.path.lexists(dest / "tool"):
            os.remove(dest / "tool")
        os.symlink(outside, dest / "tool")
        if kind == "zip":
            a = str(tmp_path / "a.zip")
            with zipfile.ZipFile(a, "w") as z:
                z.writestr("tool", "new")
        else:
            a = _tar(tmp_path / "a.tgz", ("tool", b"new", ""))
        r.extract(a, str(dest), kind)
        assert outside.read_text() == "mine" and (dest / "tool").read_text() == "new"
        assert not (dest / "tool").is_symlink()


def test_a_folder_that_is_a_link_out_is_refused(tmp_path, links):
    r, dest = Runner(), tmp_path / "d"
    a = _tar(tmp_path / "a.tgz", ("sub", b"", "../elsewhere"), ("sub/x", b"new", ""))
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(RunnerError, match="outside"):
        r.extract(a, str(dest), "tar.gz")
    assert not list((tmp_path / "elsewhere").iterdir())


def test_a_name_that_climbs_is_refused(tmp_path):
    for name in ("../x", "a/../../x"):
        with pytest.raises(RunnerError, match="outside"):
            Runner().extract(_tar(tmp_path / "a.tgz", (name, b"new", "")), str(tmp_path / "d"), "tar.gz")
    assert not (tmp_path / "x").exists()
