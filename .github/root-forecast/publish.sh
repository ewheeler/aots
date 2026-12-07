#!/usr/bin/env bash
# Never trace requests or command substitutions that handle credentials.
set +x
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
gate="$GITHUB_WORKSPACE/.github/root-forecast/gate.py"
verify="$GITHUB_WORKSPACE/.github/root-forecast/verify.py"
uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
[[ $AZURE_CLIENT_ID =~ $uuid && $AZURE_TENANT_ID =~ $uuid ]] || fail 'Invalid forecast release identity secrets.'

cd "$RELEASE_DIR"
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
digest=$(python3 "$verify" publish)
repo="$ACR_LOGIN_SERVER/synthetic-forecast"
review=$(jq -cerS '.review' release.json)
check_approved() {
  local current
  current=$(cd "$GITHUB_WORKSPACE" && python3 "$gate" approved)
  [[ $current == "$review" ]] || fail 'The current approval differs from the approval in the release evidence.'
}
check_approved

# Exchange OIDC directly: no token is passed via argv or logged. Entra, not
# local JWT parsing, verifies the signature and the exact federated subject.
https() {
  command curl --disable --fail --silent --show-error --globoff --proto '=https' --max-time 30 "$@"
}
[[ $ACTIONS_ID_TOKEN_REQUEST_URL =~ ^https://[a-zA-Z0-9.-]+\.actions\.githubusercontent\.com/ ]] ||
  fail 'Unexpected GitHub OIDC request endpoint.'
assertion=$(printf 'Authorization: Bearer %s\n' "$ACTIONS_ID_TOKEN_REQUEST_TOKEN" |
  https --header @- "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=api%3A%2F%2FAzureADTokenExchange" |
  jq -er '.value | select(type == "string" and length > 0)') || fail 'GitHub OIDC token request failed.'
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL
printf '%s' "$assertion" | python3 "$gate" oidc
access_token=$(printf '%s' "$assertion" | https --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$AZURE_CLIENT_ID" --data-urlencode 'scope=https://containerregistry.azure.net/.default' \
  --data-urlencode 'client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer' \
  --data-urlencode client_assertion@- "https://login.microsoftonline.com/$AZURE_TENANT_ID/oauth2/v2.0/token" |
  jq -er '.access_token | select(type == "string" and length > 0)') || fail 'Entra refused the forecast release identity.'
unset assertion
acr_token=$(printf '%s' "$access_token" | https --data-urlencode grant_type=access_token \
  --data-urlencode "service=$ACR_LOGIN_SERVER" --data-urlencode "tenant=$AZURE_TENANT_ID" \
  --data-urlencode access_token@- "https://$ACR_LOGIN_SERVER/oauth2/exchange" |
  jq -er '.refresh_token | select(type == "string" and length > 0)') || fail 'Forecast ACR refused the Entra access token.'
unset access_token

auth_dir=$(mktemp -d "$RELEASE_DIR/acr.XXXXXXXX")
trap 'rm -rf -- "$auth_dir"' EXIT
config="$auth_dir/config.json"
printf '%s' "$acr_token" | oras login --registry-config "$config" \
  --username 00000000-0000-0000-0000-000000000000 --password-stdin "$ACR_LOGIN_SERVER"
unset acr_token

# Nothing under the run-scoped candidate tag is released unless the exact
# evidence is verified and discoverable, then the final tag is created.
check_approved
oras cp --force --no-tty --from-oci-layout --to-registry-config "$config" \
  "image@$digest" "$repo:candidate-$GITHUB_RUN_ID"
verify_remote() {
  local reference=$1 expected=$2
  oras manifest fetch --output - --registry-config "$config" "$reference" > remote-manifest.json
  [[ sha256:$(sha256 remote-manifest.json) == "$expected" ]] || fail 'Registry manifest digest mismatch.'
}
verify_remote "$repo@$digest" "$digest"
check_approved

artifact_type=$(python3 "$verify" artifact-type)
oras attach --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
  --artifact-type "$artifact_type" --export-manifest evidence-manifest.json \
  "$repo@$digest" release.json:application/json vulnerabilities.json:application/json

evidence_digest="sha256:$(sha256 evidence-manifest.json)"
verify_remote "$repo@$evidence_digest" "$evidence_digest"
python3 "$verify" attachment remote-manifest.json "$digest" "$EXPECTED_RELEASE_SHA256" "$EXPECTED_SCAN_SHA256"
oras discover --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
  --artifact-type "$artifact_type" --format json --depth 1 "$repo@$digest" |
  jq -e --arg evidence "$evidence_digest" 'any(.referrers[]; .digest == $evidence)' >/dev/null

check_approved
unset GH_TOKEN
release_tag="synthetic-$GITHUB_RUN_ID"
oras tag --registry-config "$config" "$repo@$digest" "$release_tag"
verify_remote "$repo:$release_tag" "$digest"
review_mode=$(jq -er '.mode' <<< "$review")
printf 'Forecast image index: `%s`\n\nPrivate unsigned evidence: `%s`\n\nReview: `%s`.\n' \
  "$digest" "$evidence_digest" "$review_mode" >> "$GITHUB_STEP_SUMMARY"
