"""Isolated operational release gate tests; no GitHub or cloud access."""

import io
import json
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.error import HTTPError

import check_release as gate

ROOT = "ab" * 20
SOURCE = "cd" * 20
TREE = "ef" * 20
RUN = "/actions/runs/703"
ENV = "/environments/operational-dashboard-release"
WORKFLOW = "/actions/workflows/operational-dashboard-release.yml"
JOBS = f"{RUN}/attempts/1/jobs?per_page=100"
OWNER = {"id": 15692, "login": "ewheeler", "type": "User"}
REVIEWER = {"id": 123456, "login": "example-reviewer", "type": "User"}
CREATED = "2026-12-01T10:00:00Z"
STARTED = "2026-12-01T10:01:00Z"
PREFLIGHT_DONE = "2026-12-01T10:02:00Z"
RELEASE_START = "2026-12-01T10:30:00Z"
NOW = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.context = {
            "ROOT_COMMIT": ROOT, "SOURCE_COMMIT": SOURCE, "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "ewheeler/aots", "GITHUB_REPOSITORY_ID": "1260292823",
            "GITHUB_REPOSITORY_OWNER_ID": "15692", "GITHUB_REF": "refs/heads/main", "GITHUB_REF_PROTECTED": "true",
            "GITHUB_WORKFLOW_REF": "ewheeler/aots/.github/workflows/operational-dashboard-release.yml@refs/heads/main",
            "GITHUB_SHA": ROOT, "GITHUB_WORKFLOW_SHA": ROOT, "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "703", "GITHUB_ACTOR_ID": "15692", "GITHUB_ACTOR": "ewheeler",
            "GH_TOKEN": "fake-test-token",
        }
        self.root_branch = {"name": "main", "protected": True, "commit": {"sha": ROOT}}
        self.source_branch = {"name": "main", "protected": True,
                              "commit": {"sha": SOURCE, "commit": {"tree": {"sha": TREE}}}}
        self.upstream = {"full_name": "unicef-drp/Ahead-of-the-Storm", "id": 1081351235, "owner": {"id": 47798057},
                         "visibility": "public", "private": False}
        root_repo = {"full_name": "ewheeler/aots", "id": 1260292823, "owner": {"id": 15692}}
        self.tree = {"sha": TREE, "truncated": False, "tree": [
            {"path": name, "mode": "100644", "type": "blob", "sha": "12" * 20} for name in
            ("Dockerfile.azure", "requirements.azure.lock", "requirements.azure.apt", "install-azure-apt.sh")
        ]}
        self.workflow = {"id": 41, "path": ".github/workflows/operational-dashboard-release.yml", "state": "active"}
        self.record = {
            "id": 703, "workflow_id": 41, "path": self.workflow["path"], "run_attempt": 1,
            "event": "workflow_dispatch", "head_branch": "main", "head_sha": ROOT, "status": "in_progress",
            "conclusion": None, "repository": root_repo, "head_repository": dict(root_repo), "actor": OWNER,
            "triggering_actor": OWNER, "created_at": CREATED, "run_started_at": STARTED,
        }
        self.rule = {"id": 8, "type": "required_reviewers", "prevent_self_review": True,
                     "reviewers": [{"type": "User", "reviewer": REVIEWER}, {"type": "User", "reviewer": OWNER}]}
        self.environment = {
            "name": "operational-dashboard-release", "id": 9, "updated_at": "2026-12-01T09:00:00Z",
            "can_admins_bypass": False, "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
            "protection_rules": [{"id": 7, "type": "branch_policy"}, self.rule],
        }
        self.branches = {"total_count": 1, "branch_policies": [{"id": 14, "name": "main", "type": "branch"}]}
        self.approval = {"state": "approved", "environments": [{"id": 9, "name": "operational-dashboard-release"}],
                         "user": REVIEWER, "comment": "private review comment must remain out of evidence"}
        base_job = {"run_id": 703, "run_attempt": 1, "head_sha": ROOT, "created_at": CREATED}
        self.preflight_job = dict(base_job, id=500, name="preflight", status="completed", conclusion="success",
                                  started_at=STARTED, completed_at=PREFLIGHT_DONE)
        self.release_job = dict(base_job, id=501, name="release", status="in_progress", conclusion=None,
                                started_at=RELEASE_START, completed_at=None)
        self.jobs = {"total_count": 2, "jobs": [self.preflight_job, self.release_job]}
        self.root_api = {"/branches/main": self.root_branch, ENV: self.environment,
                         f"{ENV}/deployment-branch-policies": self.branches, WORKFLOW: self.workflow, RUN: self.record,
                         JOBS: self.jobs, f"{RUN}/approvals": [self.approval]}
        self.source_api = {"": self.upstream, "/branches/main": self.source_branch,
                           f"/git/trees/{TREE}?recursive=1": self.tree}
        self.git_results = {
            ("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all"): "",
            ("rev-parse", "HEAD"): ROOT,
            ("ls-tree", ROOT, "--", "Ahead-of-the-Storm"): f"160000 commit {SOURCE}\tAhead-of-the-Storm",
        }

        def api(repository, endpoint=""):
            responses = {"ewheeler/aots": self.root_api, "unicef-drp/Ahead-of-the-Storm": self.source_api}[repository]
            if endpoint == ENV and endpoint not in responses:
                raise gate.GateError("The operational environment was not found (HTTP 404).")
            return responses[endpoint]

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(gate, "github_api", return_value=api))
        stack.enter_context(patch.object(gate, "git", side_effect=lambda *args: self.git_results[args]))

    def preflight(self):
        return gate.run("preflight", self.context, now=NOW)

    def approved(self, now=NOW):
        return gate.run("approved", self.context, now=now)

    def snapshot(self):
        policy = self.preflight()
        self.context["EXPECTED_REVIEW_POLICY"] = json.dumps(policy, sort_keys=True, separators=(",", ":"))
        return policy

    def test_valid_independent_review_yields_only_canonical_dispatch_bound_evidence(self):
        policy = self.snapshot()
        self.assertEqual(policy, {
            "branch_policy_id": 14, "branch_rule_id": 7, "dispatcher_id": 15692, "environment_id": 9,
            "mode": "independent-review", "reviewers": [{"id": 15692, "login": "ewheeler"},
                                                        {"id": 123456, "login": "example-reviewer"}],
            "root_commit": ROOT, "rule_id": 8, "run_attempt": 1, "run_created_at": CREATED, "run_id": 703,
            "run_started_at": STARTED, "source_commit": SOURCE, "updated_at": "2026-12-01T09:00:00Z", "workflow_id": 41,
        })
        review = self.approved()
        self.assertEqual(review, {
            "approver": "example-reviewer", "approver_id": 123456, "environment_id": 9, "independent": True,
            "mode": "independent-review", "preflight_completed_at": PREFLIGHT_DONE, "release_started_at": RELEASE_START,
            "root_commit": ROOT, "run_attempt": 1, "run_created_at": CREATED, "run_id": 703, "source_commit": SOURCE,
            "workflow_id": 41,
        })
        self.assertEqual(review, self.approved(datetime(2026, 12, 1, 11, 1, tzinfo=timezone.utc)))
        for mode, value in (("preflight", policy), ("approved", review)):
            with self.subTest(mode=mode), patch.object(gate, "run", return_value=value), redirect_stdout(io.StringIO()) as out:
                gate.main([mode], self.context)
            self.assertEqual(out.getvalue(), json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")

    def test_rejects_waiver_input_and_review_marker(self):
        for changes in ({"REVIEW_MODE": "temporary-owner-waiver"}, {"OWNER_WAIVER_UNTIL": "2026-12-07T09:00:00Z"}):
            with self.subTest(changes=changes), patch.dict(self.context, changes), self.assertRaisesRegex(ValueError, "waivers"):
                self.preflight()
        self.snapshot()
        self.approval["comment"] = " synthetic-dashboard-owner-waiver:" + ROOT
        with self.assertRaisesRegex(ValueError, "waiver cannot approve"):
            self.approved()

    def test_rejects_wrong_runner_dispatch_context(self):
        for changes in ({"GITHUB_REPOSITORY_ID": "100"}, {"GITHUB_REPOSITORY_OWNER_ID": "100"},
                        {"GITHUB_WORKFLOW_REF": self.context["GITHUB_WORKFLOW_REF"].replace("operational", "synthetic")},
                        {"GITHUB_REF": "refs/tags/main"}, {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_SHA": SOURCE},
                        {"GITHUB_WORKFLOW_SHA": SOURCE}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_EVENT_NAME": "push"},
                        {"GITHUB_RUN_ID": "703/approvals"}, {"SOURCE_COMMIT": "main"}):
            with self.subTest(changes=changes), patch.dict(self.context, changes), self.assertRaisesRegex(ValueError, "Dispatch"):
                self.preflight()

    def test_rejects_wrong_authoritative_run_workflow_repository_and_actor(self):
        for changes in ({"id": 704}, {"workflow_id": 42}, {"run_attempt": 2}, {"event": "push"}, {"head_sha": SOURCE},
                        {"head_branch": "other"}, {"path": ".github/workflows/another.yml"}, {"status": "completed"},
                        {"head_repository": dict(self.record["repository"], id=88)}, {"triggering_actor": REVIEWER}):
            with self.subTest(changes=changes), patch.dict(self.record, changes), self.assertRaises(ValueError):
                self.preflight()
        self.workflow["state"] = "disabled_manually"
        with self.assertRaisesRegex(ValueError, "exact operational release workflow"):
            self.preflight()

    def test_rejects_moved_unprotected_or_wrong_source_and_gitlink(self):
        cases = (
            (self.git_results, {("rev-parse", "HEAD"): SOURCE}, "Root main"),
            (self.root_branch, {"protected": False}, "Root main"),
            (self.root_branch, {"commit": {"sha": SOURCE}}, "Root main"),
            (self.git_results, {("ls-tree", ROOT, "--", "Ahead-of-the-Storm"): f"100644 blob {SOURCE}\tAhead-of-the-Storm"}, "gitlink"),
            (self.git_results, {("ls-tree", ROOT, "--", "Ahead-of-the-Storm"): f"160000 commit {ROOT}\tAhead-of-the-Storm"}, "gitlink"),
            (self.upstream, {"id": 1}, "pinned public upstream"),
            (self.upstream, {"owner": {"id": 1}}, "pinned public upstream"),
            (self.upstream, {"visibility": "private"}, "pinned public upstream"),
            (self.source_branch, {"name": "release"}, "Public upstream main"),
            (self.source_branch, {"protected": False}, "Public upstream main"),
            (self.source_branch, {"commit": {"sha": ROOT}}, "Public upstream main"),
        )
        for resource, changes, message in cases:
            with self.subTest(changes=changes), patch.dict(resource, changes), self.assertRaisesRegex(ValueError, message):
                self.preflight()

    def test_revalidates_regular_committed_inputs_at_approval(self):
        policy = self.snapshot()
        for file in self.tree["tree"]:
            with self.subTest(file=file["path"]), patch.dict(file, mode="120000"), self.assertRaisesRegex(ValueError, "regular"):
                self.approved()
        with patch.dict(self.tree, truncated=True), self.assertRaisesRegex(ValueError, "complete immutable"):
            self.approved()
        with patch.dict(self.tree, sha=ROOT), self.assertRaisesRegex(ValueError, "complete immutable"):
            self.approved()
        self.assertEqual(self.preflight(), policy)

    def test_rejects_absent_or_misconfigured_environment(self):
        cases = (
            (self.environment, {"can_admins_bypass": True}, "admin bypass"),
            (self.environment, {"deployment_branch_policy": None}, "custom deployment"),
            (self.environment, {"name": "synthetic-dashboard-release"}, "operational environment"),
            (self.environment, {"protection_rules": []}, "required reviewers"),
            (self.environment, {"protection_rules": [self.rule, dict(self.rule, id=71)]}, "duplicate"),
            (self.branches, {"total_count": 2}, "only the main branch"),
            (self.branches["branch_policies"][0], {"type": "tag"}, "not tags"),
            (self.branches["branch_policies"][0], {"name": "*"}, "not tags"),
            (self.rule, {"prevent_self_review": False}, "self-review"),
            (self.rule, {"reviewers": [{"type": "User", "reviewer": OWNER}]}, "other than"),
            (self.rule, {"reviewers": [{"type": "Team", "reviewer": REVIEWER}]}, "individual"),
        )
        for resource, changes, message in cases:
            with self.subTest(changes=changes), patch.dict(resource, changes), self.assertRaisesRegex(ValueError, message):
                self.preflight()
        del self.root_api[ENV]
        with self.assertRaisesRegex(ValueError, "not found"):
            self.preflight()

    def test_rejects_wrong_self_missing_and_revoked_approval(self):
        self.snapshot()
        for changes, message in (
            ({"environments": [{"id": 10, "name": "wrong"}]}, "Exactly one"),
            ({"environments": [{"id": 10, "name": gate.ENVIRONMENT}]}, "exact operational environment"),
            ({"environments": [{"id": 9, "name": "wrong"}]}, "exact operational environment"),
            ({"user": OWNER}, "independent reviewer"),
            ({"user": dict(REVIEWER, id=19)}, "independent reviewer"),
            ({"user": dict(REVIEWER, type="Bot")}, "independent reviewer"),
            ({"state": "pending"}, "Exactly one"),
        ):
            with self.subTest(changes=changes), patch.dict(self.approval, changes), self.assertRaisesRegex(ValueError, message):
                self.approved()
        for state in ("rejected", "revoked", "approved"):
            with self.subTest(state=state), patch.dict(self.root_api, {f"{RUN}/approvals": [self.approval, dict(self.approval, state=state)]}):
                with self.assertRaisesRegex(ValueError, "Exactly one"):
                    self.approved()
        with patch.dict(self.root_api, {f"{RUN}/approvals": []}), self.assertRaisesRegex(ValueError, "Exactly one"):
            self.approved()

    def test_rejects_stale_or_impossible_review_window_and_other_job_attempt(self):
        self.snapshot()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.approved(datetime(2026, 12, 2, 10, 0, 1, tzinfo=timezone.utc))
        cases = (
            (self.release_job, {"started_at": "2026-12-01T10:01:01Z"}, "approval is outside"),
            (self.release_job, {"started_at": "2026-12-01T11:00:01Z"}, "approval is outside"),
            (self.preflight_job, {"conclusion": "failure"}, "after a successful preflight"),
            (self.release_job, {"status": "completed"}, "must be in progress"),
            (self.release_job, {"run_attempt": 2}, "exact operational preflight"),
            (self.preflight_job, {"run_id": 704}, "exact operational preflight"),
            (self.jobs, {"total_count": 3}, "complete first-attempt jobs"),
        )
        for resource, changes, message in cases:
            with self.subTest(changes=changes), patch.dict(resource, changes), self.assertRaisesRegex(ValueError, message):
                self.approved()

    def test_rejects_policy_drift_and_replayed_preflight(self):
        self.snapshot()
        cases = (
            (self.environment, {"updated_at": "2026-12-01T09:30:00Z"}),
            (self.environment, {"id": 21}),
            (self.rule, {"reviewers": [{"type": "User", "reviewer": REVIEWER}]}),
            (self.branches["branch_policies"][0], {"id": 20}),
            (self.record, {"created_at": "2026-12-01T09:59:00Z"}),
        )
        for resource, changes in cases:
            with self.subTest(changes=changes), patch.dict(resource, changes), self.assertRaisesRegex(ValueError, "since preflight"):
                self.approved()
        self.context["EXPECTED_REVIEW_POLICY"] = self.context["EXPECTED_REVIEW_POLICY"].replace('"run_id":703', '"run_id":704')
        with self.assertRaisesRegex(ValueError, "since preflight"):
            self.approved()

    def test_cli_failure_does_not_dump_api_data_or_context(self):
        secret = self.context["GH_TOKEN"]
        with patch.object(gate, "run", side_effect=ValueError(secret)), redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(SystemExit, "unavailable or malformed") as failure:
                gate.main(["approved"], self.context)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(secret, str(failure.exception))


class ApiFailureTests(unittest.TestCase):
    def test_missing_environment_http_failure_does_not_echo_headers_or_body(self):
        secret = "fake-test-token"
        with patch.object(gate, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError("https://api.github.com/", 404, secret, {}, None)
            fetch = gate.github_api(secret)
            with self.assertRaisesRegex(gate.GateError, "operational-dashboard-release \\(HTTP 404\\)") as failure:
                fetch("ewheeler/aots", ENV)
        self.assertNotIn(secret, str(failure.exception))


if __name__ == "__main__":
    unittest.main()
