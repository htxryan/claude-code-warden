#!/bin/bash
# Build Warden.app signed with Developer ID, notarize it, staple the ticket,
# and zip it to dist/Warden.app.zip. Needs the certificate in a keychain, and an
# App Store Connect API key (WARDEN_NOTARY_KEY = the .p8 path, WARDEN_NOTARY_KEY_ID,
# WARDEN_NOTARY_ISSUER) or a notarytool keychain profile (WARDEN_NOTARY_PROFILE).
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
if [ -n "${WARDEN_NOTARY_KEY:-}" ]; then
  creds=(--key "$WARDEN_NOTARY_KEY" --key-id "$WARDEN_NOTARY_KEY_ID" --issuer "$WARDEN_NOTARY_ISSUER")
else
  creds=(--keychain-profile "$profile")
fi
xcrun notarytool submit "$zip" "${creds[@]}" --wait
xcrun stapler staple "$app"
rm -f "$zip"
ditto -c -k --keepParent "$app" "$zip"
spctl --assess --type execute -v "$app"
echo "Signed and notarized: $zip"
