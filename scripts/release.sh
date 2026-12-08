#!/bin/bash
# Build Warden.app signed with Developer ID, notarize it, staple the ticket,
# and zip it to dist/Warden.app.zip. Needs the certificate in the keychain and
# a notarytool profile: xcrun notarytool store-credentials warden-notary
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
export WARDEN_SIGN_IDENTITY="${WARDEN_SIGN_IDENTITY:-Developer ID Application}"
profile="${WARDEN_NOTARY_PROFILE:-warden-notary}"
zip="$repo/dist/Warden.app.zip"

"$repo/scripts/build-app.sh"
app="$repo/dist/Warden.app"
"$app/Contents/MacOS/Warden" --render "$repo/dist/render.png" "$repo/tests/fixtures/status.json" --window

rm -f "$zip"
ditto -c -k --keepParent "$app" "$zip"
xcrun notarytool submit "$zip" --keychain-profile "$profile" --wait
xcrun stapler staple "$app"
rm -f "$zip"
ditto -c -k --keepParent "$app" "$zip"
spctl --assess --type execute -v "$app"
echo "Signed and notarized: $zip"
