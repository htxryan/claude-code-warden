#!/bin/bash
# Build Warden.app (universal: Apple silicon and Intel) into dist/.
#   scripts/build-app.sh            build
#   scripts/build-app.sh --install  build, copy to ~/Applications, start at login
#   scripts/build-app.sh --uninstall
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
label="io.github.htxryan.warden.app"
plist="$HOME/Library/LaunchAgents/$label.plist"
installed="$HOME/Applications/Warden.app"
domain="gui/$(id -u)"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "$domain/$label" 2>/dev/null || true
  rm -rf "$installed" "$plist"
  echo "Removed $installed"
  exit 0
fi

app="$repo/dist/Warden.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources/rc"
for arch in arm64 x86_64; do
  swiftc -O -swift-version 5 -parse-as-library -target "$arch-apple-macos14" \
    "$repo/app/WardenBar.swift" -o "$repo/dist/Warden-$arch"
done
lipo -create "$repo/dist/Warden-arm64" "$repo/dist/Warden-x86_64" -output "$app/Contents/MacOS/Warden"
rm "$repo/dist/Warden-arm64" "$repo/dist/Warden-x86_64"
cp "$repo/app/Info.plist" "$app/Contents/Info.plist"
cp "$repo/warden.py" "$app/Contents/Resources/"
cp "$repo/rc/claude-rc-start.sh" "$app/Contents/Resources/rc/"
# WARDEN_SIGN_IDENTITY (a Developer ID Application certificate) signs for
# distribution; without it the app is ad-hoc signed for this Mac.
if [ -n "${WARDEN_SIGN_IDENTITY:-}" ]; then
  codesign --force --options runtime --timestamp --sign "$WARDEN_SIGN_IDENTITY" "$app"
else
  codesign --force --sign - "$app" >/dev/null
fi
echo "Built $app"

[ "${1:-}" = "--install" ] || exit 0
launchctl bootout "$domain/$label" 2>/dev/null || true
mkdir -p "$HOME/Applications"
rm -rf "$installed"
cp -R "$app" "$installed"
cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
    <key>ProgramArguments</key><array><string>$installed/Contents/MacOS/Warden</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
    <key>ProcessType</key><string>Interactive</string>
</dict>
</plist>
PLIST
launchctl bootstrap "$domain" "$plist"
echo "Installed $installed; starts at login"
