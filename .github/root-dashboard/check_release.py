"""Fail closed on dashboard workflow, source, environment or approval drift."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT_REPOSITORY = "ewheeler/aots"
ROOT_OWNER_ID = 15692
ROOT_REPOSITORY_ID = 1260292823
SOURCE_REPOSITORY = "unicef-drp/Ahead-of-the-Storm"
SOURCE_OWNER_ID = 47798057
SOURCE_REPOSITORY_ID = 1081351235
SOURCE_URL = f"https://github.com/{SOURCE_REPOSITORY}"
SOURCE_PATH = "Ahead-of-the-Storm"
BUILD_INPUTS = ("Dockerfile.synthetic", "apk.synthetic.sha256", "requirements.synthetic.txt")
MAIN = "refs/heads/main"
WORKFLOW_REF = f"{ROOT_REPOSITORY}/.github/workflows/synthetic-dashboard-release.yml@{MAIN}"
ENVIRONMENT = "synthetic-dashboard-release"
INDEPENDENT = "independent-review"
WAIVER = "temporary-owner-waiver"
WAIVER_PREFIX = "synthetic-dashboard-owner-waiver:"
SHA = re.compile(r"[0-9a-f]{40}")
NUMBER = re.compile(r"[1-9][0-9]*")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
SOURCE_BRANCH = re.compile(r"main|aots-synthetic-[a-z0-9][a-z0-9-]{0,62}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def numeric_id(value):
    return type(value) is int and value > 0


def verify_dispatch(context):
    root, source = context["ROOT_COMMIT"], context["SOURCE_COMMIT"]
    fixed = {
        "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": ROOT_REPOSITORY,
        "GITHUB_REPOSITORY_ID": str(ROOT_REPOSITORY_ID), "GITHUB_REPOSITORY_OWNER_ID": str(ROOT_OWNER_ID),
        "GITHUB_REF": MAIN, "GITHUB_REF_PROTECTED": "true", "GITHUB_WORKFLOW_REF": WORKFLOW_REF,
        "GITHUB_SHA": root, "GITHUB_WORKFLOW_SHA": root, "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    require(SHA.fullmatch(root) and SHA.fullmatch(source) and SOURCE_BRANCH.fullmatch(context["SOURCE_BRANCH"]) and
            all(context.get(key) == val for key, val in fixed.items()) and
            all(NUMBER.fullmatch(context[key]) for key in ("GITHUB_RUN_ID", "GITHUB_ACTOR_ID")),
            "Dispatch a fresh root workflow from protected main with both exact commit SHAs.")
    mode = context["REVIEW_MODE"]
    require(mode in (INDEPENDENT, WAIVER), "Invalid dashboard review mode.")
    if mode == WAIVER:
        require(context["GITHUB_ACTOR_ID"] == str(ROOT_OWNER_ID) and context["GITHUB_ACTOR"] == "ewheeler",
                "Only ewheeler can dispatch an owner-waiver release.")


def verify_sources(context, root_head, gitlink, root_branch, upstream, upstream_branch):
    root, source = context["ROOT_COMMIT"], context["SOURCE_COMMIT"]
    require(root_head == root and root_branch["name"] == "main" and root_branch["protected"] is True and
            root_branch["commit"]["sha"] == root, "Root main is unprotected or moved; dispatch a fresh release.")
    require(gitlink == f"160000 commit {source}\t{SOURCE_PATH}",
            "Dispatched dashboard source does not match the root revision's dashboard gitlink.")
    require(upstream["full_name"] == SOURCE_REPOSITORY and upstream["id"] == SOURCE_REPOSITORY_ID and
            upstream["owner"]["id"] == SOURCE_OWNER_ID and upstream["visibility"] == "public" and
            upstream["private"] is False, "The dashboard source repository is not the pinned public upstream.")
    require(upstream_branch["name"] == context["SOURCE_BRANCH"] and upstream_branch["commit"]["sha"] == source,
            "The exact pinned dashboard commit must still be at the named branch in public upstream.")


def verify_source_tree(tree):
    require(tree["truncated"] is False and not any(entry["mode"] == "160000" for entry in tree["tree"]),
            "Dashboard source must have a complete tree without nested submodules.")
    regular = {entry["path"] for entry in tree["tree"] if entry["mode"] in ("100644", "100755")}
    require(set(BUILD_INPUTS) <= regular, "Dashboard main lacks the committed synthetic Dockerfile or locks.")


def review_policy(environment, branch_policies, mode, actor):
    branch_settings = environment["deployment_branch_policy"]
    require(environment["name"] == ENVIRONMENT and numeric_id(environment["id"]) and
            TIMESTAMP.fullmatch(environment["updated_at"]) and environment["can_admins_bypass"] is False and
            branch_settings["custom_branch_policies"] is True and branch_settings["protected_branches"] is False,
            "The dashboard environment must exist, disable admin bypass, and use a custom branch policy.")
    (branch,) = branch_policies["branch_policies"]
    require(branch_policies["total_count"] == 1 and numeric_id(branch["id"]) and
            branch["name"] == "main" and branch["type"] == "branch",
            "The dashboard environment must allow exactly the main branch, not tags.")
    rules = [rule for rule in environment["protection_rules"] if rule["type"] == "required_reviewers"]
    require(len(rules) == 1 and numeric_id(rules[0]["id"]) and rules[0]["reviewers"],
            "Configure exactly one dashboard environment required-reviewers rule.")
    rule = rules[0]
    reviewers = {}
    for entry in rule["reviewers"]:
        user = entry["reviewer"]
        require(entry["type"] == "User" and numeric_id(user["id"]) and
                isinstance(user["login"], str) and user["login"] and user["id"] not in reviewers,
                "Use individual, distinct dashboard environment reviewers.")
        reviewers[user["id"]] = user["login"]
    if mode == INDEPENDENT:
        require(rule["prevent_self_review"] is True and any(user_id != actor for user_id in reviewers),
                "Independent review requires another reviewer and prevents self-review.")
    else:
        require(rule["prevent_self_review"] is False and reviewers == {ROOT_OWNER_ID: "ewheeler"},
                "The temporary waiver requires exactly ewheeler as reviewer.")
    return {
        "environment_id": environment["id"], "updated_at": environment["updated_at"], "rule_id": rule["id"],
        "branch_policy_id": branch["id"], "mode": mode,
        "reviewers": [{"id": user_id, "login": reviewers[user_id]} for user_id in sorted(reviewers)],
    }


def recorded_review(policy, history, context, now):
    require(policy == json.loads(context["EXPECTED_REVIEW_POLICY"]),
            "Dashboard environment protection changed since preflight; dispatch again.")
    mode = policy["mode"]
    deadline = context["OWNER_WAIVER_UNTIL"]
    waiver = f"{WAIVER_PREFIX}{context['ROOT_COMMIT']}:{context['SOURCE_COMMIT']}"
    if mode == WAIVER:
        require(TIMESTAMP.fullmatch(deadline), "Set an administrator-approved UTC expiry for the owner waiver.")
        expiry = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        require(now < expiry <= now + timedelta(days=7), "Dashboard owner waiver is expired or exceeds seven days.")
    else:
        require(not deadline, "Remove the owner-waiver expiry setting to restore independent review.")

    actions = [entry for entry in history if any(env["id"] == policy["environment_id"]
                                                 for env in entry["environments"])]
    require(len(actions) == 1 and actions[0]["state"] == "approved",
            "The dashboard release needs exactly one recorded approval for this environment and run.")
    action = actions[0]
    user_id, login = action["user"]["id"], action["user"]["login"]
    require(numeric_id(user_id) and {"id": user_id, "login": login} in policy["reviewers"],
            "Recorded reviewer is not authorized.")
    comment = action.get("comment") or ""
    if mode == WAIVER:
        require(user_id == ROOT_OWNER_ID and comment == waiver, f"Owner-waiver approval comment must be {waiver}.")
    else:
        require(user_id != int(context["GITHUB_ACTOR_ID"]) and not comment.startswith(WAIVER_PREFIX),
                "Approval is not independent of the dashboard dispatcher.")
    review = {
        "mode": mode, "environment_id": policy["environment_id"], "approver": login, "approver_id": user_id,
        "independent": mode == INDEPENDENT,
    }
    if mode == WAIVER:
        review.update(recorded_waiver=waiver, expires_at=deadline)
    return review


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def git(*args):
    return subprocess.check_output(("git", *args), text=True).rstrip("\n")


def run(mode, context):
    verify_dispatch(context)
    require(not git("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all"),
            "Root release scripts require the clean checked-out root revision.")
    token = context["GH_TOKEN"]
    require(token, "Dashboard release needs its read-only GitHub API token.")
    opener = build_opener(NoRedirect())

    def api(repo, endpoint=""):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "Authorization": f"Bearer {token}"}
        request = Request(f"https://api.github.com/repos/{repo}{endpoint}", headers=headers)
        try:
            with opener.open(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as err:
            raise ValueError(f"Could not read required GitHub API resource: {repo}{endpoint} (HTTP {err.code}).") from err
        except URLError as err:
            raise ValueError(f"Could not read required GitHub API resource: {repo}{endpoint}.") from err

    upstream_branch = api(SOURCE_REPOSITORY, f"/branches/{context['SOURCE_BRANCH']}")
    verify_sources(context, git("rev-parse", "HEAD"), git("ls-tree", context["ROOT_COMMIT"], "--", SOURCE_PATH),
                   api(ROOT_REPOSITORY, "/branches/main"), api(SOURCE_REPOSITORY), upstream_branch)
    endpoint = f"/environments/{ENVIRONMENT}"
    policy = review_policy(api(ROOT_REPOSITORY, endpoint), api(ROOT_REPOSITORY, f"{endpoint}/deployment-branch-policies"),
                           context["REVIEW_MODE"], int(context["GITHUB_ACTOR_ID"]))
    if mode == "preflight":
        tree = upstream_branch["commit"]["commit"]["tree"]["sha"]
        require(SHA.fullmatch(tree), "No immutable dashboard source tree was returned.")
        verify_source_tree(api(SOURCE_REPOSITORY, f"/git/trees/{tree}?recursive=1"))
        return policy
    return recorded_review(policy, api(ROOT_REPOSITORY, f"/actions/runs/{context['GITHUB_RUN_ID']}/approvals"),
                           context, datetime.now(timezone.utc))


if __name__ == "__main__":
    if sys.argv[1:] not in (["preflight"], ["approved"]):
        raise SystemExit("Usage: check_release.py preflight|approved")
    try:
        print(json.dumps(run(sys.argv[1], os.environ), sort_keys=True, separators=(",", ":")))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.CalledProcessError) as error:
        # Gate messages are controlled; do not dump malformed API bodies, context or credentials.
        message = str(error) if type(error) is ValueError else type(error).__name__
        raise SystemExit(f"Dashboard release gate failed: {message}") from None
