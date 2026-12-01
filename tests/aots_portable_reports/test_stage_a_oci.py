"""Exercise the Stage A OCI verifier without a registry, Docker, or Azure."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
STAGE_A_COMMIT = "a" * 40
SOURCE = "https://github.com/example/project"
VERIFIER = Path(__file__).resolve().parents[2] / ".github/stage-a/verify-image.sh"


def candidate(layout, *, revision=STAGE_A_COMMIT, sbom_subject=None, reverse=False):
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def store(value, media_type):
        encoded = json.dumps(value, separators=(",", ":")).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        (blobs / digest).write_bytes(encoded)
        return {"digest": f"sha256:{digest}", "mediaType": media_type, "size": len(encoded)}

    config = store(
        {"os": "linux", "architecture": "amd64"}, "application/vnd.oci.image.config.v1+json"
    )
    platform = store(
        {"schemaVersion": 2, "mediaType": MANIFEST, "config": config, "layers": []}, MANIFEST
    )
    platform["platform"] = {"os": "linux", "architecture": "amd64"}
    platform_sha = platform["digest"].split(":")[1]

    def statement(predicate_type, predicate, subject):
        layer = store(
            {
                "_type": "https://in-toto.io/Statement/v0.1",
                "predicateType": predicate_type,
                "subject": [{"name": "test", "digest": {"sha256": subject}}],
                "predicate": predicate,
            },
            "application/vnd.in-toto+json",
        )
        layer["annotations"] = {"in-toto.io/predicate-type": predicate_type}
        return layer

    sbom = statement(
        "https://spdx.dev/Document",
        {"spdxVersion": "SPDX-2.3", "packages": [{}]},
        sbom_subject or platform_sha,
    )
    provenance = statement(
        "https://slsa.dev/provenance/v0.2",
        {
            "metadata": {
                "https://mobyproject.org/buildkit@v1#metadata": {
                    "vcs": {"revision": revision, "source": SOURCE}
                }
            }
        },
        platform_sha,
    )
    attestations = store(
        {"schemaVersion": 2, "mediaType": MANIFEST, "config": config, "layers": [sbom, provenance]},
        MANIFEST,
    )
    attestations["platform"] = {"os": "unknown", "architecture": "unknown"}
    attestations["annotations"] = {
        "vnd.docker.reference.type": "attestation-manifest",
        "vnd.docker.reference.digest": platform["digest"],
    }
    manifests = [platform, attestations]
    if reverse:
        manifests.reverse()
    index = store({"schemaVersion": 2, "mediaType": INDEX, "manifests": manifests}, INDEX)
    (layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [index]}))
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    return index["digest"], config["digest"]


def verify(layout, index):
    return subprocess.run(
        ["bash", VERIFIER, layout, index, STAGE_A_COMMIT, SOURCE],
        capture_output=True,
        text=True,
        check=False,
    )


def test_valid_evidence_returns_exact_scanner_image_id(tmp_path):
    index, config = candidate(tmp_path)
    result = verify(tmp_path, index)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == config


@pytest.mark.parametrize(
    "options", [{"revision": "b" * 40}, {"sbom_subject": "c" * 64}, {"reverse": True}]
)
def test_incorrect_evidence_or_scan_platform_is_rejected(tmp_path, options):
    index, _ = candidate(tmp_path, **options)
    assert verify(tmp_path, index).returncode != 0


def test_digest_substitution_is_rejected(tmp_path):
    index, config = candidate(tmp_path)
    (tmp_path / "blobs" / "sha256" / config.split(":")[1]).write_text("{}")
    assert verify(tmp_path, index).returncode != 0
