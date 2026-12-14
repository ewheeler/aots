"""Isolated behavior checks for the protected dashboard release and digest evidence."""

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import check_release as gate
import verify
from smoke import AUTH_TOKEN, CANARIES, WRONG_AUTH_TOKEN

ROOT = "ab" * 20
SOURCE = "cd" * 20
BRANCH = "aots-synthetic-dashboard"
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
REVIEWER = {"id": 123456, "login": "example-reviewer"}
OWNER = {"id": 15692, "login": "ewheeler"}
SUBJECT = (
    "repository_owner_id:15692:repository_id:1260292823:workflow_ref:ewheeler/aots/.github/workflows/"
    "synthetic-dashboard-release.yml@refs/heads/main:environment:synthetic-dashboard-release:event_name:workflow_dispatch"
)


def dispatch(**changes):
    return {
        "ROOT_COMMIT": ROOT, "SOURCE_COMMIT": SOURCE, "SOURCE_BRANCH": BRANCH, "REVIEW_MODE": gate.INDEPENDENT,
        "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "ewheeler/aots", "GITHUB_REPOSITORY_ID": "1260292823",
        "GITHUB_REPOSITORY_OWNER_ID": "15692", "GITHUB_REF": "refs/heads/main", "GITHUB_REF_PROTECTED": "true",
        "GITHUB_WORKFLOW_REF": gate.WORKFLOW_REF, "GITHUB_SHA": ROOT, "GITHUB_WORKFLOW_SHA": ROOT,
        "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "703",
        "GITHUB_ACTOR_ID": "15692", "GITHUB_ACTOR": "ewheeler", "OWNER_WAIVER_UNTIL": "", **changes,
    }


class GateTests(unittest.TestCase):
    def setUp(self):
        self.context = dispatch()
        self.root_branch = {"name": "main", "protected": True, "commit": {"sha": ROOT}}
        self.upstream = {
            "full_name": "unicef-drp/Ahead-of-the-Storm", "id": 1081351235, "owner": {"id": 47798057},
            "visibility": "public", "private": False,
        }
        self.source_branch = {"name": BRANCH, "commit": {"sha": SOURCE}}
        self.gitlink = f"160000 commit {SOURCE}\tAhead-of-the-Storm"
        self.rule = {"id": 8, "type": "required_reviewers", "prevent_self_review": True,
                     "reviewers": [{"type": "User", "reviewer": OWNER}, {"type": "User", "reviewer": REVIEWER}]}
        self.environment = {
            "id": 9, "name": "synthetic-dashboard-release", "updated_at": "2026-12-01T10:00:00Z",
            "can_admins_bypass": False, "protection_rules": [{"id": 7, "type": "branch_policy"}, self.rule],
            "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        }
        self.branches = {"total_count": 1, "branch_policies": [{"id": 14, "name": "main", "type": "branch"}]}
        self.approval = {"state": "approved", "environments": [{"id": 9}], "user": REVIEWER, "comment": "Reviewed"}

    def policy(self):
        return gate.review_policy(self.environment, self.branches, self.context["REVIEW_MODE"],
                                  int(self.context["GITHUB_ACTOR_ID"]))

    def verify_sources(self, *, head=ROOT, gitlink=None):
        gate.verify_sources(self.context, head, self.gitlink if gitlink is None else gitlink,
                            self.root_branch, self.upstream, self.source_branch)

    def test_dispatch_rejects_forks_wrong_workflow_refs_attempts_and_branch_injection(self):
        gate.verify_dispatch(self.context)
        for key, value in (("GITHUB_REPOSITORY_ID", "77"), ("GITHUB_REPOSITORY_OWNER_ID", "88"),
                           ("GITHUB_WORKFLOW_REF", gate.WORKFLOW_REF.replace("synthetic-dashboard", "stage-a")),
                           ("GITHUB_SHA", SOURCE), ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_EVENT_NAME", "push"),
                           ("SOURCE_BRANCH", "aots-synthetic-%2f../main"), ("SOURCE_BRANCH", "refs/pull/2/head")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                gate.verify_dispatch(dispatch(**{key: value}))

    def test_rejects_moved_or_unprotected_root_and_non_gitlink_source(self):
        self.verify_sources()
        with self.assertRaisesRegex(ValueError, "Root main"):
            self.verify_sources(head=SOURCE)
        with self.assertRaisesRegex(ValueError, "gitlink"):
            self.verify_sources(gitlink=self.gitlink.replace("160000 commit", "100644 blob"))
        self.root_branch["protected"] = False
        with self.assertRaisesRegex(ValueError, "Root main"):
            self.verify_sources()

    def test_rejects_moved_public_branch_and_wrong_immutable_ids(self):
        for key, value in (("id", 44), ("owner", {"id": 77}), ("visibility", "private")):
            with self.subTest(key=key):
                previous = self.upstream[key]
                self.upstream[key] = value
                with self.assertRaisesRegex(ValueError, "pinned public upstream"):
                    self.verify_sources()
                self.upstream[key] = previous
        self.source_branch["commit"]["sha"] = ROOT
        with self.assertRaisesRegex(ValueError, "named branch"):
            self.verify_sources()

    def test_reports_stale_source_without_committed_synthetic_inputs(self):
        entries = [{"path": path, "mode": "100644"} for path in gate.BUILD_INPUTS]
        gate.verify_source_tree({"tree": entries, "truncated": False})
        entries[0]["mode"] = "120000"
        with self.assertRaisesRegex(ValueError, "committed synthetic Dockerfile or locks"):
            gate.verify_source_tree({"tree": entries, "truncated": False})

    def test_rejects_admin_bypass_tags_and_missing_reviewers(self):
        self.environment["can_admins_bypass"] = True
        with self.assertRaisesRegex(ValueError, "admin bypass"):
            self.policy()
        self.environment["can_admins_bypass"] = False
        self.branches["branch_policies"][0]["type"] = "tag"
        with self.assertRaisesRegex(ValueError, "not tags"):
            self.policy()
        self.branches["branch_policies"][0]["type"] = "branch"
        self.rule["reviewers"] = []
        with self.assertRaisesRegex(ValueError, "required-reviewers"):
            self.policy()
        self.rule["reviewers"] = [{"type": "User", "reviewer": OWNER}]
        self.environment["protection_rules"].append(self.rule)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.policy()

    def test_independent_review_rejects_policy_drift_and_non_independent_approval(self):
        policy = self.policy()
        self.context["EXPECTED_REVIEW_POLICY"] = json.dumps(policy)
        review = gate.recorded_review(policy, [self.approval], self.context, NOW)
        self.assertTrue(review["independent"])
        self.branches["branch_policies"][0]["id"] += 1
        with self.assertRaisesRegex(ValueError, "changed since preflight"):
            gate.recorded_review(self.policy(), [self.approval], self.context, NOW)
        with self.assertRaisesRegex(ValueError, "not independent"):
            gate.recorded_review(policy, [dict(self.approval, user=OWNER)], self.context, NOW)
        with self.assertRaisesRegex(ValueError, "recorded approval"):
            gate.recorded_review(policy, [dict(self.approval, environments=[{"id": 10}])], self.context, NOW)
        with self.assertRaisesRegex(ValueError, "recorded approval"):
            gate.recorded_review(policy, [self.approval, dict(self.approval, state="rejected")], self.context, NOW)

    def test_owner_waiver_requires_exact_two_shas_and_live_deadline(self):
        self.rule.update(prevent_self_review=False, reviewers=[{"type": "User", "reviewer": OWNER}])
        self.context.update(REVIEW_MODE=gate.WAIVER, OWNER_WAIVER_UNTIL="2026-12-02T12:00:00Z")
        policy = self.policy()
        self.context["EXPECTED_REVIEW_POLICY"] = json.dumps(policy)
        comment = f"synthetic-dashboard-owner-waiver:{ROOT}:{SOURCE}"
        self.approval.update(user=OWNER, comment=comment)
        review = gate.recorded_review(policy, [self.approval], self.context, NOW)
        self.assertFalse(review["independent"])
        self.assertEqual(review["recorded_waiver"], comment)
        with self.assertRaisesRegex(ValueError, "approval comment"):
            gate.recorded_review(policy, [dict(self.approval, comment=f"synthetic-dashboard-owner-waiver:{SOURCE}")],
                                 self.context, NOW)
        for deadline in ("2026-12-01T12:00:00Z", "2026-12-09T12:00:00Z"):
            with self.subTest(deadline=deadline), self.assertRaisesRegex(ValueError, "expired or exceeds"):
                gate.recorded_review(policy, [self.approval], dict(self.context, OWNER_WAIVER_UNTIL=deadline), NOW)
        with self.assertRaisesRegex(ValueError, "Only ewheeler"):
            gate.verify_dispatch(dispatch(REVIEW_MODE=gate.WAIVER, GITHUB_ACTOR_ID="123456"))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.layout = self.directory / "image"
        self.blobs = self.layout / "blobs" / "sha256"
        self.blobs.mkdir(parents=True)

    def json(self, name, data):
        path = self.directory / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def blob(self, media_type, value, **extras):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        digest = hashlib.sha256(data).hexdigest()
        (self.blobs / digest).write_bytes(data)
        return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data), **extras}

    def manifest(self, media_type, **fields):
        return self.blob(media_type, {"schemaVersion": 2, "mediaType": media_type, **fields})

    def oci(self, *, provenance_commit=SOURCE, real_git=True, subject_mismatch=False):
        config = self.blob(verify.CONFIG, {
            "architecture": "amd64", "os": "linux", "rootfs": {"diff_ids": ["sha256:" + "01" * 32]},
            "config": {"User": "65532:65532", "Entrypoint": ["/bin/bash", "/app/synthetic_entrypoint.sh"]},
        })
        layer = self.blob("application/vnd.oci.image.layer.v1.tar+gzip", b"isolated OCI layer fixture")
        platform = self.manifest(verify.MANIFEST, config=config, layers=[layer])
        platform["platform"] = {"os": "linux", "architecture": "amd64"}
        uri = f"https://github.com/unicef-drp/Ahead-of-the-Storm.git#{provenance_commit}"
        git = {"uri": uri, "digest": {"sha1": provenance_commit}}
        slsa = {"buildType": "https://mobyproject.org/buildkit@v1",
                "invocation": {"configSource": {**git, "entryPoint": "Dockerfile.synthetic"}},
                "metadata": {"https://mobyproject.org/buildkit@v1#metadata": {"vcs": {"revision": SOURCE}}},
                "materials": [git] if real_git else []}
        statements = []
        for kind, predicate in ((verify.SPDX, {"spdxVersion": "SPDX-2.3", "packages": [{"name": "nginx"}]}),
                                (verify.SLSA, slsa)):
            subject = "ff" * 32 if subject_mismatch else platform["digest"][7:]
            statements.append(self.blob("application/vnd.in-toto+json", {
                "_type": "https://in-toto.io/Statement/v0.1", "predicateType": kind,
                "subject": [{"digest": {"sha256": subject}}], "predicate": predicate,
            }, annotations={"in-toto.io/predicate-type": kind}))
        attest = self.manifest(verify.MANIFEST, config=self.blob(verify.CONFIG, {}), layers=statements)
        attest.update(platform={"os": "unknown", "architecture": "unknown"}, annotations={
            "vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": platform["digest"],
        })
        index = self.manifest(verify.INDEX, manifests=[platform, attest])
        self.json("image/index.json", {"schemaVersion": 2, "manifests": [index]})
        return index["digest"], config["digest"], platform["digest"], layer["digest"]

    def test_exact_oci_subject_source_and_layer_bytes_are_required(self):
        digest, config, platform, layer = self.oci()
        self.assertEqual(verify.image(self.layout, digest, SOURCE)[:2], (config, platform))
        (self.blobs / layer[7:]).write_bytes(b"edited OCI layer fixture")
        with self.assertRaisesRegex(ValueError, "size or digest mismatch"):
            verify.image(self.layout, digest, SOURCE)
        for flags, message in (({"provenance_commit": ROOT}, "exact upstream Git context"),
                               ({"real_git": False}, "exact upstream Git material"),
                               ({"subject_mismatch": True}, "verified platform manifest")):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, message):
                verify.image(self.layout, self.oci(**flags)[0], SOURCE)

    def test_oidc_uses_the_existing_root_subject_and_rejects_other_attempts_or_commits(self):
        claims = {
            "iss": "https://token.actions.githubusercontent.com", "aud": "api://AzureADTokenExchange", "sub": SUBJECT,
            "repository": "ewheeler/aots", "repository_id": "1260292823", "repository_owner_id": "15692",
            "workflow_ref": gate.WORKFLOW_REF, "workflow_sha": ROOT, "sha": ROOT, "ref": "refs/heads/main",
            "environment": "synthetic-dashboard-release", "event_name": "workflow_dispatch", "run_id": "703",
            "run_attempt": "1", "runner_environment": "github-hosted",
        }
        verify.verify_oidc(claims, dispatch())
        for key, bad in (("workflow_sha", SOURCE), ("sha", SOURCE), ("run_attempt", "2"), ("run_id", "704"),
                         ("sub", SUBJECT.replace("synthetic-dashboard", "stage-a")), ("runner_environment", "self-hosted")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "exact dashboard release identity"):
                verify.verify_oidc({**claims, key: bad}, dispatch())

    def test_receipt_pins_both_source_and_root_and_independently_hashes_scan(self):
        digest = self.oci()[0]
        report = self.json("vulnerabilities.json", {"Results": []})
        release = {
            "schema_version": "synthetic-dashboard-release-v1", "source": "https://github.com/unicef-drp/Ahead-of-the-Storm",
            "source_owner_id": 47798057, "source_repository_id": 1081351235, "source_commit": SOURCE, "source_branch": BRANCH,
            "workflow": {"ref": gate.WORKFLOW_REF, "commit": ROOT, "run_id": "703", "run_attempt": 1},
            "image_digest": digest, "scan": {"report_sha256": verify.sha256(report)},
        }
        receipt = self.json("release.json", release)
        receipt_hash = verify.sha256(receipt)
        self.assertEqual(verify.evidence(self.directory, receipt_hash, dispatch()), digest)
        for context in (dispatch(ROOT_COMMIT=SOURCE), dispatch(SOURCE_COMMIT=ROOT), dispatch(SOURCE_BRANCH="main")):
            with self.assertRaisesRegex(ValueError, "does not bind"):
                verify.evidence(self.directory, receipt_hash, context)
        self.json("vulnerabilities.json", {"Results": ["different report"]})
        with self.assertRaisesRegex(ValueError, "Trivy report"):
            verify.evidence(self.directory, receipt_hash, dispatch())

    def test_referrer_rejects_rebound_image_and_substituted_scan(self):
        image, release, scan = [f"sha256:{pair * 32}" for pair in ("a1", "b2", "c3")]
        manifest = {"schemaVersion": 2, "artifactType": "application/vnd.aots.synthetic-dashboard.release.v1",
                    "subject": {"digest": image, "mediaType": verify.INDEX}, "layers": [
                        {"mediaType": "application/json", "digest": digest,
                         "annotations": {"org.opencontainers.image.title": name}}
                        for name, digest in (("release.json", release), ("vulnerabilities.json", scan))]}
        verify.referrer(manifest, image, release, scan)
        with self.assertRaisesRegex(ValueError, "does not bind"):
            verify.referrer(manifest, release, release, scan)
        manifest["layers"][1]["digest"] = release
        with self.assertRaisesRegex(ValueError, "does not bind"):
            verify.referrer(manifest, image, release, scan)

    def test_scan_rejects_stale_advisories_wrong_config_and_unfixed_high(self):
        config = self.oci()[1]
        db = self.json("db.json", {"UpdatedAt": "2026-12-01T00:00:00Z"})
        evidence = {"Metadata": {"ImageID": config, "OS": {"Family": "alpine"}}, "Results": [
            {"Class": "os-pkgs", "Type": "alpine", "Packages": [{"Name": pkg} for pkg in ("nginx", "libarrow", "zstd-libs")]},
            {"Class": "lang-pkgs", "Type": "python-pkg", "Packages": [{"Name": pkg} for pkg in
             ("dash", "fastapi", "gunicorn", "mapbox_vector_tile", "uvicorn")]},
        ]}
        report = self.json("scan.json", evidence)
        verify.scan(report, db, config, NOW)
        with self.assertRaisesRegex(ValueError, "smoke-tested"):
            verify.scan(report, db, self.oci()[0], NOW)
        with self.assertRaisesRegex(ValueError, "not fresh"):
            verify.scan(report, db, config, NOW.replace(day=5))
        evidence["Results"][0]["Vulnerabilities"] = [{"Severity": "HIGH", "FixedVersion": ""}]
        with self.assertRaisesRegex(ValueError, "blocked vulnerabilities"):
            verify.scan(self.json("scan.json", evidence), db, config, NOW)

    def test_smoke_privacy_rejects_canary_even_with_bounded_access_outcomes(self):
        rows = []
        for method, route, status, upstream in (("GET", "dash", "200", "200"), ("GET", "health", "200", "200"),
                                                ("GET", "tiles", "200", "200"), ("POST", "dash", "500", "500"),
                                                ("GET", "tiles", "504", "504"), ("GET", "unknown", "400", "-")):
            rows.append({"time": "0", "connection": "1", "method": method, "route": route, "status": status,
                         "upstream_status": upstream, "request_time": "0", "upstream_time": "0"})
        log = self.directory / "container.log"
        bounded = "Synthetic Dash request failed\n" + "\n".join(map(json.dumps, rows))
        log.write_text(bounded, encoding="utf-8")
        verify.privacy(log)
        for canary in (CANARIES["cookie"], AUTH_TOKEN, CANARIES["wrong-user"], CANARIES["wrong-password"],
                       WRONG_AUTH_TOKEN):
            with self.subTest(canary=canary):
                log.write_text(bounded + "\n" + canary, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "disclosed a privacy canary"):
                    verify.privacy(log)
