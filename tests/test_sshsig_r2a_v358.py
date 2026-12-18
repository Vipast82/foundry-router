"""v0.181.358 (phase 8 R2a, D66): foundry_platform/sshsig.py, the SSH signature reader.

Signatures are made by the real `ssh-keygen -Y sign` (Git's, skipped without it) with throwaway
keys made in tmp_path (`-N ""`), and by a small Python signer (`py_sign`) that the router tests use;
`ssh-keygen -Y verify` accepts what py_sign makes. verify() answers valid only for a pinned key,
unpinned with none pinned (R2a ships none), invalid for a signature that does not verify (a changed
byte, another namespace, a key that is not the pinned one) and bad_format for one that cannot be
read (armor, base64, lengths, trailing bytes, version, key and signature types, hash algorithm).
fingerprint() equals `ssh-keygen -lf`.
"""
import base64
import os
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from foundry_platform import sshsig as S

ROOT = Path(__file__).resolve().parents[1]
_GIT_KG = r"C:\Program Files\Git\usr\bin\ssh-keygen.exe"
KG = _GIT_KG if os.path.exists(_GIT_KG) else shutil.which("ssh-keygen")
needs_kg = pytest.mark.skipif(not KG, reason="ssh-keygen not installed")
NS = "foundry-release"
SUMS = (f"{'1' * 64}  install/workstation.sh\n{'2' * 64}  install/router.sh\n"
        f"@commit  {'a' * 40}\n").encode("ascii")


# ------------------------------------------------------------------------- helpers

def _s(b: bytes) -> bytes:
    return struct.pack(">I", len(b)) + b


def armor(body: bytes) -> str:
    b = base64.b64encode(body).decode("ascii")
    return S.BEGIN + "\n" + "\n".join(b[i:i + 70] for i in range(0, len(b), 70)) + "\n" + S.END + "\n"


def unarmor(text: str) -> bytes:
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("-----")]
    return base64.b64decode("".join(lines))


def py_key():
    """(private key, key blob, signer line) of a new Ed25519 key, all in memory."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    raw = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    blob = _s(b"ssh-ed25519") + _s(raw)
    return k, blob, "ssh-ed25519 " + base64.b64encode(blob).decode("ascii") + " test-key"


def py_body(k, blob, msg: bytes, ns=NS, halg="sha512", reserved=b"", version=1,
            sig_type=b"ssh-ed25519", sign_ns=None) -> bytes:
    sig = k.sign(S.signed_data(msg, sign_ns or ns, reserved, halg))
    return (b"SSHSIG" + struct.pack(">I", version) + _s(blob) + _s(ns.encode()) + _s(reserved)
            + _s(halg.encode()) + _s(_s(sig_type) + _s(sig)))


def py_sign(k, blob, msg: bytes, **kw) -> str:
    """An armored SSHSIG over msg, made in Python (the router tests use it)."""
    return armor(py_body(k, blob, msg, **kw))


def _kg(*args, stdin=None, cwd=None):
    return subprocess.run([KG, *args], input=stdin, capture_output=True, cwd=cwd, timeout=60)


def kg_key(tmp_path: Path, name="k") -> Path:
    p = tmp_path / name
    r = _kg("-q", "-t", "ed25519", "-N", "", "-C", "test-" + name, "-f", str(p))
    assert r.returncode == 0, r.stderr
    return p


def kg_sign(key: Path, msg: bytes, tmp_path: Path, ns=NS, hashalg=None, name="m") -> str:
    f = tmp_path / name
    f.write_bytes(msg)
    sig = tmp_path / (name + ".sig")
    if sig.exists():
        sig.unlink()
    extra = ["-O", f"hashalg={hashalg}"] if hashalg else []
    r = _kg("-Y", "sign", "-q", "-n", ns, "-f", str(key), *extra, str(f), stdin=b"")
    assert r.returncode == 0, r.stderr
    return sig.read_text(encoding="ascii")


def kg_fp(pub: Path) -> str:
    r = _kg("-lf", str(pub))
    assert r.returncode == 0, r.stderr
    return r.stdout.decode().split()[1]


def kg_verify(pub_line: str, msg: bytes, armored: str, tmp_path: Path, ns=NS) -> bool:
    allowed = tmp_path / "allowed"
    allowed.write_text(f'{NS} namespaces="{ns}" {" ".join(pub_line.split()[:2])}\n',
                       encoding="ascii")
    sig = tmp_path / "v.sig"
    sig.write_text(armored, encoding="ascii")
    r = _kg("-Y", "verify", "-f", str(allowed), "-I", NS, "-n", ns, "-s", str(sig), stdin=msg)
    return r.returncode == 0


def _pub(key: Path) -> str:
    return (key.parent / (key.name + ".pub")).read_text(encoding="ascii").strip()


# ------------------------------------------------------------------------- constants

def test_no_key_is_pinned_and_nothing_comes_from_the_environment():
    assert S.RELEASE_SIGNERS == () and isinstance(S.RELEASE_SIGNERS, tuple)
    assert S.SIGS_FROM == ""
    assert (S.NAMESPACE, S.PRINCIPAL) == ("foundry-release", "foundry-release")
    src = (ROOT / "foundry_platform" / "sshsig.py").read_text(encoding="utf-8")
    for word in ("import os", "os.environ", "getenv", "open(", "yaml", "toml"):
        assert word not in src, word
    assert "RELEASE_SIGNERS: tuple = ()\n" in src and 'SIGS_FROM = ""\n' in src


# ------------------------------------------------------------------------- real ssh-keygen

@needs_kg
def test_a_real_signature_is_unpinned_with_no_key_and_valid_once_pinned(tmp_path):
    key = kg_key(tmp_path)
    armored = kg_sign(key, SUMS, tmp_path)
    fp = kg_fp(Path(str(key) + ".pub"))
    r = S.verify(SUMS, armored)
    assert r == {"status": "unpinned", "key": fp,
                 "reason": "the signature verifies, but no release key is pinned"}
    assert S.verify(SUMS, armored, signers=()) == r
    r = S.verify(SUMS, armored, signers=(_pub(key),))          # with its comment
    assert r == {"status": "valid", "key": fp, "reason": "signed by the release key"}
    r = S.verify(SUMS, armored, signers=[" ".join(_pub(key).split()[:2])])
    assert r["status"] == "valid"
    sig = S.parse(armored)
    assert sig.version == 1 and sig.namespace == NS and sig.hash_alg == "sha512"
    assert sig.reserved == b"" and len(sig.signature) == 64 and sig.key == fp


@needs_kg
def test_a_changed_byte_another_namespace_or_another_key_is_invalid(tmp_path):
    key = kg_key(tmp_path, "a")
    other = kg_key(tmp_path, "b")
    armored = kg_sign(key, SUMS, tmp_path)
    fp = kg_fp(Path(str(key) + ".pub"))
    # the message: one byte changed, a newline dropped (what $(curl ...) does) or added, CRLF
    for msg in (SUMS.replace(b"1", b"3", 1), SUMS[:-1], SUMS + b"\n",
                SUMS.replace(b"\n", b"\r\n"), b""):
        r = S.verify(msg, armored)
        assert r == {"status": "invalid", "key": fp, "reason": "the signature does not verify"}
    # signed for another namespace
    wrong = kg_sign(key, SUMS, tmp_path, ns="git", name="w")
    r = S.verify(SUMS, wrong)
    assert r["status"] == "invalid" and "namespace 'git'" in r["reason"] and r["key"] == fp
    # checked for another namespace
    assert S.verify(SUMS, armored, namespace="file")["status"] == "invalid"
    # a pinned key that is not the signer's: invalid, never unpinned
    r = S.verify(SUMS, armored, signers=(_pub(other),))
    assert r == {"status": "invalid", "key": fp,
                 "reason": "signed by a key that is not the pinned release key"}
    assert S.verify(SUMS, armored, signers=(_pub(other), _pub(key)))["status"] == "valid"
    # a pin that cannot be read never reads as "none pinned"
    for bad in (("garbage",), ("ssh-rsa AAAAB3NzaC1yc2E=",), ("ssh-ed25519 !!!",)):
        r = S.verify(SUMS, armored, signers=bad)
        assert r["status"] == "invalid" and r["reason"] == "no pinned release key can be read"


@needs_kg
def test_sha256_and_sha512_signatures_both_verify(tmp_path):
    key = kg_key(tmp_path)
    for alg in ("sha256", "sha512"):
        armored = kg_sign(key, SUMS, tmp_path, hashalg=alg, name=alg)
        assert S.parse(armored).hash_alg == alg
        assert S.verify(SUMS, armored)["status"] == "unpinned"
        assert S.verify(SUMS, armored, signers=(_pub(key),))["status"] == "valid"
        assert S.verify(SUMS + b"x", armored)["status"] == "invalid"


@needs_kg
def test_the_fingerprint_equals_ssh_keygen_lf(tmp_path):
    for name in ("a", "b", "c"):
        key = kg_key(tmp_path, name)
        pub = _pub(key)
        blob = base64.b64decode(pub.split()[1])
        fp = S.fingerprint(blob)
        assert fp == kg_fp(Path(str(key) + ".pub"))
        assert fp.startswith("SHA256:") and not fp.endswith("=") and len(fp) == 7 + 43
        assert S.signer_blob(pub) == blob


@needs_kg
def test_ssh_keygen_accepts_what_the_python_signer_makes(tmp_path):
    """py_sign (used by the router tests) makes what ssh-keygen -Y verify accepts, and refuses
    what it refuses."""
    k, blob, line = py_key()
    for alg in ("sha512", "sha256"):
        armored = py_sign(k, blob, SUMS, halg=alg)
        assert kg_verify(line, SUMS, armored, tmp_path)
        assert not kg_verify(line, SUMS + b"\n", armored, tmp_path)
        assert S.verify(SUMS, armored, signers=(line,))["status"] == "valid"
    assert S.fingerprint(blob) == S.verify(SUMS, py_sign(k, blob, SUMS))["key"]


# ------------------------------------------------------------------------- bad_format

def _good():
    k, blob, line = py_key()
    return k, blob, line, py_body(k, blob, SUMS)


def test_every_truncation_and_trailing_byte_is_bad_format():
    k, blob, line, body = _good()
    assert S.verify(SUMS, armor(body), signers=(line,))["status"] == "valid"
    for n in range(0, len(body)):
        r = S.verify(SUMS, armor(body[:n]) if n else S.BEGIN + "\n" + S.END)
        assert r["status"] == "bad_format" and r["key"] == "", n
    r = S.verify(SUMS, armor(body + b"\0"))
    assert r == {"status": "bad_format", "key": "", "reason": "bytes after the signature"}


def test_a_length_past_its_buffer_and_bad_fields_are_bad_format():
    k, blob, line, body = _good()
    # the public key's length made huge: it runs past the end
    huge = body[:10] + struct.pack(">I", 0xFFFFFFF0) + body[14:]
    assert S.verify(SUMS, armor(huge))["reason"] == "public key runs past the end"
    cases = {
        "no SSHSIG magic": b"SSHSIH" + body[6:],
        "version 2, not 1": py_body(k, blob, SUMS, version=2),
        "hash algorithm md5, not sha512 or sha256": py_body(k, blob, SUMS, halg="sha512")
        .replace(_s(b"sha512"), _s(b"md5")),
        "signature type ssh-rsa, not ssh-ed25519": py_body(k, blob, SUMS, sig_type=b"ssh-rsa"),
        "key type ssh-rsa, not ssh-ed25519": py_body(
            k, _s(b"ssh-rsa") + blob[len(_s(b"ssh-ed25519")):], SUMS),
        "an ssh-ed25519 public key has 32 bytes": py_body(
            k, _s(b"ssh-ed25519") + _s(b"\1" * 33), SUMS),
        "bytes after the public key": py_body(k, blob + b"\0", SUMS),
    }
    for reason, b in cases.items():
        r = S.verify(SUMS, armor(b))
        assert r == {"status": "bad_format", "key": "", "reason": reason}, (reason, r)
    # the signature field's inner parts: trailing bytes, a short signature
    sig = k.sign(S.signed_data(SUMS, NS, b"", "sha512"))
    head = b"SSHSIG" + struct.pack(">I", 1) + _s(blob) + _s(NS.encode()) + _s(b"") + _s(b"sha512")
    for inner, reason in ((_s(b"ssh-ed25519") + _s(sig) + b"\0", "bytes after the signature bytes"),
                          (_s(b"ssh-ed25519") + _s(sig[:63]), "an ssh-ed25519 signature has 64 bytes"),
                          (_s(b"ssh-ed25519"), "short signature bytes")):
        r = S.verify(SUMS, armor(head + _s(inner)))
        assert r == {"status": "bad_format", "key": "", "reason": reason}, reason


def test_the_armor_and_the_input_types():
    k, blob, line, body = _good()
    good = armor(body)
    b64 = good.split("\n", 1)[1].rsplit(S.END, 1)[0]
    for text in ("", "hello", b64, S.BEGIN + "\n" + b64,
                 "-----BEGIN PGP SIGNATURE-----\n" + b64 + S.END,
                 S.BEGIN + "\n" + b64 + "-----END PGP SIGNATURE-----",
                 S.BEGIN + "\n" + b64.replace("A", "*", 1) + S.END,
                 S.BEGIN + "\n" + b64[:-2] + S.END):
        assert S.verify(SUMS, text)["status"] == "bad_format", text[:60]
    assert S.verify(SUMS, good + " " * S.MAX_ARMORED)["reason"] == "the signature is too long"
    assert S.verify(SUMS, None)["reason"] == "the signature is not text"
    assert S.verify(SUMS, b"\xff" + good.encode())["reason"] == "the signature is not text"
    # CRLF armor and bytes input read the same
    assert S.verify(SUMS, good.replace("\n", "\r\n"), signers=(line,))["status"] == "valid"
    assert S.verify(SUMS, good.encode(), signers=(line,))["status"] == "valid"
    # the message must be bytes
    assert S.verify(SUMS.decode(), good)["status"] == "bad_format"
    with pytest.raises(S.SigError):
        S.parse("nothing")


def test_a_non_empty_reserved_field_is_signed_too():
    k, blob, line = py_key()
    armored = py_sign(k, blob, SUMS, reserved=b"tag")
    assert S.parse(armored).reserved == b"tag"
    assert S.verify(SUMS, armored, signers=(line,))["status"] == "valid"
    # the same signature with the reserved field changed does not verify
    body = unarmor(armored).replace(_s(b"tag"), _s(b"tah"))
    assert S.verify(SUMS, armor(body), signers=(line,))["status"] == "invalid"
    # a namespace field changed after signing does not verify either
    body = py_body(k, blob, SUMS, ns="foundry-release", sign_ns="foundry-releasf")
    assert S.verify(SUMS, armor(body))["status"] == "invalid"


def test_remote_text_in_a_reason_is_printable_ascii_and_capped():
    """Key type, signature type, hash algorithm and namespace come from the signature (remote
    text) and reach alert text: control characters become "?", and they are capped."""
    k, blob, line = py_key()
    nasty = b"ssh-\x1b[31mrsa\r\n\x00\x7f" + b"x" * 100
    cases = [
        py_body(k, _s(nasty) + blob[len(_s(b"ssh-ed25519")):], SUMS),
        py_body(k, blob, SUMS, sig_type=nasty),
        py_body(k, blob, SUMS).replace(_s(b"sha512"), _s(b"sha\x1b\n512\x07")),
    ]
    for b in cases:
        r = S.verify(SUMS, armor(b))
        assert r["status"] == "bad_format", r
        reason = r["reason"]
        assert all(" " <= c <= "~" for c in reason), repr(reason)
        assert len(reason) < 100, reason
    r = S.verify(SUMS, armor(cases[0]))
    assert r["reason"].startswith("key type ssh-?[31mrsa????xxx") and "..." in r["reason"]
    r = S.verify(SUMS, armor(cases[2]))
    assert r["reason"] == "hash algorithm sha??512?, not sha512 or sha256"
    # a namespace with control characters: invalid, its reason printable
    body = py_body(k, blob, SUMS, ns="foundry\x1b]0;x\x07release")
    r = S.verify(SUMS, armor(body))
    assert r["status"] == "invalid"
    assert r["reason"] == "namespace 'foundry?]0;x?release', not 'foundry-release'"
