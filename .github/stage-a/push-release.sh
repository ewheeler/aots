#!/usr/bin/env bash
set -euo pipefail

fail() { printf '%s\n' "$1" >&2; exit 1; }

[[ $ACR_LOGIN_SERVER =~ ^[a-z0-9]{5,50}(-[a-z0-9]+)?\.azurecr\.io$ ]] || fail 'Invalid approved ACR login server.'
[[ ${#ACR_REPOSITORY} -le 128 &&
    $ACR_REPOSITORY =~ ^[a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*)*$ ]] || fail 'Invalid approved ACR repository.'
[[ $AZURE_TENANT_ID =~ ^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$ ]] || fail 'Invalid approved tenant.'

check_release="$GITHUB_WORKSPACE/.github/stage-a/check-release.sh"
cd "$RUNNER_TEMP/stage-a"
digest=$(jq -er '.image_digest | select(test("^sha256:[0-9a-f]{64}$"))' release.json)
commit=$(jq -er '.source_commit' release.json)
[[ $commit == "$GITHUB_SHA" ]] || fail 'The release manifest refers to a different commit.'
repo="$ACR_LOGIN_SERVER/$ACR_REPOSITORY"
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
release_sha256=$(sha256 release.json)
scan_sha256=$(sha256 vulnerabilities.json)
[[ $release_sha256 == "$EXPECTED_RELEASE_SHA256" && $scan_sha256 == "$EXPECTED_SCAN_SHA256" ]] ||
  fail 'Release manifest or scan report changed after the vulnerability gate.'

# Private unsigned in-toto statement. Its content address binds the approved
# workflow run and the two evidence files to the deployable image index.
jq -cn --arg name "$repo" --arg image "${digest#sha256:}" \
  --arg release "$release_sha256" --arg scan "$scan_sha256" \
  --arg ref "$GITHUB_WORKFLOW_REF" --arg run "$GITHUB_RUN_ID" '
    {
      _type: "https://in-toto.io/Statement/v1",
      subject: [{name: $name, digest: {sha256: $image}}],
      predicateType: "urn:aots:stage-a-release:v1",
      predicate: {
        workflow: {ref: $ref, run_id: $run},
        release_manifest: {sha256: $release},
        vulnerability_report: {sha256: $scan, blocked_severities: ["HIGH", "CRITICAL"]}
      }
    }
  ' > release-attestation.json
attestation_sha256=$(sha256 release-attestation.json)

# Use an isolated registry config and stdin so short-lived tokens never appear
# in process arguments, job outputs, the build context or the evidence.
auth_dir=$(mktemp -d)
trap 'rm -rf -- "$auth_dir"' EXIT
registry_config="$auth_dir/config.json"
access_token=$(az account get-access-token --tenant "$AZURE_TENANT_ID" \
  --scope https://containerregistry.azure.net/.default --query accessToken --output tsv --only-show-errors)
[[ -n $access_token ]] || fail 'No Entra token for the registry audience.'
printf '::add-mask::%s\n' "$access_token"
acr_token=$(printf '%s' "$access_token" | curl --fail --silent --show-error --proto '=https' --max-time 30 \
  --data-urlencode grant_type=access_token --data-urlencode "service=$ACR_LOGIN_SERVER" \
  --data-urlencode "tenant=$AZURE_TENANT_ID" --data-urlencode access_token@- \
  "https://$ACR_LOGIN_SERVER/oauth2/exchange" | jq -er '.refresh_token | select(type == "string" and length > 0)')
unset access_token
printf '::add-mask::%s\n' "$acr_token"
printf '%s' "$acr_token" | oras login --registry-config "$registry_config" \
  --username 00000000-0000-0000-0000-000000000000 --password-stdin "$ACR_LOGIN_SERVER"
unset acr_token

# Do not start registry writes if main drifted while waiting, building or authenticating.
bash "$check_release" approved
oras cp --no-tty --from-oci-layout --to-registry-config "$registry_config" \
  "image@$digest" "$repo:stage-a-$GITHUB_RUN_ID"
verify_remote() {
  local digest=$1
  oras manifest fetch --output - --registry-config "$registry_config" "$repo@$digest" > remote-manifest.json
  [[ sha256:$(sha256 remote-manifest.json) == "$digest" ]] || fail 'Registry manifest digest mismatch.'
}
verify_remote "$digest"
bash "$check_release" approved
unset GH_TOKEN

# An image without this exact evidence attachment is not a completed release.
oras attach --no-tty --distribution-spec v1.1-referrers-api --registry-config "$registry_config" \
  --artifact-type application/vnd.aots.stage-a.release.v1 --export-manifest evidence-manifest.json \
  "$repo@$digest" release.json:application/json vulnerabilities.json:application/json \
  release-attestation.json:application/vnd.in-toto+json
evidence_digest="sha256:$(sha256 evidence-manifest.json)"
verify_remote "$evidence_digest"
jq -e --arg image "$digest" --arg release "sha256:$release_sha256" --arg scan "sha256:$scan_sha256" \
  --arg attestation "sha256:$attestation_sha256" '
  .artifactType == "application/vnd.aots.stage-a.release.v1" and .subject.digest == $image and
  (.layers | length) == 3 and
  any(.layers[]; .annotations["org.opencontainers.image.title"] == "release.json" and .digest == $release) and
  any(.layers[]; .annotations["org.opencontainers.image.title"] == "vulnerabilities.json" and .digest == $scan) and
  any(.layers[]; .annotations["org.opencontainers.image.title"] == "release-attestation.json" and .digest == $attestation)
' remote-manifest.json >/dev/null
printf 'Image index digest: `%s`\n\nRelease evidence digest: `%s`\n\nRelease manifest SHA-256: `%s`\n' \
  "$digest" "$evidence_digest" "$release_sha256" >> "$GITHUB_STEP_SUMMARY"
