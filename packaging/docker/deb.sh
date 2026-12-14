#!/bin/sh
# Inside a Debian or Ubuntu container: build the .deb into /out.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends build-essential debhelper dh-python python3 libc6-dev ca-certificates cargo rustc >/dev/null
# os-release defines its own VERSION, so read only what is needed from it.
os_id=$(. /etc/os-release; echo "$ID")
os_version=$(. /etc/os-release; echo "${VERSION_ID:-${VERSION_CODENAME:-}}")
work=$(mktemp -d)
tar -xzf /source.tar.gz -C "$work"
cd "$work/tsunami-ng-$VERSION"
sh /packaging/docker/debian-tree.sh "$VERSION" "$os_id" "$os_version"
dpkg-buildpackage -us -uc -b
cp ../*.deb /out/
chown -R "$OWNER" /out
