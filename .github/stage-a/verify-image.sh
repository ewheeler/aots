#!/usr/bin/env bash
set -euo pipefail

# stdout is the verified amd64 image config digest; Trivy must report this ID.
layout=$1
index_digest=$2
source_commit=$3
source_url=$4

blob() {
  local digest=$1 path checksum
  [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  path="$layout/blobs/sha256/${digest#sha256:}"
  checksum=$(sha256sum "$path") || return 1
  [[ ${checksum%% *} == "${digest#sha256:}" ]] || return 1
  printf '%s\n' "$path"
}

jq -e --arg digest "$index_digest" '
  (.manifests | length) == 1 and .manifests[0].digest == $digest and
  .manifests[0].mediaType == "application/vnd.oci.image.index.v1+json"
' "$layout/index.json" >/dev/null
index=$(blob "$index_digest")
jq -e '
  .mediaType == "application/vnd.oci.image.index.v1+json" and (.manifests | length) == 2 and
  all(.manifests[]; .mediaType == "application/vnd.oci.image.manifest.v1+json") and
  (.manifests[0].platform | .os == "linux" and .architecture == "amd64") and
  (.manifests[1].platform | .os == "unknown" and .architecture == "unknown") and
  .manifests[1].annotations["vnd.docker.reference.type"] == "attestation-manifest" and
  .manifests[1].annotations["vnd.docker.reference.digest"] == .manifests[0].digest
' "$index" >/dev/null
platform_digest=$(jq -er '.manifests[0].digest' "$index")
attestations_digest=$(jq -er '.manifests[1].digest' "$index")
platform=$(blob "$platform_digest")
attestations=$(blob "$attestations_digest")

statement() {
  local type=$1 digest path
  digest=$(jq -er --arg type "$type" '
    [.layers[] | select(.mediaType == "application/vnd.in-toto+json" and
                        .annotations["in-toto.io/predicate-type"] == $type)]
    | select(length == 1) | .[0].digest
  ' "$attestations") || return 1
  path=$(blob "$digest") || return 1
  jq -e --arg type "$type" --arg image "${platform_digest#sha256:}" '
    (._type == "https://in-toto.io/Statement/v0.1" or ._type == "https://in-toto.io/Statement/v1") and
    .predicateType == $type and (.subject | length) > 0 and
    all(.subject[]; .digest.sha256 == $image)
  ' "$path" >/dev/null || return 1
  printf '%s\n' "$path"
}

sbom=$(statement 'https://spdx.dev/Document')
jq -e '(.predicate.spdxVersion | startswith("SPDX-")) and
       (.predicate.packages | type == "array" and length > 0)' "$sbom" >/dev/null
provenance=$(statement 'https://slsa.dev/provenance/v0.2')
jq -e --arg commit "$source_commit" --arg source "$source_url" '
  .predicate.metadata["https://mobyproject.org/buildkit@v1#metadata"].vcs
  | .revision == $commit and (.source == $source or .source == ($source + ".git"))
' "$provenance" >/dev/null

config_digest=$(jq -er '.config.digest' "$platform")
blob "$config_digest" >/dev/null
printf '%s\n' "$config_digest"
