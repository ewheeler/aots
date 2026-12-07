#!/usr/bin/env bash
set -euo pipefail

verify="$GITHUB_WORKSPACE/.github/root-forecast/verify.py"
source_url=$(python3 "$GITHUB_WORKSPACE/.github/root-forecast/gate.py" checkout "$RELEASE_DIR/source")

cd "$RELEASE_DIR"
builder="synthetic-forecast-$GITHUB_RUN_ID"
container=''
cleanup() {
  if [[ -n $container ]]; then
    docker rm -f "$container" >/dev/null || true
  fi
  docker buildx rm "$builder" >/dev/null || true
}
trap cleanup EXIT

docker buildx create --name "$builder" --driver docker-container \
  --driver-opt image=moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c \
  --buildkitd-flags '--debug=false' >/dev/null
# Use BuildKit's exact remote Git material, not client metadata from the root workflow checkout.
BUILDX_GIT_INFO=0 docker buildx build --builder "$builder" --platform linux/amd64 \
  --build-arg SOURCE_DATE_EPOCH=0 \
  --sbom=generator=docker/buildkit-syft-scanner@sha256:873a7458c3c8ac8e32c7b796c10e1600b07b963d2aa000a72a2d97aaaa2d6315 \
  --provenance=mode=min,version=v0.2 --metadata-file build.json \
  --output "type=oci,tar=false,oci-artifact=false,compression=gzip,rewrite-timestamp=true,name=localhost/synthetic-forecast:candidate,dest=$RELEASE_DIR/image" \
  --file Dockerfile.synthetic "$source_url#$EXPECTED_SOURCE_COMMIT"

digest=$(jq -er '."containerimage.digest"' build.json)
python3 "$verify" docker-archive image "$digest" "$EXPECTED_SOURCE_COMMIT" image-ids | docker image load --quiet
read -r image_id platform_digest provenance_digest < image-ids
[[ $(docker image inspect --format '{{.Id}}' "$image_id") == "$image_id" ]]

# Exercise the exact verified platform image with its real entrypoint and default user.
# No host input, bind mounts, environment exports, registry pulls, or network.
container=$(docker create --pull never --platform linux/amd64 --network none --cap-drop ALL \
  --security-opt no-new-privileges "$image_id" --output-dir /tmp)
docker start --attach "$container" > smoke.log
[[ $(docker inspect --format '{{.State.ExitCode}}' "$container") == 0 ]]
run_dir=$(python3 "$verify" smoke-run-id smoke.log)
mkdir smoke
docker cp "$container:/tmp/$run_dir/." smoke
python3 "$verify" smoke smoke.log smoke > smoke.json

# An empty cache and explicit empty config eliminate implicit ignores and stale DB reuse.
printf '{}\n' > trivy.yaml
mkdir trivy-cache
trivy --config trivy.yaml --cache-dir trivy-cache image --download-db-only --disable-telemetry --no-progress
trivy --config trivy.yaml --cache-dir trivy-cache image --input "image@$digest" --platform linux/amd64 \
  --offline-scan --skip-db-update --scanners vuln --severity HIGH,CRITICAL --ignorefile /dev/null \
  --ignore-unfixed=false --exit-on-eol 1 --exit-code 1 --disable-telemetry --no-progress \
  --list-all-pkgs --format json --output vulnerabilities.json
python3 "$verify" scan vulnerabilities.json trivy-cache/db/metadata.json "$image_id"

python3 "$verify" record "$digest" "$image_id" "$platform_digest" "$provenance_digest" > release.json
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
printf 'release_sha256=%s\nscan_sha256=%s\n' "$(sha256 release.json)" "$(sha256 vulnerabilities.json)" >> "$GITHUB_OUTPUT"
