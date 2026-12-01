from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT))
try:
    from scripts import run_alert_consultation_stage_a as runner
    from scripts import stage_a_azure_blob as azure
finally:
    sys.path.pop(0)


def _local(output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.run_alert_consultation_stage_a", "local", str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_local_runs_are_identical_and_never_overwrite(tmp_path: Path) -> None:
    outputs = [tmp_path / f"{index}.zip" for index in range(3)]
    runs = [_local(path) for path in outputs]
    assert all(run.returncode == 0 for run in runs)
    content = outputs[0].read_bytes()
    assert all(path.read_bytes() == content for path in outputs)
    with ZipFile(outputs[0]) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["classification"] == "synthetic_public"
        for artifact in manifest["outputs"]:
            assert hashlib.sha256(bundle.read(artifact["path"])).hexdigest() == artifact["sha256"]
        assert b"CONSULTATION PROTOTYPE - NOT OPERATIONAL" in bundle.read(
            "emails/official-alert--combined-long.html"
        )
    duplicate = _local(outputs[0])
    assert duplicate.returncode == 1
    assert outputs[0].read_bytes() == content
    assert json.loads(duplicate.stdout.splitlines()[-1])["outcome"] == "failed"


class MemoryBlobService:
    def __init__(
        self, release: bytes, fail_output: bool = False, no_version: bool = False,
        marker_receipt: dict | None = None,
    ):
        self.release = release
        self.fail_output = fail_output
        self.no_version = no_version
        self.marker_receipt = (
            marker_receipt if marker_receipt is not None
            else {"etag": '"marker-etag"', "version_id": "marker-v1"}
        )
        self.writes: dict[str, bytes] = {}
        self.requests: list[tuple[str, str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get_blob_client(self, container, blob, **kwargs):
        self.requests.append((container, blob, kwargs))
        service = self

        class Blob:
            def download_blob(self, **_kwargs):
                class Download:
                    def readall(self):
                        return service.release

                return Download()

            def upload_blob(self, data, *, overwrite, **_kwargs):
                assert not overwrite
                if service.fail_output:
                    raise RuntimeError("synthetic-secret-canary")
                if blob in service.writes:
                    raise RuntimeError("already exists")
                service.writes[blob] = data.read() if hasattr(data, "read") else data
                if blob.endswith("/result.json") and not service.no_version:
                    return service.marker_receipt
                return {"etag": '"etag"', "version_id": None if service.no_version else "v1"}

        return Blob()


@pytest.fixture
def blob_setup(monkeypatch):
    release = json.dumps({
        "schema_version": "stage-a-release-v1",
        "source_commit": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "config_version": "v1",
    }).encode()
    for name, value in {
        "AOTS_STAGE_A_STORAGE_ACCOUNT": "syntheticaccount",
        "AOTS_STAGE_A_INPUT_CONTAINER": "input-release",
        "AOTS_STAGE_A_OUTPUT_CONTAINER": "output-review",
        "AOTS_STAGE_A_RELEASE_SHA256": hashlib.sha256(release).hexdigest(),
        "AOTS_STAGE_A_RELEASE_VERSION": "2026-01-01T00:00:00.0000000Z",
        "AOTS_STAGE_A_IDENTITY_CLIENT_ID": "00000000-0000-0000-0000-000000000000",
    }.items():
        monkeypatch.setenv(name, value)

    class Identity:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr(azure, "_credential", lambda _client_id: Identity())
    return release


def test_azure_commits_checksummed_archive_then_result(blob_setup, tmp_path, monkeypatch):
    service = MemoryBlobService(blob_setup)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: service)
    run_id = "a" * 32
    result = azure.run_azure_stage_a(tmp_path / "pack.zip", run_id, runner.build_review_archive)
    archive_path, marker_path = list(service.writes)
    assert archive_path.endswith("/consultation.zip")
    assert marker_path.endswith("/result.json")
    marker = json.loads(service.writes[marker_path])
    assert marker["archive"]["path"] == archive_path
    assert marker["archive"]["version_id"] == "v1"
    assert marker["archive"]["sha256"] == hashlib.sha256(service.writes[archive_path]).hexdigest()
    assert result["archive_sha256"] == marker["archive"]["sha256"]
    assert result["marker_sha256"] == hashlib.sha256(service.writes[marker_path]).hexdigest()
    assert result["marker_version_id"] == "marker-v1"
    assert result["marker_etag"] == '"marker-etag"'
    assert service.requests[0][2]["version_id"] == os.environ["AOTS_STAGE_A_RELEASE_VERSION"]
    assert marker["classification"] == "synthetic_public_review_only"


def test_azure_success_telemetry_pins_marker(blob_setup, monkeypatch, capsys):
    service = MemoryBlobService(blob_setup)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: service)
    monkeypatch.setattr(sys, "argv", ["stage-a", "azure"])
    logger = logging.getLogger("azure")
    monkeypatch.setattr(logger, "handlers", logger.handlers)
    monkeypatch.setattr(logger, "propagate", logger.propagate)

    assert runner.main() == 0
    event = json.loads(capsys.readouterr().out.splitlines()[-1])
    marker_path = next(path for path in service.writes if path.endswith("/result.json"))
    marker_bytes = service.writes[marker_path]
    assert event["outcome"] == "success"
    assert event["marker_sha256"] == hashlib.sha256(marker_bytes).hexdigest()
    assert event["marker_version_id"] == "marker-v1"
    assert event["marker_etag"] == '"marker-etag"'


@pytest.mark.parametrize("missing", ["etag", "version_id"])
def test_azure_marker_without_receipt_is_not_success(
    blob_setup, monkeypatch, capsys, missing
):
    receipt = {"etag": '"marker-etag"', "version_id": "marker-v1"}
    receipt[missing] = None
    service = MemoryBlobService(blob_setup, marker_receipt=receipt)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: service)
    monkeypatch.setattr(sys, "argv", ["stage-a", "azure"])
    logger = logging.getLogger("azure")
    monkeypatch.setattr(logger, "handlers", logger.handlers)
    monkeypatch.setattr(logger, "propagate", logger.propagate)

    assert runner.main() == 1
    event = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert event["outcome"] == "failed"
    assert event["reason"] == "output_version_missing"
    assert any(path.endswith("/result.json") for path in service.writes)


def test_invalid_release_and_unversioned_output_never_create_completion_marker(
    blob_setup, tmp_path, monkeypatch
):
    bad_release = MemoryBlobService(blob_setup + b"invalid")
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: bad_release)
    with pytest.raises(azure.StageABlobError, match="invalid_release"):
        azure.run_azure_stage_a(tmp_path / "pack.zip", "a" * 32, runner.build_review_archive)
    assert not bad_release.writes
    no_version = MemoryBlobService(blob_setup, no_version=True)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: no_version)
    with pytest.raises(azure.StageABlobError, match="output_version_missing"):
        azure.run_azure_stage_a(tmp_path / "pack.zip", "a" * 32, runner.build_review_archive)
    assert not any(path.endswith("result.json") for path in no_version.writes)


def test_duplicate_release_fields_are_rejected_even_with_matching_checksum(
    blob_setup, tmp_path, monkeypatch
):
    duplicate = blob_setup[:-1] + b', "source_commit": "' + b"c" * 40 + b'"}'
    monkeypatch.setenv("AOTS_STAGE_A_RELEASE_SHA256", hashlib.sha256(duplicate).hexdigest())
    service = MemoryBlobService(duplicate)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: service)
    with pytest.raises(azure.StageABlobError, match="invalid_release"):
        azure.run_azure_stage_a(tmp_path / "pack.zip", "a" * 32, runner.build_review_archive)
    assert not service.writes


def test_failed_azure_run_does_not_log_dependency_exception(blob_setup, monkeypatch, capsys):
    service = MemoryBlobService(blob_setup, fail_output=True)
    monkeypatch.setattr(azure, "_service", lambda _account, _credential: service)
    monkeypatch.setattr(sys, "argv", ["stage-a", "azure"])
    logger = logging.getLogger("azure")
    monkeypatch.setattr(logger, "handlers", logger.handlers)
    monkeypatch.setattr(logger, "propagate", logger.propagate)
    assert runner.main() == 1
    output = capsys.readouterr()
    assert "synthetic-secret-canary" not in output.out + output.err
    assert json.loads(output.out.splitlines()[-1])["reason"] == "output_write_failed"
    assert not service.writes
