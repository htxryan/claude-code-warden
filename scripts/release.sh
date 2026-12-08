#!/bin/bash
# Build Warden.app signed with Developer ID, notarize and staple it, then pack
# it into dist/Warden.dmg and notarize and staple that too. Needs the
# certificate in a keychain, and an App Store Connect API key (WARDEN_NOTARY_KEY
# = the .p8 path, WARDEN_NOTARY_KEY_ID, WARDEN_NOTARY_ISSUER) or a notarytool
# keychain profile (WARDEN_NOTARY_PROFILE).
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
export WARDEN_SIGN_IDENTITY="${WARDEN_SIGN_IDENTITY:-Developer ID Application}"
if [ -n "${WARDEN_NOTARY_KEY:-}" ]; then
  creds=(--key "$WARDEN_NOTARY_KEY" --key-id "$WARDEN_NOTARY_KEY_ID" --issuer "$WARDEN_NOTARY_ISSUER")
else
  creds=(--keychain-profile "${WARDEN_NOTARY_PROFILE:-warden-notary}")
fi
app="$repo/dist/Warden.app"
dmg="$repo/dist/Warden.dmg"
zip="$repo/dist/Warden.app.zip"  # only to submit the app

"$repo/scripts/build-app.sh"
"$app/Contents/MacOS/Warden" --render "$repo/dist/render.png" "$repo/tests/fixtures/status.json" --window

ditto -c -k --keepParent "$app" "$zip"
xcrun notarytool submit "$zip" "${creds[@]}" --wait
rm -f "$zip"
xcrun stapler staple "$app"
spctl --assess --type execute -v "$app"

"$repo/scripts/build-dmg.sh"
xcrun notarytool submit "$dmg" "${creds[@]}" --wait
xcrun stapler staple "$dmg"
spctl --assess --type open --context context:primary-signature -v "$dmg"
echo "Signed and notarized: $dmg"
