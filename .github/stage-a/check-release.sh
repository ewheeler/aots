#!/usr/bin/env bash
set -euo pipefail

# Temporary synthetic-pilot waiver: the owner may release without a second
# reviewer. Restore independent approval after deployment correctness is confirmed.
fail() { printf '%s\n' "$1" >&2; exit 1; }

[[ $# == 1 && ( $1 == preflight || $1 == approved ) ]] || fail 'Invalid release check mode.'
[[ $GITHUB_EVENT_NAME == workflow_dispatch && $GITHUB_REF == refs/heads/main &&
    $GITHUB_RUN_ATTEMPT == 1 && $GITHUB_ACTOR_ID == 15692 &&
    $GITHUB_SHA =~ ^[0-9a-f]{40}$ && $EXPECTED_COMMIT == "$GITHUB_SHA" ]] ||
  fail 'Dispatch a fresh run from main with its exact commit SHA as the authorized pilot owner.'
[[ $CONFIG_VERSION =~ ^[a-z0-9][a-z0-9._-]{0,63}$ ]] || fail 'Invalid configuration version.'

api() { gh api --method GET -H 'X-GitHub-Api-Version: 2022-11-28' "repos/$GITHUB_REPOSITORY/$1"; }

environment=$(api 'environments/stage-a-release')
jq -e '
  .name == "stage-a-release" and .can_admins_bypass == false and
  .deployment_branch_policy.custom_branch_policies == true and
  .deployment_branch_policy.protected_branches == false
' <<< "$environment" >/dev/null || fail 'The release environment lacks the required main-only policy or permits admin bypass.'

api 'environments/stage-a-release/deployment-branch-policies' | jq -e '
  .total_count == 1 and (.branch_policies | length) == 1 and
  .branch_policies[0].name == "main" and .branch_policies[0].type == "branch"
' >/dev/null || fail 'The release environment must allow only the main branch, not tags.'

api 'branches/main' | jq -e --arg expected "$GITHUB_SHA" '
  .name == "main" and .protected == true and .commit.sha == $expected
' >/dev/null || fail 'main moved or is unprotected; dispatch a new release.'
