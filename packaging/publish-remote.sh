#!/bin/sh
# Publish the signed Linux programs for the Windows build on GitHub, which cannot sign them
# itself: the release key stays on this machine.
#
#   packaging/publish-remote.sh
#
# Builds and signs remote/ (make -f Makefile.tui sign), then uploads it as remote-latest.tar.gz
# (and remote-build<N>.tar.gz) to the release named remote-programs, made if missing. The
# Windows workflow downloads remote-latest.tar.gz and checks its signature before using it.
# Needs the GitHub CLI (gh), logged in.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
make -C "$root" -f Makefile.tui sign
build=$(sed -n 's/^build //p' "$root/remote/MANIFEST")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
tar -C "$root" -czf "$work/remote-build$build.tar.gz" remote/tsunami remote/tsunamid remote/MANIFEST remote/MANIFEST.sig
cp "$work/remote-build$build.tar.gz" "$work/remote-latest.tar.gz"
cd "$root"
if ! gh release view remote-programs >/dev/null 2>&1; then
    gh release create remote-programs --prerelease --title "Signed Linux programs for servers" \
        --notes "Used by the Windows build. Signed with the release key (keys/release-key.gpg)."
fi
gh release upload remote-programs "$work/remote-build$build.tar.gz" "$work/remote-latest.tar.gz" --clobber
echo "Published build $build"
