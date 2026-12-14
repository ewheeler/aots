#!/usr/bin/env python3
"""Verify the operational dashboard's reviewed, first-attempt release dispatch."""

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
SOURCE_PATH = "Ahead-of-the-Storm"
BUILD_INPUTS = {"Dockerfile.azure", "requirements.azure.lock", "requirements.azure.apt", "install-azure-apt.sh"}
MAIN = "refs/heads/main"
WORKFLOW_FILE = "operational-dashboard-release.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW_FILE}"
WORKFLOW_REF = f"{ROOT_REPOSITORY}/{WORKFLOW_PATH}@{MAIN}"
ENVIRONMENT = "operational-dashboard-release"
INDEPENDENT = "independent-review"
MAX_DISPATCH_AGE = timedelta(hours=24)
SHA = re.compile(r"[0-9a-f]{40}")
NUMBER = re.compile(r"[1-9][0-9]*")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
WAIVER_MARKER = re.compile(r"\bowner[-_ ]waiver\b", re.IGNORECASE)


class GateError(ValueError):
    """A controlled user-facing gate rejection."""


def require(condition, message):
    if not condition:
        raise GateError(message)


def positive_id(value):
    return type(value) is int and value > 0


def exact_id(value, expected):
    return positive_id(value) and value == expected


def utc(value):
    require(isinstance(value, str) and TIMESTAMP.fullmatch(value), "A required GitHub UTC timestamp is missing or invalid.")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def verify_dispatch(context):
    root, source = context["ROOT_COMMIT"], context["SOURCE_COMMIT"]
    fixed = {
        "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": ROOT_REPOSITORY,
        "GITHUB_REPOSITORY_ID": str(ROOT_REPOSITORY_ID), "GITHUB_REPOSITORY_OWNER_ID": str(ROOT_OWNER_ID),
        "GITHUB_REF": MAIN, "GITHUB_REF_PROTECTED": "true", "GITHUB_WORKFLOW_REF": WORKFLOW_REF,
        "GITHUB_SHA": root, "GITHUB_WORKFLOW_SHA": root, "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    require(SHA.fullmatch(root) and SHA.fullmatch(source) and
            all(context.get(key) == value for key, value in fixed.items()) and
            all(NUMBER.fullmatch(context[key]) for key in ("GITHUB_RUN_ID", "GITHUB_ACTOR_ID")) and
            LOGIN.fullmatch(context["GITHUB_ACTOR"]),
            "Dispatch the operational release from protected main with both exact commit SHAs; no reruns.")
    require(context.get("REVIEW_MODE", INDEPENDENT) == INDEPENDENT and not context.get("OWNER_WAIVER_UNTIL"),
            "Operational releases require independent review; waivers are not supported.")
    require(context.get("SOURCE_BRANCH", "main") == "main", "Operational dashboard source must be upstream main.")


def repository_matches(repository, name, repository_id, owner_id):
    return (repository["full_name"] == name and exact_id(repository["id"], repository_id) and
            exact_id(repository["owner"]["id"], owner_id))


def protected_main(branch, commit):
    return branch["name"] == "main" and branch["protected"] is True and branch["commit"]["sha"] == commit


def verify_sources(context, root_head, gitlink, root_branch, upstream, upstream_branch):
    root, source = context["ROOT_COMMIT"], context["SOURCE_COMMIT"]
    require(root_head == root and protected_main(root_branch, root),
            "Root main is unprotected or moved; dispatch a fresh release.")
    require(gitlink == f"160000 commit {source}\t{SOURCE_PATH}",
            "The operational dashboard source does not match the committed root gitlink.")
    require(repository_matches(upstream, SOURCE_REPOSITORY, SOURCE_REPOSITORY_ID, SOURCE_OWNER_ID) and
            upstream["visibility"] == "public" and upstream["private"] is False,
            "The operational dashboard source repository is not the pinned public upstream.")
    require(protected_main(upstream_branch, source),
            "Public upstream main is unprotected or moved; dispatch a fresh release with its exact SHA.")


def verify_source_tree(tree, tree_sha):
    require(tree["sha"] == tree_sha and tree["truncated"] is False,
            "GitHub did not return the complete immutable upstream source tree.")
    files = set()
    for entry in tree["tree"]:
        require(entry["mode"] != "160000", "The operational dashboard tree cannot contain nested submodules.")
        if (entry["path"] in BUILD_INPUTS and entry["type"] == "blob" and
                entry["mode"] in ("100644", "100755") and SHA.fullmatch(entry["sha"])):
            files.add(entry["path"])
    require(files == BUILD_INPUTS, "Upstream main lacks the committed regular operational Dockerfile or dependency inputs.")


def verify_run(context, workflow, record):
    run_id, actor_id = int(context["GITHUB_RUN_ID"]), int(context["GITHUB_ACTOR_ID"])
    require(positive_id(workflow["id"]) and workflow["path"] == WORKFLOW_PATH and workflow["state"] == "active" and
            exact_id(record["id"], run_id) and exact_id(record["workflow_id"], workflow["id"]) and
            record["path"] in (WORKFLOW_PATH, f"{WORKFLOW_PATH}@{MAIN}", f"{WORKFLOW_PATH}@main") and
            exact_id(record["run_attempt"], 1) and record["event"] == "workflow_dispatch" and
            record["head_branch"] == "main" and record["head_sha"] == context["ROOT_COMMIT"] and
            record["status"] == "in_progress" and record["conclusion"] is None,
            "GitHub did not confirm the active first attempt of the exact operational release workflow.")
    require(all(repository_matches(record[key], ROOT_REPOSITORY, ROOT_REPOSITORY_ID, ROOT_OWNER_ID)
                for key in ("repository", "head_repository")),
            "The release run does not originate from the pinned root repository.")
    require(all(exact_id(record[key]["id"], actor_id) and record[key]["login"] == context["GITHUB_ACTOR"]
                for key in ("actor", "triggering_actor")), "GitHub did not confirm the original dispatcher identity.")
    return {
        "dispatcher_id": actor_id, "root_commit": context["ROOT_COMMIT"], "source_commit": context["SOURCE_COMMIT"],
        "run_id": run_id, "run_attempt": 1, "workflow_id": workflow["id"],
        "run_created_at": record["created_at"], "run_started_at": record["run_started_at"],
    }


def review_policy(environment, branch_policies, actor_id):
    branches = environment["deployment_branch_policy"]
    require(environment["name"] == ENVIRONMENT and positive_id(environment["id"]) and
            environment["can_admins_bypass"] is False and branches and
            branches["custom_branch_policies"] is True and branches["protected_branches"] is False,
            "The operational environment must exist, disable admin bypass, and use a custom deployment branch policy.")
    utc(environment["updated_at"])
    policies = branch_policies["branch_policies"]
    require(exact_id(branch_policies["total_count"], 1) and len(policies) == 1 and positive_id(policies[0]["id"]) and
            policies[0]["name"] == "main" and policies[0]["type"] == "branch",
            "The operational environment must permit only the main branch, not tags or patterns.")
    rules = {}
    for rule in environment["protection_rules"]:
        kind = rule["type"]
        require(kind in ("required_reviewers", "branch_policy") and kind not in rules and positive_id(rule["id"]),
                "The operational environment has unexpected or duplicate protection rules.")
        rules[kind] = rule
    rule = rules.get("required_reviewers")
    require(rule and rule["prevent_self_review"] is True and rule["reviewers"],
            "Configure required reviewers and prohibit self-review in the operational environment.")
    reviewers = {}
    for entry in rule["reviewers"]:
        user = entry["reviewer"]
        require(entry["type"] == "User" and user["type"] == "User" and positive_id(user["id"]) and
                LOGIN.fullmatch(user["login"]) and user["id"] not in reviewers,
                "Use distinct individual GitHub users as operational reviewers.")
        reviewers[user["id"]] = user["login"]
    require(any(user_id != actor_id for user_id in reviewers),
            "Configure an operational reviewer other than the workflow dispatcher.")
    return {
        "environment_id": environment["id"], "updated_at": environment["updated_at"], "rule_id": rule["id"],
        "branch_rule_id": rules.get("branch_policy", {}).get("id"), "branch_policy_id": policies[0]["id"],
        "mode": INDEPENDENT, "reviewers": [{"id": key, "login": reviewers[key]} for key in sorted(reviewers)],
    }


def verify_run_age(policy, now):
    created, started = utc(policy["run_created_at"]), utc(policy["run_started_at"])
    require(created <= started <= now <= created + MAX_DISPATCH_AGE,
            "The operational dispatch is stale or has inconsistent GitHub timestamps; dispatch again.")
    return created, started


def approval_window(policy, attempt_jobs, now):
    created, started = verify_run_age(policy, now)
    jobs = attempt_jobs["jobs"]
    require(exact_id(attempt_jobs["total_count"], len(jobs)), "GitHub did not return the complete first-attempt jobs.")
    by_name = {}
    for job in jobs:
        name = job["name"]
        if name not in ("preflight", "release"):
            continue
        require(name not in by_name and positive_id(job["id"]) and exact_id(job["run_id"], policy["run_id"]) and
                exact_id(job["run_attempt"], 1) and job["head_sha"] == policy["root_commit"],
                "GitHub did not confirm the exact operational preflight and release jobs.")
        by_name[name] = job
    preflight, release = by_name.get("preflight"), by_name.get("release")
    require(preflight and release and preflight["id"] != release["id"] and
            preflight["status"] == "completed" and preflight["conclusion"] == "success" and
            release["status"] == "in_progress" and release["conclusion"] is None and release["completed_at"] is None,
            "The operational release must be in progress after a successful preflight in the same first attempt.")
    # The run approval API supplies no action timestamp. The workflow's needs edge and GitHub's
    # environment protection bound the review between successful preflight and protected job start.
    end, release_start = utc(preflight["completed_at"]), utc(release["started_at"])
    require(started <= utc(preflight["started_at"]) <= end <= release_start <= now and
            created <= utc(preflight["created_at"]) <= utc(preflight["started_at"]) and
            created <= utc(release["created_at"]) <= release_start and utc(policy["updated_at"]) <= end,
            "The operational approval is outside the GitHub preflight-to-release window.")
    return {"preflight_completed_at": preflight["completed_at"], "release_started_at": release["started_at"]}


def recorded_review(policy, history):
    require(isinstance(history, list), "GitHub did not return operational run approval history.")
    actions = []
    for entry in history:
        for environment in entry["environments"]:
            matches_id = exact_id(environment.get("id"), policy["environment_id"])
            matches_name = environment.get("name") == ENVIRONMENT
            require(matches_id == matches_name, "The run approval does not identify the exact operational environment.")
            if matches_id:
                actions.append(entry)
    require(len(actions) == 1 and actions[0]["state"] == "approved",
            "Exactly one recorded approval, with no subsequent rejection or revocation, is required for this run.")
    action = actions[0]
    user = action["user"]
    who = {"id": user["id"], "login": user["login"]}
    require(user["type"] == "User" and positive_id(who["id"]) and who in policy["reviewers"] and
            who["id"] != policy["dispatcher_id"], "The recorded approver is not an authorized independent reviewer.")
    require(isinstance(action["comment"], str) and not WAIVER_MARKER.search(action["comment"]),
            "A waiver cannot approve an operational release.")
    keys = ("mode", "environment_id", "run_id", "run_attempt", "workflow_id", "root_commit", "source_commit", "run_created_at")
    return {**{key: policy[key] for key in keys}, "approver": who["login"], "approver_id": who["id"], "independent": True}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def github_api(token):
    require(token, "Operational release needs a read-only GitHub API token.")
    opener = build_opener(NoRedirect())

    def get(repository, endpoint=""):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if repository == ROOT_REPOSITORY:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(f"https://api.github.com/repos/{repository}{endpoint}", headers=headers)
        try:
            with opener.open(request, timeout=15) as response:
                require(not response.headers.get("Link"), "GitHub returned a paginated gate response; cannot prove completeness.")
                return json.load(response)
        except HTTPError as error:
            raise GateError(f"Could not read GitHub gate resource {repository}{endpoint} (HTTP {error.code}).") from None
        except URLError:
            raise GateError(f"Could not read GitHub gate resource {repository}{endpoint}.") from None

    return get


def git(*args):
    return subprocess.check_output(("git", "--no-replace-objects", *args), stderr=subprocess.PIPE, text=True).rstrip("\n")


def run(mode, context, *, now=None):
    verify_dispatch(context)
    require(not git("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all"),
            "Operational release requires the clean checked-out root revision.")
    api = github_api(context["GH_TOKEN"])
    upstream_branch = api(SOURCE_REPOSITORY, "/branches/main")
    verify_sources(context, git("rev-parse", "HEAD"), git("ls-tree", context["ROOT_COMMIT"], "--", SOURCE_PATH),
                   api(ROOT_REPOSITORY, "/branches/main"), api(SOURCE_REPOSITORY), upstream_branch)
    tree_sha = upstream_branch["commit"]["commit"]["tree"]["sha"]
    require(SHA.fullmatch(tree_sha), "GitHub did not identify the immutable upstream source tree.")
    verify_source_tree(api(SOURCE_REPOSITORY, f"/git/trees/{tree_sha}?recursive=1"), tree_sha)
    run_path = f"/actions/runs/{context['GITHUB_RUN_ID']}"
    identity = verify_run(context, api(ROOT_REPOSITORY, f"/actions/workflows/{WORKFLOW_FILE}"), api(ROOT_REPOSITORY, run_path))
    environment_path = f"/environments/{ENVIRONMENT}"
    policy = review_policy(api(ROOT_REPOSITORY, environment_path),
                           api(ROOT_REPOSITORY, f"{environment_path}/deployment-branch-policies"), identity["dispatcher_id"])
    policy.update(identity)
    if mode == "preflight":
        verify_run_age(policy, now or datetime.now(timezone.utc))
        return policy
    require(context.get("EXPECTED_REVIEW_POLICY") == canonical(policy),
            "The operational review policy or dispatch changed since preflight; dispatch again.")
    jobs = api(ROOT_REPOSITORY, f"{run_path}/attempts/1/jobs?per_page=100")
    review = recorded_review(policy, api(ROOT_REPOSITORY, f"{run_path}/approvals"))
    return review | approval_window(policy, jobs, now or datetime.now(timezone.utc))


def main(argv, context):
    if argv not in (["preflight"], ["approved"]):
        raise SystemExit("Usage: check_release.py preflight|approved")
    try:
        print(canonical(run(argv[0], context)))
    except GateError as error:
        raise SystemExit(f"Operational dashboard release gate failed: {error}") from None
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.CalledProcessError):
        # API bodies, subprocess diagnostics, and environment values can contain secrets.
        raise SystemExit("Operational dashboard release gate failed: unavailable or malformed gate input.") from None


if __name__ == "__main__":
    main(sys.argv[1:], os.environ)
