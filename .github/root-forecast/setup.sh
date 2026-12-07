#!/usr/bin/env bash
set -euo pipefail
umask 077

stage_dir=$(mktemp -d "$RUNNER_TEMP/synthetic-forecast.XXXXXXXX")
source_dir="$stage_dir/source"
source_url=https://github.com/unicef-drp/TC-ECMWF-Forecast-Pipeline.git
git init --quiet "$source_dir"
git -C "$source_dir" remote add origin "$source_url"
GIT_TERMINAL_PROMPT=0 git -C "$source_dir" -c credential.helper= fetch --no-tags --depth=1 origin \
  "refs/heads/$EXPECTED_SOURCE_BRANCH:refs/remotes/origin/$EXPECTED_SOURCE_BRANCH"
[[ $(git -C "$source_dir" rev-parse "refs/remotes/origin/$EXPECTED_SOURCE_BRANCH") == "$EXPECTED_SOURCE_COMMIT" ]]
git -C "$source_dir" -c core.hooksPath=/dev/null checkout --quiet --detach "$EXPECTED_SOURCE_COMMIT"

cd "$stage_dir"
mkdir bin
curl --disable --fail --silent --show-error --location --proto '=https' --max-time 120 \
  https://github.com/docker/buildx/releases/download/v0.39.1/buildx-v0.39.1.linux-amd64 --output buildx
printf '%s  %s\n' 903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4 buildx \
  | sha256sum --check --status
install -D -m 755 buildx "$stage_dir/docker/cli-plugins/docker-buildx"
install_tool() {
  local tool=$1 url=$2 checksum=$3
  curl --disable --fail --silent --show-error --location --proto '=https' --max-time 120 \
    "$url" --output "$tool.tar.gz"
  printf '%s  %s\n' "$checksum" "$tool.tar.gz" | sha256sum --check --status
  tar -xzf "$tool.tar.gz" -C bin -- "$tool"
}
install_tool oras \
  https://github.com/oras-project/oras/releases/download/v1.4.0/oras_1.4.0_linux_amd64.tar.gz \
  d8e1dce2fd8ce996f1d901845b688eb0cf505a6082897606f053825bb47935d1
install_tool trivy \
  https://github.com/aquasecurity/trivy/releases/download/v0.76.2/trivy_0.76.2_Linux-64bit.tar.gz \
  bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf
printf '%s\n' "$stage_dir/bin" >> "$GITHUB_PATH"
printf 'RELEASE_DIR=%s\nDOCKER_CONFIG=%s\n' "$stage_dir" "$stage_dir/docker" >> "$GITHUB_ENV"
