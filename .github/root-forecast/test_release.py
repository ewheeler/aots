import copy
import gzip
import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import gate
import verify

ROOT_SHA = "a" * 40
SOURCE_SHA = "b" * 40
OTHER_SHA = "c" * 40
BRANCH = "aots-synthetic-forecast-v1"
HOST = "forecasttest.azurecr.io"


def dispatch_env():
    return {
        "EXPECTED_ROOT_COMMIT": ROOT_SHA, "EXPECTED_SOURCE_COMMIT": SOURCE_SHA,
        "EXPECTED_SOURCE_BRANCH": BRANCH, "EXPECTED_REVIEW_MODE": "independent-review",
        "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "ewheeler/aots",
        "GITHUB_REPOSITORY_ID": "1260292823", "GITHUB_REPOSITORY_OWNER_ID": "15692",
        "GITHUB_WORKFLOW_REF": "ewheeler/aots/.github/workflows/synthetic-forecast-release.yml@refs/heads/main",
        "GITHUB_SHA": ROOT_SHA, "GITHUB_WORKFLOW_SHA": ROOT_SHA, "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "37",
        "GITHUB_ACTOR": "dispatcher", "GITHUB_ACTOR_ID": "99", "ACR_LOGIN_SERVER": HOST,
    }


def environment(reviewer=11, independent=True):
    return {
        "name": "synthetic-forecast-release", "id": 22, "can_admins_bypass": False,
        "updated_at": "2026-01-01T00:00:00Z",
        "deployment_branch_policy": {"custom_branch_policies": True, "protected_branches": False},
        "protection_rules": [{"id": 7, "type": "required_reviewers", "prevent_self_review": independent,
                              "reviewers": [{"type": "User", "reviewer": {
                                  "id": reviewer, "login": "ewheeler" if reviewer == 15692 else "reviewer"}}]}],
    }


def branch_policies():
    return {"total_count": 1, "branch_policies": [{"id": 9, "name": "main", "type": "branch"}]}


def approval(id_=11, name="reviewer", comment="", environment_id=22):
    return {"state": "approved", "user": {"id": id_, "login": name}, "comment": comment,
            "environments": [{"id": environment_id, "name": "synthetic-forecast-release"}]}


class SourceGateTests(unittest.TestCase):
    def test_dispatch_rejects_moved_or_untrusted_workflow_and_unsafe_upstream_names(self):
        gate.dispatch(dispatch_env())
        for field, value in (
            ("GITHUB_WORKFLOW_SHA", SOURCE_SHA), ("GITHUB_SHA", SOURCE_SHA), ("GITHUB_REPOSITORY_ID", "7"),
            ("GITHUB_EVENT_NAME", "push"), ("GITHUB_RUN_ATTEMPT", "2"),
            ("EXPECTED_SOURCE_BRANCH", "refs/heads/aots-synthetic-forecast-v1"),
            ("EXPECTED_SOURCE_BRANCH", "aots-synthetic-foo?ref=main"),
            ("EXPECTED_REVIEW_MODE", "temporary-owner-waiver"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                gate.dispatch(dispatch_env() | {field: value})

    def test_gitlink_must_match_nominated_branch_in_immutable_public_repository(self):
        gitlink = f"160000 commit {SOURCE_SHA}\tTC-ECMWF-Forecast-Pipeline\0"
        root = {"name": "main", "protected": True, "commit": {"sha": ROOT_SHA}}
        upstream = {"full_name": "unicef-drp/TC-ECMWF-Forecast-Pipeline", "private": False, "visibility": "public",
                    "id": 1067169190, "owner": {"id": 47798057}}
        branch = {"name": BRANCH, "commit": {"sha": SOURCE_SHA}}
        gate.source_revisions(ROOT_SHA, SOURCE_SHA, BRANCH, ROOT_SHA, gitlink, root, upstream, branch)
        for args in (
            (ROOT_SHA, gitlink.replace("160000 commit", "100644 blob"), root, upstream, branch),
            (ROOT_SHA, gitlink, root | {"protected": False}, upstream, branch),
            (ROOT_SHA, gitlink, root | {"commit": {"sha": OTHER_SHA}}, upstream, branch),
            (ROOT_SHA, gitlink, root, upstream | {"owner": {"id": 123}}, branch),
            (ROOT_SHA, gitlink, root, upstream | {"id": 123}, branch),
            (ROOT_SHA, gitlink, root, upstream | {"visibility": "private"}, branch),
            (ROOT_SHA, gitlink, root, upstream, branch | {"name": "main"}),
            (ROOT_SHA, gitlink, root, upstream, branch | {"commit": {"sha": OTHER_SHA}}),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                gate.source_revisions(ROOT_SHA, SOURCE_SHA, BRANCH, *args)

    def test_clean_checkout_rejects_ignored_and_modified_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

            git("init", "-q")
            dockerfile = source / "Dockerfile.synthetic"
            dockerfile.write_text("FROM scratch\n")
            (source / ".gitignore").write_text("ignored\n")
            git("add", ".")
            tree = git("write-tree")
            commit = git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit-tree", tree, "-m", "fixture")
            git("checkout", "-q", "--detach", commit)
            git("update-ref", f"refs/remotes/origin/{BRANCH}", commit)
            git("remote", "add", "origin", "https://github.com/unicef-drp/TC-ECMWF-Forecast-Pipeline.git")
            gate.clean_checkout(source, BRANCH, commit)
            extra = source / "ignored"
            extra.write_text("must not become a build input")
            with self.assertRaisesRegex(ValueError, "clean"):
                gate.clean_checkout(source, BRANCH, commit)
            extra.unlink()
            dockerfile.write_text("FROM unexpected\n")
            with self.assertRaisesRegex(ValueError, "clean"):
                gate.clean_checkout(source, BRANCH, commit)


class ReviewGateTests(unittest.TestCase):
    def test_environment_requires_no_bypass_reviewers_and_one_exact_branch(self):
        for env, branches in (
            (environment() | {"can_admins_bypass": True}, branch_policies()),
            (environment() | {"protection_rules": []}, branch_policies()),
            (environment(independent=False), branch_policies()),
            (environment(), branch_policies() | {"total_count": 2}),
            (environment(), {"total_count": 1, "branch_policies": [{"id": 9, "name": "main", "type": "tag"}]}),
            (environment(), {"total_count": 1, "branch_policies": [{"id": 9, "name": "*", "type": "branch"}]}),
        ):
            with self.subTest(env=env, branches=branches), self.assertRaises(ValueError):
                gate.review_policy(env, branches, "independent-review")

    def test_independent_approval_rejects_stale_policy_wrong_env_and_self_review(self):
        mode = "independent-review"
        policy = gate.review_policy(environment(), branch_policies(), mode)
        review = gate.recorded_approval(policy, policy["sha256"], [approval()], 99, ROOT_SHA, SOURCE_SHA)
        self.assertEqual(review["approver_id"], 11)
        self.assertTrue(review["independent"])
        for changed_policy, history, actor in (
            (gate.review_policy(environment(reviewer=12), branch_policies(), mode), [approval(12)], 99),
            (policy, [approval(environment_id=31)], 99), (policy, [approval(12)], 99), (policy, [approval()], 11),
            (policy, [approval(), approval() | {"state": "rejected"}], 99),
        ):
            with self.subTest(history=history, actor=actor), self.assertRaises(ValueError):
                gate.recorded_approval(changed_policy, policy["sha256"], history, actor, ROOT_SHA, SOURCE_SHA)

    def test_owner_waiver_binds_both_commits_to_the_recorded_approval(self):
        env = dispatch_env() | {"EXPECTED_REVIEW_MODE": "temporary-owner-waiver",
                                "GITHUB_ACTOR_ID": "15692", "GITHUB_ACTOR": "ewheeler"}
        mode = gate.dispatch(env)[3]
        policy = gate.review_policy(environment(15692, independent=False), branch_policies(), mode)
        comment = f"synthetic-forecast-owner-waiver:{ROOT_SHA}:{SOURCE_SHA}"
        review = gate.recorded_approval(policy, policy["sha256"], [approval(15692, "ewheeler", comment)],
                                       15692, ROOT_SHA, SOURCE_SHA)
        self.assertFalse(review["independent"])
        for wrong_comment in ("", comment.replace(SOURCE_SHA, OTHER_SHA), comment.replace(ROOT_SHA, OTHER_SHA)):
            with self.subTest(comment=wrong_comment), self.assertRaises(ValueError):
                gate.recorded_approval(policy, policy["sha256"], [approval(15692, "ewheeler", wrong_comment)],
                                       15692, ROOT_SHA, SOURCE_SHA)
        with self.assertRaises(ValueError):
            gate.review_policy(environment(11, independent=False), branch_policies(), mode)

    def test_oidc_rejects_different_env_workflow_branch_or_revision(self):
        workflow = "ewheeler/aots/.github/workflows/synthetic-forecast-release.yml@refs/heads/main"
        subject = ("repository_owner_id:15692:repository_id:1260292823:workflow_ref:" + workflow +
                   ":environment:synthetic-forecast-release:event_name:workflow_dispatch")
        claims = {"iss": "https://token.actions.githubusercontent.com", "aud": "api://AzureADTokenExchange",
                  "sub": subject, "workflow_ref": workflow, "workflow_sha": ROOT_SHA, "sha": ROOT_SHA,
                  "run_id": "37", "run_attempt": "1", "environment": "synthetic-forecast-release",
                  "event_name": "workflow_dispatch", "ref": "refs/heads/main", "repository_id": "1260292823",
                  "repository_owner_id": "15692"}
        gate.oidc_claims(claims, dispatch_env())
        for field, value in (
            ("sub", subject.replace("synthetic-forecast-release", "stage-a-release")),
            ("workflow_ref", workflow.replace("forecast", "dashboard")), ("sha", SOURCE_SHA),
            ("run_attempt", "2"), ("workflow_sha", SOURCE_SHA), ("ref", "refs/tags/main"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                gate.oidc_claims(claims | {field: value}, dispatch_env())


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stage = Path(self.temp.name)
        self.layout = self.stage / "image"
        self.blobs = self.layout / "blobs/sha256"
        self.blobs.mkdir(parents=True)

    def build_layout(self, material_sha=SOURCE_SHA):
        def blob(doc, media_type):
            contents = doc if isinstance(doc, bytes) else json.dumps(doc, sort_keys=True).encode()
            digest = hashlib.sha256(contents).hexdigest()
            (self.blobs / digest).write_bytes(contents)
            return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(contents)}

        def manifest(media_type, **fields):
            return blob({"schemaVersion": 2, "mediaType": media_type, **fields}, media_type)

        raw_layer = b"layer bytes"
        layer = blob(gzip.compress(raw_layer, mtime=0), "application/vnd.oci.image.layer.v1.tar+gzip")
        linux = {"os": "linux", "architecture": "amd64"}
        config = blob({**linux, "config": {"User": "65532:65532", "Entrypoint": ["python", "synthetic_forecast.py"]},
                       "rootfs": {"diff_ids": ["sha256:" + hashlib.sha256(raw_layer).hexdigest()]}}, verify.CONFIG)
        platform = manifest(verify.MANIFEST, config=config, layers=[layer]) | {"platform": linux}
        source_url = f"https://github.com/unicef-drp/TC-ECMWF-Forecast-Pipeline.git#{SOURCE_SHA}"
        provenance = {"buildType": "https://mobyproject.org/buildkit@v1", "invocation": {"configSource": {
            "uri": source_url, "entryPoint": "Dockerfile.synthetic", "digest": {"sha1": SOURCE_SHA}}},
            "materials": [{"uri": source_url, "digest": {"sha1": material_sha}}]}

        def attestation(kind, predicate):
            return blob({"_type": "https://in-toto.io/Statement/v0.1", "predicateType": kind, "predicate": predicate,
                         "subject": [{"name": "synthetic-forecast", "digest": {
                             "sha256": platform["digest"][7:]}}]}, verify.IN_TOTO) | {
                                 "annotations": {"in-toto.io/predicate-type": kind}}

        provenance_blob = attestation(verify.SLSA, provenance)
        attested = manifest(verify.MANIFEST, config=blob({}, verify.CONFIG), layers=[
            attestation(verify.SPDX, {"spdxVersion": "SPDX-2.3", "packages": [{}]}), provenance_blob,
        ]) | {"platform": {"os": "unknown", "architecture": "unknown"}, "annotations": {
            "vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": platform["digest"]}}
        top = manifest(verify.INDEX, manifests=[platform, attested])
        (self.layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [top]}))
        return top["digest"], provenance_blob["digest"], self.blobs / layer["digest"][7:]

    def test_valid_oci_graph_still_requires_actual_upstream_material(self):
        digest, _, _ = self.build_layout(material_sha=ROOT_SHA)
        with self.assertRaisesRegex(ValueError, "provenance"):
            verify.image(self.layout, digest, SOURCE_SHA)
        digest, statement, layer = self.build_layout()
        ids, _, _ = verify.image(self.layout, digest, SOURCE_SHA)
        self.assertEqual(ids[2], statement)
        layer.write_bytes(b"wrong layer bytes")
        with self.assertRaisesRegex(ValueError, "blob size or digest"):
            verify.image(self.layout, digest, SOURCE_SHA)

    def test_publish_evidence_binds_registry_scan_and_both_revisions(self):
        digest, statement, _ = self.build_layout()
        ids, _, _ = verify.image(self.layout, digest, SOURCE_SHA)
        scan, db, metadata, smoke, release = (self.stage / name for name in (
            "vulnerabilities.json", "db", "metadata.json", "smoke.json", "release.json"))
        scan.write_bytes(b"report bytes")
        db.write_bytes(b"advisory database bytes")
        metadata.write_text('{"UpdatedAt":"2026-01-01T00:00:00Z"}')
        smoke.write_text('{"fixture":"synthetic-tc-bufr-v1"}')
        policy = gate.review_policy(environment(), branch_policies(), gate.INDEPENDENT)
        review = gate.recorded_approval(policy, policy["sha256"], [approval()], 99, ROOT_SHA, SOURCE_SHA)
        env = dispatch_env() | {"RELEASE_REVIEW": json.dumps(review)}
        evidence = verify.record(env, digest, ids, smoke, scan, db, metadata)
        self.assertEqual(evidence["workflow"]["commit"], ROOT_SHA)
        self.assertEqual((evidence["source_commit"], evidence["source_branch"]), (SOURCE_SHA, BRANCH))
        self.assertEqual(evidence["provenance"]["statement_digest"], statement)
        self.assertEqual(evidence["registry"], {"login_server": HOST, "repository": "synthetic-forecast"})
        release.write_text(json.dumps(evidence))
        env |= {"EXPECTED_RELEASE_SHA256": verify.sha256(release), "EXPECTED_SCAN_SHA256": verify.sha256(scan)}
        self.assertEqual(verify.verify_publish(env, self.layout, release, scan), digest)
        for changed in (
            {"ACR_LOGIN_SERVER": "otherregistry.azurecr.io"}, {"EXPECTED_SOURCE_BRANCH": "main"},
            {"EXPECTED_SOURCE_COMMIT": OTHER_SHA},
            {key: OTHER_SHA for key in ("EXPECTED_ROOT_COMMIT", "GITHUB_SHA", "GITHUB_WORKFLOW_SHA")},
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                verify.verify_publish(env | changed, self.layout, release, scan)
        scan.write_bytes(b"altered report bytes")
        with self.assertRaisesRegex(ValueError, "after the candidate gate"):
            verify.verify_publish(env, self.layout, release, scan)

    def test_attachment_cannot_swap_scan_or_subject(self):
        index, release_hash, scan_hash = "sha256:" + "a" * 64, "b" * 64, "c" * 64
        manifest = {"artifactType": "application/vnd.aots.synthetic-forecast.release.v2", "subject": {"digest": index},
                    "layers": [{"annotations": {"org.opencontainers.image.title": name}, "mediaType": "application/json",
                                "digest": "sha256:" + digest} for name, digest in (
                                    ("release.json", release_hash), ("vulnerabilities.json", scan_hash))]}
        verify.verify_attachment(manifest, index, release_hash, scan_hash)
        swap = copy.deepcopy(manifest)
        swap["layers"][1]["digest"] = "sha256:" + release_hash
        for candidate in (swap, manifest | {"subject": {"digest": "sha256:" + scan_hash}}):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                verify.verify_attachment(candidate, index, release_hash, scan_hash)

    def test_scan_rejects_stale_database_wrong_image_and_unfixed_critical(self):
        report, db = self.stage / "report", self.stage / "db"
        now = datetime(2026, 1, 2, tzinfo=timezone.utc)
        image_id = "sha256:" + "a" * 64
        data = {"Metadata": {"ImageID": image_id, "OS": {"Family": "alpine"}}, "Results": [
            {"Class": "os-pkgs", "Type": "alpine", "Packages": [{"Name": "busybox"}]},
            {"Class": "lang-pkgs", "Type": "python-pkg", "Packages": [
                {"Name": name} for name in ("eccodes", "numpy", "pandas", "shapely")]},
        ]}
        report.write_text(json.dumps(data))
        db.write_text('{"UpdatedAt":"2026-01-01T00:00:00Z"}')
        verify.scan(report, db, image_id, now)
        with self.assertRaisesRegex(ValueError, "smoke-tested"):
            verify.scan(report, db, "sha256:" + "b" * 64, now)
        data["Results"][0]["Vulnerabilities"] = [{"Severity": "CRITICAL", "FixedVersion": ""}]
        report.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "blocked vulnerabilities"):
            verify.scan(report, db, image_id, now)
        db.write_text('{"UpdatedAt":"2025-12-29T00:00:00Z"}')
        with self.assertRaisesRegex(ValueError, "not fresh"):
            verify.scan(report, db, image_id, now)


if __name__ == "__main__":
    unittest.main()
