#!/bin/sh
# Inside a Fedora, CentOS Stream, Rocky Linux or openSUSE container: build the RPM into /out.
set -eu
# os-release defines its own VERSION, so read only the ID from it.
os_id=$(. /etc/os-release; echo "$ID")
# dnf can settle on a slow mirror; let it measure and fetch in parallel.
dnfopts="-q -y --setopt=fastestmirror=True --setopt=max_parallel_downloads=10"
case $os_id in
    opensuse*)
        zypper -q -n install rpm-build gcc make cargo rust python3 glibc-devel-static tar gzip gpg2 cpio >/dev/null ;;
    fedora)
        dnf $dnfopts install rpm-build gcc make cargo rust python3 glibc-static tar gzip gnupg2 cpio >/dev/null ;;
    *)
        # CentOS Stream and Rocky Linux keep glibc-static in the CRB repository.
        dnf $dnfopts install dnf-plugins-core >/dev/null
        dnf config-manager --set-enabled crb
        dnf $dnfopts install rpm-build gcc make cargo rust python3 glibc-static tar gzip gnupg2 cpio >/dev/null ;;
esac
top=$(mktemp -d)
mkdir -p "$top/SOURCES" "$top/SPECS"
cp /source.tar.gz "$top/SOURCES/tsunami-ng-$VERSION.tar.gz"
cp /packaging/rpm/tsunami-ng.spec "$top/SPECS/"
rpmbuild --define "_topdir $top" --define "pkg_version $VERSION" -bb "$top/SPECS/tsunami-ng.spec"
find "$top/RPMS" -name '*.rpm' -exec cp {} /out/ \;
# The packaged programs for servers must still be the signed ones, which a strip step would break.
x=$(mktemp -d)
for rpm in "$top"/RPMS/*/*.rpm; do (cd "$x" && rpm2cpio "$rpm" | cpio -id --quiet); done
python3 -I "$x/usr/lib/tsunami-ng/tsunami_release.py" check "$x/usr/lib/tsunami-ng/remote"
chown -R "$OWNER" /out
