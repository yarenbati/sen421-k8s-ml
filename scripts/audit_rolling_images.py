"""Read-only image audit for an existing rolling record; raw results stay unchanged."""

import argparse
import json
from pathlib import Path
import sys
from datetime import datetime, timezone
from uuid import uuid4

from run_fixed_experiment import Recorder, ROOT, digest, read
from run_rolling_update import attest_runtime_images

SOURCES = ["scripts/audit_rolling_images.py", "scripts/rolling_images.py",
           "scripts/run_rolling_update.py", "scripts/run_fixed_experiment.py",
           "scripts/run_container_recovery.py"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    source = args.run_dir.resolve()
    source.relative_to(ROOT.resolve())
    manifest_path, summary_path = source / "manifest.json", source / "summary.json"
    manifest, summary = read(manifest_path), read(summary_path)
    if (digest(summary_path) != manifest["summary_sha256"]
            or summary != manifest["result"]):
        raise RuntimeError("Original summary or manifest linkage changed")
    before = {str(path.relative_to(ROOT)): digest(path)
              for path in (manifest_path, summary_path)}
    for filename, expected in summary["artifact_sha256"].items():
        if Path(filename).name != filename:
            raise RuntimeError("Unexpected raw artifact filename")
        path = source / filename
        actual = digest(path)
        if actual != expected:
            raise RuntimeError(f"Original artifact changed: {filename}")
        before[str(path.relative_to(ROOT))] = actual
    frames = [json.loads(line) for line in
              (source / "resource_observations.jsonl").read_text().splitlines()
              if line.strip()]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = (ROOT / "results/analysis/rolling_update/image_audits"
              / f"{manifest['label']}-{stamp}-{uuid4().hex[:6]}")
    output.mkdir(parents=True)
    recorder = Recorder(output, {
        "audit_version": "rolling-image-audit-2",
        "source_run": str(source.relative_to(ROOT)), "source_mode": manifest["mode"],
        "source_protocol_version": manifest["protocol_version"],
        "source_comparison_eligible": manifest["comparison_eligible"],
        "input_sha256": before,
        "audit_source_sha256": {name: digest(ROOT / name) for name in SOURCES},
        "included_in_main_comparison": False,
    })
    recorder.save(phase="auditing")
    records, issues = attest_runtime_images(recorder, frames, manifest["image_identities"])
    if not any(r.get("version") == "v2" and r.get("verified") for r in records):
        issues.append("This audit did not verify an observed v2 runtime image")
    after = {name: digest(ROOT / name) for name in before}
    if after != before:
        issues.append("An original experiment input changed while the audit ran")
    recorder.save(phase="recorded", audit_complete=True, image_audit_passed=not issues,
                  original_files_unchanged=after == before, image_attestations=records,
                  audit_issues=issues)
    print("Image audit:", output / "manifest.json")
    print(json.dumps(recorder.manifest, indent=2, allow_nan=False))
    return 0 if recorder.manifest["image_audit_passed"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        print(f"Image audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
