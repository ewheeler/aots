"""Run the committed synthetic consultation pack without the operational workspace."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from scripts.build_alert_packaging_consultation import build_consultation_pack

_SOURCE = Path(__file__).resolve().parents[1] / "docs/project/alert-packaging-consultation"


def build_review_archive(archive: Path) -> str:
    """Write a deterministic archive and return its SHA-256, not a certification result."""
    with tempfile.TemporaryDirectory(dir=archive.parent) as scratch:
        pack = Path(scratch) / "pack"
        manifest = build_consultation_pack(
            _SOURCE / "scenarios", _SOURCE / "prototype-templates", _SOURCE / "prototype.css", pack
        )
        with ZipFile(archive, "x") as bundle:
            for entry in manifest["outputs"]:
                name = entry["path"]
                data = (pack / name).read_bytes()
                if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                    raise ValueError("consultation output checksum mismatch")
                bundle.writestr(ZipInfo(name), data)
            bundle.writestr(ZipInfo("manifest.json"), (pack / "manifest.json").read_bytes())
    with archive.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def _emit(run_id: str, mode: str, outcome: str, start: float, **fields: str) -> None:
    print(json.dumps({
        "schema_version": "stage-a-telemetry-v1",
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "component": "consultation-evidence",
        "environment": mode,
        "event": "stage_a_run",
        "run_id": run_id,
        "outcome": outcome,
        "duration_ms": round((time.monotonic() - start) * 1000),
        **fields,
    }), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the synthetic, non-sending Stage A job")
    modes = parser.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("local", help="Write a review ZIP to a new local file")
    local.add_argument("output", type=Path, help="ZIP destination; parent directory must exist")
    modes.add_parser("azure", help="Read the pinned release and write to private Azure Blob")
    args = parser.parse_args()

    run_id, start = uuid.uuid4().hex, time.monotonic()
    mode = "local" if args.mode == "local" else "azure-nonproduction"
    _emit(run_id, mode, "started", start)
    step = "prepare_archive"
    try:
        parent = args.output.parent if args.mode == "local" else None
        with tempfile.TemporaryDirectory(dir=parent) as scratch:
            archive = Path(scratch) / "consultation.zip"
            if args.mode == "local":
                digest = build_review_archive(archive)
                step = "commit_local_archive"
                archive.chmod(0o600)
                # Same filesystem; an existing destination is never replaced, even on a race.
                os.link(archive, args.output)
                result = {"archive_sha256": digest}
            else:
                # SDK diagnostics can contain service URLs or credential details.
                azure_logger = logging.getLogger("azure")
                azure_logger.handlers = [logging.NullHandler()]
                azure_logger.propagate = False
                step = "configure_azure"
                from scripts.stage_a_azure_blob import StageABlobError, run_azure_stage_a

                try:
                    result = run_azure_stage_a(archive, run_id, build_review_archive)
                except StageABlobError as error:
                    step = error.reason
                    raise
    except Exception:
        # Dependency and storage exception messages may contain URLs, payloads or IDs.
        _emit(run_id, mode, "failed", start, reason=step)
        return 1
    _emit(run_id, mode, "success", start, **result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
