#!/bin/sh
# Inside a Debian or Ubuntu container: build the .deb into /out.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends build-essential debhelper dh-python python3 libc6-dev cargo rustc >/dev/null
. /etc/os-release
work=$(mktemp -d)
tar -xzf /source.tar.gz -C "$work"
cd "$work/tsunami-ng-$VERSION"
sh /packaging/docker/debian-tree.sh "$VERSION" "$ID" "$VERSION_ID"
dpkg-buildpackage -us -uc -b
cp ../*.deb /out/
chown -R "$OWNER" /out
