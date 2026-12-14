#!/usr/bin/env bash
set +x
set -euo pipefail
shopt -s inherit_errexit
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
script_dir="$GITHUB_WORKSPACE/.github/operational-dashboard"

# Neither reviewed Git source is private. Do not supply Git, Azure or registry
# credentials to the build tools, scanner, or the two smoke containers.
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL GH_TOKEN GITHUB_TOKEN
unset GIT_AUTH_TOKEN GIT_AUTH_HEADER GIT_ASKPASS SSH_ASKPASS SSH_AUTH_SOCK
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_AUTH_CONFIG BUILDKIT_HOST BUILDX_CONFIG
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
[[ $ROOT_COMMIT =~ ^[0-9a-f]{40}$ && $SOURCE_COMMIT =~ ^[0-9a-f]{40}$ && $GITHUB_RUN_ID =~ ^[1-9][0-9]*$ ]] ||
  fail 'Invalid operational release revisions or run ID.'
[[ $(git -C "$GITHUB_WORKSPACE" rev-parse HEAD) == "$ROOT_COMMIT" &&
   $(git -C "$GITHUB_WORKSPACE" ls-tree "$ROOT_COMMIT" -- Ahead-of-the-Storm) == "160000 commit $SOURCE_COMMIT"$'\t'Ahead-of-the-Storm ]] ||
  fail 'The local workflow checkout does not have the reviewed root commit and gitlink.'

release_dir=$(mktemp -d "$RUNNER_TEMP/operational-dashboard.XXXXXXXX")
export DOCKER_CONFIG="$release_dir/docker"
mkdir "$release_dir/bin" "$DOCKER_CONFIG"
export PATH="$release_dir/bin:$PATH"
builder="operational-dashboard-$GITHUB_RUN_ID"
builder_created='' dash_container='' gateway_container='' done_candidate=''
gateway_tag="localhost/aots-operational-gateway:smoke-$GITHUB_RUN_ID"
dashboard_tag="localhost/aots-operational-dashboard:smoke-$GITHUB_RUN_ID"
cleanup() {
  [[ -z $gateway_container ]] || docker rm -f -v "$gateway_container" >/dev/null 2>&1 || true
  [[ -z $dash_container ]] || docker rm -f -v "$dash_container" >/dev/null 2>&1 || true
  docker image rm "$gateway_tag" "$dashboard_tag" >/dev/null 2>&1 || true
  [[ -z $builder_created ]] || docker buildx rm "$builder" >/dev/null 2>&1 || true
  if [[ -z $done_candidate ]]; then rm -rf -- "$release_dir"; fi
}
trap cleanup EXIT
cd -- "$release_dir"

download() {
  local target=$1 url=$2 expected=$3
  curl --disable --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --max-time 120 \
    --output "$target" "$url"
  [[ $(sha256 "$target") == "$expected" ]] || fail 'Operational release tool checksum mismatch.'
}
download buildx https://github.com/docker/buildx/releases/download/v0.39.1/buildx-v0.39.1.linux-amd64 \
  903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4
install -D -m 755 buildx "$DOCKER_CONFIG/cli-plugins/docker-buildx"
download oras.tar.gz https://github.com/oras-project/oras/releases/download/v1.4.0/oras_1.4.0_linux_amd64.tar.gz \
  d8e1dce2fd8ce996f1d901845b688eb0cf505a6082897606f053825bb47935d1
tar -xzf oras.tar.gz -C bin -- oras
download trivy.tar.gz https://github.com/aquasecurity/trivy/releases/download/v0.76.2/trivy_0.76.2_Linux-64bit.tar.gz \
  bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf
tar -xzf trivy.tar.gz -C bin -- trivy

# Git independently confirms the same current upstream main and supplies the
# hashed lock/Dockerfile bytes. BuildKit still fetches both full commit IDs itself.
git init --quiet --template= upstream
git -C upstream -c http.followRedirects=false -c fetch.recurseSubmodules=false fetch --quiet --depth=1 --no-tags \
  https://github.com/unicef-drp/Ahead-of-the-Storm.git refs/heads/main
[[ $(git -C upstream rev-parse FETCH_HEAD) == "$SOURCE_COMMIT" ]] || fail 'Public upstream main moved after review.'

docker buildx create --name "$builder" --driver docker-container \
  --driver-opt image=moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c \
  --buildkitd-flags '--debug=false' >/dev/null
builder_created=1
for name in gateway dashboard; do
  context=$(python3 "$script_dir/verify.py" context "$name")
  dockerfile=Dockerfile
  if [[ $name == dashboard ]]; then dockerfile=Dockerfile.azure; fi
  # BuildKit v0.35.1's own Git URL parser honors submodules=false. Do not
  # substitute a local source or let Buildx rewrite the query as an input.
  BUILDX_GIT_INFO=0 BUILDX_GIT_LABELS=0 BUILDX_SEND_GIT_QUERY_AS_INPUT=0 \
    docker buildx build --builder "$builder" --platform linux/amd64 \
    --sbom=generator=docker/buildkit-syft-scanner@sha256:873a7458c3c8ac8e32c7b796c10e1600b07b963d2aa000a72a2d97aaaa2d6315 \
    --provenance=mode=min,version=v0.2 --metadata-file "$name-build.json" \
    --output "type=oci,tar=false,oci-artifact=false,compression=gzip,name=localhost/operational-$name:candidate,dest=$release_dir/$name" \
    --file "$dockerfile" "$context"
done
docker buildx rm "$builder" >/dev/null
builder_created=''

load_image() {
  local name=$1 tag=$2 digest
  digest=$(jq -er '."containerimage.digest"' "$name-build.json")
  python3 "$script_dir/verify.py" archive "$name" "$digest" "$name" "$tag" "$name-runtime.json" | docker image load --quiet >&2
  docker image inspect --format '{{json .}}' "$tag" | python3 "$script_dir/verify.py" daemon "$name-runtime.json" "$tag"
}
gateway_id=$(load_image gateway "$gateway_tag")
dashboard_id=$(load_image dashboard "$dashboard_tag")

# The only bind mount is generated scratch data, never a checkout, credential
# store or a real dataset. The gateway joins the no-network dashboard's
# namespace to exercise the sidecar's actual localhost:8000 contract.
mkdir fixtures
chmod 0755 fixtures
runtime=(--pull never --platform linux/amd64 --security-opt=no-new-privileges)
fixtures="type=bind,src=$release_dir/fixtures,dst=/aots-fixtures"
docker run --rm -i "${runtime[@]}" --network none --cap-drop ALL --mount "$fixtures" \
  --entrypoint /opt/aots-venv/bin/python "$dashboard_id" - fixture < "$script_dir/smoke.py"
python3 "$script_dir/smoke.py" credential > smoke-gateway.env
dash_container=$(docker create "${runtime[@]}" --network none --cap-drop NET_RAW \
  --env SPCS_RUN=false --env IMPACT_DATA_STORE=LOCAL --env ROOT_DATA_DIR=/aots-fixtures --env VIEWS_DIR=views \
  --env SNOWFLAKE_ACCOUNT= --env SNOWFLAKE_USER= --env SNOWFLAKE_PASSWORD= --env SNOWFLAKE_WAREHOUSE= \
  --env ADLS_ACCOUNT_URL= --env ADLS_SAS_TOKEN= --env MAPBOX_ACCESS_TOKEN= --env PYTHONUNBUFFERED=1 \
  --mount "$fixtures,readonly" "$dashboard_id")
docker start "$dash_container" >/dev/null
gateway_container=$(docker create "${runtime[@]}" --network "container:$dash_container" --cap-drop ALL \
  --env-file smoke-gateway.env "$gateway_id")
rm -- smoke-gateway.env
docker start "$gateway_container" >/dev/null
if ! docker exec -i "$dash_container" /opt/aots-venv/bin/python - probe < "$script_dir/smoke.py"; then
  fail 'Operational dashboard end-to-end offline smoke failed; raw output withheld.'
fi
# Stop both services before taking their final bounded privacy evidence. Raw
# logs never leave this runner or appear in the GitHub step output.
docker stop -t 8 "$gateway_container" "$dash_container" >/dev/null
docker logs "$gateway_container" > gateway.log 2>&1
docker logs "$dash_container" > dashboard.log 2>&1
python3 "$script_dir/smoke.py" privacy gateway.log dashboard.log > smoke.json
rm -- gateway.log dashboard.log
docker rm -v "$gateway_container" "$dash_container" >/dev/null
gateway_container='' dash_container=''
docker image rm "$gateway_tag" "$dashboard_tag" >/dev/null

# Empty cache and config; no project ignores. Bind the scanner findings to
# each verified config + filesystem and retain the database revision used.
printf '{}\n' > trivy.yaml
mkdir trivy-cache
trivy_opts=(--config trivy.yaml --cache-dir trivy-cache image --disable-telemetry --skip-version-check --no-progress)
trivy "${trivy_opts[@]}" --download-db-only
for name in gateway dashboard; do
  digest=$(jq -er '."containerimage.digest"' "$name-build.json")
  trivy "${trivy_opts[@]}" --input "$name@$digest" --platform linux/amd64 \
    --offline-scan --skip-db-update --skip-java-db-update --scanners vuln --detection-priority comprehensive \
    --severity HIGH,CRITICAL --ignorefile /dev/null --ignore-unfixed=false --exit-on-eol 1 --exit-code 1 \
    --list-all-pkgs --format json --output "$name-trivy.json"
done
python3 "$script_dir/verify.py" record "$release_dir" > release.json
printf 'RELEASE_DIR=%s\n' "$release_dir" >> "$GITHUB_ENV"
printf 'release_sha256=%s\n' "$(sha256 release.json)" >> "$GITHUB_OUTPUT"
done_candidate=1
