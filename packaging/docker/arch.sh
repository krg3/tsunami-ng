#!/bin/sh
# Inside an Arch Linux container: build the package into /out. makepkg refuses
# to run as root, so it runs as a throwaway user.
set -eu
pacman -Syu --noconfirm --needed base-devel python rust >/dev/null
useradd -m builder
work=/home/builder/build
mkdir -p "$work"
cp /packaging/arch/PKGBUILD "$work/"
cp /source.tar.gz "$work/tsunami-ng-$VERSION.tar.gz"
sed -i "s/^pkgver=.*/pkgver=$VERSION/" "$work/PKGBUILD"
chown -R builder "$work"
su builder -c "cd $work && makepkg --nodeps --noconfirm"
cp "$work"/*.pkg.tar.zst /out/
chown -R "$OWNER" /out
