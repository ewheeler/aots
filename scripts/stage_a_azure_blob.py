"""Private, managed-identity-only Blob boundary for the synthetic Stage A job."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, cast



class StageABlobError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _setting(name: str, pattern: str) -> str:
    value = os.environ.get(name, "")
    if not re.fullmatch(pattern, value):
        raise StageABlobError("invalid_configuration")
    return value


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate release field")
        result[key] = value
    return result


def _release(data: bytes, expected_sha: str) -> dict[str, str]:
    if len(data) > 4096 or hashlib.sha256(data).hexdigest() != expected_sha:
        raise StageABlobError("invalid_release")
    try:
        result = json.loads(data, object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeDecodeError) as exc:
        raise StageABlobError("invalid_release") from exc
    if not isinstance(result, dict) or set(result) != {
        "schema_version", "source_commit", "image_digest", "config_version"
    }:
        raise StageABlobError("invalid_release")
    if (
        result["schema_version"] != "stage-a-release-v1"
        or not isinstance(result["source_commit"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", result["source_commit"])
        or not isinstance(result["image_digest"], str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", result["image_digest"])
        or not isinstance(result["config_version"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", result["config_version"])
    ):
        raise StageABlobError("invalid_release")
    return cast(dict[str, str], result)


def _receipt(response: dict[str, Any]) -> dict[str, str]:
    etag, version = response.get("etag"), response.get("version_id")
    if not isinstance(etag, str) or not etag or not isinstance(version, str) or not version:
        raise StageABlobError("output_version_missing")
    return {"etag": etag, "version_id": version}


def _credential(client_id: str) -> Any:
    from azure.identity import ManagedIdentityCredential

    return ManagedIdentityCredential(client_id=client_id)


def _service(account: str, credential: Any) -> Any:
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient(
        account_url=f"https://{account}.blob.core.windows.net", credential=credential
    )


def run_azure_stage_a(
    archive: Path, run_id: str, build_archive: Callable[[Path], str]
) -> dict[str, str]:
    account = _setting("AOTS_STAGE_A_STORAGE_ACCOUNT", r"[a-z0-9]{3,24}")
    input_container = _setting("AOTS_STAGE_A_INPUT_CONTAINER", r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
    output_container = _setting("AOTS_STAGE_A_OUTPUT_CONTAINER", r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
    if input_container == output_container:
        raise StageABlobError("invalid_configuration")
    release_sha = _setting("AOTS_STAGE_A_RELEASE_SHA256", r"[0-9a-f]{64}")
    version = _setting("AOTS_STAGE_A_RELEASE_VERSION", r"[0-9T:.Z-]{1,64}")
    client_id = _setting(
        "AOTS_STAGE_A_IDENTITY_CLIENT_ID", r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    )
    credential = _credential(client_id)
    try:
        with _service(account, credential) as service:
            try:
                release_blob = service.get_blob_client(
                    input_container, f"releases/{release_sha}.json", version_id=version
                )
                release_bytes = release_blob.download_blob(
                    offset=0, length=4097, max_concurrency=1
                ).readall()
                release = _release(release_bytes, release_sha)
            except StageABlobError:
                raise
            except Exception as exc:
                raise StageABlobError("release_read_failed") from exc
            try:
                digest = build_archive(archive)
            except Exception as exc:
                raise StageABlobError("generation_failed") from exc
            prefix = f"runs/{run_id}/{digest}"
            try:
                blob = service.get_blob_client(output_container, f"{prefix}/consultation.zip")
                with archive.open("rb") as data:
                    receipt = _receipt(blob.upload_blob(data, overwrite=False, max_concurrency=1))
                result = {
                    "schema_version": "stage-a-result-v1",
                    "classification": "synthetic_public_review_only",
                    "run_id": run_id,
                    "release_sha256": release_sha,
                    "release_version_id": version,
                    "release": release,
                    "archive": {"path": f"{prefix}/consultation.zip", "sha256": digest, **receipt},
                }
                # The marker is created last; its own receipt is retained outside its bytes.
                marker = service.get_blob_client(output_container, f"{prefix}/result.json")
                marker_bytes = (json.dumps(result, sort_keys=True, indent=2) + "\n").encode()
                marker_receipt = _receipt(marker.upload_blob(marker_bytes, overwrite=False))
            except StageABlobError:
                raise
            except Exception as exc:
                raise StageABlobError("output_write_failed") from exc
    finally:
        credential.close()
    return {
        "archive_sha256": digest,
        "release_sha256": release_sha,
        "marker_sha256": hashlib.sha256(marker_bytes).hexdigest(),
        "marker_version_id": marker_receipt["version_id"],
        "marker_etag": marker_receipt["etag"],
    }
