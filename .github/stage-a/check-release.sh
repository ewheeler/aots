#!/usr/bin/env bash
set -euo pipefail

# GitHub's environment name alone is not an authorization boundary. Check the
# actual rules before referencing the environment and again before writing.
fail() { printf '%s\n' "$1" >&2; exit 1; }

[[ $# == 1 && ( $1 == preflight || $1 == approved ) ]] || fail 'Invalid release check mode.'
[[ $GITHUB_EVENT_NAME == workflow_dispatch && $GITHUB_REF == refs/heads/main &&
    $GITHUB_RUN_ATTEMPT == 1 && $GITHUB_SHA =~ ^[0-9a-f]{40}$ &&
    $EXPECTED_COMMIT == "$GITHUB_SHA" ]] || fail 'Dispatch a fresh run from main with its exact commit SHA.'
[[ $CONFIG_VERSION =~ ^[a-z0-9][a-z0-9._-]{0,63}$ ]] || fail 'Invalid configuration version.'

api() { gh api --method GET -H 'X-GitHub-Api-Version: 2022-11-28' "repos/$GITHUB_REPOSITORY/$1"; }

environment=$(api 'environments/stage-a-release')
environment_id=$(jq -er '
  select(.name == "stage-a-release" and
         .deployment_branch_policy.custom_branch_policies == true and
         .deployment_branch_policy.protected_branches == false and
         any(.protection_rules[];
             .type == "required_reviewers" and .prevent_self_review == true and (.reviewers | length) > 0))
  | .id | select(type == "number" and . > 0)
' <<< "$environment") || fail 'The release environment lacks required independent review or a custom branch policy.'

api 'environments/stage-a-release/deployment-branch-policies' | jq -e '
  .total_count == 1 and (.branch_policies | length) == 1 and
  .branch_policies[0].name == "main" and .branch_policies[0].type == "branch"
' >/dev/null || fail 'The release environment must allow only the main branch, not tags.'

if [[ $1 == approved ]]; then
  # First attempts only: the approvals endpoint is scoped to a run, not to an attempt.
  api "actions/runs/$GITHUB_RUN_ID/approvals" | jq -e \
    --argjson environment "$environment_id" --argjson initiator "$GITHUB_ACTOR_ID" '
      any(.[]; .state == "approved" and (.user.id | type) == "number" and
          .user.id != $initiator and any(.environments[]; .id == $environment))
    ' >/dev/null || fail 'This run has no independent approval for the release environment.'
fi

api 'branches/main' | jq -e --arg expected "$GITHUB_SHA" '
  .name == "main" and .protected == true and .commit.sha == $expected
' >/dev/null || fail 'main moved or is unprotected; dispatch a new release.'
