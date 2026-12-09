#!/bin/sh
# Inside a Fedora, CentOS Stream, Rocky Linux or openSUSE container: build the RPM into /out.
set -eu
. /etc/os-release
case $ID in
    opensuse*)
        zypper -q -n install rpm-build gcc make cargo rust python3 glibc-devel-static tar gzip >/dev/null ;;
    fedora)
        dnf -q -y install rpm-build gcc make cargo rust python3 glibc-static tar gzip >/dev/null ;;
    *)
        # CentOS Stream and Rocky Linux keep glibc-static in the CRB repository.
        dnf -q -y install dnf-plugins-core >/dev/null
        dnf config-manager --set-enabled crb
        dnf -q -y install rpm-build gcc make cargo rust python3 glibc-static tar gzip >/dev/null ;;
esac
top=$(mktemp -d)
mkdir -p "$top/SOURCES" "$top/SPECS"
cp /source.tar.gz "$top/SOURCES/tsunami-ng-$VERSION.tar.gz"
cp /packaging/rpm/tsunami-ng.spec "$top/SPECS/"
rpmbuild --define "_topdir $top" --define "pkg_version $VERSION" -bb "$top/SPECS/tsunami-ng.spec"
find "$top/RPMS" -name '*.rpm' -exec cp {} /out/ \;
chown -R "$OWNER" /out
