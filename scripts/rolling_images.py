"""Verify local containerd image content without resolving a repository alias."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
NODE = "sen421-control-plane"
METHOD = "containerd-content-chain-2"
CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MAX_DEPTH = 8
MAX_OBJECTS = 32


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def content_digest(reference):
    value = reference.rsplit("@", 1)[-1].removeprefix("containerd://")
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None,
            "Expected an exact SHA256 image content reference")
    return value


def verified_blob(recorder, reference, name):
    """Save exact bytes before parsing; text newline conversion is not allowed."""
    expected = content_digest(reference)
    command = ["docker", "exec", NODE, "ctr", "--namespace", "k8s.io",
               "content", "get", expected]
    try:
        result = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=20)
        output, error, code = result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired as exc:
        output, error, code = exc.stdout or b"", exc.stderr or b"", None
    (recorder.directory / f"{name}.stdout.json").write_bytes(output)
    (recorder.directory / f"{name}.stderr.txt").write_bytes(error)
    with (recorder.directory / "commands.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "at_utc": datetime.now(timezone.utc).isoformat(), "command": command,
            "returncode": code, "artifact": name, "binary_capture": True,
        }) + "\n")
    require(code == 0, f"{name}: content read failed ({code}): "
            + error.decode("utf-8", errors="replace")[-500:])
    require(0 < len(output) <= 2 * 1024**2, "Unexpected image metadata blob size")
    actual = "sha256:" + hashlib.sha256(output).hexdigest()
    require(actual == expected, f"{name}: content SHA256 does not match its address")
    return json.loads(output), len(output)


def attest_image(recorder, version, observed_reference, expected, name):
    """Follow a verified index/manifest path to the frozen runtime configuration."""
    require(version in ("v1", "v2"), "Unknown image release")
    address = content_digest(observed_reference)
    node_id = content_digest(expected["node_id"])
    docker_id = (content_digest(expected["docker_id"])
                 if expected.get("docker_id") else None)
    cache, skipped, labels = {}, [], set()
    reads = 0

    def load(digest, descriptor=None):
        nonlocal reads
        if digest not in cache:
            require(reads < MAX_OBJECTS, "Image content traversal exceeded object limit")
            label = (name + "_observed" if reads == 0
                     else name + "_config" if digest == node_id
                     and name + "_config" not in labels
                     else f"{name}_node_{reads:02d}")
            labels.add(label)
            reads += 1
            cache[digest] = verified_blob(recorder, digest, label)
        document, size = cache[digest]
        require(isinstance(document, dict), "Image metadata is not a JSON object")
        if descriptor is not None:
            require(type(descriptor.get("size")) is int
                    and descriptor["size"] == size,
                    "Descriptor byte count differs from retrieved content")
            media_type = descriptor.get("mediaType")
            require(media_type in INDEX_TYPES | MANIFEST_TYPES | CONFIG_TYPES,
                    "Unsupported descriptor media type")
            require("mediaType" not in document or document["mediaType"] == media_type,
                    "Descriptor media type disagrees with retrieved content")
        return document, size

    def validate_config(config):
        rootfs = config.get("rootfs", {})
        require(rootfs.get("type") == "layers"
                and rootfs.get("diff_ids") == expected["layers"],
                "Image filesystem DiffIDs differ from the frozen release")
        env = config.get("config", {}).get("Env", [])
        versions = [item.split("=", 1)[1] for item in env
                    if isinstance(item, str) and item.startswith("APP_VERSION=")]
        require(versions == [version], "Image APP_VERSION differs from the release")

    def walk(digest, descriptor=None, ancestors=()):
        require(len(ancestors) <= MAX_DEPTH, "Image index nesting exceeded depth limit")
        require(digest not in ancestors, "Image content graph contains a cycle")
        document, size = load(digest, descriptor)
        path = ancestors + (digest,)
        if digest == node_id:
            validate_config(document)
            return path
        require(document.get("schemaVersion") == 2, "Unsupported image schema version")
        if isinstance(document.get("manifests"), list):
            require(document.get("mediaType") in INDEX_TYPES
                    or "mediaType" not in document, "Unsupported image index media type")
            require(docker_id is not None, "Index verification needs a frozen Docker image ID")
            candidates = document["manifests"]
            require(0 < len(candidates) <= MAX_OBJECTS, "Empty or oversized image index")
            candidates = sorted(candidates, key=lambda child: (
                not isinstance(child, dict) or child.get("digest") != docker_id))
            failures = []
            for child in candidates:
                child_digest = None
                try:
                    require(isinstance(child, dict), "Malformed index descriptor")
                    require(child.get("mediaType") in INDEX_TYPES | MANIFEST_TYPES,
                            "Index child is not a supported index or image manifest")
                    child_digest = content_digest(child.get("digest", ""))
                    candidate_path = walk(child_digest, child, path)
                    require(docker_id in candidate_path,
                            "Verified path does not include the frozen Docker image ID")
                    return candidate_path
                except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                    reason = f"{type(exc).__name__}: {exc}"
                    failures.append(reason[:1000])
                    skipped.append({"parent_digest": digest, "child_digest": child_digest,
                                    "reason": reason})
            raise RuntimeError("No verified image path from index " + digest
                               + " for frozen Docker image ID " + docker_id
                               + ": " + "; ".join(failures))
        require((document.get("mediaType") in MANIFEST_TYPES
                 or "mediaType" not in document)
                and isinstance(document.get("layers"), list),
                "Observed digest is not a supported runnable image manifest")
        config_descriptor = document.get("config", {})
        require(config_descriptor.get("mediaType") in CONFIG_TYPES,
                "Unsupported image configuration media type")
        config_id = content_digest(config_descriptor.get("digest", ""))
        require(config_id == node_id,
                "Manifest configuration digest differs from the frozen node image")
        return walk(config_id, config_descriptor, path)

    root_document, _ = load(address)
    content_path = walk(address)
    if address == node_id:
        resolution = "configuration"
    elif isinstance(root_document.get("manifests"), list):
        resolution = "index_to_manifest_to_configuration"
    else:
        resolution = "manifest_to_configuration"
    return {
        "version": version, "observed_image_id": observed_reference,
        "method": METHOD, "resolution_path": resolution, "verified": True,
        "observed_content_digest": address, "config_digest": node_id,
        "expected_node_id": expected["node_id"],
        "filesystem_diff_ids_match": True, "app_version": version,
        "content_path": list(content_path),
        "frozen_docker_id": expected.get("docker_id"),
        "frozen_docker_id_in_path": docker_id in content_path if docker_id else None,
        "examined_objects": len(cache), "content_read_attempts": reads,
        "nonmatching_branches": skipped,
    }
