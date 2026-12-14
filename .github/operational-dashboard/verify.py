"""Fail closed on OCI content, source provenance, scan evidence and release identity."""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from smoke import SMOKE_RESULT

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
GZIP = "application/vnd.oci.image.layer.v1.tar+gzip"
INTOTO = "application/vnd.in-toto+json"
SPDX = "https://spdx.dev/Document"
SLSA = "https://slsa.dev/provenance/v0.2"
ARTIFACT_TYPE = "application/vnd.aots.operational-dashboard.release.v1"
SCHEMA = "operational-dashboard-release-v1"
SCANNER = "0.76.2"
ROOT = "ewheeler/aots"
WORKFLOW_REF = f"{ROOT}/.github/workflows/operational-dashboard-release.yml@refs/heads/main"
ENVIRONMENT = "operational-dashboard-release"
AUDIENCE = "api://AzureADTokenExchange"
# The repository's custom subject includes these claims in order:
# repository_owner_id, repository_id, workflow_ref, context, event_name.
# In this job, context expands to environment:operational-dashboard-release.
SUBJECT = (f"repository_owner_id:15692:repository_id:1260292823:workflow_ref:{WORKFLOW_REF}"
           f":environment:{ENVIRONMENT}:event_name:workflow_dispatch")
SHA1 = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SPDX_ELEMENT = re.compile(r"SPDXRef-[A-Za-z0-9.-]+")
GATEWAY_BINARY = "usr/local/bin/aots-gateway"
DASHBOARD_PYTHON_PACKAGES = frozenset({
    "dash", "fastapi", "gunicorn", "mapbox-vector-tile", "snowflake-connector-python", "uvicorn",
})


@dataclass(frozen=True)
class Role:
    repo: str
    owner_id: int
    repo_id: int
    commit_var: str
    subdir: str
    dockerfile: str
    inputs: tuple[str, ...]
    os_family: str
    os_packages: frozenset[str]

    @property
    def url(self):
        return f"https://github.com/{self.repo}.git"


ROLES = {
    "gateway": Role(ROOT, 15692, 1260292823, "ROOT_COMMIT", "deploy/operational-dashboard/gateway", "Dockerfile",
                    ("Dockerfile", "apk.lock", "nginx.conf", "gateway.js", "supervisor.go"), "alpine",
                    frozenset({"alpine-release", "nginx", "nginx-module-njs"})),
    "dashboard": Role("unicef-drp/Ahead-of-the-Storm", 47798057, 1081351235, "SOURCE_COMMIT", "", "Dockerfile.azure",
                      ("Dockerfile.azure", "requirements.azure.lock", "requirements.azure.apt", "install-azure-apt.sh"),
                      "ubuntu", frozenset({"base-files", "nginx", "python3"})),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON member")
        result[key] = value
    return result


def decode(data):
    return json.loads(data, object_pairs_hook=unique_keys)


def load(path):
    return decode(path.read_bytes())


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def blob_path(digest):
    require(DIGEST.fullmatch(digest), "Invalid OCI digest")
    return Path("blobs", "sha256", digest[7:])


def git_context(role, commit):
    require(SHA1.fullmatch(commit), "Invalid reviewed Git revision")
    return f"{role.url}?ref={commit}&checksum={commit}&submodules=false" + (f"&subdir={role.subdir}" if role.subdir else "")


def verify_provenance(predicate, role, commit):
    require(SHA1.fullmatch(commit), "Invalid reviewed Git revision")
    material_uri = f"{role.url}#{commit}"
    # BuildKit v0.35.1 normalizes the Git URL's query options to a fragment in
    # configSource (including subdir), and records the repository/ref without
    # subdir in materials. See source/git/identifier.go:Capture and
    # solver/llbsolver/provenance/predicate.go:findMaterial in that release.
    config_uri = f"{material_uri}:{role.subdir}" if role.subdir else material_uri
    source = predicate["invocation"]["configSource"]
    digest = {"sha1": commit}
    require(predicate["buildType"] == "https://mobyproject.org/buildkit@v1"
            and source == {"uri": config_uri, "digest": digest, "entryPoint": role.dockerfile},
            "BuildKit provenance does not identify the exact reviewed Dockerfile and Git context")
    git_materials = []
    for item in predicate["materials"]:
        if item["uri"].startswith("pkg:docker/"):
            require(item["digest"].keys() == {"sha256"} and SHA256.fullmatch(item["digest"]["sha256"]),
                    "Unpinned base image in BuildKit provenance")
        else:
            git_materials.append(item)
    require(git_materials == [{"uri": material_uri, "digest": digest}],
            "BuildKit provenance does not identify exactly the reviewed Git material")


def python_package_name(name):
    return re.sub(r"[-_.]+", "-", name.lower())


def spdx_purls(package):
    for ref in package.get("externalRefs", ()):
        if ref["referenceCategory"] == "PACKAGE-MANAGER" and ref["referenceType"] == "purl":
            yield unquote(ref["referenceLocator"].split("#", 1)[0].split("?", 1)[0])


def verify_sbom(document, role):
    doc_id = "SPDXRef-DOCUMENT"
    namespace = urlsplit(document["documentNamespace"])
    creation = document["creationInfo"]
    require(document["spdxVersion"] == "SPDX-2.3" and document["dataLicense"] == "CC0-1.0"
            and document["SPDXID"] == doc_id and document["name"].strip() and namespace.scheme == "https"
            and namespace.netloc and not namespace.fragment and creation["creators"]
            and any(item.startswith("Tool: syft-") for item in creation["creators"])
            and datetime.fromisoformat(creation["created"]).utcoffset() == timedelta(0),
            "Invalid SPDX document identity or creation metadata")
    packages = {}
    for package in document["packages"]:
        item_id = package["SPDXID"]
        require(SPDX_ELEMENT.fullmatch(item_id) and item_id != doc_id and item_id not in packages
                and package["name"].strip() and package["downloadLocation"].strip(), "Invalid SPDX package declaration")
        packages[item_id] = package
    relationships = {(rel["spdxElementId"], rel["relationshipType"], rel["relatedSpdxElement"])
                     for rel in document["relationships"]}
    roots = [target for source, kind, target in relationships if source == doc_id and kind == "DESCRIBES"]
    require(len(roots) == 1 and roots[0] in packages, "SPDX does not describe an inventoried filesystem")

    versioned = [
        package for item_id, package in packages.items()
        if (roots[0], "CONTAINS", item_id) in relationships
        and re.fullmatch(r"(?:go|v)?[0-9][^\s]*", package.get("versionInfo", ""))
    ]
    require(role.os_packages <= {pkg["name"] for pkg in versioned}, "Incomplete versioned SPDX operating system inventory")
    if role.subdir:
        binaries = {item["SPDXID"] for item in document["files"] if item["fileName"].lstrip("/") == GATEWAY_BINARY}
        require(any(pkg["name"] == "stdlib" and pkg["versionInfo"].startswith("go")
                    and f"pkg:golang/stdlib@{pkg['versionInfo'][2:]}" in spdx_purls(pkg)
                    and any((pkg["SPDXID"], "OTHER", binary) in relationships for binary in binaries)
                    for pkg in versioned), "SPDX does not inventory the versioned Go runtime in the gateway binary")
    else:
        python_packages = set()
        for pkg in versioned:
            name = python_package_name(pkg["name"])
            if name in DASHBOARD_PYTHON_PACKAGES and f"pkg:pypi/{name}@{pkg['versionInfo']}" in spdx_purls(pkg):
                python_packages.add(name)
        require(DASHBOARD_PYTHON_PACKAGES <= python_packages, "Incomplete versioned SPDX dashboard Python inventory")


def verify_layout(layout, index_digest, role, commit):
    require(load(layout / "oci-layout") == {"imageLayoutVersion": "1.0.0"}, "Unsupported OCI layout version")
    root = load(layout / "index.json")
    (top,) = root["manifests"]
    require(root["schemaVersion"] == 2 and top["digest"] == index_digest, "Unexpected OCI layout root")

    def blob(descriptor, media_type):
        digest = descriptor["digest"]
        relative = blob_path(digest)
        path = layout / relative
        require(descriptor["mediaType"] == media_type and type(descriptor["size"]) is int
                and not descriptor.get("urls") and not descriptor.get("data"), "Unexpected OCI descriptor")
        require(path.stat().st_size == descriptor["size"] and sha256(path) == digest[7:], "OCI content did not hash to its descriptor")
        return relative

    def manifest(descriptor, media_type):
        result = load(layout / blob(descriptor, media_type))
        require(result["schemaVersion"] == 2 and result["mediaType"] == media_type, "Unexpected OCI manifest type")
        return result

    platform, attestation = manifest(top, INDEX)["manifests"]
    require(platform["platform"] == {"os": "linux", "architecture": "amd64"}
            and attestation["platform"] == {"os": "unknown", "architecture": "unknown"}
            and attestation["annotations"].get("vnd.docker.reference.type") == "attestation-manifest"
            and attestation["annotations"].get("vnd.docker.reference.digest") == platform["digest"],
            "Expected one linux/amd64 platform with its BuildKit attestation manifest")
    runnable = manifest(platform, MANIFEST)
    config = blob(runnable["config"], CONFIG)
    cfg = load(layout / config)
    require((cfg["os"], cfg["architecture"]) == ("linux", "amd64"), "Unexpected runnable platform")
    runtime = cfg["config"]
    if role.subdir:
        require(runtime["Entrypoint"] == ["/usr/local/bin/aots-gateway"] and runtime["User"] == "101:101"
                and not runtime.get("Cmd"), "Unexpected gateway entrypoint or user")
    else:
        require(runtime["Cmd"] == ["/app/entrypoint.sh"] and runtime["WorkingDir"] == "/app"
                and not runtime.get("Entrypoint"), "Unexpected dashboard entrypoint or working directory")
    layers = [blob(layer, GZIP) for layer in runnable["layers"]]
    diff_ids = cfg["rootfs"]["diff_ids"]
    require(cfg["rootfs"]["type"] == "layers" and layers and len(layers) == len(diff_ids)
            and all(DIGEST.fullmatch(item) for item in diff_ids), "Missing or invalid OCI filesystem layers")

    attached = manifest(attestation, MANIFEST)
    blob(attached["config"], CONFIG)
    digests = {}
    for descriptor in attached["layers"]:
        kind = descriptor["annotations"]["in-toto.io/predicate-type"]
        require(kind in (SLSA, SPDX) and kind not in digests, "Unexpected or duplicate attestation")
        statement = load(layout / blob(descriptor, INTOTO))
        require(statement["_type"] in ("https://in-toto.io/Statement/v0.1", "https://in-toto.io/Statement/v1")
                and statement["predicateType"] == kind and bool(statement["subject"])
                and all(item["digest"] == {"sha256": platform["digest"][7:]} for item in statement["subject"]),
                "Attestation subject is not the verified platform manifest")
        predicate = statement["predicate"]
        if kind == SLSA:
            verify_provenance(predicate, role, commit)
        else:
            verify_sbom(predicate, role)
        digests[kind] = descriptor["digest"]
    require(digests.keys() == {SLSA, SPDX}, "Expected both SPDX SBOM and SLSA provenance")

    return {
        "index_digest": index_digest, "index_size": top["size"], "platform_manifest_digest": platform["digest"],
        "image_config_digest": runnable["config"]["digest"], "attestation_manifest_digest": attestation["digest"],
        "attestation_config_digest": attached["config"]["digest"], "provenance_digest": digests[SLSA],
        "sbom_digest": digests[SPDX],
    }, platform, config, layers, diff_ids


def archive(layout, digest, role, commit, tag, ids):
    image, platform, config, layers, diff_ids = verify_layout(layout, digest, role, commit)
    # Preserve the verified OCI platform manifest for the containerd image
    # store; include Docker's config/layer manifest for the classic store.
    # Neither form executes the index or the sibling attestation manifest.
    ids.write_text(canonical({"image": image, "diff_ids": diff_ids}) + "\n", encoding="utf-8")
    platform = {**platform, "annotations": {
        "io.containerd.image.name": tag, "org.opencontainers.image.ref.name": tag,
    }}
    headers = {
        "manifest.json": [{"Config": str(config), "RepoTags": [tag], "Layers": list(map(str, layers))}],
        "index.json": {"schemaVersion": 2, "mediaType": INDEX, "manifests": [platform]},
        "oci-layout": {"imageLayoutVersion": "1.0.0"},
    }
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as output:
        for name, data in headers.items():
            body = canonical(data).encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            output.addfile(entry, io.BytesIO(body))
        for entry in dict.fromkeys([blob_path(platform["digest"]), config, *layers]):
            output.add(layout / entry, arcname=str(entry), recursive=False)


def verify_daemon(inspect, expected, tag):
    image = expected["image"]
    descriptor = inspect.get("Descriptor")
    if descriptor is None:
        expected_id = image["image_config_digest"]
    else:
        expected_id = image["platform_manifest_digest"]
        require(descriptor["mediaType"] == MANIFEST and descriptor["digest"] == expected_id,
                "Containerd did not load the exact verified OCI platform manifest")
    require(inspect["Id"] == expected_id and tag in inspect["RepoTags"]
            and (inspect["Os"], inspect["Architecture"]) == ("linux", "amd64")
            and inspect["RootFS"] == {"Type": "layers", "Layers": expected["diff_ids"]},
            "Docker runtime does not identify the smoke-tested candidate")
    return expected_id


def verify_scan(report, db, role, image_id, diff_ids, now):
    require(db["Version"] == 2, "Unexpected Trivy database schema")
    updated = datetime.fromisoformat(db["UpdatedAt"])
    next_update = datetime.fromisoformat(db["NextUpdate"])
    require(now - timedelta(hours=48) <= updated <= now + timedelta(minutes=5) and updated <= next_update
            and now <= next_update + timedelta(minutes=5), "Trivy advisory database is stale or has invalid timestamps")
    metadata = report["Metadata"]
    os_info = metadata["OS"]
    require(report["SchemaVersion"] == 2 and report["ArtifactType"] == "container_image"
            and report["Trivy"]["Version"] == SCANNER
            and metadata["ImageID"] == image_id and metadata["DiffIDs"] == diff_ids
            and os_info["Family"] == role.os_family and os_info.get("EOSL", False) is False,
            "Trivy report does not identify the smoke-tested image and supported OS")
    results = report["Results"]
    require(isinstance(results, list) and results and not any(item.get("Vulnerabilities") for item in results),
            "Trivy reported blocked vulnerabilities or omitted results")
    os_packages = {pkg["Name"] for item in results if item["Class"] == "os-pkgs" and item["Type"] == role.os_family
                   for pkg in item.get("Packages", []) if pkg.get("Version")}
    require(role.os_packages <= os_packages, "Trivy did not inventory the expected operating system packages")
    if role.subdir:
        require(any(item["Target"].lstrip("/") == GATEWAY_BINARY and item["Type"] == "gobinary"
                    and any(pkg["Name"] == "stdlib" and pkg.get("Version") for pkg in item.get("Packages", []))
                    for item in results), "Trivy did not inventory the gateway Go standard library")
    else:
        packages = {python_package_name(pkg["Name"]) for item in results if item["Type"] == "python-pkg"
                    for pkg in item.get("Packages", []) if pkg.get("Version")}
        require(DASHBOARD_PYTHON_PACKAGES <= packages,
                "Trivy did not inventory the operational dashboard Python packages")


def verify_oidc(claims, context, now):
    expected = {
        "iss": "https://token.actions.githubusercontent.com", "aud": AUDIENCE, "sub": SUBJECT,
        "repository": ROOT, "repository_id": "1260292823", "repository_owner_id": "15692",
        "workflow_ref": WORKFLOW_REF, "workflow_sha": context["ROOT_COMMIT"], "sha": context["ROOT_COMMIT"],
        "ref": "refs/heads/main", "environment": ENVIRONMENT, "event_name": "workflow_dispatch",
        "run_id": context["GITHUB_RUN_ID"], "run_attempt": "1", "runner_environment": "github-hosted",
    }
    # Entra validates the signature and must separately require the exact subject.
    require(all(claims.get(key) == value for key, value in expected.items()), "Unexpected operational release OIDC identity")
    issued, valid_from, expires = (claims[key] for key in ("iat", "nbf", "exp"))
    require(all(type(value) is int for value in (issued, valid_from, expires))
            and abs(now.timestamp() - issued) <= 600 and valid_from <= now.timestamp() + 30
            and now.timestamp() < expires <= issued + 600, "Expired or invalid operational release assertion")


def check_review(review, context):
    require(review["mode"] == "independent-review" and review["independent"] is True
            and type(review["approver_id"]) is int and review["approver_id"] > 0
            and type(review["environment_id"]) is int and review["environment_id"] > 0
            and review["run_id"] == int(context["GITHUB_RUN_ID"]) and review["run_attempt"] == 1
            and review["root_commit"] == context["ROOT_COMMIT"] and review["source_commit"] == context["SOURCE_COMMIT"],
            "Review evidence does not bind an independent approval to this release")


def input_hashes(source_dir, role, commit):
    hashes = {}
    for name in role.inputs:
        path = f"{role.subdir}/{name}" if role.subdir else name
        digest = hashlib.sha256()
        with subprocess.Popen(["git", "--no-replace-objects", "-C", str(source_dir), "show", f"{commit}:{path}"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            with proc.stdout as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
            require(proc.wait() == 0, "Reviewed Git input is missing")
        hashes[path] = digest.hexdigest()
    return hashes


def release_record(directory, review, context, now):
    require(context["GITHUB_WORKFLOW_REF"] == WORKFLOW_REF and context["GITHUB_RUN_ATTEMPT"] == "1"
            and re.fullmatch(r"[1-9][0-9]*", context["GITHUB_RUN_ID"]), "Unexpected release workflow")
    check_review(review, context)
    db_dir = directory / "trivy-cache" / "db"
    db = load(db_dir / "metadata.json")
    smoke = load(directory / "smoke.json")
    require(smoke == SMOKE_RESULT, "Operational smoke evidence incomplete")
    images = {}
    for name, role in ROLES.items():
        commit = context[role.commit_var]
        digest = load(directory / f"{name}-build.json")["containerimage.digest"]
        image, _, _, _, diff_ids = verify_layout(directory / name, digest, role, commit)
        scan_path = directory / f"{name}-trivy.json"
        verify_scan(load(scan_path), db, role, image["image_config_digest"], diff_ids, now)
        source_dir = context["GITHUB_WORKSPACE"] if name == "gateway" else directory / "upstream"
        images[name] = {
            **image, "platform": "linux/amd64", "source_repo": role.repo, "source_ref": "refs/heads/main",
            "source_owner_id": role.owner_id, "source_repository_id": role.repo_id, "source_commit": commit,
            "dockerfile": role.dockerfile, "context_subdir": role.subdir,
            "build_input_sha256": input_hashes(source_dir, role, commit), "scan_sha256": sha256(scan_path),
        }
    require(images["gateway"]["index_digest"] != images["dashboard"]["index_digest"], "Release must contain two images")
    return {
        "schema_version": SCHEMA, "images": images, "review": review, "smoke": smoke,
        "workflow": {"ref": WORKFLOW_REF, "commit": context["ROOT_COMMIT"], "run_id": int(context["GITHUB_RUN_ID"]),
                     "run_attempt": 1},
        "scan_policy": {"scanner": f"Trivy v{SCANNER}", "advisory_db_sha256": sha256(db_dir / "trivy.db"),
                        "advisory_db_metadata_sha256": sha256(db_dir / "metadata.json"),
                        "advisory_db_updated_at": db["UpdatedAt"], "advisory_db_next_update": db["NextUpdate"],
                        "blocked_severities": ["HIGH", "CRITICAL"], "includes_unfixed": True, "rejects_eol": True},
    }


def verify_evidence(directory, expected_hash, context, now):
    path = directory / "release.json"
    require(SHA256.fullmatch(expected_hash) and sha256(path) == expected_hash, "Candidate release evidence changed")
    release = load(path)
    require(release == release_record(directory, release["review"], context, now), "Candidate image or evidence changed")
    return release


def verify_referrer(manifest, name, release, release_digest, release_size, report_size):
    image = release["images"][name]
    subject = manifest["subject"]
    require(manifest["schemaVersion"] == 2 and manifest["mediaType"] == MANIFEST and manifest["artifactType"] == ARTIFACT_TYPE
            and subject["digest"] == image["index_digest"] and subject["size"] == image["index_size"]
            and subject["mediaType"] == INDEX and len(manifest["layers"]) == 2
            and all(layer["mediaType"] == "application/json" for layer in manifest["layers"])
            and {item["annotations"]["org.opencontainers.image.title"]: (item["digest"], item["size"])
                 for item in manifest["layers"]} == {"release.json": (release_digest, release_size),
                                                    f"{name}-trivy.json": (f"sha256:{image['scan_sha256']}", report_size)},
            "Registry referrer does not bind the exact image, paired release and role scan")


def main():
    context = os.environ
    now = datetime.now(timezone.utc)
    match sys.argv[1:]:
        case ["context", name]:
            role = ROLES[name]
            print(git_context(role, context[role.commit_var]))
        case ["archive", directory, digest, name, tag, ids]:
            role = ROLES[name]
            archive(Path(directory), digest, role, context[role.commit_var], tag, Path(ids))
        case ["daemon", ids, tag]:
            print(verify_daemon(decode(sys.stdin.buffer.read()), load(Path(ids)), tag))
        case ["record", directory]:
            print(canonical(release_record(Path(directory), decode(context["RELEASE_REVIEW"]), context, now)))
        case ["evidence", directory, expected_hash]:
            verify_evidence(Path(directory), expected_hash, context, now)
        case ["oidc"]:
            _, payload, _ = sys.stdin.read().split(".")
            claims = decode(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            verify_oidc(claims, context, now)
        case ["referrer", directory, manifest, name]:
            directory = Path(directory)
            release = directory / "release.json"
            verify_referrer(load(Path(manifest)), name, load(release), f"sha256:{sha256(release)}",
                            release.stat().st_size, (directory / f"{name}-trivy.json").stat().st_size)
        case _:
            raise ValueError("Unknown operational dashboard verification mode")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        if sys.argv[1:] == ["oidc"]:
            raise SystemExit("GitHub OIDC assertion does not bind this protected release.") from None
        reason = str(error) if type(error) is ValueError else type(error).__name__
        raise SystemExit(f"Operational release verification failed: {reason}") from None
