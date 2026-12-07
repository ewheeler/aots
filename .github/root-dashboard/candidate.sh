#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

# Build and test with an empty Docker config and without credentials supplied to Git or Docker.
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL GH_TOKEN GITHUB_TOKEN
unset GIT_AUTH_TOKEN GIT_AUTH_HEADER GIT_ASKPASS SSH_ASKPASS SSH_AUTH_SOCK
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
script_dir="$GITHUB_WORKSPACE/.github/root-dashboard"
source_url=https://github.com/unicef-drp/Ahead-of-the-Storm
git_url="$source_url.git"
[[ $SOURCE_COMMIT =~ ^[0-9a-f]{40}$ && $SOURCE_BRANCH =~ ^(main|aots-synthetic-[a-z0-9][a-z0-9-]{0,62})$ ]]

release_dir=$(mktemp -d "$RUNNER_TEMP/root-dashboard.XXXXXXXX")
export DOCKER_CONFIG="$release_dir/docker"
mkdir "$release_dir/bin" "$DOCKER_CONFIG"
builder="root-dashboard-$GITHUB_RUN_ID"
builder_created=''
container=''
cleanup() {
  local status=$?
  if [[ -n $container ]]; then docker rm -f "$container" >/dev/null || :; fi
  if [[ -n $builder_created ]]; then docker buildx rm "$builder" >/dev/null || :; fi
  if (( status != 0 )); then rm -rf -- "$release_dir"; fi
}
trap cleanup EXIT

# Do not initialize or consult the root submodule worktree. The public branch
# must still resolve to the reviewed gitlink, even between REST and Git reads.
checkout="$release_dir/source"
git init --quiet --template= "$checkout"
git -C "$checkout" -c http.followRedirects=false fetch --quiet --depth=1 --no-tags \
  "$git_url" "refs/heads/$SOURCE_BRANCH"
git -C "$checkout" -c advice.detachedHead=false checkout --quiet --detach FETCH_HEAD
head=$(git -C "$checkout" rev-parse HEAD)
status=$(git -C "$checkout" status --porcelain=v1 --untracked-files=all --ignored)
[[ $head == "$SOURCE_COMMIT" && -z $status ]] || {
  printf '%s\n' 'Build requires the exact clean checkout from the approved upstream branch.' >&2
  exit 1
}
input_sha256() { git -C "$checkout" show "HEAD:$1" | sha256sum | cut -d ' ' -f 1; }
dockerfile_sha256=$(input_sha256 Dockerfile.synthetic)
apk_lock_sha256=$(input_sha256 apk.synthetic.sha256)
python_lock_sha256=$(input_sha256 requirements.synthetic.txt)

cd "$release_dir"
download() {
  local filename=$1 url=$2 checksum=$3
  curl --disable --fail --silent --show-error --location --proto '=https' --max-time 120 "$url" --output "$filename"
  printf '%s  %s\n' "$checksum" "$filename" | sha256sum --check --status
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
export PATH="$release_dir/bin:$PATH"

docker buildx create --name "$builder" --driver docker-container \
  --driver-opt image=moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c \
  --buildkitd-flags '--debug=false' >/dev/null
builder_created=1
# An immutable Git build context lets BuildKit itself record the upstream
# material. Local VCS injection would describe the root workflow checkout.
BUILDX_GIT_INFO=0 docker buildx build --builder "$builder" --platform linux/amd64 \
  --sbom=generator=docker/buildkit-syft-scanner@sha256:873a7458c3c8ac8e32c7b796c10e1600b07b963d2aa000a72a2d97aaaa2d6315 \
  --provenance=mode=min,version=v0.2 --metadata-file build.json \
  --output "type=oci,tar=false,oci-artifact=false,compression=gzip,name=localhost/synthetic-dashboard:candidate,dest=$release_dir/image" \
  --file Dockerfile.synthetic "$git_url#$SOURCE_COMMIT"

digest=$(jq -er '."containerimage.digest"' build.json)
python3 "$script_dir/verify.py" archive image "$digest" "$SOURCE_COMMIT" image-ids | docker image load --quiet
read -r image_id platform_digest < image-ids
[[ $(docker image inspect --format '{{.Id}}' "$image_id") == "$image_id" ]]

# The isolated smoke uses a deliberately public, test-only credential, never a
# deployment password. The image receives no host data or network access.
mkdir auth
chmod 0755 auth
python3 - <<'PY' > auth/dashboard-auth
import ctypes

crypt = ctypes.CDLL("libcrypt.so.1").crypt
crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
crypt.restype = ctypes.c_char_p
hashed = crypt(b"synthetic-dashboard-authorization-canary", b"$2b$10$......................")
if not hashed or not hashed.startswith(b"$2b$10$"):
    raise SystemExit("bcrypt is unavailable for the synthetic smoke fixture")
print("synthetic:" + hashed.decode())
PY
chmod 0444 auth/dashboard-auth
container=$(docker create --pull never --platform linux/amd64 --network none --cap-drop ALL \
  --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 \
  --mount "type=bind,src=$release_dir/auth,dst=/run/secrets/aots,readonly" "$image_id")
docker start "$container" >/dev/null
if ! docker exec -i "$container" python - < "$script_dir/smoke.py" > smoke.json; then
  docker inspect --format 'smoke status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}' "$container" >&2
  exit 1
fi
# Allow the entrypoint time to forward nginx's bounded access outcomes. Do not print either log sink.
for ((i=0; i<10; i++)); do
  docker logs "$container" > container.log 2>&1
  if python3 "$script_dir/verify.py" privacy container.log >/dev/null 2>&1; then break; fi
  sleep 1
done
python3 "$script_dir/verify.py" privacy container.log
docker rm -f "$container" >/dev/null
container=''
rm -- container.log
docker buildx rm "$builder" >/dev/null
builder_created=''

printf '{}\n' > trivy.yaml
mkdir trivy-cache
trivy --config trivy.yaml --cache-dir trivy-cache image --download-db-only --disable-telemetry --no-progress
trivy --config trivy.yaml --cache-dir trivy-cache image --input "image@$digest" --platform linux/amd64 \
  --offline-scan --skip-db-update --scanners vuln --severity HIGH,CRITICAL --ignorefile /dev/null \
  --ignore-unfixed=false --exit-on-eol 1 --exit-code 1 --disable-telemetry --no-progress \
  --list-all-pkgs --format json --output vulnerabilities.json
python3 "$script_dir/verify.py" scan vulnerabilities.json trivy-cache/db/metadata.json "$image_id"

jq -cn --arg source "$source_url" --arg commit "$SOURCE_COMMIT" --arg branch "$SOURCE_BRANCH" \
  --arg root "$ROOT_COMMIT" --arg ref "$GITHUB_WORKFLOW_REF" --arg run "$GITHUB_RUN_ID" --arg digest "$digest" \
  --arg platform "$platform_digest" --arg config "$image_id" --argjson review "$RELEASE_REVIEW" \
  --arg dockerfile "$dockerfile_sha256" --arg apk "$apk_lock_sha256" --arg python "$python_lock_sha256" \
  --slurpfile smoke smoke.json --arg scan "$(sha256 vulnerabilities.json)" \
  --arg db "$(sha256 trivy-cache/db/trivy.db)" --slurpfile db_meta trivy-cache/db/metadata.json '
    {schema_version: "synthetic-dashboard-release-v1", source: $source, source_commit: $commit, source_branch: $branch,
     source_owner_id: 47798057, source_repository_id: 1081351235,
     image_digest: $digest, platform: "linux/amd64", platform_manifest_digest: $platform, image_config_digest: $config,
     build_input_sha256: {"Dockerfile.synthetic": $dockerfile, "apk.synthetic.sha256": $apk, "requirements.synthetic.txt": $python},
     review: $review, workflow: {ref: $ref, commit: $root, run_id: $run, run_attempt: 1},
     smoke: {network: "none", container_output_privacy: "passed", result: $smoke[0]},
     scan: {scanner: "Trivy v0.76.2", report_sha256: $scan, advisory_db_sha256: $db,
            advisory_db_updated_at: $db_meta[0].UpdatedAt, blocked_severities: ["HIGH", "CRITICAL"], includes_unfixed: true}}
  ' > release.json
printf 'release_sha256=%s\n' "$(sha256 release.json)" >> "$GITHUB_OUTPUT"
printf 'RELEASE_DIR=%s\n' "$release_dir" >> "$GITHUB_ENV"
