#!/bin/sh
# Sign the programs uploaded to servers (make -f Makefile.tui sign runs this):
#
#   packaging/sign-remote.sh [FOLDER]      default: remote/
#
# Writes FOLDER/MANIFEST, with the version, the build number (the count of commits in git,
# so a later commit always has a higher one), the commit, the machine type the programs are
# for and their SHA-256 hashes, and FOLDER/MANIFEST.sig, its signature by the release key
# in keys/private/ (packaging/make-signing-key.sh makes one).
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
folder=${1:-"$root/remote"}
secret="$root/keys/private/release-key.asc"
[ -f "$secret" ] || { echo "No release key at $secret (packaging/make-signing-key.sh makes one)" >&2; exit 1; }
for program in tsunami tsunamid; do
    [ -f "$folder/$program" ] || { echo "No $folder/$program: build it with make -f Makefile.tui remote" >&2; exit 1; }
done
build=$(git -C "$root" rev-list --count HEAD)
commit=$(git -C "$root" rev-parse HEAD)
# Uncommitted changes to tracked files: the programs may not be what the commit holds.
[ -z "$(git -C "$root" status --porcelain --untracked-files=no)" ] || commit="$commit-dirty"
version=$(cat "$root/packaging/VERSION")

# The machine type, from the ELF header (e_machine), as uname -m names it.
machine() {
    case $(od -An -tx1 -j18 -N2 "$1" | tr -d ' \n') in
        3e00) echo x86_64 ;;
        b700) echo aarch64 ;;
        *) echo "$1 is not a Linux program for x86_64 or aarch64" >&2; exit 1 ;;
    esac
}
type=$(machine "$folder/tsunami")
[ "$(machine "$folder/tsunamid")" = "$type" ] || { echo "tsunami and tsunamid are for different machines" >&2; exit 1; }

manifest="$folder/MANIFEST"
{
    echo "tsunami-ng-remote 1"
    echo "version $version"
    echo "build $build"
    echo "commit $commit"
    echo "machine $type"
    for program in tsunami tsunamid; do
        echo "sha256 $(sha256sum "$folder/$program" | cut -c1-64) $program"
    done
} > "$manifest.new"
mv "$manifest.new" "$manifest"

home=$(mktemp -d)
trap 'gpgconf --homedir "$home" --kill gpg-agent 2>/dev/null || :; rm -rf "$home"' EXIT
gpg --homedir "$home" --batch --quiet --import "$secret"
gpg --homedir "$home" --batch --yes --quiet --armor --detach-sign -o "$manifest.sig" "$manifest"
python3 -I "$root/tsunami_release.py" check "$folder"
