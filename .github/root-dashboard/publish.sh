#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
script_dir="$GITHUB_WORKSPACE/.github/root-dashboard"
cd -- "$RELEASE_DIR"
export PATH="$RELEASE_DIR/bin:$PATH"
# Pass the GitHub read token only to its protection check, and keep the OIDC
# request token out of child environments while exchanging it through stdin.
export -n GH_TOKEN ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL

uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
[[ $AZURE_CLIENT_ID =~ $uuid && $AZURE_TENANT_ID =~ $uuid ]] || fail 'Invalid dashboard release identity settings.'
[[ $ACR_LOGIN_SERVER =~ ^[a-z0-9]{5,50}(-[a-z0-9]+)?\.azurecr\.io$ ]] || fail 'Invalid dashboard ACR login server.'
repo="$ACR_LOGIN_SERVER/synthetic-dashboard"
release_sha256=$(sha256 release.json)
scan_sha256=$(sha256 vulnerabilities.json)
digest=$(python3 "$script_dir/verify.py" evidence "$RELEASE_DIR" "$EXPECTED_RELEASE_SHA256")
review=$(jq -cerS '.review' release.json)
check_approved() {
  local current
  current=$(cd -- "$GITHUB_WORKSPACE" && GH_TOKEN=$GH_TOKEN python3 "$script_dir/check_release.py" approved) || return
  [[ $current == "$review" ]] || fail 'Current dashboard approval does not match the release evidence.'
}
check_approved

# Cloud bearer credentials are passed through stdin only.
# Entra validates the GitHub signature and exact dashboard federation subject.
https() { command curl --disable --fail --silent --show-error --globoff --proto '=https' --max-time 30 "$@"; }
[[ $ACTIONS_ID_TOKEN_REQUEST_URL =~ ^https://[a-zA-Z0-9.-]+\.actions\.githubusercontent\.com/ ]] ||
  fail 'Unexpected GitHub OIDC endpoint.'
assertion=$(printf 'Authorization: Bearer %s\n' "$ACTIONS_ID_TOKEN_REQUEST_TOKEN" |
  https --header @- --get --data-urlencode 'audience=api://AzureADTokenExchange' "$ACTIONS_ID_TOKEN_REQUEST_URL" |
  jq -er '.value | select(type == "string" and length > 0)') || fail 'GitHub dashboard OIDC request failed.'
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL
printf '%s' "$assertion" | python3 "$script_dir/verify.py" oidc
access_token=$(printf '%s' "$assertion" | https --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$AZURE_CLIENT_ID" --data-urlencode 'scope=https://containerregistry.azure.net/.default' \
  --data-urlencode 'client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer' \
  --data-urlencode client_assertion@- "https://login.microsoftonline.com/$AZURE_TENANT_ID/oauth2/v2.0/token" |
  jq -er '.access_token | select(type == "string" and length > 0)') || fail 'Entra refused the dashboard assertion.'
unset assertion
acr_token=$(printf '%s' "$access_token" | https --data-urlencode grant_type=access_token \
  --data-urlencode "service=$ACR_LOGIN_SERVER" --data-urlencode "tenant=$AZURE_TENANT_ID" \
  --data-urlencode access_token@- "https://$ACR_LOGIN_SERVER/oauth2/exchange" |
  jq -er '.refresh_token | select(type == "string" and length > 0)') || fail 'ACR refused the dashboard access token.'
unset access_token AZURE_CLIENT_ID AZURE_TENANT_ID

config="$RELEASE_DIR/docker/registry.json"
trap 'rm -f -- "$config"' EXIT
printf '{"auths":{}}\n' > "$config"
printf '%s' "$acr_token" | oras login --registry-config "$config" \
  --username 00000000-0000-0000-0000-000000000000 --password-stdin "$ACR_LOGIN_SERVER" >/dev/null
unset acr_token

verify_remote() {
  local reference=$1 expected=$2
  oras manifest fetch --output - --registry-config "$config" "$reference" > remote-manifest.json
  [[ sha256:$(sha256 remote-manifest.json) == "$expected" ]] || fail 'Registry manifest digest mismatch.'
}
verify_remote_blob() {
  local expected=$1 actual
  actual=$(oras blob fetch --output - --registry-config "$config" "$repo@$expected" | sha256sum | cut -d ' ' -f 1)
  [[ sha256:$actual == "$expected" ]] || fail 'Registry evidence blob digest mismatch.'
}

# The run-specific candidate tag and any incomplete evidence do not authorize use.
check_approved
oras cp --force --no-tty --from-oci-layout --to-registry-config "$config" \
  "image@$digest" "$repo:candidate-$GITHUB_RUN_ID" >/dev/null
verify_remote "$repo@$digest" "$digest"
check_approved
artifact_type=application/vnd.aots.synthetic-dashboard.release.v1
oras attach --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
  --artifact-type "$artifact_type" --export-manifest evidence-manifest.json \
  "$repo@$digest" release.json:application/json vulnerabilities.json:application/json >/dev/null
evidence_digest="sha256:$(sha256 evidence-manifest.json)"
verify_remote "$repo@$evidence_digest" "$evidence_digest"
python3 "$script_dir/verify.py" referrer remote-manifest.json "$digest" "sha256:$release_sha256" "sha256:$scan_sha256"
verify_remote_blob "sha256:$release_sha256"
verify_remote_blob "sha256:$scan_sha256"
oras discover --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
  --artifact-type "$artifact_type" --format json --depth 1 "$repo@$digest" |
  jq -e --arg evidence "$evidence_digest" 'any(.referrers[]; .digest == $evidence)' >/dev/null

check_approved
unset GH_TOKEN
release_tag="synthetic-$GITHUB_RUN_ID"
oras tag --registry-config "$config" "$repo@$digest" "$release_tag" >/dev/null
verify_remote "$repo:$release_tag" "$digest"
review_mode=$(jq -er '.mode' <<< "$review")
printf 'Dashboard image index: `%s`\n\nPrivate unsigned evidence: `%s`\n\nRoot: `%s`; upstream source: `%s` (`%s`). Review: `%s`. This releases an image only; it does not authorize deployment, ingress, or managed logging.\n' \
  "$digest" "$evidence_digest" "$ROOT_COMMIT" "$SOURCE_COMMIT" "$SOURCE_BRANCH" "$review_mode" >> "$GITHUB_STEP_SUMMARY"
