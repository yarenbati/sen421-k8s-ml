"""Verify local containerd image content without resolving a repository alias."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
NODE = "sen421-control-plane"
METHOD = "containerd-content-chain-1"
CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}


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
    """Bind manifest -> configuration -> frozen CRI ID and filesystem DiffIDs."""
    require(version in ("v1", "v2"), "Unknown image release")
    address = content_digest(observed_reference)
    node_id = content_digest(expected["node_id"])
    document, _ = verified_blob(recorder, address, name + "_observed")
    if address == node_id:
        config, config_id = document, address
        path = "configuration"
    else:
        require(document.get("schemaVersion") == 2
                and (document.get("mediaType") in MANIFEST_TYPES
                     or "mediaType" not in document)
                and isinstance(document.get("layers"), list),
                "Observed digest is not a supported runnable image manifest")
        descriptor = document.get("config", {})
        require(descriptor.get("mediaType") in CONFIG_TYPES,
                "Unsupported image configuration media type")
        config_id = content_digest(descriptor.get("digest", ""))
        require(config_id == node_id,
                "Manifest configuration digest differs from the frozen node image")
        config, size = verified_blob(recorder, config_id, name + "_config")
        require(size == descriptor.get("size"),
                "Configuration byte count differs from its descriptor")
        path = "manifest_to_configuration"
    rootfs = config.get("rootfs", {})
    require(rootfs.get("type") == "layers"
            and rootfs.get("diff_ids") == expected["layers"],
            "Image filesystem DiffIDs differ from the frozen release")
    env = config.get("config", {}).get("Env", [])
    versions = [item.split("=", 1)[1] for item in env
                if isinstance(item, str) and item.startswith("APP_VERSION=")]
    require(versions == [version], "Image APP_VERSION differs from the release")
    return {
        "version": version, "observed_image_id": observed_reference,
        "method": METHOD, "resolution_path": path, "verified": True,
        "observed_content_digest": address, "config_digest": config_id,
        "expected_node_id": expected["node_id"],
        "filesystem_diff_ids_match": True, "app_version": version,
    }
