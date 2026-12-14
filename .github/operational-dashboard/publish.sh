#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
script_dir="$GITHUB_WORKSPACE/.github/operational-dashboard"
# Keep the GitHub API token and OIDC request credentials out of every child
# process except the gate's explicitly scoped GitHub API environment.
export -n GH_TOKEN ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL
unset GITHUB_TOKEN DOCKER_AUTH_CONFIG GIT_AUTH_TOKEN GIT_AUTH_HEADER
cd -- "$RELEASE_DIR"
export PATH="$RELEASE_DIR/bin:$PATH"
export DOCKER_CONFIG="$RELEASE_DIR/docker"

uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
[[ $AZURE_CLIENT_ID =~ $uuid && $AZURE_TENANT_ID =~ $uuid ]] || fail 'Invalid operational release identity settings.'
[[ $ACR_LOGIN_SERVER =~ ^[a-z0-9]{5,50}(-[a-z0-9]+)?\.azurecr\.io$ ]] || fail 'Invalid operational ACR login server.'
python3 "$script_dir/verify.py" evidence "$RELEASE_DIR" "$EXPECTED_RELEASE_SHA256"
review=$(jq -cerS '.review' release.json)
check_approved() {
  local current
  current=$(cd -- "$GITHUB_WORKSPACE" && GH_TOKEN=$GH_TOKEN python3 "$script_dir/check_release.py" approved) || return
  [[ $current == "$review" ]] || fail 'Current independent approval does not match the operational release evidence.'
}
check_approved

# The protected job's Entra federation must require the operational release's
# exact custom GitHub subject. Keep every bearer credential out of argv, trace
# output and temporary files, other than ORAS's private registry config.
https() { command curl --disable --fail --silent --show-error --globoff --proto '=https' --max-time 30 "$@"; }
oidc_url='^https://[a-zA-Z0-9.-]+\.actions\.githubusercontent\.com/[A-Za-z0-9_./?&=%-]+$'
bearer='^[A-Za-z0-9._~+/=-]+$'
[[ $ACTIONS_ID_TOKEN_REQUEST_URL =~ $oidc_url && $ACTIONS_ID_TOKEN_REQUEST_TOKEN =~ $bearer ]] ||
  fail 'Unexpected GitHub OIDC request credentials.'
assertion=$(
  printf 'url = "%s"\nheader = "Authorization: Bearer %s"\n' "$ACTIONS_ID_TOKEN_REQUEST_URL" "$ACTIONS_ID_TOKEN_REQUEST_TOKEN" |
    https --config - --get --data-urlencode 'audience=api://AzureADTokenExchange' 2>/dev/null |
    jq -er '.value | select(type == "string" and length > 0)'
) || fail 'GitHub operational OIDC request failed.'
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL
printf '%s' "$assertion" | python3 "$script_dir/verify.py" oidc
access_token=$(printf '%s' "$assertion" | https --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$AZURE_CLIENT_ID" --data-urlencode 'scope=https://containerregistry.azure.net/.default' \
  --data-urlencode 'client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer' \
  --data-urlencode client_assertion@- "https://login.microsoftonline.com/$AZURE_TENANT_ID/oauth2/v2.0/token" |
  jq -er '.access_token | select(type == "string" and length > 0)') || fail 'Entra refused the operational release assertion.'
unset assertion
acr_token=$(printf '%s' "$access_token" | https --data-urlencode grant_type=access_token \
  --data-urlencode "service=$ACR_LOGIN_SERVER" --data-urlencode "tenant=$AZURE_TENANT_ID" \
  --data-urlencode access_token@- "https://$ACR_LOGIN_SERVER/oauth2/exchange" |
  jq -er '.refresh_token | select(type == "string" and length > 0)') || fail 'ACR refused the operational release access token.'
unset access_token AZURE_CLIENT_ID AZURE_TENANT_ID

config=$(mktemp "$RELEASE_DIR/docker/registry.XXXXXXXX")
trap 'rm -f -- "$config"' EXIT
printf '{"auths":{}}\n' > "$config"
printf '%s' "$acr_token" | oras login --registry-config "$config" \
  --username 00000000-0000-0000-0000-000000000000 --password-stdin "$ACR_LOGIN_SERVER" >/dev/null
unset acr_token

verify_manifest() {
  local reference=$1 digest=$2
  oras manifest fetch --output - --registry-config "$config" "$reference" > remote-manifest.json
  [[ sha256:$(sha256 remote-manifest.json) == "$digest" ]] || fail 'Registry operational manifest digest mismatch.'
}
verify_blob() {
  local repository=$1 digest=$2 actual
  actual=$(oras blob fetch --output - --registry-config "$config" "$repository@$digest" | sha256sum | cut -d ' ' -f 1)
  [[ sha256:$actual == "$digest" ]] || fail 'Registry operational evidence blob digest mismatch.'
}
image_field() { jq -er --arg name "$1" --arg field "$2" '.images[$name][$field]' release.json; }
repository() {
  case $1 in
    gateway) printf '%s/operational-dashboard-gateway' "$ACR_LOGIN_SERVER" ;;
    dashboard) printf '%s/operational-dashboard-app' "$ACR_LOGIN_SERVER" ;;
    *) return 1 ;;
  esac
}

# A candidate tag is only transport, not a release marker. An interruption
# must never expose a promoted partial pair or authorize deployment.
artifact_type=application/vnd.aots.operational-dashboard.release.v1
for name in gateway dashboard; do
  repo=$(repository "$name")
  digest=$(image_field "$name" index_digest)
  check_approved
  oras cp --force --no-tty --from-oci-layout --to-registry-config "$config" \
    "$name@$digest" "$repo:candidate-$GITHUB_RUN_ID" >/dev/null
  verify_manifest "$repo@$digest" "$digest"
done
for name in gateway dashboard; do
  repo=$(repository "$name")
  digest=$(image_field "$name" index_digest)
  check_approved
  oras attach --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
    --artifact-type "$artifact_type" --export-manifest "$name-evidence-manifest.json" \
    "$repo@$digest" release.json:application/json "$name-trivy.json:application/json" >/dev/null
done

for name in gateway dashboard; do
  repo=$(repository "$name")
  digest=$(image_field "$name" index_digest)
  verify_manifest "$repo:candidate-$GITHUB_RUN_ID" "$digest"
  verify_manifest "$repo@$digest" "$digest"
  for field in platform_manifest_digest attestation_manifest_digest; do
    child=$(image_field "$name" "$field")
    verify_manifest "$repo@$child" "$child"
  done
  for field in image_config_digest attestation_config_digest provenance_digest sbom_digest; do
    verify_blob "$repo" "$(image_field "$name" "$field")"
  done
  evidence_digest="sha256:$(sha256 "$name-evidence-manifest.json")"
  verify_manifest "$repo@$evidence_digest" "$evidence_digest"
  python3 "$script_dir/verify.py" referrer "$RELEASE_DIR" remote-manifest.json "$name"
  verify_blob "$repo" "sha256:$EXPECTED_RELEASE_SHA256"
  verify_blob "$repo" "sha256:$(image_field "$name" scan_sha256)"
  oras discover --no-tty --distribution-spec v1.1-referrers-api --registry-config "$config" \
    --artifact-type "$artifact_type" --format json --depth 1 "$repo@$digest" |
    jq -e --arg evidence "$evidence_digest" 'any(.referrers[]; .digest == $evidence)' >/dev/null
done
check_approved
unset GH_TOKEN

{
  printf 'Operational dashboard image release (no deployment authorized)\n\n'
  for name in gateway dashboard; do
    repo=$(repository "$name")
    printf -- '- %s: `%s@%s`; paired release evidence: `sha256:%s`\n' \
      "$name" "${repo#*/}" "$(image_field "$name" index_digest)" "$(sha256 "$name-evidence-manifest.json")"
  done
  printf '\nRelease SHA-256: `%s`\n\nRoot: `%s`; upstream: `%s`; independently reviewed.\n' \
    "$EXPECTED_RELEASE_SHA256" "$ROOT_COMMIT" "$SOURCE_COMMIT"
} >> "$GITHUB_STEP_SUMMARY"
