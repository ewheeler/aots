"""Verify the exact dashboard image, its scan, release evidence, and OIDC claims."""

import base64
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from check_release import (
    ENVIRONMENT, MAIN, ROOT_OWNER_ID, ROOT_REPOSITORY, ROOT_REPOSITORY_ID, SOURCE_OWNER_ID,
    SOURCE_REPOSITORY_ID, SOURCE_URL, WORKFLOW_REF, require,
)
from smoke import AUTH_CANARIES, CANARIES

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
SPDX = "https://spdx.dev/Document"
SLSA = "https://slsa.dev/provenance/v0.2"
ARTIFACT_TYPE = "application/vnd.aots.synthetic-dashboard.release.v1"
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "api://AzureADTokenExchange"
SUBJECT = (f"repository_owner_id:{ROOT_OWNER_ID}:repository_id:{ROOT_REPOSITORY_ID}:workflow_ref:{WORKFLOW_REF}"
           f":environment:{ENVIRONMENT}:event_name:workflow_dispatch")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def json_file(path):
    return json.loads(path.read_bytes())


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def blob_path(digest):
    require(DIGEST.fullmatch(digest), "Invalid OCI digest")
    return Path("blobs/sha256") / digest[7:]


def verify_provenance(predicate, commit):
    # The context is fetched by BuildKit from Git, not a local context with client-supplied VCS labels.
    # Require both actual Git material and the remote build configuration to match the dispatched commit.
    uri = f"{SOURCE_URL}.git#{commit}"
    config_source = predicate["invocation"]["configSource"]
    require(predicate["buildType"] == "https://mobyproject.org/buildkit@v1" and config_source["uri"] == uri and
            config_source["digest"] == {"sha1": commit} and config_source["entryPoint"] == "Dockerfile.synthetic",
            "BuildKit did not use the exact upstream Git context and synthetic Dockerfile")
    require(any(material["uri"] == uri and material["digest"] == {"sha1": commit}
                for material in predicate["materials"]), "BuildKit provenance lacks the exact upstream Git material")


def image(layout, index_digest, commit):
    root = json_file(layout / "index.json")
    (top,) = root["manifests"]
    require(root["schemaVersion"] == 2 and top["digest"] == index_digest, "Unexpected OCI layout root")

    def blob(descriptor, media_type):
        digest = descriptor["digest"]
        relative = blob_path(digest)
        require(descriptor["mediaType"] == media_type, "Unexpected OCI descriptor type")
        path = layout / relative
        require(path.stat().st_size == descriptor["size"] and sha256(path) == digest[7:],
                "OCI blob size or digest mismatch")
        return relative

    def manifest(descriptor, media_type):
        result = json_file(layout / blob(descriptor, media_type))
        require(result["schemaVersion"] == 2 and result["mediaType"] == media_type, "Unexpected OCI manifest type")
        return result

    platform, attestation = manifest(top, INDEX)["manifests"]
    require(platform["platform"] == {"os": "linux", "architecture": "amd64"} and
            attestation["platform"] == {"os": "unknown", "architecture": "unknown"} and
            attestation["annotations"]["vnd.docker.reference.type"] == "attestation-manifest" and
            attestation["annotations"]["vnd.docker.reference.digest"] == platform["digest"],
            "Expected one linux/amd64 image with its BuildKit attestation manifest")
    runnable = manifest(platform, MANIFEST)
    config = blob(runnable["config"], CONFIG)
    cfg = json_file(layout / config)
    runtime = cfg["config"]
    require(cfg["os"] == "linux" and cfg["architecture"] == "amd64" and runtime["User"] == "65532:65532" and
            runtime["Entrypoint"] == ["/bin/bash", "/app/synthetic_entrypoint.sh"] and not runtime.get("Cmd"),
            "Unexpected runtime platform, user, entrypoint or command")
    layers = [blob(layer, "application/vnd.oci.image.layer.v1.tar+gzip") for layer in runnable["layers"]]
    require(layers and len(layers) == len(cfg["rootfs"]["diff_ids"]), "Missing runnable image layers")

    attached = manifest(attestation, MANIFEST)
    blob(attached["config"], CONFIG)
    statements = {}
    for descriptor in attached["layers"]:
        kind = descriptor["annotations"]["in-toto.io/predicate-type"]
        require(kind not in statements, "Duplicate attestation predicate")
        statement = json_file(layout / blob(descriptor, "application/vnd.in-toto+json"))
        require(statement["_type"] in ("https://in-toto.io/Statement/v0.1", "https://in-toto.io/Statement/v1") and
                statement["predicateType"] == kind and statement["subject"] and
                all(subject["digest"]["sha256"] == platform["digest"][7:] for subject in statement["subject"]),
                "Attestation does not name the verified platform manifest")
        statements[kind] = statement["predicate"]
    require(statements.keys() == {SPDX, SLSA}, "Expected exactly one SPDX SBOM and one SLSA provenance statement")
    sbom = statements[SPDX]
    require(sbom["spdxVersion"].startswith("SPDX-") and isinstance(sbom["packages"], list) and sbom["packages"],
            "Missing SPDX package inventory")
    verify_provenance(statements[SLSA], commit)
    return runnable["config"]["digest"], platform["digest"], config, layers


def archive(layout, digest, commit, ids):
    image_id, platform_digest, config, layers = image(layout, digest, commit)
    ids.write_text(f"{image_id} {platform_digest}\n", encoding="utf-8")
    # Repackage the verified config and layers for Docker without rebuilding or retagging.
    manifest = json.dumps([{"Config": str(config), "RepoTags": [], "Layers": list(map(str, layers))}]).encode()
    desc = tarfile.TarInfo("manifest.json")
    desc.size = len(manifest)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as output:
        output.addfile(desc, io.BytesIO(manifest))
        for relative in dict.fromkeys([config, *layers]):
            output.add(layout / relative, arcname=str(relative), recursive=False)


def scan(report, db, image_id, now):
    evidence = json_file(report)
    updated = datetime.fromisoformat(json_file(db)["UpdatedAt"])
    age = now - updated
    require(-timedelta(minutes=5) <= age <= timedelta(hours=48), "Trivy advisory database is not fresh")
    require(evidence["Metadata"]["ImageID"] == image_id and evidence["Metadata"]["OS"]["Family"] == "alpine",
            "Trivy does not identify the smoke-tested Alpine candidate")
    results = evidence["Results"]
    apk = {p["Name"] for r in results if r["Class"] == "os-pkgs" for p in r.get("Packages", [])}
    python = {re.sub(r"[-_.]+", "-", p["Name"].lower()) for r in results if r["Type"] == "python-pkg"
              for p in r.get("Packages", [])}
    require({"nginx", "libarrow", "zstd-libs"} <= apk and
            {"dash", "fastapi", "gunicorn", "mapbox-vector-tile", "uvicorn"} <= python,
            "Trivy did not inventory the expected dashboard OS and Python packages")
    require(not any(r.get("Vulnerabilities") for r in results), "Trivy reported blocked vulnerabilities")


def privacy(log):
    text = log.read_text(encoding="utf-8")
    require(not any(canary in text for canary in (*CANARIES.values(), *AUTH_CANARIES)),
            "Container output disclosed a privacy canary")
    require("Synthetic Dash request failed" in text, "No sanitized Dash failure diagnostic in container output")
    outcomes = set()
    for line in text.splitlines():
        if line.startswith('{"time":'):
            access = json.loads(line)
            require(access.keys() == {"time", "connection", "method", "route", "status", "upstream_status",
                                      "request_time", "upstream_time"}, "Unexpected fields in dashboard access log")
            outcomes.add(tuple(access[key] for key in ("method", "route", "status", "upstream_status")))
    require({("GET", "dash", "200", "200"), ("GET", "health", "200", "200"),
             ("GET", "tiles", "200", "200"), ("POST", "dash", "500", "500"),
             ("GET", "tiles", "504", "504")} <= outcomes,
            "Missing structured success and failure outcomes in container output")
    require(any(row[2] == "400" for row in outcomes), "Malformed request did not produce a bounded access outcome")


def verify_oidc(claims, context):
    # Entra validates the signature and independently requires the exact root subject.
    require(all(claims.get(key) == value for key, value in {
        "iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "repository": ROOT_REPOSITORY,
        "repository_id": str(ROOT_REPOSITORY_ID), "repository_owner_id": str(ROOT_OWNER_ID),
        "workflow_ref": WORKFLOW_REF, "workflow_sha": context["ROOT_COMMIT"], "sha": context["ROOT_COMMIT"],
        "ref": MAIN, "environment": ENVIRONMENT, "event_name": "workflow_dispatch", "run_id": context["GITHUB_RUN_ID"],
        "run_attempt": "1", "runner_environment": "github-hosted",
    }.items()), "GitHub OIDC assertion does not match the exact dashboard release identity")


def evidence(directory, expected_hash, context):
    path = directory / "release.json"
    require(sha256(path) == expected_hash, "Candidate release evidence changed after validation")
    release = json_file(path)
    require(release["schema_version"] == "synthetic-dashboard-release-v1" and release["source"] == SOURCE_URL and
            release["source_owner_id"] == SOURCE_OWNER_ID and release["source_repository_id"] == SOURCE_REPOSITORY_ID and
            release["source_commit"] == context["SOURCE_COMMIT"] and release["source_branch"] == context["SOURCE_BRANCH"] and
            release["workflow"] == {"ref": WORKFLOW_REF, "commit": context["ROOT_COMMIT"],
                                    "run_id": context["GITHUB_RUN_ID"], "run_attempt": 1} and
            release["scan"]["report_sha256"] == sha256(directory / "vulnerabilities.json"),
            "Candidate evidence does not bind this root workflow, upstream source and Trivy report")
    digest = release["image_digest"]
    require(sha256(directory / "image" / blob_path(digest)) == digest[7:], "Candidate OCI index changed")
    return digest


def referrer(manifest, image_digest, release_digest, scan_digest):
    require(manifest["schemaVersion"] == 2 and manifest["artifactType"] == ARTIFACT_TYPE and
            manifest["subject"]["digest"] == image_digest and manifest["subject"]["mediaType"] == INDEX and
            len(manifest["layers"]) == 2 and all(layer["mediaType"] == "application/json" for layer in manifest["layers"]) and
            {layer["annotations"]["org.opencontainers.image.title"]: layer["digest"] for layer in manifest["layers"]} ==
            {"release.json": release_digest, "vulnerabilities.json": scan_digest},
            "Registry referrer does not bind the released image, review and scan")


def main():
    mode, *args = sys.argv[1:]
    if mode == "archive":
        layout, digest, commit, ids = args
        archive(Path(layout), digest, commit, Path(ids))
    elif mode == "scan":
        scan(Path(args[0]), Path(args[1]), args[2], datetime.now(timezone.utc))
    elif mode == "privacy":
        privacy(Path(args[0]))
    elif mode == "oidc":
        _, payload, _ = sys.stdin.read().split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        verify_oidc(claims, os.environ)
    elif mode == "evidence":
        print(evidence(Path(args[0]), args[1], os.environ))
    elif mode == "referrer":
        referrer(json_file(Path(args[0])), *args[1:])
    else:
        raise ValueError("Unknown dashboard verification mode")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        if sys.argv[1:] == ["oidc"]:
            raise SystemExit("GitHub OIDC assertion does not match the exact dashboard release identity.") from None
        message = str(error) if type(error) is ValueError else type(error).__name__
        raise SystemExit(f"Dashboard verification failed: {message}") from None
