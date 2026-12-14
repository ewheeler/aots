"""Focused offline regressions for the protected operational release boundary."""

import copy
import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import smoke
import verify as v

COMMIT = "35" * 20
OTHER = "74" * 20
NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def provenance(role, commit=COMMIT):
    git_uri = f"{role.url}#{commit}"
    config_uri = f"{git_uri}:{role.subdir}" if role.subdir else git_uri
    return {"buildType": "https://mobyproject.org/buildkit@v1",
            "invocation": {"configSource": {"uri": config_uri, "digest": {"sha1": commit},
                                            "entryPoint": role.dockerfile}},
            "materials": [{"uri": git_uri, "digest": {"sha1": commit}}]}


def spdx_fixture(role):
    doc_id, root_id, file_id = "SPDXRef-DOCUMENT", "SPDXRef-DocumentRoot-Directory-sbom", "SPDXRef-File-aots-gateway"

    def pkg(name, version=None, purl=None):
        record = {"name": name, "SPDXID": f"SPDXRef-Package-{name}", "downloadLocation": "NOASSERTION"}
        if version:
            record["versionInfo"] = version
        if purl:
            record["externalRefs"] = [{"referenceCategory": "PACKAGE-MANAGER", "referenceType": "purl",
                                       "referenceLocator": purl}]
        return record

    def relates(source, kind, target):
        return {"spdxElementId": source, "relationshipType": kind, "relatedSpdxElement": target}

    packages = [pkg(name, "1.0") for name in sorted(role.os_packages)]
    relationships = [relates(doc_id, "DESCRIBES", root_id)]
    files = []
    if role.subdir:
        runtime = pkg("stdlib", "go1.26.12", "pkg:golang/stdlib@1.26.12")
        packages.append(runtime)
        files.append({"SPDXID": file_id, "fileName": "usr/local/bin/aots-gateway"})
        relationships.append(relates(runtime["SPDXID"], "OTHER", file_id))
    else:
        for name in ("dash", "fastapi", "gunicorn", "mapbox_vector_tile", "snowflake-connector-python", "uvicorn"):
            packages.append(pkg(name.replace("_", "-"), "1.0", f"pkg:pypi/{name.replace('_', '-')}@1.0"))
    relationships.extend(relates(root_id, "CONTAINS", pkg["SPDXID"]) for pkg in packages)
    return {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": doc_id, "name": "sbom",
            "documentNamespace": "https://anchore.com/syft/dir/sbom-offline-fixture",
            "creationInfo": {"created": "2026-12-14T18:28:16Z", "creators": ["Tool: syft-v1.51.0"]},
            "files": files, "relationships": relationships,
            "packages": [{"name": "sbom", "SPDXID": root_id, "downloadLocation": "NOASSERTION"}, *packages]}


def image_fixture(directory, name, *, wrong_subject=False, missing_sbom=False):
    role = v.ROLES[name]
    (directory / "blobs" / "sha256").mkdir(parents=True)

    def put(data, media_type, **fields):
        body = data if isinstance(data, bytes) else v.canonical(data).encode()
        digest = sha256(body)
        (directory / v.blob_path(digest)).write_bytes(body)
        return {"digest": digest, "size": len(body), "mediaType": media_type, **fields}

    def manifest(config, layers, **fields):
        return put({"schemaVersion": 2, "mediaType": v.MANIFEST, "config": config, "layers": layers}, v.MANIFEST, **fields)

    layer_tar = io.BytesIO()
    with tarfile.open(fileobj=layer_tar, mode="w") as archive:
        data = b"offline fixture\n"
        file = tarfile.TarInfo("fixture.txt")
        file.size = len(data)
        archive.addfile(file, io.BytesIO(data))
    layer = layer_tar.getvalue()
    diff_ids = [sha256(layer)]
    linux = {"os": "linux", "architecture": "amd64"}
    cfg = put({**linux, "rootfs": {"type": "layers", "diff_ids": diff_ids}, "config": (
        {"Entrypoint": ["/usr/local/bin/aots-gateway"], "User": "101:101"} if role.subdir else
        {"Cmd": ["/app/entrypoint.sh"], "WorkingDir": "/app"}
    )}, v.CONFIG)
    platform = manifest(cfg, [put(gzip.compress(layer, mtime=0), v.GZIP)], platform=linux)

    def statement(kind, predicate):
        subject = "ff" * 32 if wrong_subject else platform["digest"][7:]
        return put({"_type": "https://in-toto.io/Statement/v1", "subject": [{"name": "fixture", "digest": {"sha256": subject}}],
                    "predicateType": kind, "predicate": predicate}, v.INTOTO, annotations={"in-toto.io/predicate-type": kind})

    statements = [statement(v.SLSA, provenance(role))]
    if not missing_sbom:
        statements.append(statement(v.SPDX, spdx_fixture(role)))
    attestation = manifest(put({}, v.CONFIG), statements, platform={"os": "unknown", "architecture": "unknown"},
                           annotations={"vnd.docker.reference.type": "attestation-manifest",
                                        "vnd.docker.reference.digest": platform["digest"]})
    root = put({"schemaVersion": 2, "mediaType": v.INDEX, "manifests": [platform, attestation]}, v.INDEX)
    (directory / "index.json").write_text(v.canonical({"schemaVersion": 2, "manifests": [root]}))
    (directory / "oci-layout").write_text(v.canonical({"imageLayoutVersion": "1.0.0"}))
    return root, platform, cfg, diff_ids


def scan_fixture(role):
    target = "usr/local/bin/aots-gateway"
    lang_type = "gobinary" if role.subdir else "python-pkg"
    lang_packages = ["stdlib"] if role.subdir else [
        "Dash", "FastAPI", "gunicorn", "mapbox_vector_tile", "snowflake-connector-python", "uvicorn",
    ]
    image_id, diff_ids = "sha256:" + "42" * 32, ["sha256:" + "17" * 32]
    return {
        "SchemaVersion": 2, "Trivy": {"Version": v.SCANNER}, "ArtifactType": "container_image",
        "Metadata": {"ImageID": image_id, "DiffIDs": diff_ids, "OS": {"Family": role.os_family}},
        "Results": [{"Class": "os-pkgs", "Type": role.os_family, "Target": f"fixture ({role.os_family})",
                     "Packages": [{"Name": pkg, "Version": "1.0"} for pkg in sorted(role.os_packages)]},
                    {"Class": "lang-pkgs", "Type": lang_type, "Target": target,
                     "Packages": [{"Name": pkg, "Version": "1.0"} for pkg in lang_packages]}],
    }, {"Version": 2, "UpdatedAt": (NOW - timedelta(hours=2)).isoformat(),
        "NextUpdate": (NOW + timedelta(hours=2)).isoformat()}, image_id, diff_ids


class ArtifactTest(unittest.TestCase):
    def test_provenance_requires_commit_context_subdir_and_dockerfile(self):
        for name, role in v.ROLES.items():
            with self.subTest(name=name):
                valid = provenance(role)
                v.verify_provenance(valid, role, COMMIT)
                for field, value in (("uri", "file:///checkout"), ("digest", {"sha1": OTHER}),
                                     ("entryPoint", "Dockerfile.synthetic")):
                    invalid = copy.deepcopy(valid)
                    invalid["invocation"]["configSource"][field] = value
                    with self.assertRaises(ValueError):
                        v.verify_provenance(invalid, role, COMMIT)
                invalid = copy.deepcopy(valid)
                invalid["materials"].append({"uri": "https://example.invalid/other.git", "digest": {"sha256": "1" * 64}})
                with self.assertRaises(ValueError):
                    v.verify_provenance(invalid, role, COMMIT)
                invalid["materials"] = provenance(role, OTHER)["materials"]
                with self.assertRaises(ValueError):
                    v.verify_provenance(invalid, role, COMMIT)
        role = v.ROLES["gateway"]
        invalid = provenance(role)
        invalid["invocation"]["configSource"]["uri"] = invalid["materials"][0]["uri"]
        with self.assertRaises(ValueError):
            v.verify_provenance(invalid, role, COMMIT)

    def test_layout_rejects_swapped_attestations_missing_sbom_and_blob_mutation(self):
        role = v.ROLES["gateway"]
        for overrides in ({"wrong_subject": True}, {"missing_sbom": True}):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                index, *_ = image_fixture(directory, "gateway", **overrides)
                with self.assertRaises(ValueError):
                    v.verify_layout(directory, index["digest"], role, COMMIT)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            index, platform, config, diff_ids = image_fixture(directory, "gateway")
            metadata, _, config_path, _, layers = v.verify_layout(directory, index["digest"], role, COMMIT)
            self.assertEqual((metadata["platform_manifest_digest"], config_path, layers),
                             (platform["digest"], v.blob_path(config["digest"]), diff_ids))
            path = directory / config_path
            path.write_bytes(path.read_bytes().replace(b"101", b"102"))
            with self.assertRaisesRegex(ValueError, "hash"):
                v.verify_layout(directory, index["digest"], role, COMMIT)

    def test_spdx_rejects_malformed_documents_unversioned_packages_and_missing_app_dependencies(self):
        for name, role in v.ROLES.items():
            valid = spdx_fixture(role)
            v.verify_sbom(valid, role)
            invalid = copy.deepcopy(valid)
            invalid["dataLicense"] = "NOASSERTION"
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "document identity"):
                v.verify_sbom(invalid, role)
            invalid = copy.deepcopy(valid)
            invalid["packages"][1].pop("versionInfo")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "versioned SPDX operating system"):
                v.verify_sbom(invalid, role)
            invalid = copy.deepcopy(valid)
            invalid["packages"] = invalid["packages"][:len(role.os_packages) + 1]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "gateway binary|dashboard Python"):
                v.verify_sbom(invalid, role)
            invalid = copy.deepcopy(valid)
            invalid["packages"][-1].pop("versionInfo")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "gateway binary|dashboard Python"):
                v.verify_sbom(invalid, role)
        unrelated_binary = spdx_fixture(v.ROLES["gateway"])
        unrelated_binary["files"][0]["fileName"] = "usr/bin/unrelated"
        with self.assertRaisesRegex(ValueError, "gateway binary"):
            v.verify_sbom(unrelated_binary, v.ROLES["gateway"])
        wrong_ecosystem = spdx_fixture(v.ROLES["dashboard"])
        wrong_ecosystem["packages"][-1]["externalRefs"][0]["referenceLocator"] = "pkg:deb/uvicorn@1.0"
        with self.assertRaisesRegex(ValueError, "dashboard Python"):
            v.verify_sbom(wrong_ecosystem, v.ROLES["dashboard"])

    def test_missing_email_requires_both_gateway_and_origin_policies(self):
        origin = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
        gateway = (
            "sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; img-src data:; frame-ancestors 'self'; "
            "base-uri 'none'; form-action 'none'"
        )
        headers = {"content-type": "text/plain; charset=utf-8", "x-content-type-options": "nosniff",
                   "cache-control": "no-store", "content-security-policy": f"{origin}, {gateway}"}
        smoke.verify_missing_email(404, headers, via_gateway=True)
        for status, overrides in ((404, {"content-security-policy": gateway}),
                                  (404, {"content-type": "text/html"}), (200, {})):
            with self.subTest(status=status, overrides=overrides), self.assertRaises(smoke.SmokeError):
                smoke.verify_missing_email(status, {**headers, **overrides}, via_gateway=True)

    def test_distinguishes_containerd_target_from_classic_image_id(self):
        cfg, platform = "sha256:" + "21" * 32, "sha256:" + "89" * 32
        tag = "localhost/offline:smoke"
        expected = {"image": {"image_config_digest": cfg, "platform_manifest_digest": platform},
                    "diff_ids": ["sha256:" + "31" * 32]}
        fields = {"RepoTags": [tag], "Os": "linux", "Architecture": "amd64",
                  "RootFS": {"Type": "layers", "Layers": expected["diff_ids"]}}
        self.assertEqual(v.verify_daemon({**fields, "Id": cfg}, expected, tag), cfg)
        containerd = {**fields, "Id": platform, "Descriptor": {"mediaType": v.MANIFEST, "digest": platform}}
        self.assertEqual(v.verify_daemon(containerd, expected, tag), platform)
        with self.assertRaises(ValueError):
            v.verify_daemon({**containerd, "Id": cfg}, expected, tag)
        with self.assertRaises(ValueError):
            v.verify_daemon({**containerd, "RootFS": {"Type": "layers", "Layers": [platform]}}, expected, tag)

    def test_scan_blocks_unfixed_eol_stale_database_and_missing_package_coverage(self):
        for role in v.ROLES.values():
            report, db, image_id, diff_ids = scan_fixture(role)
            v.verify_scan(report, db, role, image_id, diff_ids, NOW)
            for case in ("unfixed", "eol", "incomplete", "wrong-runtime"):
                invalid = copy.deepcopy(report)
                if case == "unfixed":
                    invalid["Results"][0]["Vulnerabilities"] = [{"Severity": "HIGH", "FixedVersion": ""}]
                elif case == "eol":
                    invalid["Metadata"]["OS"]["EOSL"] = True
                elif case == "incomplete":
                    invalid["Results"].pop()
                else:
                    invalid["Metadata"]["DiffIDs"] = [image_id]
                with self.subTest(role=role.repo, case=case), self.assertRaises(ValueError):
                    v.verify_scan(invalid, db, role, image_id, diff_ids, NOW)
            with self.assertRaisesRegex(ValueError, "stale"):
                v.verify_scan(report, {**db, "NextUpdate": (NOW - timedelta(hours=1)).isoformat()}, role,
                              image_id, diff_ids, NOW)

    def test_oidc_rejects_wrong_runtime_or_expired_assertion(self):
        now = int(NOW.timestamp())
        context = {"ROOT_COMMIT": COMMIT, "GITHUB_RUN_ID": "274"}
        subject = (
            "repository_owner_id:15692:repository_id:1260292823:"
            "workflow_ref:ewheeler/aots/.github/workflows/operational-dashboard-release.yml@refs/heads/main:"
            "environment:operational-dashboard-release:event_name:workflow_dispatch"
        )
        claims = {
            "iss": "https://token.actions.githubusercontent.com", "aud": v.AUDIENCE, "sub": subject,
            "repository": v.ROOT, "repository_id": "1260292823", "repository_owner_id": "15692",
            "workflow_ref": v.WORKFLOW_REF, "workflow_sha": COMMIT, "sha": COMMIT, "ref": "refs/heads/main",
            "environment": v.ENVIRONMENT, "event_name": "workflow_dispatch", "run_id": "274", "run_attempt": "1",
            "runner_environment": "github-hosted", "iat": now - 30, "nbf": now - 30, "exp": now + 270,
        }
        v.verify_oidc(claims, context, NOW)
        default_subject = "repo:ewheeler/aots:environment:operational-dashboard-release"
        for field, value in (("sha", OTHER), ("sub", default_subject), ("run_attempt", "2"), ("exp", now - 1)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                v.verify_oidc({**claims, field: value}, context, NOW)

    def test_referrer_rejects_other_image_or_role_scan(self):
        index_digest, release_digest, scan = "sha256:" + "7c" * 32, "sha256:" + "40" * 32, "21" * 32
        evidence = {"images": {"gateway": {"index_digest": index_digest, "index_size": 500, "scan_sha256": scan}}}
        layers = [{"digest": digest, "size": size, "mediaType": "application/json",
                   "annotations": {"org.opencontainers.image.title": name}}
                  for name, digest, size in (("release.json", release_digest, 1000), ("gateway-trivy.json", f"sha256:{scan}", 2000))]
        manifest = {"schemaVersion": 2, "mediaType": v.MANIFEST, "artifactType": v.ARTIFACT_TYPE,
                    "subject": {"mediaType": v.INDEX, "digest": index_digest, "size": 500}, "layers": layers}
        v.verify_referrer(manifest, "gateway", evidence, release_digest, 1000, 2000)
        with self.assertRaises(ValueError):
            v.verify_referrer({**manifest, "subject": {**manifest["subject"], "digest": release_digest}},
                              "gateway", evidence, release_digest, 1000, 2000)
        layers[1]["annotations"]["org.opencontainers.image.title"] = "dashboard-trivy.json"
        with self.assertRaises(ValueError):
            v.verify_referrer(manifest, "gateway", evidence, release_digest, 1000, 2000)


class SmokePrivacyTest(unittest.TestCase):
    def setUp(self):
        requests = (
            ("health", "GET", "200", ""), ("dashboard", "GET", "401", ""), ("dashboard", "GET", "200", "200"),
            ("dash_asset", "POST", "500", "500"), ("stored_email", "GET", "404", "404"),
            ("map", "GET", "200", "200"), ("dashboard", "GET", "400", ""),
        )
        records = [{"component": "gateway", "event": "request", "route": route, "method": method, "status": status,
                    "upstream_status": upstream, "duration": "0.003", "tile_health": "200", "dash_health": "200"}
                   for route, method, status, upstream in requests]
        records.append({"component": "gateway", "source": "nginx", "level": "error", "event": "auth_rejected"})
        self.gateway = "\n".join(map(json.dumps, records))
        self.origin = "\n".join(f"component=nginx severity=INFO event=request status={status} duration_s=0.001 "
                                f"upstream_status={status} upstream_duration_s=0.001" for status in ("200", "404", "500"))
        self.origin += "\ncomponent=gunicorn severity=ERROR event=request status=500 duration_s=0.012345"

    def test_safe_records_require_actual_failure_outcomes(self):
        smoke.verify_privacy(self.gateway, self.origin)
        with self.assertRaisesRegex(smoke.SmokeError, "diagnostics"):
            smoke.verify_privacy(self.gateway, self.origin.replace("status=500", "status=200"))
        with self.assertRaisesRegex(smoke.SmokeError, "skipped"):
            smoke.verify_privacy(self.gateway.replace('"tile_health": "200"', '"tile_health": "503"'), self.origin)

    def test_rejects_request_values_and_raw_native_diagnostics(self):
        for value in (smoke.AUTH, smoke.WRONG_AUTH, smoke.CANARIES["query"], smoke.CANARIES["callback"]):
            with self.subTest(value=value), self.assertRaisesRegex(smoke.SmokeError, "canary"):
                smoke.verify_privacy(self.gateway, self.origin + " " + value)
        with self.assertRaisesRegex(smoke.SmokeError, "log fields"):
            smoke.verify_privacy(self.gateway, self.origin + "\nnginx: unrelated native text")


if __name__ == "__main__":
    unittest.main()
