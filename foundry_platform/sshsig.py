"""SSH signatures (`ssh-keygen -Y sign`, the SSHSIG format) over a release's SHA256SUMS (phase 8
R2a, v0.181.358; D66). Pure Python with `cryptography`; Ed25519 keys only.

    parse(armored)        -> Sig, or SigError with a short reason
    fingerprint(blob)     -> "SHA256:<base64 without padding>", the `ssh-keygen -lf` form
    verify(message, armored, signers=None, namespace="foundry-release")
                          -> {"status": valid | unpinned | invalid | bad_format,
                              "key": fingerprint or "", "reason": text}

`valid` only when the signature verifies and its key is one of the signers. `unpinned` when it
verifies against its own key but no signer is pinned. With signers pinned, a
signature by any other key is `invalid`. A signature that does not verify is `invalid`; one that
cannot be read is `bad_format`.

The format (PROTOCOL.sshsig): the armored text is base64 of
    "SSHSIG" uint32(1) string(public key) string(namespace) string(reserved)
    string(hash algorithm) string(signature)
and the signed data is
    "SSHSIG" string(namespace) string(reserved) string(hash algorithm) string(H(message)).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import struct
from dataclasses import dataclass

# The release key (the one line of foundry-release.pub, fingerprint
# SHA256:6GTb/cn34UxK4vUR2AA9KkI7zl3iX7FFm5kNkR5V1eo), pinned in v0.181.365 (phase 8 R2b), and the
# first release whose SHA256SUMS must be signed. The same values are written in the installers,
# and packaging/sign-sums.sh signs only with a key named here. Never read from the environment or a config file: a trusted key
# list must come only from the code itself.
RELEASE_SIGNERS: tuple = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V"
    " foundry-release",)
SIGS_FROM = "0.181.365"

NAMESPACE = "foundry-release"
PRINCIPAL = "foundry-release"
KEY_TYPE = "ssh-ed25519"
BEGIN = "-----BEGIN SSH SIGNATURE-----"
END = "-----END SSH SIGNATURE-----"
MAGIC = b"SSHSIG"
HASHES = {"sha512": hashlib.sha512, "sha256": hashlib.sha256}
MAX_ARMORED = 16 * 1024          # an Ed25519 signature is about 300 characters
MAX_MESSAGE = 16 * 1024 * 1024   # a SHA256SUMS is a few kilobytes


class SigError(ValueError):
    """A signature that cannot be read; str(e) is a short reason."""


@dataclass(frozen=True)
class Sig:
    version: int
    public_key: bytes            # the key blob: string("ssh-ed25519") string(32 bytes)
    namespace: str
    reserved: bytes
    hash_alg: str
    sig_type: str
    signature: bytes             # 64 bytes

    @property
    def raw_key(self) -> bytes:
        return _ed25519_raw(self.public_key)

    @property
    def key(self) -> str:
        return fingerprint(self.public_key)


def _string(buf: bytes, i: int, what: str) -> tuple:
    """(bytes, next index) of the SSH string at i; the length must stay inside the buffer."""
    if i + 4 > len(buf):
        raise SigError(f"short {what}")
    (n,) = struct.unpack(">I", buf[i:i + 4])
    i += 4
    if n > len(buf) - i:
        raise SigError(f"{what} runs past the end")
    return buf[i:i + n], i + n


def _ssh_string(b: bytes) -> bytes:
    return struct.pack(">I", len(b)) + b


def _text(b: bytes, what: str) -> str:
    try:
        return b.decode("ascii")
    except UnicodeDecodeError:
        raise SigError(f"{what} is not text") from None


def _show(x, cap: int = 40) -> str:
    """Remote text for a reason (and so an alert): printable ASCII only, others as "?", capped."""
    if isinstance(x, (bytes, bytearray)):
        x = bytes(x).decode("latin-1")
    s = "".join(c if " " <= c <= "~" else "?" for c in str(x)[:cap])
    return s + ("..." if len(str(x)) > cap else "")


def _ed25519_raw(blob: bytes) -> bytes:
    """The 32 key bytes of an ssh-ed25519 key blob (nothing after them)."""
    kt, i = _string(blob, 0, "key type")
    if kt != KEY_TYPE.encode():
        raise SigError(f"key type {_show(kt)}, not {KEY_TYPE}")
    raw, i = _string(blob, i, "public key")
    if len(raw) != 32:
        raise SigError("an ssh-ed25519 public key has 32 bytes")
    if i != len(blob):
        raise SigError("bytes after the public key")
    return raw


def _unarmor(armored) -> bytes:
    if isinstance(armored, (bytes, bytearray)):
        try:
            armored = bytes(armored).decode("ascii")
        except UnicodeDecodeError:
            raise SigError("the signature is not text") from None
    if not isinstance(armored, str):
        raise SigError("the signature is not text")
    if len(armored) > MAX_ARMORED:
        raise SigError("the signature is too long")
    lines = [ln.strip() for ln in armored.splitlines() if ln.strip()]
    if len(lines) < 3 or lines[0] != BEGIN or lines[-1] != END:
        raise SigError("no SSH SIGNATURE armor")
    body = "".join(lines[1:-1])
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise SigError("the signature's base64 does not decode") from None


def parse(armored) -> Sig:
    """The armored SSHSIG text -> Sig. Every length is checked; nothing may follow the fields."""
    buf = _unarmor(armored)
    if buf[:6] != MAGIC:
        raise SigError("no SSHSIG magic")
    if len(buf) < 10:
        raise SigError("short version")
    (version,) = struct.unpack(">I", buf[6:10])
    if version != 1:
        raise SigError(f"version {version}, not 1")
    i = 10
    pub, i = _string(buf, i, "public key")
    ns, i = _string(buf, i, "namespace")
    reserved, i = _string(buf, i, "reserved")
    halg, i = _string(buf, i, "hash algorithm")
    sigblob, i = _string(buf, i, "signature")
    if i != len(buf):
        raise SigError("bytes after the signature")
    _ed25519_raw(pub)
    hash_alg = _text(halg, "hash algorithm")
    if hash_alg not in HASHES:
        raise SigError(f"hash algorithm {_show(hash_alg, 20)}, not sha512 or sha256")
    st, j = _string(sigblob, 0, "signature type")
    if st != KEY_TYPE.encode():
        raise SigError(f"signature type {_show(st)}, not {KEY_TYPE}")
    sig, j = _string(sigblob, j, "signature bytes")
    if len(sig) != 64:
        raise SigError("an ssh-ed25519 signature has 64 bytes")
    if j != len(sigblob):
        raise SigError("bytes after the signature bytes")
    return Sig(version, pub, _text(ns, "namespace"), reserved, hash_alg, KEY_TYPE, sig)


def fingerprint(pub_blob: bytes) -> str:
    """SHA256:<base64 without padding> of a key blob (what `ssh-keygen -lf` prints)."""
    d = base64.b64encode(hashlib.sha256(bytes(pub_blob)).digest()).decode("ascii")
    return "SHA256:" + d.rstrip("=")


def signer_blob(entry: str):
    """The key blob of a signer entry "ssh-ed25519 <base64> [comment]"; None when it is not one."""
    parts = str(entry or "").split()
    if len(parts) < 2 or parts[0] != KEY_TYPE:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
        _ed25519_raw(blob)
    except (binascii.Error, ValueError):
        return None
    return blob


def signed_data(message: bytes, namespace: str, reserved: bytes, hash_alg: str) -> bytes:
    h = HASHES[hash_alg](bytes(message)).digest()
    return (MAGIC + _ssh_string(namespace.encode("ascii")) + _ssh_string(reserved)
            + _ssh_string(hash_alg.encode("ascii")) + _ssh_string(h))


def verify(message: bytes, armored, signers=None, namespace: str = NAMESPACE) -> dict:
    """Check `armored` over the exact bytes of `message`. `signers` None means RELEASE_SIGNERS."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if signers is None:
        signers = RELEASE_SIGNERS
    if not isinstance(message, (bytes, bytearray, memoryview)):
        return {"status": "bad_format", "key": "", "reason": "the signed file is not bytes"}
    if len(message) > MAX_MESSAGE:
        return {"status": "bad_format", "key": "", "reason": "the signed file is too long"}
    try:
        s = parse(armored)
    except SigError as e:
        return {"status": "bad_format", "key": "", "reason": str(e)}
    key = s.key
    if s.namespace != namespace:
        return {"status": "invalid", "key": key,
                "reason": f"namespace '{_show(s.namespace)}', not '{_show(namespace)}'"}
    try:
        Ed25519PublicKey.from_public_bytes(s.raw_key).verify(
            s.signature, signed_data(message, s.namespace, s.reserved, s.hash_alg))
    except (InvalidSignature, ValueError):
        return {"status": "invalid", "key": key, "reason": "the signature does not verify"}
    signers = tuple(signers or ())
    pinned = [b for b in (signer_blob(x) for x in signers) if b is not None]
    if signers and not pinned:          # a pin that cannot be read never passes as "none pinned"
        return {"status": "invalid", "key": key, "reason": "no pinned release key can be read"}
    if not pinned:
        return {"status": "unpinned", "key": key,
                "reason": "the signature verifies, but no release key is pinned"}
    if any(b == s.public_key for b in pinned):
        return {"status": "valid", "key": key, "reason": "signed by the release key"}
    return {"status": "invalid", "key": key,
            "reason": "signed by a key that is not the pinned release key"}
