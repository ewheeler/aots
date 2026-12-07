"""Fail-closed GitHub source, environment, review and OIDC checks for forecast releases."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = "ewheeler/aots"
UPSTREAM = "unicef-drp/TC-ECMWF-Forecast-Pipeline"
SERVER = "https://github.com"
SOURCE = f"{SERVER}/{UPSTREAM}"
GITLINK = "TC-ECMWF-Forecast-Pipeline"
MAIN = "refs/heads/main"
WORKFLOW = f"{ROOT}/.github/workflows/synthetic-forecast-release.yml@{MAIN}"
ENVIRONMENT = "synthetic-forecast-release"
OWNER_ID = 15692
ROOT_ID = 1260292823
UPSTREAM_OWNER_ID = 47798057
UPSTREAM_ID = 1067169190
OWNER = "ewheeler"
INDEPENDENT = "independent-review"
WAIVER = "temporary-owner-waiver"
WAIVER_PREFIX = "synthetic-forecast-owner-waiver:"
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "api://AzureADTokenExchange"
SUBJECT = (f"repository_owner_id:{OWNER_ID}:repository_id:{ROOT_ID}:workflow_ref:{WORKFLOW}"
           f":environment:{ENVIRONMENT}:event_name:workflow_dispatch")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def positive_id(value):
    return type(value) is int and value > 0


def revision(value):
    return bool(re.fullmatch(r"[0-9a-f]{40}", value))


def dispatch(env):
    root = env["EXPECTED_ROOT_COMMIT"]
    source = env["EXPECTED_SOURCE_COMMIT"]
    branch = env["EXPECTED_SOURCE_BRANCH"]
    mode = env["EXPECTED_REVIEW_MODE"]
    require(revision(root) and revision(source) and all(env.get(key) == expected for key, expected in {
        "GITHUB_SERVER_URL": SERVER, "GITHUB_REPOSITORY": ROOT, "GITHUB_REPOSITORY_ID": str(ROOT_ID),
        "GITHUB_REPOSITORY_OWNER_ID": str(OWNER_ID), "GITHUB_WORKFLOW_REF": WORKFLOW,
        "GITHUB_SHA": root, "GITHUB_WORKFLOW_SHA": root, "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": MAIN, "GITHUB_RUN_ATTEMPT": "1",
    }.items()), "Dispatch a fresh run of the protected root workflow with exact commit SHAs.")
    require(branch == "main" or re.fullmatch(r"aots-synthetic-[a-z0-9][a-z0-9-]{0,63}", branch),
            "Use main or a named aots-synthetic-* branch in the public upstream repository.")
    require(re.fullmatch(r"[1-9][0-9]*", env["GITHUB_RUN_ID"]) and
            re.fullmatch(r"[1-9][0-9]*", env["GITHUB_ACTOR_ID"]), "Invalid run or dispatch actor.")
    require(mode == INDEPENDENT or (mode == WAIVER and env["GITHUB_ACTOR_ID"] == str(OWNER_ID) and
                                   env["GITHUB_ACTOR"] == OWNER),
            "Select independent review, or explicitly dispatch the temporary waiver as ewheeler.")
    return root, source, branch, mode


def source_revisions(root, source, branch, head, gitlink, root_branch, upstream, source_branch):
    require(head == root and gitlink == f"160000 commit {source}\t{GITLINK}\0",
            "Root checkout or committed forecast gitlink does not match this dispatch.")
    require(root_branch["name"] == "main" and root_branch["protected"] is True and
            root_branch["commit"]["sha"] == root, "Root main moved or is not protected.")
    require(upstream["full_name"] == UPSTREAM and upstream["id"] == UPSTREAM_ID and
            upstream["owner"]["id"] == UPSTREAM_OWNER_ID and upstream["private"] is False and
            upstream["visibility"] == "public", "Unexpected or non-public upstream repository identity.")
    require(source_branch["name"] == branch and source_branch["commit"]["sha"] == source,
            "The forecast gitlink is not the tip of the nominated upstream branch.")


def review_policy(environment, branches, mode):
    require(environment["name"] == ENVIRONMENT and positive_id(environment["id"]) and
            environment["can_admins_bypass"] is False, "Forecast environment is absent or allows admin bypass.")
    branch_setting = environment["deployment_branch_policy"]
    require(branch_setting["custom_branch_policies"] is True and branch_setting["protected_branches"] is False and
            branches["total_count"] == 1 and len(branches["branch_policies"]) == 1,
            "The forecast environment must allow only the main branch, not tags.")
    branch, = branches["branch_policies"]
    require(branch["name"] == "main" and branch["type"] == "branch" and positive_id(branch["id"]),
            "The forecast environment must allow only the main branch, not tags.")
    rules = [rule for rule in environment["protection_rules"] if rule["type"] == "required_reviewers"]
    require(len(rules) == 1 and rules[0]["reviewers"], "Forecast environment lacks required reviewers.")
    rule = rules[0]
    reviewers = sorted((entry["type"], entry["reviewer"]["id"]) for entry in rule["reviewers"])
    require(all(kind in ("User", "Team") and positive_id(id_) for kind, id_ in reviewers),
            "Invalid forecast environment reviewers.")
    if mode == INDEPENDENT:
        require(rule["prevent_self_review"] is True, "Independent review must prevent self-review.")
    else:
        require(mode == WAIVER and rule["prevent_self_review"] is False and reviewers == [("User", OWNER_ID)] and
                rule["reviewers"][0]["reviewer"]["login"] == OWNER,
                "The temporary waiver requires ewheeler as the only reviewer.")
    # Bind the complete protection rules and environment identity, not just a review-mode label.
    fingerprint = hashlib.sha256(canonical({
        "id": environment["id"], "updated_at": environment["updated_at"],
        "rules": environment["protection_rules"], "branch": branch,
    }).encode()).hexdigest()
    return {"environment_id": environment["id"], "mode": mode, "reviewers": reviewers, "sha256": fingerprint}


def recorded_approval(policy, expected_fingerprint, history, actor, root, source):
    require(policy["sha256"] == expected_fingerprint,
            "The forecast approval policy changed after preflight; dispatch a fresh run.")
    waiver = f"{WAIVER_PREFIX}{root}:{source}"
    relevant = [item for item in history if any(e["id"] == policy["environment_id"] and e["name"] == ENVIRONMENT
                                                for e in item["environments"])]
    require(not any(item["state"] == "rejected" for item in relevant), "The forecast environment rejected this run.")
    approvers = []
    for item in relevant:
        user = item["user"]
        id_, login = user["id"], user["login"]
        comment = item.get("comment") or ""
        if item["state"] != "approved" or not positive_id(id_) or not isinstance(login, str) or not login:
            continue
        if policy["mode"] == WAIVER:
            if id_ != OWNER_ID or login != OWNER or comment != waiver:
                continue
        else:
            # GitHub enforces team membership when recording environment approval.
            if id_ == actor or comment.startswith(WAIVER_PREFIX) or not any(
                kind == "Team" or id_ == reviewer for kind, reviewer in policy["reviewers"]
            ):
                continue
        approvers.append((id_, login))
    require(approvers, f"Missing the required forecast approval. Waiver approval comment: {waiver}")
    id_, login = min(approvers)
    result = {"mode": policy["mode"], "approver": login, "approver_id": id_,
              "independent": policy["mode"] == INDEPENDENT, "environment_id": policy["environment_id"],
              "policy_sha256": policy["sha256"]}
    if policy["mode"] == WAIVER:
        result["recorded_waiver"] = waiver
    return result


def oidc_claims(claims, env):
    root, _, _, _ = dispatch(env)
    require(all(claims.get(key) == value for key, value in {
        "iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "workflow_ref": WORKFLOW,
        "workflow_sha": root, "sha": root, "run_id": env["GITHUB_RUN_ID"], "run_attempt": "1",
        "environment": ENVIRONMENT, "event_name": "workflow_dispatch", "ref": MAIN,
        "repository_id": str(ROOT_ID), "repository_owner_id": str(OWNER_ID),
    }.items()), "Unexpected GitHub OIDC claims.")


def command(*args):
    output = subprocess.run(args, capture_output=True, text=True, check=False)
    require(output.returncode == 0, f"Release gate failed: {args[0]} {args[-1]}.")
    return output.stdout


def clean_checkout(path, branch, commit):
    def git(*args):
        return command("git", "-C", str(path), *args)

    dockerfile = path / "Dockerfile.synthetic"
    origin = git("remote", "get-url", "origin").strip()
    require(Path(git("rev-parse", "--show-toplevel").strip()).resolve() == path.resolve() and
            origin == SOURCE + ".git" and git("rev-parse", "HEAD").strip() == commit and
            git("rev-parse", f"refs/remotes/origin/{branch}").strip() == commit and
            dockerfile.is_file() and not dockerfile.is_symlink() and
            not git("status", "--porcelain=v1", "--untracked-files=all", "--ignored") and
            not any(entry.startswith("160000 ") for entry in git("ls-tree", "-rz", "HEAD").split("\0")),
            "Build requires the exact clean, standalone forecast checkout and its committed Dockerfile.")
    return origin


def api(repo, resource=None):
    endpoint = f"repos/{repo}/{resource}" if resource else f"repos/{repo}"
    return json.loads(command("gh", "api", "--hostname", "github.com", "--method", "GET",
                              "-H", "X-GitHub-Api-Version: 2022-11-28", endpoint))


def github_gate(stage, env):
    root, source, branch, mode = dispatch(env)
    environment_path = f"environments/{ENVIRONMENT}"
    policy = review_policy(api(ROOT, environment_path), api(ROOT, f"{environment_path}/deployment-branch-policies"),
                           mode)
    source_revisions(root, source, branch, command("git", "rev-parse", "HEAD").strip(),
                     command("git", "ls-tree", "-z", "HEAD", "--", GITLINK), api(ROOT, "branches/main"),
                     api(UPSTREAM),
                     api(UPSTREAM, f"branches/{branch}"))
    if stage == "preflight":
        dockerfile = api(UPSTREAM, f"contents/Dockerfile.synthetic?ref={source}")
        require(dockerfile["type"] == "file" and dockerfile["path"] == "Dockerfile.synthetic",
                "The working synthetic Dockerfile is not in the approved upstream commit.")
        return policy["sha256"]
    return canonical(recorded_approval(policy, env["EXPECTED_REVIEW_POLICY"],
                                       api(ROOT, f"actions/runs/{env['GITHUB_RUN_ID']}/approvals"),
                                       int(env["GITHUB_ACTOR_ID"]), root, source))


def main():
    try:
        mode, *args = sys.argv[1:]
        if mode == "oidc":
            # Entra validates the JWT signature and exact federated subject. Never display a credential.
            try:
                _, payload, _ = sys.stdin.read().split(".")
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                oidc_claims(claims, os.environ)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ValueError("GitHub OIDC assertion does not match the exact forecast release identity.") from None
        elif mode == "checkout":
            path, = args
            _, commit, branch, _ = dispatch(os.environ)
            print(clean_checkout(Path(path), branch, commit))
        else:
            require(mode in ("preflight", "approved"), "Invalid release check mode.")
            print(github_gate(mode, os.environ))
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise SystemExit(f"Forecast gate failed: {error}") from None


if __name__ == "__main__":
    main()
