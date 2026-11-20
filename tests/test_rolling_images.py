"""Offline checks for content-addressed image verification and immutable audits."""

from contextlib import redirect_stdout
import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rolling_images as images
import audit_rolling_images as audit


LAYERS = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def release(version):
    config = {"rootfs": {"type": "layers", "diff_ids": LAYERS},
              "config": {"Env": [f"APP_VERSION={version}", "TMPDIR=/tmp", "TEXT=ışık"]}}
    config_bytes = encoded(config)
    config_id = sha(config_bytes)
    manifest = {
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": config_id, "size": len(config_bytes)},
        "layers": [],
    }
    manifest_bytes = encoded(manifest)
    manifest_id = sha(manifest_bytes)
    store = {manifest_id: manifest_bytes, config_id: config_bytes}
    expected = {"node_id": config_id, "layers": LAYERS}
    return store, expected, f"docker.io/library/import-2026-11-20@{manifest_id}"


def indexed_release(version):
    """Model the observed import wrapper -> Docker index -> platform manifest."""
    store, expected, reference = release(version)
    leaf_id = images.content_digest(reference)
    media = "application/vnd.oci.image.manifest.v1+json"
    index_media = "application/vnd.oci.image.index.v1+json"
    # An unrelated attestation appears first to prevent first-child selection.
    unrelated_config = encoded({"rootfs": {"type": "layers", "diff_ids": []},
                                "config": {"Env": []}})
    unrelated_config_id = sha(unrelated_config)
    unrelated = encoded({
        "schemaVersion": 2, "mediaType": media, "layers": [],
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": unrelated_config_id, "size": len(unrelated_config)},
    })
    unrelated_id = sha(unrelated)
    store[unrelated_config_id], store[unrelated_id] = unrelated_config, unrelated
    inner = encoded({
        "schemaVersion": 2, "mediaType": index_media, "manifests": [
            {"mediaType": media, "digest": unrelated_id, "size": len(unrelated),
             "platform": {"architecture": "unknown", "os": "unknown"},
             "annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
            {"mediaType": media, "digest": leaf_id, "size": len(store[leaf_id]),
             "platform": {"architecture": "amd64", "os": "linux"}},
        ],
    })
    inner_id = sha(inner)
    expected["docker_id"] = inner_id
    store[inner_id] = inner
    outer = encoded({
        "schemaVersion": 2, "mediaType": index_media, "manifests": [{
            "mediaType": index_media, "digest": inner_id, "size": len(inner),
            "annotations": {"io.containerd.image.name": f"docker.io/library/sen421-ml:{version}",
                            "org.opencontainers.image.ref.name": version},
        }],
    })
    outer_id = sha(outer)
    store[outer_id] = outer
    return store, expected, f"docker.io/library/import-2026-11-20@{outer_id}"


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.recorder = SimpleNamespace(directory=self.directory)
        self.store, self.expected, self.reference = release("v2")
        self.commands = []

    def tearDown(self):
        self.temporary.cleanup()

    def run_command(self, arguments, **kwargs):
        self.commands.append(arguments)
        blob = self.store.get(arguments[-1])
        return SimpleNamespace(returncode=0 if blob is not None else 1,
                               stdout=blob or b"", stderr=b"" if blob else b"not found")

    def verify(self, version="v2"):
        with patch.object(images.subprocess, "run", side_effect=self.run_command):
            return images.attest_image(
                self.recorder, version, self.reference, self.expected, "test_image")

    def test_unregistered_import_alias_is_verified_by_exact_manifest_and_config(self):
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["resolution_path"], "manifest_to_configuration")
        self.assertEqual(result["config_digest"], self.expected["node_id"])
        self.assertEqual(len(self.commands), 2)
        self.assertTrue(all("ctr" in args and "inspecti" not in args
                            for args in self.commands))
        self.assertTrue(all(self.reference not in args for args in self.commands))

    def test_direct_configuration_digest_uses_the_same_content_checks(self):
        self.reference = "containerd://" + self.expected["node_id"]
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["resolution_path"], "configuration")
        self.assertEqual(len(self.commands), 1)

    def test_captured_configuration_bytes_are_preserved_exactly(self):
        self.verify()
        saved = (self.directory / "test_image_config.stdout.json").read_bytes()
        self.assertEqual(saved, self.store[self.expected["node_id"]])
        self.assertEqual(sha(saved), self.expected["node_id"])

    def test_content_digest_mismatch_cannot_pass(self):
        digest = images.content_digest(self.reference)
        self.store[digest] += b"\n"
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            self.verify()

    def test_wrong_manifest_configuration_cannot_pass(self):
        self.expected = {**self.expected, "node_id": "sha256:" + "d"*64}
        with self.assertRaisesRegex(RuntimeError, "differs from the frozen node image"):
            self.verify()

    def test_wrong_filesystem_layers_cannot_pass(self):
        self.expected = {**self.expected, "layers": ["sha256:" + "e"*64]}
        with self.assertRaisesRegex(RuntimeError, "DiffIDs"):
            self.verify()

    def test_wrong_app_version_cannot_pass(self):
        with self.assertRaisesRegex(RuntimeError, "APP_VERSION"):
            self.verify(version="v1")

    def test_missing_content_is_not_assumed_to_match(self):
        del self.store[images.content_digest(self.reference)]
        with self.assertRaisesRegex(RuntimeError, "content read failed"):
            self.verify()

    def test_tag_without_a_digest_is_rejected_before_any_command(self):
        self.reference = "sen421-ml:v2"
        with self.assertRaisesRegex(RuntimeError, "exact SHA256"):
            self.verify()
        self.assertFalse(self.commands)

    def test_manifest_configuration_size_is_verified(self):
        manifest = json.loads(self.store[images.content_digest(self.reference)])
        manifest["config"]["size"] += 1
        data = encoded(manifest)
        self.store[sha(data)] = data
        self.reference = "import@" + sha(data)
        with self.assertRaisesRegex(RuntimeError, "byte count"):
            self.verify()

    def test_unknown_manifest_type_is_rejected(self):
        manifest = json.loads(self.store[images.content_digest(self.reference)])
        manifest["mediaType"] = "application/unknown"
        data = encoded(manifest)
        self.store[sha(data)] = data
        self.reference = "import@" + sha(data)
        with self.assertRaisesRegex(RuntimeError, "supported runnable"):
            self.verify()

    def test_optional_manifest_media_type_may_be_absent(self):
        manifest = json.loads(self.store[images.content_digest(self.reference)])
        del manifest["mediaType"]
        data = encoded(manifest)
        self.store[sha(data)] = data
        self.reference = "import@" + sha(data)
        self.assertTrue(self.verify()["verified"])

    def test_timeout_keeps_partial_bytes_and_fails_closed(self):
        partial = b'{"partial":'
        with patch.object(images.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                "ctr", 20, output=partial, stderr=b"interrupted")):
            with self.assertRaisesRegex(RuntimeError, "content read failed"):
                images.verified_blob(self.recorder, self.reference, "timeout")
        self.assertEqual((self.directory / "timeout.stdout.json").read_bytes(), partial)


    def test_nested_import_and_docker_indexes_reach_the_frozen_runtime_image(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["resolution_path"], "index_to_manifest_to_configuration")
        self.assertEqual(len(result["content_path"]), 4)
        self.assertEqual(result["content_path"][1], self.expected["docker_id"])
        self.assertEqual(result["content_path"][-1], self.expected["node_id"])
        self.assertTrue(result["frozen_docker_id_in_path"])
        self.assertTrue(result["nonmatching_branches"])

    def test_both_releases_support_the_observed_nested_index_structure(self):
        for version in ("v1", "v2"):
            with self.subTest(version=version):
                self.store, self.expected, self.reference = indexed_release(version)
                self.assertTrue(self.verify(version)["verified"])

    def test_wrong_index_descriptor_size_is_rejected(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        outer = json.loads(self.store[images.content_digest(self.reference)])
        outer["manifests"][0]["size"] += 1
        data = encoded(outer)
        self.store[sha(data)] = data
        self.reference = "import@" + sha(data)
        with self.assertRaisesRegex(RuntimeError, "byte count"):
            self.verify()

    def test_wrong_frozen_docker_index_is_not_accepted_via_matching_config(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        self.expected["docker_id"] = "sha256:" + "f"*64
        with self.assertRaisesRegex(RuntimeError, "frozen Docker image ID"):
            self.verify()

    def test_missing_platform_manifest_cannot_be_replaced_by_attestation(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        inner = json.loads(self.store[self.expected["docker_id"]])
        del self.store[inner["manifests"][1]["digest"]]
        with self.assertRaisesRegex(RuntimeError, "No verified image path"):
            self.verify()

    def test_index_child_hash_is_checked_before_use(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        self.store[self.expected["docker_id"]] += b"\n"
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            self.verify()

    def test_index_depth_limit_is_enforced(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        with patch.object(images, "MAX_DEPTH", 1):
            with self.assertRaisesRegex(RuntimeError, "depth limit"):
                self.verify()

    def test_index_read_budget_is_enforced(self):
        self.store, self.expected, self.reference = indexed_release("v2")
        with patch.object(images, "MAX_OBJECTS", 2):
            with self.assertRaisesRegex(RuntimeError, "object limit"):
                self.verify()


class AuditTests(unittest.TestCase):
    def test_posthoc_audit_writes_separate_evidence_and_preserves_failed_pilot(self):
        self.check_audit(release)

    def test_nested_index_audit_preserves_original_failed_pilot(self):
        self.check_audit(indexed_release)

    def check_audit(self, factory):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "results/experiments/rolling_update/pilots/P-U1-attempt-1"
            source.mkdir(parents=True)
            store, identities, pods = {}, {}, []
            for version in ("v1", "v2"):
                blobs, identity, reference = factory(version)
                store.update(blobs)
                identities[version] = identity
                pods.append({
                    "kind": "Pod", "metadata": {"name": "pod-"+version,
                                              "labels": {"app.kubernetes.io/name": "sentiment-api"}},
                    "spec": {"containers": [{"name": "api", "image": "sen421-ml:"+version}]},
                    "status": {"containerStatuses": [{"name": "api", "imageID": reference}]},
                })
            raw = source / "resource_observations.jsonl"
            raw.write_text(json.dumps({"resources": {"items": pods}}) + "\n")
            summary = {"comparison_eligible": False, "artifact_sha256": {
                "resource_observations.jsonl": hashlib.sha256(raw.read_bytes()).hexdigest()}}
            summary_path = source / "summary.json"
            summary_path.write_text(json.dumps(summary))
            manifest = {
                "label": "P-U1", "mode": "pilot", "protocol_version": "rolling-update-1",
                "comparison_eligible": False, "included_in_main_comparison": False,
                "summary_sha256": hashlib.sha256(summary_path.read_bytes()).hexdigest(),
                "result": summary, "image_identities": identities,
            }
            manifest_path = source / "manifest.json"
            manifest_path.write_text(json.dumps(manifest))
            originals = {p: p.read_bytes() for p in (raw, summary_path, manifest_path)}
            def run(arguments, **kwargs):
                return SimpleNamespace(returncode=0, stdout=store[arguments[-1]], stderr=b"")
            with patch.object(audit, "ROOT", root), patch.object(audit, "SOURCES", []), \
                    patch.object(images.subprocess, "run", side_effect=run), \
                    patch.object(sys, "argv", ["audit_rolling_images.py", str(source)]), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(), 0)
            for path, data in originals.items():
                self.assertEqual(path.read_bytes(), data)
            records = list((root / "results/analysis/rolling_update/image_audits").glob(
                "*/manifest.json"))
            self.assertEqual(len(records), 1)
            result = json.loads(records[0].read_text())
            self.assertTrue(result["image_audit_passed"])
            self.assertTrue(result["original_files_unchanged"])
            self.assertFalse(result["source_comparison_eligible"])
            self.assertFalse(result["included_in_main_comparison"])
            self.assertEqual(len(result["image_attestations"]), 2)


if __name__ == "__main__":
    unittest.main()
