#!/bin/sh
# Inside a Debian or Ubuntu container: build the .deb into /out.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends build-essential debhelper dh-python python3 libc6-dev ca-certificates cargo rustc gpgv >/dev/null
# os-release defines its own VERSION, so read only what is needed from it.
os_id=$(. /etc/os-release; echo "$ID")
os_version=$(. /etc/os-release; echo "${VERSION_ID:-${VERSION_CODENAME:-}}")
work=$(mktemp -d)
tar -xzf /source.tar.gz -C "$work"
cd "$work/tsunami-ng-$VERSION"
sh /packaging/docker/debian-tree.sh "$VERSION" "$os_id" "$os_version"
dpkg-buildpackage -us -uc -b
cp ../*.deb /out/
# The packaged programs for servers must still be the signed ones, which a strip step would break.
x=$(mktemp -d)
dpkg-deb -x ../*.deb "$x"
python3 -I "$x/usr/lib/tsunami-ng/tsunami_release.py" check "$x/usr/lib/tsunami-ng/remote"
chown -R "$OWNER" /out
