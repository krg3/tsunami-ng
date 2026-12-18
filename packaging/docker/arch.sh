#!/bin/sh
# Inside an Arch Linux container: build the package into /out. makepkg refuses
# to run as root, so it runs as a throwaway user.
set -eu
pacman -Syu --noconfirm --needed base-devel python rust gnupg >/dev/null
useradd -m builder
work=/home/builder/build
mkdir -p "$work"
cp /packaging/arch/PKGBUILD "$work/"
cp /source.tar.gz "$work/tsunami-ng-$VERSION.tar.gz"
sed -i "s/^pkgver=.*/pkgver=$VERSION/" "$work/PKGBUILD"
chown -R builder "$work"
su builder -c "cd $work && makepkg --nodeps --noconfirm"
cp "$work"/*.pkg.tar.zst /out/
# The packaged programs for servers must still be the signed ones, which a strip step would break.
x=$(mktemp -d)
tar -xf "$work"/*.pkg.tar.zst -C "$x"
python3 -I "$x/usr/lib/tsunami-ng/tsunami_release.py" check "$x/usr/lib/tsunami-ng/remote"
chown -R "$OWNER" /out
