#!/bin/bash
# Pack dist/Warden.app into dist/Warden.dmg: the app beside a link to
# /Applications, so installing is a drag. Signs the dmg when
# WARDEN_SIGN_IDENTITY is set.
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
dmg="$repo/dist/Warden.dmg"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
cp -R "$repo/dist/Warden.app" "$stage/"
ln -s /Applications "$stage/Applications"
rm -f "$dmg"
hdiutil create -quiet -volname Warden -srcfolder "$stage" -fs HFS+ -format UDZO -ov "$dmg"
if [ -n "${WARDEN_SIGN_IDENTITY:-}" ]; then
  codesign --force --timestamp --sign "$WARDEN_SIGN_IDENTITY" "$dmg"
fi
echo "Built $dmg"
