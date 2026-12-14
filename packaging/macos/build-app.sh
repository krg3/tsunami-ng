#!/bin/sh
# Build Tsunami NG.app and a disk image for Apple silicon Macs, into dist/macos/:
#
#   packaging/macos/build-app.sh
#
# Needs, on an Apple silicon Mac: rustup (cargo), uv, and for the Linux programs the app
# uploads to servers either
#   - HELPERS=<folder> holding x86_64/ and aarch64/, each with tsunami and tsunamid as
#     make -f Makefile.tui remote builds them on Linux (the GitHub workflow does this), or
#   - zig and cargo-zigbuild, to cross-compile them here. Those link glibc dynamically,
#     so they run on servers with glibc 2.17 or later (not Alpine).
#
# The app is signed ad hoc, which is enough on the Mac that built it. To give it to others,
# set CODESIGN_IDENTITY to a Developer ID Application identity (and BUNDLE_ID to a reverse
# domain of yours), then notarize the disk image; see COMPILING.txt.
set -eu

root=$(cd "$(dirname "$0")/../.." && pwd)
version=$(cat "$root/packaging/VERSION")
out="$root/dist/macos"
build="$root/dist/macos-build"
stage="$build/stage"
machines="x86_64 aarch64"

if [ "$(uname -s)/$(uname -m)" != Darwin/arm64 ]; then
    echo "Run this on an Apple silicon Mac" >&2
    exit 1
fi
for tool in cargo uv; do
    command -v "$tool" >/dev/null || { echo "Needs $tool on the PATH" >&2; exit 1; }
done

rm -rf "$stage" "$out"
mkdir -p "$stage/bin" "$stage/remote" "$out"
cp "$root/packaging/VERSION" "$stage/VERSION"

echo "=== macOS transfer programs"
cargo build --release --locked --manifest-path "$root/engine/Cargo.toml" --target aarch64-apple-darwin \
    --target-dir "$build/target"
cp "$build/target/aarch64-apple-darwin/release/tsunami" "$build/target/aarch64-apple-darwin/release/tsunamid" \
    "$stage/bin/"

echo "=== Linux programs for servers"
for machine in $machines; do
    mkdir -p "$stage/remote/$machine"
    if [ -n "${HELPERS:-}" ]; then
        for name in tsunami tsunamid; do
            [ -f "$HELPERS/$machine/$name" ] || { echo "Missing $HELPERS/$machine/$name" >&2; exit 1; }
            cp "$HELPERS/$machine/$name" "$stage/remote/$machine/"
        done
    else
        command -v cargo-zigbuild >/dev/null || {
            echo "Needs cargo-zigbuild and zig, or HELPERS with prebuilt Linux programs" >&2; exit 1; }
        target="$machine-unknown-linux-gnu"
        rustup target add "$target" >/dev/null
        cargo zigbuild --release --locked --manifest-path "$root/engine/Cargo.toml" --target "$target.2.17" \
            --target-dir "$build/target"
        cp "$build/target/$target/release/tsunami" "$build/target/$target/release/tsunamid" \
            "$stage/remote/$machine/"
    fi
    chmod 755 "$stage/remote/$machine/tsunami" "$stage/remote/$machine/tsunamid"
done

echo "=== Icon"
iconset="$build/tsunami-ng.iconset"
rm -rf "$iconset"
mkdir -p "$iconset"
for size in 16 32 128 256; do
    sips -z $size $size "$root/icons/tsunami-ng.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    sips -z $double $double "$root/icons/tsunami-ng.png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
cp "$root/icons/tsunami-ng.png" "$iconset/icon_512x512.png"
iconutil -c icns "$iconset" -o "$stage/tsunami-ng.icns"

echo "=== Python environment"
uv venv --quiet --allow-existing --python 3.13 "$build/venv"
uv pip install --quiet --python "$build/venv/bin/python" -r "$root/packaging/macos/requirements.txt"

echo "=== App"
TSUNAMI_NG_STAGE="$stage" "$build/venv/bin/python" -m PyInstaller --noconfirm --clean \
    --distpath "$out" --workpath "$build/pyinstaller" "$root/packaging/macos/tsunami-ng.spec"
rm -rf "$out/Tsunami NG"      # the unbundled copy; the app holds the same files

echo "=== Disk image"
image="$build/image"
rm -rf "$image"
mkdir -p "$image"
cp -R "$out/Tsunami NG.app" "$image/"
ln -s /Applications "$image/Applications"
hdiutil create -quiet -volname "Tsunami NG $version" -srcfolder "$image" -fs HFS+ -format UDZO -ov \
    "$out/Tsunami-NG-$version-arm64.dmg"
rm -rf "$image"

ls -l "$out"
