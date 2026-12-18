#!/bin/sh
# Make the release key that signs the programs uploaded to servers, once:
#
#   packaging/make-signing-key.sh
#
# The secret key goes to keys/private/release-key.asc, which .gitignore keeps out of the
# repository and build-packages.sh out of source archives: keep a copy somewhere safe, as
# builds signed by another key are refused by every copy of the app that has this one.
# The public key goes to keys/release-key.gpg, which is committed and installed with the app.
# Nothing is added to your own GnuPG keyring.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
secret="$root/keys/private/release-key.asc"
public="$root/keys/release-key.gpg"
if [ -e "$secret" ]; then
    echo "A release key already exists: $secret" >&2
    exit 1
fi
home=$(mktemp -d)
trap 'gpgconf --homedir "$home" --kill gpg-agent 2>/dev/null || :; rm -rf "$home"' EXIT
gpg --homedir "$home" --batch --quiet --pinentry-mode loopback --passphrase '' \
    --quick-generate-key "Tsunami NG release signing" ed25519 sign never
umask 077
mkdir -p "$root/keys/private"
gpg --homedir "$home" --batch --armor --export-secret-keys > "$secret"
umask 022
gpg --homedir "$home" --batch --export > "$public"
echo "Secret key: $secret (back it up; it is not in git)"
echo "Public key: $public (commit it)"
gpg --homedir "$home" --batch --with-colons --fingerprint | awk -F: '$1 == "fpr" { print "Fingerprint: " $10; exit }'
