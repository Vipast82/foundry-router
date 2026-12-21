#!/usr/bin/env bash
# Sign a release's sums file with the release key (phase 8 R2a, v0.181.358; D66).
#
#   bash packaging/sign-sums.sh dist/SHA256SUMS
#
# The private key comes only from the environment variable FOUNDRY_RELEASE_SIGNING_KEY (a GitHub
# Actions secret, set on the sign step only). It writes <file>.sig (ssh-keygen -Y sign, namespace
# foundry-release), checks it against the public key derived from the same private key, and prints
# the key's fingerprint (the ssh-keygen -lf form).
#
# v0.181.365 (R2b): no key is an error, and so is a key whose public half is not pinned in this
# release (foundry_platform/sshsig.py, the same list as in the installers): every installer would
# refuse a release signed by it. The job stops then, before it publishes the sums file.
#
# The key is never printed: no set -x, it goes only into a private temp folder removed at exit,
# and ssh-keygen's own error text is not shown when the key does not load.
set -euo pipefail

NS="foundry-release"
file="${1:-}"
if [ -z "$file" ] || [ ! -f "$file" ]; then
  echo "::error::sign-sums.sh: no such file: ${file:-<none>}" >&2
  exit 1
fi

# a .sig left from an earlier run is never published for new bytes (and ssh-keygen would ask
# before it overwrites one)
rm -f -- "$file.sig"

key="${FOUNDRY_RELEASE_SIGNING_KEY:-}"
key="${key//$'\r'/}"               # a secret pasted with Windows line ends still loads
if [ -z "${key//[[:space:]]/}" ]; then
  echo "::error::no signing key: the repository secret FOUNDRY_RELEASE_SIGNING_KEY is not set (docs/RELEASE_SIGNING.md). The sums file is not published; add the secret, then re-run this job" >&2
  exit 1
fi

umask 077
dir="$(mktemp -d)"
trap 'rm -rf -- "$dir"' EXIT
printf '%s\n' "$key" > "$dir/key"
unset key FOUNDRY_RELEASE_SIGNING_KEY

if ! ssh-keygen -y -P '' -f "$dir/key" > "$dir/key.pub" 2> /dev/null < /dev/null; then
  echo "::error::the signing key does not load (ssh-keygen -y failed): check the secret FOUNDRY_RELEASE_SIGNING_KEY (an OpenSSH private key without a passphrase)" >&2
  exit 1
fi
pub="$(awk 'NR == 1 {print $1 " " $2}' "$dir/key.pub")"
case "$pub" in
  ssh-ed25519\ *) ;;
  *) echo "::error::the signing key is not an ed25519 key" >&2; exit 1 ;;
esac
fp="$(ssh-keygen -lf "$dir/key.pub" | awk '{print $2}')"
pins="$(dirname -- "${BASH_SOURCE[0]}")/../foundry_platform/sshsig.py"
if ! sed -n '/^RELEASE_SIGNERS/,/^SIGS_FROM/p' "$pins" | grep -F -- "\"$pub" > /dev/null; then
  echo "::error::the signing key ($fp) is not a release key this release pins (foundry_platform/sshsig.py): every installer would refuse it. Put the right key in the secret FOUNDRY_RELEASE_SIGNING_KEY, or pin this one first" >&2
  exit 1
fi

if ! ssh-keygen -Y sign -q -n "$NS" -f "$dir/key" "$file" < /dev/null; then
  rm -f -- "$file.sig"
  echo "::error::ssh-keygen -Y sign failed for $file" >&2
  exit 1
fi

printf '%s namespaces="%s" %s\n' "$NS" "$NS" "$pub" > "$dir/allowed"
if ! ssh-keygen -Y verify -f "$dir/allowed" -I "$NS" -n "$NS" -s "$file.sig" < "$file" > /dev/null; then
  rm -f -- "$file.sig"
  echo "::error::the new signature of $file does not verify against the key's own public key" >&2
  exit 1
fi

echo "signed $file by $fp"
