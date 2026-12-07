"""Verify the forecast OCI candidate, offline smoke, scan and release evidence."""

import csv
import hashlib
import io
import json
import math
import os
import re
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gate import ROOT, SOURCE, UPSTREAM_ID, UPSTREAM_OWNER_ID, WORKFLOW, dispatch, require

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
IN_TOTO = "application/vnd.in-toto+json"
SPDX = "https://spdx.dev/Document"
SLSA = "https://slsa.dev/provenance/v0.2"
BUILD_TYPE = "https://mobyproject.org/buildkit@v1"
REPOSITORY = "synthetic-forecast"
SCHEMA = "synthetic-forecast-release-v2"
ARTIFACT_TYPE = "application/vnd.aots.synthetic-forecast.release.v2"


def json_file(path):
    return json.loads(path.read_bytes())


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_digest(digest):
    return bool(re.fullmatch(r"sha256:[0-9a-f]{64}", digest))


def verify_provenance(predicate, commit):
    # The remote context is resolved by the builder itself. Client-injected VCS
    # metadata is not an acceptable substitute for the observed Git material.
    uris = {f"{repo}{ref}" for repo in (SOURCE, SOURCE + ".git") for ref in ("", "#" + commit)}
    source = predicate["invocation"]["configSource"]
    require(predicate["buildType"] == BUILD_TYPE and source["entryPoint"] == "Dockerfile.synthetic" and
            source["uri"] in uris and source["digest"] == {"sha1": commit} and
            any(m.get("uri") in uris and m.get("digest") == {"sha1": commit} for m in predicate["materials"]),
            "BuildKit provenance does not resolve the expected upstream Git commit and Dockerfile.")


def image(layout, index_digest, commit):
    root = json_file(layout / "index.json")
    (top,) = root["manifests"]
    require(root["schemaVersion"] == 2 and top["digest"] == index_digest, "Unexpected OCI layout root")

    def blob(descriptor, media_type):
        digest = descriptor["digest"]
        require(is_digest(digest) and descriptor["mediaType"] == media_type, "Unexpected OCI descriptor")
        relative = Path("blobs/sha256") / digest[7:]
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
    require(cfg["os"] == "linux" and cfg["architecture"] == "amd64" and cfg["config"]["User"] == "65532:65532" and
            cfg["config"]["Entrypoint"] == ["python", "synthetic_forecast.py"],
            "Unexpected runtime platform, user or entrypoint")
    layers = [blob(layer, "application/vnd.oci.image.layer.v1.tar+gzip") for layer in runnable["layers"]]
    require(layers and len(layers) == len(cfg["rootfs"]["diff_ids"]), "Missing runnable image layers")

    attached = manifest(attestation, MANIFEST)
    blob(attached["config"], CONFIG)
    statements = {}
    for descriptor in attached["layers"]:
        kind = descriptor["annotations"]["in-toto.io/predicate-type"]
        require(kind not in statements, "Duplicate attestation predicate")
        statement = json_file(layout / blob(descriptor, IN_TOTO))
        require(statement["_type"] in ("https://in-toto.io/Statement/v0.1", "https://in-toto.io/Statement/v1") and
                statement["predicateType"] == kind and statement["subject"] and
                all(s["digest"]["sha256"] == platform["digest"][7:] for s in statement["subject"]),
                "Attestation does not name the verified platform manifest")
        statements[kind] = statement["predicate"], descriptor["digest"]
    require(statements.keys() == {SPDX, SLSA}, "Expected exactly one SPDX SBOM and one SLSA provenance statement")
    sbom, _ = statements[SPDX]
    require(sbom["spdxVersion"].startswith("SPDX-") and isinstance(sbom["packages"], list) and sbom["packages"],
            "Missing SPDX package inventory")
    provenance, provenance_digest = statements[SLSA]
    verify_provenance(provenance, commit)
    ids = runnable["config"]["digest"], platform["digest"], provenance_digest
    return ids, config, layers


def docker_archive(layout, config, layers):
    # Transfer the selected config and existing layers verbatim, never rebuild.
    # Docker also checks the uncompressed layer diff IDs.
    manifest = json.dumps([{"Config": str(config), "RepoTags": [], "Layers": list(map(str, layers))}]).encode()
    info = tarfile.TarInfo("manifest.json")
    info.size = len(manifest)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        archive.addfile(info, io.BytesIO(manifest))
        for relative in dict.fromkeys([config, *layers]):
            archive.add(layout / relative, arcname=str(relative), recursive=False)


def smoke_summary(log):
    prefix = "FORECAST_SYNTHETIC_RESULT "
    (line,) = (line for line in log.read_text().splitlines() if line.startswith(prefix))
    summary = json.loads(line[len(prefix):])
    require(re.fullmatch(r"synthetic-forecast-[a-z0-9_]{8}", summary["run_id"]) and
            re.fullmatch(r"[a-zA-Z0-9_.-]+\.csv", summary["track_csv"]), "Invalid forecast output path")
    return summary


def smoke(log, output):
    summary = smoke_summary(log)
    track, report, source = (output / name for name in (summary["track_csv"], "summary.json", "synthetic-tc-bufr-v1.bufr4"))
    require(all(p.is_file() and not p.is_symlink() for p in (track, report, source)),
            "Missing regular forecast output artifacts")
    require(summary == json_file(report) and summary["track_csv_sha256"] == sha256(track),
            "Forecast summary and artifact do not match the container result")
    require(summary["fixture"] == "synthetic-tc-bufr-v1" and summary["track_id"] == "SYNTHETIC" and
            summary["forecast_time"] == "2000-01-01 00:00:00" and summary["record_count"] == 4 and
            summary["ensemble_members"] == [1, 2] and summary["lead_hours"] == [0, 12] and
            math.isclose(summary["max_wind_knots"], 69.984, abs_tol=0.001), "Unexpected synthetic forecast summary")
    with source.open("rb") as fixture:
        for _ in range(2):
            header = fixture.read(8)
            length = int.from_bytes(header[4:7], "big")
            require(header[:4] == b"BUFR" and header[7:] == b"\x04" and length >= 12, "Missing synthetic BUFR4 message")
            fixture.seek(length - 12, io.SEEK_CUR)
            require(fixture.read(4) == b"7777", "Incomplete synthetic BUFR4 message")
        require(not fixture.read(1), "Unexpected extra synthetic BUFR data")
    with track.open(newline="") as stream:
        records = list(csv.DictReader(stream))
    require(len(records) == 4 and {(r["ensemble_member"], r["lead_time"]) for r in records} ==
            {("1", "0"), ("1", "12"), ("2", "0"), ("2", "12")} and
            all(r["storm_identifier"] == "00X" and r["track_id"] == "SYNTHETIC" and
                r["forecast_time"] == summary["forecast_time"] for r in records), "Missing standardized synthetic forecast records")
    lead = next(r for r in records if (r["ensemble_member"], r["lead_time"]) == ("1", "12"))
    require(lead["valid_time"] == "2000-01-01 12:00:00" and float(lead["pressure_hpa"]) == 975 and
            math.isclose(float(lead["wind_speed_knots"]), 69.984, abs_tol=0.001) and
            float(lead["radius_34_knot_winds_ne_km"]) == 60 and
            lead["wind_field_polygon_34kt"].startswith("POLYGON (("), "Unexpected standardized forecast lead, wind or footprint")
    return summary


def scan(report, db, image_id, now):
    evidence = json_file(report)
    updated = datetime.fromisoformat(json_file(db)["UpdatedAt"])
    require(-timedelta(minutes=5) <= now - updated <= timedelta(hours=48), "Trivy advisory database is not fresh")
    require(evidence["Metadata"]["ImageID"] == image_id and evidence["Metadata"]["OS"]["Family"] == "alpine",
            "Trivy report does not identify the smoke-tested Alpine candidate")
    results = evidence["Results"]
    apk = {p["Name"] for r in results if r["Class"] == "os-pkgs" for p in r.get("Packages", [])}
    python = {p["Name"] for r in results if r["Type"] == "python-pkg" for p in r.get("Packages", [])}
    require("busybox" in apk and {"eccodes", "numpy", "pandas", "shapely"} <= python,
            "Trivy did not inventory the required OS and Python packages")
    require(not any(r.get("Vulnerabilities") for r in results), "Trivy reported blocked vulnerabilities")


def registry(login_server):
    require(re.fullmatch(r"(?=[^.]{5,63}\.)[a-z0-9]{5,50}(?:-[a-z0-9]+)?\.azurecr\.io", login_server),
            "Invalid dedicated forecast ACR login server.")
    return {"login_server": login_server, "repository": REPOSITORY}


def release_identity(env):
    root, source, branch, _ = dispatch(env)
    return {"schema_version": SCHEMA, "source": SOURCE, "source_commit": source, "source_branch": branch,
            "source_repository_id": UPSTREAM_ID, "source_repository_owner_id": UPSTREAM_OWNER_ID,
            "workflow": {"repository": ROOT, "ref": WORKFLOW, "commit": root,
                         "run_id": env["GITHUB_RUN_ID"], "run_attempt": 1},
            "registry": registry(env["ACR_LOGIN_SERVER"])}


def image_evidence(index, ids):
    config, platform, provenance = ids
    require(all(map(is_digest, (index, *ids))), "Invalid image evidence digest")
    return {"image_digest": index, "platform": "linux/amd64", "platform_manifest_digest": platform,
            "image_config_digest": config, "provenance": {"predicate_type": SLSA, "statement_digest": provenance}}


def record(env, index, ids, smoke_report, scan_report, db, db_metadata):
    review = json.loads(env["RELEASE_REVIEW"])
    require(review["mode"] == env["EXPECTED_REVIEW_MODE"], "Review mode differs from dispatch")
    return {**release_identity(env), **image_evidence(index, ids), "review": review,
            "smoke": {"network": "none", "result": json_file(smoke_report)},
            "scan": {"scanner": "Trivy v0.76.2", "report_sha256": sha256(scan_report),
                     "advisory_db_sha256": sha256(db), "advisory_db_updated_at": json_file(db_metadata)["UpdatedAt"],
                     "blocked_severities": ["HIGH", "CRITICAL"], "includes_unfixed": True}}


def verify_publish(env, layout, release, scan_report):
    scan_hash = sha256(scan_report)
    require(sha256(release) == env["EXPECTED_RELEASE_SHA256"] and scan_hash == env["EXPECTED_SCAN_SHA256"],
            "Release or scan evidence changed after the candidate gate.")
    evidence = json_file(release)
    require(all(evidence.get(k) == v for k, v in release_identity(env).items()),
            "Forecast registry, root workflow or upstream source differs from the released candidate.")
    index = evidence["image_digest"]
    ids, _, _ = image(layout, index, evidence["source_commit"])
    require(all(evidence.get(k) == v for k, v in image_evidence(index, ids).items()) and
            evidence["scan"]["report_sha256"] == scan_hash, "Release evidence does not identify the verified candidate.")
    return index


def verify_attachment(manifest, index, release_hash, scan_hash):
    require(manifest["artifactType"] == ARTIFACT_TYPE and manifest["subject"]["digest"] == index and
            len(manifest["layers"]) == 2 and
            {(layer["annotations"]["org.opencontainers.image.title"], layer["mediaType"], layer["digest"])
             for layer in manifest["layers"]} == {("release.json", "application/json", f"sha256:{release_hash}"),
                                                 ("vulnerabilities.json", "application/json", f"sha256:{scan_hash}")},
            "Registry attachment does not bind the release and scan bytes to the candidate index.")


def main():
    mode, *args = sys.argv[1:]
    try:
        if mode == "docker-archive":
            location, digest, commit, ids_file = args
            layout = Path(location)
            ids, config, layers = image(layout, digest, commit)
            Path(ids_file).write_text(" ".join(ids) + "\n", encoding="utf-8")
            docker_archive(layout, config, layers)
        elif mode == "artifact-type":
            print(ARTIFACT_TYPE)
        elif mode == "smoke-run-id":
            print(smoke_summary(Path(args[0]))["run_id"])
        elif mode == "smoke":
            print(json.dumps(smoke(*map(Path, args))))
        elif mode == "scan":
            scan(Path(args[0]), Path(args[1]), args[2], datetime.now(timezone.utc))
        elif mode == "record":
            index, *ids = args
            print(json.dumps(record(os.environ, index, ids, Path("smoke.json"), Path("vulnerabilities.json"),
                                    Path("trivy-cache/db/trivy.db"), Path("trivy-cache/db/metadata.json"))))
        elif mode == "publish":
            print(verify_publish(os.environ, Path("image"), Path("release.json"), Path("vulnerabilities.json")))
        elif mode == "attachment":
            path, index, release_hash, scan_hash = args
            verify_attachment(json_file(Path(path)), index, release_hash, scan_hash)
        else:
            raise ValueError("Unknown verification mode")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise SystemExit(f"Verification failed ({mode}): {error}") from None


if __name__ == "__main__":
    main()
