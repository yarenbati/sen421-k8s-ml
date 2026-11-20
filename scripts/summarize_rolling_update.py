"""Validate selected rolling records and save a separate three-run summary."""

import json
import math
from pathlib import Path
from statistics import mean, stdev

from run_fixed_experiment import ROOT, digest, read
from run_rolling_update import ORDER, VERSION, accepted_records


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def relative(path):
    return str(path.resolve().relative_to(ROOT.resolve()))


def statistics(values):
    require(all(value is None or
                (type(value) in (int, float) and math.isfinite(value) and value >= 0)
                for value in values), "Invalid or non-finite measurement")
    observed = [value for value in values if value is not None]
    complete = len(observed) == len(values)
    return {
        "n": len(values), "observed_runs": len(observed),
        "unobserved_runs": len(values)-len(observed),
        "mean": mean(observed) if complete else None,
        "sample_sd": stdev(observed) if complete and len(observed) > 1 else None,
    }


def collect():
    selected = accepted_records()
    require(set(selected) == set(ORDER), "Three accepted main repetitions are required")
    first = selected[ORDER[0]][1]
    inputs, entries = {}, {}
    reference_file = ROOT / "results/preliminary/experiment_reference.json"
    reference = read(reference_file)
    inputs[relative(reference_file)] = digest(reference_file)
    expected_sources = first["source_hashes"]
    require({name: digest(ROOT / name) for name in expected_sources} == expected_sources,
            "Frozen experiment sources changed after the main measurements")

    def checked(path, expected=None):
        actual = digest(path)
        require(expected is None or actual == expected, f"Input hash mismatch: {path}")
        inputs[relative(path)] = actual

    for label in ORDER:
        manifest_path, manifest = selected[label]
        directory = manifest_path.parent
        summary_path = directory / "summary.json"
        summary = read(summary_path)
        require(manifest["label"] == label and manifest["mode"] == "main"
                and manifest["repetition"] == int(label[1:])
                and manifest["protocol_version"] == VERSION, f"Wrong run role: {label}")
        require(manifest["execution_complete"] and manifest["baseline_passed"]
                and manifest["included_in_main_comparison"]
                and manifest["comparison_eligible"], f"Ineligible main run: {label}")
        require(summary == manifest["result"] and summary["source_unchanged"]
                and not summary["measurement_issues"], f"Measurement issue: {label}")
        require(summary["source_hashes_after"] == expected_sources, label)
        for key in ("source_hashes", "image_identities", "node_limits", "replicas",
                    "observation_s", "planned_update_offset_s", "update_limit_s",
                    "probe_policy", "completion_hold_s", "maximum_observation_gap_s"):
            require(manifest[key] == first[key], f"Changed {key}: {label}")
        for key in ("initial_deployment", "initial_service"):
            require(manifest[key]["spec"] == first[key]["spec"],
                    f"Changed {key} settings: {label}")
        require(bool(summary["update_time_right_censored"])
                == (summary["update_time_s"] is None), f"Inconsistent censoring: {label}")
        checked(manifest_path)
        checked(summary_path, manifest["summary_sha256"])
        for filename, expected in summary["artifact_sha256"].items():
            require(Path(filename).name == filename, "Unexpected artifact path")
            checked(directory / filename, expected)
        baseline = ROOT / manifest["baseline_dir"]
        checked(baseline / "summary.json", manifest["baseline_summary_sha256"])
        baseline_summary = read(baseline / "summary.json")
        require(baseline_summary["baseline_passed"] and baseline_summary["case"] == "B"
                and baseline_summary["initial_identities"] == manifest["initial_identities"],
                f"Baseline linkage mismatch: {label}")
        require(read(baseline / "reference_used.json") == reference,
                f"Baseline reference mismatch: {label}")
        checked(baseline / "reference_used.json")
        entries[label] = {
            "attempt": manifest["attempt"], "execution_dir": relative(directory),
            "baseline_dir": relative(baseline), "source_commit": manifest["source_commit"],
            "update_time_s": summary["update_time_s"],
            "update_time_right_censored": summary["update_time_right_censored"],
            "all_old_pod_objects_removed_after_update_s":
                summary["all_old_pod_objects_removed_after_update_s"],
            "stable_completion_confirmed_after_update_s":
                summary["stable_completion_confirmed_after_update_s"],
            "all_probes": summary["all_probes"],
            "skipped_probe_slots": summary["probe_accounting"]["skipped_slots"],
            "minimum_observed_ready_api_pods": summary["minimum_observed_ready_api_pods"],
            "functional_success": summary["functional_success"],
            "functional_issues": summary["functional_issues"],
        }
        print(f"{label}: main role, baseline and input hashes verified.", flush=True)
    return first, entries, inputs


def build_report(first, entries, inputs):
    rows = [entries[label] for label in ORDER]
    return {
        "analysis_version": "rolling-update-comparison-1",
        "protocol_version": VERSION, "selected_labels": ORDER,
        "definitions": {
            "statistical_unit": "One main repetition; n=3.",
            "spread": "Sample standard deviation, denominator n-1.",
            "primary_update_time": (
                "First observed v2 Deployment completion, measured from the patch request."
            ),
            "censoring": (
                "A duration mean and SD are unavailable if any repetition is unobserved; "
                "all repetitions remain in the summary."
            ),
            "probe_scope": "Light sequential probes across each 300-second observation.",
            "probe_failure_fraction": "Failed probes, not continuous-time availability.",
            "pilots": "Excluded.",
        },
        "analysis_script_sha256": digest(Path(__file__)),
        "input_sha256": inputs, "frozen_source_hashes": first["source_hashes"],
        "configuration": {
            key: first[key] for key in (
                "replicas", "observation_s", "planned_update_offset_s", "update_limit_s",
                "probe_policy", "completion_hold_s", "image_identities", "node_limits")
        },
        "per_run": entries,
        "metrics": {
            key: statistics([row[key] for row in rows])
            for key in (
                "update_time_s", "all_old_pod_objects_removed_after_update_s",
                "stable_completion_confirmed_after_update_s")
        },
        "totals": {
            "probe_requests": sum(row["all_probes"]["requests"] for row in rows),
            "probe_errors": sum(row["all_probes"]["errors"] for row in rows),
            "skipped_probe_slots": sum(row["skipped_probe_slots"] for row in rows),
            "censored_update_runs": sum(row["update_time_right_censored"] for row in rows),
        },
    }


def main():
    first, entries, inputs = collect()
    report = build_report(first, entries, inputs)
    output = ROOT / "results/analysis/rolling_update/main_comparison.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        require(read(output) == report, "Existing summary differs; it was not overwritten")
    else:
        with output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
            stream.write("\n")
    print("Rolling comparison:", output)
    print(json.dumps({"metrics": report["metrics"], "totals": report["totals"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
