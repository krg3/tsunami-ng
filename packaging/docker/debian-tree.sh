#!/bin/sh
# Put the debian/ folder in place in an unpacked source tree, with a changelog
# entry for this version and distribution: debian-tree.sh VERSION ID VERSION_ID
set -eu
version=$1 distro=$2 release=$3
here=$(cd "$(dirname "$0")/.." && pwd)
rm -rf debian
cp -r "$here/debian" debian
cat > debian/changelog <<END
tsunami-ng ($version-1~$distro$release) unstable; urgency=medium

  * Package for $distro $release.

 -- krg3 <krg3@users.noreply.github.com>  $(date -R)
END
