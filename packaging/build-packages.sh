#!/bin/sh
# Build Linux packages in containers, one per distribution:
#
#   packaging/build-packages.sh                 every distribution
#   packaging/build-packages.sh debian fedora   just these
#
# Targets: fedora debian ubuntu centos rocky opensuse arch. Packages land in
# dist/<target>/. Needs Docker (or Podman: CONTAINER=podman); run with sudo
# if your user is not in the docker group. The packages are built from the
# working tree, including changes not yet committed.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
version=$(cat "$root/packaging/VERSION")
engine=${CONTAINER:-docker}
targets=${*:-fedora debian ubuntu centos rocky opensuse arch}

image() {
    case $1 in
        fedora)   echo fedora:latest ;;
        debian)   echo debian:13 ;;
        ubuntu)   echo ubuntu:24.04 ;;
        centos)   echo quay.io/centos/centos:stream9 ;;
        rocky)    echo docker.io/rockylinux/rockylinux:9 ;;
        opensuse) echo opensuse/tumbleweed ;;
        arch)     echo archlinux:latest ;;
        *)        echo "Unknown target: $1" >&2; exit 2 ;;
    esac
}

family() {
    case $1 in
        debian|ubuntu) echo deb ;;
        arch)          echo arch ;;
        *)             echo rpm ;;
    esac
}

# The source tarball: tracked and new files that exist (deletions need not be committed
# yet), without build output or old archives.
mkdir -p "$root/dist"
tarball="$root/dist/tsunami-ng-$version.tar.gz"
(cd "$root" && git ls-files -co --exclude-standard -z |
    xargs -0 sh -c 'for f; do [ -e "$f" ] && printf "%s\0" "$f"; done; :' sh |
    grep -zv -e '^dist/' -e '\.tar\.gz$' |
    tar --null -T - --transform "s,^,tsunami-ng-$version/," -czf "$tarball")
echo "Source: $tarball"

for target in $targets; do
    out="$root/dist/$target"
    rm -rf "$out"
    mkdir -p "$out"
    echo "=== $target ($(image "$target"))"
    "$engine" run --rm \
        -v "$root/packaging:/packaging:ro" -v "$tarball:/source.tar.gz:ro" -v "$out:/out" \
        -e VERSION="$version" -e TARGET="$target" -e OWNER="$(id -u):$(id -g)" \
        "$(image "$target")" sh "/packaging/docker/$(family "$target").sh"
    ls "$out"
done
