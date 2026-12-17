#!/bin/sh
# Pack an app into a compressed disk image, with an icon on the image file and on the
# volume it opens. build-app.sh runs this; on its own it repacks an app already built:
#
#   packaging/macos/make-dmg.sh APP ICNS VOLUME_NAME OUTPUT.dmg
#
# The icon on the image file is Finder metadata, not part of its contents. Copies made in
# Finder keep it, downloads do not. The volume's icon is inside the image and always stays.
set -eu

app=$1
icon=$2
name=$3
output=$4

work=$(mktemp -d)
mounted=
cleanup() {
    [ -z "$mounted" ] || hdiutil detach -quiet -force "$work/volume" || true
    rm -rf "$work/image" "$work/writable.dmg"
    rmdir "$work/volume" "$work" 2>/dev/null || true
}
trap cleanup EXIT

mkdir "$work/image" "$work/volume"
cp -R "$app" "$work/image/"
ln -s /Applications "$work/image/Applications"
cp "$icon" "$work/image/.VolumeIcon.icns"

# The flag that makes Finder use .VolumeIcon.icns goes on the volume itself, so the image
# has to be writable first.
hdiutil create -quiet -volname "$name" -srcfolder "$work/image" -fs HFS+ -format UDRW "$work/writable.dmg"
hdiutil attach -quiet -nobrowse -noautoopen -mountpoint "$work/volume" "$work/writable.dmg"
mounted=yes
xcrun SetFile -a C "$work/volume"
hdiutil detach -quiet "$work/volume" || { sleep 3; hdiutil detach -quiet -force "$work/volume"; }
mounted=
hdiutil convert -quiet "$work/writable.dmg" -format UDZO -ov -o "$output"

osascript -l JavaScript - "$icon" "$output" >/dev/null <<'JXA'
ObjC.import('AppKit')
function run(argv) {
    const image = $.NSImage.alloc.initWithContentsOfFile(argv[0])
    if (!$.NSWorkspace.sharedWorkspace.setIconForFileOptions(image, argv[1], 0))
        throw new Error('Could not set the icon of ' + argv[1])
}
JXA
